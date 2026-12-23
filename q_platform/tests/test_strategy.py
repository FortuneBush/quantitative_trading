"""策略层测试：内存里构造的行情，不依赖数据库、不访问网络。"""

import numpy as np
import pandas as pd
import pytest

from q_platform.factors import MarketData
from q_platform.strategy import metrics
from q_platform.strategy.backtest import BacktestConfig, run_backtest
from q_platform.strategy.cost import ZERO_COST, CostModel
from q_platform.strategy.library import STRATEGIES, StrategySpec
from q_platform.strategy.signals import centered_rank, composite
from q_platform.universe.pool import Panel
from tests.test_factors import make_panel


def market(returns, present=None, opens=None, down=None):
    panel = make_panel(returns, present=present)
    values = dict(panel.values)
    close = values["close"].astype("float64")
    prev = np.vstack([np.full((1, close.shape[1]), 10.0), pd.DataFrame(close).ffill().to_numpy()[:-1]])
    values["down_limit"] = np.round(prev * 0.9, 2).astype("float32")
    if opens is not None:
        values["open"] = np.where(np.isnan(opens), values["open"], opens).astype("float32")
    if down is not None:
        values["down_limit"] = np.where(np.isnan(down), values["down_limit"], down).astype("float32")
    return MarketData(Panel(panel.dates, panel.symbols, values, panel.present))


def exact(**kw):
    base = dict(hold_days=3, tranches=1, top_n=1, max_pick_ratio=1.0, capital=100_000.0, cost=ZERO_COST, lot_size=1)
    base.update(kw)
    return BacktestConfig(**base)


def all_pool(m):
    return np.ones(m.present.shape, dtype=bool)


