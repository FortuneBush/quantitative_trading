"""分红送转，写入原始库的 ``dividends`` 表。

    python -m q_platform.data.dividends                   # 补齐缺的报告期，刷新最近 6 期；退市股缺的从新浪逐只补
    python -m q_platform.data.dividends --all             # 全部重取

* 东方财富分红送配：按报告期批量取，核对总条数，整期替换；
* 新浪分红明细：东财没有的退市股票逐只补（没有报告期，``report_date`` 为空字符串）。

单位：每股（来源是每 10 股，入库时除以 10），现金是税前。
时点：预案在 ``plan_date`` 公布，实施方案在 ``notice_date`` 公布，股价在 ``ex_date`` 除权。回测里用某次分红，
要求 ``notice_date`` 或 ``ex_date`` 早于交易日；没有实施（``ex_date`` 为空）的不能当作已经分到。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS dividends (
    symbol TEXT NOT NULL,
    source TEXT NOT NULL,
    report_date TEXT NOT NULL,       -- 分红对应的报告期；新浪没有，为空字符串
    plan_date TEXT NOT NULL,         -- 预案公告日；新浪为公告日
    notice_date TEXT,                -- 最新公告日（已实施的是实施公告日）
    record_date TEXT,
    ex_date TEXT,                    -- 除权除息日；没有实施的为空
    cash REAL,                       -- 每股现金（元，税前）
    bonus REAL,                      -- 每股送股
    transfer REAL,                   -- 每股转增
    progress TEXT,
    PRIMARY KEY (symbol, source, report_date, plan_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_dividends_ex ON dividends(ex_date);
CREATE TABLE IF NOT EXISTS dividend_coverage (
    scope TEXT NOT NULL,             -- 报告期（东财）或证券代码（新浪）
    source TEXT NOT NULL,
    rows INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (scope, source)
) WITHOUT ROWID;
"""
URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
PAGE = 500
Row = Tuple[Any, ...]


def _day(value: Any) -> Optional[str]:
    text = str(value)[:10] if value is not None else ""
    return text if len(text) == 10 and text[4] == text[7] == "-" and text[:4].isdigit() else None


