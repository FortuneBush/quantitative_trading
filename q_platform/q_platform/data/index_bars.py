"""宽基指数日线：回测的业绩基准、择时信号的参照。写入原始库的 ``index_bars`` 表。

    python -m q_platform.data.index_bars                    # 采集 / 刷新默认指数
    python -m q_platform.data.index_bars --codes 000300,000905

每个指数每次整段重取（一次请求就是全部历史，顺便吸收来源的事后更正），按交易日历过滤后整段替换。
来源按指数依次尝试：中证指数官网（有成交额）→ 新浪（没有成交额）。

``index_bars(index_code, trade_date, open, high, low, close, volume, amount, source)``：
不复权点位；成交量 = 股，成交额 = 元；来源没有的字段为空，不填 0。
中证 2000 等指数在发布日之前的点位是指数公司按规则回算的，``INDEXES`` 里记了发布日，研究时自行判断是否使用。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS index_bars (
    index_code TEXT NOT NULL, trade_date TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, volume REAL, amount REAL,
    source TEXT NOT NULL,
    PRIMARY KEY (index_code, trade_date)
) WITHOUT ROWID;
"""

# 代码 -> (名称, 发布日, 来源优先顺序)。发布日之前的数据是回算值。
INDEXES: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {
    "000001": ("上证指数", "1991-07-15", ("csindex", "sina")),
    "000016": ("上证50", "2004-01-02", ("csindex", "sina")),
    "000300": ("沪深300", "2005-04-08", ("csindex", "sina")),
    "000905": ("中证500", "2007-01-15", ("csindex", "sina")),
    "000852": ("中证1000", "2014-10-17", ("csindex", "sina")),
    "932000": ("中证2000", "2023-08-11", ("csindex",)),
    "000985": ("中证全指", "2011-08-02", ("csindex",)),
    "000688": ("科创50", "2020-07-23", ("csindex", "sina")),
    "399001": ("深证成指", "1995-01-23", ("sina",)),
    "399006": ("创业板指", "2010-06-01", ("sina",)),
    "899050": ("北证50", "2022-11-21", ("sina",)),
    # 全收益指数（含分红再投资），回测的业绩基准；发布日沿用对应的价格指数
    "H00300": ("沪深300全收益", "2005-04-08", ("csindex",)),
    "H00852": ("中证1000全收益", "2014-10-17", ("csindex",)),
    "H00985": ("中证全指全收益", "2011-08-02", ("csindex",)),
}

COLUMNS = ("open", "high", "low", "close", "volume", "amount")
Fetched = List[Tuple[str, Optional[float], Optional[float], Optional[float], float, Optional[float], Optional[float]]]

# 中证指数官网（经 akshare）的成交量已经是股数（与新浪逐日核对，比值 1.0），成交金额单位是亿元
CSINDEX_VOLUME_UNIT = 1.0
CSINDEX_AMOUNT_UNIT = 1e8


def _number(value: Any, scale: float = 1.0) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number * scale


def _rows(frame: Any, date_col: str, cols: Dict[str, Tuple[str, float]]) -> Fetched:
    from .reference import iso

    rows: Fetched = []
    if frame is None or len(frame) == 0:
        return rows
    for record in frame.to_dict("records"):
        day = iso(record.get(date_col))
        values = {name: _number(record.get(src), scale) for name, (src, scale) in cols.items()}
        if day is None or values["close"] is None or values["close"] <= 0:
            continue
        rows.append((day, values["open"], values["high"], values["low"], values["close"], values["volume"], values["amount"]))
    return rows


def fetch_csindex(ak: Any, code: str, start: str, end: str) -> Fetched:
    frame = ak.stock_zh_index_hist_csindex(symbol=code, start_date=start.replace("-", ""), end_date=end.replace("-", ""))
    return _rows(frame, "日期", {"open": ("开盘", 1.0), "high": ("最高", 1.0), "low": ("最低", 1.0), "close": ("收盘", 1.0),
                                "volume": ("成交量", CSINDEX_VOLUME_UNIT), "amount": ("成交金额", CSINDEX_AMOUNT_UNIT)})


def fetch_sina(ak: Any, code: str, start: str, end: str) -> Fetched:
    prefix = "sz" if code.startswith("399") else "bj" if code.startswith("899") else "sh"
    frame = ak.stock_zh_index_daily(symbol=prefix + code)
    rows = _rows(frame, "date", {"open": ("open", 1.0), "high": ("high", 1.0), "low": ("low", 1.0), "close": ("close", 1.0),
                                 "volume": ("volume", 1.0), "amount": ("amount", 1.0)})
    return [row for row in rows if start <= row[0] <= end]


