"""清洗层测试：全部使用内存中构造的小数据，不访问网络，也不依赖真实数据库。"""

import sqlite3
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from q_platform.clean import rules
from q_platform.clean.adjust import apply_adjustment
from q_platform.clean.bars import FLAG_FACTOR, FLAG_JUMP, FLAG_OHLC, derive_daily
from q_platform.clean.fundamentals import asof_fundamentals, build_fin_pit
from q_platform.clean.loader import CleanData
from q_platform.clean.pipeline import build, report
from q_platform.clean.valuation import rebuild_total_share
from q_platform.data import disclosure
from q_platform.data.storage import SQLiteStorage


def weekdays(start: str, count: int):
    day, out = date.fromisoformat(start), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


CALENDAR = weekdays("2021-01-04", 400)
CAL_INDEX = {d: i for i, d in enumerate(CALENDAR)}


def make_bars(dates, closes, factors=None, volume=1_000_000.0, shares=1e8, **overrides):
    closes = np.asarray(closes, dtype="float64")
    frame = pd.DataFrame({
        "trade_date": list(dates), "open": closes, "high": closes * 1.01, "low": closes * 0.99, "close": closes,
        "volume": volume, "amount": closes * volume, "outstanding_share": shares,
        "hfq_factor": 1.0 if factors is None else factors,
    })
    for key, value in overrides.items():
        frame[key] = value
    return frame


def clean(bars, symbol="600000", asset_type="stock", list_date="20100104"):
    return derive_daily(bars, symbol=symbol, asset_type=asset_type, list_date=list_date, calendar_index=CAL_INDEX)


def checks(issues):
    return {i["check"] for i in issues}


# ---- 规则 ---------------------------------------------------------------------

def test_board_and_limit_rules():
    assert rules.board_of("600519") == rules.SH_MAIN
    assert rules.board_of("000001") == rules.SZ_MAIN
    assert rules.board_of("302132") == rules.CHINEXT      # 创业板的新号段
    assert rules.board_of("688981") == rules.STAR
    assert rules.board_of("920001") == rules.BJ
    assert rules.board_limit(rules.CHINEXT, "2020-08-21") == 0.10
    assert rules.board_limit(rules.CHINEXT, "2020-08-24") == 0.20
    assert rules.board_limit(rules.BJ, "2024-01-02") == 0.30
    assert rules.ipo_free_days(rules.SH_MAIN, "2019-05-06") == 1
    assert rules.ipo_free_days(rules.SH_MAIN, "2023-04-10") == 5


def test_limit_price_rounds_half_up():
    up, down = rules.limit_prices(10.05, 0.10)      # 11.055 -> 11.06，而不是银行家舍入的 11.05
    assert (float(up), float(down)) == (11.06, 9.05)
    up, down = rules.limit_prices(np.array([1.44, 100.0]), np.array([0.05, 0.20]))
    assert up.tolist() == [1.51, 120.0] and down.tolist() == [1.37, 80.0]


def test_statutory_deadlines():
    assert rules.statutory_deadline("2023-03-31") == "2023-04-30"
    assert rules.statutory_deadline("2023-06-30") == "2023-08-31"
    assert rules.statutory_deadline("2023-09-30") == "2023-10-31"
    assert rules.statutory_deadline("2023-12-31") == "2024-04-30"
    assert rules.statutory_deadline("2023-05-31") is None


# ---- 复权 ---------------------------------------------------------------------

def adjustment_example():
    """T1 每股派 5 元（100 -> 95），T3 十送十（120 -> 60）。"""

    dates = CALENDAR[:6]
    close = [100.0, 95.0, 120.0, 60.0, 80.0, 80.0]
    factor = [1.0, 100 / 95, 100 / 95, 2 * 100 / 95, 2 * 100 / 95, 2 * 100 / 95]
    return pd.DataFrame({"symbol": "600000", "trade_date": dates, "close": close, "hfq_factor": factor})


def test_hfq_keeps_earliest_price_and_removes_ex_right_gaps():
    frame = apply_adjustment(adjustment_example(), "hfq", price_columns=["close"])
    assert frame["close"].iloc[0] == pytest.approx(100.0)
    returns = frame["close"].pct_change().iloc[1:].tolist()
    # 除息日、送股日的"假下跌"消失：真实收益是 0%、+26.3%、0%、+33.3%、0%
    assert returns == pytest.approx([0.0, 120 / 95 - 1, 0.0, 80 / 60 - 1, 0.0])


