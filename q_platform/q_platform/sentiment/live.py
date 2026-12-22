"""实时采集与看板：快讯、持仓公告、盘面，几分钟一轮，生成自动刷新的网页。

    scripts/live.sh start | stop | status        # 在服务器上常驻
    ssh -N -L 8899:127.0.0.1:8899 <服务器>         # 本机转发后打开 http://127.0.0.1:8899

* 快讯每 2 分钟、持仓股公告每 10 分钟、人气榜每 30 分钟；新闻联播、题材成分每天一次；
* 交易时段（9:15~15:05）独立线程滚动取全市场报价（持仓优先，约 3 分钟一轮），算实时情绪和题材热度，**只用于看板，不写入行情库**；
* 任何一个来源失败只记在页面底部，不影响其他部分；
* 网页只绑定 127.0.0.1，没有登录，不要改成对外监听。

看板只陈列事实和历史规律，不给买卖建议。
"""

from __future__ import annotations

import html
import json
import logging
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import daily, groups, store
from q_platform.sentiment import mood as moods
from q_platform.sentiment.tagging import KEY_LEVEL, Tagger, heating
from q_platform.universe.pool import PoolData

LOG = logging.getLogger(__name__)
EVERY = {"news": 120, "quotes": 60, "notices": 600, "hot": 1800}
LIVE_DDL = """
CREATE TABLE IF NOT EXISTS sightings (id TEXT NOT NULL, source TEXT NOT NULL, first_seen TEXT NOT NULL, PRIMARY KEY (id, source));
CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, symbol TEXT NOT NULL, title TEXT NOT NULL, kind TEXT, published_at TEXT NOT NULL, first_seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pulse (taken_at TEXT PRIMARY KEY, up_ratio REAL, median REAL, limit_up INTEGER, limit_down INTEGER, broken INTEGER, amount REAL);
"""


# ---- 采集 ------------------------------------------------------------------------

def _get(url: str, retries: int = 2, referer: str = "", budget: float = 30.0, **kw: Any) -> Any:
    """GET，带总时限：代理有时一点点地吐数据，单次读取不超时但整体要好几分钟。"""

    import requests

    headers = {"User-Agent": "Mozilla/5.0"}
    if referer:
        headers["Referer"] = referer
    for attempt in range(retries + 1):
        began = time.time()
        try:
            with requests.get(url, headers=headers, stream=True, **kw) as r:
                r.raise_for_status()
                body = b""
                for chunk in r.iter_content(8192):
                    body += chunk
                    if time.time() - began > budget:
                        raise requests.Timeout("超过 {:.0f} 秒".format(budget))
                r._content = body
                return r
        except requests.RequestException:
            if attempt == retries:
                raise
            time.sleep(1 + attempt)
    raise AssertionError("unreachable")


def limit_prices(symbol: str, prev: float) -> Tuple[float, float]:
    """按板块算涨跌停价：创业板、科创板 20%，主板 10%（2026-07-06 起主板 ST 也是 10%）。四舍五入到分。"""

    rate = 0.2 if symbol.startswith(("30", "68")) else 0.1
    cents = prev * 100
    return int(cents * (1 + rate) + 0.5 + 1e-6) / 100, int(cents * (1 - rate) + 0.5 + 1e-6) / 100


def parse_quotes(text: str) -> List[Tuple]:
    """新浪批量报价：代码、名称、现价、昨收、开盘、最高、最低、涨停价、跌停价、成交额（元）、时间。"""

    out = []
    for line in text.split(";"):
        head, _, body = line.partition('="')
        f = body.strip('"\n ').split(",")
        symbol = head.strip()[-6:]
        if len(f) < 32 or not symbol.isdigit():
            continue
        try:
            opened, prev, price, high, low = (float(x) for x in f[1:6])
            if price <= 0 or prev <= 0:
                continue                                          # 停牌或尚无报价
            out.append((symbol, f[0], price, prev, opened, high, low) + limit_prices(symbol, prev) + (float(f[9]), "{} {}".format(f[30], f[31])))
        except ValueError:
            continue
    return out


QUOTE_COLUMNS = ["symbol", "name", "price", "prev", "open", "high", "low", "up", "down", "amount", "time"]


