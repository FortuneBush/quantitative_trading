"""每日采集编排：按步骤从数据源取数、入库，然后生成复盘和展望。

每一步互相隔离：某一步失败只记录原因，其余步骤照常进行；已入库的数据不会丢。
整个任务是同步代码，由调用方放到后台线程里运行，同一时间只允许一个任务。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from quant_monitor.config import Settings
from quant_monitor.domain import LimitKind, LimitStock, SectorKind
from quant_monitor.domain.symbols import limit_prices, limit_ratio, now_market
from quant_monitor.providers import DataProvider, brief_error
from quant_monitor.services.calendar import TradingCalendar
from quant_monitor.services.forecast import ANALOG_HISTORY_DAYS, ForecastService
from quant_monitor.services.news import NewsService
from quant_monitor.services.review import ReviewService
from quant_monitor.services.stocks import StockService
from quant_monitor.storage import MarketStore, SyncStore

logger = logging.getLogger(__name__)

LIMIT_POOL_BACKFILL_DAYS = 5


class Skip(Exception):
    """这一步不需要执行（不是错误）。"""


class SyncService:
    def __init__(
        self,
        settings: Settings,
        provider: DataProvider,
        market: MarketStore,
        runs: SyncStore,
        calendar: TradingCalendar,
        news: NewsService,
        stocks: StockService,
        review: ReviewService,
        forecast: ForecastService,
        clock: Callable[[], datetime] = now_market,
    ) -> None:
        self._settings = settings
        self._provider = provider
        self._market = market
        self._runs = runs
        self._calendar = calendar
        self._news = news
        self._stocks = stocks
        self._review = review
        self._forecast = forecast
        self._clock = clock
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._state: Dict[str, Any] = {"running": False, "steps": [], "trade_day": None,
                                       "started_at": None, "finished_at": None, "status": "idle"}
        self._steps: List[Tuple[str, str, Callable[[date, bool, bool], str]]] = [
            ("indices", "指数行情", self._step_indices),
            ("snapshot", "全市场快照", self._step_snapshot),
            ("limit_pool", "涨停池", self._step_limit_pool),
            ("sectors", "板块表现", self._step_sectors),
            ("watchlist", "自选股日线", self._step_watchlist),
            ("news", "资讯", self._step_news),
            ("review", "生成复盘", self._step_review),
            ("forecast", "验证与展望", self._step_forecast),
        ]

    # ---- 状态 -------------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        with self._lock:
            snapshot = dict(self._state)
            snapshot["steps"] = [dict(step) for step in self._state["steps"]]
            return snapshot

    def needs_sync(self) -> bool:
        """最近一个已收盘交易日是否还没有完整复盘。"""

        day = self._calendar.latest_closed()
        review = self._review.get(day)
        if review is None:
            return True
        coverage = review.get("coverage", {})
        return not (coverage.get("indices") and coverage.get("snapshot") and coverage.get("limit_pool"))

    def start(self, force: bool = False) -> Dict[str, Any]:
        """在后台线程里启动一次采集；已有任务在跑时直接返回当前状态。"""

        with self._lock:
            if self._state["running"]:
                return dict(self._state)
            self._state.update({"running": True, "status": "running", "steps": [],
                                "started_at": self._clock().isoformat(timespec="seconds"), "finished_at": None})
            self._thread = threading.Thread(target=self._run_guarded, args=(force,), name="daily-sync", daemon=True)
            self._thread.start()
        return self.state()

    def wait(self, timeout: Optional[float] = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _run_guarded(self, force: bool) -> None:
        try:
            self._execute(force)
        except Exception:  # noqa: BLE001 - 后台线程不能把异常抛到虚空里
            logger.exception("采集任务异常终止")
            with self._lock:
                self._state.update({"running": False, "status": "failed",
                                    "finished_at": self._clock().isoformat(timespec="seconds")})

    def run(self, force: bool = False) -> Dict[str, Any]:
        """同步执行一次采集（测试和命令行使用）。"""

        with self._lock:
            if self._state["running"]:
                raise RuntimeError("已有采集任务在运行")
            self._state.update({"running": True, "status": "running", "steps": [],
                                "started_at": self._clock().isoformat(timespec="seconds"), "finished_at": None})
        try:
            self._execute(force)
        except Exception:
            with self._lock:
                self._state.update({"running": False, "status": "failed"})
            raise
        return self.state()

    # ---- 执行 -------------------------------------------------------------
    def _execute(self, force: bool) -> None:
        calendar_step = self._begin("calendar", "交易日历")
        self._finish(calendar_step, lambda: self._step_calendar(force))

        now = self._clock()
        day = self._calendar.latest_closed(now)
        live = not self._calendar.in_session(now)  # 实时类接口此刻返回的是否就是 day 的收盘数据
        with self._lock:
            self._state["trade_day"] = day.isoformat()
            for key, name, _ in self._steps:
                self._state["steps"].append({"key": key, "name": name, "status": "pending", "detail": "", "seconds": None})
        run_id = self._runs.start(day)

        for index, (key, name, func) in enumerate(self._steps, start=1):
            with self._lock:
                step = self._state["steps"][index]
                step["status"] = "running"
            self._finish(step, lambda f=func: f(day, live, force))

        steps = self.state()["steps"]
        failed = [s for s in steps if s["status"] == "failed"]
        status = "ok" if not failed else "failed" if len(failed) >= len(steps) - 1 else "partial"
        self._runs.finish(run_id, status, steps)
        with self._lock:
            self._state.update({"running": False, "status": status,
                                "finished_at": self._clock().isoformat(timespec="seconds")})
        logger.info("采集完成 trade_day=%s status=%s", day, status)

    def _begin(self, key: str, name: str) -> Dict[str, Any]:
        step = {"key": key, "name": name, "status": "running", "detail": "", "seconds": None}
        with self._lock:
            self._state["steps"].append(step)
        return step

    def _finish(self, step: Dict[str, Any], action: Callable[[], str]) -> None:
        started = time.monotonic()
        try:
            detail, status = action(), "ok"
        except Skip as skip:
            detail, status = str(skip), "skipped"
        except Exception as exc:  # noqa: BLE001 - 每一步互相隔离
            detail, status = brief_error(exc, 300), "failed"
            logger.warning("采集步骤 %s 失败: %s", step["key"], detail)
        with self._lock:
            step.update({"status": status, "detail": detail, "seconds": round(time.monotonic() - started, 1)})

    # ---- 各步骤 -----------------------------------------------------------
    def _step_calendar(self, force: bool) -> str:
        days = self._market.calendar_days()
        today = self._clock().date()
        if days and days[-1] >= today + timedelta(days=20) and not force:
            raise Skip("交易日历已覆盖到 {}".format(days[-1]))
        count = self._market.replace_calendar(self._provider.trading_days())
        self._calendar.reload()
        return "已更新 {} 个交易日".format(count)

    def _step_indices(self, day: date, live: bool, force: bool) -> str:
        notes: List[str] = []
        if live:
            try:
                count = self._market.upsert_index_bars(self._provider.index_quotes(self._settings.indices, day))
                notes.append("当日行情 {} 个".format(count))
            except Exception as exc:  # noqa: BLE001 - 历史接口还能补上当日数据
                notes.append("当日行情失败（{}）".format(brief_error(exc, 80)))
        previous = self._calendar.previous(day)
        filled, failed = 0, 0
        for spec in self._settings.indices:
            bars = self._market.index_bars(spec.symbol, end_day=day, limit=3)
            have = {bar["day"] for bar in bars}
            enough = self._market.index_bar_count(spec.symbol) >= 250
            if enough and day.isoformat() in have and previous.isoformat() in have and not force:
                continue
            try:
                history = self._provider.index_history(spec.symbol, ANALOG_HISTORY_DAYS)
                self._market.upsert_index_bars(bar for bar in history if bar.day <= day)
                filled += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                logger.warning("指数 %s 历史补齐失败: %s", spec.symbol, str(exc)[:160])
        if filled:
            notes.append("补齐历史 {} 个".format(filled))
        if failed:
            notes.append("历史失败 {} 个".format(failed))
        missing = [spec.name for spec in self._settings.indices
                   if (self._market.latest_index_day(spec.symbol) or date.min) < day]
        if len(missing) == len(self._settings.indices):
            raise RuntimeError("所有指数都没有 {} 的行情；{}".format(day, "，".join(notes)))
        if missing:
            notes.append("缺少 " + "、".join(missing))
        return "，".join(notes) or "已是最新"

    def _step_snapshot(self, day: date, live: bool, force: bool) -> str:
        existing = self._market.snapshot_count(day)
        if existing >= 200 and not force:
            raise Skip("已采集 {} 只".format(existing))
        if not live:
            raise Skip("盘中不采集全市场快照，收盘后自动采集")
        snapshot = self._provider.market_snapshot(day)
        self._market.save_snapshot(snapshot.bars)
        return "{} 只（来源 {}，停牌/无成交 {} 只）".format(len(snapshot.bars), snapshot.source, snapshot.suspended)

    def _step_limit_pool(self, day: date, live: bool, force: bool) -> str:
        def source_of(target: date) -> Optional[str]:
            if not self._market.has_limit_pool(target):
                return None
            return self._market.get_meta("limit_pool_source:{}".format(target.isoformat())) or "provider"

        # 没采集过的、或只有“快照推算”版本的日期都尝试从数据源获取（由旧到新）。
        days = [d for d in self._calendar.window(day, LIMIT_POOL_BACKFILL_DAYS)
                if force and d == day or source_of(d) != "provider"]
        if not days:
            raise Skip("已采集")
        done: List[str] = []
        for target in days:
            try:
                pools = {kind: self._provider.limit_pool(target, kind) for kind in LimitKind}
                if not pools[LimitKind.UP]:
                    raise RuntimeError("{} 的涨停池为空（数据源可能尚未更新，或已不再提供该日数据）".format(target))
                source = "provider"
            except Exception as exc:  # noqa: BLE001
                if source_of(target) == "derived":
                    continue  # 已有推算版本，这次仍取不到，保持现状
                pools = self._derive_limit_pool(target)
                if pools is None:
                    if target == day:
                        raise
                    continue
                source = "derived"
                logger.warning("涨停池接口失败，%s 改用收盘快照推算: %s", target, str(exc)[:160])
            for kind, stocks in pools.items():
                self._market.replace_limit_pool(target, kind.value, stocks)
            self._market.set_meta("limit_pool_source:{}".format(target.isoformat()), source)
            done.append("{} 涨停 {} / 跌停 {} / 炸板 {}{}".format(
                target.strftime("%m-%d"), len(pools[LimitKind.UP]), len(pools[LimitKind.DOWN]),
                len(pools[LimitKind.BROKEN]), "（接口不可用，按快照推算）" if source == "derived" else ""))
        if not done:
            raise Skip("暂时取不到更完整的数据，沿用已有结果")
        return "；".join(done)

    def _derive_limit_pool(self, day: date) -> Optional[Dict[LimitKind, List[LimitStock]]]:
        """涨停池接口不可用时，用当日收盘快照按涨跌幅限制推算涨停 / 跌停 / 炸板。

        推算结果没有封板时间、封单和行业；新股等无涨跌幅限制的情形不会被计入。
        连板数依据前一交易日已入库的涨停池递推。
        """

        rows = self._market.snapshot_rows(day)
        if not rows:
            return None
        previous = self._calendar.previous(day)
        boards = {kind: {row["symbol"]: row["boards"] for row in self._market.limit_pool(previous, kind.value)}
                  for kind in (LimitKind.UP, LimitKind.DOWN)}
        pools: Dict[LimitKind, List[LimitStock]] = {kind: [] for kind in LimitKind}
        for row in rows:
            if not row.get("pre_close"):
                continue
            up, down = limit_prices(row["pre_close"], limit_ratio(row["symbol"], row["name"]))
            if row["close"] >= up - 0.001:
                kind = LimitKind.UP
            elif row["close"] <= down + 0.001:
                kind = LimitKind.DOWN
            elif row.get("high") and row["high"] >= up - 0.001:
                kind = LimitKind.BROKEN
            else:
                continue
            pools[kind].append(LimitStock(
                day=day, kind=kind, symbol=row["symbol"], name=row["name"], pct_change=row["pct_change"],
                price=row["close"], amount=row["amount"], turnover_rate=row.get("turnover_rate"),
                boards=boards.get(kind, {}).get(row["symbol"], 0) + 1,
            ))
        return pools

    def _step_sectors(self, day: date, live: bool, force: bool) -> str:
        if self._market.sectors(day, "industry") and not force:
            raise Skip("已采集")
        if not live:
            raise Skip("盘中不采集板块数据，收盘后自动采集")
        notes, errors = [], []  # type: List[str], List[str]
        for kind, label in ((SectorKind.INDUSTRY, "行业"), (SectorKind.CONCEPT, "概念")):
            try:
                quotes = self._provider.sectors(day, kind)
                self._market.replace_sectors(day, kind.value, quotes)
                notes.append("{} {} 个".format(label, len(quotes)))
            except Exception as exc:  # noqa: BLE001
                errors.append("{}失败（{}）".format(label, brief_error(exc, 80)))
        if not notes:
            raise RuntimeError("；".join(errors))
        return "，".join(notes + errors)

    def _step_watchlist(self, day: date, live: bool, force: bool) -> str:
        result = self._stocks.refresh_watchlist(force=force)
        if not result["total"]:
            raise Skip("自选为空")
        if result["failed"] and len(result["failed"]) == result["total"]:
            raise RuntimeError("全部 {} 只自选股更新失败".format(result["total"]))
        text = "更新 {} / {} 只".format(result["updated"], result["total"])
        if result["failed"]:
            text += "，失败：" + "、".join(result["failed"])
        return text

    def _step_news(self, day: date, live: bool, force: bool) -> str:
        result = self._news.refresh(include_watchlist=True)
        if result["errors"] and not result["fetched"]:
            raise RuntimeError("；".join(result["errors"]))
        text = "获取 {} 条，新增 {} 条".format(result["fetched"], result["inserted"])
        return text + ("；" + "；".join(result["errors"]) if result["errors"] else "")

    def _step_review(self, day: date, live: bool, force: bool) -> str:
        review = self._review.build_and_save(day)
        missing = [name for key, name in (("indices", "指数"), ("snapshot", "全市场快照"),
                                          ("limit_pool", "涨停池"), ("sectors", "板块"))
                   if not review["coverage"][key]]
        return "{} 复盘已生成".format(day) + ("（缺少：{}）".format("、".join(missing)) if missing else "")

    def _step_forecast(self, day: date, live: bool, force: bool) -> str:
        checked = self._forecast.evaluate()
        made = self._forecast.generate(day)
        if not made["saved"]:
            raise RuntimeError("没有足够的行情数据生成展望")
        return "验证 {} 条历史预测；生成 {} 条面向 {} 的展望".format(
            checked["evaluated"], made["saved"], made["target_day"])