def _per_share(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number / 10.0 if number == number else None


def periods(start_year: int, today: date) -> List[str]:
    return [d for y in range(start_year, today.year + 1) for d in ("{}-{}".format(y, m) for m in ("03-31", "06-30", "09-30", "12-31"))
            if d < today.isoformat()]


def eastmoney_page(period: str, page: int) -> Tuple[List[Dict[str, Any]], int]:
    import requests

    reply = requests.get(URL, params={
        "reportName": "RPT_SHAREBONUS_DET", "columns": "ALL", "filter": "(REPORT_DATE='{}')".format(period), "pageSize": PAGE,
        "pageNumber": page, "sortColumns": "SECURITY_CODE", "sortTypes": 1}, headers={"User-Agent": "Mozilla/5.0"}, timeout=(8, 20))
    reply.raise_for_status()
    body = reply.json()
    result = body.get("result")
    if not result:
        if body.get("code") == 9201 or "为空" in str(body.get("message")):      # 这一期没有任何分红记录
            return [], 0
        raise RuntimeError("东财返回异常：{}".format(str(body.get("message"))[:80]))
    return result["data"], int(result["count"])


def _retry(fn: Callable[[], Any], tries: int, wait: float) -> Any:
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            if i + 1 == tries:
                raise
            time.sleep(wait * (i + 1))


def eastmoney_rows(period: str, page_of: Callable[[str, int], Tuple[List[Dict[str, Any]], int]], tries: int = 8, wait: float = 1.0) -> List[Row]:
    """一个报告期的全部记录；取到的条数和来源报的总数不一致时报错，不写半截数据。"""

    data, total = _retry(lambda: page_of(period, 1), tries, wait)
    rest = range(2, (total + PAGE - 1) // PAGE + 1)
    with ThreadPoolExecutor(max_workers=3) as pool:                      # 东财每页要几秒，同一期的后续各页并行取
        for more, _ in pool.map(lambda page: _retry(lambda: page_of(period, page), tries, wait), rest):
            data = data + more
    if len(data) != total:
        raise RuntimeError("{} 应有 {} 条，取到 {} 条".format(period, total, len(data)))
    rows: Dict[Tuple[str, str], Row] = {}
    for x in data:
        symbol = str(x.get("SECURITY_CODE") or "")
        if len(symbol) != 6 or not symbol.isdigit():
            continue
        plan = _day(x.get("PLAN_NOTICE_DATE")) or _day(x.get("NOTICE_DATE")) or ""
        rows[(symbol, plan)] = (symbol, "eastmoney", period, plan, _day(x.get("NOTICE_DATE")), _day(x.get("EQUITY_RECORD_DATE")),
                                _day(x.get("EX_DIVIDEND_DATE")), _per_share(x.get("PRETAX_BONUS_RMB")), _per_share(x.get("BONUS_RATIO")),
                                _per_share(x.get("IT_RATIO")), x.get("ASSIGN_PROGRESS"))
    return list(rows.values())


def sina_rows(symbol: str, frame: Any) -> List[Row]:
    rows = {}
    for x in frame.to_dict("records"):
        plan = _day(x.get("公告日期")) or ""
        rows[plan] = (symbol, "sina", "", plan, plan or None, _day(x.get("股权登记日")), _day(x.get("除权除息日")), _per_share(x.get("派息")),
                      _per_share(x.get("送股")), _per_share(x.get("转增")), x.get("进度"))
    return list(rows.values())


def _replace(conn: sqlite3.Connection, where: str, params: Tuple[Any, ...], rows: List[Row], scope: str, source: str) -> None:
    with conn:
        conn.execute("DELETE FROM dividends WHERE " + where, params)
        conn.executemany("INSERT INTO dividends VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute("INSERT OR REPLACE INTO dividend_coverage(scope, source, rows) VALUES (?, ?, ?)", (scope, source, len(rows)))


def run(db_path: str, *, start_year: int = 2008, refresh_recent: int = 6, fetch_all: bool = False, delisted: bool = True, ak: Any = None,
        page_of: Callable[[str, int], Tuple[List[Dict[str, Any]], int]] = eastmoney_page, today: Optional[date] = None,
        tries: int = 8, wait: float = 1.0) -> Dict[str, Any]:
    conn = sqlite3.connect(db_path, timeout=120)
    conn.executescript(DDL)
    summary: Dict[str, Any] = {"periods": 0, "rows": 0, "delisted": 0, "failed": {}}
    try:
        every = periods(start_year, today or date.today())
        done = {r[0] for r in conn.execute("SELECT scope FROM dividend_coverage WHERE source = 'eastmoney'")}
        recent = set(every[-refresh_recent:]) if refresh_recent > 0 else set()
        for period in [p for p in every if fetch_all or p not in done or p in recent]:
            try:
                rows = eastmoney_rows(period, page_of, tries, wait)
                _replace(conn, "source = 'eastmoney' AND report_date = ?", (period,), rows, period, "eastmoney")
            except Exception as exc:  # noqa: BLE001 - 单期失败不影响其他，旧数据保留
                summary["failed"][period] = str(exc)[:120]
                LOG.warning("%s 失败：%s", period, str(exc)[:120])
                continue
            summary["periods"] += 1
            summary["rows"] += len(rows)
            LOG.info("%s %d 条", period, len(rows))
        if delisted:
            if ak is None:
                import akshare as ak  # type: ignore
            known = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM dividends WHERE source = 'eastmoney'")}
            tried = set() if fetch_all else {r[0] for r in conn.execute("SELECT scope FROM dividend_coverage WHERE source = 'sina'")}
            gone = [r[0] for r in conn.execute("SELECT symbol FROM security_list WHERE substr(symbol, 1, 1) IN ('0', '3', '6') GROUP BY symbol "
                                               "HAVING MAX(delist_date) >= '2010-01-01' ORDER BY symbol")]
            for symbol in [s for s in gone if s not in known and s not in tried]:
                try:
                    rows = sina_rows(symbol, _retry(lambda: ak.stock_history_dividend_detail(symbol=symbol, indicator="分红"), min(tries, 4), wait))
                    _replace(conn, "source = 'sina' AND symbol = ?", (symbol,), rows, symbol, "sina")
                except Exception as exc:  # noqa: BLE001
                    summary["failed"][symbol] = str(exc)[:120]
                    LOG.warning("%s 失败：%s", symbol, str(exc)[:120])
                    continue
                summary["delisted"] += 1
    finally:
        conn.close()
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.dividends", description="分红送转")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--start-year", type=int, default=2008)
    parser.add_argument("--refresh-recent", type=int, default=6, help="每次都重取最近这么多个报告期")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--rpm", type=float, default=50, help="每分钟请求数上限")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from .transport import limited_http

    with limited_http(args.rpm, timeout=(10, 40)):
        s = run(args.db, start_year=args.start_year, refresh_recent=args.refresh_recent, fetch_all=args.all)
    print("分红：{periods} 个报告期 {rows} 条，另从新浪补退市股 {delisted} 只".format(**s))
    for scope, why in s["failed"].items():
        print("{} 失败：{}".format(scope, why))
    return 2 if s["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
