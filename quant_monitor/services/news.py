"""消息服务：拉取快讯与自选股新闻 → 规则加工 → 去重入库 → 检索。"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from quant_monitor.analysis.news_rules import SymbolLinker, enrich, similar_titles
from quant_monitor.config import Settings
from quant_monitor.domain import NewsItem
from quant_monitor.domain.symbols import now_market
from quant_monitor.providers import DataProvider
from quant_monitor.storage import MarketStore, NewsStore, WatchlistStore

logger = logging.getLogger(__name__)


class NewsService:
    def __init__(
        self,
        settings: Settings,
        provider: DataProvider,
        news: NewsStore,
        market: MarketStore,
        watchlist: WatchlistStore,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._provider = provider
        self._news = news
        self._market = market
        self._watchlist = watchlist
        self._clock = clock
        self._lock = threading.Lock()
        self._linker: Optional[SymbolLinker] = None
        self._linker_size = -1
        self.last_refresh: Optional[Dict[str, Any]] = None

    def _get_linker(self) -> SymbolLinker:
        size = self._market.instrument_count()
        if self._linker is None or size != self._linker_size:
            names = self._market.instrument_names()
            for item in self._watchlist.all():  # 名录还没采集时，至少能关联自选股
                if item["name"] and item["name"] != item["symbol"]:
                    names.setdefault(item["name"], item["symbol"])
            self._linker, self._linker_size = SymbolLinker(names), size
        return self._linker

    def refresh(self, include_watchlist: bool = False) -> Dict[str, Any]:
        """拉取最新资讯并入库；返回本次统计。不会抛出数据源异常。"""

        with self._lock:
            items: List[NewsItem] = []
            errors: List[str] = []
            try:
                items.extend(self._provider.flash_news())
            except Exception as exc:  # noqa: BLE001
                errors.append("快讯: {}".format(str(exc)[:160]))
            if include_watchlist:
                failed = 0
                for symbol in self._watchlist.symbols():
                    try:
                        items.extend(self._provider.stock_news(symbol))
                    except Exception as exc:  # noqa: BLE001
                        failed += 1
                        logger.warning("个股新闻 %s 失败: %s", symbol, str(exc)[:120])
                if failed:
                    errors.append("{} 只自选股的新闻拉取失败".format(failed))
            linker = self._get_linker()
            horizon = self._clock() + timedelta(minutes=10)
            records = [enrich(item, linker) for item in items if item.published_at <= horizon]
            inserted = self._news.insert(records)
            self._news.prune(self._clock() - timedelta(days=self._settings.news_retention_days))
            self.last_refresh = {
                "at": self._clock().isoformat(timespec="seconds"),
                "fetched": len(items),
                "inserted": inserted,
                "errors": errors,
            }
            return self.last_refresh

    def feed(
        self,
        *,
        day: Optional[date] = None,
        keyword: str = "",
        tag: str = "",
        scope: str = "all",
        symbol: Optional[str] = None,
        sentiment: str = "",
        before_id: Optional[int] = None,
        limit: int = 40,
    ) -> List[Dict[str, Any]]:
        symbols = None
        min_importance = 0
        if symbol:
            symbols = [symbol]
        elif scope == "watchlist":
            symbols = self._watchlist.symbols()
        elif scope == "important":
            min_importance = 3
        rows = self._news.search(
            day=day, keyword=keyword, tag=tag, symbols=symbols, min_importance=min_importance,
            sentiment=sentiment, before_id=before_id, limit=limit,
        )
        return self.mark_watchlist(rows)

    def mark_watchlist(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        watching = set(self._watchlist.symbols())
        for row in rows:
            row["watchlist"] = any(link["symbol"] in watching for link in row["symbols"])
        return rows

    def highlights(self, since: datetime, until: Optional[datetime] = None, limit: int = 8) -> List[Dict[str, Any]]:
        """一段时间内的要闻：自选相关优先，其次按重要度。"""

        rows = self.mark_watchlist(
            self._news.search(since=since, until=until, order="importance", limit=max(limit * 4, 40))
        )
        rows.sort(key=lambda r: (r["watchlist"], r["importance"], r["published_at"]), reverse=True)
        picked: List[Dict[str, Any]] = []
        for row in rows:  # 多个来源改写同一条消息时只保留排在最前的一条
            if not any(similar_titles(row["title"], other["title"]) for other in picked):
                picked.append(row)
            if len(picked) >= limit:
                break
        return picked

    def tags(self, days: int = 3) -> List[Dict[str, Any]]:
        return self._news.tag_counts(self._clock() - timedelta(days=days))
