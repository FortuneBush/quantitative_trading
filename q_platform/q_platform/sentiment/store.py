"""消息面与题材数据的存储（data/sentiment.db）和采集。

快讯、人气榜、题材成分都没有历史接口，只能从开始采集那天起逐日积累，所以：

* 每条快讯记录"发布时间"和"首次采到的时间"，检验时只能用首次采到之后的；
* 题材成分按区间保存（first_seen ~ last_seen）：某天的成分只能用当天或之前采到的快照；
* 任何一个来源失败只跳过它自己。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from q_platform.data.reference import SHANGHAI, iso

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS boards (code TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members (
    code TEXT NOT NULL, symbol TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, precise INTEGER NOT NULL, reason TEXT,
    PRIMARY KEY (code, symbol, first_seen)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS snapshots (day TEXT PRIMARY KEY, rows INTEGER NOT NULL, taken_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS news (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, published_at TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, first_seen TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS news_time ON news(published_at);
CREATE TABLE IF NOT EXISTS hot_stocks (taken_at TEXT NOT NULL, rank INTEGER NOT NULL, symbol TEXT NOT NULL, name TEXT, PRIMARY KEY (taken_at, rank));
CREATE TABLE IF NOT EXISTS cctv (day TEXT NOT NULL, seq INTEGER NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL, PRIMARY KEY (day, seq));
CREATE TABLE IF NOT EXISTS predictions (
    made_for TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, name TEXT NOT NULL, rank INTEGER NOT NULL, score REAL,
    detail TEXT, created_at TEXT NOT NULL, timely INTEGER NOT NULL, PRIMARY KEY (made_for, kind, key));
CREATE TABLE IF NOT EXISTS outcomes (
    made_for TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, horizon INTEGER NOT NULL, still_hot INTEGER, excess REAL,
    PRIMARY KEY (made_for, kind, key, horizon));
"""
CENTER = "https://datacenter.eastmoney.com/securities/api/data/v1/get"


def connect(path: str = "data/sentiment.db") -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)
    conn.executescript(DDL)
    return conn


def now() -> datetime:
    return datetime.now(SHANGHAI)


def stamp(moment: Optional[datetime] = None) -> str:
    return (moment or now()).strftime("%Y-%m-%d %H:%M:%S")


# ---- 题材成分 ---------------------------------------------------------------------

def fetch_members(session: Any = None, size: int = 5000, retries: int = 4, workers: int = 4) -> List[Dict[str, Any]]:
    """东财"所属板块"全表：股票 → 板块（行业、概念、地域都在里面）。"""

    import time
    from concurrent.futures import ThreadPoolExecutor

    import requests

    session = session or requests.Session()

    def fetch(page: int) -> Dict[str, Any]:
        for attempt in range(retries + 1):
            try:
                return session.get(CENTER, params={
                    "reportName": "RPT_F10_CORETHEME_BOARDTYPE",
                    "columns": "SECURITY_CODE,NEW_BOARD_CODE,BOARD_NAME,IS_PRECISE,SELECTED_BOARD_REASON", "pageNumber": page, "pageSize": size,
                    "sortColumns": "SECURITY_CODE,NEW_BOARD_CODE", "sortTypes": "1,1", "source": "HSF10", "client": "PC"},
                    timeout=(15, 60)).json()["result"]
            except Exception:  # noqa: BLE001
                if attempt == retries:
                    raise
                time.sleep(2 * (attempt + 1))
        raise AssertionError("unreachable")

    first = fetch(1)
    out, expected = list(first["data"]), int(first["count"])
    with ThreadPoolExecutor(workers) as pool:
        for result in pool.map(fetch, range(2, int(first["pages"]) + 1)):
            out += result["data"]
    if abs(len(out) - expected) > expected * 0.002:
        raise ValueError("题材归属应有 {} 行，只取到 {} 行".format(expected, len(out)))
    return out


