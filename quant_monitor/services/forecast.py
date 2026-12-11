"""次日展望：生成预测 → 落库留痕 → 下一交易日收盘后自动对照实际涨跌验证。

每条预测都保存当时的全部依据（因子、价位、文字），事后不可修改，只追加验证结果，
这样命中率统计才是诚实的。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from quant_monitor.analysis.narrator import Narrator
from quant_monitor.analysis.scoring import (
    INDEX_NEUTRAL_BAND,
    STOCK_NEUTRAL_BAND,
    judge,
    market_outlook,
    stock_outlook,
)
from quant_monitor.config import Settings
from quant_monitor.domain.symbols import now_market
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.storage import QFQ, ForecastStore, MarketStore, ReviewStore, WatchlistStore

logger = logging.getLogger(__name__)

ANALOG_HISTORY_DAYS = 2500  # 历史相似统计使用的指数日线数量（约 10 年）
EXPIRE_AFTER_DAYS = 15  # 目标日过去这么多天仍无行情，预测标记为过期


class ForecastService:
    def __init__(
        self,
        settings: Settings,
        market: MarketStore,
        forecasts: ForecastStore,
        reviews: ReviewStore,
        watchlist: WatchlistStore,
        calendar: TradingCalendar,
        narrator: Narrator,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._market = market
        self._forecasts = forecasts
        self._reviews = reviews
        self._watchlist = watchlist
        self._calendar = calendar
        self._narrator = narrator
        self._clock = clock

    # ---- 生成 -------------------------------------------------------------
    def generate(self, day: date) -> Dict[str, Any]:
        """基于 ``day`` 收盘后的数据，为下一交易日生成并保存预测。"""

        target = self._calendar.next(day)
        review = self._reviews.get(day)
        saved = 0
        market_score: Optional[float] = None

        for spec in self._settings.indices:
            is_benchmark = spec.symbol == self._settings.benchmark_index
            bars = self._market.index_bars(spec.symbol, end_day=day, limit=ANALOG_HISTORY_DAYS)
            if not bars or bars[-1]["day"] != day.isoformat():
                continue
            outlook = market_outlook(
                bars,
                breadth=(review or {}).get("breadth") if is_benchmark else None,
                sentiment=(review or {}).get("sentiment") if is_benchmark else None,
            )
            if outlook is None:
                continue
            outlook["summary"] = self._narrator.market_outlook_summary(outlook, review if is_benchmark else None)
            if is_benchmark:
                market_score = outlook["score"]
            self._save(day, target, spec.symbol, spec.name, "market" if is_benchmark else "index",
                       outlook, bars[-1]["close"])
            saved += 1

        for item in self._watchlist.all():
            outlook = self.stock_outlook(item["symbol"], item["name"], day, market_score)
            if outlook is None:
                continue
            self._save(day, target, item["symbol"], item["name"], "stock", outlook, outlook["levels"]["last"])
            saved += 1
        logger.info("已生成 %s 条面向 %s 的预测", saved, target)
        return {"made_on": day.isoformat(), "target_day": target.isoformat(), "saved": saved}

    def stock_outlook(
        self, symbol: str, name: str, day: date, market_score: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """计算一只股票的展望（不落库）；当日没有日线时返回 None。"""

        bars = self._market.stock_bars(symbol, QFQ, end_day=day, limit=self._settings.history_days)
        if not bars or bars[-1]["day"] != day.isoformat():
            return None
        outlook = stock_outlook(bars, market_score)
        if outlook is None:
            return None
        outlook["summary"] = self._narrator.stock_outlook_summary(name, outlook)
        return outlook

    def market_score(self, day: date) -> Optional[float]:
        for item in self._forecasts.made_on(day):
            if item["subject_type"] == "market":
                return item["score"]
        return None

    def _save(self, day: date, target: date, subject: str, name: str, subject_type: str,
              outlook: Dict[str, Any], base_close: float) -> None:
        self._forecasts.save({
            "made_on": day.isoformat(), "target_day": target.isoformat(), "subject": subject,
            "subject_name": name, "subject_type": subject_type, "direction": outlook["direction"],
            "score": outlook["score"], "confidence": outlook["confidence"], "base_close": base_close,
            "payload": outlook,
        })

    # ---- 验证 -------------------------------------------------------------
    def evaluate(self) -> Dict[str, int]:
        """对照已入库的实际行情，验证所有待验证的预测。"""

        evaluated = expired = 0
        today = self._clock().date()
        for item in self._forecasts.pending():
            target = date.fromisoformat(item["target_day"])
            actual = self._actual_pct(item["subject"], item["subject_type"], target)
            if actual is None:
                if today - target > timedelta(days=EXPIRE_AFTER_DAYS):
                    self._forecasts.set_outcome(item["id"], "expired", None)
                    expired += 1
                continue
            band = STOCK_NEUTRAL_BAND if item["subject_type"] == "stock" else INDEX_NEUTRAL_BAND
            self._forecasts.set_outcome(item["id"], judge(item["direction"], actual, band), round(actual, 3))
            evaluated += 1
        return {"evaluated": evaluated, "expired": expired}

    def _actual_pct(self, subject: str, subject_type: str, target: date) -> Optional[float]:
        if subject_type == "stock":
            bars = self._market.stock_bars(subject, QFQ, end_day=target, limit=1)
            if bars and bars[-1]["day"] == target.isoformat() and bars[-1]["pct_change"] is not None:
                return bars[-1]["pct_change"]
            row = self._market.snapshot_row(subject, target)
            return row["pct_change"] if row else None
        bars = self._market.index_bars(subject, end_day=target, limit=1)
        if bars and bars[-1]["day"] == target.isoformat():
            return bars[-1]["pct_change"]
        return None

    # ---- 查询 -------------------------------------------------------------
    def document(self, day: Optional[date] = None) -> Optional[Dict[str, Any]]:
        """某天做出的全部预测；``day`` 为空时取最新一批。"""

        day = day or self._forecasts.latest_made_on()
        if day is None:
            return None
        items = self._forecasts.made_on(day)
        if not items:
            return None

        def view(item: Dict[str, Any]) -> Dict[str, Any]:
            result = dict(item["payload"])
            result.update({
                "id": item["id"], "symbol": item["subject"], "name": item["subject_name"],
                "base_close": item["base_close"], "outcome": item["outcome"], "actual_pct": item["actual_pct"],
            })
            return result

        stocks = [view(i) for i in items if i["subject_type"] == "stock"]
        stocks.sort(key=lambda s: s["score"], reverse=True)
        return {
            "made_on": day.isoformat(),
            "target_day": items[0]["target_day"],
            "created_at": max(i["created_at"] for i in items),
            "market": next((view(i) for i in items if i["subject_type"] == "market"), None),
            "indices": [view(i) for i in items if i["subject_type"] == "index"],
            "stocks": stocks,
            "rules": {
                "direction_threshold": 15,
                "index_neutral_band": INDEX_NEUTRAL_BAND,
                "stock_neutral_band": STOCK_NEUTRAL_BAND,
            },
        }

    def track_record(self, limit: int = 60) -> Dict[str, Any]:
        """命中率统计与最近的预测记录。"""

        groups: Dict[str, Dict[str, Any]] = {}
        for row in self._forecasts.stats():
            group = groups.setdefault(row["subject_type"], {"total": 0, "hits": 0, "by_direction": {}})
            group["total"] += row["total"]
            group["hits"] += row["hits"]
            group["by_direction"][row["direction"]] = {
                "total": row["total"], "hits": row["hits"],
                "rate": round(row["hits"] / float(row["total"]), 3) if row["total"] else None,
                "avg_pct": round(row["avg_pct"], 3) if row["avg_pct"] is not None else None,
            }
        for group in groups.values():
            group["rate"] = round(group["hits"] / float(group["total"]), 3) if group["total"] else None
        return {
            "stats": groups,
            "market_history": self._forecasts.history(subject_type="market", limit=limit),
            "recent": self._forecasts.history(limit=limit),
        }
