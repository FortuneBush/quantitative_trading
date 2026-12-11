"""交易日历：优先使用入库的交易所日历，缺失时退回“周一至周五”近似规则。"""

from __future__ import annotations

import bisect
from datetime import date, datetime, time, timedelta
from typing import Callable, Dict, List, Optional

from quant_monitor.domain.symbols import now_market
from quant_monitor.storage import MarketStore

# 09:00 起行情源开始清零重置，15:05 后收盘数据才稳定；这段时间内的“实时快照”
# 不能当作任何一个完整交易日的数据。
SESSION_GUARD_START = time(9, 0)
SESSION_GUARD_END = time(15, 5)


class TradingCalendar:
    def __init__(self, store: Optional[MarketStore] = None, clock: Callable[[], datetime] = now_market) -> None:
        self._store = store
        self._clock = clock
        self._days: List[date] = []
        self.reload()

    def reload(self) -> None:
        self._days = self._store.calendar_days() if self._store is not None else []

    @property
    def source(self) -> str:
        return "exchange" if self._days else "weekday_fallback"

    def _covered(self, day: date) -> bool:
        return bool(self._days) and self._days[0] <= day <= self._days[-1]

    def is_trading_day(self, day: date) -> bool:
        if self._covered(day):
            i = bisect.bisect_left(self._days, day)
            return i < len(self._days) and self._days[i] == day
        return day.weekday() < 5

    def previous(self, day: date) -> date:
        """严格早于 ``day`` 的最近交易日。"""

        cursor = day - timedelta(days=1)
        while not self.is_trading_day(cursor):
            cursor -= timedelta(days=1)
        return cursor

    def next(self, day: date) -> date:
        """严格晚于 ``day`` 的最近交易日。"""

        cursor = day + timedelta(days=1)
        while not self.is_trading_day(cursor):
            cursor += timedelta(days=1)
        return cursor

    def window(self, end: date, count: int) -> List[date]:
        """截至 ``end``（含）的最近 ``count`` 个交易日，升序。"""

        days: List[date] = []
        cursor = end if self.is_trading_day(end) else self.previous(end)
        while len(days) < count:
            days.append(cursor)
            cursor = self.previous(cursor)
        return days[::-1]

    def latest_closed(self, now: Optional[datetime] = None) -> date:
        """最近一个已经收盘的交易日。"""

        now = now or self._clock()
        today = now.date()
        if self.is_trading_day(today) and now.time() >= SESSION_GUARD_END:
            return today
        return self.previous(today)

    def in_session(self, now: Optional[datetime] = None) -> bool:
        """当前是否处于交易时段（含开盘前重置和收盘后数据稳定前的保护区间）。"""

        now = now or self._clock()
        return self.is_trading_day(now.date()) and SESSION_GUARD_START <= now.time() < SESSION_GUARD_END

    def phase(self, now: Optional[datetime] = None) -> Dict[str, str]:
        now = now or self._clock()
        clock = now.time()
        if not self.is_trading_day(now.date()):
            return {"code": "holiday", "label": "休市"}
        if clock < time(9, 15):
            return {"code": "pre_open", "label": "盘前"}
        if clock < time(9, 30):
            return {"code": "auction", "label": "集合竞价"}
        if clock < time(11, 30):
            return {"code": "trading", "label": "交易中"}
        if clock < time(13, 0):
            return {"code": "lunch", "label": "午间休市"}
        if clock < time(15, 0):
            return {"code": "trading", "label": "交易中"}
        return {"code": "closed", "label": "已收盘"}