class QuoteFeed:
    """滚动报价：关注的股票优先，其余分批轮流取，到一批更新一批；某批失败时沿用它上一次的报价。"""

    def __init__(self, symbols: Sequence[str], first: Callable[[], Sequence[str]], size: int = 400, workers: int = 2,
                 get: Callable[..., Any] = _get) -> None:
        self.symbols, self.first, self.size, self.workers, self.get = list(symbols), first, size, workers, get
        self.rows: Dict[str, Tuple] = {}
        self.at: Dict[str, float] = {}
        self.lock = threading.Lock()
        self.failed = 0

    def fetch(self, part: Sequence[str]) -> bool:
        try:
            r = self.get("https://hq.sinajs.cn/list=" + ",".join(("sh" if s[0] == "6" else "sz") + s for s in part), referer="https://finance.sina.com.cn", retries=1)
            r.encoding = "gbk"
            rows = parse_quotes(r.text)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("一批报价失败: %s", str(exc)[:100])
            return False
        with self.lock:
            for row in rows:
                self.rows[row[0]], self.at[row[0]] = row, time.time()
        return True

    def cycle(self) -> None:
        watch = [s for s in self.first() if s[0] in "036"]
        rest = [s for s in self.symbols if s not in set(watch)]
        if watch:
            self.fetch(watch)
        with ThreadPoolExecutor(self.workers) as pool:
            done = list(pool.map(self.fetch, [rest[i: i + self.size] for i in range(0, len(rest), self.size)]))
        self.failed = done.count(False)

    def snapshot(self, max_age: float) -> Tuple[pd.DataFrame, float]:
        """(报价表, 覆盖率)。超过 max_age 秒没更新的不用。"""

        now = time.time()
        with self.lock:
            rows = [r for s, r in self.rows.items() if now - self.at[s] <= max_age]
        frame = pd.DataFrame(rows, columns=QUOTE_COLUMNS).set_index("symbol")
        frame["pct"] = frame["price"] / frame["prev"] - 1
        return frame, len(frame) / max(1, len(self.symbols))

    def run(self, active: Callable[[], bool], every: float) -> None:
        while True:
            began = time.time()
            if active() or not self.rows:
                self.cycle()
            time.sleep(max(5.0, every - (time.time() - began)))


def pulse_of(q: pd.DataFrame) -> Dict[str, float]:
    plain = q[~q["name"].str.contains("ST|退|^N|^C(?=[\u4e00-\u9fa5])", regex=True)]
    up = plain["price"] >= plain["up"] - 0.0051
    return {"up_ratio": float((plain["pct"] > 0).mean()), "median": float(plain["pct"].median()), "limit_up": int(up.sum()),
            "limit_down": int((plain["price"] <= plain["down"] + 0.0051).sum()),
            "broken": int((~up & (plain["high"] >= plain["up"] - 0.0051)).sum()), "amount": float(q["amount"].sum())}


def fetch_notices(symbols: Sequence[str]) -> List[Tuple[str, str, str, str, str]]:
    out = []
    for i in range(0, len(symbols), 40):
        body = _get("https://np-anotice-stock.eastmoney.com/api/security/ann", params={
            "sr": -1, "page_size": 60, "page_index": 1, "ann_type": "A", "client_source": "web", "stock_list": ",".join(symbols[i: i + 40])}).json()
        for x in body["data"]["list"]:
            title = x["title"].split(":", 1)[-1].split("：", 1)[-1]
            out.append((x["art_code"], x["codes"][0]["stock_code"], title, "、".join(c["column_name"] for c in x["columns"])[:40], x["display_time"][:19]))
    return out


def _key_telegraph(ak: Any) -> List[Tuple[str, str, str]]:
    f = ak.stock_info_global_cls(symbol="重点")
    return [(store._clean(r["标题"]), store._clean(r["内容"]), "{} {}".format(r["发布日期"], r["发布时间"])) for r in f.to_dict("records")]


def bounded(fetch: Callable[[], Any], budget: float) -> Any:
    """在限定时间内执行；超时就放弃等待（后台线程自行结束）。"""

    pool = ThreadPoolExecutor(1)
    job = pool.submit(fetch)
    pool.shutdown(wait=False)
    wait([job], timeout=budget)
    if not job.done():
        raise TimeoutError("超过 {:.0f} 秒没有返回".format(budget))
    return job.result()


SOURCES = dict(store.NEWS_SOURCES, **{"财联社重点": _key_telegraph})


