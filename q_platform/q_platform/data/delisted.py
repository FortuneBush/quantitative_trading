"""补齐退市股票的财报、首次公告日和股本，写入原始库。

    python -m q_platform.data.delisted                    # 只补还没有的；可以反复运行

常规采集只针对在市股票，退市股票没有财报。用财务因子选股时，它们会被当成"没有数据"排除，
等于提前知道谁会退市。数据来源：

* 三张报表：新浪（与在市股票同一个接口、同一张 ``financial_reports`` 表）；
* 首次公告日：东方财富主要指标的 NOTICE_DATE，写入 ``report_disclosures``（source = eastmoney），
  不覆盖巨潮的记录。比法定截止日晚 92 天以上的，多半是来源记成了次年重述的日期，不采用，
  清洗时退回法定截止日（与在市股票的规则一致）；
* 股本：资产负债表的实收资本，写入 ``share_capital``，清洗时用它重建没有估值样本的股票的总市值。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS share_capital (
    symbol TEXT NOT NULL,
    report_date TEXT NOT NULL,
    shares REAL NOT NULL,            -- 总股本（股），取自资产负债表的实收资本
    source TEXT NOT NULL,
    PRIMARY KEY (symbol, report_date)
) WITHOUT ROWID;
"""
START = "2008-01-01"                 # 滚动四季值要用到上一年
NOTICE_GRACE_DAYS = 92


def targets(conn: sqlite3.Connection, since: str = "2010-01-01", redo: bool = False) -> List[str]:
    """since 以后终止上市的沪深 A 股里，还没有财报或股本的。"""

    rows = [r[0] for r in conn.execute(
        "SELECT symbol FROM security_list WHERE substr(symbol, 1, 1) IN ('0', '3', '6') GROUP BY symbol "
        "HAVING MAX(delist_date) >= ? ORDER BY symbol", (since,))]
    if redo:
        return rows
    have = {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM financial_reports")} \
        & {r[0] for r in conn.execute("SELECT DISTINCT symbol FROM share_capital")}
    return [s for s in rows if s not in have]


def first_notices(frame: Any, symbol: str) -> List[Tuple[str, str, str]]:
    """东财主要指标 -> [(symbol, report_date, 首次公告日)]，不合理的日期丢弃。"""

    import pandas as pd

    from q_platform.clean.rules import statutory_deadline

    if frame is None or len(frame) == 0:
        return []
    out = []
    for report, notice in zip(pd.to_datetime(frame["REPORT_DATE"], errors="coerce"), pd.to_datetime(frame["NOTICE_DATE"], errors="coerce")):
        if pd.isna(report) or pd.isna(notice) or notice < report:
            continue
        day = report.strftime("%Y-%m-%d")
        deadline = statutory_deadline(day)
        if day < START or deadline is None or notice > pd.Timestamp(deadline) + pd.Timedelta(days=NOTICE_GRACE_DAYS):
            continue
        out.append((symbol, day, notice.strftime("%Y-%m-%d")))
    return out


def _attempt(fn: Callable[[], Any], tries: int = 4, wait: float = 2.0) -> Any:
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001 - 网络错误种类很多，用完次数再抛出
            if i + 1 == tries:
                raise
            time.sleep(wait * (i + 1))


def run(db_path: str, *, fetcher: Any = None, ak: Any = None, workers: int = 4, redo: bool = False,
        symbols: Optional[Sequence[str]] = None, wait: float = 2.0) -> Dict[str, Any]:
    """逐只采集；网络请求在线程里，写库只在主线程。报表取不到的记为失败，公告日取不到只告警。"""

    from .disclosure import DDL as DISCLOSURE_DDL
    from .storage import SQLiteStorage

    if fetcher is None:
        from .akshare_fetcher import AkShareFetcher

        fetcher = AkShareFetcher()
    ak = ak or fetcher.ak
    store = SQLiteStorage(db_path)
    conn = store.conn
    conn.execute("PRAGMA busy_timeout = 120000")
    conn.executescript(DDL + DISCLOSURE_DDL + ";")
    todo = list(symbols) if symbols else targets(conn, redo=redo)
    summary: Dict[str, Any] = {"targets": len(todo), "ok": 0, "reports": 0, "notices": 0, "no_notice": [], "failed": {}}

    def fetch(symbol: str):
        reports = _attempt(lambda: fetcher.fetch_financial_report(symbol), wait=wait)
        try:
            suffix = ".SH" if symbol[0] == "6" else ".SZ"
            notices = first_notices(_attempt(lambda: ak.stock_financial_analysis_indicator_em(symbol=symbol + suffix, indicator="按报告期"),
                                             wait=wait), symbol)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("%s 没取到首次公告日：%s", symbol, str(exc)[:100])
            notices = []
        return reports, notices

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = {pool.submit(fetch, s): s for s in todo}
            for done, job in enumerate(as_completed(jobs), 1):
                symbol = jobs[job]
                try:
                    reports, notices = job.result()
                    capital = reports.attrs.get("share_capital", {})
                    reports = reports[reports["report_date"] >= START]
                    if reports.empty:
                        raise ValueError("没有 {} 以后的报表".format(START[:4]))
                    store.upsert_dataframe("financial_reports", reports)
                    with conn:
                        conn.executemany("INSERT OR REPLACE INTO share_capital VALUES (?, ?, ?, 'sina')",
                                         [(symbol, d, float(v)) for d, v in capital.items() if d >= START and v > 0])
                        conn.executemany("INSERT INTO report_disclosures(symbol, report_date, disclose_date, source) VALUES (?, ?, ?, 'eastmoney') "
                                         "ON CONFLICT(symbol, report_date) DO NOTHING", notices)
                except Exception as exc:  # noqa: BLE001 - 单只失败不影响其他
                    summary["failed"][symbol] = str(exc)[:120]
                    LOG.warning("%s 失败：%s", symbol, str(exc)[:120])
                    continue
                summary["ok"] += 1
                summary["reports"] += len(reports)
                summary["notices"] += len(notices)
                if not notices:
                    summary["no_notice"].append(symbol)
                if done % 20 == 0 or done == len(todo):
                    LOG.info("%d / %d", done, len(todo))
    finally:
        store.close()
    return summary


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.delisted", description="退市股票的财报、首次公告日和股本")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--symbols", default=None, help="逗号分隔；默认全部缺数据的退市股")
    parser.add_argument("--redo", action="store_true", help="已经有的也重新采集")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--rpm", type=float, default=50, help="每分钟请求数上限")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from .transport import limited_http

    with limited_http(args.rpm, timeout=(10, 40)):
        s = run(args.db, workers=args.workers, redo=args.redo, symbols=args.symbols.split(",") if args.symbols else None)
    print("退市股 {targets} 只，成功 {ok} 只，财报 {reports} 期，首次公告日 {notices} 条".format(**s))
    if s["no_notice"]:
        print("没有首次公告日（清洗时用法定截止日）：" + "、".join(s["no_notice"]))
    for symbol, why in s["failed"].items():
        print("{} 失败：{}".format(symbol, why))
    return 2 if s["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
