"""自选与个股：自选管理、个股日线按需补齐、个股详情。"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional

from quant_monitor.analysis.indicators import macd, sma_series
from quant_monitor.config import Settings
from quant_monitor.domain.symbols import normalize_symbol, now_market
from quant_monitor.providers import DataProvider
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.services.forecast import ForecastService
from quant_monitor.services.news import NewsService
from quant_monitor.storage import QFQ, ForecastStore, MarketStore, WatchlistStore

logger = logging.getLogger(__name__)


class StockService:
    def __init__(
        self,
        settings: Settings,
        provider: DataProvider,
        market: MarketStore,
        watchlist: WatchlistStore,
        forecasts: ForecastStore,
        forecast_service: ForecastService,
        news: NewsService,
        calendar: TradingCalendar,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._provider = provider
        self._market = market
        self._watchlist = watchlist
        self._forecasts = forecasts
        self._forecast_service = forecast_service
        self._news = news
        self._calendar = calendar
        self._clock = clock
        self._fetch_lock = threading.Lock()

    # ---- 日线 -------------------------------------------------------------
    def ensure_history(self, symbol: str, force: bool = False) -> bool:
        """保证个股前复权日线覆盖到最近一个已收盘交易日；返回是否访问了数据源。"""

        target = self._calendar.latest_closed()
        with self._fetch_lock:
            latest = self._market.latest_stock_day(symbol, QFQ)
            if not force and latest is not None and latest >= target:
                return False
            bars = self._provider.stock_history(symbol, self._settings.history_days)
            # 盘中拉到的当日未完成 K 线不入库。
            bars = [bar for bar in bars if bar.day <= target]
            if bars:
                self._market.replace_stock_history(symbol, bars, QFQ)
            return True

    def refresh_watchlist(self, force: bool = False) -> Dict[str, Any]:
        updated, failed = 0, []  # type: int, List[str]
        for item in self._watchlist.all():
            try:
                if self.ensure_history(item["symbol"], force=force):
                    updated += 1
            except Exception as exc:  # noqa: BLE001 - 单只股票失败不影响其他
                failed.append(item["symbol"])
                logger.warning("自选股 %s 日线更新失败: %s", item["symbol"], str(exc)[:160])
        return {"updated": updated, "failed": failed, "total": len(self._watchlist.all())}

    # ---- 自选 -------------------------------------------------------------
    def add_to_watchlist(self, symbol: str, note: str = "") -> Dict[str, Any]:
        symbol = normalize_symbol(symbol)
        self._watchlist.add(symbol, self._market.instrument_name(symbol), note)
        try:
            self.ensure_history(symbol)
        except Exception as exc:  # noqa: BLE001 - 加自选不应因为数据源失败而失败
            logger.warning("新增自选 %s 时拉取日线失败: %s", symbol, str(exc)[:160])
        return {"symbol": symbol, "name": self._market.instrument_name(symbol) or symbol}

    def watchlist_overview(self) -> Dict[str, Any]:
        """自选列表：最新行情 + 最近一次展望。"""

        day = self._calendar.latest_closed()
        made_on = self._forecasts.latest_made_on()
        outlooks = {}
        if made_on is not None:
            outlooks = {i["subject"]: i for i in self._forecasts.made_on(made_on) if i["subject_type"] == "stock"}
        rows = []
        for item in self._watchlist.all():
            bars = self._market.stock_bars(item["symbol"], QFQ, limit=30)
            last = bars[-1] if bars else None
            outlook = outlooks.get(item["symbol"])
            rows.append({
                "symbol": item["symbol"], "name": item["name"], "note": item["note"],
                "day": last["day"] if last else None,
                "close": last["close"] if last else None,
                "pct_change": round(last["pct_change"], 2) if last and last["pct_change"] is not None else None,
                "amount": last["amount"] if last else None,
                "turnover_rate": last["turnover_rate"] if last else None,
                "spark": [bar["close"] for bar in bars],
                "stale": bool(last) and last["day"] < day.isoformat(),
                "outlook": {
                    "direction": outlook["direction"], "direction_label": outlook["payload"]["direction_label"],
                    "score": outlook["score"], "confidence": outlook["confidence"],
                    "summary": outlook["payload"].get("summary"),
                } if outlook else None,
            })
        return {"day": day.isoformat(), "outlook_made_on": made_on.isoformat() if made_on else None, "items": rows}

    # ---- 详情 -------------------------------------------------------------
    def detail(self, symbol: str) -> Dict[str, Any]:
        symbol = normalize_symbol(symbol)
        error = None
        try:
            self.ensure_history(symbol)
        except Exception as exc:  # noqa: BLE001
            error = "日线更新失败：{}".format(str(exc)[:160])
        bars = self._market.stock_bars(symbol, QFQ, limit=self._settings.history_days)
        name = self._market.instrument_name(symbol) or next(
            (i["name"] for i in self._watchlist.all() if i["symbol"] == symbol), symbol)
        result: Dict[str, Any] = {
            "symbol": symbol, "name": name, "in_watchlist": self._watchlist.contains(symbol),
            "adjust": QFQ, "bars": bars, "indicators": None, "outlook": None, "error": error,
            "news": self._news.feed(symbol=symbol, limit=15),
            "forecast_history": self._forecasts.history(subject=symbol, limit=20),
        }
        if bars:
            closes = [bar["close"] for bar in bars]
            lines = macd(closes)
            result["indicators"] = {
                "ma5": sma_series(closes, 5), "ma10": sma_series(closes, 10),
                "ma20": sma_series(closes, 20), "ma60": sma_series(closes, 60),
                "macd": {"dif": lines[0], "dea": lines[1], "hist": lines[2]} if lines else None,
            }
            last_day = date.fromisoformat(bars[-1]["day"])
            result["outlook"] = self._forecast_service.stock_outlook(
                symbol, name, last_day, self._forecast_service.market_score(last_day))
            result["last"] = bars[-1]
        return result
