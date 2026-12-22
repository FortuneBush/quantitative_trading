"""会计差错更正公告（巨潮资讯），写入原始库的 ``report_corrections`` 表。

    python -m q_platform.data.corrections                 # 补齐缺的季度，刷新最近 2 个季度

财报库里只有最新修订版的数字。公司发过差错更正公告，说明公告之前的某些财报后来被改过——拿现在库里的数字回测，
等于提前知道了更正结果。这张表标出哪些公司、到哪天为止有这个问题，用来检验财务因子的结论是否依赖它。
只说明"有过更正"，不含更正了哪一期、改了多少。
"""

from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS report_corrections (
    symbol TEXT NOT NULL,
    announce_date TEXT NOT NULL,
    title TEXT NOT NULL,
    PRIMARY KEY (symbol, announce_date, title)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS correction_coverage (quarter TEXT PRIMARY KEY, rows INTEGER NOT NULL) WITHOUT ROWID;
"""
URL = "http://www.cninfo.com.cn/new/hisAnnouncement/query"
KEYWORD = "差错更正"
PAGE = 30
# 制度文件、"不存在差错更正"之类的说明，不代表真的改过财报
NOT_A_CORRECTION = re.compile("制度|办法|不存在|无重大|无需|不涉及")
CHINA = timezone(timedelta(hours=8))
Fetch = Callable[[str, str, int], Tuple[List[Dict[str, Any]], int]]


def quarters(start_year: int, today: date) -> List[Tuple[str, str]]:
    out = []
    for y in range(start_year, today.year + 1):
        for a, b in (("01-01", "03-31"), ("04-01", "06-30"), ("07-01", "09-30"), ("10-01", "12-31")):
            if "{}-{}".format(y, a) <= today.isoformat():
                out.append(("{}-{}".format(y, a), "{}-{}".format(y, b)))
    return out


def cninfo_page(start: str, end: str, page: int) -> Tuple[List[Dict[str, Any]], int]:
    import requests

    reply = requests.post(URL, data={
        "pageNum": page, "pageSize": PAGE, "column": "szse", "tabName": "fulltext", "plate": "", "stock": "", "searchkey": KEYWORD, "secid": "",
        "category": "", "trade": "", "seDate": start + "~" + end, "sortName": "", "sortType": "", "isHLtitle": "false"},
        headers={"User-Agent": "Mozilla/5.0"}, timeout=(8, 20))
    reply.raise_for_status()
    body = reply.json()
    return body.get("announcements") or [], int(body.get("totalAnnouncement") or 0)


def _retry(fn: Callable[[], Any], tries: int, wait: float) -> Any:
    for i in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            if i + 1 == tries:
                raise
            time.sleep(wait * (i + 1))


def quarter_rows(start: str, end: str, fetch: Fetch, tries: int = 6, wait: float = 1.0) -> List[Tuple[str, str, str]]:
    items, total = _retry(lambda: fetch(start, end, 1), tries, wait)
    items = list(items)
    for page in range(2, (total + PAGE - 1) // PAGE + 1):
        items += _retry(lambda: fetch(start, end, page), tries, wait)[0]
    if len(items) < total:
        raise RuntimeError("{} 起的季度应有 {} 条，取到 {} 条".format(start, total, len(items)))
    rows = set()
    for x in items:
        title = re.sub("<[^>]+>", "", str(x.get("announcementTitle") or "")).strip()
        for code in str(x.get("secCode") or "").split(","):
            if re.fullmatch(r"\d{6}", code) and title and x.get("announcementTime"):
                rows.add((code, datetime.fromtimestamp(x["announcementTime"] / 1000, CHINA).strftime("%Y-%m-%d"), title))
    return sorted(rows)


def run(db_path: str, *, start_year: int = 2010, refresh_recent: int = 2, workers: int = 4, fetch: Fetch = cninfo_page,
        today: Optional[date] = None, tries: int = 6, wait: float = 1.0) -> Dict[str, Any]:
    conn = sqlite3.connect(db_path, timeout=120)
    conn.executescript(DDL)
    every = quarters(start_year, today or date.today())
    done = {r[0] for r in conn.execute("SELECT quarter FROM correction_coverage")}
    recent = {q[0] for q in every[-refresh_recent:]} if refresh_recent > 0 else set()
    todo = [q for q in every if q[0] not in done or q[0] in recent]
    summary: Dict[str, Any] = {"quarters": 0, "rows": 0, "failed": {}}
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = [(q, pool.submit(quarter_rows, q[0], q[1], fetch, tries, wait)) for q in todo]
            for (start, _), job in jobs:
                try:
                    rows = job.result()
                except Exception as exc:  # noqa: BLE001 - 单季失败不影响其他
                    summary["failed"][start] = str(exc)[:120]
                    LOG.warning("%s 失败：%s", start, str(exc)[:120])
                    continue
                with conn:
                    conn.executemany("INSERT OR IGNORE INTO report_corrections VALUES (?, ?, ?)", rows)
                    conn.execute("INSERT OR REPLACE INTO correction_coverage VALUES (?, ?)", (start, len(rows)))
                summary["quarters"] += 1
                summary["rows"] += len(rows)
                LOG.info("%s %d 条", start, len(rows))
    finally:
        conn.close()
    return summary


def last_corrections(conn: sqlite3.Connection, table: str = "raw.report_corrections") -> Dict[str, str]:
    """每家公司最后一次差错更正的公告日：在这之前，库里的财报数字可能是后来改过的。"""

    out: Dict[str, str] = {}
    for symbol, day, title in conn.execute("SELECT symbol, announce_date, title FROM {}".format(table)):
        if not NOT_A_CORRECTION.search(title) and day > out.get(symbol, ""):
            out[symbol] = day
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.corrections", description="会计差错更正公告")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--rpm", type=float, default=80, help="每分钟请求数上限")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from .transport import limited_http

    with limited_http(args.rpm, timeout=(8, 25)):
        s = run(args.db)
    print("差错更正公告：{quarters} 个季度 {rows} 条".format(**s))
    for quarter, why in s["failed"].items():
        print("{} 失败：{}".format(quarter, why))
    return 2 if s["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
