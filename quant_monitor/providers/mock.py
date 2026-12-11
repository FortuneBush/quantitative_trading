"""确定性的离线模拟数据源：用于测试、演示和离线开发，不访问网络。

同一个 ``seed`` 下任何日期的数据都可重复生成。数据是随机游走，没有任何真实含义。
"""

from __future__ import annotations

import random
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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
    limit_ratio,
    normalize_symbol,
    now_market,
)
from quant_monitor.providers.base import DataProvider, ProviderError

_EPOCH = date(2025, 1, 1)
_HORIZON_DAYS = 365 * 8

_INDUSTRIES = [
    "银行", "证券", "保险", "半导体", "消费电子", "软件开发", "通信设备", "汽车整车",
    "电池", "光伏设备", "白酒", "医药生物", "房地产", "钢铁", "煤炭", "电力",
]
_CONCEPTS = ["人工智能", "机器人", "新能源车", "国产替代", "低空经济", "高股息", "数据要素", "创新药"]
_PREFIX = "华中东恒瑞天金海新国安长宏永盛万"
_MIDDLE = "科泰源达信创锐丰联通合晟维远"
_SUFFIX = {
    "银行": "银行", "证券": "证券", "保险": "保险", "半导体": "微电子", "消费电子": "电子",
    "软件开发": "软件", "通信设备": "通信", "汽车整车": "汽车", "电池": "能源", "光伏设备": "光能",
    "白酒": "酒业", "医药生物": "医药", "房地产": "置业", "钢铁": "钢铁", "煤炭": "矿业", "电力": "电力",
}
_INDEX_BASE = {
    "000001.SH": (3200.0, 0.9), "399001.SZ": (10400.0, 1.1), "399006.SZ": (2100.0, 1.35),
    "000300.SH": (3900.0, 0.95), "000688.SH": (980.0, 1.45), "000852.SH": (6100.0, 1.25),
}
_NEWS_TEMPLATES: List[Tuple[str, str]] = [
    ("央行开展逆回购操作，净投放{n}亿元", "央行公告称，为保持银行体系流动性合理充裕，今日开展{n}亿元逆回购操作。"),
    ("{stock}：拟回购不超过{n}亿元公司股份", "{stock}公告，拟以集中竞价方式回购股份，回购金额不超过{n}亿元，用于股权激励。"),
    ("{stock}股东拟减持不超过{p}%股份", "{stock}公告，持股5%以上股东计划减持公司股份不超过{p}%。"),
    ("{industry}板块午后走强，{stock}涨停", "{industry}板块午后持续拉升，{stock}封板涨停，板块内多股跟涨。"),
    ("证监会：进一步提高上市公司质量", "证监会表示，将持续完善资本市场基础制度，推动上市公司提升投资价值。"),
    ("{stock}：前三季度净利润同比增长{p}0%", "{stock}披露业绩预告，预计净利润同比大幅增长，主要受益于产品量价齐升。"),
    ("美联储官员：降息步伐取决于通胀数据", "美联储官员表示，未来利率路径仍取决于通胀与就业数据，市场对降息的预期有所升温。"),
    ("{industry}行业协会倡议抵制低价竞争", "{industry}行业协会发布倡议书，呼吁企业加强自律，共同维护公平竞争的市场秩序。"),
    ("{stock}收到监管问询函", "{stock}公告，公司收到交易所问询函，要求就业绩下滑、商誉减值等事项作出说明。"),
    ("国务院常务会议：研究促进消费的政策措施", "国务院常务会议指出，要加大力度提振消费，扩大国内需求，稳定市场预期。"),
]


class _Stock:
    __slots__ = ("symbol", "name", "industry", "concept", "base", "ratio")

    def __init__(self, symbol: str, name: str, industry: str, concept: str, base: float) -> None:
        self.symbol, self.name, self.industry, self.concept, self.base = symbol, name, industry, concept, base
        self.ratio = limit_ratio(symbol, name)


