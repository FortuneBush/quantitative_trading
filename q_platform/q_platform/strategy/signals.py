"""多因子合成打分：把几个因子在每个调仓日的截面上合成一个分数，分数越高越想买。

两种权重：

* ``fixed``：按给定方向（+1 越大越好，-1 越小越好）等权合成。方向如果是看全样本结果定的，
  就含有"事后知道哪个方向有效"的信息，样本外结论要打折扣；
* ``ic``：每个调仓日只用**已经兑现**的历史 IC（t+1 开盘买入、持有 horizon 天后卖出，卖出日不晚于当天）
  的滚动均值做权重，方向也由历史 IC 决定。历史不足 ``min_history`` 期时当天不出信号。

截面处理：先在股池内做百分位排名（降低极端值影响），居中到 [-0.5, 0.5]；
可选先对对数市值回归取残差（市值中性），避免合成分数只是在押小盘股。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.factors.evaluate import forward_returns, standardize
from q_platform.factors.library import FACTORS, MarketData, log_float_mv

MIN_WEIGHT_COVERAGE = 0.8        # 一只股票有值的因子权重不到这个比例就不打分，避免只凭个别因子上榜


@dataclass
class Composite:
    score: np.ndarray                         # 日期 × 股票，只有调仓日有值
    weights: pd.DataFrame                     # 调仓日 × 因子：当天用的权重（已含方向）
    notes: List[str]


def centered_rank(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """mask 内的有限值做截面百分位排名，居中到 [-0.5, 0.5]；其余为 NaN。"""

    out = np.full(values.shape, np.nan)
    ok = mask & np.isfinite(values)
    n = int(ok.sum())
    if n == 0:
        return out
    ranks = pd.Series(values[ok]).rank(method="average").to_numpy()
    out[ok] = ranks / (n + 1) - 0.5
    return out


def excluded(screen: np.ndarray, mask: np.ndarray, fraction: float) -> np.ndarray:
    """mask 内 screen 有值的股票里，分数最低的 fraction（向下取整）为 True。没有分数的不排除。"""

    out = np.zeros(screen.shape, dtype=bool)
    cols = np.where(mask & np.isfinite(screen))[0]
    k = int(len(cols) * fraction)
    if k:
        out[cols[np.argsort(screen[cols], kind="stable")[:k]]] = True
    return out


def _rank_ic(x: np.ndarray, y: np.ndarray) -> float:
    ok = np.isfinite(x) & np.isfinite(y)
    if ok.sum() < 30:
        return np.nan
    a = pd.Series(x[ok]).rank().to_numpy()
    b = pd.Series(y[ok]).rank().to_numpy()
    if a.std() == 0 or b.std() == 0:
        return np.nan
    return float(np.corrcoef(a, b)[0, 1])


def composite(m: MarketData, factors: Sequence[Tuple[str, int]], pool: np.ndarray, rows: Sequence[int], *,
              weighting: str = "fixed", horizon: int = 5, neutralize_size: bool = False,
              ic_window: int = 52, min_history: int = 26) -> Composite:
    """在调仓日 rows 上合成分数。pool：日期 × 股票的布尔矩阵（当天股池）。"""

    if weighting not in ("fixed", "ic"):
        raise ValueError("weighting 只能是 fixed 或 ic")
    names = [name for name, _ in factors]
    unknown = [n for n in names if n not in FACTORS]
    if unknown:
        raise ValueError("未知因子: {}".format(unknown))
    directions = np.array([float(np.sign(d)) or 1.0 for _, d in factors])
    size = log_float_mv(m) if neutralize_size else None
    values = {n: FACTORS[n].compute(m) for n in names}

    # 每个调仓日、每个因子的截面打分（排名居中）
    ranked: Dict[str, Dict[int, np.ndarray]] = {n: {} for n in names}
    for r in rows:
        for n in names:
            x = values[n][r].astype("float64")
            if size is not None:
                x = standardize(np.where(pool[r], x, np.nan), size[r])
            ranked[n][r] = centered_rank(x, pool[r])

    score = np.full(m.present.shape, np.nan)
    weight_rows = []
    notes: List[str] = []
    if weighting == "fixed":
        w = directions / len(names)
        for r in rows:
            score[r] = _combine([ranked[n][r] for n in names], w)
            weight_rows.append(w)
    else:
        fwd, buyable = forward_returns(m, horizon)
        ics = np.full((len(rows), len(names)), np.nan)
        for i, r in enumerate(rows):
            target = np.where(pool[r] & buyable[r], fwd[r], np.nan)
            for j, n in enumerate(names):
                ics[i, j] = _rank_ic(ranked[n][r], target)
        realized_at = np.array([r + 1 + horizon for r in rows])     # 这一天开盘卖出后，该期 IC 才算已知
        skipped = 0
        for i, r in enumerate(rows):
            known = np.where(realized_at <= r)[0][-ic_window:]
            history = ics[known]
            counts = np.isfinite(history).sum(axis=0)
            if len(known) == 0 or counts.min() < min_history:
                weight_rows.append(np.full(len(names), np.nan))
                skipped += 1
                continue
            w = np.nanmean(history, axis=0)
            total = np.abs(w).sum()
            w = w / total if total > 0 else w
            weight_rows.append(w)
            score[r] = _combine([ranked[n][r] for n in names], w)
        if skipped:
            notes.append("滚动 IC 权重需要至少 {} 期已兑现的历史 IC，前 {} 个调仓日没有信号（不交易）".format(
                min_history, skipped))
    weights = pd.DataFrame(weight_rows, index=[m.dates[r] for r in rows], columns=names)
    return Composite(score, weights, notes)


def _combine(parts: List[np.ndarray], weights: np.ndarray) -> np.ndarray:
    """加权求和；个别因子缺失时用其余因子按权重重新归一，缺得太多（见 MIN_WEIGHT_COVERAGE）则不打分。"""

    stack = np.vstack(parts)
    have = np.isfinite(stack)
    w = np.abs(weights)[:, None] * have
    total = w.sum(axis=0)
    signed = np.nansum(np.where(have, stack * weights[:, None], 0.0), axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        full = np.abs(weights).sum()
        out = np.where((total > 0) & (total >= MIN_WEIGHT_COVERAGE * full - 1e-12), signed / total * full, np.nan)
    return out
