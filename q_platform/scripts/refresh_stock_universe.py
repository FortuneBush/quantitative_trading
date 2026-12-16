"""Export current SSE, SZSE and BSE stock lists, without writing SQLite.

Uses the same exchange endpoints/fields as AkShare stock_info_*_name_code.
Every HTTP request, including every BSE page, acquires a shared RPM token.
The CSV is replaced only after all four source datasets pass validation.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

import pandas as pd
import requests

from q_platform.data.base_fetcher import RateLimiter


class ExchangeLists:
    def __init__(self, *, direct: bool = False, rpm: float = 50, retry_wait: float = 5.0):
        self.retry_wait = retry_wait
        self.session = requests.Session()
        self.session.trust_env = not direct
        self.session.headers.update({"User-Agent": "Mozilla/5.0"})
        self.limiter = RateLimiter(rpm=rpm)
        self.counts: dict[str, int] = {}

    def request(self, method: str, url: str, *, attempts: int = 6, **kwargs) -> requests.Response:
        """失败（超时、代理断开、4xx/5xx）时等待递增的时间后重试；北交所网站经代理访问时经常超时。"""
        for attempt in range(1, attempts + 1):
            self.limiter.acquire()
            try:
                response = self.session.request(method, url, timeout=(30, 60), **kwargs)
                response.raise_for_status()
                return response
            except requests.RequestException as exc:
                if attempt == attempts:
                    raise
                wait = self.retry_wait * attempt
                print(f"{urlsplit(url).netloc} 第 {attempt} 次请求失败（{type(exc).__name__}），{wait:.0f}s 后重试", flush=True)
                time.sleep(wait)
        raise AssertionError("unreachable")

    @staticmethod
    def normalize(raw: pd.DataFrame, *, code: str, name: str, date: str,
                  market: str, sector: str | pd.Series) -> pd.DataFrame:
        # Excel serializes the SZSE code as an integer; preserve leading zeros.
        result = pd.DataFrame({
            "symbol": raw[code].astype(str).str.replace(r"\.0$", "", regex=True).str.strip().str.zfill(6),
            "name": raw[name].astype("string").str.strip(),
            "market": market,
            "asset_type": "stock",
            "list_date": pd.to_datetime(raw[date].astype(str), errors="raise").dt.strftime("%Y%m%d"),
            "sector": sector,
        })
        if result.empty or result.isna().any().any():
            raise ValueError(f"{market}: missing list data")
        if not result["symbol"].str.fullmatch(r"\d{6}").all() or result["symbol"].duplicated().any():
            raise ValueError(f"{market}: invalid or duplicate symbols")
        if result["name"].eq("").any():
            raise ValueError(f"{market}: missing company names")
        return result

    def shanghai(self, kind: str, sector: str) -> pd.DataFrame:
        params = {
            "STOCK_TYPE": kind,
            "REG_PROVINCE": "", "CSRC_CODE": "", "STOCK_CODE": "",
            "sqlId": "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L",
            "COMPANY_STATUS": "2,4,5,7,8", "type": "inParams", "isPagination": "true",
            "pageHelp.cacheSize": "1", "pageHelp.beginPage": "1",
            "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1", "pageHelp.endPage": "1",
        }
        payload = self.request(
            "GET", "https://query.sse.com.cn/sseQuery/commonQuery.do", params=params,
            headers={"Referer": "https://www.sse.com.cn/assortment/stock/list/share/"},
        ).json()
        raw = pd.DataFrame(payload["result"])
        expected = int(payload["pageHelp"]["total"])
        if len(raw) != expected:
            raise ValueError(f"SH {sector}: expected {expected}, received {len(raw)}")
        self.counts[f"SH_{sector}"] = expected
        result = self.normalize(raw, code="A_STOCK_CODE", name="SEC_NAME_CN", date="LIST_DATE", market="SH", sector=sector)
        pattern = r"60\d{4}" if kind == "1" else r"68[89]\d{3}"
        if not result["symbol"].str.fullmatch(pattern).all():
            raise ValueError(f"SH {sector}: unexpected symbol prefix")
        return result

    def shenzhen(self) -> pd.DataFrame:
        response = self.request("GET", "https://www.szse.cn/api/report/ShowReport", params={
            "SHOWTYPE": "xlsx", "CATALOGID": "1110", "TABKEY": "tab1",
        })
        raw = pd.read_excel(BytesIO(response.content))
        result = self.normalize(raw, code="A股代码", name="A股简称", date="A股上市日期", market="SZ", sector=raw["板块"])
        if not result["symbol"].str.fullmatch(r"[03]\d{5}").all():
            raise ValueError("SZ: unexpected symbol prefix")
        if not {"主板", "创业板"} <= set(result["sector"]):
            raise ValueError("SZ: incomplete board coverage in official XLSX export")
        self.counts["SZ_主板"] = int(result["sector"].eq("主板").sum())
        self.counts["SZ_创业板"] = int(result["sector"].eq("创业板").sum())
        return result

    def beijing(self) -> pd.DataFrame:
        def fetch_page(page: int) -> dict:
            response = self.request("POST", "https://www.bse.cn/nqxxController/nqxxCnzq.do", data={
                "page": str(page), "typejb": "T", "xxfcbj[]": "2", "xxzqdm": "",
                "sortfield": "xxzqdm", "sorttype": "asc",
            })
            body = response.text
            payload = json.loads(body[body.find("["):body.rfind("]") + 1])[0]
            if int(payload["number"]) != page:
                raise ValueError(f"BJ: returned the wrong page for request {page}")
            return payload

        first = fetch_page(0)
        expected = int(first["totalElements"])
        total_pages = int(first["totalPages"])
        rows = list(first["content"])
        for page in range(1, total_pages):
            payload = fetch_page(page)
            if int(payload["totalElements"]) != expected or int(payload["totalPages"]) != total_pages:
                raise ValueError("BJ: list changed during pagination; run again")
            rows.extend(payload["content"])
        if len(rows) != expected:
            raise ValueError(f"BJ: expected {expected}, received {len(rows)}")
        result = self.normalize(pd.DataFrame(rows), code="xxzqdm", name="xxzqjc", date="fxssrq", market="BJ", sector="北交所")
        if not result["symbol"].str.fullmatch(r"[489]\d{5}").all():
            raise ValueError("BJ: unexpected symbol prefix")
        self.counts["BJ_北交所"] = expected
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/stocks_current.csv"))
    parser.add_argument("--direct", action="store_true", help="Disable HTTP proxy environment variables for this session")
    parser.add_argument("--rpm", type=float, default=50)
    args = parser.parse_args()
    source = ExchangeLists(direct=args.direct, rpm=args.rpm)
    frames = []
    try:
        for label, fetch in [
            ("SH 主板", lambda: source.shanghai("1", "主板")),
            ("SH 科创板", lambda: source.shanghai("8", "科创板")),
            ("SZ", source.shenzhen),
            ("BJ", source.beijing),
        ]:
            frame = fetch()
            print(f"{label}: validated {len(frame)} stocks", flush=True)
            frames.append(frame)
    finally:
        source.session.close()
    result = pd.concat(frames, ignore_index=True).sort_values(["market", "symbol"])
    if result["symbol"].duplicated().any():
        raise ValueError("Duplicate symbol across exchanges")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + ".tmp")
    result.to_csv(temporary, index=False)
    temporary.replace(args.output)
    metadata = {
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "stock_count": len(result), "source_counts": source.counts,
        "sources": [
            "https://www.sse.com.cn/assortment/stock/list/share/",
            "https://www.szse.cn/market/product/stock/list/index.html",
            "https://www.bse.cn/nq/listedcompany.html",
        ],
    }
    args.output.with_suffix(".meta.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    print(f"Saved {len(result)} stocks to {args.output}")


if __name__ == "__main__":
    main()