class MockProvider(DataProvider):
    name = "mock"

    def __init__(self, seed: int = 20260101, clock: Callable[[], datetime] = now_market,
                 per_industry: int = 20) -> None:
        self._seed = seed
        self._clock = clock
        self._days = [
            _EPOCH + timedelta(days=offset)
            for offset in range(_HORIZON_DAYS)
            if (_EPOCH + timedelta(days=offset)).weekday() < 5
        ]
        self._index = {day: i for i, day in enumerate(self._days)}
        self._stocks = self._build_universe(per_industry)
        self._by_symbol = {stock.symbol: stock for stock in self._stocks}
        self._market = self._factor("market", 0.0002, 0.009)
        self._industry = {name: self._factor("ind:" + name, 0.0, 0.008) for name in _INDUSTRIES}
        self._series: Dict[str, Dict[str, Any]] = {}
        self._index_cache: Dict[str, List[DailyBar]] = {}

    # ---- 生成器 -----------------------------------------------------------
    def _rng(self, key: str) -> random.Random:
        return random.Random("{}:{}".format(self._seed, key))

    def _factor(self, key: str, drift: float, sigma: float) -> List[float]:
        rng = self._rng(key)
        return [rng.gauss(drift, sigma) for _ in self._days]

    def _build_universe(self, per_industry: int) -> List[_Stock]:
        rng = self._rng("universe")
        stocks, used = [], set()
        prefixes = ["600", "601", "603", "000", "002", "300", "688"]
        for i, industry in enumerate(_INDUSTRIES):
            for j in range(per_industry):
                while True:
                    name = rng.choice(_PREFIX) + rng.choice(_MIDDLE) + _SUFFIX[industry]
                    code = rng.choice(prefixes) + "{:03d}".format(rng.randrange(1, 999))
                    if name not in used and code not in used:
                        used.update((name, code))
                        break
                stocks.append(
                    _Stock(normalize_symbol(code), name, industry, _CONCEPTS[(i * 3 + j) % len(_CONCEPTS)],
                           round(rng.uniform(4, 120), 2))
                )
        return stocks

    def _stock_series(self, stock: _Stock, upto: int) -> List[Tuple[float, float, float, float, float, float]]:
        """截至第 ``upto`` 个交易日的 (open, high, low, close, pre_close, volume)。

        序列按需向后延伸并缓存随机数状态，所以同一天的数据无论何时生成都一样。
        """

        state = self._series.get(stock.symbol)
        if state is None:
            rng = self._rng("stock:" + stock.symbol)
            state = {"rng": rng, "beta": rng.uniform(0.6, 1.5), "shares": rng.uniform(2e8, 3e9),
                     "rows": [], "prev": stock.base}
            self._series[stock.symbol] = state
        rng, beta, shares, rows, prev = state["rng"], state["beta"], state["shares"], state["rows"], state["prev"]
        industry = self._industry[stock.industry]
        for i in range(len(rows), upto + 1):
            ret = beta * self._market[i] + industry[i] + rng.gauss(0, 0.016)
            lottery = rng.random()
            if lottery < 0.018:
                ret = stock.ratio  # 涨停
            elif lottery < 0.024:
                ret = -stock.ratio  # 跌停
            ret = max(-stock.ratio, min(stock.ratio, ret))
            close = round(prev * (1 + ret), 2)
            up_limit, down_limit = round(prev * (1 + stock.ratio), 2), round(prev * (1 - stock.ratio), 2)
            open_ = min(up_limit, max(down_limit, round(prev * (1 + rng.gauss(0, 0.006)), 2)))
            high = min(up_limit, round(max(open_, close) * (1 + abs(rng.gauss(0, 0.008))), 2))
            low = max(down_limit, round(min(open_, close) * (1 - abs(rng.gauss(0, 0.008))), 2))
            if 0.024 <= lottery < 0.03:
                high = up_limit  # 触及涨停后回落：炸板
            volume = shares * rng.uniform(0.004, 0.03) * (1 + 6 * abs(ret))
            rows.append((open_, max(high, open_, close), min(low, open_, close), close, prev, round(volume)))
            prev = max(close, 0.5)
        state["prev"] = prev
        return rows

    def _day_index(self, day: date) -> int:
        if day not in self._index:
            raise ProviderError("{} 不是模拟交易日".format(day))
        return self._index[day]

    def _bar(self, stock: _Stock, i: int) -> DailyBar:
        open_, high, low, close, prev, volume = self._stock_series(stock, i)[i]
        return DailyBar(
            symbol=stock.symbol, day=self._days[i], name=stock.name, close=close, open=open_, high=high,
            low=low, pre_close=prev, volume=volume, amount=round(volume * (open_ + close) / 2),
            turnover_rate=round(volume / 8e6, 2),
        )

    # ---- DataProvider -----------------------------------------------------
    def trading_days(self) -> List[date]:
        return list(self._days)

    def _index_bars(self, symbol: str, name: Optional[str] = None) -> List[DailyBar]:
        if symbol in self._index_cache:
            return self._index_cache[symbol]
        base, beta = _INDEX_BASE.get(symbol, (1000.0, 1.0))
        rng = self._rng("index:" + symbol)
        bars, prev = [], base
        for i, day in enumerate(self._days):
            ret = beta * self._market[i] + rng.gauss(0, 0.002)
            close = round(prev * (1 + ret), 2)
            open_ = round(prev * (1 + rng.gauss(0, 0.002)), 2)
            high = round(max(open_, close) * (1 + abs(rng.gauss(0, 0.003))), 2)
            low = round(min(open_, close) * (1 - abs(rng.gauss(0, 0.003))), 2)
            volume = round(4.2e10 * (1 + 12 * abs(ret)) * rng.uniform(0.85, 1.15))
            bars.append(DailyBar(symbol=symbol, day=day, name=name, close=close, open=open_, high=high, low=low,
                                 pre_close=prev, volume=volume, amount=round(volume * 15.5)))
            prev = close
        self._index_cache[symbol] = bars
        return bars

    def index_quotes(self, indices: Sequence[IndexSpec], day: date) -> List[DailyBar]:
        i = self._day_index(day)
        return [self._index_bars(spec.symbol, spec.name)[i] for spec in indices]

    def index_history(self, symbol: str, count: int) -> List[DailyBar]:
        i = self._day_index(self._last_closed())
        return self._index_bars(symbol)[max(0, i - count + 1): i + 1]

    def _last_closed(self) -> date:
        now = self._clock()
        day = now.date() if now.time() >= dtime(15, 5) else now.date() - timedelta(days=1)
        while day not in self._index:
            day -= timedelta(days=1)
        return day

    def market_snapshot(self, day: date) -> MarketSnapshot:
        i = self._day_index(day)
        return MarketSnapshot(day=day, bars=tuple(self._bar(s, i) for s in self._stocks), source="mock")

    def limit_pool(self, day: date, kind: LimitKind) -> List[LimitStock]:
        i, kind = self._day_index(day), LimitKind(kind)
        result = []
        for stock in self._stocks:
            series = self._stock_series(stock, i)
            open_, high, low, close, prev, volume = series[i]
            up, down = round(prev * (1 + stock.ratio), 2), round(prev * (1 - stock.ratio), 2)
            at_up, at_down = close >= up - 0.001, close <= down + 0.001
            if kind is LimitKind.UP and not at_up:
                continue
            if kind is LimitKind.DOWN and not at_down:
                continue
            if kind is LimitKind.BROKEN and (at_up or high < up - 0.001):
                continue
            boards, j = 1, i - 1
            while kind is not LimitKind.BROKEN and j >= 0:
                p_close, p_prev = series[j][3], series[j][4]
                hit = (p_close >= round(p_prev * (1 + stock.ratio), 2) - 0.001) if kind is LimitKind.UP else (
                    p_close <= round(p_prev * (1 - stock.ratio), 2) + 0.001)
                if not hit:
                    break
                boards, j = boards + 1, j - 1
            rng = self._rng("pool:{}:{}".format(stock.symbol, i))
            minute = rng.randrange(0, 230)
            hour, minute = (9 + (30 + minute) // 60, (30 + minute) % 60) if minute < 120 else (
                13 + (minute - 120) // 60, (minute - 120) % 60)
            clock = "{:02d}:{:02d}:00".format(hour, minute)
            result.append(
                LimitStock(
                    day=day, kind=kind, symbol=stock.symbol, name=stock.name,
                    pct_change=(close / prev - 1) * 100, price=close, amount=round(volume * close),
                    boards=boards, first_time=clock, last_time=clock,
                    open_count=rng.randrange(0, 3) if kind is not LimitKind.BROKEN else rng.randrange(1, 4),
                    seal_amount=round(volume * close * rng.uniform(0.05, 0.4)) if kind is not LimitKind.BROKEN else None,
                    industry=stock.industry, turnover_rate=round(volume / 8e6, 2), float_cap=round(close * 8e8),
                    stat="{}/{}".format(boards, boards),
                )
            )
        return result

    def sectors(self, day: date, kind: SectorKind) -> List[SectorQuote]:
        i, kind = self._day_index(day), SectorKind(kind)
        groups: Dict[str, List[DailyBar]] = {}
        for stock in self._stocks:
            key = stock.industry if kind is SectorKind.INDUSTRY else stock.concept
            groups.setdefault(key, []).append(self._bar(stock, i))
        quotes = []
        for name, bars in groups.items():
            leader = max(bars, key=lambda b: b.pct_change or 0)
            amount = sum(b.amount or 0 for b in bars)
            quotes.append(
                SectorQuote(
                    day=day, kind=kind, name=name,
                    pct_change=round(sum(b.pct_change or 0 for b in bars) / len(bars), 2), amount=amount,
                    net_inflow=round(amount * (sum(b.pct_change or 0 for b in bars) / len(bars)) / 100),
                    up_count=sum(1 for b in bars if (b.pct_change or 0) > 0),
                    down_count=sum(1 for b in bars if (b.pct_change or 0) < 0),
                    leader_name=leader.name, leader_pct=round(leader.pct_change or 0, 2),
                )
            )
        return quotes

    def stock_history(self, symbol: str, count: int) -> List[DailyBar]:
        stock = self._by_symbol.get(normalize_symbol(symbol))
        if stock is None:
            raise ProviderError("模拟数据源没有 {}".format(symbol))
        i = self._day_index(self._last_closed())
        return [self._bar(stock, j) for j in range(max(0, i - count + 1), i + 1)]

    def _news_for(self, day: date, limit_time: datetime) -> List[NewsItem]:
        rng = self._rng("news:{}".format(day.isoformat()))
        items = []
        for k in range(14):
            title, content = _NEWS_TEMPLATES[rng.randrange(len(_NEWS_TEMPLATES))]
            stock = rng.choice(self._stocks)
            values = {"stock": stock.name, "industry": stock.industry, "n": rng.randrange(2, 90), "p": rng.randrange(1, 6)}
            moment = datetime.combine(day, dtime(7 + k, rng.randrange(0, 60)), tzinfo=SHANGHAI_TZ)
            if moment > limit_time:
                continue
            items.append(NewsItem(source="模拟快讯", published_at=moment, title=title.format(**values),
                                  content=content.format(**values)))
        return items

    def flash_news(self) -> List[NewsItem]:
        now = self._clock()
        return self._news_for(now.date() - timedelta(days=1), now) + self._news_for(now.date(), now)

    def stock_news(self, symbol: str) -> List[NewsItem]:
        stock = self._by_symbol.get(normalize_symbol(symbol))
        if stock is None:
            return []
        now = self._clock()
        moment = datetime.combine(now.date(), dtime(8, 30), tzinfo=SHANGHAI_TZ)
        if moment > now:
            moment -= timedelta(days=1)
        return [
            NewsItem(source="模拟公告", published_at=moment, title="{}：发布投资者关系活动记录".format(stock.name),
                     content="{}披露投资者关系活动记录表，就{}行业景气度与公司订单情况回答了提问。".format(
                         stock.name, stock.industry),
                     symbols=(stock.symbol,))
        ]

    # 供演示用：返回几只模拟股票代码作为默认自选。
    def sample_symbols(self, count: int = 8) -> List[str]:
        return [stock.symbol for stock in self._stocks[:: max(1, len(self._stocks) // count)][:count]]
