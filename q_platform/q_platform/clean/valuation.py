"""由估值样本重建逐日总股本和总市值。

原始 ``valuations`` 表的问题：

* 2018 年以前来自百度，约每 15 天一个样本，且样本日期不一定是交易日；
* 2018 年以后来自东方财富，是逐日的，但总股本的更新时点与除权日不一定对齐
  （提前或滞后），会让总市值在价格没有变化时凭空跳变。

做法：用"总市值 ÷ 当日收盘价"反推每个样本对应的总股本——股本只在送转、增发等
少数日子变化，是一条阶梯线——再把它铺到每个交易日，并把送转造成的阶梯对齐到除权日。
总市值 = 总股本 × 收盘价。

重建结果在两次样本之间如果发生增发，会滞后到下一个样本日才体现（2018 年以前最多
约 15 天），这是来源采样频率决定的。
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np

MV_EXACT, MV_CARRIED = 0, 1          # 当日有样本 / 沿用最近一次样本的股本
_SPLIT_MIN = 1.03                    # 因子变化超过 3% 才可能包含送转
_LOOKBACK = 60                       # 来源提前确认送转的最长交易日数
_UNIT = 1e8                          # 原始总市值单位：亿元


def _issue(symbol: str, check: str, severity: str, detail: str, when: Any = None) -> Dict[str, Any]:
    return {"dataset": "valuations", "symbol": symbol, "trade_date": when, "check": check,
            "severity": severity, "detail": detail}


def _fits_split(share_ratio: float, factor_ratio: float) -> bool:
    """股本变化比例是否与复权因子的变化吻合。

    因子的变化 = 送转比例 × 现金分红的影响，所以送转比例不会超过因子变化，
    也不会比它小太多（现金分红很少超过股价的 10%）。缩股时两者应基本相等。
    """

    if factor_ratio >= 1.0:
        return share_ratio > _SPLIT_MIN and factor_ratio * 0.88 <= share_ratio <= factor_ratio * 1.01
    return factor_ratio * 0.97 <= share_ratio <= factor_ratio * 1.05


def rebuild_total_share(
    symbol: str,
    dates: np.ndarray,
    close: np.ndarray,
    factor: np.ndarray,
    sample_dates: np.ndarray,
    sample_mv: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, List[Dict[str, Any]]]:
    """返回（逐日总股本, 来源标记, 质量问题）。没有样本覆盖的日子为 NaN。

    dates / close / factor: 该证券全部成交日（升序）的日期、不复权收盘价、后复权因子。
    sample_dates / sample_mv: 估值样本的日期（升序）和总市值（亿元）。
    """

    n = len(dates)
    shares = np.full(n, np.nan)
    source = np.full(n, np.nan)
    issues: List[Dict[str, Any]] = []
    valid = np.isfinite(sample_mv) & (sample_mv > 0)
    sample_dates, sample_mv = sample_dates[valid], sample_mv[valid]
    if n == 0 or len(sample_dates) == 0:
        if n:
            issues.append(_issue(symbol, "no_valuation", "warn", "没有任何总市值样本，无法重建总市值"))
        return shares, source, issues

    # 样本对齐到"不晚于样本日的最后一个成交日"：非交易日和停牌日的样本沿用上一个收盘价。
    position = np.searchsorted(dates, sample_dates, side="right") - 1
    usable = position >= 0
    position, sample_dates, sample_mv = position[usable], sample_dates[usable], sample_mv[usable]
    if len(position) == 0:
        issues.append(_issue(symbol, "no_valuation", "warn", "总市值样本全部早于首个成交日"))
        return shares, source, issues
    exact = dates[position] == sample_dates
    # 同一个成交日对应多个样本时，优先用当日样本，否则用最早的一个。
    order = np.lexsort((np.arange(len(position)), ~exact, position))
    position, sample_mv, exact = position[order], sample_mv[order], exact[order]
    first = np.ones(len(position), dtype=bool)
    first[1:] = position[1:] != position[:-1]
    position, sample_mv, exact = position[first], sample_mv[first], exact[first]
    implied = sample_mv * _UNIT / close[position]

    # 孤立的坏样本：股本突然变化 20% 以上，下一个样本又回到原值，且期间没有除权事件。
    if len(implied) >= 3:
        previous, current, following = implied[:-2], implied[1:-1], implied[2:]
        spike = (np.abs(current / previous - 1) > 0.2) & (np.abs(following / previous - 1) < 0.02)
        steady = np.array([
            np.all(np.abs(factor[position[i] + 1: position[i + 2] + 1] / factor[position[i]: position[i + 2]] - 1) < 1e-9)
            for i in range(len(previous))
        ]) if spike.any() else np.zeros(len(previous), dtype=bool)
        drop = np.zeros(len(implied), dtype=bool)
        drop[1:-1] = spike & steady
        if drop.any():
            issues.append(_issue(symbol, "valuation_spike_dropped", "info",
                                 "{} 个总市值样本与前后矛盾（孤立跳变），未采用".format(int(drop.sum())),
                                 str(dates[position[drop][0]])))
            position, implied, exact = position[~drop], implied[~drop], exact[~drop]

    shares[position] = implied
    source[position] = np.where(exact, MV_EXACT, MV_CARRIED)
    filled = np.isnan(shares)
    last = np.where(~filled, np.arange(n), -1)
    np.maximum.accumulate(last, out=last)
    covered = last >= 0
    shares[covered] = shares[last[covered]]
    source[covered & filled] = MV_CARRIED

    # ---- 把送转 / 缩股造成的股本阶梯对齐到除权日 --------------------------------
    realigned = premature = 0
    with np.errstate(divide="ignore", invalid="ignore"):
        growth = np.ones(n)
        growth[1:] = factor[1:] / factor[:-1]
    events = np.where((growth > _SPLIT_MIN) | (growth < 0.97))[0]
    sampled = np.zeros(n, dtype=bool)
    sampled[position] = True
    for i in events:
        if i == 0 or not np.isfinite(shares[i - 1]):
            continue
        g = growth[i]
        before = shares[i - 1]
        if _fits_split(shares[i] / before, g):
            continue                                    # 已经对齐
        # (1) 来源滞后：除权日之后的下一个样本才体现送转。
        later = np.where(sampled[i:])[0]
        if len(later):
            b = i + later[0]
            if b > i and _fits_split(shares[b] / before, g) and np.all(np.abs(growth[i + 1: b + 1] - 1) < 1e-9):
                shares[i:b] = shares[b]
                realigned += 1
                continue
        # (2) 来源提前：除权日之前股本已经按送转后的数字更新（总市值虚高）。
        start = max(1, i - _LOOKBACK)
        for j in range(start, i):
            if not np.isfinite(shares[j - 1]) or shares[j - 1] <= 0:
                continue
            if shares[j] / shares[j - 1] > 1.1 and _fits_split(shares[i] / shares[j - 1], g) \
                    and np.all(np.abs(growth[j:i] - 1) < 1e-9):
                shares[j:i] = shares[j - 1]
                premature += 1
                break
    if realigned:
        issues.append(_issue(symbol, "total_share_realigned", "info",
                             "{} 次送转股的总股本变化被对齐到除权日".format(realigned)))
    if premature:
        issues.append(_issue(symbol, "total_share_premature", "warn",
                             "{} 次来源在除权日之前就按送转后的股本计算总市值（原始总市值虚高），已更正".format(premature)))

    # ---- 仍然无法解释的大幅跳变 -------------------------------------------------
    with np.errstate(divide="ignore", invalid="ignore"):
        step = np.ones(n)
        step[1:] = shares[1:] / shares[:-1]
    odd = np.isfinite(step) & ((step > 1.5) | (step < 0.67)) & (np.abs(growth - 1) < 1e-9)
    if odd.any():
        issues.append(_issue(symbol, "total_share_jump", "info",
                             "{} 个交易日总股本变化超过 50% 且当天没有除权事件（大额增发、借壳上市，或来源数据有误）：{}".format(
                                 int(odd.sum()), "、".join(str(d) for d in dates[odd][:4])), str(dates[odd][0])))
    return shares, source, issues
