"""申万行业的时点归属：某只股票在某天属于哪个行业（含行业标准切换之前的旧代码）。

来源是申万宏源研究网站的两份公开表格。该站证书链不完整，下载时跳过证书校验；文件只当表格解析，且先做内容核对再入库。
"""

from __future__ import annotations

import io
import re
import sqlite3
from typing import Any, Dict, List, Tuple

BASE = "https://www.swsresearch.com/swindex/pdf/SwClass2021/"
DDL = """
CREATE TABLE IF NOT EXISTS industry (symbol TEXT NOT NULL, start_date TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY (symbol, start_date));
CREATE TABLE IF NOT EXISTS industry_names (code TEXT PRIMARY KEY, level1 TEXT, level2 TEXT, level3 TEXT);
"""


def download(retries: int = 4) -> Tuple[Any, Any]:
    import time
    import warnings

    import pandas as pd
    import requests

    frames = []
    for name in ("StockClassifyUse_stock.xls", "SwClassCode_2021.xls"):
        for attempt in range(retries + 1):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    body = requests.get(BASE + name, timeout=(30, 90), verify=False, headers={"User-Agent": "Mozilla/5.0"})
                body.raise_for_status()
                break
            except requests.RequestException:
                if attempt == retries:
                    raise
                time.sleep(3 * (attempt + 1))
        frames.append(pd.read_excel(io.BytesIO(body.content), dtype=str))
    return frames[0], frames[1]


def store(conn: sqlite3.Connection, history: Any, names: Any) -> Dict[str, int]:
    conn.executescript(DDL)
    rows = [(str(r["股票代码"]).zfill(6), str(r["计入日期"])[:10], str(r["行业代码"])) for r in history.to_dict("records")]
    good = [r for r in rows if re.fullmatch(r"\d{6}", r[0]) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r[1]) and re.fullmatch(r"\d{6}", r[2])]
    if len(good) < 0.99 * len(rows) or len({r[0] for r in good}) < 5000:
        raise ValueError("申万行业归属表内容异常：{} 行里只有 {} 行可用".format(len(rows), len(good)))
    clean = lambda v: None if v is None or v != v else str(v).strip()  # noqa: E731
    with conn:
        conn.execute("DELETE FROM industry")
        conn.executemany("INSERT OR REPLACE INTO industry VALUES (?,?,?)", good)
        conn.executemany("INSERT OR REPLACE INTO industry_names VALUES (?,?,?,?)",
                         [(str(r["行业代码"]), clean(r["一级行业名称"]), clean(r["二级行业名称"]), clean(r["三级行业名称"])) for r in names.to_dict("records")])
    return {"rows": len(good), "stocks": len({r[0] for r in good}), "codes": len(names)}


def load(conn: sqlite3.Connection) -> List[Tuple[str, str, str]]:
    conn.executescript(DDL)
    return conn.execute("SELECT symbol, start_date, code FROM industry ORDER BY symbol, start_date").fetchall()


def all_names(conn: sqlite3.Connection) -> List[str]:
    """各级行业名（含去掉 Ⅱ / Ⅲ 后缀的写法），用来把行业板块和题材分开。"""

    conn.executescript(DDL)
    names = {n for row in conn.execute("SELECT level1, level2, level3 FROM industry_names") for n in row if n}
    return sorted(names | {n.rstrip("ⅠⅡⅢ") for n in names})


def level2_names(conn: sqlite3.Connection) -> Dict[str, str]:
    conn.executescript(DDL)
    return {c[:4]: n for c, n in conn.execute("SELECT code, level2 FROM industry_names WHERE level2 IS NOT NULL AND level3 IS NULL")}