FETCHERS: Dict[str, Callable[[Any, str, str, str], Fetched]] = {"csindex": fetch_csindex, "sina": fetch_sina}


def _with_retry(fn: Callable[[], Fetched], retries: int, wait: float) -> Fetched:
    for attempt in range(retries + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 网络错误种类很多，重试后仍失败再抛出
            if attempt == retries:
                raise
            LOG.warning("请求失败（%s），%.0f 秒后重试", str(exc)[:80], wait * (attempt + 1))
            time.sleep(wait * (attempt + 1))
    raise AssertionError("unreachable")


def update(db_path: str, *, codes: Optional[Sequence[str]] = None, ak: Any = None, start: str = "2005-01-01",
           end: Optional[str] = None, retries: int = 3, wait: float = 5.0) -> Dict[str, Any]:
    """逐个指数按来源优先级采集，只保留交易日历里的交易日，整段替换该指数的数据。"""

    from .reference import connect, trading_days

    if ak is None:
        import akshare as ak  # type: ignore
    conn = connect(db_path)
    conn.executescript(DDL)
    summary: Dict[str, Any] = {"ok": {}, "failed": {}}
    try:
        calendar = trading_days(conn)
        if not calendar:
            raise RuntimeError("原始库没有交易日历，先采集行情")
        end = end or calendar[-1]
        open_days = set(calendar)
        for code in codes or list(INDEXES):
            name, _, sources = INDEXES.get(code, (code, "", ("csindex", "sina")))
            errors = []
            for source in sources:
                try:
                    rows = _with_retry(lambda: FETCHERS[source](ak, code, start, end), retries, wait)
                except Exception as exc:  # noqa: BLE001
                    errors.append("{}: {}".format(source, str(exc)[:120]))
                    continue
                kept = sorted({row[0]: row for row in rows if row[0] in open_days and start <= row[0] <= end}.values())
                if not kept:
                    errors.append("{}: 没有交易日数据".format(source))
                    continue
                with conn:
                    conn.execute("DELETE FROM index_bars WHERE index_code = ?", (code,))
                    conn.executemany("INSERT INTO index_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                     [(code,) + row + (source,) for row in kept])
                summary["ok"][code] = {"source": source, "rows": len(kept), "from": kept[0][0], "to": kept[-1][0],
                                       "dropped_non_trading": len(rows) - len(kept)}
                LOG.info("%s %s：%s %d 行 %s ~ %s", code, name, source, len(kept), kept[0][0], kept[-1][0])
                break
            else:
                summary["failed"][code] = errors
                LOG.warning("%s %s 全部来源失败：%s", code, name, "；".join(errors))
    finally:
        conn.close()
    return summary


def load_close(conn: sqlite3.Connection, code: str, start: str = "", end: str = "9999") -> Dict[str, float]:
    """某个指数的收盘点位 {日期: 收盘}，给回测和报告当业绩基准。"""

    return dict(conn.execute("SELECT trade_date, close FROM index_bars WHERE index_code = ? AND trade_date BETWEEN ? AND ? "
                             "ORDER BY trade_date", (code, start, end)).fetchall())


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.index_bars", description="宽基指数日线")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--codes", default=",".join(INDEXES), help="逗号分隔的指数代码")
    parser.add_argument("--start", default="2005-01-01")
    parser.add_argument("--end", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    reference_proxy_note()
    from .transport import limited_http

    # akshare 的这两个接口不设超时，经代理时偶尔会一直挂在读上：在 HTTP 层统一加超时和限速
    with limited_http(30, timeout=(15, 60)):
        summary = update(args.db, codes=[c.strip() for c in args.codes.split(",") if c.strip()], start=args.start,
                         end=args.end)
    for code, info in summary["ok"].items():
        print("{} {:<6} {:>8} {:>5} 行  {} ~ {}".format(code, INDEXES.get(code, (code,))[0], info["source"], info["rows"],
                                                       info["from"], info["to"]))
    for code, errors in summary["failed"].items():
        print("{} 失败：{}".format(code, "；".join(errors)))
    return 2 if summary["failed"] else 0


def reference_proxy_note() -> None:
    """akshare 走 requests，自动读取 http(s)_proxy 环境变量，这里只记一笔日志方便排查。"""

    import os

    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    if proxy:
        LOG.info("经代理 %s 访问数据源", proxy)


if __name__ == "__main__":
    raise SystemExit(main())
