"""数据源契约。

所有厂商字段、单位换算、重试和降级都留在适配器内部；适配器只向外返回领域模型。
方法是同步阻塞的——采集任务整体运行在后台线程里，不需要 async。

新增数据源的步骤见 docs/architecture.md「扩展指南」。
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import date
from typing import List, Sequence

from quant_monitor.config import IndexSpec
from quant_monitor.domain import (
    DailyBar,
    LimitKind,
    LimitStock,
    MarketSnapshot,
    NewsItem,
    SectorKind,
    SectorQuote,
)


class ProviderError(RuntimeError):
    """数据源暂时不可用或返回了无法使用的数据（可恢复）。"""


_HOST = re.compile(r"host='([^']+)'")


def brief_error(exc: BaseException, limit: int = 160) -> str:
    """把异常压缩成给人看的一行字：网络错误只保留主机名，去掉带参数的完整 URL。"""

    text = str(exc)
    host = _HOST.search(text)
    if host:
        return "无法连接 {}（{}）".format(host.group(1), type(exc).__name__)
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text or type(exc).__name__


class DataProvider(ABC):
    """行情与资讯数据源。

    带 ``day`` 参数的“实时类”接口（指数现价、全市场快照、板块）只能取到最近一个
    交易日的数据，``day`` 由调用方根据交易日历确定，适配器用它给数据打日期。
    """

    name: str = "provider"

    @abstractmethod
    def trading_days(self) -> List[date]:
        """交易所交易日列表（升序，应覆盖到未来若干天）。"""

    @abstractmethod
    def index_quotes(self, indices: Sequence[IndexSpec], day: date) -> List[DailyBar]:
        """各指数在最近一个交易日的行情。"""

    @abstractmethod
    def index_history(self, symbol: str, count: int) -> List[DailyBar]:
        """指数最近 ``count`` 根日线（升序）。"""

    @abstractmethod
    def market_snapshot(self, day: date) -> MarketSnapshot:
        """全市场个股收盘快照（未复权）。停牌股不应出现在结果里。"""

    @abstractmethod
    def limit_pool(self, day: date, kind: LimitKind) -> List[LimitStock]:
        """指定交易日的涨停 / 跌停 / 炸板池。"""

    @abstractmethod
    def sectors(self, day: date, kind: SectorKind) -> List[SectorQuote]:
        """行业或概念板块当日表现。"""

    @abstractmethod
    def stock_history(self, symbol: str, count: int) -> List[DailyBar]:
        """个股最近 ``count`` 根前复权日线（升序）。"""

    @abstractmethod
    def flash_news(self) -> List[NewsItem]:
        """最新财经快讯（多个来源合并，单个来源失败不应影响其他来源）。"""

    @abstractmethod
    def stock_news(self, symbol: str) -> List[NewsItem]:
        """个股相关新闻。"""

    def close(self) -> None:  # pragma: no cover - 默认无资源需要释放
        return None
