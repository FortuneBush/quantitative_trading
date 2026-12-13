"""Export the complete SSE main-board A-share list without modifying SQLite.

Run from the project environment::

    .venv/bin/python scripts/repair_universe.py --direct

The URL and query fields match AkShare's ``stock_info_sh_name_code``.  ``--direct``
disables environment HTTP proxies for this one session; use it only when the
environment proxy cannot reach the SSE endpoint.  Every request uses the same
50-RPM token bucket.  A partial response never replaces the output CSV.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
import requests

from q_platform.data.base_fetcher import RateLimiter


def fetch_sse_main_board(*, direct: bool = False, rpm: float = 50) -> pd.DataFrame:
    limiter = RateLimiter(rpm=rpm)
    params = {
        "STOCK_TYPE": "1",
        "REG_PROVINCE": "",
        "CSRC_CODE": "",
        "STOCK_CODE": "",
        "sqlId": "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L",
        "COMPANY_STATUS": "2,4,5,7,8",
        "type": "inParams",
        "isPagination": "true",
        "pageHelp.cacheSize": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.pageSize": "10000",
        "pageHelp.pageNo": "1",
        "pageHelp.endPage": "1",
    }
    headers = {
        "Referer": "https://www.sse.com.cn/assortment/stock/list/share/",
        "User-Agent": "Mozilla/5.0",
    }
    with requests.Session() as session:
        session.trust_env = not direct
        limiter.acquire()
        response = session.get(
            "https://query.sse.com.cn/sseQuery/commonQuery.do",
            params=params,
            headers=headers,
            timeout=(8, 20),
        )
        response.raise_for_status()
        payload = response.json()

    raw = pd.DataFrame(payload["result"])
    expected_count = int(payload["pageHelp"]["total"])
    if raw.empty or len(raw) != expected_count:
        raise ValueError(f"Incomplete SSE list: expected {expected_count}, received {len(raw)}")

    result = pd.DataFrame({
        "symbol": raw["A_STOCK_CODE"].astype(str).str.strip().str.zfill(6),
        "name": raw["SEC_NAME_CN"].astype("string").str.strip(),
        "market": "SH",
        "asset_type": "stock",
        "list_date": pd.to_datetime(raw["LIST_DATE"], errors="raise").dt.strftime("%Y%m%d"),
        "sector": "主板",
    })
    if not result["symbol"].str.fullmatch(r"60\d{4}").all():
        raise ValueError("SSE main-board list contains unexpected stock codes")
    if result["symbol"].duplicated().any():
        raise ValueError("SSE list contains duplicate stock codes")
    if result["name"].isna().any() or result["name"].eq("").any():
        raise ValueError("SSE list contains missing company names")
    if result["list_date"].isna().any():
        raise ValueError("SSE list contains missing listing dates")
    return result.sort_values("symbol").reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/universe_repair.csv"))
    parser.add_argument("--direct", action="store_true", help="Ignore HTTP proxy environment variables for this session")
    parser.add_argument("--rpm", type=float, default=50)
    args = parser.parse_args()
    result = fetch_sse_main_board(direct=args.direct, rpm=args.rpm)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    result.to_csv(temporary, index=False)
    temporary.replace(args.output)
    print(f"Validated {len(result)} SSE main-board stocks; saved to {args.output}")


if __name__ == "__main__":
    main()
