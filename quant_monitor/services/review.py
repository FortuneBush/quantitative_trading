"""每日复盘：把某个交易日入库的行情、涨停池、板块、资讯汇总成一份复盘文档。

复盘文档是一个 JSON 结构（见 ``ReviewService.build`` 的返回值），生成后存入
``reviews`` 表，前端直接渲染。缺失的部分为 ``None`` / 空列表，并在 ``coverage``
里标明，绝不用 0 伪造。
"""

from __future__ import annotations

import statistics
from collections import OrderedDict
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence

from quant_monitor.analysis.indicators import pct_return, sma
from quant_monitor.analysis.narrator import Narrator
from quant_monitor.analysis.scoring import market_sentiment
from quant_monitor.config import Settings
from quant_monitor.domain.symbols import SHANGHAI_TZ, limit_prices, limit_ratio, now_market
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.services.news import NewsService
from quant_monitor.storage import QFQ, MarketStore, ReviewStore, WatchlistStore

# 涨跌幅分布的分档（百分数，左闭右开；0 单独一档）。
DISTRIBUTION = [
    ("≤-7%", None, -7.0), ("-7~-5%", -7.0, -5.0), ("-5~-3%", -5.0, -3.0), ("-3~-1%", -3.0, -1.0),
    ("-1~0%", -1.0, 0.0), ("平", 0.0, 0.0), ("0~1%", 0.0, 1.0), ("1~3%", 1.0, 3.0),
    ("3~5%", 3.0, 5.0), ("5~7%", 5.0, 7.0), ("≥7%", 7.0, None),
]
RANK_SIZE = 10


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    return round(value, digits) if value is not None else None


def _bucket_index(pct: float) -> int:
    if pct == 0:
        return 5
    if pct < 0:
        return 0 if pct <= -7 else 1 if pct <= -5 else 2 if pct <= -3 else 3 if pct <= -1 else 4
    return 10 if pct >= 7 else 9 if pct >= 5 else 8 if pct >= 3 else 7 if pct >= 1 else 6


