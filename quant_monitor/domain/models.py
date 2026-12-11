"""不可变领域模型。

约定：
- 证券代码使用 ``600519.SH`` 规范形式；
- 日线以交易日 ``date`` 为键，新闻等时点数据使用带时区的上海时间；
- 缺失数据用 ``None`` 表示，**不要用 0 掩盖停牌或缺数**；
- 成交量单位为股，成交额单位为元，涨跌幅/换手率单位为百分数（1.23 表示 1.23%）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Optional, Tuple

from quant_monitor.domain.symbols import ensure_market_time, normalize_symbol


def _positive(value: float, name: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("{} must be a positive finite number".format(name))
    return number


def _optional(value: Optional[float], name: str, *, non_negative: bool = False) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    if non_negative and number < 0:
        raise ValueError("{} cannot be negative".format(name))
    return number


class LimitKind(str, Enum):
    UP = "up"  # 涨停
    DOWN = "down"  # 跌停
    BROKEN = "broken"  # 炸板（曾涨停后打开）


class SectorKind(str, Enum):
    INDUSTRY = "industry"
    CONCEPT = "concept"


@dataclass(frozen=True)
class DailyBar:
    """一只股票或指数在一个交易日的行情。"""

    symbol: str
    day: date
    close: float
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    pre_close: Optional[float] = None
    volume: Optional[float] = None
    amount: Optional[float] = None
    pct_change: Optional[float] = None
    turnover_rate: Optional[float] = None
    name: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        object.__setattr__(self, "close", _positive(self.close, "close"))
        for key in ("open", "high", "low", "pre_close"):
            value = _optional(getattr(self, key), key)
            # 数据源偶尔用 0 表示“没有”，统一成 None。
            object.__setattr__(self, key, value if value and value > 0 else None)
        for key in ("volume", "amount", "turnover_rate"):
            object.__setattr__(self, key, _optional(getattr(self, key), key, non_negative=True))
        pct = _optional(self.pct_change, "pct_change")
        if pct is None and self.pre_close:
            pct = (self.close / self.pre_close - 1.0) * 100.0
        object.__setattr__(self, "pct_change", pct)


@dataclass(frozen=True)
class MarketSnapshot:
    """收盘后一次全市场快照。"""

    day: date
    bars: Tuple[DailyBar, ...]
    source: str
    suspended: int = 0


@dataclass(frozen=True)
class LimitStock:
    """涨停 / 跌停 / 炸板池中的一只股票。"""

    day: date
    kind: LimitKind
    symbol: str
    name: str
    pct_change: Optional[float] = None
    price: Optional[float] = None
    amount: Optional[float] = None
    boards: int = 1  # 连板数（跌停池为连续跌停天数）
    first_time: Optional[str] = None  # 首次封板 HH:MM:SS
    last_time: Optional[str] = None
    open_count: Optional[int] = None  # 炸板 / 开板次数
    seal_amount: Optional[float] = None  # 封单资金
    industry: Optional[str] = None
    turnover_rate: Optional[float] = None
    float_cap: Optional[float] = None
    stat: Optional[str] = None  # 如 "5/3" 表示 5 天 3 板

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbol", normalize_symbol(self.symbol))
        object.__setattr__(self, "kind", LimitKind(self.kind))
        object.__setattr__(self, "boards", max(1, int(self.boards or 1)))


@dataclass(frozen=True)
class SectorQuote:
    """行业或概念板块的当日表现。"""

    day: date
    kind: SectorKind
    name: str
    pct_change: float
    amount: Optional[float] = None
    net_inflow: Optional[float] = None
    up_count: Optional[int] = None
    down_count: Optional[int] = None
    leader_name: Optional[str] = None
    leader_pct: Optional[float] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", SectorKind(self.kind))
        object.__setattr__(self, "pct_change", float(self.pct_change))


@dataclass(frozen=True)
class NewsItem:
    """一条原始资讯；标签、情绪等加工结果由 NewsService 生成。"""

    source: str
    published_at: datetime
    title: str
    content: str = ""
    url: Optional[str] = None
    symbols: Tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "published_at", ensure_market_time(self.published_at))
        title = " ".join(str(self.title or "").split())
        content = " ".join(str(self.content or "").split())
        if not title and not content:
            raise ValueError("news item needs a title or content")
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "content", content)
        object.__setattr__(
            self, "symbols", tuple(normalize_symbol(item) for item in self.symbols)
        )
