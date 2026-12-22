"""实时看板测试：构造的报价和快讯，不访问网络。"""

import sqlite3
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from q_platform.data.reference import SHANGHAI
from q_platform.sentiment import live, store
from q_platform.sentiment.tagging import Tagger, heating

STOCKS = {"600620": "天宸股份", "002439": "启明星辰", "300024": "机器人", "600087": "*ST长油"}
TAGGER = Tagger(STOCKS, ["人工智能", "固态电池", "算力概念", "银行"])


def quote(code, name, price, prev, high=None):
    f = [name, prev, prev, price, high or max(price, prev), min(price, prev), 0, 0, 0, 1000000] + [0] * 20 + ["2026-12-22", "14:13:36", "00"]
    return 'var hq_str_sh{}="{}"'.format(code, ",".join(map(str, f)))


def frame(rows):
    q = pd.DataFrame(live.parse_quotes(";\n".join(rows)), columns=["symbol", "name", "price", "prev", "open", "high", "low", "up", "down", "amount", "time"]).set_index("symbol")
    return q.assign(pct=q["price"] / q["prev"] - 1)


def test_parse_quotes_and_pulse():
    q = frame([quote("600001", "甲", 11.0, 10.0), quote("600002", "乙", 9.0, 10.0), quote("600003", "丙", 10.5, 10.0, high=11.0),
               quote("600004", "*ST丁", 11.0, 10.0), quote("600005", "停牌", 0.0, 10.0), "坏行"])
    assert list(q.index) == ["600001", "600002", "600003", "600004"] and q.loc["600001", "amount"] == 1e6
    p = live.pulse_of(q)
    assert (p["limit_up"], p["limit_down"], p["broken"]) == (1, 1, 1) and p["up_ratio"] == pytest.approx(2 / 3)      # ST 不计


@pytest.mark.parametrize("title, tone", [("天宸股份：控股股东终止减持计划", 1), ("天宸股份股东拟减持不超过3%", -1), ("天宸股份被证监会立案", -1), ("天宸股份中标大单", 1), ("天宸股份召开股东大会", 0),
                                         ("天宸股份领跌，双创指数均跌超3% 全市场下跌个股超4400只", -1)])
def test_tone(title, tone):
    tag = TAGGER.tag(title, "")
    assert np.sign(tag.tone) == tone and tag.symbols == ("600620",)


def test_linking_is_conservative():
    assert TAGGER.tag("机器人产业大会召开", "").symbols == ()                       # 与常用词重合的简称不关联
    assert TAGGER.tag("公告", "长油 600087 复牌").symbols == ("600087",)
    assert TAGGER.tag("算力需求旺盛", "").themes == ("算力概念",)
    assert TAGGER.tag("银行理财", "").themes == ()                                  # 太宽泛的题材名不用
    long = "x" * 400 + "人工智能"
    assert TAGGER.tag("综述", long).themes == ()
    assert TAGGER.tag("降准落地", "").importance >= 3 and TAGGER.tag("随便", "", flagged=True, sources=3).importance == 5


def test_heating_needs_history():
    assert np.isnan(heating({"甲": 5}, {}, 3, 1)[0][2])
    out = heating({"甲": 6, "乙": 6, "丙": 1}, {"甲": 1, "乙": 40}, 3, 24)
    assert [x[0] for x in out] == ["甲", "乙"] and out[0][2] > 10


def news(conn, rows):
    live.collect_news(conn, None, {src: (lambda _a, r=r: r) for src, r in rows.items()})


def test_news_keep_every_source_and_failures_are_isolated(tmp_path):
    conn = store.connect(str(tmp_path / "s.db"))
    conn.executescript(live.LIVE_DDL)

    def broken(_ak):
        raise ConnectionError("x")

    item = ("天宸股份中标大单", "【天宸股份中标大单】天宸股份公告中标某项目。", "2026-12-22 10:00:00")
    got = live.collect_news(conn, None, {"财联社": lambda _: [item], "富途": lambda _: [item], "财联社重点": lambda _: [item], "同花顺": broken})
    assert got["同花顺"].startswith("失败") and conn.execute("SELECT COUNT(*) FROM news").fetchone()[0] == 1
    n = live.tagged_news(conn, TAGGER, "2026-12-22", {"600620": "模拟盘"})[0]
    assert n["sources"] == ["富途", "财联社"] and n["mine"] == ["600620"] and n["importance"] >= 7