# 不是"题材"的板块：交易属性、持仓属性、指数成分、业绩状态等，会天天霸榜，没有信息量
NOT_THEME = re.compile(
    "昨日|连板|首板|涨停|打板|破净|破发|破增发|融资融券|股通|重仓|持股|持金|成份|成分|MSCI|标普|富时|罗素|上证|深成|深证|中证|沪深|创业板|科创板|"
    "北证|HS300|AH股|B股|A股|GDR|ST股|次新|新股|IPO|微盘|小盘|大盘|中盘|低价|高价|百元|价值股|成长股|红利|高股息|茅指数|宁组合|"
    "基金|社保|QFII|证金|汇金|股权激励|股权转让|举牌|回购|增持|减持|解禁|转债|预增|预减|预亏|预盈|扭亏|季报|年报|中报|机构|昨高|"
    "最近多板|专精特新|标准普尔|连续亏损|分红|风险提示|增发|定增|超跌|股东户数|趋势股|反转股|背景|控制权|养老金|新进|股权分散|股权集中|风格|微利股|权重股|题材股|周期股|行业龙头|海外业务|参股|创投|金股|密集调研|超级品牌|中字头|预案|首亏|低市|高市|活跃股|百日|历史新高|新低|近期|稀缺资源|贬值受益|壳资源|送转|退市|注册制|东方财富热股|热股|央视50|同股|独角兽")


def board_kind(name: str, code: str, industries: Sequence[str]) -> str:
    if name.endswith("板块") and len(name) <= 6:
        return "region"
    if name in industries or name.rstrip("ⅠⅡⅢ") in industries or name.endswith(("Ⅱ", "Ⅲ")):
        return "industry"
    return "other" if NOT_THEME.search(name) else "theme"


def record_members(conn: sqlite3.Connection, rows: Sequence[Dict[str, Any]], day: str, industries: Sequence[str] = ()) -> Dict[str, int]:
    """并入区间表：上一次快照里就有的延长 last_seen，新出现的另起一段。同一天重复采集是幂等的。"""

    last = conn.execute("SELECT MAX(day) FROM snapshots WHERE day < ?", (day,)).fetchone()[0]
    boards: Dict[str, str] = {}
    pairs: Dict[Tuple[str, str], Tuple[int, str]] = {}
    for r in rows:
        code, symbol = r.get("NEW_BOARD_CODE"), str(r.get("SECURITY_CODE") or "")
        if code and r.get("BOARD_NAME") and re.fullmatch(r"\d{6}", symbol):
            boards[code] = str(r["BOARD_NAME"]).strip()
            pairs[(code, symbol)] = (int(str(r.get("IS_PRECISE") or 0) == "1"), (r.get("SELECTED_BOARD_REASON") or "").strip()[:300])
    if len(pairs) < 1000 and last:
        raise ValueError("题材归属只有 {} 条，拒绝入库".format(len(pairs)))
    open_rows = {(c, s): f for c, s, f in conn.execute("SELECT code, symbol, first_seen FROM members WHERE last_seen >= ?", (last or day,))}
    added = 0
    with conn:
        for code, name in boards.items():
            conn.execute("INSERT INTO boards VALUES (?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name = excluded.name, kind = excluded.kind, "
                         "last_seen = MAX(last_seen, excluded.last_seen)", (code, name, board_kind(name, code, industries), day, day))
        for (code, symbol), (precise, reason) in pairs.items():
            start = open_rows.get((code, symbol))
            if start:
                conn.execute("UPDATE members SET last_seen = MAX(last_seen, ?), precise = ?, reason = ? WHERE code = ? AND symbol = ? AND first_seen = ?",
                             (day, precise, reason, code, symbol, start))
            else:
                conn.execute("INSERT INTO members VALUES (?,?,?,?,?,?)", (code, symbol, day, day, precise, reason))
                added += 1
        conn.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?)", (day, len(pairs), stamp()))
    return {"boards": len(boards), "pairs": len(pairs), "added": added}


