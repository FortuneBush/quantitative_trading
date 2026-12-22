"""因子库：量价因子，以及质量、估值、分红因子。

约定：
* 所有因子都是"日期 × 股票"的矩阵，第 t 行只用第 t 行及以前的数据（t 日收盘后可算出）；
* t 日没有成交（停牌、未上市、已退市）的格子为 NaN；
* 价格一律用后复权价（不复权价 × 复权因子），所以分红送股不会制造假的涨跌；
* 回看窗口里有成交的天数不足 80% 时记为 NaN，避免长期停牌后复牌的股票得到失真的数值。

因子值按"字面意思"定义（例如 mom_20 就是过去 20 日涨幅），不预设方向：
评估时 IC 为正说明"值越大、后续收益越高"（动量），为负说明相反（反转）。

质量、估值、分红因子用当天已经披露的最新财报（可用日严格早于当天）和已经除息的分红。财报数值是来源的最新修订版，
被更正过的公司等于提前知道了更正结果，筛选时要另做检验（见 selection.py）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

from q_platform.universe.pool import Panel

MIN_FRACTION = 0.8
PANEL_FIELDS = ("open", "close", "adj_factor", "ret", "turnover", "amount", "total_mv", "float_mv", "up_limit")


class MarketData:
    """因子计算用的基础矩阵（由 PoolData.panel 加载，字段见 PANEL_FIELDS）。"""

    def __init__(self, panel: Panel) -> None:
        missing = set(PANEL_FIELDS) - set(panel.values)
        if missing:
            raise ValueError("panel 缺少字段: {}".format(sorted(missing)))
        self.panel = panel
        self.dates = panel.dates
        self.symbols = panel.symbols
        self.present = panel.present
        # 全部用 float32 存放：全市场十几年的宽表每个约 50~100 MB，精度对因子排序足够。
        v = panel.values
        f32 = np.float32
        self.close_adj = (v["close"] * v["adj_factor"]).astype(f32)
        self.open_adj = (v["open"] * v["adj_factor"]).astype(f32)
        # 回看用：停牌日沿用停牌前最后一个收盘价
        self.price = pd.DataFrame(self.close_adj).ffill().to_numpy(dtype=f32)
        self.ret = np.where(self.present, v["ret"], np.nan).astype(f32)
        self.turnover = np.where(self.present, v["turnover"], np.nan).astype(f32)
        self.amount = np.where(self.present, v["amount"], np.nan).astype(f32)
        self.total_mv = v["total_mv"].astype(f32)
        self.float_mv = v["float_mv"].astype(f32)
        self.open = v["open"].astype(f32)
        self.up_limit = v["up_limit"].astype(f32)
        self.extra = {k: x for k, x in v.items() if k not in PANEL_FIELDS}      # 个别因子才用的字段，见 Factor.fields
        self._traded: Dict[int, np.ndarray] = {}

    def field(self, name: str) -> np.ndarray:
        if name not in self.extra:
            raise ValueError("panel 缺少字段 {}：加载时用 fields_for(因子名)".format(name))
        return self.extra[name]

    def traded(self, window: int) -> np.ndarray:
        """截至每一行，最近 window 个交易日里有成交的天数是否达到 80%。"""

        if window not in self._traded:
            count = pd.DataFrame(self.present.astype("float64")).rolling(window, min_periods=1).sum().to_numpy()
            self._traded[window] = count >= MIN_FRACTION * window
        return self._traded[window]

    def valid(self, matrix: np.ndarray, window: int) -> np.ndarray:
        return np.where(self.present & self.traded(window), matrix, np.nan)

    def rolling(self, matrix: np.ndarray, window: int, how: str) -> np.ndarray:
        frame = pd.DataFrame(matrix).rolling(window, min_periods=max(1, int(np.ceil(MIN_FRACTION * window))))
        return getattr(frame, how)().to_numpy(dtype=np.float32)

    def lag(self, matrix: np.ndarray, rows: int) -> np.ndarray:
        out = np.full(matrix.shape, np.nan, dtype=matrix.dtype)
        if rows < len(matrix):
            out[rows:] = matrix[:-rows]
        return out


@dataclass(frozen=True)
class Factor:
    name: str
    label: str
    family: str
    lookback: int                         # 需要的历史交易日数
    func: Callable[[MarketData], np.ndarray]
    note: str = ""
    fields: Tuple[str, ...] = ()          # PANEL_FIELDS 之外还需要的字段

    def compute(self, m: MarketData) -> np.ndarray:
        with np.errstate(divide="ignore", invalid="ignore"):
            values = self.func(m)
        values = np.where(np.isfinite(values), values, np.nan)
        return np.where(m.present, values, np.nan).astype(np.float32)


def _momentum(n: int, skip: int = 0) -> Callable[[MarketData], np.ndarray]:
    def compute(m: MarketData) -> np.ndarray:
        return m.valid(m.lag(m.price, skip) / m.lag(m.price, n) - 1.0 if skip else m.price / m.lag(m.price, n) - 1.0, n)
    return compute


def _ma_dev(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.price / m.rolling(m.price, n, "mean") - 1.0, n)


def _ma_trend(short: int, long: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(m.price, short, "mean") / m.rolling(m.price, long, "mean") - 1.0, long)


def _high(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.price / m.rolling(m.price, n, "max") - 1.0, n)


def _volatility(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(m.ret, n, "std"), n)


def _risk_adjusted_momentum(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid((m.price / m.lag(m.price, n) - 1.0) / (m.rolling(m.ret, n, "std") * np.sqrt(n)), n)


def _max_return(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(m.ret, n, "max"), n)


def _turnover(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(m.turnover, n, "mean"), n)


def _turnover_ratio(short: int, long: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(m.turnover, short, "mean") / m.rolling(m.turnover, long, "mean"), long)


def _amihud(n: int) -> Callable[[MarketData], np.ndarray]:
    return lambda m: m.valid(m.rolling(np.abs(m.ret) / m.amount * 1e8, n, "mean"), n)


def _size(m: MarketData) -> np.ndarray:
    return np.log(np.where(m.total_mv > 0, m.total_mv, np.nan))


def log_float_mv(m: MarketData) -> np.ndarray:
    """对数流通市值，市值中性化统一用它。

    不用总市值：退市股的总市值是按季度股本估算的，还有 9 只没有，"缺市值就排除"等于提前知道谁会退市。北交所股票没有流通市值。
    """

    return np.log(np.where(m.float_mv > 0, m.float_mv, np.nan))


def _positive(x: np.ndarray) -> np.ndarray:
    return np.where(x > 0, x, np.nan)


def _roe(m: MarketData) -> np.ndarray:
    return m.field("fin_net_profit_attr_ttm") / _positive(m.field("fin_equity_attr"))


def _cash_quality(m: MarketData) -> np.ndarray:
    return (m.field("fin_operating_cf_ttm") - m.field("fin_net_profit_ttm")) / _positive(m.field("fin_total_assets"))


def _earnings_yield(m: MarketData) -> np.ndarray:
    return m.field("fin_net_profit_attr_ttm") / _positive(m.total_mv)


def _book_to_price(m: MarketData) -> np.ndarray:
    return _positive(m.field("fin_equity_attr")) / _positive(m.total_mv)


def _dividend_yield(m: MarketData) -> np.ndarray:
    """过去 12 个月已除息的现金 ÷ 现价。用除息前一天的复权因子折算，中途送转过的也可比；没分过红的是 0，不是缺失。"""

    factor = pd.DataFrame(m.panel.values["adj_factor"]).ffill().to_numpy(dtype=np.float32)
    paid = m.rolling(m.field("div_cash") * m.lag(factor, 1), YEAR, "sum") / m.price
    return np.where(paid < 1e-5, 0.0, paid)                               # 滚动求和的浮点误差，不能让没分红的股票排出名次


YEAR = 244

FACTORS: Dict[str, Factor] = {f.name: f for f in [
    Factor("mom_5", "5日涨幅", "动量/反转", 5, _momentum(5), "短期：A 股通常是反转（涨多了回落）"),
    Factor("mom_20", "20日涨幅", "动量/反转", 20, _momentum(20)),
    Factor("mom_60", "60日涨幅", "动量/反转", 60, _momentum(60)),
    Factor("mom_120", "120日涨幅", "动量/反转", 120, _momentum(120)),
    Factor("mom_250_20", "12-1 动量", "动量/反转", 250, _momentum(250, 20), "过去一年涨幅，剔除最近 20 日"),
    Factor("radj_mom_60", "风险调整动量", "动量/反转", 60, _risk_adjusted_momentum(60), "60日涨幅 ÷ 同期波动"),
    Factor("ma_dev_20", "偏离20日均线", "趋势", 20, _ma_dev(20)),
    Factor("ma_dev_60", "偏离60日均线", "趋势", 60, _ma_dev(60)),
    Factor("ma_trend_20_60", "20/60日均线差", "趋势", 60, _ma_trend(20, 60)),
    Factor("high_250", "距一年高点", "趋势", 250, _high(250), "0 表示正处在一年新高"),
    Factor("vol_20", "20日波动率", "波动", 20, _volatility(20)),
    Factor("max_ret_20", "20日最大单日涨幅", "波动", 20, _max_return(20), "彩票型股票"),
    Factor("turn_20", "20日均换手率", "流动性", 20, _turnover(20)),
    Factor("turn_ratio_5_60", "换手率异动", "流动性", 60, _turnover_ratio(5, 60), "近 5 日换手 ÷ 近 60 日换手"),
    Factor("amihud_20", "非流动性", "流动性", 20, _amihud(20), "每亿元成交引起的价格变化"),
    Factor("size", "总市值（对数）", "规模", 1, _size, "退市股按季度股本估算；选股用 float_size"),
    Factor("float_size", "流通市值（对数）", "规模", 1, log_float_mv, "包含退市股；北交所没有"),
    Factor("roe_ttm", "净资产收益率", "质量", 1, _roe, "滚动四季归母净利润 ÷ 归母净资产", ("fin_net_profit_attr_ttm", "fin_equity_attr")),
    Factor("cash_quality", "利润含金量", "质量", 1, _cash_quality, "（经营现金流 − 净利润）÷ 总资产，滚动四季",
           ("fin_operating_cf_ttm", "fin_net_profit_ttm", "fin_total_assets")),
    Factor("ep_ttm", "盈利收益率", "估值", 1, _earnings_yield, "滚动四季归母净利润 ÷ 总市值，即市盈率倒数", ("fin_net_profit_attr_ttm",)),
    Factor("bp", "账面市值比", "估值", 1, _book_to_price, "归母净资产 ÷ 总市值，即市净率倒数", ("fin_equity_attr",)),
    Factor("div_yield_12m", "股息率", "分红", YEAR, _dividend_yield, "过去 12 个月已除息的现金（税前）÷ 现价", ("div_cash",)),
]}


def fields_for(names: Iterable[str], *extra: str) -> List[str]:
    """计算这些因子要从 PoolData.panel 加载哪些字段。"""

    return list(dict.fromkeys(PANEL_FIELDS + extra + tuple(f for n in names for f in FACTORS[n].fields)))


def resolve(names: Optional[List[str]] = None) -> List[Factor]:
    if not names:
        return list(FACTORS.values())
    unknown = [n for n in names if n not in FACTORS]
    if unknown:
        raise ValueError("未知因子: {}；可用：{}".format(", ".join(unknown), ", ".join(FACTORS)))
    return [FACTORS[n] for n in names]
