"""盘中走势补算：采集程序没开着的时段，用新浪 5 分钟线把上涨占比等补出来。

    python -m q_platform.sentiment fill --days 5

实时统计（pulse 表）只有采集程序运行时才有；这里逐只取 5 分钟线，在每个 5 分钟时点重算同样的指标，写进单独的 pulse_bars 表，
不改动实时记录。展示时以实时记录为准，缺的时段才用补算值。昨收：当天用实时报价里的，历史用清洗库的，都没有时用前一日最后一根 K 线。

全市场要五千多次请求，所以是独立进程，不占用采集程序的限速额度。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import live, store

LOG = logging.getLogger(__name__)
URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
CLOCKS = ["{:02d}:{:02d}".format(m // 60, m % 60) for m in [*range(570, 691, 5), *range(785, 901, 5)]]    # 9:30 是开盘价，其余是每根 K 线的收盘
SLOT = {c: i for i, c in enumerate(CLOCKS)}
FULL = 240                                                                       # 一个交易日的分钟数，午休不算
GAP = 15                                                                         # 连续缺这么多分钟才值得补


class Blocked(RuntimeError):
    """接口拒绝访问，应当停下而不是继续请求。"""


def session_minute(clock: str) -> int:
    """时刻在交易日里是第几分钟：9:30 为 0，11:30 与 13:00 为 120，15:00 为 240。"""

    m = int(clock[:2]) * 60 + int(clock[3:5])
    return min(120, max(0, m - 570)) if m < 780 else min(FULL, 120 + m - 780)


def widest_gap(clocks: Iterable[str], until: int = FULL) -> int:
    """到 until 分钟为止，相邻两个记录之间最长缺了多少分钟。"""

    marks = [0] + sorted(min(until, session_minute(c)) for c in clocks if c >= "09:30") + [until]
    return max(b - a for a, b in zip(marks, marks[1:]))


def missing_days(conn: sqlite3.Connection, days: Sequence[str], now: datetime) -> List[str]:
    """days 里走势有明显缺口的日子；当天只看到现在为止。"""

    out = []
    for day in days:
        clocks = [r[0] for t in ("pulse", "pulse_bars") for r in conn.execute(
            "SELECT substr(taken_at, 12, 5) FROM {} WHERE taken_at BETWEEN ? AND ?".format(t), (day, day + "~"))]
        until = session_minute(now.strftime("%H:%M")) if day == now.strftime("%Y-%m-%d") else FULL
        if widest_gap(clocks, until) >= GAP:
            out.append(day)
    return out


_LOCAL = threading.local()


def fetch_bars(symbol: str, count: int) -> List[Dict[str, str]]:
    import requests

    session = getattr(_LOCAL, "session", None)
    if session is None:
        session = _LOCAL.session = requests.Session()                            # 复用连接，省掉每次握手
        session.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn"})
    for attempt in range(3):
        try:
            r = session.get(URL, params={"symbol": ("sh" if symbol[0] == "6" else "sz") + symbol, "scale": 5, "ma": "no", "datalen": count}, timeout=(8, 12))
            if r.status_code in (403, 429, 456):
                raise Blocked("新浪拒绝访问（{}）".format(r.status_code))
            r.raise_for_status()
            return r.json() or []
        except (requests.RequestException, ValueError):
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


def download(symbols: Sequence[str], count: int, workers: int, get: Callable[[str, int], List[Dict[str, str]]] = fetch_bars) -> Dict[str, List[Dict[str, str]]]:
    """{代码: K 线}，取不到或为空的不在里面。被拒绝访问时立即停止。"""

    stop = threading.Event()

    def one(symbol: str) -> Optional[List[Dict[str, str]]]:
        if stop.is_set():
            return None
        try:
            return get(symbol, count)
        except Blocked:
            stop.set()
            raise
        except Exception as exc:  # noqa: BLE001 - 单只失败不影响其他
            LOG.debug("%s 失败: %s", symbol, str(exc)[:100])
            return None

    with ThreadPoolExecutor(workers) as pool:
        return {s: bars for s, bars in zip(symbols, pool.map(one, symbols)) if bars}


def day_pulse(day: str, bars: Dict[str, List[Dict[str, str]]], names: Dict[str, str], prevs: Dict[str, float], last_slot: int) -> List[Tuple]:
    """某一天每个 5 分钟时点的 (时间, 上涨占比, 中位数, 涨停, 跌停, 炸板, 成交额)。停牌的股票当天没有 K 线，不参与。"""

    symbols, price, high, amount = [], [], [], []
    for s, rows in bars.items():
        prev = prevs.get(s)
        today = [b for b in rows if b["day"][:10] == day and b["day"][11:16] in SLOT]
        if not today or not prev:
            continue
        p, hi, a = np.full(len(CLOCKS), np.nan), np.full(len(CLOCKS), np.nan), np.zeros(len(CLOCKS))
        p[0] = hi[0] = float(today[0]["open"])
        for b in today:
            i = SLOT[b["day"][11:16]]
            p[i], hi[i], a[i] = float(b["close"]), float(b["high"]), float(b["amount"])
        symbols.append(s)
        price.append(p)
        high.append(hi)
        amount.append(a)
    if not symbols:
        return []
    prev = np.array([prevs[s] for s in symbols])
    limits = np.array([live.limit_prices(s, prevs[s]) for s in symbols])
    prices = pd.DataFrame(price).ffill(axis=1).to_numpy()                        # 某 5 分钟没有成交，沿用上一个价
    highs = np.fmax.accumulate(np.array(high), axis=1)
    total = np.cumsum(np.array(amount), axis=1)
    out = []
    for i in range(last_slot + 1):
        q = pd.DataFrame({"name": [names.get(s, s) for s in symbols], "price": prices[:, i], "high": highs[:, i], "up": limits[:, 0], "down": limits[:, 1],
                          "amount": total[:, i], "pct": prices[:, i] / prev - 1}).dropna(subset=["price"])
        p = live.pulse_of(q)
        # 9:30 只有开盘价，集合竞价的成交额不知道，留空
        out.append(("{} {}:00".format(day, CLOCKS[i]), p["up_ratio"], p["median"], p["limit_up"], p["limit_down"], p["broken"], p["amount"] if i else None))
    return out


def closes_before(clean: str, symbols: Sequence[str], since: str) -> Dict[Tuple[str, str], float]:
    """清洗库里的昨收（已按除权调整），{(代码, 日期): 价}。"""

    if not Path(clean).exists():
        return {}
    conn = sqlite3.connect("file:{}?mode=ro".format(Path(clean).as_posix()), uri=True, timeout=30)
    try:
        return {(s, d): p for s in symbols for d, p in conn.execute(
            "SELECT trade_date, pre_close FROM daily WHERE symbol = ? AND trade_date >= ?", (s, since)) if p}
    finally:
        conn.close()


def fill(conn: sqlite3.Connection, clean: str, quotes: Path, days: int = 5, workers: int = 16, now: Optional[datetime] = None,
         get: Callable[[str, int], List[Dict[str, str]]] = fetch_bars) -> Dict[str, int]:
    """补算最近 days 个交易日，返回 {日期: 时点数}。取到的股票不足八成时不写。"""

    now = now or store.now()
    if not quotes.exists():
        raise RuntimeError("没有 {}，先运行一次实时采集".format(quotes))
    rows = [dict(zip(live.QUOTE_COLUMNS, r)) for r in json.loads(quotes.read_text(encoding="utf-8"))["rows"]]
    names = {r["symbol"]: r["name"] for r in rows}
    bars = download(sorted(names), 48 * (days + 1), workers, get)
    if len(bars) < 0.8 * len(names):
        raise RuntimeError("只取到 {} / {} 只，不足八成，不写入".format(len(bars), len(names)))
    seen = sorted({b["day"][:10] for v in bars.values() for b in v})
    chosen = seen[-days:]
    known = closes_before(clean, sorted(bars), chosen[0])
    quoted = {(r["symbol"], r["time"][:10]): r["prev"] for r in rows}
    today, clock = now.strftime("%Y-%m-%d"), now.strftime("%H:%M")
    conn.executescript(live.LIVE_DDL)
    out = {}
    for day in chosen:
        prevs = {}
        for s, v in bars.items():
            earlier = [b for b in v if b["day"][:10] < day]
            prev = quoted.get((s, day)) or known.get((s, day)) or (float(earlier[-1]["close"]) if earlier else None)
            if prev:
                prevs[s] = float(prev)
        done = [i for i, c in enumerate(CLOCKS) if day < today or c <= clock]     # 还没走完的 K 线不要
        points = day_pulse(day, bars, names, prevs, done[-1]) if done else []
        with conn:
            conn.executemany("INSERT OR REPLACE INTO pulse_bars VALUES (?,?,?,?,?,?,?)", points)
        out[day] = len(points)
    return out


def merged(conn: sqlite3.Connection, days: int = 1) -> List[Dict[str, Any]]:
    """最近 days 个有记录的日子的走势：实时记录为准，前后几分钟都没有实时记录的时点才用补算值。看多天时每 5 分钟留一个点。"""

    conn.row_factory = sqlite3.Row
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    tables = [(t, t == "pulse_bars") for t in ("pulse", "pulse_bars") if t in have]
    listed = sorted({r[0] for t, _ in tables for r in conn.execute("SELECT DISTINCT substr(taken_at, 1, 10) FROM " + t)})[-days:]
    out: List[Dict[str, Any]] = []
    for day in listed:
        points: Dict[int, Dict[str, Any]] = {}
        actual: List[int] = []
        for table, filled in tables:                                             # 先实时，后补算
            for r in conn.execute("SELECT * FROM {} WHERE taken_at BETWEEN ? AND ? ORDER BY taken_at".format(table), (day + " 09:30", day + "~")):
                minute = session_minute(r["taken_at"][11:16])
                if filled and any(abs(minute - m) < 5 for m in actual):
                    continue
                if not filled:
                    actual.append(minute)
                key = minute if days == 1 else -(-minute // 5) * 5
                points[key] = dict({k: r[k] for k in r.keys()}, minute=minute, filled=filled)
        out += [points[k] for k in sorted(points)]
    return out
