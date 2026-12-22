"""快速日线通道：用构造的 baostock 行，不访问网络。"""

import sqlite3

import pandas as pd
import pytest

from q_platform.data import fast_bars as fb
from q_platform.data.storage import SQLiteStorage

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]


def row(day, close, pre, *, volume=1000000, turn="1.000000", status="1", st="0"):
    if status == "0":
        return [day, str(pre), str(pre), str(pre), str(pre), str(pre), "0", "0", "", "0", st]
    return [day, str(pre), str(max(close, pre)), str(min(close, pre)), str(close), str(pre), str(volume), str(volume * close), turn, "1", st]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "m.db")
    with SQLiteStorage(path) as s:
        s.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": DAYS, "is_open": 1}))
        s.upsert_dataframe("instruments", pd.DataFrame({"symbol": ["600001", "920001"], "name": ["甲", "北"], "market": ["SH", "BJ"],
                                                        "asset_type": "stock", "list_date": "20100104", "source": "exchange"}))
        s.upsert_dataframe("daily_bars", pd.DataFrame({
            "symbol": "600001", "trade_date": DAYS[:2], "open": [10.0, 10.0], "high": [10.0, 10.5], "low": [10.0, 10.0],
            "close": [10.0, 10.5], "volume": 1000000.0, "outstanding_share": 1e8}))
        s.upsert_dataframe("adj_factors", pd.DataFrame({"symbol": "600001", "trade_date": DAYS[:2], "hfq_factor": 2.0}))
    return path


OLD = [row(DAYS[0], 10.0, 10.0), row(DAYS[1], 10.5, 10.0)]


def run(path, rows, events=lambda s: pytest.fail("不该请求复权因子")):
    summary = fb.update(path, DAYS[-1], results=[("600001", rows, "")], events=events)
    conn = sqlite3.connect(path)
    bars = conn.execute("SELECT b.trade_date, close, hfq_factor, turnover_rate, outstanding_share FROM daily_bars b JOIN adj_factors a "
                        "USING (symbol, trade_date) WHERE symbol='600001' AND trade_date > ? ORDER BY 1", (DAYS[1],)).fetchall()
    st = conn.execute("SELECT start_date, end_date FROM st_periods WHERE symbol='600001'").fetchall()
    cover = conn.execute("SELECT start_date, end_date FROM st_coverage WHERE symbol='600001'").fetchall()
    conn.close()
    return summary, bars, st, cover


def test_plain_days_carry_the_factor_and_record_st(db):
    summary, bars, st, cover = run(db, OLD + [row(DAYS[2], 10.6, 10.5), row(DAYS[3], 0, 10.6, status="0"), row(DAYS[4], 10.1, 10.6, st="1")])
    assert [b[:3] for b in bars] == [(DAYS[2], 10.6, 2.0), (DAYS[4], 10.1, 2.0)]       # 停牌日没有行情行
    assert bars[0][3] == pytest.approx(0.01) and bars[0][4] == 1e8
    assert st == [(DAYS[4], DAYS[4])] and cover == [(DAYS[0], DAYS[4])]
    assert summary["stocks"] == 1 and not summary["skipped"]


def test_ex_dividend_uses_sina_factor_only_when_consistent(db):
    rows = OLD + [row(DAYS[2], 5.3, 5.25)]                                              # 10 送 10：昨收 10.5 -> 5.25
    summary, bars, _, _ = run(db, rows, events=lambda s: [("2010-01-04", 2.0), (DAYS[2], 3.0)])
    assert not bars and "除权" in summary["skipped"]["600001"]                          # 因子应翻倍，新浪只给 1.5 倍：不写
    summary, bars, _, _ = run(db, rows, events=lambda s: [("2010-01-04", 2.0), (DAYS[2], 4.0)])
    assert bars[0][:3] == (DAYS[2], 5.3, 4.0) and summary["ex_dividend"] == 1


def test_mismatch_with_stored_rows_writes_nothing(db):
    bad = [row(DAYS[0], 10.0, 10.0), row(DAYS[1], 10.4, 10.0), row(DAYS[2], 10.6, 10.4)]
    summary, bars, _, cover = run(db, bad)
    assert not bars and not cover and "不一致" in summary["skipped"]["600001"]
    summary, bars, _, _ = run(db, OLD[1:] + [row(DAYS[2], 10.6, 10.5)])
    assert not bars and "重叠" in summary["skipped"]["600001"]