def test_qfq_keeps_asof_price_and_gives_same_returns():
    raw = adjustment_example()
    hfq = apply_adjustment(raw, "hfq", price_columns=["close"])["close"]
    qfq = apply_adjustment(raw, "qfq", price_columns=["close"])["close"]
    assert qfq.iloc[-1] == pytest.approx(80.0)                       # 最新价不变
    assert qfq.pct_change().iloc[1:].tolist() == pytest.approx(hfq.pct_change().iloc[1:].tolist())


def test_qfq_asof_does_not_see_later_corporate_actions():
    raw = adjustment_example()
    asof = raw["trade_date"].iloc[2]                                 # 站在送股之前
    seen_then = apply_adjustment(raw[raw["trade_date"] <= asof], "qfq", price_columns=["close"])["close"]
    replayed = apply_adjustment(raw, "qfq", asof=asof, price_columns=["close"])["close"].iloc[:3]
    assert replayed.tolist() == pytest.approx(seen_then.tolist())    # 回放结果与当时看到的一致
    today = apply_adjustment(raw, "qfq", price_columns=["close"])["close"].iloc[:3]
    assert today.tolist() != pytest.approx(seen_then.tolist())       # 用"今天"的前复权价就不一致了


def test_missing_factor_is_never_treated_as_unadjusted():
    raw = adjustment_example()
    raw.loc[2, "hfq_factor"] = np.nan
    adjusted = apply_adjustment(raw, "hfq", price_columns=["close"], suffix="_adj")
    assert np.isnan(adjusted["close_adj"].iloc[2]) and adjusted["close"].iloc[2] == 120.0
    with pytest.raises(ValueError):
        apply_adjustment(raw, "split")


# ---- 日线清洗 -----------------------------------------------------------------

def test_cash_dividend_does_not_create_a_fake_loss():
    dates = CALENDAR[:4]
    # 10 派 5：昨收 10.00，除息参考价 9.50，当日收 9.60
    bars = make_bars(dates, [10.0, 10.0, 9.6, 9.6], [1.0, 1.0, 10 / 9.5, 10 / 9.5])
    out, issues = clean(bars)
    assert out["pre_close"].iloc[2] == pytest.approx(9.5)
    assert out["ret"].iloc[2] == pytest.approx(9.6 / 9.5 - 1)        # +1.05%，而不是不复权的 -4%
    assert out["flag"].tolist() == [0, 0, 0, 0] and not issues


def test_suspension_gap_and_placeholder_rows():
    dates = CALENDAR[:3] + CALENDAR[8:10]
    bars = make_bars(dates, [10.0, 10.1, 10.2, 10.2, 10.5])
    bars.loc[3, ["volume", "amount"]] = 0.0                          # 来源在停牌日写的占位行
    out, issues = clean(bars)
    assert out["trade_date"].tolist() == dates[:3] + dates[4:]
    assert out["gap_days"].tolist() == [0, 0, 0, 6]
    assert out["ret"].iloc[-1] == pytest.approx(10.5 / 10.2 - 1)
    assert "zero_volume_placeholder" in checks(issues)


def test_limit_up_and_one_word_board():
    dates = CALENDAR[:4]
    bars = make_bars(dates, [10.0, 11.0, 12.1, 12.0])
    bars.loc[1, ["high"]] = 11.0                                     # 收在涨停价
    bars.loc[2, ["open", "high", "low"]] = 12.1                      # 一字涨停
    out, _ = clean(bars)
    assert out["limit_pct"].iloc[1] == pytest.approx(0.10)
    assert out["up_limit"].tolist()[1:3] == pytest.approx([11.0, 12.1])
    assert out["limit_state"].tolist()[1:] == [1.0, 1.0, 0.0]
    assert out["one_word"].tolist() == [0, 0, 1, 0]


