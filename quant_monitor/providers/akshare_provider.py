"""AKShare 适配器（免费公开接口，无需 API Key）。

AKShare 抓取的是东方财富、新浪、同花顺、财联社等公开页面，稳定性因网络而异。
因此每类数据都配置了多个来源并按顺序降级；失败的来源会冷却一段时间再重试。

本文件是唯一允许出现 AKShare 中文列名的地方。数据仅供个人研究，使用者需自行
遵守各来源的使用条款。
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, TypeVar

from quant_monitor.config import IndexSpec
from quant_monitor.domain import (
    SHANGHAI_TZ,
    DailyBar,
    LimitKind,
    LimitStock,
    MarketSnapshot,
    NewsItem,
    SectorKind,
    SectorQuote,
    normalize_symbol,
    parse_day,
)
from quant_monitor.providers.base import DataProvider, ProviderError

logger = logging.getLogger(__name__)
T = TypeVar("T")

_COOLDOWN_SECONDS = 30 * 60


# ---- 小工具 ---------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    """把 DataFrame 单元格转成 float；空值、NaN、'-' 都返回 None。"""

    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip().replace(",", "").replace("%", "")
        if text in ("", "-", "--", "None", "nan"):
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int(value: Any) -> Optional[int]:
    number = _num(value)
    return int(number) if number is not None else None


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value).strip()
    return text if text and text.lower() not in ("nan", "none", "nat") else None


def _name(value: Any) -> Optional[str]:
    """证券简称：全角转半角并去掉空白（新浪会返回“万  科Ａ”这种写法）。"""

    text = _text(value)
    if text is None:
        return None
    return "".join(unicodedata.normalize("NFKC", text).split())


def _records(frame: Any) -> List[Dict[str, Any]]:
    if frame is None or getattr(frame, "empty", True):
        return []
    return frame.to_dict("records")


def _clock(value: Any) -> Optional[str]:
    """``92500`` / ``'092500'`` -> ``'09:25:00'``。"""

    text = _text(value)
    if text is None:
        return None
    digits = re.sub(r"\D", "", text.split(".")[0]).zfill(6)[-6:]
    return "{}:{}:{}".format(digits[:2], digits[2:4], digits[4:])


def _when(value: Any, clock: Any = None) -> Optional[datetime]:
    """解析各来源五花八门的发布时间，统一成带时区的上海时间。"""

    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
        if clock is not None and hasattr(clock, "hour"):
            moment = moment.replace(hour=clock.hour, minute=clock.minute, second=clock.second)
        elif clock is not None:
            parts = [int(p) for p in re.findall(r"\d+", str(clock))[:3]]
            if len(parts) >= 2:
                moment = moment.replace(hour=parts[0], minute=parts[1], second=parts[2] if len(parts) > 2 else 0)
    else:
        text = _text(value)
        if text is None:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("/", "-").replace("T", " ")[:19])
        except ValueError:
            return None
    if getattr(moment, "tzinfo", None) is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    return moment.astimezone(SHANGHAI_TZ)


def _prefixed(symbol: str) -> str:
    """``600519.SH`` -> ``sh600519``（新浪 / 腾讯的代码格式）。"""

    return symbol[-2:].lower() + symbol[:6]


def _volume_in_shares(volume: Optional[float], amount: Optional[float]) -> Optional[float]:
    """指数现价接口的成交量单位不统一（手或股），用成交均价把它统一成股。

    A 股的成交均价在几元到几十元之间；如果“成交额 / 成交量”明显偏大，说明
    成交量单位是手。
    """

    if not volume or not amount:
        return volume
    return volume * 100.0 if amount / volume > 150 else volume


def run_with_timeout(func: Callable[[], T], seconds: float, label: str) -> T:
    """在守护线程里执行阻塞调用，超时后放弃（AKShare 的部分请求没有超时设置）。"""

    box: Dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = func()
        except BaseException as exc:  # noqa: BLE001 - 原样带回主线程
            box["error"] = exc

    worker = threading.Thread(target=target, name="akshare-{}".format(label), daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise ProviderError("{} 超过 {:.0f} 秒未返回".format(label, seconds))
    if "error" in box:
        raise box["error"]
    return box["value"]


class AkShareProvider(DataProvider):
    name = "akshare"

    def __init__(
        self,
        module: Any = None,
        *,
        timeout: float = 60.0,
        snapshot_timeout: float = 300.0,
        pause: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._module = module
        self._timeout = timeout
        self._snapshot_timeout = snapshot_timeout
        self._pause = pause
        self._clock = clock
        self._cooldown: Dict[str, float] = {}
        self._lock = threading.Lock()

    # ---- 基础设施 ---------------------------------------------------------
    @property
    def ak(self) -> Any:
        if self._module is None:
            os.environ.setdefault("TQDM_DISABLE", "1")  # 关掉 AKShare 的进度条输出
            try:
                import akshare  # 延迟导入：mock 模式和测试不需要它
            except ImportError as exc:  # pragma: no cover - 取决于安装环境
                raise ProviderError("未安装 akshare，请先 pip install -r requirements.txt") from exc
            self._module = akshare
        return self._module

    def _call(self, name: str, *args: Any, timeout: Optional[float] = None, retries: int = 0, **kwargs: Any) -> Any:
        """调用一个 AKShare 接口。``retries`` 用于没有备用来源的接口，应对网络瞬断。"""

        func = getattr(self.ak, name, None)
        if func is None:
            raise ProviderError("当前 akshare 版本没有接口 {}".format(name))
        attempt = 0
        while True:
            try:
                return run_with_timeout(lambda: func(*args, **kwargs), timeout or self._timeout, name)
            except Exception:  # noqa: BLE001
                if attempt >= retries:
                    raise
                attempt += 1
                time.sleep(1.0 * attempt if self._pause else 0)

    def _first(self, kind: str, sources: Sequence[Tuple[str, Callable[[], T]]]) -> T:
        """按顺序尝试多个来源，返回第一个成功的结果。"""

        now = self._clock()
        with self._lock:
            ready = [s for s in sources if self._cooldown.get(kind + ":" + s[0], 0.0) <= now]
        errors: List[str] = []
        for label, loader in ready or list(sources):
            try:
                result = loader()
            except Exception as exc:  # noqa: BLE001 - 任何失败都降级到下一个来源
                message = "{}: {}".format(type(exc).__name__, str(exc)[:120])
                errors.append("{}（{}）".format(label, message))
                logger.warning("akshare %s 来源 %s 失败: %s", kind, label, message)
                with self._lock:
                    self._cooldown[kind + ":" + label] = self._clock() + _COOLDOWN_SECONDS
                continue
            with self._lock:
                self._cooldown.pop(kind + ":" + label, None)
            return result
        raise ProviderError("{} 的所有来源都失败: {}".format(kind, "; ".join(errors)))

    # ---- 交易日历 ---------------------------------------------------------
    def trading_days(self) -> List[date]:
        rows = _records(self._call("tool_trade_date_hist_sina", retries=2))
        days = sorted({parse_day(row["trade_date"]) for row in rows if row.get("trade_date") is not None})
        if len(days) < 200:
            raise ProviderError("交易日历数据不完整")
        return days

    # ---- 指数 -------------------------------------------------------------
    def index_quotes(self, indices: Sequence[IndexSpec], day: date) -> List[DailyBar]:
        return self._first(
            "index_quotes",
            [
                ("sina", lambda: self._index_quotes_sina(indices, day)),
                ("eastmoney", lambda: self._index_quotes_em(indices, day)),
            ],
        )

    def _index_bar(self, spec: IndexSpec, day: date, row: Dict[str, Any]) -> Optional[DailyBar]:
        close = _num(row.get("最新价"))
        if not close or close <= 0:
            return None
        amount = _num(row.get("成交额"))
        return DailyBar(
            symbol=spec.symbol, day=day, name=spec.name, close=close,
            open=_num(row.get("今开")), high=_num(row.get("最高")), low=_num(row.get("最低")),
            pre_close=_num(row.get("昨收")), pct_change=_num(row.get("涨跌幅")),
            volume=_volume_in_shares(_num(row.get("成交量")), amount), amount=amount,
        )

    def _index_quotes_sina(self, indices: Sequence[IndexSpec], day: date) -> List[DailyBar]:
        rows = {str(r.get("代码")).lower(): r for r in _records(self._call("stock_zh_index_spot_sina"))}
        bars = [self._index_bar(spec, day, rows[_prefixed(spec.symbol)])
                for spec in indices if _prefixed(spec.symbol) in rows]
        bars = [bar for bar in bars if bar is not None]
        if not bars:
            raise ProviderError("新浪指数现价为空")
        return bars

    def _index_quotes_em(self, indices: Sequence[IndexSpec], day: date) -> List[DailyBar]:
        rows: Dict[str, Dict[str, Any]] = {}
        for group in ("沪深重要指数", "上证系列指数", "深证系列指数"):
            try:
                for row in _records(self._call("stock_zh_index_spot_em", symbol=group)):
                    rows.setdefault(str(row.get("代码")), row)
            except Exception:  # noqa: BLE001
                if not rows:
                    raise
            if all(spec.symbol[:6] in rows for spec in indices):
                break
        bars = [self._index_bar(spec, day, rows[spec.symbol[:6]])
                for spec in indices if spec.symbol[:6] in rows]
        bars = [bar for bar in bars if bar is not None]
        if not bars:
            raise ProviderError("东方财富指数现价为空")
        return bars

    def index_history(self, symbol: str, count: int) -> List[DailyBar]:
        return self._first(
            "index_history",
            [
                ("sina", lambda: self._index_history(symbol, count, "stock_zh_index_daily", "volume", 1.0)),
                ("tencent", lambda: self._index_history(symbol, count, "stock_zh_index_daily_tx", "amount", 100.0)),
            ],
        )

    def _index_history(self, symbol: str, count: int, func: str, volume_key: str, scale: float) -> List[DailyBar]:
        rows = _records(self._call(func, symbol=_prefixed(symbol), timeout=120.0))
        bars: List[DailyBar] = []
        for row in rows[-(count + 1):]:
            close = _num(row.get("close"))
            if not close or close <= 0:
                continue
            volume = _num(row.get(volume_key))
            bars.append(
                DailyBar(
                    symbol=symbol, day=parse_day(row["date"]), close=close, open=_num(row.get("open")),
                    high=_num(row.get("high")), low=_num(row.get("low")),
                    volume=volume * scale if volume is not None else None,
                    pre_close=bars[-1].close if bars else None,
                )
            )
        if not bars:
            raise ProviderError("{} 没有返回指数历史".format(func))
        return bars[-count:]

    # ---- 全市场快照 -------------------------------------------------------
    def market_snapshot(self, day: date) -> MarketSnapshot:
        return self._first(
            "snapshot",
            [
                # 新浪较慢（约 1 分钟）但稳定；东方财富分页抓取容易被限流，放在后面做备用。
                ("sina", lambda: self._snapshot(day, "stock_zh_a_spot", "sina", 1.0)),
                ("eastmoney", lambda: self._snapshot(day, "stock_zh_a_spot_em", "eastmoney", 100.0)),
            ],
        )

    def _snapshot(self, day: date, func: str, source: str, volume_scale: float) -> MarketSnapshot:
        rows = _records(self._call(func, timeout=self._snapshot_timeout))
        bars: List[DailyBar] = []
        suspended = 0
        for row in rows:
            try:
                symbol = normalize_symbol(str(row.get("代码")))
            except ValueError:
                continue
            close = _num(row.get("最新价"))
            volume = _num(row.get("成交量"))
            if not close or close <= 0 or not volume:
                suspended += 1  # 停牌或全天无成交：不生成 K 线，也不用 0 填充
                continue
            bars.append(
                DailyBar(
                    symbol=symbol, day=day, name=_name(row.get("名称")), close=close,
                    open=_num(row.get("今开")), high=_num(row.get("最高")), low=_num(row.get("最低")),
                    pre_close=_num(row.get("昨收")), pct_change=_num(row.get("涨跌幅")),
                    volume=volume * volume_scale, amount=_num(row.get("成交额")),
                    turnover_rate=_num(row.get("换手率")),
                )
            )
        if len(bars) < 1000:
            raise ProviderError("{} 快照只有 {} 只股票，判定为不完整".format(source, len(bars)))
        return MarketSnapshot(day=day, bars=tuple(bars), source=source, suspended=suspended)

    # ---- 涨停池 -----------------------------------------------------------
    _POOLS = {
        LimitKind.UP: ("stock_zt_pool_em", "连板数", "炸板次数", "封板资金"),
        LimitKind.DOWN: ("stock_zt_pool_dtgc_em", "连续跌停", "开板次数", "封单资金"),
        LimitKind.BROKEN: ("stock_zt_pool_zbgc_em", None, "炸板次数", None),
    }

    def limit_pool(self, day: date, kind: LimitKind) -> List[LimitStock]:
        func, boards_key, open_key, seal_key = self._POOLS[LimitKind(kind)]
        rows = _records(self._call(func, date=day.strftime("%Y%m%d"), retries=2))
        stocks: List[LimitStock] = []
        for row in rows:
            try:
                symbol = normalize_symbol(str(row.get("代码")).zfill(6))
            except ValueError:
                continue
            stocks.append(
                LimitStock(
                    day=day, kind=LimitKind(kind), symbol=symbol, name=_name(row.get("名称")) or symbol,
                    pct_change=_num(row.get("涨跌幅")), price=_num(row.get("最新价")),
                    amount=_num(row.get("成交额")),
                    boards=_int(row.get(boards_key)) or 1 if boards_key else 1,
                    first_time=_clock(row.get("首次封板时间")), last_time=_clock(row.get("最后封板时间")),
                    open_count=_int(row.get(open_key)), seal_amount=_num(row.get(seal_key)) if seal_key else None,
                    industry=_text(row.get("所属行业")), turnover_rate=_num(row.get("换手率")),
                    float_cap=_num(row.get("流通市值")), stat=_text(row.get("涨停统计")),
                )
            )
        return stocks

    # ---- 板块 -------------------------------------------------------------
    def sectors(self, day: date, kind: SectorKind) -> List[SectorQuote]:
        kind = SectorKind(kind)
        if kind is SectorKind.INDUSTRY:
            return self._first(
                "sectors_industry",
                [
                    ("ths_summary", lambda: self._sectors_ths_summary(day)),
                    ("ths_flow", lambda: self._sectors_flow(day, kind, "stock_fund_flow_industry")),
                ],
            )
        return self._sectors_flow(day, kind, "stock_fund_flow_concept")

    def _sectors_ths_summary(self, day: date) -> List[SectorQuote]:
        quotes = []
        for row in _records(self._call("stock_board_industry_summary_ths", retries=1)):
            name, pct = _text(row.get("板块")), _num(row.get("涨跌幅"))
            if name is None or pct is None:
                continue
            amount, inflow = _num(row.get("总成交额")), _num(row.get("净流入"))
            quotes.append(
                SectorQuote(
                    day=day, kind=SectorKind.INDUSTRY, name=name, pct_change=pct,
                    amount=amount * 1e8 if amount is not None else None,  # 亿元 -> 元
                    net_inflow=inflow * 1e8 if inflow is not None else None,
                    up_count=_int(row.get("上涨家数")), down_count=_int(row.get("下跌家数")),
                    leader_name=_text(row.get("领涨股")), leader_pct=_num(row.get("领涨股-涨跌幅")),
                )
            )
        if not quotes:
            raise ProviderError("同花顺行业一览为空")
        return quotes

    def _sectors_flow(self, day: date, kind: SectorKind, func: str) -> List[SectorQuote]:
        quotes = []
        for row in _records(self._call(func, symbol="即时", timeout=120.0, retries=1)):
            name, pct = _text(row.get("行业")), _num(row.get("行业-涨跌幅"))
            if name is None or pct is None:
                continue
            inflow = _num(row.get("净额"))
            quotes.append(
                SectorQuote(
                    day=day, kind=kind, name=name, pct_change=pct,
                    net_inflow=inflow * 1e8 if inflow is not None else None,
                    leader_name=_text(row.get("领涨股")), leader_pct=_num(row.get("领涨股-涨跌幅")),
                )
            )
        if not quotes:
            raise ProviderError("{} 返回为空".format(func))
        return quotes

    # ---- 个股历史（前复权） -----------------------------------------------
    def stock_history(self, symbol: str, count: int) -> List[DailyBar]:
        symbol = normalize_symbol(symbol)
        end = datetime.now(tz=SHANGHAI_TZ).date()
        start = end - timedelta(days=int(count * 1.6) + 40)
        span = {"start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d"), "adjust": "qfq"}
        bars = self._first(
            "stock_history",
            [
                ("sina", lambda: self._history_en(symbol, "stock_zh_a_daily", span)),
                ("tencent", lambda: self._history_en(symbol, "stock_zh_a_hist_tx", span)),
                ("eastmoney", lambda: self._history_em(symbol, span)),
            ],
        )
        if self._pause:
            time.sleep(self._pause)  # 连续拉多只股票时放慢一点，避免被来源限流
        return bars[-count:]

    def _history_em(self, symbol: str, span: Dict[str, str]) -> List[DailyBar]:
        rows = _records(self._call("stock_zh_a_hist", symbol=symbol[:6], period="daily", **span))
        bars = self._history_bars(
            symbol, rows,
            {"day": "日期", "open": "开盘", "high": "最高", "low": "最低", "close": "收盘",
             "volume": "成交量", "amount": "成交额", "turnover": "换手率", "pct": "涨跌幅"},
            volume_scale=100.0, turnover_scale=1.0,
        )
        return bars

    def _history_en(self, symbol: str, func: str, span: Dict[str, str]) -> List[DailyBar]:
        rows = _records(self._call(func, symbol=_prefixed(symbol), **span))
        return self._history_bars(
            symbol, rows,
            {"day": "date", "open": "open", "high": "high", "low": "low", "close": "close",
             "volume": "volume", "amount": "amount", "turnover": "turnover", "pct": "pct"},
            volume_scale=1.0, turnover_scale=100.0,  # 换手率是小数，转成百分数
        )

    @staticmethod
    def _history_bars(
        symbol: str, rows: Iterable[Dict[str, Any]], keys: Dict[str, str],
        *, volume_scale: float, turnover_scale: float,
    ) -> List[DailyBar]:
        bars: List[DailyBar] = []
        for row in rows:
            close = _num(row.get(keys["close"]))
            if not close or close <= 0:
                continue
            volume, turnover = _num(row.get(keys["volume"])), _num(row.get(keys["turnover"]))
            bars.append(
                DailyBar(
                    symbol=symbol, day=parse_day(row[keys["day"]]), close=close,
                    open=_num(row.get(keys["open"])), high=_num(row.get(keys["high"])),
                    low=_num(row.get(keys["low"])),
                    volume=volume * volume_scale if volume is not None else None,
                    amount=_num(row.get(keys["amount"])),
                    turnover_rate=turnover * turnover_scale if turnover is not None else None,
                    pct_change=_num(row.get(keys["pct"])),
                    pre_close=bars[-1].close if bars else None,
                )
            )
        if not bars:
            raise ProviderError("{} 没有返回日线".format(symbol))
        bars.sort(key=lambda bar: bar.day)
        return bars

    # ---- 资讯 -------------------------------------------------------------
    def flash_news(self) -> List[NewsItem]:
        loaders: List[Tuple[str, Callable[[], List[NewsItem]]]] = [
            ("财联社", self._news_cls),
            ("新浪财经", self._news_sina),
            ("同花顺", self._news_ths),
            ("东方财富", self._news_em),
        ]
        items: List[NewsItem] = []
        failures = 0
        now = self._clock()
        for label, loader in loaders:
            key = "news:" + label
            if self._cooldown.get(key, 0.0) > now:
                failures += 1
                continue
            try:
                items.extend(loader())
            except Exception as exc:  # noqa: BLE001 - 单个来源失败不影响其他来源
                failures += 1
                self._cooldown[key] = self._clock() + _COOLDOWN_SECONDS
                logger.warning("资讯来源 %s 失败: %s: %s", label, type(exc).__name__, str(exc)[:120])
        if failures == len(loaders):
            self._cooldown = {k: v for k, v in self._cooldown.items() if not k.startswith("news:")}
            raise ProviderError("所有资讯来源都不可用")
        return items

    @staticmethod
    def _item(source: str, when: Optional[datetime], title: Any, content: Any, url: Any = None,
              symbols: Sequence[str] = ()) -> Optional[NewsItem]:
        title_text, content_text = _text(title) or "", _text(content) or ""
        if when is None or not (title_text or content_text):
            return None
        return NewsItem(source=source, published_at=when, title=title_text, content=content_text,
                        url=_text(url), symbols=tuple(symbols))

    def _news_cls(self) -> List[NewsItem]:
        rows = _records(self._call("stock_info_global_cls", symbol="全部", timeout=30.0))
        items = [self._item("财联社", _when(r.get("发布日期"), r.get("发布时间")), r.get("标题"), r.get("内容"))
                 for r in rows]
        return [item for item in items if item]

    def _news_sina(self) -> List[NewsItem]:
        rows = _records(self._call("stock_info_global_sina", timeout=30.0))
        items = [self._item("新浪财经", _when(r.get("时间")), "", r.get("内容")) for r in rows]
        return [item for item in items if item]

    def _news_ths(self) -> List[NewsItem]:
        rows = _records(self._call("stock_info_global_ths", timeout=30.0))
        items = [self._item("同花顺", _when(r.get("发布时间")), r.get("标题"), r.get("内容"), r.get("链接"))
                 for r in rows]
        return [item for item in items if item]

    def _news_em(self) -> List[NewsItem]:
        rows = _records(self._call("stock_info_global_em", timeout=30.0))
        items = [self._item("东方财富", _when(r.get("发布时间")), r.get("标题"), r.get("摘要"), r.get("链接"))
                 for r in rows]
        return [item for item in items if item]

    def stock_news(self, symbol: str) -> List[NewsItem]:
        symbol = normalize_symbol(symbol)
        rows = _records(self._call("stock_news_em", symbol=symbol[:6], timeout=30.0))
        items = [
            self._item(_text(r.get("文章来源")) or "东方财富", _when(r.get("发布时间")), r.get("新闻标题"),
                       r.get("新闻内容"), r.get("新闻链接"), symbols=(symbol,))
            for r in rows
        ]
        if self._pause:
            time.sleep(self._pause)
        return [item for item in items if item]
