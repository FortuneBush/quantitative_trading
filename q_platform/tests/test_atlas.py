"""大盘全景的测试：几只股票的小数据，不访问网络、不读真实的库。"""

import json
import sqlite3
import threading
import urllib.request
from datetime import date, datetime
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from q_platform.sentiment import atlas, industry, live
from q_platform.universe.pool import Panel, UncoveredDates
from q_platform.web.api import Api
from q_platform.web.server import make_handler

SYMBOLS = ["600001", "600002", "000001", "300001", "688001", "830001"]          # 最后一只是北交所：报价不覆盖
CAPS = np.array([100e8, 300e8, 200e8, 50e8, 80e8, 10e8])
ROWS = [("600001", "2015-01-01", "480101"), ("600002", "2021-07-30", "480101"), ("000001", "2021-07-30", "270102"), ("300001", "2021-07-30", "270102"),
        ("600001", "2099-01-01", "270102")]                                       # 将来才生效的归属不能用
ONE, TWO = {"48": "银行", "27": "电子"}, {"4801": "国有大型银行", "2701": "半导体"}
N = atlas.DAYS + 1
DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-12-22", periods=N)]
DAILY = np.array([0.01, 0.0, -0.01, 0.02, 0.0, 0.0])                             # 每只股票每天的涨跌幅（固定）


def make(present=None):
    close = 10 * np.cumprod(np.tile(1 + DAILY, (N, 1)), axis=0)
    values = {"close": close, "adj_factor": np.ones_like(close), "ret": np.tile(DAILY, (N, 1)), "amount": np.full_like(close, 1e8)}
    panel = Panel(list(DATES), list(SYMBOLS), values, np.ones(close.shape, bool) if present is None else present)
    return atlas.Atlas.from_panel(panel, np.tile(CAPS, (N, 1)), ROWS, ONE, TWO, "2026-12-23")


def quotes(day, moves, names=None):
    rows = []
    for symbol, pct in moves.items():
        prev = 10.0
        price = round(prev * (1 + pct), 2)
        limit = 0.2 if symbol.startswith(("30", "68")) else 0.1
        rows.append((symbol, (names or {}).get(symbol, "股" + symbol[-3:]), price, prev, prev, price, prev, round(prev * (1 + limit), 2), round(prev * (1 - limit), 2), 5e7,
                     "{} 15:00:00".format(day)))
    frame = pd.DataFrame(rows, columns=live.QUOTE_COLUMNS).set_index("symbol")
    frame["pct"] = frame["price"] / frame["prev"] - 1
    return frame


def by_name(items):
    return {x["name"]: x for x in items}


def test_static_groups_use_the_classification_in_force_today():
    a = make()
    assert a.l1_names == ["电子", "银行"] and a.l2_names == ["半导体", "国有大型银行"]
    assert [a.l1_names[i] if i >= 0 else None for i in a.level1] == ["银行", "银行", "电子", "电子", None, None]
    assert list(a.board) == [0, 0, 1, 2, 3, -1] and list(a.size) == [0, 0, 0, 0, 0, -1]     # 北交所不分板块、不排市值
    assert a.dates == DATES[1:] and a.last_date == "2026-12-22"
    assert a.history[:, a.l1_names.index("银行")] == pytest.approx((100 * 0.01 + 300 * 0.0) / 400)
    assert a.market == pytest.approx(float((CAPS[:5] * DAILY[:5]).sum() / CAPS[:5].sum()))
    assert a.prev_amount == {d: 5e8 for d in DATES}