def test_chinext_limit_and_ipo_window():
    dates = CALENDAR[:8]
    closes = [20.0, 30.0, 28.0, 31.0, 30.0, 36.0, 36.0, 43.2]
    out, issues = clean(make_bars(dates, closes), symbol="301001", list_date=dates[0].replace("-", ""))
    assert out["limit_pct"].iloc[:5].isna().all()                    # 注册制新股前 5 日不设涨跌幅
    assert out["limit_pct"].iloc[5] == pytest.approx(0.20)
    assert out["limit_state"].iloc[7] == 1.0                         # 36.00 -> 43.20 是 20% 涨停
    assert "return_exceeds_limit" not in checks(issues)              # 首日 +50% 不算异常


def test_st_like_is_inferred_from_five_percent_limits_using_only_past_data():
    dates = CALENDAR[:40]
    closes = [2.0]
    for i in range(1, 40):
        closes.append(float(rules.round_price(closes[-1] * 1.05)) if i % 4 == 0 else closes[-1])
    bars = make_bars(dates, closes)
    bars["high"] = bars["close"]
    out, _ = clean(bars)
    hits = out[out["ret"] > 0.04]
    # 第一次封在 5% 时还看不出来是 ST（只看过去），第二次起才确认
    assert hits["st_like"].tolist() == [0] + [1] * (len(hits) - 1)
    confirmed = hits.iloc[1:]
    assert (confirmed["limit_pct"] == 0.05).all() and (confirmed["limit_state"] == 1).all()
    assert (out["st_src"] == 1).all()                                  # 来源：按涨跌停推断
    # 普通股票涨 5% 不会被当成涨停
    normal, _ = clean(make_bars(CALENDAR[:3], [10.0, 10.5, 10.5]))
    assert normal["st_like"].sum() == 0 and normal["limit_state"].iloc[1] == 0.0


def test_st_inference_does_not_depend_on_future_prices():
    """某一天的 ST 推断结果，不能因为之后的走势而改变。"""

    dates = CALENDAR[:60]
    closes = [2.0]
    for i in range(1, 60):
        closes.append(float(rules.round_price(closes[-1] * 1.05)) if i % 4 == 0 else closes[-1])
    bars = make_bars(dates, closes)
    bars["high"] = bars["close"]
    full, _ = clean(bars)
    for cut in (20, 33, 45):
        partial, _ = clean(bars.iloc[:cut])
        assert partial["st_like"].tolist() == full["st_like"].iloc[:cut].tolist()
        assert partial["limit_pct"].tolist() == pytest.approx(full["limit_pct"].iloc[:cut].tolist(), nan_ok=True)
    # 之后突然涨了 10%（看起来不像 ST 了）：过去几天的判断保持不变
    changed = bars.copy()
    changed.loc[50:, "close"] = changed.loc[50:, "close"] * 1.10
    changed["high"] = changed["close"]
    altered, _ = clean(changed)
    assert altered["st_like"].iloc[:50].tolist() == full["st_like"].iloc[:50].tolist()


def test_point_in_time_st_records_override_inference_within_coverage():
    dates = CALENDAR[:10]
    bars = make_bars(dates, [10.0] * 10)
    out, _ = derive_daily(bars, symbol="300001", asset_type="stock", list_date="20100104", calendar_index=CAL_INDEX,
                          st_periods=[(dates[3], dates[5])], st_coverage=[(dates[2], dates[7])])
    # 2026 年才被 ST，不影响之前的日子：区间外一律不是 ST
    assert out["st_like"].tolist() == [0, 0, 0, 1, 1, 1, 0, 0, 0, 0]
    assert out["st_src"].tolist() == [2, 2, 0, 0, 0, 0, 0, 0, 2, 2]     # 覆盖范围外：未知（创业板无法推断）


