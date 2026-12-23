"""仓位规则：算出每个调仓日的仓位系数（0~1）。只用调仓日当天收盘及以前的数据。

输入是等权全 A 指数（factors.timing.market_index）或满仓版的逐日净值；输出 {调仓日行号: 仓位系数}。
数据不够算的日子按满仓处理。
"""

from __future__ import annotations

import math
from typing import Dict, Sequence

import numpy as np
import pandas as pd

from q_platform.strategy.library import DrawdownStop, TimingRule, VolTarget

MIN_VOL_HISTORY = 250            # 波动率的历史中位数至少要有这么多天，否则不降仓位


def trend_exposure(index: pd.Series, rows: Sequence[int], rule: TimingRule) -> Dict[int, float]:
    ma = index.rolling(rule.window, min_periods=rule.window).mean().to_numpy()
    level = index.to_numpy()
    return {r: (1.0 if not np.isfinite(ma[r]) else rule.above if level[r] > ma[r] else rule.below) for r in rows}


def vol_exposure(index: pd.Series, rows: Sequence[int], rule: VolTarget) -> Dict[int, float]:
    vol = index.pct_change().rolling(rule.window, min_periods=rule.window).std()
    usual = vol.rolling(rule.history, min_periods=MIN_VOL_HISTORY).median().to_numpy()
    vol = vol.to_numpy()
    out = {}
    for r in rows:
        if not (np.isfinite(vol[r]) and np.isfinite(usual[r]) and vol[r] > 0):
            out[r] = 1.0
            continue
        steps = math.floor(min(1.0, usual[r] / vol[r]) / rule.step + 0.5)
        out[r] = round(max(1, steps) * rule.step, 10)
    return out


def stop_exposure(nav: pd.Series, dates: Sequence[str], rows: Sequence[int], rule: DrawdownStop) -> Dict[int, float]:
    """nav：满仓版的逐日收盘净值（按日期索引）。调仓日还没有净值（回测开始之前）时满仓。"""

    at = {d: i for i, d in enumerate(nav.index)}
    values = nav.to_numpy(dtype="float64")
    out = {}
    for r in rows:
        i = at.get(dates[r])
        if i is None:
            out[r] = 1.0
            continue
        peak = values[max(0, i - rule.window + 1): i + 1].max()
        out[r] = rule.reduced if values[i] <= peak * (1.0 - rule.trigger) else 1.0
    return out