def test_snapshot_before_today_reaches_the_clean_database():
    a = make()
    q = quotes("2026-12-23", {"600001": 0.02, "600002": -0.01, "000001": 0.10, "300001": 0.0, "688001": 0.01}, {"600002": "ST乙"})
    s = a.snapshot(q, datetime(2026, 12, 23, 15, 1))
    assert s["fresh"] and s["day"] == "2026-12-23" and s["base_day"] == "2026-12-22" and s["quote_time"] == "2026-12-23 15:00:00"
    bank = by_name(s["groups"]["industry"])["银行"]
    assert bank["pct"] == pytest.approx((100 * 0.02 - 300 * 0.01) / 400) and (bank["count"], bank["up"], bank["down"]) == (2, 1, 1)
    assert bank["median"] == pytest.approx(0.005) and bank["amount"] == 1e8 and bank["cap"] == pytest.approx(100e8 * 1.02 + 300e8 * 0.99)
    assert bank["leaders"][0] == ["600001", "股001", 0.02] and bank["laggards"][0][0] == "600002"
    assert bank["ret5"] == pytest.approx((100 * (1.01 ** 4 * 1.02 - 1) + 300 * (0.99 - 1)) / 400, abs=1e-5)     # 库里前 4 天 × 今天
    chips = by_name(s["groups"]["industry"])["电子"]
    assert chips["limit_up"] == 1 and chips["ret20"] == pytest.approx((200 * (0.99 ** 19 * 1.1 - 1) + 50 * (1.02 ** 19 - 1)) / 250, abs=1e-5)
    assert by_name(s["groups"]["sector"])["半导体"]["parent"] == "电子"
    m = s["market"]
    assert (m["count"], m["up"], m["down"], m["flat"], m["limit_up"]) == (5, 3, 1, 1, 1)
    assert m["pct"] == pytest.approx((100 * .02 - 300 * .01 + 200 * .10 + 80 * .01) / 730, abs=1e-5)
    assert m["amount"] == 2.5e8 and m["prev_amount"] == 5e8 and m["prev_day"] == "2026-12-22" and m["avg_amount"] == 5e8
    assert {x["name"]: x["count"] for x in s["groups"]["board"]} == {"沪市主板": 2, "深市主板": 1, "创业板": 1, "科创板": 1}
    assert [(x["name"], x["count"]) for x in s["groups"]["size"]] == [("大盘 · 前 300", 5)]
    stocks = s["stocks"]                                                    # 没有行业的不进热力图；按流通市值从大到小
    assert stocks["symbol"] == ["600002", "000001", "600001", "300001"] and stocks["cap"] == [297.0, 220.0, 102.0, 50.0]
    assert [s["l1"][i] for i in stocks["l1"]] == ["银行", "电子", "银行", "电子"] and stocks["pct"][1] == 0.1
    boards = {x["id"]: x["name"] for x in s["groups"]["board"]}             # 星图用：每只股票的板块、市值层、是否涨跌停
    assert [boards[i] for i in stocks["board"]] == ["沪市主板", "深市主板", "沪市主板", "创业板"]
    assert stocks["size"] == [0, 0, 0, 0] and stocks["limit"] == [0, 1, 0, 0]
    assert s["indexes"] == [] and stocks["idx"] == [0, 0, 0, 0]             # 行情只有 21 天、没给成分名单：这几样就是没有
    assert stocks["ret60"] == [None] * 4 and stocks["ytd"] == [None] * 4 and bank["ret60"] is None and bank["ytd"] is None
    r = s["rotation"]
    assert r["dates"] == DATES[2:] + ["2026-12-23"] and len(r["market"]) == atlas.DAYS
    assert by_name(r["rows"])["银行"]["values"][-1] == bank["pct"] and by_name(r["rows"])["银行"]["values"][0] == 0.0025
    json.dumps(s, allow_nan=False)


def test_snapshot_does_not_count_today_twice_once_it_is_in_the_database():
    a = make()
    s = a.snapshot(quotes("2026-12-22", {"600001": 0.01, "600002": 0.0, "000001": -0.01}), datetime(2026, 12, 22, 20, 0))
    assert not s["fresh"] and s["market"]["prev_day"] == DATES[-2]
    bank = by_name(s["groups"]["industry"])["银行"]
    assert bank["ret5"] == pytest.approx(((100 / 1.01) * (1.01 ** 5 - 1)) / (100 / 1.01 + 300), abs=1e-5)       # 权重是前一天收盘的市值
    assert bank["cap"] == pytest.approx(400e8) and s["rotation"]["dates"] == DATES[1:]
    assert s["stocks"]["symbol"] == ["600002", "000001", "600001"]                                              # 没有报价的不出现


def test_days_missing_between_the_database_and_the_quotes_leave_blanks():
    panel_days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-12-24", periods=N + 2)]
    close = 10 * np.cumprod(np.tile(1 + DAILY, (N, 1)), axis=0)
    panel = Panel(panel_days[:N], list(SYMBOLS), {"close": close, "adj_factor": np.ones_like(close), "ret": np.tile(DAILY, (N, 1)), "amount": np.full_like(close, 1e8)}, np.ones(close.shape, bool))
    a = atlas.Atlas.from_panel(panel, np.tile(CAPS, (N, 1)), ROWS, ONE, TWO, "2026-12-24", panel_days)
    s = a.snapshot(quotes("2026-12-24", {"600001": 0.02, "600002": -0.01}), datetime(2026, 12, 24, 10, 0))      # 库停在 12-22，12-23 没入库
    bank = by_name(s["groups"]["industry"])["银行"]
    assert s["gap_days"] == ["2026-12-23"] and bank["pct"] is not None and bank["ret5"] is None and bank["ret20"] is None
    assert s["market"]["prev_amount"] is None and s["market"]["prev_day"] is None and s["market"]["avg_amount"] is None and s["stocks"]["ret5"] == [None, None]
    r = s["rotation"]
    assert r["dates"][-3:] == ["2026-12-22", "2026-12-23", "2026-12-24"] and len(r["dates"]) == atlas.DAYS
    assert by_name(r["rows"])["银行"]["values"][-2:] == [None, bank["pct"]] and r["market"][-2] is None
    assert a.snapshot(quotes("2026-12-23", {"600001": 0.02}), datetime(2026, 12, 23, 10, 0))["gap_days"] == []


