"""策略注册表：一个策略 = 股池 + 因子与方向 + 合成方式 + 调仓频率 / 持有期 / 选股数 + 可选择时。

内置策略来自 2015-2026 周频单因子评估的结论（见 README"因子与信号"）：A 股周频上量价动量表现为反转，
偏离均线、短期涨幅、最大单日涨幅、波动、换手越小越好，非流动性越大越好。
注意：``fixed`` 权重的方向是看过全样本结果定的，样本外（报告里的"留出段"）也在那段数据里，结论要打折扣；
``ic`` 权重只用当时已兑现的历史 IC 决定方向和权重，是更诚实的版本。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple, Union

from q_platform.clean import rules
from q_platform.universe.pool import PoolSpec

STEP = {"D": 1, "W": 5, "M": 20}

# 默认股池：沪深主板、创业板、科创板，不含北交所。北交所开户门槛高（50 万资产 + 2 年经验）、
# 没有时点 ST 记录、成交稀少且早期数据异常多；放进来时小市值类策略的收益几乎全部来自北交所，不可信。
# 收盘价低于 2 元的不要：连续 20 个交易日收盘低于 1 元会被强制退市（面值退市），
# 反转、低波类因子偏爱这类股票，而回测对退市股按最后收盘价了结，会低估这个风险。
NO_BJ = (rules.SH_MAIN, rules.SZ_MAIN, rules.CHINEXT, rules.STAR)
DEFAULT_POOL = PoolSpec(min_days_listed=120, boards=NO_BJ, min_price=2.0)


@dataclass(frozen=True)
class TimingRule:
    """择时仓位：等权全 A 指数在 window 日均线之上时用 above，之下时用 below（都在 0~1 之间）。"""

    above: float = 1.0
    below: float = 1.0
    window: int = 60

    @property
    def warmup(self) -> int:
        return self.window + 5

    def describe(self) -> str:
        return "等权全 A 在 {} 日均线上方仓位 {:.0%}、下方 {:.0%}".format(self.window, self.above, self.below)


@dataclass(frozen=True)
class VolTarget:
    """波动率目标：等权全 A 近 window 日的波动高于它过去 history 日的中位数时，仓位 = 中位数 ÷ 当前波动。

    按 step 一档四舍五入，最低一档；波动低于平常水平时也不加杠杆。
    """

    window: int = 20
    history: int = 750
    step: float = 0.2

    @property
    def warmup(self) -> int:
        return self.window + self.history + 5

    def describe(self) -> str:
        return "等权全 A 近 {} 日波动高于过去 {} 日的中位数时，仓位 = 中位数 ÷ 当前波动（{:.0%} 一档）".format(self.window, self.history, self.step)


@dataclass(frozen=True)
class DrawdownStop:
    """回撤止损：满仓版净值比过去 window 日的最高点低 trigger 以上时，仓位降到 reduced；回到线内就恢复。"""

    trigger: float = 0.15
    window: int = 250
    reduced: float = 0.5
    warmup = 0

    def describe(self) -> str:
        return "满仓版净值比过去 {} 日的最高点低 {:.0%} 以上时仓位 {:.0%}".format(self.window, self.trigger, self.reduced)


@dataclass(frozen=True)
class Exclusion:
    """排除条件：这些因子按给定方向等权合成（市值中性）后，股池里分数最低的 fraction 不买，已持有的到下一个调仓日卖出。

    算不出分数的股票（没有近期财报、净资产为负等）不因此被排除：缺失不等于差。
    """

    factors: Tuple[Tuple[str, int], ...]
    fraction: float = 0.2

    def __post_init__(self) -> None:
        if not self.factors or not 0.0 < self.fraction < 1.0:
            raise ValueError("排除条件要有因子，比例在 0 和 1 之间")

    def describe(self) -> str:
        from q_platform.factors.library import FACTORS

        return "{}等权合成（市值中性）后，股池里最差的 {:.0%} 不买、已持有的卖出".format(
            "、".join(FACTORS[n].label for n, _ in self.factors), self.fraction)


@dataclass(frozen=True)
class StrategySpec:
    name: str
    label: str
    description: str
    factors: Tuple[Tuple[str, int], ...]
    pool: PoolSpec = DEFAULT_POOL
    weighting: str = "fixed"              # fixed | ic
    neutralize_size: bool = False
    freq: str = "W"                       # D | W | M：出信号的频率
    hold_days: int = 5
    top_n: int = 30
    hold_ratio: Optional[float] = None    # 持仓缓冲：排名仍在股池前这个比例内就不换（只用于单笔在途的策略）
    timing: Optional[Union[TimingRule, VolTarget, DrawdownStop]] = None
    scale_by_count: bool = False          # 降仓位时按比例少持几只（每只金额不变），而不是每只少买一点；小资金凑不成半手时用
    buy_gap_limit: Optional[float] = None
    exclude: Optional[Exclusion] = None   # 排除条件：先把基本面最差的一批挡在外面，再按分数选
    tags: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def factor_names(self) -> List[str]:
        """打分和排除一共要算哪些因子。"""

        return list(dict.fromkeys([n for n, _ in self.factors] + [n for n, _ in (self.exclude.factors if self.exclude else ())]))

    @property
    def tranches(self) -> int:
        """同时在途的笔数：持有期 / 信号间隔，向上取整。每天出信号、持有 2 天 = 2 笔，每笔半仓。"""

        step = STEP[self.freq]
        return max(1, -(-self.hold_days // step))

    def describe(self) -> str:
        from q_platform.factors.library import FACTORS

        factors = "、".join("{}（越{}越好）".format(FACTORS[n].label, "大" if d > 0 else "小") for n, d in self.factors)
        weight = "历史 IC 滚动加权（方向由历史决定）" if self.weighting == "ic" else "按给定方向等权"
        parts = [
            "股池：{}".format(self.pool.describe()),
            "因子：{}，{}{}".format(factors, weight, "，市值中性" if self.neutralize_size else ""),
            "调仓：{}出信号，t+1 开盘买，{}；每次选前 {} 只；同时 {} 笔在途，每笔 {:.0%} 资金".format(
                {"D": "每个交易日", "W": "每周最后一个交易日", "M": "每月最后一个交易日"}[self.freq],
                "持有 {} 个交易日后开盘卖".format(self.hold_days) if self.freq == "D" else "持有到下一个调仓日的次日开盘",
                self.top_n, self.tranches, 1.0 / self.tranches),
        ]
        if self.hold_ratio is not None:
            parts.append("持仓缓冲：手里的股票排名仍在股池前 {:.0%} 就继续持有".format(self.hold_ratio))
        if self.timing:
            parts.append("择时：" + self.timing.describe() + ("，降仓位时按比例少持几只" if self.scale_by_count else ""))
        if self.buy_gap_limit is not None:
            parts.append("开盘涨幅 ≥ {:.0%} 不买".format(self.buy_gap_limit))
        if self.exclude is not None:
            parts.append("排除：" + self.exclude.describe())
        return "；".join(parts)


REVERSAL = (("ma_dev_60", -1), ("max_ret_20", -1), ("mom_20", -1), ("vol_20", -1), ("turn_20", -1))

STRATEGIES: Dict[str, StrategySpec] = {s.name: s for s in [
    StrategySpec(
        "reversal_w", "周频反转组合",
        "五个反转 / 低波 / 低换手因子等权合成，每周买分数最高的 30 只。",
        REVERSAL, tags=("反转", "周频")),
    StrategySpec(
        "reversal_ic_w", "周频反转组合（滚动 IC 加权）",
        "同上，但权重和方向只用当时已兑现的过去 52 周 IC 决定，不借用事后知道的方向。",
        REVERSAL, weighting="ic", tags=("反转", "周频", "样本外诚实")),
    StrategySpec(
        "reversal_neutral_w", "周频反转组合（市值中性）",
        "因子先对对数市值回归取残差再合成，检验反转收益是不是只来自小盘股。",
        REVERSAL, neutralize_size=True, tags=("反转", "周频", "市值中性")),
    StrategySpec(
        "reversal_buffer_w", "周频反转组合（市值中性 + 持仓缓冲）",
        "市值中性的反转分数买前 50 只，排名掉出股池前 30% 才卖。反转的收益主要来自避开最差的两三组，"
        "最好的几组之间差别很小，所以不必每周追着最高分换股。参数只用 2015-2022 研发段选定。",
        REVERSAL, neutralize_size=True, top_n=50, hold_ratio=0.3, tags=("反转", "周频", "市值中性", "低换手")),
    StrategySpec(
        "reversal_small_w", "周频反转组合（10 万本金版）",
        "和 reversal_buffer_w 同一个分数，只买 25 只，排名掉出股池前 50% 才卖。10 万元分到 50 只时每只才 2000 元，"
        "最低 5 元佣金和整手限制太吃亏。持股数和缓冲按 10 万本金、只用 2015-2022 研发段选定。",
        REVERSAL, neutralize_size=True, top_n=25, hold_ratio=0.5, tags=("反转", "周频", "市值中性", "低换手", "小资金")),
    StrategySpec(
        "reversal_timing_w", "周频反转组合 + 均线择时",
        "等权全 A 在 60 日均线之上时半仓、之下时满仓（历史上均线下方下一周收益更高、反转更强）。",
        REVERSAL, timing=TimingRule(above=0.5, below=1.0), tags=("反转", "周频", "择时")),
    StrategySpec(
        "half_roll_d", "日频半仓滚动反转",
        "每天收盘选短期跌得多、近期没有暴涨的 10 只，次日开盘用半仓买入、持有 2 天；两笔交替，始终约满仓。",
        (("mom_5", -1), ("max_ret_20", -1), ("ma_dev_20", -1)),
        freq="D", hold_days=2, top_n=10, buy_gap_limit=0.07, tags=("反转", "日频", "半仓滚动")),
    StrategySpec(
        "small_illiquid_w", "周频小市值 + 非流动性",
        "流通市值越小、Amihud 非流动性越大越好；换手最低的一类，最低佣金和整手的影响要看清楚。",
        (("float_size", -1), ("amihud_20", 1)), tags=("规模", "流动性", "周频")),
    StrategySpec(
        "trend_w", "周频趋势跟随（对照）",
        "均线多头、接近一年高点、中期涨幅大的股票。单因子评估里这些方向是负的，用来对照。",
        (("ma_trend_20_60", 1), ("high_250", 1), ("mom_120", 1)), tags=("趋势", "周频", "对照")),
]}


def get(name: str) -> StrategySpec:
    if name not in STRATEGIES:
        raise KeyError("未知策略 {}，可选：{}".format(name, "、".join(STRATEGIES)))
    return STRATEGIES[name]


def names() -> List[str]:
    return list(STRATEGIES)

# 内置策略之外、也看过 2023 年以后结果的参数变体。以后每多看一个就在这里登记，显著性门槛按总数修正（runner.trial_count）。
# 只在 2015-2022 研发段上比较过的参数不算。
EXTRA_TRIALS: Tuple[str, ...] = (
    "reversal_w 持 100 只", "reversal_w 持 300 只", "reversal_small_w 持 20 只", "reversal_small_w 持 30 只",
)