class ReviewService:
    def __init__(
        self,
        settings: Settings,
        market: MarketStore,
        reviews: ReviewStore,
        watchlist: WatchlistStore,
        news: NewsService,
        calendar: TradingCalendar,
        narrator: Narrator,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._market = market
        self._reviews = reviews
        self._watchlist = watchlist
        self._news = news
        self._calendar = calendar
        self._narrator = narrator
        self._clock = clock

    # ---- 对外 -------------------------------------------------------------
    def build_and_save(self, day: date) -> Dict[str, Any]:
        review = self.build(day)
        self._reviews.save(day, review)
        return review

    def get(self, day: date) -> Optional[Dict[str, Any]]:
        """读取已生成的复盘，并补上随时会变的导航信息。"""

        review = self._reviews.get(day)
        if review is None:
            return None
        review["navigation"] = self.navigation(day)
        return review

    def navigation(self, day: date) -> Dict[str, Any]:
        days = self._reviews.days()
        earlier = [d for d in days if d < day.isoformat()]
        later = [d for d in days if d > day.isoformat()]
        return {"previous": earlier[0] if earlier else None, "next": later[-1] if later else None,
                "latest": days[0] if days else None}

    # ---- 构建 -------------------------------------------------------------
    def build(self, day: date) -> Dict[str, Any]:
        previous_day = self._calendar.previous(day)
        snapshot = self._market.snapshot_rows(day)
        indices = self._indices(day)
        breadth = self._breadth(snapshot)
        limit = self._limit(day, previous_day, snapshot)
        if breadth is not None:
            # 有涨停池时以涨停池为准；没有时按涨跌幅限制近似统计。
            if limit is not None:
                breadth["limit_up"], breadth["limit_down"] = limit["up_count"], limit["down_count"]
            else:
                breadth["limit_up"], breadth["limit_down"] = self._approx_limits(snapshot)
        sentiment = market_sentiment(breadth, limit)
        turnover = self._turnover(day, snapshot, indices)
        review: Dict[str, Any] = {
            "day": day.isoformat(),
            "weekday": "一二三四五六日"[day.weekday()],
            "previous_trading_day": previous_day.isoformat(),
            "next_trading_day": self._calendar.next(day).isoformat(),
            "generated_at": self._clock().isoformat(timespec="seconds"),
            "calendar_source": self._calendar.source,
            "coverage": {
                "indices": any(item["close"] is not None for item in indices),
                "snapshot": bool(snapshot),
                "limit_pool": limit is not None,
                "sectors": bool(self._market.sectors(day, "industry")),
            },
            "indices": indices,
            "turnover": turnover,
            "breadth": breadth,
            "sentiment": sentiment,
            "limit": limit,
            "sectors": self._sectors(day),
            "rankings": self._rankings(snapshot),
            "watchlist": self._watchlist_rows(day),
            "news": self._day_news(day),
        }
        review["trend"] = self._trend(day, review)
        review["summary"] = self._narrator.review_summary(review)
        return review

    def _indices(self, day: date) -> List[Dict[str, Any]]:
        result = []
        for spec in self._settings.indices:
            bars = self._market.index_bars(spec.symbol, end_day=day, limit=60)
            item: Dict[str, Any] = {"symbol": spec.symbol, "name": spec.name, "close": None, "pct_change": None,
                                    "change": None, "amount": None, "spark": [], "return5": None, "above_ma20": None}
            if bars and bars[-1]["day"] == day.isoformat():
                last, closes = bars[-1], [b["close"] for b in bars]
                ma20 = sma(closes, 20)
                item.update({
                    "close": _round(last["close"]),
                    "pct_change": _round(last["pct_change"]),
                    "change": _round(last["close"] - last["pre_close"]) if last.get("pre_close") else None,
                    "amount": last.get("amount"),
                    "high": last.get("high"), "low": last.get("low"), "open": last.get("open"),
                    "spark": [_round(v) for v in closes[-30:]],
                    "return5": _round(pct_return(closes, 5)),
                    "above_ma20": (last["close"] >= ma20) if ma20 is not None else None,
                })
            result.append(item)
        return result

    @staticmethod
    def _breadth(snapshot: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        changes = [row["pct_change"] for row in snapshot if row["pct_change"] is not None]
        if not changes:
            return None
        counts = [0] * len(DISTRIBUTION)
        for pct in changes:
            counts[_bucket_index(pct)] += 1
        up = sum(1 for pct in changes if pct > 0)
        down = sum(1 for pct in changes if pct < 0)
        return {
            "total": len(changes),
            "up": up,
            "down": down,
            "flat": len(changes) - up - down,
            "up_ratio": round(up / float(up + down), 4) if up + down else 0.5,
            "median_pct": round(statistics.median(changes), 3),
            "mean_pct": round(statistics.mean(changes), 3),
            "up5": sum(1 for pct in changes if pct >= 5),
            "down5": sum(1 for pct in changes if pct <= -5),
            "distribution": [{"label": label, "count": count} for (label, _, _), count in zip(DISTRIBUTION, counts)],
        }

    @staticmethod
    def _approx_limits(snapshot: Sequence[Dict[str, Any]]) -> List[int]:
        ups = downs = 0
        for row in snapshot:
            if not row.get("pre_close"):
                continue
            up_price, down_price = limit_prices(row["pre_close"], limit_ratio(row["symbol"], row["name"]))
            if row["close"] >= up_price - 0.001:
                ups += 1
            elif row["close"] <= down_price + 0.001:
                downs += 1
        return [ups, downs]

    def _limit(self, day: date, previous_day: date, snapshot: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not self._market.has_limit_pool(day, "up"):
            return None
        source = self._market.get_meta("limit_pool_source:{}".format(day.isoformat())) or "provider"
        ups = self._market.limit_pool(day, "up")
        downs = self._market.limit_pool(day, "down")
        broken = self._market.limit_pool(day, "broken")

        def brief(row: Dict[str, Any]) -> Dict[str, Any]:
            return {key: row[key] for key in ("symbol", "name", "boards", "industry", "first_time", "last_time",
                                              "open_count", "seal_amount", "amount", "pct_change", "price",
                                              "turnover_rate", "stat")}

        ladder: "OrderedDict[int, List[Dict[str, Any]]]" = OrderedDict()
        for row in ups:  # 已按连板数降序、封板时间升序
            ladder.setdefault(row["boards"], []).append(brief(row))

        industries: Dict[str, List[str]] = {}
        for row in ups:
            industries.setdefault(row["industry"] or "其他", []).append(row["name"])
        hot = sorted(industries.items(), key=lambda kv: len(kv[1]), reverse=True)

        prev_perf = None
        if self._market.has_limit_pool(previous_day, "up") and snapshot:
            today = {row["symbol"]: row["pct_change"] for row in snapshot if row["pct_change"] is not None}
            today_up = {row["symbol"] for row in ups}
            prev_rows = self._market.limit_pool(previous_day, "up")
            perf = [today[row["symbol"]] for row in prev_rows if row["symbol"] in today]
            if perf:
                prev_perf = {
                    "count": len(prev_rows),
                    "avg_pct": round(statistics.mean(perf), 2),
                    "up_ratio": round(sum(1 for p in perf if p > 0) / float(len(perf)), 3),
                    "continued": sum(1 for row in prev_rows if row["symbol"] in today_up),
                }
        total_touch = len(ups) + len(broken)
        return {
            "source": source,  # provider：涨停池接口；derived：按收盘快照推算（缺少封板时间、行业等）
            "up_count": len(ups),
            "down_count": len(downs),
            "broken_count": len(broken),
            "seal_rate": round(len(ups) / float(total_touch), 3) if total_touch else None,
            "max_boards": max((row["boards"] for row in ups), default=0),
            "ladder": [{"boards": boards, "stocks": stocks} for boards, stocks in ladder.items()],
            "industries": [{"name": name, "count": len(names), "stocks": names[:8]} for name, names in hot[:10]],
            "down": [brief(row) for row in downs[:30]],
            "broken": [brief(row) for row in broken[:30]],
            "prev_performance": prev_perf,
        }

    def _turnover(self, day: date, snapshot: Sequence[Dict[str, Any]], indices: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        amount, label = None, "全市场"
        if snapshot:
            amount = sum(row["amount"] or 0.0 for row in snapshot) or None
        if amount is None:
            parts = [item["amount"] for item in indices
                     if item["symbol"] in ("000001.SH", "399001.SZ") and item.get("amount")]
            if len(parts) == 2:
                amount, label = sum(parts), "沪深两市"
        previous = None
        earlier = self._reviews.recent(day - timedelta(days=1), limit=1)
        if earlier and earlier[-1].get("turnover", {}).get("label") == label:
            previous = earlier[-1]["turnover"].get("amount")
        change = (amount / previous - 1.0) * 100.0 if amount and previous else None
        return {"amount": amount, "label": label, "previous_amount": previous, "change_pct": _round(change)}

    def _sectors(self, day: date) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        for kind, top_n in (("industry", 10), ("concept", 10)):
            rows = self._market.sectors(day, kind)
            if not rows:
                result[kind] = None
                continue
            result[kind] = {"count": len(rows), "top": rows[:top_n], "bottom": rows[-top_n:][::-1],
                            "up": sum(1 for r in rows if r["pct_change"] > 0),
                            "down": sum(1 for r in rows if r["pct_change"] < 0)}
        return result

    @staticmethod
    def _rankings(snapshot: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        rows = [row for row in snapshot if row["pct_change"] is not None]
        if not rows:
            return None

        def brief(row: Dict[str, Any]) -> Dict[str, Any]:
            return {"symbol": row["symbol"], "name": row["name"], "close": row["close"],
                    "pct_change": _round(row["pct_change"]), "amount": row["amount"],
                    "turnover_rate": row.get("turnover_rate")}

        by_pct = sorted(rows, key=lambda r: r["pct_change"], reverse=True)
        by_amount = sorted(rows, key=lambda r: r["amount"] or 0.0, reverse=True)
        return {
            "gainers": [brief(r) for r in by_pct[:RANK_SIZE]],
            "losers": [brief(r) for r in by_pct[-RANK_SIZE:][::-1]],
            "amount": [brief(r) for r in by_amount[:RANK_SIZE]],
        }

    def _watchlist_rows(self, day: date) -> List[Dict[str, Any]]:
        result = []
        for item in self._watchlist.all():
            row = self._market.snapshot_row(item["symbol"], day)
            if row is None:  # 没有全市场快照时退回自选股自己的前复权日线
                bars = self._market.stock_bars(item["symbol"], QFQ, end_day=day, limit=1)
                row = bars[-1] if bars and bars[-1]["day"] == day.isoformat() else None
            entry = {"symbol": item["symbol"], "name": item["name"], "note": item["note"],
                     "close": None, "pct_change": None, "amount": None, "turnover_rate": None}
            if row is not None:
                entry.update({"close": row["close"], "pct_change": _round(row["pct_change"]),
                              "amount": row["amount"], "turnover_rate": row.get("turnover_rate")})
            result.append(entry)
        return result

    def _day_news(self, day: date) -> List[Dict[str, Any]]:
        start = datetime.combine(day, time(0, 0), tzinfo=SHANGHAI_TZ)
        return self._news.highlights(start, start + timedelta(days=1), limit=8)

    def _trend(self, day: date, current: Dict[str, Any]) -> List[Dict[str, Any]]:
        """最近 30 个有复盘的交易日的关键指标，用于画趋势。"""

        def point(review: Dict[str, Any]) -> Dict[str, Any]:
            breadth, limit = review.get("breadth") or {}, review.get("limit") or {}
            return {
                "day": review["day"],
                "sentiment": (review.get("sentiment") or {}).get("score"),
                "amount": (review.get("turnover") or {}).get("amount"),
                "up": breadth.get("up"), "down": breadth.get("down"),
                "limit_up": limit.get("up_count", breadth.get("limit_up")),
                "limit_down": limit.get("down_count", breadth.get("limit_down")),
                "max_boards": limit.get("max_boards"),
            }

        history = [point(r) for r in self._reviews.recent(day - timedelta(days=1), limit=29)]
        return history + [point(current)]
