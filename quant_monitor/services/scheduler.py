"""后台调度：收盘后自动采集、定时拉取资讯。

用一个守护线程按固定节拍检查，逻辑刻意保持简单：
- 最近一个已收盘交易日还没有完整复盘、且当前不在交易时段 → 启动一次采集；
  失败后隔一段时间重试，每个交易日最多尝试若干次；
- 距离上次拉取资讯超过设定间隔 → 拉取一次资讯。
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Optional

from quant_monitor.config import Settings
from quant_monitor.domain.symbols import now_market
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.services.news import NewsService
from quant_monitor.services.sync import SyncService

logger = logging.getLogger(__name__)

TICK_SECONDS = 20.0
RETRY_MINUTES = 30
MAX_ATTEMPTS_PER_DAY = 4


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        sync: SyncService,
        news: NewsService,
        calendar: TradingCalendar,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._sync = sync
        self._news = news
        self._calendar = calendar
        self._clock = clock
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._attempts: Dict[date, int] = {}
        self._last_attempt: Optional[datetime] = None
        self._last_news: Optional[datetime] = None
        hour, minute = settings.daily_sync_time.split(":")
        self._sync_time = (int(hour), int(minute))

    def start(self) -> None:
        if self._thread is not None or not self._settings.auto_sync:
            return
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - 调度线程必须活着
                logger.exception("调度检查出错")
            self._stop.wait(TICK_SECONDS)

    def tick(self) -> None:
        now = self._clock()
        if self._sync.state()["running"]:
            return
        if self._should_sync(now):
            day = self._calendar.latest_closed(now)
            self._attempts[day] = self._attempts.get(day, 0) + 1
            self._last_attempt = now
            self._last_news = now  # 采集任务里已经包含资讯
            logger.info("自动采集 %s（第 %s 次尝试）", day, self._attempts[day])
            self._sync.start()
            return
        interval = timedelta(minutes=self._settings.news_poll_minutes)
        if self._last_news is None or now - self._last_news >= interval:
            self._last_news = now
            result = self._news.refresh()
            if result["inserted"]:
                logger.info("资讯新增 %s 条", result["inserted"])

    def _should_sync(self, now: datetime) -> bool:
        if self._calendar.in_session(now):
            return False
        day = self._calendar.latest_closed(now)
        if day == now.date() and (now.hour, now.minute) < self._sync_time:
            return False  # 当天刚收盘，等数据稳定
        if self._attempts.get(day, 0) >= MAX_ATTEMPTS_PER_DAY:
            return False
        if self._last_attempt is not None and now - self._last_attempt < timedelta(minutes=RETRY_MINUTES):
            return False
        return self._sync.needs_sync()
