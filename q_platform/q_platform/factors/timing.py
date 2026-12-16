"""择时：由全市场个股构造市场指数和市场状态信号，只用当天及以前的数据。

原始库里没有指数行情，所以用全部有成交股票的等权日收益合成一条"等权全 A"指数——
它比沪深 300 更能代表小资金常买的中小盘股票。
"""

from __future__ import annotations

from typing import Dict

import numpy as np
import pandas as pd

from q_platform.factors.library import MarketData


def market_index(m: MarketData) -> pd.Series:
    """等权全 A 指数（起点为 1）。当天的值是当天收盘后可知的。"""

    daily = np.nanmean(np.where(np.isfinite(m.ret), np.clip(m.ret, -0.5, 1.0), np.nan), axis=1)
    daily = np.nan_to_num(daily, nan=0.0)
    return pd.Series(np.cumprod(1.0 + daily), index=m.dates, name="ew_index")


def signals(m: MarketData) -> pd.DataFrame:
    """每个交易日的市场状态（全部只用当天及以前的数据）：

    trend:   等权指数在 60 日均线之上为 1，否则为 0；
    breadth: 收盘价在自身 20 日均线之上的股票占比；
    limit_up: 当天收盘涨停的股票数（情绪）。
    """

    index = market_index(m)
    ma60 = index.rolling(60, min_periods=60).mean()
    ma20_each = m.rolling(m.price, 20, "mean")
    above = np.where(m.present & np.isfinite(ma20_each), m.price > ma20_each, np.nan)
    counted = np.isfinite(above).sum(axis=1)
    breadth = np.where(counted > 0, np.nansum(above, axis=1) / np.maximum(counted, 1), np.nan)
    raw_close = m.panel.values["close"].astype("float64")
    with np.errstate(invalid="ignore"):
        at_limit = m.present & np.isfinite(m.up_limit) & (raw_close >= m.up_limit - 0.0051)
    return pd.DataFrame({
        "ew_index": index.to_numpy(),
        "trend": np.where(ma60.notna(), (index > ma60).astype(float), np.nan),
        "breadth": breadth,
        "limit_up": at_limit.sum(axis=1),
    }, index=m.dates)


def evaluate_timing(state: pd.Series, index: pd.Series, horizon: int, dates) -> Dict[str, Dict[str, float]]:
    """信号在 t 日收盘的取值 vs 之后 horizon 个交易日的等权指数收益。"""

    forward = index.shift(-horizon) / index - 1.0
    frame = pd.DataFrame({"state": state, "forward": forward}).loc[list(dates)].dropna()
    result = {}
    for value, group in frame.groupby("state"):
        result[str(value)] = {"periods": int(len(group)), "mean": float(group["forward"].mean()),
                              "win_rate": float((group["forward"] > 0).mean())}
    return result