def test_st_after_limit_reform_is_unknown_without_records():
    late = weekdays("2026-06-22", 16)                                  # 跨过 2026-07-06
    index = {d: i for i, d in enumerate(late)}
    closes = [2.0]
    for _ in range(1, 16):
        closes.append(float(rules.round_price(closes[-1] * 1.05)))     # 每天都恰好涨 5% 并收在最高
    bars = make_bars(late, closes)
    bars["high"] = bars["close"]
    out, _ = derive_daily(bars, symbol="600000", asset_type="stock", list_date="20100104", calendar_index=index)
    before, after = out[out["trade_date"] < rules.ST_LIMIT_END], out[out["trade_date"] >= rules.ST_LIMIT_END]
    # 第 1 行没有前收盘价，第 2 行是第一次封在 5%（还不能确认是 ST），从第 3 行起确认
    assert (before["limit_pct"].iloc[2:] == 0.05).all() and (before["limit_state"].iloc[2:] == 1).all()
    assert (after["limit_pct"] == 0.10).all() and (after["limit_state"] == 0).all()    # 新规下 +5% 不是涨停
    assert (after["st_like"] == 0).all() and (after["st_src"] == 2).all()             # 无法推断：未知
    known, _ = derive_daily(bars, symbol="600000", asset_type="stock", list_date="20100104", calendar_index=index,
                            st_periods=[(late[0], late[-1])], st_coverage=[(late[0], late[-1])])
    assert (known["st_like"] == 1).all() and (known["st_src"] == 0).all()


def test_small_overshoot_is_noted_but_not_flagged():
    out, issues = clean(make_bars(CALENDAR[:3], [10.69, 11.79, 11.79]))   # +10.29%，比涨停价高 3 分钱
    assert out["flag"].tolist() == [0, 0, 0] and "limit_overshoot" in checks(issues)
    assert "return_exceeds_limit" not in checks(issues)


def test_unexplained_jump_is_flagged_not_repaired():
    out, issues = clean(make_bars(CALENDAR[:3], [10.0, 5.0, 5.0]))    # 像是漏了一次十送十
    assert out["flag"].iloc[1] & FLAG_JUMP
    assert out["ret"].iloc[1] == pytest.approx(-0.5)                  # 如实保留，由使用者决定是否剔除
    assert "return_exceeds_limit" in checks(issues)


def test_factor_gaps_are_filled_and_missing_factors_are_reported():
    bars = make_bars(CALENDAR[:4], [10.0, 10.0, 10.0, 10.0], [2.0, np.nan, 2.0, 2.0])
    out, issues = clean(bars)
    assert out["adj_factor"].tolist() == [2.0] * 4 and out["factor_src"].tolist() == [0, 1, 0, 0]
    assert out["flag"].iloc[1] & FLAG_FACTOR and "adj_factor_filled" in checks(issues)
    out, issues = clean(make_bars(CALENDAR[:3], [10.0] * 3, np.nan))
    assert out["factor_src"].tolist() == [2, 2, 2] and "no_adj_factor" in checks(issues)


def test_ohlc_inconsistency_and_bad_rows():
    bars = make_bars(CALENDAR[:3], [10.0, 10.0, 10.0])
    bars.loc[1, "high"] = 9.0
    bars.loc[2, "close"] = 0.0
    out, issues = clean(bars)
    assert len(out) == 2 and out["flag"].iloc[1] & FLAG_OHLC
    assert {"ohlc_inconsistent", "bad_close"} <= checks(issues)


def test_float_share_change_is_aligned_to_ex_date():
    dates = CALENDAR[:5]
    bars = make_bars(dates, [20.0, 20.0, 10.0, 10.0, 10.0], [1.0, 1.0, 2.0, 2.0, 2.0])
    bars["outstanding_share"] = [1e8, 1e8, 1e8, 2e8, 2e8]            # 来源晚一天才更新股本
    out, issues = clean(bars)
    assert out["float_share"].tolist() == [1e8, 1e8, 2e8, 2e8, 2e8]
    assert out["float_mv"].tolist() == pytest.approx([2e9] * 5)       # 流通市值在除权日不再凭空腰斩
    assert "float_share_realigned" in checks(issues)


def test_etf_split_is_estimated_and_return_left_empty():
    out, issues = clean(make_bars(CALENDAR[:4], [4.0, 4.0, 1.0, 1.02]), symbol="510300", asset_type="etf", list_date="")
    assert np.isnan(out["ret"].iloc[2]) and out["ret"].iloc[3] == pytest.approx(0.02)
    assert out["adj_factor"].tolist() == pytest.approx([1.0, 1.0, 4.0, 4.0])
    assert out["limit_pct"].isna().all() and "etf_split_estimated" in checks(issues)


# ---- 总股本 / 总市值 ----------------------------------------------------------