def test_alerts_cover_holdings_only():
    now = datetime(2026, 12, 22, 14, 0, tzinfo=SHANGHAI)
    q = frame([quote("600620", "天宸股份", 9.0, 10.0), quote("002439", "启明星辰", 9.0, 10.0)])
    base = {"time": "2026-12-22 13:00:00", "content": "", "tone": -2, "importance": 5, "sources": [], "themes": ()}
    items = [dict(base, title="天宸股份被立案", symbols=("600620",), mine=["600620"]), dict(base, title="盘面综述", symbols=tuple("abcdef"), mine=["600620"])]
    out = live.alerts(items, [("1", "600620", "关于收到警示函的公告", "", "2026-12-22 08:00:00", TAGGER.tag("关于收到警示函的公告", "").tone),
                             ("2", "600620", "关于股东部分股份质押的公告", "", "2026-12-22 08:00:00", TAGGER.tag("关于股东部分股份质押的公告", "").tone)], q, {"up_ratio": 0.1, "limit_down": 90}, {"600620": "模拟盘"}, STOCKS, 50, now)
    text = "\n".join(a[1] + a[2] for a in out)
    assert "跌停" in text and "被立案" in text and "警示函" in text and "普跌" in text
    assert "启明星辰" not in text and "盘面综述" not in text and "质押" not in text         # 常规质押公告不算提醒


def test_watch_list_merges_paper_positions_and_manual_file(tmp_path):
    db = tmp_path / "p.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trades (symbol TEXT, side TEXT, shares REAL)")
    conn.executemany("INSERT INTO trades VALUES (?,?,?)", [("600001", "buy", 300), ("600001", "trim", 100), ("600002", "buy", 100), ("600002", "sell", 100),
                                                           ("600003", "buy", 100), ("600003", "delisted", None)])
    conn.commit()
    (tmp_path / "w.txt").write_text("# 注释\n000001  # 平安\n600001\nabc\n", encoding="utf-8")
    assert live.watch_list(str(db), str(tmp_path / "w.txt")) == {"600001": "自选", "000001": "自选"}
    assert live.watch_list(str(tmp_path / "none.db"), str(tmp_path / "none.txt")) == {}


def test_live_json_is_strict_json_with_names():
    import json

    item = {"id": "1", "time": "2026-12-22 13:00:00", "title": "甲", "content": "【甲】正文", "sources": ["富途"], "importance": 9, "tone": 0, "symbols": ("600620",), "themes": (), "mine": []}
    out = live.jsonable({"now": datetime(2026, 12, 22, 14, 0), "temperature": np.float64(62.0), "pulse": None, "names": STOCKS, "news": [item], "quote_time": None, "hot": [],
                         "heating": [("甲", 3, float("nan"))], "watch": [{"symbol": "600001", "price": None, "pct": float("nan"), "notices": [("2026-12-22", "公告")]}],
                         "alerts": [("high", "a", "b")], "status": {}})
    json.dumps(out, allow_nan=False)
    assert out["news"][0]["symbols"] == [{"symbol": "600620", "name": "天宸股份"}] and out["news"][0]["key"] and out["news"][0]["content"] == "正文"
    assert out["heating"][0]["ratio"] is None and out["watch"][0]["notices"][0]["title"] == "公告"


def test_indices_and_distribution():
    got = live.parse_indices('var hq_str_s_sh000001="上证指数,3615.52,-5.02,-0.14,1,2";\nvar hq_str_s_sz399001="";')
    assert got == [{"code": "sh000001", "name": "上证指数", "price": 3615.52, "change": -5.02, "pct": pytest.approx(-0.0014)}]
    q = frame([quote("600001", "甲", 11.0, 10.0), quote("600002", "乙", 9.0, 10.0), quote("600003", "丙", 10.0, 10.0), quote("600004", "丁", 10.1, 10.0)])
    p = live.pulse_of(q)
    assert sum(p["dist"]) == 4 and p["dist"][0] == p["dist"][-1] == p["dist"][5] == p["dist"][6] == 1 and (p["up_count"], p["down_count"], p["flat_count"]) == (2, 1, 1)


def test_session_hours():
    at = lambda t: datetime.fromisoformat(t).replace(tzinfo=SHANGHAI)  # noqa: E731
    cal = ["2026-12-22"]
    assert live.in_session(at("2026-12-22T09:30:00"), cal) and not live.in_session(at("2026-12-22T12:10:00"), cal)
    assert not live.in_session(at("2026-12-22T15:30:00"), cal) and not live.in_session(at("2026-12-26T10:00:00"), cal)