def collect_news(conn: sqlite3.Connection, ak: Any, sources: Optional[Dict[str, Callable]] = None, budget: float = 25.0) -> Dict[str, Any]:
    """和 store.collect_news 一样入库，另外记录每条消息出现在哪些来源（多家同时报道的更重要）。"""

    cached: Dict[str, List[Tuple[str, str, str]]] = {}
    errors: Dict[str, str] = {}
    chosen = sources or SOURCES
    pool = ThreadPoolExecutor(len(chosen))                              # 只并行抓取，写库在下面串行
    jobs = {name: pool.submit(fetch, ak) for name, fetch in chosen.items()}
    pool.shutdown(wait=False)
    wait(jobs.values(), timeout=budget)                                 # 慢的来源这一轮就不要了，不拖住别人
    for name, job in jobs.items():
        try:
            if not job.done():
                raise TimeoutError("超过 {:.0f} 秒没有返回".format(budget))
            cached[name] = job.result()
        except Exception as exc:  # noqa: BLE001
            errors[name] = str(exc)[:100]
    result = store.collect_news(conn, ak, {n: (lambda _ak, rows=rows: rows) for n, rows in cached.items()})
    with conn:
        conn.executemany("INSERT OR IGNORE INTO sightings VALUES (?,?,?)",
                         [(store.news_key(t, c), n, store.stamp()) for n, rows in cached.items() for t, c, _ in rows if t or c])
    result.update({n: "失败：" + e for n, e in errors.items()})
    return result


# ---- 关注名单 ---------------------------------------------------------------------

def watch_list(paper_db: str = "data/paper.db", extra: str = "data/watchlist.txt") -> Dict[str, str]:
    """{代码: 来源}。来源：模拟盘持仓，或 data/watchlist.txt 里手工写的（每行一个代码，# 后面是备注）。"""

    out: Dict[str, str] = {}
    if Path(paper_db).exists():
        conn = sqlite3.connect("file:{}?mode=ro".format(Path(paper_db).as_posix()), uri=True)
        try:
            for symbol, side, shares in conn.execute("SELECT symbol, side, SUM(COALESCE(shares, 0)) FROM trades GROUP BY symbol, side"):
                out[symbol] = out.get(symbol, 0) + (shares if side in ("buy", "add") else -1e12 if side == "delisted" else -shares)  # type: ignore
        except sqlite3.OperationalError:
            out = {}
        finally:
            conn.close()
        out = {s: "模拟盘" for s, n in out.items() if n > 0.5}  # type: ignore
    if Path(extra).exists():
        for line in Path(extra).read_text(encoding="utf-8").splitlines():
            code = line.split("#")[0].strip()
            if len(code) == 6 and code.isdigit():
                out[code] = "自选"
    return out


# ---- 汇总 ------------------------------------------------------------------------

class Board:
    """一天只需加载一次的东西：题材成分、近 60 天走势（用来合并主线）、股票简称、昨日情绪。"""

    def __init__(self, clean: str, conn: sqlite3.Connection, cache: Optional[str] = None) -> None:
        with PoolData(clean, cache_dir=cache) as data:
            calendar = data.calendar
            panel = moods.load_panel(data, calendar[calendar.index(data.last_date) - 330])
            flags = moods.limit_flags(panel)
            mood = moods.mood(panel, flags)
            self.calendar, self.last_date = calendar, data.last_date
            self.names = {s: n for s, n in data.conn.execute(
                "SELECT symbol, name FROM raw.instruments WHERE asset_type = 'stock' AND COALESCE(source, '') != 'baostock_delisted'") if s[0] in "036"}
        self.temperature = float(mood["temperature"].iloc[-1])
        self.streak = dict(zip(panel.symbols, flags["streak"][-1]))
        _, members, names = store.members_on(conn, store.now().strftime("%Y-%m-%d"))
        matrix, keys = groups.member_matrix(members, panel.symbols)
        keep = [i for i in range(len(keys)) if 8 <= (matrix[i] & flags["ok"][-1]).sum() <= 400]
        self.symbols, self.matrix = panel.symbols, matrix[keep]
        self.themes = [names[keys[i]] for i in keep]
        ret = groups.theme_features(panel, flags, self.matrix)["ret1"][-60:]
        self.moves = ret - np.nanmean(ret, axis=1, keepdims=True)
        self.tagger = Tagger(self.names, self.themes)
        self.day = store.now().date()

    def hot(self, q: pd.DataFrame, count: int = 12) -> List[Dict[str, Any]]:
        """实时题材：成分平均涨幅排序，同一主线合并。"""

        f = q.reindex(self.symbols)
        pct, up = f["pct"].to_numpy(), (f["price"] >= f["up"] - 0.0051).to_numpy(dtype=bool)
        ok = np.isfinite(pct)
        size = (self.matrix & ok).sum(1)
        with np.errstate(invalid="ignore", divide="ignore"):
            mean = (self.matrix * np.nan_to_num(np.clip(pct, -0.3, 0.3))).sum(1) / size
        order = [i for i in np.argsort(-np.nan_to_num(mean, nan=-9)) if size[i] >= 8]
        out = []
        for i, same in daily.main_lines(order, self.matrix, up, count, moves=self.moves):
            inside = np.where(self.matrix[i] & ok)[0]
            lead = sorted(inside, key=lambda c: (not up[c], -(self.streak.get(self.symbols[c], 0) if up[c] else 0), -pct[c]))[:3]
            out.append({"name": self.themes[i], "pct": float(mean[i]), "limits": int((self.matrix[i] & up).sum()), "count": int(size[i]),
                        "leaders": [(self.symbols[c], str(f["name"].iloc[c]), float(pct[c])) for c in lead],
                        "same": [self.themes[j] for j in same if mean[j] > 0.6 * mean[i]][:4] if mean[i] > 0 else []})
        return out