def shares_case(sample_idx, sample_shares, close, factor):
    dates = np.array(CALENDAR[: len(close)], dtype=object)
    close = np.asarray(close, dtype="float64")
    mv = np.asarray(sample_shares, dtype="float64") * close[sample_idx] / 1e8
    return rebuild_total_share("600000", dates, close, np.asarray(factor, dtype="float64"), dates[sample_idx], mv)


def test_sparse_samples_are_carried_forward():
    shares, source, issues = shares_case([1, 4], [1e9, 1e9], [10.0] * 6, [1.0] * 6)
    assert np.isnan(shares[0]) and shares[1:].tolist() == pytest.approx([1e9] * 5)
    assert source[1:].tolist() == [0, 1, 1, 0, 1] and not issues


def test_split_between_samples_is_moved_to_ex_date():
    close = [20.0, 20.0, 20.0, 10.0, 10.0, 10.0]
    factor = [1.0, 1.0, 1.0, 2.0, 2.0, 2.0]                          # 第 3 天十送十
    shares, _, issues = shares_case([0, 5], [1e9, 2e9], close, factor)
    assert shares.tolist() == pytest.approx([1e9, 1e9, 1e9, 2e9, 2e9, 2e9])
    assert (shares * np.array(close)).tolist() == pytest.approx([2e10] * 6)   # 总市值连续
    assert "total_share_realigned" in checks(issues)


def test_premature_split_recognition_is_corrected():
    close = [30.0, 30.0, 30.0, 30.0, 10.0, 10.0]
    factor = [1.0, 1.0, 1.0, 1.0, 3.0, 3.0]                          # 第 4 天 1 拆 3
    # 来源从第 2 天起就按拆分后的股本计算总市值（价格还没变，总市值虚高 3 倍）
    shares, _, issues = shares_case([0, 1, 2, 3, 4, 5], [1e9, 1e9, 3e9, 3e9, 3e9, 3e9], close, factor)
    assert shares.tolist() == pytest.approx([1e9, 1e9, 1e9, 1e9, 3e9, 3e9])
    assert "total_share_premature" in checks(issues)


def test_isolated_bad_sample_is_dropped_and_large_issuance_is_reported():
    shares, _, issues = shares_case([0, 1, 2, 3], [1e9, 5e9, 1e9, 1e9], [10.0] * 4, [1.0] * 4)
    assert shares.tolist() == pytest.approx([1e9] * 4) and "valuation_spike_dropped" in checks(issues)
    shares, _, issues = shares_case([0, 1, 2, 3], [1e9, 1e9, 2e9, 2e9], [10.0] * 4, [1.0] * 4)
    assert shares.tolist() == pytest.approx([1e9, 1e9, 2e9, 2e9]) and "total_share_jump" in checks(issues)


# ---- 财报时点化 ---------------------------------------------------------------

def report_row(symbol, report_date, announce, revenue, profit, **extra):
    row = {"symbol": symbol, "report_date": report_date, "report_type": "x", "announce_date": announce,
           "revenue": revenue, "net_profit_attr": profit, "total_assets": 100.0, "total_liabilities": 40.0,
           "equity": 60.0, "equity_attr": 55.0, "is_audited": "是" if report_date.endswith("12-31") else "未审计"}
    row.update(extra)
    return row


FIN = pd.DataFrame([
    report_row("600000", "2022-03-31", "2023-04-28", 10.0, 1.0),     # 公告日是一年后重述的日期
    report_row("600000", "2022-06-30", "2023-08-30", 25.0, 3.0),
    report_row("600000", "2022-09-30", "2023-10-30", 45.0, 6.0),
    report_row("600000", "2022-12-31", "2023-03-20", 70.0, 10.0),    # 首次披露
    report_row("600000", "2023-03-31", "2023-04-28", 12.0, 2.0),
    report_row("600000", "2023-06-30", None, 30.0, 5.0),
    report_row("600000", "1999-05-31", "1999-06-30", 1.0, 1.0),      # 非标准报告期
])


