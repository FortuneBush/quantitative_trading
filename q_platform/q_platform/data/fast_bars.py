"""沪深股票日线的快速增量通道：用 baostock 按股票取最近几天，代替新浪的"整段历史重下"。

    python -m q_platform.data.fast_bars --end 2026-12-21

一次请求同时得到开高低收、成交量额、换手率、昨收价和当天的 ST 标记，全市场约 15 分钟（新浪通道要十几个小时）。

写库前每只股票都要过关，任何一条不满足就整只跳过、不写，留给 ``backfill``（新浪）处理：

* 重叠核对：多取库里已有的最近两个交易日，价格和成交量必须与库里（新浪）一致；
* 除权识别：昨收价与前一天收盘价不一致就是除权，向新浪取新的复权因子，且因子变化要与昨收价的变化吻合；
  没有除权的日子沿用上一个因子。

北交所、ETF 和还没有任何行情的新股不在范围内，仍由 ``backfill`` 采集。

baostock 明确拒绝这台机器时（黑名单，2026-12-29 出现过一次：取到 3000 只以后全部被拒）立刻停手，退出码 4：
剩下的不再一只一只去试，也不重新登录——那样只是对着一扇关上的门敲几千次。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)

FIELDS = "date,open,high,low,close,preclose,volume,amount,turn,tradestatus,isST"
PRICE_TOL = 0.006                 # 报价精度是 0.01 元
VOLUME_TOL = 0.001
FACTOR_TOL = 0.01                 # 复权因子变化与昨收价变化的容许偏差
SHARE_TOL = 0.002                 # 换手率反推的流通股本与上一日相差这么点以内，视为舍入误差，沿用上一日
OVERLAP = 2


@dataclass
class Stored:
    """库里某只股票最近的状态。"""

    bars: List[Tuple[str, float, float, float, float, float]]      # 最近几天 date, open, high, low, close, volume（升序）
    factor: float
    share: Optional[float]
    st_end: Optional[str]                                          # baostock ST 覆盖到哪天


@dataclass
class Plan:
    bars: List[tuple] = field(default_factory=list)                # date, o, h, l, c, volume, amount, turnover, share
    ex_days: List[Tuple[str, float]] = field(default_factory=list)  # 除权日、因子应有的倍数
    st: List[Tuple[str, bool]] = field(default_factory=list)
    problem: str = ""


def _f(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def plan(rows: Sequence[Sequence[str]], stored: Stored) -> Plan:
    """由 baostock 的原始行和库里状态，得到要写入的内容；有疑点时只填 problem。"""

    out = Plan()
    known = {b[0]: b for b in stored.bars}
    last_day = stored.bars[-1][0]
    checked = 0
    previous: Optional[float] = None                               # 前一行收盘价（停牌日 baostock 给的是停牌前收盘价）
    share = stored.share
    for day, o, h, l, c, pre, volume, amount, turn, status, st in rows:
        values = [_f(x) for x in (o, h, l, c, volume)]
        traded = status == "1" and None not in values and values[4] > 0 and values[3] > 0
        if stored.st_end is None or day > stored.st_end:
            out.st.append((day, st == "1"))
        if day in known:
            mine = known[day][1:]
            if not traded:
                return Plan(problem="{} 库里有成交、baostock 没有".format(day))
            if max(abs(a - b) for a, b in zip(values[:4], mine[:4])) > PRICE_TOL or \
                    abs(values[4] - mine[4]) > VOLUME_TOL * max(mine[4], 1) + 100:
                return Plan(problem="{} 与库里不一致".format(day))
            checked += 1
        elif day > last_day:
            preclose = _f(pre)
            if traded:
                if min(values[:4]) <= 0 or values[1] < max(values[0], values[3]) - PRICE_TOL or \
                        values[2] > min(values[0], values[3]) + PRICE_TOL:
                    return Plan(problem="{} 开高低收矛盾".format(day))
                if previous is None or not preclose:
                    return Plan(problem="{} 缺昨收价".format(day))
            if previous and preclose and abs(preclose - previous) > PRICE_TOL:
                out.ex_days.append((day, previous / preclose))
            if traded:
                rate = (_f(turn) or 0.0) / 100.0
                implied = values[4] / rate if rate > 0 else None
                if implied and (not share or abs(implied / share - 1) > SHARE_TOL):
                    share = implied
                out.bars.append((day, *values[:4], values[4], _f(amount), rate if rate > 0 else None, share))
        previous = values[3] if values[3] else previous
    if checked < min(OVERLAP, len(stored.bars)):
        return Plan(problem="重叠日只核对到 {} 天".format(checked))
    return out


def factors_for(result: Plan, stored: Stored, events: Optional[Sequence[Tuple[str, float]]]) -> List[Tuple[str, float]]:
    """每个新交易日的后复权因子。events：新浪的除权因子（有除权时才需要），升序。"""

    if not result.ex_days:
        return [(b[0], stored.factor) for b in result.bars]

    def at(day: str) -> Optional[float]:
        value = None
        for when, factor in events or []:
            if when <= day:
                value = factor
        return value

    base = at(stored.bars[-1][0])
    if base is None or abs(base / stored.factor - 1) > 1e-3:
        raise ValueError("新浪因子与库里的旧因子接不上")
    before = stored.factor
    for day, ratio in result.ex_days:
        now = at(day)
        if now is None or abs(now / before / ratio - 1) > FACTOR_TOL:
            raise ValueError("{} 除权：昨收价要求因子 ×{:.4f}，新浪给出 ×{:.4f}".format(day, ratio, (now or 0) / before))
        before = now
    return [(b[0], float(at(b[0]))) for b in result.bars]


def load_stored(conn: sqlite3.Connection, symbol: str) -> Optional[Stored]:
    bars = conn.execute("SELECT trade_date, open, high, low, close, volume, outstanding_share FROM daily_bars "
                        "WHERE symbol = ? AND volume > 0 ORDER BY trade_date DESC LIMIT ?", (symbol, OVERLAP)).fetchall()[::-1]
    if not bars:
        return None
    factor = conn.execute("SELECT hfq_factor FROM adj_factors WHERE symbol = ? AND trade_date = ?",
                          (symbol, bars[-1][0])).fetchone()
    if not factor or not factor[0]:
        return None
    st = conn.execute("SELECT MAX(end_date) FROM st_coverage WHERE symbol = ? AND source = 'baostock'", (symbol,)).fetchone()
    return Stored([b[:6] for b in bars], float(factor[0]), bars[-1][6], st[0] if st else None)


def write(conn: sqlite3.Connection, symbol: str, result: Plan, factors: Sequence[Tuple[str, float]],
          calendar: Sequence[str]) -> None:
    from .reference import write_st_rows

    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO daily_bars(symbol, trade_date, open, high, low, close, volume, amount, turnover_rate, "
            "outstanding_share) VALUES (?,?,?,?,?,?,?,?,?,?)", [(symbol,) + tuple(b) for b in result.bars])
        conn.executemany("INSERT OR REPLACE INTO adj_factors(symbol, trade_date, hfq_factor) VALUES (?,?,?)",
                         [(symbol, d, f) for d, f in factors])
    write_st_rows(conn, symbol, result.st, "baostock", calendar)


_SESSION: Any = None
_DENIED = ""                      # 这个工作进程被数据源拒绝过：之后的请求不再发出去


def _open_session(bs: Any = None) -> None:
    global _SESSION, _DENIED
    from .reference import Denied, _Session, route_baostock_via_proxy

    if bs is None:
        import baostock as bs  # type: ignore

        route_baostock_via_proxy()
    _SESSION, _DENIED = _Session(bs), ""
    try:
        _SESSION.login()
    except Denied as exc:
        _DENIED = str(exc)[:120]


def _fetch(job: Tuple[str, str, str]) -> Tuple[str, List[List[str]], str]:
    global _DENIED
    from .reference import _bs_code, is_denied

    symbol, start, end = job
    if _DENIED:
        return symbol, [], _DENIED
    try:
        return symbol, _SESSION.rows("query_history_k_data_plus", _bs_code(symbol), FIELDS, start_date=start, end_date=end,
                                     frequency="d", adjustflag="3"), ""
    except Exception as exc:  # noqa: BLE001
        if is_denied(exc):
            _DENIED = str(exc)[:120]
        return symbol, [], str(exc)[:120]


def _sina_events(symbol: str) -> List[Tuple[str, float]]:
    from .akshare_fetcher import AkShareFetcher

    frame = AkShareFetcher().fetch_factor_events(symbol)
    return [(d, float(f)) for d, f in zip(frame["trade_date"], frame["hfq_factor"])]


def update(db_path: str, end: str, *, symbols: Optional[Sequence[str]] = None, workers: int = 3,
           results: Optional[Any] = None, events: Callable[[str], List[Tuple[str, float]]] = _sina_events) -> Dict[str, Any]:
    """results：测试时直接给出 [(symbol, rows, error)]，不访问网络。"""

    from .reference import _bs_code, connect, is_denied, trading_days

    conn = connect(db_path)
    summary: Dict[str, Any] = {"stocks": 0, "bars": 0, "ex_dividend": 0, "unchanged": 0, "skipped": {}, "denied": "", "left": 0}
    try:
        calendar = trading_days(conn)
        names = symbols or [r[0] for r in conn.execute(
            "SELECT symbol FROM instruments WHERE asset_type = 'stock' AND COALESCE(source, '') != 'baostock_delisted' ORDER BY symbol")]
        state = {s: load_stored(conn, s) for s in names if _bs_code(s)}
        state = {s: v for s, v in state.items() if v and v.bars[-1][0] < end}
        jobs = []
        for s, v in state.items():
            start = v.bars[0][0]
            if v.st_end and v.st_end < start:
                start = (date.fromisoformat(v.st_end) + timedelta(days=1)).isoformat()
            jobs.append((s, start, end))
        LOG.info("需要更新 %d 只沪深股票，到 %s", len(jobs), end)
        pool = None
        if results is None:
            pool = ProcessPoolExecutor(workers, initializer=_open_session)
            results = pool.map(_fetch, jobs, chunksize=20)
        for k, (symbol, rows, error) in enumerate(results):
            if error and is_denied(error):                                # 被拒绝了：到此为止，剩下的不再试
                summary["denied"], summary["left"] = error, len(jobs) - k
                break
            v = state[symbol]
            result = plan(rows, v) if not error else Plan(problem="请求失败：" + error)
            try:
                if result.problem:
                    raise ValueError(result.problem)
                factors = factors_for(result, v, events(symbol) if result.ex_days else None)
            except Exception as exc:  # noqa: BLE001 - 有疑点的整只跳过，由 backfill 处理
                summary["skipped"][symbol] = str(exc)[:160]
                LOG.warning("%s 跳过：%s", symbol, str(exc)[:160])
                continue
            write(conn, symbol, result, factors, calendar)
            summary["stocks" if result.bars else "unchanged"] += 1
            summary["bars"] += len(result.bars)
            summary["ex_dividend"] += len(result.ex_days)
            if (k + 1) % 500 == 0:
                LOG.info("%d / %d", k + 1, len(jobs))
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    finally:
        conn.close()
    return summary


def refresh_calendar(db_path: str, fetch: Optional[Callable[[], Any]] = None) -> None:
    """顺便刷新交易日历（跨年时要有下一年的）；失败只告警，沿用已有日历。"""

    from .akshare_fetcher import AkShareFetcher
    from .storage import SQLiteStorage

    try:
        frame = (fetch or AkShareFetcher().fetch_trade_calendar)()
        with SQLiteStorage(db_path) as db:
            db.upsert_dataframe("trade_calendar", frame)
        LOG.info("交易日历到 %s", frame["trade_date"].max())
    except Exception as exc:  # noqa: BLE001
        LOG.warning("交易日历刷新失败，沿用已有的：%s", str(exc)[:120])


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.fast_bars", description="沪深股票日线快速增量（baostock）")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--end", required=True)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from .transport import limited_http

    with limited_http(50):
        refresh_calendar(args.db)
        summary = update(args.db, args.end, workers=args.workers)
    LOG.info("%s：更新 %d 只、%d 行，除权 %d 次，停牌无新行情 %d 只，跳过 %d 只", "中途停下" if summary["denied"] else "完成", summary["stocks"], summary["bars"],
             summary["ex_dividend"], summary["unchanged"], len(summary["skipped"]))
    if summary["denied"]:
        from .reference import DENIED

        LOG.error("baostock 拒绝访问（%s）：已经停手，还有 %d 只没有取，也没有再试。要联系 baostock 解除", summary["denied"], summary["left"])
        return DENIED
    if not summary["stocks"]:
        LOG.warning("没有任何股票更新：目标日的数据可能还没发布")
    return 2 if summary["skipped"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