def tagged_news(conn: sqlite3.Connection, tagger: Tagger, since: str, watch: Dict[str, str]) -> List[Dict[str, Any]]:
    seen: Dict[str, List[str]] = {}
    for key, source in conn.execute("SELECT id, source FROM sightings"):
        seen.setdefault(key, []).append(source)
    out: List[Dict[str, Any]] = []
    by_title: Dict[str, Dict[str, Any]] = {}
    for key, source, when, title, content in conn.execute(
            "SELECT id, source, published_at, title, content FROM news WHERE published_at >= ? ORDER BY published_at DESC", (since,)):
        origins = seen.get(key, [source])
        media = {s.replace("重点", "") for s in origins}
        same = by_title.get(re.sub(r"[\W_]+", "", title))
        if same is not None:                                                # 不同来源正文不同但标题相同：合并来源
            extra = media - set(same["sources"])
            same["sources"] = sorted(media | set(same["sources"]))
            same["importance"] += min(2, len(extra))
            continue
        tag = tagger.tag(title, content, flagged="财联社重点" in origins, sources=len(media))
        mine = [s for s in tag.symbols if s in watch]
        out.append({"id": key, "time": when, "title": title, "content": content, "sources": sorted(media), "importance": tag.importance + (3 if mine else 0),
                    "tone": tag.tone, "symbols": tag.symbols, "themes": tag.themes, "mine": mine})
        by_title[re.sub(r"[\W_]+", "", title)] = out[-1]
    return out


def alerts(news: List[Dict[str, Any]], notices: List[Tuple], q: Optional[pd.DataFrame], pulse: Optional[Dict[str, float]], watch: Dict[str, str],
           names: Dict[str, str], temperature: float, now: datetime) -> List[Tuple[str, str, str]]:
    """需要留意的事：(级别 high / info, 标题, 说明)。只陈述事实和历史规律。"""

    out: List[Tuple[str, str, str]] = []
    label = lambda s: "{}（{}）".format(names.get(s, s), s)  # noqa: E731
    if q is not None:
        for s in watch:
            if s not in q.index:
                continue
            r = q.loc[s]
            if r["price"] <= r["down"] + 0.0051:
                out.append(("high", label(s) + " 跌停", "现价 {:.2f}，跌停时可能卖不出".format(r["price"])))
            elif r["price"] >= r["up"] - 0.0051:
                out.append(("info", label(s) + " 涨停", "现价 {:.2f}".format(r["price"])))
            elif abs(r["pct"]) >= 0.05:
                out.append(("high" if r["pct"] < 0 else "info", "{} {:+.1%}".format(label(s), r["pct"]), "单日波动超过 5%"))
    recent = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M")
    for n in news:
        if n["mine"] and n["time"] >= recent and len(n["symbols"]) <= 5:
            tone = "偏空" if n["tone"] < 0 else "偏多" if n["tone"] > 0 else "中性"
            out.append(("high" if n["tone"] < 0 else "info", "持仓相关快讯（{}）：{}".format(tone, "、".join(label(s) for s in n["mine"][:3])),
                        "{} {}".format(n["time"][11:16], n["title"])))
    for _, symbol, title, kind, when, tone in notices:
        if when >= (now - timedelta(days=2)).strftime("%Y-%m-%d") and tone <= -2:
            out.append(("high", "{} 公告".format(label(symbol)), "{} {}".format(when[5:16], title)))
    if pulse:
        if pulse["up_ratio"] < 0.2:
            out.append(("high", "普跌：只有 {:.0%} 的股票上涨".format(pulse["up_ratio"]), "跌停 {} 家".format(pulse["limit_down"])))
        if temperature >= 60 and pulse["up_ratio"] > 0.6:
            out.append(("info", "情绪偏热", "昨日情绪 {:.0f} 度。历史上这种时候次日开盘追最热板块，5 天平均跑输其他板块 0.76%".format(temperature)))
    return out