def test_buys_next_open_sells_after_hold_days_and_keeps_cash_identity():
    returns = np.zeros((20, 3))
    returns[:, 0] = 0.01
    m = market(returns)
    score = np.zeros(m.present.shape)
    score[:, 0] = 1.0                                     # 永远选第 0 只
    res = run_backtest(m, score, all_pool(m), [5], exact(hold_days=3))
    t = res.trades
    buy, sell = t[t.side == "buy"].iloc[0], t[t.side == "sell"].iloc[0]
    assert buy.date == m.dates[6] and sell.date == m.dates[9]              # t+1 开盘买，持有 3 天后开盘卖
    assert buy.price == pytest.approx(m.open[6, 0]) and sell.price == pytest.approx(m.open[9, 0])
    shares = int(100_000 // m.open[6, 0])
    final = 100_000 + shares * (float(m.open[9, 0]) - float(m.open[6, 0]))
    assert res.daily["nav"].iloc[-1] == pytest.approx(final, rel=1e-6)
    d = res.daily
    assert np.allclose(d["nav"], d["cash"] + d["holdings"])                 # 现金 + 持仓 = 净值
    assert (d.loc[m.dates[:6], "holdings"] == 0).all()                      # 信号日之前不持仓


def test_limit_up_open_is_not_bought_and_limit_down_open_delays_sale():
    returns = np.zeros((20, 2))
    opens = np.full(returns.shape, np.nan)
    m0 = market(returns)
    opens[6, 0] = m0.up_limit[6, 0]                       # 第 6 天第 0 只一字涨停开盘
    m = market(returns, opens=opens)
    score = np.tile([2.0, 1.0], (20, 1))
    res = run_backtest(m, score, all_pool(m), [5], exact(top_n=1))
    assert res.trades.empty and "买不进" in res.notes[0]

    down = np.full(returns.shape, np.nan)
    down[9, 0] = 100.0                                    # 到期日开盘低于跌停价 → 卖不出
    m = market(returns, down=down)
    res = run_backtest(m, score, all_pool(m), [5], exact(top_n=1, hold_days=3))
    sells = res.trades[res.trades.side == "sell"]
    assert list(sells.date) == [m.dates[10]] and any("顺延" in n for n in res.notes)


def test_half_rolling_uses_half_of_nav_per_tranche():
    returns = np.zeros((30, 10))
    m = market(returns)
    score = np.tile(np.arange(10, 0, -1, dtype=float), (30, 1))
    res = run_backtest(m, score, all_pool(m), list(range(30)), exact(hold_days=2, tranches=2, top_n=2))
    buys = res.trades[res.trades.side == "buy"].groupby("date")["amount"].sum()
    assert buys.iloc[0] == pytest.approx(50_000, rel=1e-3)              # 第一笔半仓
    assert res.daily["exposure"].iloc[3:].min() > 0.99                    # 两笔交替后接近满仓


def test_pick_count_is_capped_at_share_of_pool():
    returns = np.zeros((15, 10))
    m = market(returns)
    score = np.tile(np.arange(10, dtype=float), (15, 1))
    res = run_backtest(m, score, all_pool(m), [5], exact(top_n=50, max_pick_ratio=0.2))
    assert res.signals["picked"].iloc[0] == 2                             # 10 只的 20%


def test_delisted_position_is_closed_at_last_price():
    returns = np.zeros((20, 2))
    present = np.ones(returns.shape, dtype=bool)
    present[8:, 0] = False                                # 第 0 只第 8 天起再无成交
    m = market(returns, present=present)
    score = np.tile([2.0, 1.0], (20, 1))
    res = run_backtest(m, score, all_pool(m), [5], exact(hold_days=5))
    assert "delisted" in set(res.trades.side) and any("退市" in n for n in res.notes)


def test_backtest_does_not_peek_at_future_rows():
    rng = np.random.default_rng(3)
    returns = rng.normal(0, 0.02, (120, 30))
    changed = returns.copy()
    cut = 80
    changed[cut + 1:] = rng.normal(0.03, 0.1, changed[cut + 1:].shape)
    rows = list(range(60, 118, 5))
    navs = []
    for r in (returns, changed):
        m = market(r)
        comp = composite(m, (("mom_20", -1), ("vol_20", -1)), all_pool(m), rows)
        res = run_backtest(m, comp.score, all_pool(m), rows, exact(top_n=5, hold_days=5, cost=CostModel()))
        navs.append(res.daily["nav"])
    pd.testing.assert_series_equal(navs[0].iloc[: cut + 1], navs[1].iloc[: cut + 1])


def test_ic_weights_only_use_realized_returns():
    rng = np.random.default_rng(5)
    returns = rng.normal(0, 0.02, (200, 60))
    rows = list(range(30, 195, 5))
    m = market(returns)
    base = composite(m, (("mom_5", 1), ("vol_20", 1)), all_pool(m), rows, weighting="ic", horizon=5, min_history=5)
    cut = 150
    changed = returns.copy()
    changed[cut + 1:] = -changed[cut + 1:] * 3
    other = composite(market(changed), (("mom_5", 1), ("vol_20", 1)), all_pool(m), rows, weighting="ic", horizon=5,
                      min_history=5)
    upto = [m.dates[r] for r in rows if r <= cut]
    pd.testing.assert_frame_equal(base.weights.loc[upto], other.weights.loc[upto])
    assert base.weights.iloc[:5].isna().all().all() and base.notes          # 历史不足时不出信号


def test_centered_rank_and_fixed_direction():
    values = np.array([1.0, 2.0, 3.0, np.nan])
    r = centered_rank(values, np.array([True, True, True, True]))
    assert r[0] < r[1] < r[2] and np.isnan(r[3]) and abs(np.nansum(r)) < 1e-12
    returns = np.zeros((40, 5))
    returns[:, 0] = 0.02
    m = market(returns)
    comp = composite(m, (("mom_20", -1),), all_pool(m), [35])
    assert np.nanargmin(comp.score[35]) == 0                              # 涨得最多的分数最低（反转）


def test_cost_model_min_commission_and_stamp_duty_cut():
    c = CostModel(slippage_rate=0.0, slippage_ticks=0.0)
    assert c.buy_cost(10_000) == pytest.approx(5.0 + 0.1)                 # 万 2.5 = 2.5 元 < 最低 5 元
    assert c.sell_cost(100_000, "2023-08-25") == pytest.approx(25 + 100 + 1)
    assert c.sell_cost(100_000, "2023-08-28") == pytest.approx(25 + 50 + 1)


def test_slippage_is_at_least_one_tick():
    c = CostModel()
    assert c.slippage(50.0) == pytest.approx(0.001)                       # 0.1% 大于一分钱
    assert c.slippage(4.0) == pytest.approx(0.0025)                       # 一分钱占 0.25%
    assert c.slippage() == c.slippage(float("nan")) == pytest.approx(0.001)
    assert c.buy_cost(10_000, 4.0) == pytest.approx(5.0 + 0.1 + 25.0)
    assert c.sell_cost(10_000, "2024-01-02", 4.0) == pytest.approx(5.0 + 5.0 + 0.1 + 25.0)
    assert ZERO_COST.buy_cost(10_000, 4.0) == 0.0


def test_significance_and_multiple_trials():
    days = pd.date_range("2024-01-01", periods=500, freq="B").strftime("%Y-%m-%d")
    rng = np.random.default_rng(0)
    noise = pd.Series(rng.normal(0, 0.01, 500), index=days)
    assert metrics.active_t(noise - noise.mean()) == pytest.approx(0.0, abs=1e-9)
    assert metrics.active_t(noise - noise.mean() + 0.002) > 3
    assert np.isnan(metrics.active_t(noise.iloc[:49]))                    # 不到 10 块不下结论
    assert metrics.critical_t(1) == pytest.approx(1.645, abs=1e-3)
    assert metrics.critical_t(9) == pytest.approx(2.531, abs=2e-3)
    assert metrics.critical_t(30) > metrics.critical_t(9)


def test_metrics_basic():
    r = pd.Series([0.01, -0.02, 0.0, 0.03], index=["2024-01-02", "2024-01-03", "2025-01-02", "2025-01-03"])
    p = metrics.performance(r)
    assert p["total_return"] == pytest.approx(1.01 * 0.98 * 1.0 * 1.03 - 1)
    assert p["max_drawdown"] == pytest.approx(-0.02)
    y = metrics.yearly(r, pd.DataFrame({"b": [0.0, 0.0, 0.01, 0.0]}, index=r.index))
    assert y.loc["2024", "strategy"] == pytest.approx(1.01 * 0.98 - 1) and y.loc["2025", "excess"] == pytest.approx(0.02)


def test_builtin_strategies_are_consistent():
    from q_platform.factors import FACTORS

    for spec in STRATEGIES.values():
        assert all(name in FACTORS for name, _ in spec.factors), spec.name
        assert spec.describe()
    assert STRATEGIES["half_roll_d"].tranches == 2                       # 每天出信号、持有 2 天 = 半仓滚动
    assert STRATEGIES["reversal_w"].tranches == 1


def test_still_selected_stock_is_carried_without_trading():
    returns = np.zeros((30, 3))
    m = market(returns)
    score = np.tile([3.0, 2.0, 1.0], (30, 1))             # 每次都选同样的两只
    res = run_backtest(m, score, all_pool(m), [5, 10, 15], exact(top_n=2, hold_days=5))
    t = res.trades
    assert (t.side == "buy").sum() == 2 and (t.side == "sell").sum() == 2   # 只在开头买一次、最后卖一次
    assert list(res.signals["carried"]) == [0, 2, 2]


def test_engine_matches_direct_equal_weight_compounding():
    """零成本、1 股为一手、续持也调回等权时，引擎净值 = 每期选中股票等权前瞻收益的连乘。"""
    from q_platform.factors import forward_returns

    rng = np.random.default_rng(11)
    returns = rng.normal(0.001, 0.03, (160, 40))
    m = market(returns)
    rows = list(range(20, 150, 5))
    score = rng.normal(size=m.present.shape)
    score[:, :5] += 3                                     # 让一部分股票经常被续持
    cfg = exact(top_n=8, hold_days=5, capital=1e9, rebalance_band=0.0)
    res = run_backtest(m, score, all_pool(m), rows, cfg, start_row=rows[0])
    fwd, _ = forward_returns(m, 5)
    from q_platform.strategy.backtest import _pick
    direct = np.prod([1 + np.mean(fwd[r, _pick(score[r], all_pool(m)[r], 8, 1.0)]) for r in rows])
    engine = res.daily["nav"].loc[m.dates[rows[-1] + 6]] / 1e9
    assert engine == pytest.approx(direct, rel=2e-4)
    assert {"trim", "add"} & set(res.trades.side)          # 确实发生了续持调仓


def test_weekly_holding_lasts_until_next_signal_even_in_short_weeks():
    returns = np.zeros((40, 6))
    m = market(returns)
    rng = np.random.default_rng(2)
    score = rng.normal(size=m.present.shape)
    rows = [10, 15, 18, 23, 28]                           # 第三期只隔 3 天（节假日短周）
    res = run_backtest(m, score, all_pool(m), rows, exact(top_n=2, hold_days=5, until_next_signal=True))
    assert (res.signals["held"] == 2).all()                # 每期都能买满，不会因为上一笔没到期而缺钱
    assert res.daily["exposure"].iloc[11:29].min() > 0.99            # 第一次买入之后一直满仓


def test_builtin_pools_exclude_beijing_exchange():
    from q_platform.clean import rules

    for spec in STRATEGIES.values():
        assert spec.pool.boards and rules.BJ not in spec.pool.boards, spec.name
        assert spec.pool.min_price and spec.pool.min_price >= 2.0, spec.name


def test_hold_buffer_keeps_position_until_rank_drops_out():
    m = market(np.zeros((40, 10)))
    score = np.tile(np.arange(10, 0, -1, dtype=float), (40, 1))     # 第 0 只最好
    score[15:20, 0] = 6.5                                            # 降到第 5 名：仍在前 50%
    score[20:, 0] = 0.5                                              # 降到最后一名
    cfg = exact(top_n=2, hold_ratio=0.5, until_next_signal=True)
    res = run_backtest(m, score, all_pool(m), [10, 15, 20, 25], cfg)
    sells = res.trades[(res.trades.symbol == m.symbols[0]) & (res.trades.side == "sell")]
    assert list(sells.date) == [m.dates[21]]                         # 第 15 行不卖，掉到末位后才卖
    plain = run_backtest(m, score, all_pool(m), [10, 15, 20, 25], exact(top_n=2, until_next_signal=True))
    assert plain.trades[(plain.trades.symbol == m.symbols[0]) & (plain.trades.side == "sell")].date.iloc[0] == m.dates[16]


def test_selected_holding_is_not_sold_when_it_opens_limit_up_or_is_suspended():
    base = market(np.zeros((40, 3)))
    score = np.tile([3.0, 2.0, 1.0], (40, 1))
    opens = np.full((40, 3), np.nan)
    opens[16, 0] = base.up_limit[16, 0]                              # 换仓日涨停开盘
    present = np.ones((40, 3), dtype=bool)
    present[16, 1] = False                                           # 换仓日停牌
    m = market(np.zeros((40, 3)), present=present, opens=opens)
    res = run_backtest(m, score, all_pool(m), [10, 15, 20], exact(top_n=2, until_next_signal=True))
    assert not res.trades[(res.trades.side == "sell") & (res.trades.date == m.dates[16])].size
    assert res.signals["carried"].iloc[1] == 2


def test_delist_recovery_reduces_proceeds():
    present = np.ones((20, 2), dtype=bool)
    present[8:, 0] = False
    m = market(np.zeros((20, 2)), present=present)
    score = np.tile([2.0, 1.0], (20, 1))
    full, none = (run_backtest(m, score, all_pool(m), [5], exact(hold_days=5, delist_recovery=x)).daily["nav"].iloc[-1]
                  for x in (1.0, 0.0))
    assert full == pytest.approx(100_000) and none < 100


def test_size_neutral_score_does_not_depend_on_total_market_value():
    """退市股没有总市值；市值中性不能因此把它们排除（否则等于提前知道谁会退市）。"""
    rng = np.random.default_rng(9)
    panel = make_panel(rng.normal(0, 0.02, (120, 60)))
    a = composite(MarketData(panel), (("mom_20", -1),), np.ones((120, 60), bool), [100], neutralize_size=True)
    panel.values["total_mv"][:, :10] = np.nan
    b = composite(MarketData(panel), (("mom_20", -1),), np.ones((120, 60), bool), [100], neutralize_size=True)
    np.testing.assert_allclose(a.score[100], b.score[100])
    assert np.isfinite(b.score[100][:10]).all()


def test_stock_with_most_factors_missing_gets_no_score():
    from q_platform.strategy.signals import _combine

    parts = [np.array([0.4, 0.1])] + [np.array([np.nan, 0.1])] * 4
    out = _combine(parts, np.full(5, 0.2))
    assert np.isnan(out[0]) and out[1] == pytest.approx(0.1)


def test_exclusion_removes_lowest_scored_fraction_but_not_unscored():
    from q_platform.strategy.signals import excluded

    screen = np.array([0.5, -0.4, np.nan, 0.1, -0.2, 0.3, np.nan, -0.5, 0.2, 0.0, 0.4, -0.1])
    mask = np.ones(12, bool)
    mask[7] = False                                                  # 分数最低的那只不在股池里
    assert list(np.where(excluded(screen, mask, 0.25))[0]) == [1, 4]  # 9 只有分数 → 排除 2 只；没有分数的两只不动
    assert not excluded(screen, mask, 0.1).any()                     # 9 × 10% 向下取整是 0


def test_exclusion_blanks_scores_on_signal_rows_without_using_later_data():
    from dataclasses import replace

    from q_platform.strategy.library import Exclusion
    from q_platform.strategy.runner import apply_exclusion

    rng = np.random.default_rng(3)
    returns = rng.normal(0, 0.02, (120, 50))
    spec = replace(STRATEGIES["reversal_small_w"], top_n=5, exclude=Exclusion((("mom_20", 1),), 0.2))
    m = MarketData(make_panel(returns))
    pool = np.ones((120, 50), bool)
    pool[:, 45:] = False
    score = np.tile(np.arange(50, dtype=float), (120, 1))
    stats = apply_exclusion(m, spec, pool, [80, 100], score)
    gone = np.isnan(score)
    assert gone[80].sum() == gone[100].sum() == 9 and not gone[80, 45:].any()       # 股池 45 只的 20%，股池外的不碰
    assert not np.delete(gone, [80, 100], axis=0).any()                             # 只改调仓日
    assert stats["removed"] == 9 and stats["removed_share"] == pytest.approx(0.2) and stats["unscored_share"] == 0
    assert stats["top_hit"] == (gone[80, 40:45].sum() + gone[100, 40:45].sum()) / 2  # 原本最高分的 5 只里挡掉几只

    changed = returns.copy()
    changed[101:] = rng.normal(0.05, 0.08, changed[101:].shape)                     # 调仓日之后的走势完全不同
    other = np.tile(np.arange(50, dtype=float), (120, 1))
    apply_exclusion(MarketData(make_panel(changed)), spec, pool, [80, 100], other)
    assert (np.isnan(other) == gone).all()

    plain = np.tile(np.arange(50, dtype=float), (120, 1))
    assert apply_exclusion(m, STRATEGIES["reversal_small_w"], pool, [80, 100], plain) == {} and np.isfinite(plain).all()
    assert spec.factor_names == [n for n, _ in spec.factors]                        # 排除用的因子已在打分因子里，不重复


def test_excluded_holding_is_sold_at_next_rebalance_even_inside_buffer():
    m = market(np.zeros((30, 6)))
    score = np.tile(np.arange(6, 0, -1, dtype=float), (30, 1))       # 第 0 只最好
    cfg = exact(top_n=1, hold_ratio=1.0, until_next_signal=True)
    kept = run_backtest(m, score, all_pool(m), [5, 10, 15], cfg)
    sells = kept.trades[kept.trades.side == "sell"]
    assert list(sells.symbol) == [m.symbols[0]] and list(sells.date) == [m.dates[19]]   # 不排除时一直拿到最后一笔到期
    score[10, 0] = np.nan                                            # 第 10 行被排除条件挡掉
    res = run_backtest(m, score, all_pool(m), [5, 10, 15], cfg)
    first = res.trades[res.trades.side == "sell"].iloc[0]
    assert (first.symbol, first.date) == (m.symbols[0], m.dates[11])                    # 缓冲再宽也不留
    assert m.symbols[1] in set(res.trades[(res.trades.date == m.dates[11]) & (res.trades.side == "buy")].symbol)


def test_exclusion_study_rules():
    from q_platform.factors import selection
    from q_platform.factors.library import fields_for
    from q_platform.strategy import exclusion
    from q_platform.strategy.runner import _jsonable

    base, main = exclusion.variant(None), exclusion.variant(exclusion.FRACTION)
    assert base is STRATEGIES[exclusion.BASE] and base.exclude is None
    assert main.name == "reversal_screen_w" and main.exclude.fraction == 0.2 and exclusion.variant(0.1).name != main.name
    assert (main.factors, main.top_n, main.hold_ratio, main.freq, main.pool) == (base.factors, base.top_n, base.hold_ratio, base.freq, base.pool)
    assert {n for n, _ in exclusion.SCREEN} < set(selection.CANDIDATES) and "roe_ttm" not in main.factor_names
    assert {"div_cash", "fin_equity_attr", "fin_operating_cf_ttm"} <= set(fields_for(main.factor_names))
    assert "排除：" in main.describe() and "reversal_screen_w" not in STRATEGIES   # 没看留出段之前不登记，也不计入试验次数

    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2015-01-01", "2022-12-30")]
    rng = np.random.default_rng(5)
    plain = pd.Series(rng.normal(0.0004, 0.012, len(days)), index=days)
    noise = pd.Series(rng.normal(0, 0.002, len(days)), index=days)
    better = exclusion.paired(plain + 0.0002 + noise, plain)
    assert better["years"] == 8 and better["diff_annual"] == pytest.approx(0.0002 * 244, abs=0.02) and exclusion.judge(better)["passed"]
    assert not exclusion.judge(exclusion.paired(plain - 0.0002 + noise, plain))["passed"]
    assert not exclusion.judge(dict(better, info_ratio=0.29))["passed"] and not exclusion.judge(dict(better, better_years=4))["passed"]
    assert not exclusion.judge(dict(better, info_ratio=float("nan")))["passed"]
    assert _jsonable({"a": [{"b": float("nan")}, (1.0, np.float64(2.0))]}) == {"a": [{"b": None}, [1.0, 2.0]]}


def test_exposure_rules_use_only_data_up_to_the_signal_day():
    from q_platform.factors import timing
    from q_platform.strategy import risk
    from q_platform.strategy.library import DrawdownStop, TimingRule, VolTarget

    rng = np.random.default_rng(11)
    daily = rng.normal(0.0003, 0.01, 700)
    daily[500:540] = rng.normal(-0.01, 0.05, 40)                     # 一段又跌又乱的行情
    index = pd.Series(np.cumprod(1 + daily))
    rows = [59, 300, 520, 539, 620, 699]

    trend = risk.trend_exposure(index, rows, TimingRule(above=1.0, below=0.5))
    ma = index.rolling(60).mean()
    assert trend[59] == (1.0 if index[59] > ma[59] else 0.5) and trend[539] == 0.5
    assert risk.trend_exposure(index, [30], TimingRule(above=0.3, below=0.5)) == {30: 1.0}       # 均线还算不出来：满仓
    m = market(rng.normal(0, 0.02, (130, 20)))                                                   # 和原来 timing.signals 的 trend 是同一个口径
    old = timing.signals(m)["trend"].to_numpy()
    new = risk.trend_exposure(timing.market_index(m), range(130), TimingRule(above=0.5, below=1.0))
    assert all(new[r] == (0.5 if old[r] == 1 else 1.0) for r in range(130))

    vol = risk.vol_exposure(index, rows, VolTarget(history=400))
    assert vol[59] == 1.0 and vol[300] == 1.0                        # 历史不足 250 天不降；平常波动不降
    assert vol[539] == 0.2 and vol[520] < 1.0                        # 波动是平常的五倍：降到最低一档
    assert all(abs(v / 0.2 - round(v / 0.2)) < 1e-9 and 0.2 <= v <= 1.0 for v in vol.values())

    nav = pd.Series(np.r_[np.linspace(1.0, 1.3, 100), np.linspace(1.3, 1.0, 50), np.full(300, 1.0)], index=["d{:03d}".format(i) for i in range(450)])
    dates = ["x0", "x1"] + list(nav.index)                           # 行情比净值早两天开始
    stop = risk.stop_exposure(nav, dates, [1, 101, 131, 151, 399, 401], DrawdownStop())
    assert stop[1] == 1.0 and stop[101] == 1.0 and stop[131] == 1.0  # 还没有净值；新高；回落 13%
    assert stop[151] == 0.5 and stop[399] == 1.0                     # 回落 23%；一年后高点出窗，自动恢复

    later = index.copy()
    later[621:] *= 0.5                                               # 调仓日之后的数据变了，之前的仓位不能变
    for fn, rule in ((risk.trend_exposure, TimingRule(1.0, 0.5)), (risk.vol_exposure, VolTarget(history=400))):
        a, b = fn(index, rows, rule), fn(later, rows, rule)
        assert all(a[r] == b[r] for r in rows if r <= 620)


def test_lower_exposure_by_count_holds_fewer_names_at_the_same_size():
    m = market(np.zeros((30, 12)))
    score = np.tile(np.arange(12, 0, -1, dtype=float), (30, 1))
    rows, exposure = [5, 10, 15, 20], {5: 1.0, 10: 0.5, 15: 0.0, 20: 1.0}
    res = run_backtest(m, score, all_pool(m), rows, exact(top_n=4, until_next_signal=True, exposure_by_count=True), exposure=exposure)
    d = res.daily
    assert d.loc[m.dates[7], "positions"] == 4 and d.loc[m.dates[12], "positions"] == 2 and d.loc[m.dates[17], "positions"] == 0
    assert d.loc[m.dates[22], "positions"] == 4
    assert d.loc[m.dates[12], "exposure"] == pytest.approx(0.5, abs=0.01)
    sold = res.trades[(res.trades.date == m.dates[11]) & (res.trades.side == "sell")]
    assert sorted(sold.symbol) == [m.symbols[2], m.symbols[3]] and len(res.trades[res.trades.date == m.dates[11]]) == 2   # 卖掉排名靠后的两只，留下的不动
    plain = run_backtest(m, score, all_pool(m), rows, exact(top_n=4, until_next_signal=True), exposure=exposure)
    assert plain.daily.loc[m.dates[12], "positions"] == 4                                                          # 不开这个开关：还是 4 只，每只减半
    assert plain.daily.loc[m.dates[12], "exposure"] == pytest.approx(0.5, abs=0.01)


def test_drawdown_study_rules():
    from q_platform.strategy import drawdown
    from q_platform.strategy.library import EXTRA_TRIALS, DrawdownStop, TimingRule, VolTarget

    base = drawdown.variant(None)
    assert base is STRATEGIES[drawdown.BASE] and base.timing is None and not base.scale_by_count
    kinds = {"vol": VolTarget, "trend": TimingRule, "stop": DrawdownStop}
    for key, kind in kinds.items():
        main, ref = drawdown.variant(key), drawdown.variant(key, reference=True)
        assert isinstance(main.timing, kind) and isinstance(ref.timing, kind) and main.timing != ref.timing and main.name != ref.name
        assert main.scale_by_count and (main.factors, main.top_n, main.hold_ratio, main.pool, main.exclude) == (base.factors, 25, 0.5, base.pool, None)
        assert "少持几只" in main.describe() and main.name not in STRATEGIES and not any("guard" in t or "回撤" in t for t in EXTRA_TRIALS)
    assert drawdown.variant("trend").timing.below == 0.5 and drawdown.variant("trend").timing.above == 1.0
    assert STRATEGIES["reversal_timing_w"].timing.window == 60 and "60 日均线" in STRATEGIES["reversal_timing_w"].describe()

    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2015-01-01", "2022-12-30")]
    rng = np.random.default_rng(7)
    full = pd.Series(rng.normal(0.0006, 0.007, len(days)), index=days)
    full.iloc[100:160] = -0.012                                      # 一段连续下跌：满仓回撤约一半
    depth = drawdown.max_drawdown(full)
    assert depth < -0.45 and drawdown.matched_share(full, depth) == 1.0 and drawdown.matched_share(full, depth * 2) == 1.0
    share = drawdown.matched_share(full, depth / 2)
    assert 0.3 < share < 0.6 and drawdown.max_drawdown(full * share) == pytest.approx(depth / 2, abs=1e-6)

    cash = drawdown.compare(full * 0.6, full)                        # 只是固定少买：回撤浅了，但不比固定仓位强
    assert cash["static_share"] == pytest.approx(0.6, abs=1e-6) and abs(cash["diff_annual"]) < 1e-6
    assert cash["cut"] > 0.25 and len(drawdown.judge(cash)) == 1 and "固定仓位" in drawdown.judge(cash)[0]
    dodge = full.copy()
    dodge.iloc[100:160] *= 0.2                                       # 下跌那段只持两成
    good = drawdown.compare(dodge, full)
    assert good["cut"] > 0.25 and good["diff_annual"] > 0 and drawdown.judge(good) == []
    shallow = drawdown.compare(full * 0.9, full)
    assert len(drawdown.judge(shallow)) == 2 and drawdown.judge(dict(good, info_ratio=float("nan"))) != []
    assert "只比满仓" in drawdown.judge(shallow)[0] and "没有比满仓" in drawdown.judge(drawdown.compare(full, full))[0]
    assert set(drawdown.yearly_drawdown(full)) == {str(y) for y in range(2015, 2023)} and drawdown.yearly_drawdown(full)["2015"] < -0.4
    line = drawdown.static_line(full)
    assert [x["share"] for x in line] == [0.75, 0.5] and depth < line[0]["max_drawdown"] < line[1]["max_drawdown"] < 0
    assert drawdown.deepest(full)["peak"] <= days[100] and drawdown.deepest(full)["trough"] >= days[159]

    row = lambda key, ok, ir, decides=True: {"key": key, "decides": decides, "passed": ok, "compare": {"info_ratio": ir}}   # noqa: E731
    assert drawdown.decide([row("vol", False, 0.9), row("trend", True, 0.9, decides=False)])["winner"] is None
    assert drawdown.decide([row("vol", True, 0.4), row("trend", True, 0.6), row("stop", False, 0.9)])["winner"] == "trend"
