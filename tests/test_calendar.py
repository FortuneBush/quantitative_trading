from datetime import date, datetime

from quant_monitor.domain.symbols import SHANGHAI_TZ
from quant_monitor.services.calendar import TradingCalendar


def at(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=SHANGHAI_TZ)


def test_weekday_fallback_without_calendar_data():
    calendar = TradingCalendar()
    assert calendar.source == "weekday_fallback"
    assert calendar.is_trading_day(date(2026, 6, 11))       # 周四
    assert not calendar.is_trading_day(date(2026, 6, 13))   # 周六
    assert calendar.previous(date(2026, 6, 15)) == date(2026, 6, 12)
    assert calendar.next(date(2026, 6, 12)) == date(2026, 6, 15)
    assert calendar.window(date(2026, 6, 14), 3) == [date(2026, 6, 10), date(2026, 6, 11), date(2026, 6, 12)]


def test_latest_closed_and_session_guard():
    calendar = TradingCalendar()
    # 盘中：最近已收盘的是上一个交易日，实时接口处于保护区间
    assert calendar.latest_closed(at(2026, 6, 11, 10, 30)) == date(2026, 6, 10)
    assert calendar.in_session(at(2026, 6, 11, 10, 30))
    assert calendar.in_session(at(2026, 6, 11, 15, 2))      # 收盘后数据稳定前仍算盘中
    # 15:05 之后当日视为已收盘
    assert calendar.latest_closed(at(2026, 6, 11, 15, 5)) == date(2026, 6, 11)
    assert not calendar.in_session(at(2026, 6, 11, 15, 5))
    # 周末回退到周五
    assert calendar.latest_closed(at(2026, 6, 14, 12)) == date(2026, 6, 12)
    assert calendar.phase(at(2026, 6, 14, 12))["code"] == "holiday"
    assert calendar.phase(at(2026, 6, 11, 10))["code"] == "trading"


def test_exchange_calendar_overrides_weekday_rule(container):
    # 模拟数据源的日历入库后，以它为准（6 月 11 日是交易日；假设把它标成休市）
    days = [d for d in container.provider.trading_days() if d != date(2026, 6, 11)]
    container.market.replace_calendar(days)
    container.calendar.reload()
    assert container.calendar.source == "exchange"
    assert not container.calendar.is_trading_day(date(2026, 6, 11))
    assert container.calendar.latest_closed(at(2026, 6, 11, 18)) == date(2026, 6, 10)
    assert container.calendar.next(date(2026, 6, 10)) == date(2026, 6, 12)