def test_missing_history_and_caps_become_nulls_not_zeros():
    present = np.ones((N, len(SYMBOLS)), bool)
    present[:-3, 3] = False                                                    # 300001 上市才 3 天
    close = 10 * np.cumprod(np.tile(1 + DAILY, (N, 1)), axis=0)
    close[:-3, 3] = np.nan
    caps = np.tile(CAPS, (N, 1))
    caps[:, 2] = np.nan                                                        # 000001 没有流通市值
    panel = Panel(list(DATES), list(SYMBOLS), {"close": close, "adj_factor": np.ones_like(close), "ret": np.tile(DAILY, (N, 1)), "amount": np.full_like(close, 1e8)}, present)
    a = atlas.Atlas.from_panel(panel, caps, ROWS, ONE, TWO, "2026-12-23")
    s = a.snapshot(quotes("2026-12-23", {"000001": 0.03, "300001": 0.02}), datetime(2026, 12, 23, 10, 0))
    chips = by_name(s["groups"]["industry"])["电子"]
    assert chips["count"] == 2 and chips["pct"] == pytest.approx(0.02) and chips["ret5"] is None and chips["median"] == pytest.approx(0.025)
    assert s["stocks"]["symbol"] == ["300001"] and s["stocks"]["ret20"] == [None]
    json.dumps(s, allow_nan=False)
    with pytest.raises(ValueError, match="至少"):
        atlas.Atlas.from_panel(Panel(DATES[:5], SYMBOLS, {k: v[:5] for k, v in panel.values.items()}, present[:5]), caps[:5], ROWS, ONE, TWO, "2026-12-23")


def test_longer_history_gives_sixty_days_year_to_date_index_membership_and_past_closes():
    n = 70
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-02-27", periods=n)]                         # 跨过年初
    close = 10 * np.cumprod(np.tile(1 + DAILY, (n, 1)), axis=0)
    panel = Panel(days, list(SYMBOLS), {"close": close, "adj_factor": np.ones_like(close), "ret": np.tile(DAILY, (n, 1)), "amount": np.full_like(close, 1e8)}, np.ones(close.shape, bool))
    a = atlas.Atlas.from_panel(panel, np.tile(CAPS, (N, 1)), ROWS, ONE, TWO, "2026-03-02", members={"沪深300": {"600001", "000001"}, "中证500": {"300001"}})
    assert a.dates == days[-atlas.DAYS:] and a.prev_amount == {d: 5e8 for d in days[-N:]}                         # 轮动和成交额仍然只看最后 21 天
    s = a.snapshot(quotes("2026-03-02", {"600001": 0.02, "600002": 0.0, "000001": 0.0, "300001": 0.0}), datetime(2026, 3, 2, 15, 1))
    this_year = sum(d >= "2026-01-01" for d in days)
    rows = dict(zip(s["stocks"]["symbol"], zip(s["stocks"]["ret60"], s["stocks"]["ytd"], s["stocks"]["idx"])))
    assert s["indexes"] == ["沪深300", "中证500"]
    assert rows["600001"] == (pytest.approx(1.01 ** 59 * 1.02 - 1, abs=1e-4), pytest.approx(1.01 ** this_year * 1.02 - 1, abs=1e-4), 1)
    assert rows["000001"][2] == 1 and rows["300001"][2] == 2 and rows["600002"] == (0.0, 0.0, 0)
    bank = by_name(s["groups"]["industry"])["银行"]
    assert bank["ytd"] == pytest.approx(100 * (1.01 ** this_year * 1.02 - 1) / 400, abs=1e-4) and bank["ret60"] == pytest.approx(100 * (1.01 ** 59 * 1.02 - 1) / 400, abs=1e-4)
    settled = a.snapshot(quotes("2026-02-27", {"600001": 0.01}), datetime(2026, 2, 27, 20, 0))                    # 今天已经在库里：不重复计入
    assert settled["stocks"]["ytd"] == [pytest.approx(1.01 ** this_year - 1, abs=1e-4)] and settled["stocks"]["ret60"] == [pytest.approx(1.01 ** 60 - 1, abs=1e-4)]
    closes = a.closes(3)
    assert [c[0] for c in closes] == days[-3:] and closes[-1][1] == SYMBOLS[:5]                                   # 北交所不在里面
    assert closes[-1][2] == [0.01, 0.0, -0.01, 0.02, 0.0] and closes[-1][3] == [1.0] * 5
    assert len(a.closes(99)) == atlas.DAYS