def reclassify(conn: sqlite3.Connection, industries: Sequence[str]) -> Dict[str, int]:
    """过滤规则或行业名单变了以后，对已入库的板块重新归类。"""

    with conn:
        for code, name in conn.execute("SELECT code, name FROM boards").fetchall():
            conn.execute("UPDATE boards SET kind = ? WHERE code = ?", (board_kind(name, code, industries), code))
    return dict(conn.execute("SELECT kind, COUNT(*) FROM boards GROUP BY kind").fetchall())


def members_on(conn: sqlite3.Connection, day: str, kind: str = "theme") -> Tuple[Optional[str], Dict[str, List[str]], Dict[str, str]]:
    """某天能用的题材成分：当天或之前最近一次快照。返回 (快照日, {题材代码: [股票]}, {代码: 名称})。"""

    snap = conn.execute("SELECT MAX(day) FROM snapshots WHERE day <= ?", (day,)).fetchone()[0]
    if not snap:
        return None, {}, {}
    names = dict(conn.execute("SELECT code, name FROM boards WHERE kind = ?", (kind,)).fetchall())
    out: Dict[str, List[str]] = {}
    for code, symbol in conn.execute("SELECT code, symbol FROM members WHERE first_seen <= ? AND last_seen >= ?", (snap, snap)):
        if code in names:
            out.setdefault(code, []).append(symbol)
    return snap, out, {c: names[c] for c in out}


# ---- 快讯、人气榜、新闻联播 ----------------------------------------------------------

def _clean(value: Any) -> str:
    text = "" if value is None or value != value else str(value)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).strip()


def news_key(title: str, content: str) -> str:
    """同一条消息在不同来源的措辞基本相同：按正文去掉标点后的前 40 个字去重。"""

    text = re.sub(r"^【[^】]*】", "", content or title)
    text = re.sub(r"^财联社\d+月\d+日电[，,]?", "", text)
    text = re.sub(r"[\W_]+", "", text)[:40] or re.sub(r"[\W_]+", "", title)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:20]


def _cls(ak: Any) -> List[Tuple[str, str, str]]:
    f = ak.stock_info_global_cls(symbol="全部")
    return [(_clean(r["标题"]), _clean(r["内容"]), "{} {}".format(r["发布日期"], r["发布时间"])) for r in f.to_dict("records")]


def _titled(name: str, text: str) -> Callable[[Any], List[Tuple[str, str, str]]]:
    def fetch(ak: Any) -> List[Tuple[str, str, str]]:
        return [(_clean(r.get("标题")), _clean(r.get(text)), str(r["发布时间"])) for r in getattr(ak, name)().to_dict("records")]
    return fetch


NEWS_SOURCES: Dict[str, Callable[[Any], List[Tuple[str, str, str]]]] = {
    "财联社": _cls, "东方财富": _titled("stock_info_global_em", "摘要"), "同花顺": _titled("stock_info_global_ths", "内容"),
    "富途": _titled("stock_info_global_futu", "内容")}


def collect_news(conn: sqlite3.Connection, ak: Any, sources: Optional[Dict[str, Callable]] = None) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    seen = stamp()
    for source, fetch in (sources or NEWS_SOURCES).items():
        try:
            rows = fetch(ak)
        except Exception as exc:  # noqa: BLE001
            result[source] = "失败：" + str(exc)[:80]
            LOG.warning("%s 快讯失败: %s", source, str(exc)[:120])
            continue
        before = conn.total_changes
        with conn:
            for title, content, when in rows:
                if not (title or content) or not iso(when[:10]):
                    continue
                title = title or (content[1: content.index("】")] if content.startswith("【") and "】" in content else content[:40])
                conn.execute("INSERT OR IGNORE INTO news VALUES (?,?,?,?,?,?)",
                             (news_key(title, content), source, when[:19], title, content, seen))
        result[source] = conn.total_changes - before
    return result