def test_avail_date_priority_and_restatement_flag():
    known = pd.DataFrame({"symbol": ["600000"], "report_date": ["2022-06-30"], "disclose_date": ["2022-08-12"]})
    pit, issues = build_fin_pit(FIN, known)
    by_period = pit.set_index("report_date")
    assert len(pit) == 6 and "non_standard_period" in checks(issues)
    assert by_period.loc["2022-03-31", ["avail_date", "avail_basis", "restated"]].tolist() == ["2022-04-30", "deadline", 1]
    assert by_period.loc["2022-06-30", ["avail_date", "avail_basis"]].tolist() == ["2022-08-12", "disclosed"]
    assert by_period.loc["2022-12-31", ["avail_date", "avail_basis", "restated"]].tolist() == ["2023-03-20", "announced", 0]
    assert by_period.loc["2023-06-30", ["avail_date", "avail_basis"]].tolist() == ["2023-08-31", "deadline"]
    assert by_period.loc["2022-12-31", "audited"] == 1


def test_reports_published_before_listing_become_available_on_list_date():
    pit, _ = build_fin_pit(FIN, None, pd.Series({"600000": "20230110"}))
    by_period = pit.set_index("report_date")
    assert by_period.loc["2022-09-30", ["avail_date", "avail_basis"]].tolist() == ["2023-01-10", "prospectus"]
    assert by_period.loc["2022-12-31", "avail_basis"] == "announced"


def test_single_quarter_and_ttm():
    pit, _ = build_fin_pit(FIN)
    by_period = pit.set_index("report_date")
    assert by_period["revenue_q"].tolist() == [10.0, 15.0, 20.0, 25.0, 12.0, 18.0]
    assert by_period.loc["2022-12-31", "revenue_ttm"] == 70.0
    assert by_period.loc["2023-03-31", "revenue_ttm"] == 70.0 + 12.0 - 10.0
    assert by_period.loc["2023-06-30", "net_profit_attr_ttm"] == 10.0 + 5.0 - 3.0
    assert np.isnan(by_period.loc["2022-09-30", "revenue_ttm"])       # 没有上一年的数据，不硬算


def test_asof_join_uses_only_reports_published_before_the_trade_date():
    pit, _ = build_fin_pit(FIN)
    panel = pd.DataFrame({"symbol": "600000",
                          "trade_date": ["2023-03-17", "2023-03-20", "2023-03-21", "2023-04-28", "2023-05-04"]})
    joined = asof_fundamentals(panel, pit, ["revenue", "revenue_ttm"])
    # 年报 3/20 盘后公布：3/20 当天仍只能看到三季报，3/21 才能用年报
    assert joined["report_date"].tolist() == ["2022-09-30", "2022-09-30", "2022-12-31", "2022-12-31", "2023-03-31"]
    assert joined["revenue"].tolist() == [45.0, 45.0, 70.0, 70.0, 12.0]


def test_late_older_report_does_not_override_newer_one():
    rows = pd.DataFrame([
        report_row("600000", "2022-12-31", "2023-06-20", 70.0, 10.0),  # 年报延期到 6 月才披露
        report_row("600000", "2023-03-31", "2023-04-28", 12.0, 2.0),
    ])
    pit, _ = build_fin_pit(rows)
    assert pit.set_index("report_date")["superseded"].to_dict() == {"2022-12-31": 1, "2023-03-31": 0}
    panel = pd.DataFrame({"symbol": "600000", "trade_date": ["2023-07-03"]})
    assert asof_fundamentals(panel, pit, ["revenue"])["report_date"].tolist() == ["2023-03-31"]


def test_financial_quality_checks():
    rows = pd.DataFrame([report_row("600000", "2022-12-31", "2023-03-20", -5.0, 1.0, total_assets=200.0)])
    _, issues = build_fin_pit(rows)
    assert {"balance_identity", "negative_revenue"} <= checks(issues)


# ---- 端到端 -------------------------------------------------------------------

