"""模拟盘测试：用小型原始库 + 清洗库，不访问网络。"""

import json
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from q_platform import paper
from q_platform.clean.pipeline import build
from q_platform.data import reference
from q_platform.data.reference import SHANGHAI
from q_platform.data.storage import SQLiteStorage
from q_platform.paper import account as acc
from q_platform.strategy import library
from q_platform.strategy.library import StrategySpec
from q_platform.universe import PoolData, PoolSpec
from tests.test_universe import weekdays

DAYS = weekdays("2026-01-05", 90)                         # 周一开始
SYMBOLS = ["{:06d}".format(600000 + i) for i in range(20)]
SPEC = StrategySpec("t_w", "测试", "五日反转", (("mom_5", -1),), pool=PoolSpec(min_days_listed=0), top_n=3, hold_ratio=0.4)
RETURNS = np.random.default_rng(4).normal(0.0005, 0.02, (len(DAYS), len(SYMBOLS))).clip(-0.08, 0.08)


@pytest.fixture(autouse=True)
def strategy(monkeypatch):
    monkeypatch.setitem(library.STRATEGIES, "t_w", SPEC)


def make(tmp_path, name, upto, suspended=()):
    """数据只到 DAYS[upto] 的库；日历是完整的。suspended：(代码, 起始行) 之后停牌。"""
    raw, clean = tmp_path / (name + "_raw.db"), tmp_path / (name + "_clean.db")
    close = np.round(20 * np.cumprod(1 + RETURNS, axis=0), 2)
    opens = np.vstack([np.full(len(SYMBOLS), 20.0), close[:-1]])
    with SQLiteStorage(raw) as db:
        db.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": DAYS, "is_open": 1}))
        db.upsert_dataframe("instruments", pd.DataFrame({"symbol": SYMBOLS, "name": SYMBOLS, "market": "SH", "asset_type": "stock",
                                                         "list_date": "20100104"}))
        for i, s in enumerate(SYMBOLS):
            rows = [r for r in range(upto + 1) if not any(s == a and r >= b for a, b in suspended)]
            f = pd.DataFrame({"symbol": s, "trade_date": [DAYS[r] for r in rows], "open": opens[rows, i],
                              "high": np.maximum(opens, close)[rows, i], "low": np.minimum(opens, close)[rows, i], "close": close[rows, i],
                              "volume": 1e6, "outstanding_share": 1e8})
            db.upsert_dataframe("daily_bars", f.assign(amount=f["close"] * 1e6))
            db.upsert_dataframe("adj_factors", f[["symbol", "trade_date"]].assign(hfq_factor=1.0))
    conn = reference.connect(str(raw))
    with conn:
        conn.executemany("INSERT INTO st_coverage VALUES (?, 'test', ?, ?)", [(s, DAYS[0], DAYS[-1]) for s in SYMBOLS])
    conn.close()
    build(raw, clean, log=lambda _m: None)
    return PoolData(clean, raw)


def at(day, clock="20:00"):
    return datetime.fromisoformat("{}T{}:00".format(day, clock)).replace(tzinfo=SHANGHAI)


def test_day_by_day_booking_equals_one_replay_and_signals_stay_frozen(tmp_path):
    one, step = acc.connect(str(tmp_path / "one.db")), acc.connect(str(tmp_path / "step.db"))
    start = DAYS[34]                                                              # 周五
    for upto in (36, 39, 40, 46, 52, 59):                                         # 有时隔很多天才更新一次
        with make(tmp_path, "d%d" % upto, upto) as data:
            if upto == 36:
                paper.create(step, data, "t_w", capital=100_000, first_signal=start, now=at(DAYS[36]))
            done = paper.update(step, data, "t_w", now=at(DAYS[upto]))
            assert not done["revised"]
    with make(tmp_path, "all", 59) as data:
        paper.create(one, data, "t_w", capital=100_000, first_signal=start, now=at(DAYS[59]))
        paper.update(one, data, "t_w", now=at(DAYS[59]))
        text = paper.status(step, data, "t_w")
        shot = acc.snapshot(step, data, "t_w")
        json.dumps(shot, allow_nan=False)
        assert sum(p["value"] for p in shot["positions"]) + shot["cash"] == pytest.approx(shot["nav"], abs=1)
        assert all(p["paid"] > 0 and p["since"] for p in shot["positions"]) and len(shot["curves"]["模拟盘"]) == len(shot["dates"])
    for table, order in (("nav", "date"), ("trades", "date, symbol, side"), ("scores", "signal_date, symbol")):
        cols = {"nav": "date, nav, cash, positions, pool_ew", "trades": "date, symbol, side, shares, amount, cost", "scores": "*"}[table]
        a, b = (pd.read_sql_query("SELECT {} FROM {} ORDER BY {}".format(cols, table, order), c) for c in (one, step))
        assert len(a) and a.equals(b), table
    timely = dict(step.execute("SELECT signal_date, timely FROM signals").fetchall())
    assert timely[DAYS[34]] == 0 and timely[DAYS[39]] == 1                        # 晚于成交日开盘才生成的是补录
    assert "补录" in text and "事前" in text and "持仓" in text