HOT_URL = "https://emappdata.eastmoney.com/stockrank/getAllCurrentList"
HOT_QUERY = {"appId": "appId01", "globalId": "786e4c21-70dc-435a-93bb-38", "marketType": "", "pageNo": 1, "pageSize": 100}


def fetch_hot(timeout: float = 15.0) -> List[Tuple[int, str]]:
    """东财人气榜前 100 名：(排名, 6 位代码)。

    只请求排名接口。akshare 的 stock_hot_rank_em 接着还要向 push2.eastmoney.com 取简称和价格，那个接口经代理基本不通，
    它一失败整张榜就丢了（2026-12-23 全天如此）；简称用自己库里的，见 collect_hot。
    """

    import requests

    answer = requests.post(HOT_URL, json=HOT_QUERY, timeout=timeout)
    answer.raise_for_status()
    rows = [(int(r["rk"]), str(r["sc"])[-6:]) for r in answer.json().get("data") or []]
    if not rows or any(not re.fullmatch(r"\d{6}", symbol) for _, symbol in rows):
        raise ValueError("人气榜返回的内容不对")
    return rows


def stock_names(market: Path) -> Dict[str, str]:
    """原始库里的股票简称（代码 -> 简称）；库不在或读不了就返回空，由调用方决定怎么办。"""

    if not market.exists():
        return {}
    conn = sqlite3.connect("file:{}?mode=ro".format(market.as_posix()), uri=True)
    try:
        return {s: re.sub(r"\s+", "", n) for s, n in conn.execute("SELECT symbol, name FROM instruments WHERE asset_type = 'stock' AND name IS NOT NULL")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def collect_hot(conn: sqlite3.Connection, names: Optional[Dict[str, str]] = None,
                fetch: Callable[[], Sequence[Tuple[int, str]]] = fetch_hot) -> int:
    """记一次人气榜快照。names 是代码 -> 简称；查不到的沿用以前采到过的简称，再没有就留空，不编。"""

    rows = fetch()
    known = dict(conn.execute("SELECT symbol, name FROM hot_stocks WHERE name IS NOT NULL AND name != '' ORDER BY taken_at"))
    known.update({s: n for s, n in (names or {}).items() if n})
    seen = stamp()
    with conn:
        conn.executemany("INSERT OR REPLACE INTO hot_stocks VALUES (?,?,?,?)", [(seen, rank, symbol, known.get(symbol)) for rank, symbol in rows])
    return len(rows)


def collect_cctv(conn: sqlite3.Connection, ak: Any, days: Sequence[str]) -> Dict[str, Any]:
    done = {r[0] for r in conn.execute("SELECT DISTINCT day FROM cctv")}
    result: Dict[str, Any] = {"days": 0, "failed": []}
    for day in days:
        if day in done:
            continue
        try:
            f = ak.news_cctv(date=day.replace("-", ""))
            if f is None or not len(f):
                raise ValueError("没有内容")
        except Exception as exc:  # noqa: BLE001
            result["failed"].append(day)
            LOG.warning("新闻联播 %s 失败: %s", day, str(exc)[:100])
            continue
        with conn:
            conn.executemany("INSERT OR REPLACE INTO cctv VALUES (?,?,?,?)",
                             [(day, i, _clean(r["title"]), _clean(r["content"])) for i, r in enumerate(f.to_dict("records"))])
        result["days"] += 1
    return result


def recent_days(count: int, until: Optional[datetime] = None) -> List[str]:
    """最近几天（自然日）；新闻联播 19:30 播完、稿件更晚，当天 21 点前不取当天的。"""

    moment = until or now()
    last = moment.date() if moment.hour >= 21 else moment.date() - timedelta(days=1)
    return [(last - timedelta(days=i)).isoformat() for i in range(count)][::-1]