@pytest.fixture
def raw_db(tmp_path):
    path = tmp_path / "market.db"
    dates = CALENDAR[:60]
    with SQLiteStorage(path) as db:
        db.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": CALENDAR, "is_open": 1}))
        db.upsert_dataframe("instruments", pd.DataFrame({
            "symbol": ["600000", "000001", "510300"], "name": ["甲", "乙", "ETF"], "market": ["SH", "SZ", "SH"],
            "asset_type": ["stock", "stock", "etf"], "list_date": ["20100104", "20100104", ""],
        }))
        for symbol, base in (("600000", 10.0), ("000001", 20.0), ("510300", 4.0)):
            closes = base * (1 + 0.001 * np.arange(60))
            bars = make_bars(dates, closes).assign(symbol=symbol, turnover_rate=0.01)
            db.upsert_dataframe("daily_bars", bars)
            if symbol != "510300":
                db.upsert_dataframe("adj_factors", pd.DataFrame({"symbol": symbol, "trade_date": dates, "hfq_factor": 1.5}))
                db.upsert_dataframe("valuations", pd.DataFrame({
                    "symbol": symbol, "trade_date": dates[::10], "total_mv": 2e8 * closes[::10] / 1e8, "pb": 1.0, "pe_ttm": 9.0}))
        db.upsert_dataframe("financial_reports", pd.DataFrame([
            report_row("600000", "2020-12-31", "2021-01-20", 100.0, 4e8, equity_attr=1e9),
            report_row("000001", "2020-12-31", "2021-01-20", 50.0, -1e8, equity_attr=2e9),
        ]))
    return path


def test_pipeline_builds_incrementally_and_never_writes_to_raw(raw_db, tmp_path):
    out = tmp_path / "clean.db"
    before = raw_db.read_bytes()
    first = build(raw_db, out, log=lambda _msg: None)
    assert first["symbols_rebuilt"] == 3 and first["daily_rows_written"] == 180 and first["fin_pit_rows"] == 2
    assert raw_db.read_bytes() == before                              # 原始库一个字节都没动
    assert build(raw_db, out, log=lambda _msg: None)["symbols_rebuilt"] == 0     # 没有变化就不重算

    with SQLiteStorage(raw_db) as db:                                 # 只有一只股票来了新数据
        db.upsert_dataframe("daily_bars", make_bars([CALENDAR[60]], [10.7]).assign(symbol="600000"))
        db.upsert_dataframe("adj_factors", pd.DataFrame({"symbol": ["600000"], "trade_date": [CALENDAR[60]], "hfq_factor": [1.5]}))
    third = build(raw_db, out, log=lambda _msg: None)
    assert third["symbols_rebuilt"] == 1 and third["daily_rows_written"] == 1    # 只写新增的那一行

    # 增量更新的结果必须和推倒重来完全一样
    fresh = tmp_path / "fresh.db"
    build(raw_db, fresh, full=True, log=lambda _msg: None)
    dump = "SELECT * FROM daily ORDER BY symbol, trade_date"
    a, b = sqlite3.connect(str(out)), sqlite3.connect(str(fresh))
    assert a.execute(dump).fetchall() == b.execute(dump).fetchall()
    issues = "SELECT dataset, symbol, check_name, severity, detail FROM dq_issues ORDER BY 1, 2, 3, 5"
    assert a.execute(issues).fetchall() == b.execute(issues).fetchall()
    a.close(), b.close()

    conn = sqlite3.connect(str(out))
    assert conn.execute("SELECT COUNT(*) FROM daily").fetchone()[0] == 181
    assert conn.execute("SELECT COUNT(*) FROM daily WHERE symbol='600000' AND total_mv IS NOT NULL").fetchone()[0] == 61
    names = {row[0] for row in conn.execute("SELECT check_name FROM dq_issues")}
    assert {"survivorship_bias", "no_disclosure_table", "stale_last_bar"} <= names
    conn.close()
    text = report(out)
    assert "survivorship_bias" in text and "stock" in text


