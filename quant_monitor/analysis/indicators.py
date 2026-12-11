"""纯函数技术指标：只做计算，不取数、不落库。

输入都是按时间升序的 float 序列；数据不足时返回 ``None``，绝不用 0 充数。
"""

from __future__ import annotations

import math
from typing import List, Optional, Sequence


def sma(values: Sequence[float], window: int) -> Optional[float]:
    """最近 ``window`` 个值的简单均值。"""

    if window <= 0 or len(values) < window:
        return None
    return sum(values[-window:]) / window


def sma_series(values: Sequence[float], window: int) -> List[Optional[float]]:
    """与输入等长的均线序列，前 ``window - 1`` 项为 None。"""

    result: List[Optional[float]] = []
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= window:
            running -= values[i - window]
        result.append(running / window if i >= window - 1 else None)
    return result


def ema_series(values: Sequence[float], window: int) -> List[float]:
    if not values:
        return []
    alpha = 2.0 / (window + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(alpha * value + (1 - alpha) * result[-1])
    return result


def pct_return(values: Sequence[float], periods: int) -> Optional[float]:
    """``periods`` 个交易日的涨跌幅（百分数）。"""

    if periods <= 0 or len(values) <= periods or not values[-periods - 1]:
        return None
    return (values[-1] / values[-periods - 1] - 1.0) * 100.0


def rsi(values: Sequence[float], window: int = 14) -> Optional[float]:
    """Wilder 平滑的 RSI。"""

    if len(values) <= window:
        return None
    gains = losses = 0.0
    for prev, cur in zip(values[:window], values[1 : window + 1]):
        change = cur - prev
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    avg_gain, avg_loss = gains / window, losses / window
    for prev, cur in zip(values[window:], values[window + 1 :]):
        change = cur - prev
        avg_gain = (avg_gain * (window - 1) + max(change, 0.0)) / window
        avg_loss = (avg_loss * (window - 1) + max(-change, 0.0)) / window
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def macd(values: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9):
    """返回 (DIF, DEA, 柱) 三个等长序列；数据不足 ``slow`` 根时返回 None。"""

    if len(values) < slow:
        return None
    fast_line, slow_line = ema_series(values, fast), ema_series(values, slow)
    dif = [a - b for a, b in zip(fast_line, slow_line)]
    dea = ema_series(dif, signal)
    hist = [(a - b) * 2 for a, b in zip(dif, dea)]
    return dif, dea, hist


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], window: int = 14) -> Optional[float]:
    """平均真实波幅（简单平均）。"""

    if len(closes) <= window or not (len(highs) == len(lows) == len(closes)):
        return None
    ranges = []
    for i in range(len(closes) - window, len(closes)):
        prev = closes[i - 1]
        ranges.append(max(highs[i] - lows[i], abs(highs[i] - prev), abs(lows[i] - prev)))
    return sum(ranges) / window


def volatility(values: Sequence[float], window: int = 20) -> Optional[float]:
    """日收益率的年化波动率（百分数）。"""

    if len(values) <= window:
        return None
    tail = values[-window - 1 :]
    returns = [b / a - 1.0 for a, b in zip(tail, tail[1:]) if a]
    if len(returns) < 2:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance) * math.sqrt(250) * 100.0


def max_drawdown(values: Sequence[float], window: int = 60) -> Optional[float]:
    """最近 ``window`` 根内从高点回撤的最大幅度（百分数，非正）。"""

    tail = list(values[-window:])
    if len(tail) < 2:
        return None
    peak, worst = tail[0], 0.0
    for value in tail:
        peak = max(peak, value)
        if peak:
            worst = min(worst, value / peak - 1.0)
    return worst * 100.0


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