# ---- 网页 ------------------------------------------------------------------------

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--dim:#667085;--line:#e4e7ec;--up:#c9252d;--down:#0b7a4b;--warn:#fff4e5;--warnline:#f0b35a;--chip:#eef2f7}
@media(prefers-color-scheme:dark){:root{--bg:#11151b;--card:#1a2029;--ink:#e6e9ee;--dim:#98a2b3;--line:#2b333f;--up:#ff6b6b;--down:#3ecf8e;--warn:#33270f;--warnline:#a8741a;--chip:#252d39}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 "Microsoft YaHei","PingFang SC",system-ui,sans-serif}
main{max-width:1320px;margin:0 auto;padding:16px}h1{font-size:20px;margin:0}h2{font-size:15px;margin:0 0 10px}
header{display:flex;flex-wrap:wrap;gap:8px 20px;align-items:baseline;margin-bottom:14px}.dim{color:var(--dim)}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px;min-width:0}.stat b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
.cols{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,2fr);gap:14px;align-items:start}.cols>div{display:grid;gap:14px;min-width:0}
@media(max-width:900px){.cols{grid-template-columns:minmax(0,1fr)}}
.up{color:var(--up)}.down{color:var(--down)}table{width:100%;border-collapse:collapse}.scroll{overflow-x:auto}
th{color:var(--dim);font-weight:500;text-align:left;font-size:12px}th,td{padding:5px 6px;border-bottom:1px solid var(--line);vertical-align:top}td.n,th.n{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.alert{border-left:3px solid var(--line);padding:4px 10px;margin:6px 0}.alert.high{border-color:var(--warnline);background:var(--warn)}
.item{padding:8px 0;border-bottom:1px solid var(--line)}.item time{color:var(--dim);margin-right:8px;font-variant-numeric:tabular-nums}.item p{margin:4px 0 0;color:var(--dim)}
.chip{display:inline-block;background:var(--chip);border-radius:4px;padding:0 6px;margin:3px 4px 0 0;font-size:12px}
nav button{font:inherit;border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:6px;padding:4px 12px;margin:0 6px 10px 0;cursor:pointer}nav button[aria-pressed=true]{background:var(--ink);color:var(--bg)}
"""
JS = """
const bs=[...document.querySelectorAll('nav button')],items=[...document.querySelectorAll('.item')];
function show(k){bs.forEach(b=>b.setAttribute('aria-pressed',b.dataset.k===k));items.forEach(i=>i.hidden=k!=='all'&&!i.dataset.k.split(' ').includes(k));history.replaceState(null,'','#'+k)}
bs.forEach(b=>b.onclick=()=>show(b.dataset.k));show((location.hash||'#key').slice(1));if(Date.now()-document.body.dataset.at>600000)document.getElementById('stale').hidden=false;setTimeout(()=>location.reload(),60000);
"""


def _pct(x: float, digits: int = 2) -> str:
    if x is None or x != x:
        return "—"
    return '<span class="{}">{:+.{}%}</span>'.format("up" if x > 0 else "down" if x < 0 else "dim", x, digits)


def render(view: Dict[str, Any]) -> str:
    e = lambda s: html.escape(str(s))  # noqa: E731
    now, pulse, names = view["now"], view["pulse"], view["names"]
    stats = [("昨收情绪温度", "{:.0f}".format(view["temperature"]), moods.stage(view["temperature"]))]
    if pulse:
        stats += [("上涨占比", "{:.0%}".format(pulse["up_ratio"]), ""), ("涨跌中位数", _pct(pulse["median"]), ""), ("涨停", pulse["limit_up"], "炸板 {}".format(pulse["broken"])),
                  ("跌停", pulse["limit_down"], ""), ("成交额", "{:.2f} 万亿".format(pulse["amount"] / 1e12), "")]
    p = ["<!doctype html><html lang='zh'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>实时情绪看板</title><style>",
         CSS, "</style></head><body data-at='{}'><main><div id='stale' class='alert high' hidden><b>数据已经超过 10 分钟没有更新</b><br><span class='dim'>采集可能停了，在服务器上运行 scripts/live.sh status 查看</span></div><header><h1>实时情绪看板</h1><span>更新于 {}</span><span class='dim'>盘面时间 {}；每分钟自动刷新</span></header>".format(
             int(now.timestamp() * 1000), now.strftime("%m-%d %H:%M:%S"), e(view["quote_time"] or "—")), "<section class='stats'>"]
    p += ["<div class='card stat'><span class='dim'>{}</span><b>{}</b><span class='dim'>{}</span></div>".format(a, b, e(c)) for a, b, c in stats]
    p.append("</section><div class='cols'><div><section class='card'><h2>现在要留意</h2>")
    p += ["<div class='alert {}'><b>{}</b><br><span class='dim'>{}</span></div>".format(a, e(b), e(c)) for a, b, c in view["alerts"][:15]] or ["<p class='dim'>暂时没有触发提醒。</p>"]
    p.append("</section><section class='card'><h2>快讯</h2><nav><button data-k='key'>重要</button><button data-k='mine'>持仓 / 自选</button><button data-k='all'>全部</button></nav>")
    for n in view["news"][:250]:
        kinds = " ".join(["key"] * (n["importance"] >= KEY_LEVEL) + ["mine"] * bool(n["mine"]))
        tone = "<span class='chip up'>偏多</span>" if n["tone"] > 0 else "<span class='chip down'>偏空</span>" if n["tone"] < 0 else ""
        chips = "".join("<span class='chip'>{}</span>".format(e(names.get(s, s))) for s in n["symbols"][:5]) + "".join("<span class='chip'>#{}</span>".format(e(t)) for t in n["themes"][:4])
        body = re.sub(r"^【[^】]*】", "", n["content"]).strip()
        body = "" if body == n["title"] else body
        p.append("<div class='item' data-k='{}'><time>{}</time><b>{}</b><p>{}</p>{}{}<span class='chip dim'>{}</span></div>".format(
            kinds, e(n["time"][5:16]), e(n["title"]), e(body[:220]) + ("…" if len(body) > 220 else ""), tone, chips, e(" / ".join(n["sources"]))))
    p.append("</section></div><div><section class='card'><h2>实时题材（同一主线已合并）</h2><div class='scroll'><table><tr><th>题材</th><th class='n'>均涨幅</th><th class='n'>涨停</th><th>领头</th></tr>")
    for t in view["hot"]:
        p.append("<tr><td><b>{}</b><br><span class='dim'>{}</span></td><td class='n'>{}</td><td class='n'>{}/{}</td><td>{}</td></tr>".format(
            e(t["name"]), e("、".join(t["same"])), _pct(t["pct"]), t["limits"], t["count"], "<br>".join("{} {}".format(e(b), _pct(c, 1)) for _, b, c in t["leaders"])))
    p.append("</table></div>" + ("" if view["hot"] else "<p class='dim'>全市场报价还没凑够八成，或不在交易时段。</p>") + "<p class='dim'>历史上次日开盘追最热板块平均跑输其他板块，这里是关注名单，不是买入名单。</p></section>")
    p.append("<section class='card'><h2>消息升温的题材（近 3 小时）</h2><div class='scroll'><table><tr><th>题材</th><th class='n'>提及</th><th class='n'>相对平时</th></tr>")
    p += ["<tr><td>{}</td><td class='n'>{} 条</td><td class='n'>{}</td></tr>".format(e(a), b, "积累中" if c != c else "{:.1f} 倍".format(c)) for a, b, c in view["heating"][:10]]
    p.append("</table></div></section><section class='card'><h2>持仓与自选</h2><div class='scroll'><table><tr><th>股票</th><th class='n'>现价</th><th class='n'>涨跌</th><th>近期公告</th></tr>")
    for w in view["watch"]:
        p.append("<tr><td>{}<br><span class='dim'>{} {}</span></td><td class='n'>{}</td><td class='n'>{}</td><td>{}</td></tr>".format(
            e(w["name"]), e(w["symbol"]), e(w["from"]), "—" if w["price"] is None else "{:.2f}".format(w["price"]), _pct(w["pct"]), "<br>".join("{} {}".format(e(a[5:10]), e(b[:34])) for a, b in w["notices"]) or "<span class='dim'>—</span>"))
    p.append("</table></div></section></div></div><p class='dim'>来源状态：{}<br>利好利空由关键词规则判断，会有误判。本页只陈列消息和历史规律，不构成投资建议，也不下单。</p></main><script>{}</script></body></html>".format(
        e("；".join("{} {}".format(k, v) for k, v in view["status"].items())), JS))
    return "".join(p)


# ---- 常驻循环 ---------------------------------------------------------------------

def in_session(now: datetime, calendar: Sequence[str]) -> bool:
    clock = now.strftime("%H:%M")
    return now.strftime("%Y-%m-%d") in calendar and ("09:15" <= clock <= "11:35" or "12:58" <= clock <= "15:05")


class Live:
    def __init__(self, conn: sqlite3.Connection, clean: str, out: Path, ak: Any, cache: Optional[str] = None) -> None:
        self.conn, self.clean, self.out, self.ak, self.cache = conn, clean, out, ak, cache
        conn.executescript(LIVE_DDL)
        self.board = Board(clean, conn, cache)
        self.last: Dict[str, float] = {}
        self.status: Dict[str, str] = {}
        self.feed = QuoteFeed(sorted(self.board.names), lambda: sorted(watch_list()))
        self.quotes: Optional[pd.DataFrame] = None
        self.coverage = 0.0
        self.pulse: Optional[Dict[str, float]] = None

    def _run(self, name: str, label: str, job: Callable[[], Any]) -> None:
        began = store.now().strftime("%H:%M")
        try:
            note = job()
            self.status[label] = "{} 正常{}".format(began, "（{}）".format(note) if note else "")
        except Exception as exc:  # noqa: BLE001 - 单个来源失败不影响其他
            self.status[label] = "{} 失败".format(began)
            LOG.warning("%s 失败: %s", label, str(exc)[:200])
            self.last[name] = time.time() - EVERY.get(name, 0) + 60               # 一分钟后再试，不等整个周期
        else:
            self.last[name] = time.time()
        self.publish()

    def due(self, name: str) -> bool:
        return time.time() - self.last.get(name, 0) >= EVERY[name]

    def _news(self) -> str:
        got = collect_news(self.conn, self.ak)
        bad = [k for k, v in got.items() if isinstance(v, str)]
        if len(bad) == len(got):
            raise RuntimeError("所有快讯来源都失败")
        return "新增 {} 条{}".format(sum(v for v in got.values() if not isinstance(v, str)), "，{}失败".format("、".join(bad)) if bad else "")

    def _quotes(self) -> str:
        q, self.coverage = self.feed.snapshot(900 if in_session(store.now(), self.board.calendar) else 86400)
        if q.empty:
            raise RuntimeError("还没有取到报价")
        self.quotes = q
        note = "{} 只".format(len(q)) + ("，{} 批失败".format(self.feed.failed) if self.feed.failed else "")
        if self.coverage < 0.8:
            self.pulse = None
            return note + "，不足八成，暂不统计全市场"
        self.pulse = pulse_of(q)
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO pulse VALUES (?,?,?,?,?,?,?)", (store.stamp(),) + tuple(
                self.pulse[k] for k in ("up_ratio", "median", "limit_up", "limit_down", "broken", "amount")))
        return note

    def _notices(self) -> str:
        rows = fetch_notices(sorted(watch_list()))
        with self.conn:
            self.conn.executemany("INSERT OR IGNORE INTO notices VALUES (?,?,?,?,?,?)", [r + (store.stamp(),) for r in rows])
        return ""

    def _hot(self) -> str:
        """人气榜接口经代理常失败：最多等 20 秒，不拖慢快讯。"""

        frame = bounded(self.ak.stock_hot_rank_em, 20)
        return "{} 只".format(store.collect_hot(self.conn, SimpleNamespace(stock_hot_rank_em=lambda: frame)))

    def _daily(self, now: datetime) -> None:
        """每天一次的：21 点后的新闻联播，18 点后的题材成分快照。"""

        today = now.strftime("%Y-%m-%d")
        if now.hour >= 21 and self.last.get("cctv_day") != today:                 # type: ignore[comparison-overlap]
            self._run("cctv", "新闻联播", lambda: "{} 天".format(store.collect_cctv(self.conn, self.ak, store.recent_days(3, now))["days"]))
            self.last["cctv_day"] = today                                        # type: ignore[assignment]
        if now.hour >= 18 and not self.conn.execute("SELECT 1 FROM snapshots WHERE day = ?", (today,)).fetchone() and self.last.get("theme_day") != today:  # type: ignore
            from q_platform.sentiment import industry

            self._run("themes", "题材成分", lambda: "{pairs} 条".format(**store.record_members(self.conn, store.fetch_members(), today, industry.all_names(self.conn))))
            self.last["theme_day"] = today                                       # type: ignore[assignment]

    def view(self, now: datetime) -> Dict[str, Any]:
        watch = watch_list()
        news = tagged_news(self.conn, self.board.tagger, (now - timedelta(hours=36)).strftime("%Y-%m-%d %H:%M:%S"), watch)
        cut, start = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"), (now - timedelta(hours=27)).strftime("%Y-%m-%d %H:%M:%S")
        recent: Dict[str, int] = {}
        before: Dict[str, int] = {}
        for n in news:
            for t in n["themes"]:
                if n["time"] >= cut:
                    recent[t] = recent.get(t, 0) + 1
                elif n["time"] >= start:
                    before[t] = before.get(t, 0) + 1
        began = self.conn.execute("SELECT MIN(first_seen) FROM sightings").fetchone()[0]
        span = (now.replace(tzinfo=None) - datetime.strptime(began, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600 - 3 if began else 0
        notices = []
        for row in self.conn.execute("SELECT id, symbol, title, kind, published_at FROM notices WHERE published_at >= ? ORDER BY published_at DESC",
                                     ((now - timedelta(days=10)).strftime("%Y-%m-%d"),)):
            if row[1] in watch:
                notices.append(row + (self.board.tagger.tag(row[2], "").tone,))
        q = self.quotes
        hot: List[Dict[str, Any]] = []
        if q is not None and self.pulse:
            try:
                hot = self.board.hot(q)
            except Exception:  # noqa: BLE001 - 盘面算不出来时快讯照常更新
                LOG.exception("实时题材计算失败")
                self.status["题材"] = "计算失败"
        rows = []
        for s, origin in watch.items():
            has = q is not None and s in q.index
            rows.append({"symbol": s, "name": self.board.names.get(s, s), "from": origin, "price": float(q.loc[s, "price"]) if has else None,
                         "pct": float(q.loc[s, "pct"]) if has else float("nan"), "notices": [(n[4], n[2]) for n in notices if n[1] == s][:2]})
        rows.sort(key=lambda r: -abs(r["pct"]) if r["pct"] == r["pct"] else 1)
        return {"now": now, "temperature": self.board.temperature, "pulse": self.pulse, "names": self.board.names, "news": news,
                "quote_time": None if q is None else datetime.strptime(q["time"].max(), "%Y-%m-%d %H:%M:%S").strftime("%m-%d %H:%M"),
                "hot": hot, "heating": heating(recent, before, 3, min(24.0, max(0.0, span))), "watch": rows,
                "alerts": alerts(news, notices, q, self.pulse, watch, self.board.names, self.board.temperature, now), "status": dict(self.status)}

    def step(self, now: Optional[datetime] = None) -> None:
        now = now or store.now()
        if self.board.day != now.date() and now.hour >= 8:
            self.board = Board(self.clean, self.conn, self.cache)
        if self.due("news"):
            self._run("news", "快讯", self._news)
        if self.due("quotes"):
            self._run("quotes", "盘面", self._quotes)
        if self.due("notices"):
            self._run("notices", "公告", self._notices)
        if self.due("hot"):
            self._run("hot", "人气榜", self._hot)
        self._daily(now)
        self.publish()

    def publish(self) -> None:
        """每完成一项就更新网页，慢的来源不会让整页停在旧内容上。"""

        view = self.view(store.now())
        self.out.mkdir(parents=True, exist_ok=True)
        page = self.out / "index.html.tmp"
        page.write_text(render(view), encoding="utf-8")
        page.replace(self.out / "index.html")
        (self.out / "heartbeat.json").write_text(json.dumps({"at": store.stamp(), "status": self.status}, ensure_ascii=False), encoding="utf-8")


def serve(directory: Path, port: int) -> None:
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *_a: Any) -> None:
            pass

        def end_headers(self) -> None:
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

    directory.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer(("127.0.0.1", port), partial(Quiet, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()


def run(db: str, clean: str, out: Path, port: int, once: bool = False, cache: Optional[str] = None) -> None:
    import akshare as ak  # type: ignore

    from q_platform.data.transport import limited_http

    conn = store.connect(db)
    serve(out, port)
    with limited_http(120, timeout=(10, 25)):
        live = Live(conn, clean, out, ak, cache)
        if not once:
            threading.Thread(target=live.feed.run, args=(lambda: in_session(store.now(), live.board.calendar), 180.0), daemon=True).start()
        while True:
            began = time.time()
            try:
                live.step()
            except Exception:  # noqa: BLE001 - 常驻进程不能因一次异常退出
                LOG.exception("本轮失败")
                if once:
                    raise
            if once:
                return
            time.sleep(max(5.0, 30.0 - (time.time() - began)))
