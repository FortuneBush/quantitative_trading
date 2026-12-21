"""策略层：多因子合成、择时、分笔滚动回测、绩效评估与最新一期选股。只产出研究结论，不下单。"""

from q_platform.strategy.backtest import BacktestConfig, BacktestResult, run_backtest
from q_platform.strategy.cost import CostModel
from q_platform.strategy.library import STRATEGIES, StrategySpec, TimingRule
from q_platform.strategy.runner import PassRules, latest_picks, run_strategy
from q_platform.strategy.signals import composite

__all__ = ["BacktestConfig", "BacktestResult", "CostModel", "PassRules", "STRATEGIES", "StrategySpec", "TimingRule",
           "composite", "latest_picks", "run_backtest", "run_strategy"]
