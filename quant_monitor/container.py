"""组合根：把配置、数据源、存储和各个服务装配在一起，并管理生命周期。

想知道“某个功能由谁负责”，从这里顺着看最快。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Callable, Optional

from quant_monitor.analysis.narrator import build_narrator
from quant_monitor.config import Settings
from quant_monitor.domain.symbols import now_market
from quant_monitor.providers import DataProvider, build_provider
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.services.forecast import ForecastService
from quant_monitor.services.news import NewsService
from quant_monitor.services.review import ReviewService
from quant_monitor.services.scheduler import Scheduler
from quant_monitor.services.stocks import StockService
from quant_monitor.services.sync import SyncService
from quant_monitor.storage import (
    Database,
    ForecastStore,
    JournalStore,
    MarketStore,
    NewsStore,
    ReviewStore,
    SyncStore,
    WatchlistStore,
)

logger = logging.getLogger(__name__)


class Container:
    def __init__(
        self,
        settings: Settings,
        provider: Optional[DataProvider] = None,
        clock: Callable[[], datetime] = now_market,
        database_path: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.db = Database(database_path or settings.database_file)
        self.provider = provider or build_provider(settings, clock)

        # 存储
        self.market = MarketStore(self.db)
        self.news_store = NewsStore(self.db)
        self.reviews = ReviewStore(self.db)
        self.forecasts = ForecastStore(self.db)
        self.watchlist = WatchlistStore(self.db)
        self.journal = JournalStore(self.db)
        self.sync_runs = SyncStore(self.db)
        self.sync_runs.mark_interrupted()
        self._seed_watchlist()

        # 服务
        self.calendar = TradingCalendar(self.market, clock)
        self.narrator = build_narrator(settings)
        self.news = NewsService(settings, self.provider, self.news_store, self.market, self.watchlist, clock)
        self.review = ReviewService(settings, self.market, self.reviews, self.watchlist, self.news,
                                    self.calendar, self.narrator, clock)
        self.forecast = ForecastService(settings, self.market, self.forecasts, self.reviews, self.watchlist,
                                        self.calendar, self.narrator, clock)
        self.stocks = StockService(settings, self.provider, self.market, self.watchlist, self.forecasts,
                                   self.forecast, self.news, self.calendar, clock)
        self.sync = SyncService(settings, self.provider, self.market, self.sync_runs, self.calendar,
                                self.news, self.stocks, self.review, self.forecast, clock)
        self.scheduler = Scheduler(settings, self.sync, self.news, self.calendar, clock)

    def _seed_watchlist(self) -> None:
        seeds = list(self.settings.watchlist)
        if hasattr(self.provider, "sample_symbols"):
            seeds = self.provider.sample_symbols()  # 模拟数据源里没有真实代码，换成它自己的股票
        self.watchlist.seed(seeds)

    def start(self) -> None:
        logger.info("数据源=%s 数据库=%s 交易日历=%s", self.provider.name, self.db.path, self.calendar.source)
        self.scheduler.start()

    def close(self) -> None:
        self.scheduler.stop()
        self.sync.wait(timeout=5)
        self.provider.close()
        self.db.close()
