"""市场情绪：只用我们自己的日线，2010 年以来每天都能算，且只用当天及以前的数据。

样本是沪深非 ST、上市满 60 天的股票。各项含义：

* up_ratio 上涨家数占比；median_ret 涨跌幅中位数；
* limit_up / limit_down 收盘涨停 / 跌停家数；broken 炸板（盘中触及涨停、收盘没封住）；seal_rate 封板率；
* height 最高连板数；chain 连板（≥2）家数；
* premium 昨日涨停股今天的平均涨幅（"赚钱效应"最直接的度量）；
* turnover 全市场成交额 ÷ 前 20 日均值。

temperature 情绪温度（0~100）：各项在过去 250 个交易日里的百分位取平均。用分位数而不是固定阈值，
因为涨停家数会随股票总数和涨跌幅制度变化。
"""

from __future__ import annotations

from typing import Dict

import numpy as np
import pandas as pd

from q_platform.universe.pool import Panel, PoolData

FIELDS = ("open", "high", "close", "adj_factor", "ret", "up_limit", "down_limit", "amount", "st_like", "days_listed")
TOL = 0.0051
WINDOW = 250
COMPONENTS: Dict[str, int] = {"up_ratio": 1, "median_ret": 1, "limit_up": 1, "limit_down": -1, "seal_rate": 1, "height": 1,
                              "premium": 1, "turnover": 1}


def load_panel(data: PoolData, start: str = "2010-01-04", end: str = "9999") -> Panel:
    return data.panel(start, min(end, data.last_date), list(FIELDS))


def limit_flags(panel: Panel) -> Dict[str, np.ndarray]:
    v = panel.values
    main = np.array([s[0] in "036" for s in panel.symbols])
    with np.errstate(invalid="ignore"):
        ok = panel.present & main & (v["st_like"] != 1) & (v["days_listed"] > 60)
        up = ok & (v["close"] >= v["up_limit"] - TOL)
        broken = ok & ~up & (v["high"] >= v["up_limit"] - TOL)
        down = ok & (v["close"] <= v["down_limit"] + TOL)
    streak = np.zeros(up.shape, dtype=np.int16)
    for i in range(len(up)):
        before = streak[i - 1] if i else 0
        streak[i] = np.where(up[i], before + 1, np.where(panel.present[i], 0, before))      # 停牌不打断连板
    return {"ok": ok, "up": up, "broken": broken, "down": down, "streak": streak}


def trailing_percentile(series: pd.Series, window: int = WINDOW) -> pd.Series:
    return series.rolling(window, min_periods=window // 2).rank(pct=True) * 100


def mood(panel: Panel, flags: Dict[str, np.ndarray]) -> pd.DataFrame:
    ok, up, streak = flags["ok"], flags["up"], flags["streak"]
    ret = np.where(ok, panel.values["ret"], np.nan)
    count = np.maximum(ok.sum(1), 1)
    prior = np.vstack([np.zeros((1, up.shape[1]), dtype=bool), up[:-1]])
    limit_up, broken = up.sum(1), flags["broken"].sum(1)
    amount = pd.Series(np.nansum(np.where(ok, panel.values["amount"], np.nan), axis=1), index=panel.dates)
    premium = np.where(prior & ok, ret, np.nan)
    enough = np.isfinite(premium).sum(1) >= 3
    out = pd.DataFrame({
        "up_ratio": (ret > 0).sum(1) / count,
        "median_ret": np.nanmedian(np.where(np.isfinite(ret), ret, np.nan), axis=1),
        "limit_up": limit_up, "limit_down": flags["down"].sum(1), "broken": broken,
        "seal_rate": np.where(limit_up + broken > 0, limit_up / np.maximum(limit_up + broken, 1), np.nan),
        "height": np.where(up, streak, 0).max(1), "chain": (up & (streak >= 2)).sum(1),
        "premium": np.where(enough, np.nansum(premium, axis=1) / np.maximum(np.isfinite(premium).sum(1), 1), np.nan),
        "turnover": (amount / amount.shift(1).rolling(20, min_periods=10).mean()).to_numpy(),
        "amount": amount.to_numpy(),
    }, index=panel.dates)
    out["temperature"] = temperature(out)
    return out


def temperature(frame: pd.DataFrame) -> pd.Series:
    """情绪温度：各项在过去 WINDOW 个交易日里的分位取平均，至少要有 6 项。frame 每行一天，含 COMPONENTS 里的各列。"""

    parts = pd.DataFrame({k: trailing_percentile(frame[k] * sign) for k, sign in COMPONENTS.items()})
    return parts.mean(axis=1).where(parts.notna().sum(axis=1) >= 6)


def day_moves(panel: Panel, flags: Dict[str, np.ndarray]) -> pd.Series:
    """每天"开盘到收盘"的个股涨跌幅中位数（同一批样本）：看当天的涨跌有多少是开盘之后走出来的。"""

    v = panel.values
    with np.errstate(invalid="ignore", divide="ignore"):
        move = np.where(flags["ok"] & (v["open"] > 0), v["close"] / v["open"] - 1, np.nan)
        return pd.Series(np.nanmedian(move, axis=1), index=panel.dates)


def stage(temperature: float) -> str:
    if temperature != temperature:
        return "未知"
    for bound, name in ((20, "冰点"), (40, "低迷"), (60, "平稳"), (80, "活跃")):
        if temperature < bound:
            return name
    return "亢奋"