def test_loader_adjustment_and_point_in_time_valuation(raw_db, tmp_path):
    out = tmp_path / "clean.db"
    build(raw_db, out, log=lambda _msg: None)
    with CleanData(out, raw_db) as data:
        bars = data.bars(["600000", "000001"], adjust="hfq")
        assert len(bars) == 120 and bars["close_adj"].iloc[0] == pytest.approx(bars["close"].iloc[0] * 1.5)
        assert data.bars(adjust="qfq", end=CALENDAR[30])["close_adj"].tolist() == \
            pytest.approx(data.bars(adjust="none", end=CALENDAR[30])["close"].tolist())
        assert data.bars(asset_type="etf")["symbol"].unique().tolist() == ["510300"]
        valued = data.with_valuation(bars)
        early = valued[valued["trade_date"] <= "2021-01-20"]
        assert early["pe_ttm"].isna().all()                           # 年报 1/20 盘后才公布
        later = valued[(valued["trade_date"] > "2021-01-20") & (valued["symbol"] == "600000")]
        assert later["pe_ttm"].tolist() == pytest.approx((later["total_mv"] / 4e8).tolist())
        assert later["pb"].tolist() == pytest.approx((later["total_mv"] / 1e9).tolist())
        loss = valued[(valued["trade_date"] > "2021-01-20") & (valued["symbol"] == "000001")]
        assert loss["pe_ttm"].isna().all() and loss["pb"].notna().all()   # 亏损股没有市盈率
        assert len(data.tradable(bars, min_days_listed=0)) == 120
        assert not data.issues("error").shape[0]


# ---- 披露日采集 ---------------------------------------------------------------

class FakeAk:
    def __init__(self):
        self.calls = []

    def stock_report_disclosure(self, market, period):
        self.calls.append(period)
        if period == "2021三季":
            raise ConnectionError("down")
        return pd.DataFrame({
            "股票代码": ["600000", "1", "000002", "bad"], "股票简称": ["a", "b", "c", "d"],
            "首次预约": pd.to_datetime(["2021-04-28", "2021-04-29", None, "2021-04-30"]),
            "实际披露": pd.to_datetime(["2021-04-27", "2021-04-29", None, "2021-04-30"]),
        })


def test_disclosure_fetch_is_idempotent_and_isolates_failures(tmp_path):
    path = str(tmp_path / "market.db")
    fake = FakeAk()
    failures = disclosure.run(path, start_year=2021, pause=0, ak_module=fake, today=date(2021, 12, 1))
    assert fake.calls == ["2021一季", "2021半年报", "2021三季"] and failures == 1
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT symbol, report_date, disclose_date FROM report_disclosures ORDER BY 2, 1").fetchall()
    # 未披露的、代码不合法的行被丢弃；半年报的披露日早于报告期末，属于来源错误，也丢弃
    assert rows == [("000001", "2021-03-31", "2021-04-29"), ("600000", "2021-03-31", "2021-04-27")]
    fake.calls.clear()
    disclosure.run(path, start_year=2021, refresh_recent=0, pause=0, ak_module=fake, today=date(2021, 12, 1))
    assert fake.calls == ["2021半年报", "2021三季"]                    # 已有的报告期不重复采集
    conn.close()


def test_index_bar_checks():
    from q_platform.clean.pipeline import index_bar_checks

    raw = sqlite3.connect(":memory:")
    raw.execute("CREATE TABLE index_bars (index_code TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, "
                "volume REAL, amount REAL, source TEXT)")
    calendar = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
    raw.executemany("INSERT INTO index_bars (index_code, trade_date, close, source) VALUES (?, ?, ?, ?)",
                    [("000300", "2026-12-01", 100.0, "csindex"), ("000300", "2026-12-03", 101.0, "csindex"),
                     ("000300", "2026-12-04", 130.0, "csindex"), ("399006", "2026-12-01", 50.0, "sina"),
                     ("899050", "2026-12-01", 100.0, "sina"), ("899050", "2026-12-02", 124.7, "sina"),
                     ("899050", "2026-12-03", 110.0, "sina"), ("899050", "2026-12-04", 110.0, "sina")])

    def issue(check, severity, detail, when=None, dataset="universe"):
        return {"check": check, "severity": severity, "detail": detail, "trade_date": when, "dataset": dataset}

    found = {i["check"]: i for i in index_bar_checks(raw, calendar, "2026-12-04", issue)}
    assert found["index_bars_gap"]["trade_date"] == "2026-12-02"          # 区间内缺一天
    assert found["index_bars_jump"]["trade_date"] == "2026-12-04"         # 101 -> 130 不可能
    assert "899050" not in found["index_bars_jump"]["detail"]              # 北证 50 涨 24.7% 在 30% 限制以内
    assert "399006" in found["index_bars_stale"]["detail"]               # 只到 12-01
    assert "000300 2026-12-01~2026-12-04（csindex）" in found["index_bars_coverage"]["detail"]
