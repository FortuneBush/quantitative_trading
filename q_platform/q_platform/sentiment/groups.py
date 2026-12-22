"""板块 / 题材热度：把个股行情按分组汇总。分组可以是时点行业（日期 × 股票的代码矩阵），也可以是题材成分名单。

热度分 heat 是四项的截面百分位平均：当天涨幅、5 日涨幅、涨停家数占比、成交额占比的放大倍数（近 5 日 ÷ 近 60 日）。
只用当天及以前的数据。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from q_platform.universe.pool import Panel

HEAT_PARTS = ("ret1", "ret5", "limit_share", "surge")


def industry_matrix(rows, dates: List[str], symbols: List[str], digits: int = 4) -> Tuple[np.ndarray, List[str]]:
    """rows：(symbol, 计入日期, 行业代码)。返回每天每只股票的分组编号（-1 表示当时没有行业）和编号对应的代码。"""

    col = {s: i for i, s in enumerate(symbols)}
    codes = sorted({str(r[2])[:digits] for r in rows if r[0] in col})
    number = {c: i for i, c in enumerate(codes)}
    out = np.full((len(dates), len(symbols)), -1, dtype=np.int32)
    when = np.array(dates)
    for symbol, start, code in sorted(rows, key=lambda r: (r[0], r[1])):
        if symbol in col:
            out[np.searchsorted(when, start):, col[symbol]] = number[str(code)[:digits]]
    return out, codes


def _by_group(values: np.ndarray, mask: np.ndarray, group: np.ndarray, size: int) -> Tuple[np.ndarray, np.ndarray]:
    """逐日按组求和与计数。"""

    total, count = np.zeros((len(values), size)), np.zeros((len(values), size))
    for i in range(len(values)):
        ok = mask[i] & (group[i] >= 0) & np.isfinite(values[i])
        total[i] = np.bincount(group[i][ok], weights=values[i][ok], minlength=size)
        count[i] = np.bincount(group[i][ok], minlength=size)
    return total, count


def features(panel: Panel, flags: Dict[str, np.ndarray], group: np.ndarray, size: int, min_members: int = 8) -> Dict[str, np.ndarray]:
    ok = flags["ok"]
    total, count = _by_group(np.clip(panel.values["ret"], -0.3, 0.3), ok, group, size)
    enough = count >= min_members
    with np.errstate(invalid="ignore", divide="ignore"):
        ret1 = np.where(enough, total / count, np.nan)
        limits, _ = _by_group(flags["up"].astype(float), ok, group, size)
        amount, _ = _by_group(np.nan_to_num(panel.values["amount"]), ok, group, size)
        share = pd.DataFrame(amount / amount.sum(1, keepdims=True))
    roll = lambda n: (pd.DataFrame(np.log1p(ret1)).rolling(n, min_periods=int(n * 0.8)).sum().pipe(np.expm1)).to_numpy()  # noqa: E731
    out = {"ret1": ret1, "ret5": roll(5), "ret20": roll(20), "limit_share": np.where(enough, limits / np.maximum(count, 1), np.nan),
           "limit_count": limits, "count": count,
           "surge": np.where(enough, (share.rolling(5, min_periods=4).mean() / share.rolling(60, min_periods=40).mean()).to_numpy(), np.nan)}
    out["heat"] = heat(out)
    return out


def heat(parts: Dict[str, np.ndarray]) -> np.ndarray:
    ranks = [pd.DataFrame(parts[k]).rank(axis=1, pct=True).to_numpy() for k in HEAT_PARTS]
    stack = np.stack(ranks)
    return np.where(np.isfinite(stack).all(0), stack.mean(0) * 100, np.nan)


def forward(panel: Panel, flags: Dict[str, np.ndarray], group: np.ndarray, size: int, horizon: int, min_members: int = 8) -> np.ndarray:
    """t 日收盘看到热度，t+1 开盘等权买入该板块、持有 horizon 天后开盘卖出的收益（扣成本前）。t+1 开盘涨停或停牌的买不进。"""

    v = panel.values
    open_adj = (v["open"] * v["adj_factor"]).astype("float64")
    close = pd.DataFrame(v["close"] * v["adj_factor"]).ffill().shift(1).to_numpy()
    exit_price = np.where(panel.present, open_adj, close)
    n = len(panel.dates)
    fwd = np.full(open_adj.shape, np.nan)
    if n > horizon + 1:
        with np.errstate(invalid="ignore", divide="ignore"):
            fwd[: n - horizon - 1] = exit_price[horizon + 1:] / open_adj[1: n - horizon] - 1
            blocked = v["open"][1:] >= v["up_limit"][1:] - TOL_OPEN
        fwd[:-1][blocked | ~panel.present[1:]] = np.nan
    total, count = _by_group(np.clip(fwd, -0.6, 1.5), flags["ok"], group, size)
    return np.where(count >= min_members * 0.6, total / np.maximum(count, 1), np.nan)


TOL_OPEN = 0.0049


def member_matrix(members: Dict[str, List[str]], symbols: List[str]) -> Tuple[np.ndarray, List[str]]:
    """题材成分（一只股票可属于多个题材）：题材 × 股票的布尔矩阵。"""

    col = {s: i for i, s in enumerate(symbols)}
    names = sorted(members)
    out = np.zeros((len(names), len(symbols)), dtype=bool)
    for i, name in enumerate(names):
        out[i, [col[s] for s in members[name] if s in col]] = True
    return out, names


def theme_features(panel: Panel, flags: Dict[str, np.ndarray], membership: np.ndarray, min_members: int = 8,
                   last: Optional[int] = None) -> Dict[str, np.ndarray]:
    """重叠分组版本，用矩阵乘法。last：只保留最后几天。"""

    ok = flags["ok"].astype(np.float32)
    w = membership.T.astype(np.float32)
    ret = np.nan_to_num(np.clip(panel.values["ret"], -0.3, 0.3)).astype(np.float32) * ok
    count = ok @ w
    enough = count >= min_members
    with np.errstate(invalid="ignore", divide="ignore"):
        ret1 = np.where(enough, (ret @ w) / count, np.nan)
        limits = (flags["up"].astype(np.float32) @ w)
        amount = np.nan_to_num(panel.values["amount"]).astype(np.float64) * ok
        share = pd.DataFrame((amount @ w) / amount.sum(1, keepdims=True))
    roll = lambda n: (pd.DataFrame(np.log1p(ret1)).rolling(n, min_periods=int(n * 0.8)).sum().pipe(np.expm1)).to_numpy()  # noqa: E731
    out = {"ret1": ret1, "ret5": roll(5), "ret20": roll(20), "limit_share": np.where(enough, limits / np.maximum(count, 1), np.nan),
           "limit_count": limits, "count": count,
           "surge": np.where(enough, (share.rolling(5, min_periods=4).mean() / share.rolling(60, min_periods=40).mean()).to_numpy(), np.nan)}
    out["heat"] = heat(out)
    return out if last is None else {k: x[-last:] for k, x in out.items()}
