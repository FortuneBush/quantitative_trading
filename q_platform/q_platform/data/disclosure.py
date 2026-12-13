"""采集定期报告的实际披露日（巨潮资讯"预约披露"），写入原始库的 report_disclosures 表。

为什么需要它：financial_reports.announce_date 是来源最近一次更新这条记录的日期，
多数比首次披露晚一年左右，不能用来判断"这份财报当时是否已经公布"。巨潮的预约披露
表按报告期给出每家公司的实际披露日，一个报告期只需要一次请求。

    python -m q_platform.data.disclosure --db data/market.db            # 补齐缺失的报告期，并刷新最近 6 期
    python -m q_platform.data.disclosure --db data/market.db --all      # 全部重新采集

清洗流程（python -m q_platform.clean build）发现这张表存在时会自动使用。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
import time
from datetime import date
from typing import Any, List, Optional, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS report_disclosures (
    symbol TEXT NOT NULL,
    report_date TEXT NOT NULL,
    disclose_date TEXT,          -- 实际披露日
    plan_date TEXT,              -- 首次预约的披露日
    source TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (symbol, report_date)
) WITHOUT ROWID
"""

# (报告期末月日, 巨潮的报告期名称)
_PERIODS = (("03-31", "一季"), ("06-30", "半年报"), ("09-30", "三季"), ("12-31", "年报"))


def periods_between(start_year: int, today: date) -> List[Tuple[str, str]]:
    """从 start_year 起、期末已过的全部报告期：[(report_date, 巨潮报告期名称)]。"""

    result = []
    for year in range(start_year, today.year + 1):
        for month_day, label in _PERIODS:
            report_date = "{}-{}".format(year, month_day)
            if report_date < today.isoformat():
                result.append((report_date, "{}{}".format(year, label)))
    return result


def normalize(frame: Any, report_date: str) -> Any:
    """把巨潮返回的表整理成 report_disclosures 的列；没有实际披露日的行丢弃。"""

    import pandas as pd

    if frame is None or frame.empty:
        return pd.DataFrame(columns=["symbol", "report_date", "disclose_date", "plan_date", "source"])
    data = pd.DataFrame({
        "symbol": frame["股票代码"].astype(str).str.strip().str.zfill(6),
        "report_date": report_date,
        "disclose_date": pd.to_datetime(frame["实际披露"], errors="coerce"),
        "plan_date": pd.to_datetime(frame["首次预约"], errors="coerce"),
        "source": "cninfo",
    })
    data = data[data["symbol"].str.fullmatch(r"\d{6}") & data["disclose_date"].notna()]
    # 披露日早于报告期末是来源的录入错误，丢弃后由清洗流程退回法定截止日。
    data = data[data["disclose_date"] >= pd.Timestamp(report_date)]
    for column in ("disclose_date", "plan_date"):
        data[column] = data[column].dt.strftime("%Y-%m-%d")
    data["plan_date"] = data["plan_date"].where(data["plan_date"].notna(), None)
    return data.drop_duplicates("symbol", keep="last").reset_index(drop=True)


def run(db_path: str, *, start_year: int = 2010, refresh_recent: int = 6, fetch_all: bool = False,
        pause: float = 1.5, market: str = "沪深京", ak_module: Optional[Any] = None,
        today: Optional[date] = None) -> int:
    """采集并写库，返回失败的报告期数量。"""

    if ak_module is None:
        import akshare as ak_module  # 延迟导入，单元测试可以注入假模块
    conn = sqlite3.connect(db_path, timeout=120)
    failures = 0
    try:
        conn.execute(DDL)
        conn.commit()
        periods = periods_between(start_year, today or date.today())
        have = {row[0] for row in conn.execute("SELECT DISTINCT report_date FROM report_disclosures")}
        recent = {report_date for report_date, _ in periods[-refresh_recent:]} if refresh_recent > 0 else set()
        todo = [p for p in periods if fetch_all or p[0] not in have or p[0] in recent]
        LOG.info("报告期 %d 个，需要采集 %d 个", len(periods), len(todo))
        for index, (report_date, label) in enumerate(todo):
            try:
                frame = normalize(ak_module.stock_report_disclosure(market=market, period=label), report_date)
            except Exception as exc:  # noqa: BLE001 - 单个报告期失败不影响其他报告期
                failures += 1
                LOG.warning("%s 采集失败: %s", label, str(exc)[:200])
                continue
            with conn:
                conn.executemany(
                    "INSERT INTO report_disclosures(symbol, report_date, disclose_date, plan_date, source) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(symbol, report_date) DO UPDATE SET disclose_date = excluded.disclose_date, "
                    "plan_date = excluded.plan_date, source = excluded.source, updated_at = CURRENT_TIMESTAMP",
                    list(frame[["symbol", "report_date", "disclose_date", "plan_date", "source"]]
                         .itertuples(index=False, name=None)))
            LOG.info("%s 已披露 %d 家", label, len(frame))
            if pause and index + 1 < len(todo):
                time.sleep(pause)
    finally:
        conn.close()
    return failures


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--start-year", type=int, default=2010)
    parser.add_argument("--refresh-recent", type=int, default=6, help="每次都重新采集最近这么多个报告期（仍在披露中）")
    parser.add_argument("--all", action="store_true", help="重新采集全部报告期")
    parser.add_argument("--pause", type=float, default=1.5, help="两次请求之间的间隔（秒）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    failures = run(args.db, start_year=args.start_year, refresh_recent=args.refresh_recent,
                   fetch_all=args.all, pause=args.pause)
    LOG.info("完成，%d 个报告期失败", failures)
    return 2 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
