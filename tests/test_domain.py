from datetime import date, datetime, timezone

import pytest

from quant_monitor.domain import DailyBar, limit_prices, limit_ratio, normalize_symbol, parse_day
from quant_monitor.domain.symbols import SHANGHAI_TZ, ensure_market_time, exchange_of, symbol_code


@pytest.mark.parametrize("raw, expected", [
    ("600519", "600519.SH"),
    ("sh600519", "600519.SH"),
    ("600519.sh", "600519.SH"),
    ("000001", "000001.SZ"),
    ("300750.SZ", "300750.SZ"),
    ("688981", "688981.SH"),
    ("430047", "430047.BJ"),
    ("920113", "920113.BJ"),
])
def test_normalize_symbol(raw, expected):
    assert normalize_symbol(raw) == expected
    assert symbol_code(expected) == expected[:6]
    assert exchange_of(expected[:6]) == expected[-2:]


@pytest.mark.parametrize("raw", ["", "abc", "12345", "600519.XX", "1234567"])
def test_normalize_symbol_rejects_garbage(raw):
    with pytest.raises(ValueError):
        normalize_symbol(raw)


def test_limit_ratio_by_board_and_name():
    assert limit_ratio("600519.SH", "贵州茅台") == pytest.approx(0.10)
    assert limit_ratio("300750.SZ", "宁德时代") == pytest.approx(0.20)
    assert limit_ratio("688981.SH", "中芯国际") == pytest.approx(0.20)
    assert limit_ratio("430047.BJ", "诺思兰德") == pytest.approx(0.30)
    assert limit_ratio("600001.SH", "*ST 示例") == pytest.approx(0.05)


def test_limit_prices_round_half_up_to_cent():
    # 10.05 * 1.1 = 11.055 -> 11.06（四舍五入），而不是浮点截断出的 11.05
    assert limit_prices(10.05, 0.10) == (11.06, 9.05)
    assert limit_prices(1.44, 0.05) == (1.51, 1.37)
    assert limit_prices(100.0, 0.20) == (120.0, 80.0)


def test_parse_day_accepts_common_forms():
    assert parse_day("2026-06-11") == date(2026, 6, 11)
    assert parse_day("20260611") == date(2026, 6, 11)
    assert parse_day(datetime(2026, 6, 11, 9, 30)) == date(2026, 6, 11)
    assert parse_day(date(2026, 6, 11)) == date(2026, 6, 11)


def test_ensure_market_time_normalizes_to_shanghai():
    utc = datetime(2026, 6, 11, 7, 0, tzinfo=timezone.utc)
    local = ensure_market_time(utc)
    assert local.utcoffset() == SHANGHAI_TZ.utcoffset(None)
    assert local.hour == 15


def test_daily_bar_fills_pct_change_and_validates():
    bar = DailyBar(symbol="600519.sh", day=date(2026, 6, 11), close=110.0, pre_close=100.0)
    assert bar.symbol == "600519.SH"
    assert bar.pct_change == pytest.approx(10.0)
    with pytest.raises(ValueError):
        DailyBar(symbol="600519.SH", day=date(2026, 6, 11), close=-1.0)
    with pytest.raises(ValueError):
        DailyBar(symbol="600519.SH", day=date(2026, 6, 11), close=10.0, volume=-5.0)
    # 数据源用 0 表示“没有”的字段统一成 None，而不是当成真实价格
    empty = DailyBar(symbol="600519.SH", day=date(2026, 6, 11), close=10.0, open=0.0, pre_close=0.0)
    assert empty.open is None and empty.pre_close is None and empty.pct_change is None
