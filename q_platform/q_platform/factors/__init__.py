"""因子与信号：量价因子库、择时信号、单因子评估（IC / 分组收益）。"""

from q_platform.factors.evaluate import forward_returns, report, run, standardize
from q_platform.factors.library import FACTORS, Factor, MarketData

__all__ = ["FACTORS", "Factor", "MarketData", "forward_returns", "report", "run", "standardize"]
