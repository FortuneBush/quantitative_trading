"""绩效指标。输入都是完整交易日序列的日收益（空仓日记 0，不删除），否则夏普会虚高。"""

from __future__ import annotations

import math
from statistics import NormalDist
from typing import Dict, Optional

import numpy as np
import pandas as pd

DAYS_PER_YEAR = 244
BLOCK = 5                            # 显著性按 5 个交易日一块算，减轻相邻日子相关的影响


def performance(returns: pd.Series) -> Dict[str, float]:
    r = returns.dropna()
    if len(r) < 2:
        return {}
    nav = (1.0 + r).cumprod()
    years = len(r) / DAYS_PER_YEAR
    total = float(nav.iloc[-1] - 1.0)
    annual = float(nav.iloc[-1] ** (1.0 / years) - 1.0) if nav.iloc[-1] > 0 else -1.0
    vol = float(r.std() * math.sqrt(DAYS_PER_YEAR))
    drawdown = nav / nav.cummax() - 1.0
    max_dd = float(drawdown.min())
    return {
        "total_return": total,
        "annual_return": annual,
        "annual_vol": vol,
        "sharpe": float(r.mean() / r.std() * math.sqrt(DAYS_PER_YEAR)) if r.std() > 0 else float("nan"),
        "max_drawdown": max_dd,
        "calmar": annual / abs(max_dd) if max_dd < 0 else float("nan"),
        "win_rate": float((r > 0).sum() / max(1, (r != 0).sum())),
        "days": int(len(r)),
    }


def relative(returns: pd.Series, benchmark: pd.Series) -> Dict[str, float]:
    """相对基准：主动收益 = 策略日收益 - 基准日收益（算术差），信息比率按主动收益年化，t 值见 active_t。"""

    idx = returns.dropna().index.intersection(benchmark.dropna().index)
    if len(idx) < 30:
        return {}
    active = returns.loc[idx] - benchmark.loc[idx]
    te = float(active.std() * math.sqrt(DAYS_PER_YEAR))
    nav_s = float((1.0 + returns.loc[idx]).prod())
    nav_b = float((1.0 + benchmark.loc[idx]).prod())
    years = len(idx) / DAYS_PER_YEAR
    return {
        "active_annual": float(active.mean() * DAYS_PER_YEAR),
        "tracking_error": te,
        "info_ratio": float(active.mean() * DAYS_PER_YEAR / te) if te > 0 else float("nan"),
        "excess_annual": float((nav_s / nav_b) ** (1.0 / years) - 1.0) if nav_b > 0 else float("nan"),
        "t_stat": active_t(active),
    }


def active_t(active: pd.Series, block: int = BLOCK) -> float:
    """主动收益均值的 t 值：每 block 个交易日的主动收益加总成一块，对这些块做单样本检验。少于 10 块不算。"""

    values = active.to_numpy(dtype=float)
    n = len(values) // block
    if n < 10:
        return float("nan")
    sums = values[:n * block].reshape(n, block).sum(axis=1)
    sd = float(sums.std(ddof=1))
    return float(sums.mean() / sd * math.sqrt(n)) if sd > 0 else float("nan")


def critical_t(trials: int, alpha: float = 0.05) -> float:
    """试过 trials 个方案时，单个方案的 t 值要多高，才能保证"全都没本事却有一个混过去"的概率不超过 alpha。

    单侧检验，Šidák 修正。方案之间高度相关时偏保守。
    """

    return NormalDist().inv_cdf((1.0 - alpha) ** (1.0 / max(1, trials)))


def yearly(returns: pd.Series, benchmarks: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """逐年收益：策略、各基准，以及相对第一个基准的超额（两者年收益之差）。"""

    frame = pd.DataFrame({"strategy": returns})
    if benchmarks is not None:
        frame = frame.join(benchmarks, how="left")
    years = pd.Index([d[:4] for d in frame.index], name="year")
    out = frame.groupby(years).apply(lambda g: (1.0 + g.fillna(0.0)).prod() - 1.0)
    if benchmarks is not None and len(benchmarks.columns):
        out["excess"] = out["strategy"] - out[benchmarks.columns[0]]
    return out


def max_drawdown_period(returns: pd.Series) -> Dict[str, str]:
    nav = (1.0 + returns.fillna(0.0)).cumprod()
    drawdown = nav / nav.cummax() - 1.0
    if drawdown.min() >= 0:
        return {}
    trough = drawdown.idxmin()
    peak = nav.loc[:trough].idxmax()
    after = nav.loc[trough:]
    recovered = after[after >= nav.loc[peak]]
    return {"peak": str(peak), "trough": str(trough), "recovered": str(recovered.index[0]) if len(recovered) else "未修复"}


def turnover(daily: pd.DataFrame) -> float:
    """年化单边换手：买入金额 / 平均净值 / 年数。"""

    years = len(daily) / DAYS_PER_YEAR
    avg_nav = float(daily["nav"].mean())
    return float(daily["bought"].sum() / avg_nav / years) if avg_nav > 0 and years > 0 else float("nan")


def cost_drag(daily: pd.DataFrame) -> float:
    years = len(daily) / DAYS_PER_YEAR
    avg_nav = float(daily["nav"].mean())
    return float(daily["cost"].sum() / avg_nav / years) if avg_nav > 0 and years > 0 else float("nan")


def nan_to_none(stats: Dict[str, float]) -> Dict[str, Optional[float]]:
    return {k: (None if isinstance(v, float) and not np.isfinite(v) else v) for k, v in stats.items()}
