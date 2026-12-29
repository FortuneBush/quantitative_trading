"""实时采集：快讯、持仓公告、盘面，几分钟一轮，结果写进 data/live/live.json，由 q_platform.web 展示。

    scripts/live.sh start | stop | status        # 在服务器上常驻（采集 + 界面）

* 快讯每 2 分钟、持仓股公告每 10 分钟、人气榜每 30 分钟；新闻联播、题材成分每天一次；
* 交易时段（9:15~15:05）独立线程滚动取全市场报价（持仓优先，约 3 分钟一轮），算实时情绪和题材热度，**只用于展示，不写入行情库**；
* 采集没开着的时段，另起进程用 5 分钟线补算当天和前几天的盘中走势（见 intraday.py）；
* 任何一个来源失败只记进状态，不影响其他部分。

只陈列事实和历史规律，不给买卖建议。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import atlas, brief, daily, groups, outlook, replay, store
from q_platform.sentiment import mood as moods
from q_platform.sentiment.tagging import KEY_LEVEL, Tagger, heating
from q_platform.universe.pool import PoolData

LOG = logging.getLogger(__name__)
EVERY = {"news": 120, "quotes": 60, "notices": 600, "hot": 1800, "clean": 300}
LIVE_DDL = """
CREATE TABLE IF NOT EXISTS sightings (id TEXT NOT NULL, source TEXT NOT NULL, first_seen TEXT NOT NULL, PRIMARY KEY (id, source));
CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, title TEXT NOT NULL, kind TEXT, published_at TEXT NOT NULL, first_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pulse (taken_at TEXT PRIMARY KEY, up_ratio REAL, median REAL, limit_up INTEGER, limit_down INTEGER, broken INTEGER, amount REAL);
CREATE TABLE IF NOT EXISTS pulse_bars (taken_at TEXT PRIMARY KEY, up_ratio REAL, median REAL, limit_up INTEGER, limit_down INTEGER, broken INTEGER, amount REAL);
"""


# ---- 采集 ------------------------------------------------------------------------

def _get(url: str, retries: int = 2, referer: str = "", budget: float = 30.0, **kw: Any) -> Any:
    """GET，带总时限：代理有时一点点地吐数据，单次读取不超时但整体要好几分钟。"""

    import requests

    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    for attempt in range(retries + 1):
        began = time.time()
        try:
            with requests.get(url, headers=headers, stream=True, **kw) as r:
                r.raise_for_status()
                body = b""
                for chunk in r.iter_content(8192):
                    body += chunk
                    if time.time() - began > budget:
                        raise requests.Timeout("超过 {:.0f} 秒".format(budget))
                r._content = body
                return r
        except requests.RequestException:
            if attempt == retries:
                raise
            time.sleep(1 + attempt)
    raise AssertionError("unreachable")


INDICES = {"sh000001": "上证指数", "sz399001": "深证成指", "sz399006": "创业板指", "sh000300": "沪深300", "sh000852": "中证1000", "sh000688": "科创50"}
BINS = [-0.095, -0.07, -0.05, -0.03, -0.0001, 0.0001, 0.03, 0.05, 0.07, 0.095]
BIN_LABELS = ["≤-9.5%", "-9.5~-7", "-7~-5", "-5~-3", "-3~0", "平", "0~3", "3~5", "5~7", "7~9.5", "≥9.5%"]


def parse_indices(text: str) -> List[Dict[str, Any]]:
    out = []
    for code, name in INDICES.items():
        found = re.search(r'hq_str_s_{}="([^"]*)"'.format(code), text)
        f = found.group(1).split(",") if found else []
        if len(f) >= 6 and float(f[1] or 0) > 0:
            out.append({"code": code, "name": name, "price": float(f[1]), "change": float(f[2]), "pct": float(f[3]) / 100})
    return out


def limit_prices(symbol: str, prev: float) -> Tuple[float, float]:
    """按板块算涨跌停价：创业板、科创板 20%，主板 10%（2026-07-06 起主板 ST 也是 10%）。四舍五入到分。"""

    rate = 0.2 if symbol.startswith(("30", "68")) else 0.1
    cents = prev * 100
    return int(cents * (1 + rate) + 0.5 + 1e-6) / 100, int(cents * (1 - rate) + 0.5 + 1e-6) / 100


def parse_quotes(text: str) -> List[Tuple]:
    """新浪批量报价：代码、名称、现价、昨收、开盘、最高、最低、涨停价、跌停价、成交额（元）、时间。"""

    out = []
    for line in text.split(";"):
        head, _, body = line.partition('="')
        f = body.strip('"\n ').split(",")
        symbol = head.strip()[-6:]
        if len(f) < 32 or not symbol.isdigit():
            continue
        try:
            opened, prev, price, high, low = (float(x) for x in f[1:6])
            if price <= 0 or prev <= 0:
                continue                                          # 停牌或尚无报价
            out.append((symbol, f[0], price, prev, opened, high, low) + limit_prices(symbol, prev) + (float(f[9]), "{} {}".format(f[30], f[31])))
        except ValueError:
            continue
    return out


QUOTE_COLUMNS = ["symbol", "name", "price", "prev", "open", "high", "low", "up", "down", "amount", "time"]


class QuoteFeed:
    """滚动报价：关注的股票优先，其余分批轮流取，到一批更新一批；某批失败时沿用它上一次的报价。"""

    def __init__(self, symbols: Sequence[str], first: Callable[[], Sequence[str]], size: int = 400, workers: int = 2,
                 get: Callable[..., Any] = _get) -> None:
        self.symbols, self.first, self.size, self.workers, self.get = list(symbols), first, size, workers, get
        self.rows: Dict[str, Tuple] = {}
        self.at: Dict[str, float] = {}
        self.lock = threading.Lock()
        self.failed = 0
        self.indices: List[Dict[str, Any]] = []

    def fetch_indices(self) -> None:
        try:
            r = self.get("https://hq.sinajs.cn/list=" + ",".join("s_" + c for c in INDICES), referer="https://finance.sina.com.cn", retries=1)
            r.encoding = "gbk"
            self.indices = parse_indices(r.text) or self.indices
        except Exception as exc:  # noqa: BLE001
            LOG.warning("指数报价失败: %s", str(exc)[:100])

    def fetch(self, part: Sequence[str]) -> bool:
        try:
            r = self.get("https://hq.sinajs.cn/list=" + ",".join(("sh" if s[0] == "6" else "sz") + s for s in part), referer="https://finance.sina.com.cn", retries=1)
            r.encoding = "gbk"
            rows = parse_quotes(r.text)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("一批报价失败: %s", str(exc)[:100])
            return False
        with self.lock:
            for row in rows:
                self.rows[row[0]], self.at[row[0]] = row, time.time()
        return True

    def cycle(self) -> None:
        watch = [s for s in self.first() if s[0] in "036"]
        rest = [s for s in self.symbols if s not in set(watch)]
        self.fetch_indices()
        if watch:
            self.fetch(watch)
        with ThreadPoolExecutor(self.workers) as pool:
            done = list(pool.map(self.fetch, [rest[i: i + self.size] for i in range(0, len(rest), self.size)]))
        self.failed = done.count(False)

    def snapshot(self, max_age: float) -> Tuple[pd.DataFrame, float]:
        """(报价表, 覆盖率)。超过 max_age 秒没更新的不用。"""

        now = time.time()
        with self.lock:
            rows = [r for s, r in self.rows.items() if now - self.at[s] <= max_age]
        frame = pd.DataFrame(rows, columns=QUOTE_COLUMNS).set_index("symbol")
        frame["pct"] = frame["price"] / frame["prev"] - 1
        return frame, len(frame) / max(1, len(self.symbols))

    def save(self, path: Path) -> None:
        with self.lock:
            body = json.dumps({"rows": list(self.rows.values()), "at": self.at, "indices": self.indices}, ensure_ascii=False)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(body, encoding="utf-8")
        temporary.replace(path)

    def restore(self, path: Path) -> None:
        """重启后先用上次的报价，不必等三分钟；取到新的会逐批覆盖。"""

        try:
            body = json.loads(path.read_text(encoding="utf-8"))
            self.rows = {r[0]: tuple(r) for r in body["rows"] if len(r) == len(QUOTE_COLUMNS)}
            self.at = {s: float(body["at"][s]) for s in self.rows}
            self.indices = body["indices"]
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as exc:
            LOG.warning("上次的报价读不出来，忽略：%s", str(exc)[:100])
            self.rows, self.at = {}, {}

    def run(self, active: Callable[[], bool], every: float) -> None:
        while True:
            began = time.time()
            missing = len(self.rows) < 0.95 * len(self.symbols)          # 收盘后启动时，也要把没取到的补齐
            if active() or missing:
                self.cycle()
            time.sleep(max(5.0, (60.0 if missing else every) - (time.time() - began)))


def pulse_of(q: pd.DataFrame) -> Dict[str, float]:
    plain = q[~q["name"].str.contains("ST|退|^N|^C(?=[\u4e00-\u9fa5])", regex=True)]
    up = plain["price"] >= plain["up"] - 0.0051
    return {"up_ratio": float((plain["pct"] > 0).mean()), "median": float(plain["pct"].median()), "limit_up": int(up.sum()),
            "limit_down": int((plain["price"] <= plain["down"] + 0.0051).sum()),
            "broken": int((~up & (plain["high"] >= plain["up"] - 0.0051)).sum()), "amount": float(q["amount"].sum()),
            "up_count": int((q["pct"] > 0).sum()), "down_count": int((q["pct"] < 0).sum()), "flat_count": int((q["pct"] == 0).sum()),
            "dist": np.bincount(np.searchsorted(BINS, q["pct"].to_numpy(), side="right"), minlength=len(BIN_LABELS)).tolist()}


def fetch_notices(symbols: Sequence[str]) -> List[Tuple[str, str, str, str, str]]:
    out = []
    for i in range(0, len(symbols), 40):
        body = _get("https://np-anotice-stock.eastmoney.com/api/security/ann", params={
            "sr": -1, "page_size": 60, "page_index": 1, "ann_type": "A", "client_source": "web", "stock_list": ",".join(symbols[i: i + 40])}).json()
        for x in body["data"]["list"]:
            title = x["title"].split(":", 1)[-1].split("：", 1)[-1]
            out.append((x["art_code"], x["codes"][0]["stock_code"], title, "、".join(c["column_name"] for c in x["columns"])[:40], x["display_time"][:19]))
    return out


def _key_telegraph(ak: Any) -> List[Tuple[str, str, str]]:
    f = ak.stock_info_global_cls(symbol="重点")
    return [(store._clean(r["标题"]), store._clean(r["内容"]), "{} {}".format(r["发布日期"], r["发布时间"])) for r in f.to_dict("records")]


def bounded(fetch: Callable[[], Any], budget: float) -> Any:
    """在限定时间内执行；超时就放弃等待（后台线程自行结束）。"""

    pool = ThreadPoolExecutor(1)
    job = pool.submit(fetch)
    pool.shutdown(wait=False)
    wait([job], timeout=budget)
    if not job.done():
        raise TimeoutError("超过 {:.0f} 秒没有返回".format(budget))
    return job.result()


SOURCES = dict(store.NEWS_SOURCES, **{"财联社重点": _key_telegraph})


def collect_news(conn: sqlite3.Connection, ak: Any, sources: Optional[Dict[str, Callable]] = None, budget: float = 25.0) -> Dict[str, Any]:
    """和 store.collect_news 一样入库，另外记录每条消息出现在哪些来源（多家同时报道的更重要）。"""

    cached: Dict[str, List[Tuple[str, str, str]]] = {}
    errors: Dict[str, str] = {}
    chosen = sources or SOURCES
    pool = ThreadPoolExecutor(len(chosen))                              # 只并行抓取，写库在下面串行
    jobs = {name: pool.submit(fetch, ak) for name, fetch in chosen.items()}
    pool.shutdown(wait=False)
    wait(jobs.values(), timeout=budget)                                 # 慢的来源这一轮就不要了，不拖住别人
    for name, job in jobs.items():
        try:
            if not job.done():
                raise TimeoutError("超过 {:.0f} 秒没有返回".format(budget))
            cached[name] = job.result()
        except Exception as exc:  # noqa: BLE001
            errors[name] = str(exc)[:100]
    result = store.collect_news(conn, ak, {n: (lambda _ak, rows=rows: rows) for n, rows in cached.items()})
    with conn:
        conn.executemany("INSERT OR IGNORE INTO sightings VALUES (?,?,?)",
                         [(store.news_key(t, c), n, store.stamp()) for n, rows in cached.items() for t, c, _ in rows if t or c])
    result.update({n: "失败：" + e for n, e in errors.items()})
    return result


# ---- 关注名单 ---------------------------------------------------------------------

def watch_list(paper_db: str = "data/paper.db", extra: str = "data/watchlist.txt") -> Dict[str, str]:
    """{代码: 来源}。来源：模拟盘持仓，或 data/watchlist.txt 里手工写的（每行一个代码，# 后面是备注）。"""

    out: Dict[str, str] = {}
    if Path(paper_db).exists():
        conn = sqlite3.connect("file:{}?mode=ro".format(Path(paper_db).as_posix()), uri=True)
        try:
            for symbol, side, shares in conn.execute("SELECT symbol, side, SUM(COALESCE(shares, 0)) FROM trades GROUP BY symbol, side"):
                out[symbol] = out.get(symbol, 0) + (shares if side in ("buy", "add") else -1e12 if side == "delisted" else -shares)  # type: ignore
        except sqlite3.OperationalError:
            out = {}
        finally:
            conn.close()
        out = {s: "模拟盘" for s, n in out.items() if n > 0.5}  # type: ignore
    if Path(extra).exists():
        for line in Path(extra).read_text(encoding="utf-8").splitlines():
            code = line.split("#")[0].strip()
            if len(code) == 6 and code.isdigit():
                out[code] = "自选"
    return out


