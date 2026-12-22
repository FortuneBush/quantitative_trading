"""因子层测试：用内存里构造的宽表，不依赖数据库，不访问网络。"""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from q_platform.factors import FACTORS, MarketData, forward_returns, standardize
from q_platform.factors.evaluate import evaluate_one
from q_platform.factors.timing import market_index, signals
from q_platform.universe.pool import Panel


def weekdays(start, count):
    day, out = date.fromisoformat(start), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def make_panel(returns, *, factor=None, present=None, open_gap=0.0, seed=0):
    """由日收益矩阵构造一个宽表：不复权收盘价从 10 元起，开盘价 = 昨收 ×（1+open_gap）。"""

    rng = np.random.default_rng(seed)
    n, k = returns.shape
    close = 10.0 * np.cumprod(1.0 + returns, axis=0)
    prev = np.vstack([np.full((1, k), 10.0), close[:-1]])
    open_ = prev * (1.0 + open_gap)
    factor = np.ones((n, k)) if factor is None else factor
    present = np.ones((n, k), dtype=bool) if present is None else present
    values = {
        "open": open_, "close": close, "adj_factor": factor, "ret": returns,
        "turnover": rng.uniform(0.005, 0.05, (n, k)), "amount": rng.uniform(1e7, 1e9, (n, k)),
        "total_mv": rng.uniform(1e9, 1e11, (n, k)), "float_mv": rng.uniform(1e9, 5e10, (n, k)),
        "up_limit": np.round(prev * 1.1, 2),
    }
    # 财务字段按"每 60 天换一期财报"构造；分红每 100 天一次
    for i, name in enumerate(("net_profit_attr_ttm", "net_profit_ttm", "operating_cf_ttm", "equity_attr", "total_assets")):
        steps = np.random.default_rng(seed + 10 + i).uniform(1e8, 1e10, (n // 60 + 1, k))
        values["fin_" + name] = steps[np.arange(n) // 60]
    values["div_cash"] = np.where(np.arange(n)[:, None] % 100 == 50, 0.2, 0.0) * np.ones((1, k))
    values = {name: np.where(present, v, np.nan).astype("float32") for name, v in values.items()}
    return Panel(weekdays("2020-01-02", n), ["{:06d}".format(600000 + i) for i in range(k)], values, present)


def test_every_factor_uses_only_past_data():
    rng = np.random.default_rng(1)
    returns = rng.normal(0, 0.02, (320, 40))
    base = MarketData(make_panel(returns))
    cut = 280
    changed = returns.copy()
    changed[cut + 1:] = rng.normal(0.05, 0.08, changed[cut + 1:].shape)       # 之后的走势完全不同
    other = MarketData(make_panel(changed))
    for name, factor in FACTORS.items():
        a, b = factor.compute(base)[: cut + 1], factor.compute(other)[: cut + 1]
        np.testing.assert_allclose(a, b, rtol=1e-6, equal_nan=True, err_msg=name)


def test_momentum_uses_adjusted_prices():
    returns = np.zeros((30, 2))
    raw = make_panel(returns)
    # 第 20 行十送十：不复权价腰斩，复权因子翻倍——真实收益为 0
    close = raw.values["close"].astype("float64")
    close[20:] /= 2
    factor = np.ones_like(close)
    factor[20:] = 2.0
    raw.values["close"] = close.astype("float32")
    raw.values["adj_factor"] = factor.astype("float32")
    mom = FACTORS["mom_20"].compute(MarketData(raw))
    assert mom[25] == pytest.approx([0.0, 0.0])


def test_long_suspension_makes_lookback_factors_missing():
    present = np.ones((60, 3), dtype=bool)
    present[10:40, 0] = False                                                  # 停牌 30 天
    m = MarketData(make_panel(np.full((60, 3), 0.001), present=present))
    mom = FACTORS["mom_20"].compute(m)
    assert np.isnan(mom[45, 0]) and np.isfinite(mom[45, 1])                    # 窗口内成交不足 80%
    assert np.isnan(mom[20, 0])                                                # 停牌当天没有值


def test_forward_returns_enter_next_open_and_skip_unbuyable():
    returns = np.full((12, 3), 0.01)
    present = np.ones((12, 3), dtype=bool)
    present[3, 1] = False                                                      # 股票 1 在第 3 天停牌
    panel = make_panel(returns, present=present)
    panel.values["open"][3, 2] = panel.values["up_limit"][3, 2]               # 股票 2 第 3 天开盘就涨停
    m = MarketData(panel)
    fwd, buyable = forward_returns(m, horizon=2)
    expected = m.open_adj[5, 0] / m.open_adj[3, 0] - 1                         # 第 2 天出信号 -> 第 3 天开盘买，第 5 天开盘卖
    assert fwd[2, 0] == pytest.approx(expected)
    assert buyable[2, 0] and not buyable[2, 1] and not buyable[2, 2]
    assert np.isnan(fwd[10, 0]) and not buyable[10, 0]                          # 卖出日超出数据范围


def test_standardize_clips_outliers_and_neutralizes_size():
    rng = np.random.default_rng(3)
    size = rng.normal(22, 1.5, 500)
    raw = 0.8 * size + rng.normal(0, 1, 500)
    raw[0] = 1e6
    z = standardize(raw)
    assert abs(np.nanmean(z)) < 1e-9 and abs(np.nanstd(z) - 1) < 1e-9 and z[0] < 10
    neutral = standardize(raw, size)
    assert abs(np.corrcoef(neutral[1:], size[1:])[0, 1]) < 0.05
    assert np.isnan(standardize(raw[:10])).all()                               # 样本太少不计算


def _planted(sign, seed=7):
    """构造 5 日动量（sign=1）或 5 日反转（sign=-1）的数据。"""

    rng = np.random.default_rng(seed)
    n, k = 260, 300
    returns = np.zeros((n, k))
    noise = rng.normal(0, 0.02, (n, k))
    for t in range(n):
        past = returns[max(0, t - 5): t].sum(axis=0)
        returns[t] = np.clip(sign * 0.15 * past + noise[t], -0.09, 0.09)
    return MarketData(make_panel(returns, seed=seed))


@pytest.mark.parametrize("sign, direction", [(1, "正向"), (-1, "反向")])
def test_evaluation_detects_planted_momentum_and_reversal(sign, direction):
    m = _planted(sign)
    rows = list(range(30, 240, 5))
    pool = np.ones(m.present.shape, dtype=bool)
    fwd, buyable = forward_returns(m, 5)
    regime = pd.Series(1.0, index=m.dates)
    result = evaluate_one(m, FACTORS["mom_5"], rows, pool, fwd, buyable, regime, periods_per_year=50)
    s = result.summary
    assert s["periods"] == len(rows)
    assert np.sign(s["ic_mean"]) == sign and abs(s["ic_t"]) > 3
    assert s["direction"].startswith(direction)
    assert s["long_short_ann"] > 0 and s["monotonicity"] > 0.8
    assert 0 <= s["long_turnover"] <= 1


def test_market_index_and_signals_use_only_past_data():
    rng = np.random.default_rng(5)
    returns = rng.normal(0.0005, 0.015, (200, 50))
    base = MarketData(make_panel(returns))
    changed = returns.copy()
    changed[151:] = -0.03
    other = MarketData(make_panel(changed))
    a, b = signals(base).iloc[:151], signals(other).iloc[:151]
    pd.testing.assert_frame_equal(a, b)
    index = market_index(base)
    assert index.iloc[0] == pytest.approx(1 + returns[0].mean())


def test_block_evaluation_matches_single_pass():
    """分段评估（每段单独加载数据）与一次性评估结果完全相同。"""

    from q_platform.factors.evaluate import period_records, summarize

    m = _planted(1, seed=11)
    rows = list(range(30, 240, 5))
    pool = np.ones(m.present.shape, dtype=bool)
    fwd, buyable = forward_returns(m, 5)
    regime = pd.Series(1.0, index=m.dates)
    factor = FACTORS["mom_20"]
    whole = summarize(factor, period_records(m, factor, rows, pool, fwd, buyable, regime), 50)
    # 分两段：第二段只给"回看窗口 + 本段 + 持有期"的数据
    split = 130
    first = period_records(m, factor, [r for r in rows if r < split], pool, fwd, buyable, regime)
    lo = split - 30
    sub = MarketData(Panel(m.dates[lo:], m.symbols, {k: v[lo:] for k, v in m.panel.values.items()}, m.present[lo:]))
    sub_fwd, sub_buyable = forward_returns(sub, 5)
    second = period_records(sub, factor, [r - lo for r in rows if r >= split], pool[lo:], sub_fwd, sub_buyable, regime)
    pieces = summarize(factor, first + second, 50)
    pd.testing.assert_frame_equal(whole.per_period, pieces.per_period)
