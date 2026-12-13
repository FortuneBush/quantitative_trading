"""数据清洗层：原始库（market.db）-> 清洗库（clean.db）。

原始库只存来源给出的事实（不复权行情、后复权因子、估值样本、财报），这一层在它之上
做三件事，且从不修改原始库：

1. 检查：价格自洽、复权因子与价格跳变是否对得上、停牌占位行、全市场缺数据的交易日……
   所有发现都记入 ``dq_issues``。
2. 派生：复权收益率、除权后前收盘价、停牌天数、涨跌停价与一字板、推断的风险警示状态、
   对齐到除权日的流通 / 总股本与市值。
3. 时点化：给每期财报确定"市场首次能看到它的日期"，并把累计值拆成单季值和滚动四季值。

用法见 ``python -m q_platform.clean --help`` 和 loader.CleanData。
"""

from q_platform.clean.adjust import apply_adjustment
from q_platform.clean.fundamentals import asof_fundamentals
from q_platform.clean.loader import CleanData
from q_platform.clean.pipeline import build, report

__all__ = ["CleanData", "apply_adjustment", "asof_fundamentals", "build", "report"]
