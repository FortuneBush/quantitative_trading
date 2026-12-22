"""盘中走势补算测试：构造的 5 分钟线，不访问网络。"""

import json
import sqlite3
import types
from datetime import datetime

import pytest

from q_platform.data.reference import SHANGHAI
from q_platform.sentiment import intraday, live


def bar(day, clock, close, high=None, opened=10.0, amount=100.0):
    return {"day": "{} {}:00".format(day, clock), "open": str(opened), "high": str(high or max(close, opened)), "low": "1", "close": str(close), "amount": str(amount)}


def at(clock, day="2026-12-22"):
    return datetime.fromisoformat("{}T{}:00".format(day, clock)).replace(tzinfo=SHANGHAI)


@pytest.fixture
def conn():
    c = sqlite3.connect(":memory:")
    c.executescript(live.LIVE_DDL)
    return c


def test_session_minutes_skip_lunch():
    assert [intraday.session_minute(c) for c in ("09:15", "09:30", "11:30", "11:34", "13:00", "14:18", "15:05")] == [0, 0, 120, 120, 120, 198, 240]
    assert len(intraday.CLOCKS) == 49 and intraday.CLOCKS[0] == "09:30" and "13:00" not in intraday.CLOCKS and intraday.CLOCKS[-1] == "15:00"


def test_missing_days_only_looks_until_now(conn):
    add = lambda c: conn.execute("INSERT INTO pulse VALUES (?,0,0,0,0,0,0)", ("2026-12-22 {}:00".format(c),))  # noqa: E731
    assert intraday.missing_days(conn, ["2026-12-22"], at("09:40")) == []
    for c in ("09:31", "09:41", "09:51"):
        add(c)
    assert intraday.missing_days(conn, ["2026-12-22"], at("10:00")) == []
    assert intraday.missing_days(conn, ["2026-12-21", "2026-12-22"], at("15:30")) == ["2026-12-21", "2026-12-22"]


def test_day_pulse_matches_live_rules():
    day = "2026-12-22"
    bars = {"600001": [bar(day, "09:35", 11.0), bar(day, "09:40", 10.5)],              # 先涨停后打开：炸板
            "600002": [bar(day, "09:35", 9.0)],                                         # 跌停；后面没有成交，沿用
            "600003": [bar("2026-12-21", "15:00", 9.9)]}                                # 当天停牌
    rows = intraday.day_pulse(day, bars, {}, {"600001": 10.0, "600002": 10.0, "600003": 10.0}, 2)
    assert [r[0][11:16] for r in rows] == ["09:30", "09:35", "09:40"]
    assert [r[3:6] for r in rows] == [(0, 0, 0), (1, 1, 0), (0, 1, 1)]
    assert [r[1] for r in rows] == [0.0, 0.5, 0.5] and [r[6] for r in rows] == [None, 200.0, 300.0]


def quotes(path, prevs):
    path.write_text(json.dumps({"rows": [[s, "名", 1, p, 1, 1, 1, 1, 1, 1, "2026-12-22 15:00:00"] for s, p in prevs.items()]}), encoding="utf-8")
    return path


def test_fill_uses_right_previous_close_and_drops_unfinished_bars(conn, tmp_path):
    clean = tmp_path / "clean.db"
    c = sqlite3.connect(clean)
    c.execute("CREATE TABLE daily (symbol TEXT, trade_date TEXT, pre_close REAL)")
    c.execute("INSERT INTO daily VALUES ('600001', '2026-12-21', 12.0)")                # 清洗库优先于上一根 K 线
    c.commit()
    c.close()
    data = [bar("2026-12-18", "15:00", 9.0), bar("2026-12-21", "09:35", 11.0), bar("2026-12-22", "09:35", 11.0), bar("2026-12-22", "09:40", 11.5)]
    got = intraday.fill(conn, str(clean), quotes(tmp_path / "q.json", {"600001": 11.2}), 2, 1, at("09:37"), lambda _s, _n: data)
    assert got == {"2026-12-21": 49, "2026-12-22": 2}
    median = dict(conn.execute("SELECT taken_at, median FROM pulse_bars"))
    assert median["2026-12-21 09:35:00"] == pytest.approx(11 / 12 - 1) and median["2026-12-22 09:35:00"] == pytest.approx(11 / 11.2 - 1)


def test_fill_refuses_partial_market_and_stops_when_blocked(conn, tmp_path):
    q = quotes(tmp_path / "q.json", {"600001": 10.0, "600002": 10.0})
    with pytest.raises(RuntimeError, match="不足八成"):
        intraday.fill(conn, "none.db", q, 1, 1, at("15:30"), lambda s, _n: [bar("2026-12-22", "09:35", 11.0)] if s == "600001" else [])
    asked = []

    def blocked(symbol, _count):
        asked.append(symbol)
        raise intraday.Blocked("456")

    with pytest.raises(intraday.Blocked):
        intraday.fill(conn, "none.db", q, 1, 1, at("15:30"), blocked)
    assert asked == ["600001"] and conn.execute("SELECT COUNT(*) FROM pulse_bars").fetchone()[0] == 0


def test_merged_prefers_live_records(conn):
    put = lambda t, when, v: conn.execute("INSERT INTO {} VALUES (?,?,0,0,0,0,0)".format(t), (when, v))  # noqa: E731
    put("pulse_bars", "2026-12-21 15:00:00", 0.9)
    for clock in ("09:30", "09:35", "14:15", "14:20", "15:00"):
        put("pulse_bars", "2026-12-22 {}:00".format(clock), 0.1)
    for clock in ("09:20", "14:18", "14:19", "15:01", "15:05"):                         # 9:20 是集合竞价，不画
        put("pulse", "2026-12-22 {}:30".format(clock), 0.2)
    rows = intraday.merged(conn, 1)
    assert [(r["minute"], r["filled"]) for r in rows] == [(0, True), (5, True), (198, False), (199, False), (240, False)]
    assert rows[-1]["taken_at"][11:16] == "15:05"
    many = intraday.merged(conn, 5)
    assert many[0]["taken_at"] == "2026-12-21 15:00:00" and [r["minute"] for r in many[1:]] == [0, 5, 199, 240]


def test_live_starts_one_filler_when_there_is_a_gap(conn, tmp_path, monkeypatch):
    state, started = {"code": None}, []

    def popen(args, **_kw):
        started.append(args)
        return types.SimpleNamespace(poll=lambda: state["code"])

    monkeypatch.setattr(live.subprocess, "Popen", popen)
    x = live.Live.__new__(live.Live)
    x.conn, x.out, x.db, x.clean, x.last, x.status, x.filler, x.fill_tries = conn, tmp_path, "a.db", "c.db", {}, {}, None, {}
    x.board = types.SimpleNamespace(calendar=["2026-12-22", "2026-12-23"])
    x._fill(at("14:20"))
    assert not started                                                                 # 还没有报价文件，不知道股票名单
    (tmp_path / "quotes.json").write_text("{}", encoding="utf-8")
    x._fill(at("14:20"))
    x._fill(at("14:21"))
    assert len(started) == 1 and started[0][-1] == "fill" and x.status["走势补算"] == "14:20 进行中"
    state["code"] = 1
    x._fill(at("14:30"))
    assert len(started) == 1 and x.status["走势补算"] == "14:30 失败"                   # 一小时内不重试
