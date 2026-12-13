"""复权计算。数据库只存不复权价格和后复权因子，复权价在使用时动态计算。

约定：``hfq_factor`` 是后复权累计因子（上市首日或数据起点为基准，只增不减，
除非发生缩股），后复权价 = 不复权价 × hfq_factor。

三种口径怎么选：

* **后复权（hfq）**：某一天的因子只取决于当天及之前发生过的除权事件，所以历史
  任何一天的后复权价都不会因为未来的分红送股而改变。**回测和收益率计算用它。**
* **前复权（qfq）**：把"基准日"的价格保持不变，历史价格按因子向前压缩。
  前复权价 = 不复权价 × hfq_factor / 基准日的 hfq_factor。
  基准日之后每发生一次除权，全部历史前复权价都会变，所以"用今天的前复权价回测
  三年前"等于偷看了这三年的除权信息（比如价格绝对值、是否低于某阈值的判断都会被
  污染）。因此这里的前复权必须显式给出 ``asof``：站在哪一天看。
* **不复权**：只用于和当日涨跌停价、成交额、市值相比较。

收益率（涨跌幅）在两种复权口径下完全相同，不受基准日影响。
"""

from __future__ import annotations

from typing import Iterable, Optional, Sequence

import numpy as np
import pandas as pd

PRICE_COLUMNS = ("open", "high", "low", "close")


def adjusted_returns(close: Sequence[float], factor: Sequence[float]) -> np.ndarray:
    """由不复权收盘价和后复权因子计算逐行简单收益率，首行为 NaN。"""

    adj = np.asarray(close, dtype="float64") * np.asarray(factor, dtype="float64")
    out = np.full(adj.shape, np.nan)
    if len(adj) > 1:
        out[1:] = adj[1:] / adj[:-1] - 1.0
    return out


def ex_right_pre_close(close: Sequence[float], factor: Sequence[float]) -> np.ndarray:
    """除权后的前收盘价（不复权口径）：昨收 × 昨日因子 / 今日因子。

    没有除权事件时等于昨收；除权日等于交易所公布的除权除息参考价（忽略取整）。
    当日涨跌幅和涨跌停价都以它为基准。
    """

    close = np.asarray(close, dtype="float64")
    factor = np.asarray(factor, dtype="float64")
    out = np.full(close.shape, np.nan)
    if len(close) > 1:
        out[1:] = close[:-1] * factor[:-1] / factor[1:]
    return out


def qfq_base(frame: pd.DataFrame, asof: Optional[str] = None, factor_col: str = "hfq_factor") -> pd.Series:
    """每只股票前复权的基准因子：``asof`` 当天或之前最后一个交易日的后复权因子。

    ``asof`` 为空时取传入数据中每只股票的最后一行——注意这等于"站在数据末尾看"，
    只适合画图或看当前价格，不适合回测。
    """

    data = frame if asof is None else frame[frame["trade_date"] <= asof]
    data = data.dropna(subset=[factor_col]).sort_values(["symbol", "trade_date"])
    return data.groupby("symbol", sort=False)[factor_col].last()


def apply_adjustment(
    frame: pd.DataFrame,
    how: str = "hfq",
    *,
    asof: Optional[str] = None,
    factor_col: str = "hfq_factor",
    price_columns: Iterable[str] = PRICE_COLUMNS,
    suffix: Optional[str] = None,
) -> pd.DataFrame:
    """给带有 ``symbol/trade_date/<factor_col>`` 的行情表加上复权价。

    how:
        ``"hfq"`` 后复权；``"qfq"`` 前复权（建议给出 ``asof``）；``"none"`` 原样返回。
    suffix:
        为空时直接覆盖价格列；否则写到 ``<列名><suffix>``（如 ``close_hfq``）。

    因子缺失的行，复权价为 NaN——绝不把缺因子当成"不需要复权"。
    成交量、成交额、换手率不做调整：成交额和换手率本身不受除权影响，
    需要跨除权日比较成交量时请用换手率。
    """

    if how in (None, "none", ""):
        return frame.copy()
    if how not in ("hfq", "qfq"):
        raise ValueError("how 只能是 'hfq'、'qfq' 或 'none'")
    if factor_col not in frame.columns:
        raise ValueError("缺少复权因子列: {}".format(factor_col))
    result = frame.copy()
    multiplier = pd.to_numeric(result[factor_col], errors="coerce").astype("float64")
    if how == "qfq":
        base = qfq_base(result, asof, factor_col)
        multiplier = multiplier / result["symbol"].map(base).astype("float64")
    for column in price_columns:
        if column in result.columns:
            target = column if suffix is None else column + suffix
            result[target] = pd.to_numeric(result[column], errors="coerce") * multiplier
    return result
