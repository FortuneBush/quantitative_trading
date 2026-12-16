"""指数日线采集的测试：用假的 akshare 模块，不访问网络。"""

import sqlite3

import pandas as pd
import pytest

from q_platform.data import index_bars
from q_platform.data.storage import SQLiteStorage

CALENDAR = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]


class FakeAk:
    def __init__(self, csindex_failures=0, csindex_down=False):
        self.csindex_failures, self.csindex_down, self.calls = csindex_failures, csindex_down, []

    def stock_zh_index_hist_csindex(self, symbol, start_date, end_date):
        self.calls.append(("csindex", symbol))
        if self.csindex_down or self.csindex_failures > 0:
            self.csindex_failures -= 1
            raise ConnectionError("proxy closed")
        return pd.DataFrame({
            # 2026-11-30 早于 start，2026-12-05 是周六（不在交易日历里），12-07 收盘缺失
            "日期": ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-07"],
            "开盘": [1, 3900.0, None, 3950.0, 3960.0, 1, 3970.0],
            "最高": [1, 3920.0, None, 3960.0, 3980.0, 1, 3990.0],
            "最低": [1, 3890.0, None, 3940.0, 3950.0, 1, 3960.0],
            "收盘": [1, 3910.0, 3930.0, 3955.0, 3975.0, 1, None],
            "成交量": [1, 1.2e10, None, 1.3e10, 1.4e10, 1, 1.5e10],
            "成交金额": [1, 3600.5, None, 3700.0, 3800.0, 1, 3900.0],
        })

    def stock_zh_index_daily(self, symbol):
        self.calls.append(("sina", symbol))
        return pd.DataFrame({"date": pd.to_datetime(CALENDAR).date, "open": 10.0, "high": 11.0, "low": 9.0,
                             "close": [10.0, 10.5, 10.2, 10.8, 11.0], "volume": 1000})


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "raw.db")
    with SQLiteStorage(path) as storage:
        storage.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": CALENDAR, "is_open": 1}))
    return path


def rows(path, code):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT trade_date, open, close, volume, amount, source FROM index_bars WHERE index_code = ? "
                            "ORDER BY trade_date", (code,)).fetchall()
    finally:
        conn.close()


def test_csindex_units_calendar_and_missing_values(db):
    summary = index_bars.update(db, codes=["000300"], ak=FakeAk(), start="2026-12-01", wait=0)
    assert summary["ok"]["000300"]["source"] == "csindex" and not summary["failed"]
    assert rows(db, "000300") == [
        ("2026-12-01", 3900.0, 3910.0, 1.2e10, 3600.5e8, "csindex"),   # 成交额 亿元 -> 元
        ("2026-12-02", None, 3930.0, None, None, "csindex"),          # 缺的字段留空，不填 0
        ("2026-12-03", 3950.0, 3955.0, 1.3e10, 3700.0e8, "csindex"),
        ("2026-12-04", 3960.0, 3975.0, 1.4e10, 3800.0e8, "csindex"),
    ]                                                                 # 周六、开始日之前、没有收盘价的行都不要


def test_retry_then_fallback_to_sina(db):
    flaky = FakeAk(csindex_failures=1)
    index_bars.update(db, codes=["000300"], ak=flaky, start="2026-12-01", wait=0, retries=2)
    assert [c[0] for c in flaky.calls] == ["csindex", "csindex"] and rows(db, "000300")[0][-1] == "csindex"

    down = FakeAk(csindex_down=True)
    summary = index_bars.update(db, codes=["000300"], ak=down, start="2026-12-01", wait=0, retries=1)
    assert summary["ok"]["000300"]["source"] == "sina"
    assert ("sina", "sh000300") in down.calls
    got = rows(db, "000300")                                          # 整段替换：不会和上一次的中证数据混在一起
    assert [r[0] for r in got] == CALENDAR and {r[-1] for r in got} == {"sina"} and got[0][4] is None


def test_sina_prefix_and_total_failure(db):
    ak = FakeAk()
    index_bars.update(db, codes=["399006", "899050"], ak=ak, start="2026-12-01", wait=0)
    assert ("sina", "sz399006") in ak.calls and ("sina", "bj899050") in ak.calls
    summary = index_bars.update(db, codes=["932000"], ak=FakeAk(csindex_down=True), start="2026-12-01", wait=0, retries=0)
    assert "932000" in summary["failed"] and rows(db, "932000") == []


def test_load_close(db):
    index_bars.update(db, codes=["000300"], ak=FakeAk(), start="2026-12-01", wait=0)
    conn = sqlite3.connect(db)
    assert index_bars.load_close(conn, "000300", "2026-12-02", "2026-12-03") == {"2026-12-02": 3930.0, "2026-12-03": 3955.0}
    conn.close()