def test_midweek_data_does_not_create_a_signal_and_friday_shows_a_plan(tmp_path):
    conn = acc.connect(str(tmp_path / "p.db"))
    with make(tmp_path, "wed", 37) as data:                                       # 数据到周三
        paper.create(conn, data, "t_w", now=at(DAYS[37]))
        assert paper.update(conn, data, "t_w", now=at(DAYS[37]))["new_signals"] == [DAYS[34]]
        assert paper.orders(conn, data, "t_w") is None
    with make(tmp_path, "fri", 39) as data:
        assert paper.update(conn, data, "t_w", now=at(DAYS[39]))["new_signals"] == [DAYS[39]]
        plan = paper.orders(conn, data, "t_w")
        assert plan["exec_date"] == DAYS[40] and len(plan["buy"]) + len(plan["hold"]) == 3
    with make(tmp_path, "mon", 40) as data:                                       # 实际成交与计划一致
        paper.update(conn, data, "t_w", now=at(DAYS[40]))
        got = conn.execute("SELECT symbol FROM trades WHERE date = ? AND side = 'buy'", (DAYS[40],)).fetchall()
        assert {r[0] for r in got} == {b["symbol"] for b in plan["buy"]}


def test_suspended_holding_at_the_latest_day_is_not_treated_as_delisted(tmp_path):
    conn = acc.connect(str(tmp_path / "s.db"))
    with make(tmp_path, "a", 36) as data:
        paper.create(conn, data, "t_w", now=at(DAYS[36]))
        held = paper.update(conn, data, "t_w", now=at(DAYS[36]))["replay"].result.positions["symbol"].iloc[0]
    with make(tmp_path, "b", 42, suspended=[(held, 38)]) as data:
        done = paper.update(conn, data, "t_w", now=at(DAYS[42]))
        assert held in set(done["replay"].result.positions["symbol"])
        assert not conn.execute("SELECT 1 FROM trades WHERE side = 'delisted'").fetchone()


def test_guards(tmp_path, monkeypatch):
    conn = acc.connect(str(tmp_path / "g.db"))
    with make(tmp_path, "a", 36) as data:
        paper.create(conn, data, "t_w", now=at(DAYS[36]))
        paper.update(conn, data, "t_w", now=at(DAYS[36]))
        with pytest.raises(acc.PaperError, match="已经存在"):
            paper.create(conn, data, "t_w")
        conn.execute("UPDATE nav SET nav = nav * 1.01 WHERE date = ?", (DAYS[36],))
        assert [r[0] for r in paper.update(conn, data, "t_w", now=at(DAYS[36]))["revised"]] == [DAYS[36]]
        monkeypatch.setitem(library.STRATEGIES, "t_w", StrategySpec(**{**SPEC.__dict__, "top_n": 4}))
        with pytest.raises(acc.PaperError, match="参数"):
            paper.update(conn, data, "t_w")
    with make(tmp_path, "half", 37, suspended=[(s, 37) for s in SYMBOLS[:10]]) as data:
        with pytest.raises(acc.PaperError, match="没更新完"):                        # 最新一天只有一半股票
            acc.check_ready(data)
    with pytest.raises(acc.PaperError, match="交易日历"):
        acc.signal_days(DAYS, DAYS[-1], DAYS[-1])


def test_fields_added_after_opening_do_not_block_an_account_unless_they_are_used():
    import dataclasses
    from typing import Optional, Tuple

    opened = repr(SPEC).replace("scale_by_count=False, ", "").replace("exclude=None, ", "")          # 开户时策略定义里还没有这两个字段
    assert opened != repr(SPEC) and "scale_by_count" not in opened
    assert acc.same_spec(SPEC, opened) and acc.same_spec(SPEC, repr(SPEC))
    assert not acc.same_spec(dataclasses.replace(SPEC, top_n=SPEC.top_n + 1), opened)                 # 开户时就有的参数变了
    assert not acc.same_spec(dataclasses.replace(SPEC, scale_by_count=True), opened)                  # 新字段被启用了
    assert not acc.same_spec(dataclasses.replace(SPEC, pool=dataclasses.replace(SPEC.pool, min_price=9.0)), opened)      # 嵌在里面的参数变了
    assert not acc.same_spec(dataclasses.replace(SPEC, tags=SPEC.tags + ("x",)), opened)

    @dataclasses.dataclass(frozen=True)
    class Leg:
        days: int = 5
        cap: Optional[float] = None                                       # 后加的

    @dataclasses.dataclass(frozen=True)
    class Plan:
        name: str
        legs: Tuple[Leg, ...] = ()
        notes: Tuple[str, ...] = dataclasses.field(default_factory=tuple)    # 后加的，默认值来自工厂
        n: int = 0                                                           # 后加的，名字是别的字段名的结尾

    def before(x):                                                           # 加这几个字段之前，同一个对象的 repr 长什么样
        return repr(x).replace(", cap=None", "").replace(", notes=(), n=0", "")

    plan = Plan("p", (Leg(5), Leg(10)))
    stored = before(plan)
    assert "cap" not in stored and "notes" not in stored and stored.endswith("Leg(days=10)))")
    assert acc.same_spec(plan, stored)
    assert not acc.same_spec(Plan("p", (Leg(5), Leg(10, cap=0.2))), stored) and not acc.same_spec(Plan("p", (Leg(5),)), stored)
    assert not acc.same_spec(dataclasses.replace(plan, notes=("改过",)), stored) and not acc.same_spec(dataclasses.replace(plan, n=1), stored)
    assert acc.same_spec(Plan("p", (Leg(7),)), before(Plan("p", (Leg(7),)))) and before(Plan("p", (Leg(7),))).endswith("Leg(days=7),))")      # 只有一个元素的元组
    assert not acc.same_spec(Plan("q"), before(Plan("p"))) and acc.same_spec(Plan("p"), before(Plan("p")))