def test_latest_members_take_the_newest_list_there_is():
    class Data:
        def index_members(self, code, days):
            if code == "000300" and days[0] <= "2026-12-22":
                return {days[0]: {"600001"}}
            if code == "000852":
                raise sqlite3.OperationalError("no such table")
            raise UncoveredDates("没有这一天的名单")

    assert atlas.latest_members(Data(), ["2026-12-23", "2026-12-22", "2026-12-21"]) == {"沪深300": {"600001"}}


def test_names_and_caps_are_read_from_the_databases(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db")
    conn.executescript(industry.DDL)
    conn.executemany("INSERT INTO industry_names VALUES (?,?,?,?)", [("480000", "银行", None, None), ("480100", "银行", "国有大型银行", None), ("480101", "银行", "国有大型银行", "国有大型银行Ⅲ")])
    assert atlas.industry_names(conn) == ({"48": "银行"}, {"4801": "国有大型银行"})
    clean = sqlite3.connect(tmp_path / "c.db")
    clean.execute("CREATE TABLE daily (symbol TEXT, trade_date TEXT, float_mv REAL)")
    clean.executemany("INSERT INTO daily VALUES (?,?,?)", [("600001", "2026-12-21", 1e9), ("600001", "2026-12-23", 3e9), ("600002", "2026-12-22", None), ("999999", "2026-12-22", 5.0)])
    caps = atlas.float_caps(clean, ["2026-12-21", "2026-12-22", "2026-12-23"], ["600001", "600002"])
    assert caps[:, 0].tolist() == [1e9, 1e9, 3e9] and np.isnan(caps[:, 1]).all()      # 停牌日沿用之前的；没有的就是没有


def test_live_rewrites_the_file_only_when_quotes_change_and_survives_errors(tmp_path):
    calls = []

    class Stub:
        def snapshot(self, q, now):
            calls.append(len(q))
            if len(q) == 3:
                raise RuntimeError("算不出来")
            return {"available": True, "n": len(q)}

    lv = live.Live.__new__(live.Live)
    lv.out, lv.atlas_key, lv.board = tmp_path, None, SimpleNamespace(atlas=Stub(), day=date(2026, 12, 23))
    q = quotes("2026-12-23", {"600001": 0.01, "600002": 0.0})
    lv._atlas(q)
    lv._atlas(q)
    assert calls == [2] and json.loads((tmp_path / "atlas.json").read_text(encoding="utf-8")) == {"available": True, "n": 2}
    lv._atlas(quotes("2026-12-23", {"600001": 0.01, "600002": 0.0, "000001": 0.0}))                             # 出错：保留上一份
    assert calls == [2, 3] and json.loads((tmp_path / "atlas.json").read_text(encoding="utf-8"))["n"] == 2
    lv.board = SimpleNamespace(atlas=None, day=date(2026, 12, 24))
    lv._atlas(q)
    assert calls == [2, 3]


def test_api_serves_the_file_or_says_it_is_not_there(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/api/atlas" % server.server_address[1]
    try:
        assert json.load(urllib.request.urlopen(url)) == {"available": False}
        (tmp_path / "live").mkdir()
        (tmp_path / "live" / "atlas.json").write_text(json.dumps({"available": True, "day": "2026-12-23"}), encoding="utf-8")
        assert json.load(urllib.request.urlopen(url)) == {"available": True, "day": "2026-12-23"}
    finally:
        server.shutdown()
        server.server_close()


def test_live_reloads_the_day_data_when_the_clean_database_is_rebuilt(tmp_path, monkeypatch):
    clean = tmp_path / "clean.db"
    assert live.built_at(str(clean)) is None                                    # 文件不在
    conn = sqlite3.connect(clean)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT INTO meta VALUES ('built_at', '2026-12-22 10:57:13')")
    conn.commit()
    assert live.built_at(str(clean)) == "2026-12-22 10:57:13"

    made = []

    def board(clean_path, _conn, _cache):
        made.append(live.built_at(clean_path))
        return SimpleNamespace(day=date(2026, 12, 23), built=made[-1])

    monkeypatch.setattr(live, "Board", board)
    lv = live.Live.__new__(live.Live)
    lv.clean, lv.conn, lv.cache, lv.last = str(clean), None, None, {}
    lv.board = board(str(clean), None, None)
    lv.due = lambda name: name == "clean"                                        # 只到了检查清洗库的时间，别的采集都还没到
    lv._daily = lv._fill = lv.publish = lambda *a: None
    now = datetime(2026, 12, 23, 19, 0)
    lv.step(now)
    assert len(made) == 1                                                        # 清洗库没变：不重新加载
    conn.execute("UPDATE meta SET value = '2026-12-23 18:40:00'")
    conn.commit()
    lv.step(now)
    lv.step(now)
    assert made == ["2026-12-22 10:57:13", "2026-12-23 18:40:00"]                # 变了：加载一次
    conn.close()