def test_realtime_themes_rank_and_merge():
    b = live.Board.__new__(live.Board)
    b.symbols = ["%06d" % (600000 + i) for i in range(30)]
    b.matrix = np.zeros((3, 30), bool)
    b.matrix[0, :10], b.matrix[1, 10:20], b.matrix[2, 1:12] = True, True, True
    b.themes, b.streak = ["甲", "乙", "丙"], {"600002": 2, "600003": 0}
    b.moves = np.random.default_rng(0).normal(size=(60, 3))
    prices = [11.0 if i in (2, 3) else 10.3 if i < 10 else 9.9 for i in range(29)]              # 最后一只没有报价
    out = b.hot(frame([quote(s, "名" + s[-2:], p, 10.0) for s, p in zip(b.symbols, prices)]))
    assert [x["name"] for x in out] == ["甲", "乙"] and out[0]["limits"] == 2                     # 丙与甲成分重叠，并入甲
    assert [x[0] for x in out[0]["leaders"]][:2] == ["600002", "600003"]                         # 涨停优先，其中连板高的在前


def test_slow_source_does_not_block_and_same_titles_merge(tmp_path):
    import time

    conn = store.connect(str(tmp_path / "s.db"))
    conn.executescript(live.LIVE_DDL)
    began = time.time()
    got = live.collect_news(conn, None, {
        "慢": lambda _: time.sleep(3) or [], "甲": lambda _: [("会议召开", "会议召开，部署第一项工作。", "2026-12-22 10:00:00")],
        "乙": lambda _: [("会议 召开", "另一家的完全不同的报道正文。", "2026-12-22 10:05:00")]}, budget=0.5)
    assert time.time() - began < 2 and "没有返回" in got["慢"] and got["甲"] == got["乙"] == 1
    items = live.tagged_news(conn, TAGGER, "2026-12-22", {})
    assert len(items) == 1 and items[0]["sources"] == ["乙", "甲"]


def test_limit_prices_by_board():
    assert live.limit_prices("600001", 3.47) == (3.82, 3.12)
    assert live.limit_prices("300001", 10.0) == (12.0, 8.0) and live.limit_prices("688001", 7.77) == (9.32, 6.22)


def test_quote_feed_puts_watched_first_and_keeps_old_quotes_when_a_batch_fails():
    class Reply:
        def __init__(self, text):
            self.text = text

    order, bad, price = [], set(), {"now": 10.1}

    def get(url, referer="", retries=0):
        if "s_sh" in url:
            return Reply("")
        codes = [c.strip(",") for c in url.split("sh")[1:]]
        order.append(codes)
        if codes[0] in bad:
            raise ConnectionError("x")
        return Reply(";\n".join(quote(c, "名", price["now"], 10.0) for c in codes))

    feed = live.QuoteFeed(["%06d" % (600000 + i) for i in range(10)], lambda: ["600007"], size=3, workers=1, get=get)
    feed.cycle()
    q, coverage = feed.snapshot(900)
    assert order[0] == ["600007"] and coverage == 1.0 and len(q) == 10
    bad.add("600000")
    price["now"] = 10.5
    feed.cycle()
    q, coverage = feed.snapshot(900)
    assert feed.failed == 1 and coverage == 1.0
    assert q.loc["600000", "price"] == 10.1 and q.loc["600007", "price"] == 10.5
    feed.at["600000"] -= 1000
    assert feed.snapshot(900)[1] == 0.9                                      # 太旧的不用


def test_quotes_survive_a_restart(tmp_path):
    path = tmp_path / "quotes.json"
    old = live.QuoteFeed(["600001", "600002"], lambda: [])
    for r in live.parse_quotes(quote("600001", "甲", 11.0, 10.0) + ";" + quote("600002", "乙", 9.5, 10.0)):
        old.rows[r[0]], old.at[r[0]] = r, 1e9
    old.indices = [{"code": "sh000001"}]
    old.save(path)
    new = live.QuoteFeed(["600001", "600002"], lambda: [])
    new.restore(path)
    assert new.rows == old.rows and new.at == old.at and new.indices == old.indices
    path.write_text("坏的", encoding="utf-8")
    new.restore(path)
    assert new.rows == {}
    new.restore(tmp_path / "none.json")