# ---- 汇总 ------------------------------------------------------------------------

def built_at(clean: str) -> Optional[str]:
    """清洗库这一版是什么时候建好的；读不到（正在重建、文件不在）返回 None。"""

    try:
        conn = sqlite3.connect("file:{}?mode=ro".format(Path(clean).as_posix()), uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row else None


class Board:
    """一天只需加载一次的东西：题材成分、近 60 天走势（用来合并主线）、股票简称、昨日情绪。"""

    def __init__(self, clean: str, conn: sqlite3.Connection, cache: Optional[str] = None) -> None:
        self.built = built_at(clean)
        with PoolData(clean, cache_dir=cache) as data:
            calendar = data.calendar
            panel = moods.load_panel(data, calendar[calendar.index(data.last_date) - 330])
            flags = moods.limit_flags(panel)
            mood = moods.mood(panel, flags)
            mood["intraday"] = moods.day_moves(panel, flags)
            self.calendar, self.last_date = calendar, data.last_date
            self.names = {s: n for s, n in data.conn.execute(
                "SELECT symbol, name FROM raw.instruments WHERE asset_type = 'stock' AND COALESCE(source, '') != 'baostock_delisted'") if s[0] in "036"}
            tail = mood.iloc[-atlas.DAYS:]                                # 总览页"近期"用的序列和指数收盘
            self.mood_tail: Dict[str, List[Any]] = {k: [None if v != v else float(v) for v in tail[k]] for k in ("temperature", "limit_up", "limit_down", "amount")}
            self.mood_tail["dates"] = [str(d) for d in tail.index]
            self.index_tail: Dict[str, Dict[str, List[Any]]] = {}
            for code in INDICES:
                try:
                    rows = data.conn.execute("SELECT trade_date, close FROM raw.index_bars WHERE index_code = ? AND trade_date <= ? AND close > 0 "
                                             "ORDER BY trade_date DESC LIMIT ?", (code[2:], data.last_date, atlas.DAYS + 1)).fetchall()[::-1]
                except sqlite3.Error:
                    rows = []
                if rows:
                    self.index_tail[code[2:]] = {"dates": [r[0] for r in rows], "close": [float(r[1]) for r in rows]}
            try:                                                          # 大盘页一天算一次的部分；算不出来不影响别的
                self.atlas: Optional[atlas.Atlas] = atlas.build(data, conn, panel, store.now().strftime("%Y-%m-%d"))
            except Exception:  # noqa: BLE001
                LOG.exception("大盘全景加载失败")
                self.atlas = None
        self.temperature = float(mood["temperature"].iloc[-1])
        self.streak = dict(zip(panel.symbols, flags["streak"][-1]))
        self.amount20 = float(mood["amount"].tail(20).mean())
        self.mood_days: Optional[pd.DataFrame] = None                 # 明日参考用的情绪历史（2010 年以来），顺手补上最近的日子、给到期的判断对答案
        self.study: Optional[Dict[str, Any]] = None
        try:
            outlook.save_mood(conn, mood, tail=60)
            outlook.settle(conn)
            self.mood_days, self.study = outlook.load_mood(conn), outlook.load_study(Path(clean).with_name("sentiment"))
        except Exception:  # noqa: BLE001
            LOG.exception("明日参考的历史数据加载失败")
        _, members, names = store.members_on(conn, store.now().strftime("%Y-%m-%d"))
        matrix, keys = groups.member_matrix(members, panel.symbols)
        keep = [i for i in range(len(keys)) if 8 <= (matrix[i] & flags["ok"][-1]).sum() <= 400]
        self.symbols, self.matrix = panel.symbols, matrix[keep]
        self.themes = [names[keys[i]] for i in keep]
        ret = groups.theme_features(panel, flags, self.matrix)["ret1"][-60:]
        self.moves = ret - np.nanmean(ret, axis=1, keepdims=True)
        self.tagger = Tagger(self.names, self.themes)
        self.day = store.now().date()

    def today(self, q: pd.DataFrame) -> Dict[str, float]:
        """今天各项情绪数的估算（清洗库里还没有今天时用）。样本按简称剔除 ST 和新股，和库里的口径略有出入。"""

        plain = q[~q["name"].str.contains(atlas.SPECIAL, regex=True)]
        up = (plain["price"] >= plain["up"] - 0.0051).to_numpy()
        broken = ~up & (plain["high"] >= plain["up"] - 0.0051).to_numpy()
        streak = pd.Series(self.streak, dtype="float64").reindex(plain.index).fillna(0).to_numpy()
        pct = plain["pct"].to_numpy(dtype="float64")
        prior = pct[(streak > 0) & np.isfinite(pct)]                  # 昨天涨停的那些股票今天的涨跌
        opened = plain["open"].to_numpy(dtype="float64")
        with np.errstate(invalid="ignore", divide="ignore"):
            moved = (plain["price"].to_numpy(dtype="float64") / opened - 1)[opened > 0]
        ups, breaks, amount = int(up.sum()), int(broken.sum()), float(q["amount"].sum())
        return {"up_ratio": float((pct > 0).mean()), "median_ret": float(np.nanmedian(pct)), "limit_up": float(ups),
                "limit_down": float((plain["price"] <= plain["down"] + 0.0051).sum()), "broken": float(breaks),
                "seal_rate": ups / (ups + breaks) if ups + breaks else float("nan"), "height": float((streak[up] + 1).max()) if ups else 0.0,
                "chain": float(((streak[up] + 1) >= 2).sum()), "premium": float(prior.mean()) if len(prior) >= 3 else float("nan"),
                "turnover": amount / self.amount20 if self.amount20 > 0 else float("nan"), "amount": amount, "temperature": float("nan"),
                "intraday": float(np.nanmedian(moved)) if len(moved) else float("nan")}

    def hot(self, q: pd.DataFrame, count: int = 12) -> List[Dict[str, Any]]:
        """实时题材：成分平均涨幅排序，同一主线合并。"""

        f = q.reindex(self.symbols)
        pct, up = f["pct"].to_numpy(), (f["price"] >= f["up"] - 0.0051).to_numpy(dtype=bool)
        ok = np.isfinite(pct)
        size = (self.matrix & ok).sum(1)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = (self.matrix * np.nan_to_num(np.clip(pct, -0.3, 0.3))).sum(1) / size
        order = [i for i in np.argsort(-np.nan_to_num(mean, nan=-9)) if size[i] >= 8]
        out = []
        for i, same in daily.main_lines(order, self.matrix, up, count, moves=self.moves):
            inside = np.where(self.matrix[i] & ok)[0]
            lead = sorted(inside, key=lambda c: (not up[c], -(self.streak.get(self.symbols[c], 0) if up[c] else 0), -pct[c]))[:3]
            out.append({"name": self.themes[i], "pct": float(mean[i]), "limits": int((self.matrix[i] & up).sum()), "count": int(size[i]),
                        "leaders": [(self.symbols[c], str(f["name"].iloc[c]), float(pct[c])) for c in lead],
                        "same": [self.themes[j] for j in same if mean[j] > 0.6 * mean[i]][:4] if mean[i] > 0 else []})
        return out


def tagged_news(conn: sqlite3.Connection, tagger: Tagger, since: str, watch: Dict[str, str]) -> List[Dict[str, Any]]:
    seen: Dict[str, List[str]] = {}
    for key, source in conn.execute("SELECT id, source FROM sightings"):
        seen.setdefault(key, []).append(source)
    out: List[Dict[str, Any]] = []
    by_title: Dict[str, Dict[str, Any]] = {}
    for key, source, when, title, content in conn.execute(
            "SELECT id, source, published_at, title, content FROM news WHERE published_at >= ? ORDER BY published_at DESC", (since,)):
        origins = seen.get(key, [source])
        media = {s.replace("重点", "") for s in origins}
        same = by_title.get(re.sub(r"[\W_]+", "", title))
        if same is not None:                                                # 不同来源正文不同但标题相同：合并来源
            extra = media - set(same["sources"])
            same["sources"] = sorted(media | set(same["sources"]))
            same["importance"] += min(2, len(extra))
            continue
        tag = tagger.tag(title, content, flagged="财联社重点" in origins, sources=len(media))
        mine = [s for s in tag.symbols if s in watch]
        out.append({"id": key, "time": when, "title": title, "content": content, "sources": sorted(media), "importance": tag.importance + (3 if mine else 0),
                    "tone": tag.tone, "symbols": tag.symbols, "themes": tag.themes, "mine": mine})
        by_title[re.sub(r"[\W_]+", "", title)] = out[-1]
    return out


def alerts(news: List[Dict[str, Any]], notices: List[Tuple], q: Optional[pd.DataFrame], pulse: Optional[Dict[str, float]], watch: Dict[str, str],
           names: Dict[str, str], temperature: float, now: datetime) -> List[Tuple[str, str, str]]:
    """需要留意的事：(级别 high / info, 标题, 说明)。只陈述事实和历史规律。"""

    out: List[Tuple[str, str, str]] = []
    label = lambda s: "{}（{}）".format(names.get(s, s), s)  # noqa: E731
    if q is not None:
        for s in watch:
            if s not in q.index:
                continue
            r = q.loc[s]
            if r["price"] <= r["down"] + 0.0051:
                out.append(("high", label(s) + " 跌停", "现价 {:.2f}，跌停时可能卖不出".format(r["price"])))
            elif r["price"] >= r["up"] - 0.0051:
                out.append(("info", label(s) + " 涨停", "现价 {:.2f}".format(r["price"])))
            elif abs(r["pct"]) >= 0.05:
                out.append(("high" if r["pct"] < 0 else "info", "{} {:+.1%}".format(label(s), r["pct"]), "单日波动超过 5%"))
    recent = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    for n in news:
        if n["mine"] and n["time"] >= recent and len(n["symbols"]) <= 5:
            tone = "偏空" if n["tone"] < 0 else "偏多" if n["tone"] > 0 else "中性"
            out.append(("high" if n["tone"] < 0 else "info", "持仓相关快讯（{}）：{}".format(tone, "、".join(label(s) for s in n["mine"][:3])),
                        "{} {}".format(n["time"][11:16], n["title"])))
    for _, symbol, title, kind, when, tone in notices:
        if when >= (now - timedelta(days=2)).strftime("%Y-%m-%d") and tone <= -4:
            out.append(("high", "{} 公告".format(label(symbol)), "{} {}".format(when[5:16], title)))
    if pulse:
        if pulse["up_ratio"] < 0.2:
            out.append(("high", "普跌：只有 {:.0%} 的股票上涨".format(pulse["up_ratio"]), "跌停 {} 家".format(pulse["limit_down"])))
        if temperature >= 60 and pulse["up_ratio"] > 0.6:
            out.append(("info", "情绪偏热", "昨日情绪 {:.0f} 度。历史上这种时候次日开盘追最热板块，5 天平均跑输其他板块 0.76%".format(temperature)))
    return out


# ---- 常驻循环 ---------------------------------------------------------------------

def in_session(now: datetime, calendar: Sequence[str]) -> bool:
    clock = now.strftime("%H:%M")
    return now.strftime("%Y-%m-%d") in calendar and ("09:15" <= clock <= "11:35" or "12:58" <= clock <= "15:05")


def jsonable(view: Dict[str, Any]) -> Dict[str, Any]:
    """整理成界面用的 JSON：时间转字符串，NaN 转 null，股票代码配上简称。"""

    names = view["names"]
    label = lambda codes: [{"symbol": s, "name": names.get(s, s)} for s in codes]  # noqa: E731

    def clean(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: clean(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v]
        if isinstance(v, (float, np.floating)):
            return round(float(v), 6) if np.isfinite(v) else None
        return int(v) if isinstance(v, np.integer) else v

    out = {k: v for k, v in view.items() if k not in ("names", "now", "news")}
    out["at"] = view["now"].strftime("%Y-%m-%d %H:%M:%S")
    out["alerts"] = [dict(zip(("level", "title", "detail"), a)) for a in view["alerts"]]
    out["heating"] = [dict(zip(("name", "count", "ratio"), h)) for h in view["heating"][:15]]
    out["hot"] = [dict(t, leaders=[dict(zip(("symbol", "name", "pct"), x)) for x in t["leaders"]]) for t in view["hot"]]
    out["watch"] = [dict(w, notices=[dict(zip(("time", "title"), n)) for n in w["notices"]]) for w in view["watch"]]
    out["news"] = [dict(n, symbols=label(n["symbols"][:6]), key=n["importance"] >= KEY_LEVEL,
                        content=re.sub(r"^【[^】]*】", "", n["content"]).strip()[:600]) for n in view["news"][:400]]
    return clean(out)


class Live:
    def __init__(self, conn: sqlite3.Connection, clean: str, out: Path, ak: Any, cache: Optional[str] = None, db: str = "data/sentiment.db") -> None:
        self.conn, self.clean, self.out, self.ak, self.cache, self.db = conn, clean, out, ak, cache, db
        conn.executescript(LIVE_DDL)
        self.board = Board(clean, conn, cache)
        self.last: Dict[str, float] = {}
        self.status: Dict[str, str] = {}
        self.feed = QuoteFeed(sorted(self.board.names), lambda: sorted(watch_list()))
        self.feed.restore(out / "quotes.json")
        self.quotes: Optional[pd.DataFrame] = None
        self.coverage = 0.0
        self.pulse: Optional[Dict[str, float]] = None
        self.filler: Optional[subprocess.Popen] = None
        self.atlas_key: Optional[Tuple[str, str]] = None
        self.atlas_view: Optional[Dict[str, Any]] = None              # 最近一次的全市场汇总（不含个股），总览页的归纳用
        self.replay_board: Any = None                                 # 已经补过历史收盘的那一版日终数据
        self.outlook_key: Any = None
        self.outlook_view: Optional[Dict[str, Any]] = None            # 明日参考：最近一次算出来的判断
        self.fill_tries: Dict[str, int] = {}

    def _run(self, name: str, label: str, job: Callable[[], Any]) -> None:
        began = store.now().strftime("%H:%M")
        try:
            note = job()
            self.status[label] = "{} 正常{}".format(began, "（{}）".format(note) if note else "")
        except Exception as exc:  # noqa: BLE001 - 单个来源失败不影响其他
            self.status[label] = "{} 失败".format(began)
            LOG.warning("%s 失败: %s", label, str(exc)[:200])
            self.last[name] = time.time() - EVERY.get(name, 0) * 2 / 3            # 过三分之一个周期就重试
        else:
            self.last[name] = time.time()
        self.publish()

    def due(self, name: str) -> bool:
        return time.time() - self.last.get(name, 0) >= EVERY[name]

    def _news(self) -> str:
        got = collect_news(self.conn, self.ak)
        bad = [k for k, v in got.items() if isinstance(v, str)]
        if len(bad) == len(got):
            raise RuntimeError("所有快讯来源都失败")
        return "新增 {} 条{}".format(sum(v for v in got.values() if not isinstance(v, str)), "，{}失败".format("、".join(bad)) if bad else "")

    def _quotes(self) -> str:
        trading = in_session(store.now(), self.board.calendar)
        q, self.coverage = self.feed.snapshot(900 if trading else 12 * 86400)                 # 收盘后、周末和长假显示最后一次的盘面
        if q.empty:
            raise RuntimeError("还没有取到报价")
        self.quotes = q
        note = "{} 只".format(len(q)) + ("，{} 批失败".format(self.feed.failed) if self.feed.failed else "")
        if self.coverage < 0.8:
            self.pulse = None
            return note + "，不足八成，暂不统计全市场"
        self.pulse = pulse_of(q)
        self.out.mkdir(parents=True, exist_ok=True)
        self.feed.save(self.out / "quotes.json")
        self._atlas(q)
        self._outlook(q)
        if trading:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO pulse VALUES (?,?,?,?,?,?,?)", (store.stamp(),) + tuple(
                    self.pulse[k] for k in ("up_ratio", "median", "limit_up", "limit_down", "broken", "amount")))
        return note

    def _atlas(self, q: pd.DataFrame) -> None:
        """大盘页的数据（data/live/atlas.json）：报价没变就不重写；算不出来不影响盘面统计。"""

        board = getattr(self.board, "atlas", None)
        key = (str(q["time"].max()), "{} {}".format(self.board.day, len(q)))
        if board is None or key == self.atlas_key:
            return
        try:
            snapshot = board.snapshot(q, store.now())
            body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            temporary = self.out / "atlas.json.tmp"
            temporary.write_text(body, encoding="utf-8")
            temporary.replace(self.out / "atlas.json")
            self.atlas_key, self.atlas_view = key, {k: v for k, v in snapshot.items() if k != "stocks"}
        except Exception:  # noqa: BLE001
            LOG.exception("大盘全景计算失败")
            return
        self._replay(board, snapshot)

    def _outlook(self, q: pd.DataFrame) -> None:
        """明日参考（见 outlook.py）：报价或日终数据变了才重算；收盘后的第一版记下来，留着对答案。算不出来不影响别的。"""

        board = self.board
        quote_time = str(q["time"].max())
        key = (quote_time, len(q), getattr(board, "built", None))
        if key == getattr(self, "outlook_key", None):
            return
        try:
            day, history = quote_time[:10], getattr(board, "mood_days", None)
            head = {"for": outlook.following(board.calendar, day), "made_on": day, "final": quote_time[11:16] >= "15:00", "quote_time": quote_time}
            if history is None or history.empty:
                view = dict(head, available=False, reason="还没有历史情绪数据：在服务器上运行一次 python -m q_platform.sentiment outlook")
            else:
                missing = [d for d in board.calendar if history.index[-1] < d < day]
                if missing:
                    view = dict(head, available=False, reason="清洗库停在 {}，缺 {} 的行情，今天的情绪和相似日暂时算不了".format(history.index[-1], "、".join(d[5:] for d in missing)))
                else:
                    view = outlook.compose(history, None if day <= history.index[-1] else board.today(q), day, head["for"], head["final"], quote_time)
            now = store.now()
            outlook.record(self.conn, view, store.stamp(now), now.strftime("%Y-%m-%d %H:%M") < view["for"] + " 09:15")
            self.outlook_key, self.outlook_view = key, view
        except Exception:  # noqa: BLE001
            LOG.exception("明日参考计算失败")

    def _replay(self, board: Any, snapshot: Dict[str, Any]) -> None:
        """星图的复盘（data/live/replay/，见 replay.py）：这一版报价落在某个时点上就记下来；换了一版日终数据后补一次历史收盘。出错不影响别的。"""

        folder = self.out / "replay"
        try:
            if getattr(self, "replay_board", None) is not board:
                for day, symbols, pct, amount in getattr(board, "closes", lambda: [])():
                    replay.record(folder, day, "15:00", symbols, pct, amount, source="close")
                self.replay_board = board
            mark, stocks = replay.mark_of(str(snapshot.get("quote_time", ""))), snapshot.get("stocks")
            if mark and stocks:
                replay.record(folder, snapshot["day"], mark, stocks["symbol"], stocks["pct"], stocks["amount"])
        except Exception:  # noqa: BLE001
            LOG.exception("复盘快照保存失败")

    def _brief(self, hot: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """总览页的归纳：今天和近期的盘面各几句话（见 brief.py）。还没有全市场汇总、或生成出错时为空。"""

        snapshot = getattr(self, "atlas_view", None)
        if snapshot is None:
            return None
        try:
            return brief.build(snapshot, self.pulse, hot, getattr(self.board, "mood_tail", None), self.feed.indices, getattr(self.board, "index_tail", {}))
        except Exception:  # noqa: BLE001
            LOG.exception("归纳生成失败")
            return None

    def _notices(self) -> str:
        rows = fetch_notices(sorted(watch_list()))
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO notices VALUES (?,?,?,?,?,?)", [r + (store.stamp(),) for r in rows])
        return ""

    def _hot(self) -> str:
        """人气榜只取排名接口，简称用自己的（见 store.fetch_hot）；最多等 20 秒，不拖慢快讯。"""

        rows = bounded(store.fetch_hot, 20)
        return "{} 只".format(store.collect_hot(self.conn, self.board.names, lambda: rows))

    def _daily(self, now: datetime) -> None:
        """每天一次的：21 点后的新闻联播，18 点后的题材成分快照。"""

        today = now.strftime("%Y-%m-%d")
        if now.hour >= 21 and self.last.get("cctv_day") != today:                 # type: ignore[comparison-overlap]
            self._run("cctv", "新闻联播", lambda: "{} 天".format(store.collect_cctv(self.conn, self.ak, store.recent_days(3, now))["days"]))
            self.last["cctv_day"] = today                                        # type: ignore[assignment]
        if now.hour >= 18 and not self.conn.execute("SELECT 1 FROM snapshots WHERE day = ?", (today,)).fetchone() and self.last.get("theme_day") != today:  # type: ignore
            from q_platform.sentiment import industry

            self._run("themes", "题材成分", lambda: "{pairs} 条".format(**store.record_members(self.conn, store.fetch_members(), today, industry.all_names(self.conn))))
            self.last["theme_day"] = today                                       # type: ignore[assignment]

    def _fill(self, now: datetime) -> None:
        """最近 5 个交易日的走势有缺口就另起进程补算；一小时最多一次，一天最多三次。"""

        from q_platform.sentiment import intraday

        label = "走势补算"
        if self.filler is not None:
            code = self.filler.poll()
            if code is None:
                return
            self.filler = None
            self.status[label] = "{} {}".format(now.strftime("%H:%M"), "失败" if code else "正常")
        today = now.strftime("%Y-%m-%d")
        if time.time() - self.last.get("fill", 0) < 3600 or self.fill_tries.get(today, 0) >= 3 or not (self.out / "quotes.json").exists():
            return
        days = [d for d in self.board.calendar if d < today or (d == today and now.strftime("%H:%M") >= "09:45")][-5:]
        if not intraday.missing_days(self.conn, days, now):
            return
        self.last["fill"] = time.time()
        self.fill_tries = {today: self.fill_tries.get(today, 0) + 1}
        with (self.out / "fill.log").open("ab") as log:
            self.filler = subprocess.Popen([sys.executable, "-m", "q_platform.sentiment", "--db", self.db, "--clean", self.clean, "fill"], stdout=log, stderr=log)
        self.status[label] = "{} 进行中".format(now.strftime("%H:%M"))

    def view(self, now: datetime) -> Dict[str, Any]:
        watch = watch_list()
        news = tagged_news(self.conn, self.board.tagger, (now - timedelta(hours=36)).strftime("%Y-%m-%d %H:%M:%S"), watch)
        cut, start = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"), (now - timedelta(hours=27)).strftime("%Y-%m-%d %H:%M:%S")
        recent: Dict[str, int] = {}
        before: Dict[str, int] = {}
        for n in news:
            for t in n["themes"]:
                if n["time"] >= cut:
                    recent[t] = recent.get(t, 0) + 1
                elif n["time"] >= start:
                    before[t] = before.get(t, 0) + 1
        began = self.conn.execute("SELECT MIN(first_seen) FROM sightings").fetchone()[0]
        span = (now.replace(tzinfo=None) - datetime.strptime(began, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600 - 3 if began else 0
        notices = []
        for row in self.conn.execute("SELECT id, symbol, title, kind, published_at FROM notices WHERE published_at >= ? ORDER BY published_at DESC",
                                     ((now - timedelta(days=10)).strftime("%Y-%m-%d"),)):
            if row[1] in watch:
                notices.append(row + (self.board.tagger.tag(row[2], "").tone,))
        q = self.quotes
        hot: List[Dict[str, Any]] = []
        if q is not None and self.pulse:
            try:
                hot = self.board.hot(q)
            except Exception:  # noqa: BLE001 - 盘面算不出来时快讯照常更新
                LOG.exception("实时题材计算失败")
                self.status["题材"] = "计算失败"
        rows = []
        for s, origin in watch.items():
            has = q is not None and s in q.index
            rows.append({"symbol": s, "name": self.board.names.get(s, s), "from": origin, "price": float(q.loc[s, "price"]) if has else None,
                         "pct": float(q.loc[s, "pct"]) if has else float("nan"), "notices": [(n[4], n[2]) for n in notices if n[1] == s][:2]})
        rows.sort(key=lambda r: -abs(r["pct"]) if r["pct"] == r["pct"] else 1)
        heat = heating(recent, before, 3, min(24.0, max(0.0, span)))
        look = getattr(self, "outlook_view", None)
        if look is not None:                                             # 消息面只列事实：收盘后算今天收盘以来的，盘中算上一个收盘以来的
            since = "{} 15:00:00".format(look["made_on"] if look.get("final") else getattr(self.board, "last_date", look["made_on"]))
            look = dict(look, news=outlook.digest(news, since, heat), record=outlook.recorded(self.conn, 40), study=getattr(self.board, "study", None))
        return {"now": now, "temperature": self.board.temperature, "pulse": self.pulse, "names": self.board.names, "news": news, "outlook": look,
                "quote_time": None if q is None else datetime.strptime(q["time"].max(), "%Y-%m-%d %H:%M:%S").strftime("%m-%d %H:%M"),
                "hot": hot, "heating": heat, "watch": rows,
                "alerts": alerts(news, notices, q, self.pulse, watch, self.board.names, self.board.temperature, now), "status": dict(self.status),
                "indices": self.feed.indices, "bins": BIN_LABELS, "coverage": self.coverage, "brief": self._brief(hot)}

    def step(self, now: Optional[datetime] = None) -> None:
        now = now or store.now()
        stale = self.board.day != now.date() and now.hour >= 8
        if not stale and self.due("clean"):                             # 晚上数据更新完，清洗库换了一版：马上用新的，不等第二天早上
            self.last["clean"] = time.time()
            stale = built_at(self.clean) not in (None, getattr(self.board, "built", None))
        if stale:
            self.board = Board(self.clean, self.conn, self.cache)
        if self.due("news"):
            self._run("news", "快讯", self._news)
        if self.due("quotes"):
            self._run("quotes", "盘面", self._quotes)
        if self.due("notices"):
            self._run("notices", "公告", self._notices)
        if self.due("hot"):
            self._run("hot", "人气榜", self._hot)
        self._daily(now)
        self._fill(now)
        self.publish()

    def publish(self) -> None:
        """每完成一项就更新网页，慢的来源不会让整页停在旧内容上。"""

        view = self.view(store.now())
        self.out.mkdir(parents=True, exist_ok=True)
        body = self.out / "live.json.tmp"
        body.write_text(json.dumps(jsonable(view), ensure_ascii=False), encoding="utf-8")
        body.replace(self.out / "live.json")
        (self.out / "heartbeat.json").write_text(json.dumps({"at": store.stamp(), "status": self.status}, ensure_ascii=False), encoding="utf-8")


def run(db: str, clean: str, out: Path, once: bool = False, cache: Optional[str] = None) -> None:
    import akshare as ak  # type: ignore

    from q_platform.data.transport import limited_http

    from q_platform.guard import Guard

    conn = store.connect(db)
    watch = Guard(Path.cwd(), "live")                                      # 顺便守着界面和自动更新
    with limited_http(120, timeout=(10, 25)):
        live = Live(conn, clean, out, ak, cache, db)
        if not once:
            threading.Thread(target=live.feed.run, args=(lambda: in_session(store.now(), live.board.calendar), 180.0), daemon=True).start()
        while True:
            began = time.time()
            try:
                live.step()
            except Exception:  # noqa: BLE001 - 常驻进程不能因一次异常退出
                LOG.exception("本轮失败")
                if once:
                    raise
            if once:
                return
            try:
                watch.check()
            except Exception:  # noqa: BLE001
                LOG.exception("守护检查失败")
            time.sleep(max(5.0, 30.0 - (time.time() - began)))
