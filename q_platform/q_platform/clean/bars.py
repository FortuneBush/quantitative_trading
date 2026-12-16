"""日线清洗：由不复权行情 + 后复权因子，逐只证券计算派生字段并记录质量问题。

输入是原始库里一只证券的全部日线（按日期升序，已左连接复权因子），输出是与
"实际有成交的交易日"一一对应的派生表。原始数据不做任何修改。

派生字段的含义见 ``DERIVED_COLUMNS``；质量标记见 ``FLAG_*``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.clean import rules
from q_platform.clean.adjust import adjusted_returns, ex_right_pre_close

# 行级质量标记（按位）。派生表的 flag 列为 0 表示这一行没有发现问题。
FLAG_OHLC = 1          # 最高/最低价与开收盘价矛盾
FLAG_VWAP = 2          # 成交额/成交量 落在当日价格区间之外（单位或数据错误）
FLAG_JUMP = 4          # 连续交易日的复权涨跌幅超出涨跌幅限制，且无法用新股、停牌解释
FLAG_FACTOR = 8        # 复权因子不是来源原值（前向填充、假定为 1 或由价格估算）
FLAG_NO_FLOAT = 16     # 缺少流通股本，流通市值和换手率为空

# 复权因子来源
FACTOR_SOURCE, FACTOR_FILLED, FACTOR_ASSUMED, FACTOR_ESTIMATED = 0, 1, 2, 3

# 风险警示（ST）状态来源
ST_SOURCE = 0      # 时点数据（原始库 st_periods 表，在 st_coverage 覆盖的日期内）
ST_INFERRED = 1    # 由 5% 涨跌停行为推断，只用当天及以前的数据
ST_UNKNOWN = 2     # 没有任何依据，按"不是 ST"处理

DERIVED_COLUMNS = (
    "symbol", "trade_date",
    "adj_factor",    # 后复权因子（已校验 / 补齐）；后复权价 = 不复权价 × adj_factor
    "factor_src",    # 0 来源原值 1 前向填充 2 无因子、假定为 1 3 由价格跳变估算（ETF 份额折算）
    "pre_close",     # 除权后的前收盘价（不复权口径），涨跌幅和涨跌停价的基准
    "ret",           # 相对上一个成交日的复权收益率；停牌复牌时是跨停牌区间的收益
    "gap_days",      # 与上一个成交日之间缺失的交易日数（停牌天数），正常为 0
    "days_listed",   # 上市以来的自然日数
    "limit_pct",     # 当日适用的涨跌幅比例；新股无涨跌幅限制期间为空
    "up_limit", "down_limit",   # 涨停价、跌停价
    "limit_state",   # 收盘 1 涨停 / -1 跌停 / 0 未触及；无涨跌幅限制时为空
    "one_word",      # 一字板：全天只有一个价格且封在涨跌停上（买不进或卖不出）
    "st_like",       # 当天收盘后已知的风险警示状态（1 = ST/*ST），只用当天及以前的信息；来源见 st_src
    "st_src",        # 0 时点数据 1 由涨跌停行为推断 2 未知（按非 ST 处理）
    "float_share",   # 流通股本（除权日已对齐）
    "float_mv",      # 流通市值（元）= 收盘价 × 流通股本
    "turnover",      # 换手率（小数）= 成交量 / 流通股本
    "flag",          # 行级质量标记，见 FLAG_*
)

_SPLIT_UP, _SPLIT_DOWN = 1.43, 0.70   # ETF 相邻两日收盘价之比超出这个范围，只可能是份额折算
_CENT = 0.0051


def _issue(symbol: str, check: str, severity: str, detail: str, trade_date: Optional[str] = None,
           dataset: str = "daily_bars") -> Dict[str, Any]:
    return {"dataset": dataset, "symbol": symbol, "trade_date": trade_date, "check": check,
            "severity": severity, "detail": detail}


def _trailing_sum(values: np.ndarray, window: int) -> np.ndarray:
    """截至每一行（含当行）最近 window 行的和。只向后看，不会用到之后的数据。"""

    return pd.Series(values.astype("float64")).rolling(window, min_periods=1).sum().to_numpy()


def st_status(dates: np.ndarray, inferred: np.ndarray, inferable: np.ndarray,
              periods: Sequence[Tuple[str, str]] = (), coverage: Sequence[Tuple[str, str]] = ()) -> Tuple[np.ndarray, np.ndarray]:
    """合成每个成交日的 ST 状态和来源。优先级：时点数据 > 推断 > 未知。

    periods:  ST 区间 [(start, end)]，两端都含；end 为空表示至今。
    coverage: 时点数据覆盖的区间 [(start, end)]；覆盖范围内、又不在任何 ST 区间里的日子才算"确认不是 ST"。
    """

    st = np.where(inferable, inferred, 0).astype("int64")
    src = np.where(inferable, ST_INFERRED, ST_UNKNOWN).astype("int64")
    for start, end in coverage:
        mask = (dates >= start) & (dates <= (end or "9999-12-31"))
        st[mask] = 0
        src[mask] = ST_SOURCE
    for start, end in periods:
        mask = (dates >= start) & (dates <= (end or "9999-12-31")) & (src == ST_SOURCE)
        st[mask] = 1
    return st, src


def align_float_share(shares: np.ndarray, factor: np.ndarray) -> Tuple[np.ndarray, int]:
    """把送转股导致的流通股本变化对齐到除权日。

    来源（新浪）的流通股本常常在除权日之后一两个交易日才更新，导致除权日当天
    "价格已经除权、股本还是旧的"，流通市值凭空少一截。这里在除权日之后 3 个交易日内
    寻找与送转比例吻合的股本跳变，把它提前到除权日。返回（修正后的股本, 修正次数）。
    """

    out = shares.astype("float64").copy()
    fixed = 0
    n = len(out)
    if n < 2:
        return out, fixed
    with np.errstate(divide="ignore", invalid="ignore"):
        growth = factor[1:] / factor[:-1]
    for i in np.where(growth > 1.03)[0] + 1:           # i 是除权日
        if not (np.isfinite(out[i]) and np.isfinite(out[i - 1])) or out[i] != out[i - 1]:
            continue
        g = growth[i - 1]
        for j in range(i + 1, min(i + 4, n)):
            if not np.isfinite(out[j]) or out[j - 1] <= 0:
                break
            ratio = out[j] / out[j - 1]
            if ratio == 1.0:
                continue
            # 送转比例不会超过因子的变化（因子还包含现金分红），也不会比它小太多
            if ratio > 1.03 and g * 0.88 <= ratio <= g * 1.01:
                out[i:j] = out[j]
                fixed += 1
            break
    return out, fixed


def derive_daily(
    bars: pd.DataFrame,
    *,
    symbol: str,
    asset_type: str,
    list_date: Optional[str],
    calendar_index: Mapping[str, int],
    st_periods: Sequence[Tuple[str, str]] = (),
    st_coverage: Sequence[Tuple[str, str]] = (),
) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    """清洗一只证券的日线。

    bars: 列 ``trade_date, open, high, low, close, volume, amount, outstanding_share,
          hfq_factor``，按日期升序。``hfq_factor`` 允许为空。
    list_date: ISO 日期或空。
    calendar_index: 交易日 -> 序号，用来计算停牌天数。
    st_periods / st_coverage: 原始库里的时点 ST 数据（见 st_status）。没有时点数据的日子，
               主板在 5% 涨跌幅时期（rules.ST_LIMIT_END 之前）按涨跌停行为推断，其余记为未知。
    返回（派生表, 质量问题列表）。
    """

    issues: List[Dict[str, Any]] = []
    is_stock = asset_type == "stock"
    if bars.empty:
        issues.append(_issue(symbol, "no_bars", "error", "原始库中没有任何日线"))
        return pd.DataFrame(columns=DERIVED_COLUMNS), issues

    data = bars.reset_index(drop=True)
    numeric = ["open", "high", "low", "close", "volume", "amount", "outstanding_share", "hfq_factor"]
    for column in numeric:
        if column not in data.columns:
            data[column] = np.nan
    values = {c: pd.to_numeric(data[c], errors="coerce").to_numpy(dtype="float64") for c in numeric}
    dates = data["trade_date"].astype(str).to_numpy()

    # ---- 1. 剔除不是真实成交的行 -------------------------------------------
    off_calendar = np.array([d not in calendar_index for d in dates])
    if off_calendar.any():
        issues.append(_issue(symbol, "off_calendar", "error",
                             "{} 行的日期不在交易日历中，已剔除".format(int(off_calendar.sum())), dates[off_calendar][0]))
    prices_ok = np.isfinite(values["close"]) & (values["close"] > 0)
    bad_price = ~prices_ok
    if bad_price.any():
        issues.append(_issue(symbol, "bad_close", "error",
                             "{} 行收盘价为空或非正，已剔除".format(int(bad_price.sum())), dates[bad_price][0]))
    # 成交量为 0 的行是来源在停牌日写入的占位（价格沿用上一日或为 0），不是真实成交。
    placeholder = prices_ok & ~(values["volume"] > 0)
    if placeholder.any():
        issues.append(_issue(symbol, "zero_volume_placeholder", "info",
                             "{} 行成交量为 0（停牌占位），按停牌处理".format(int(placeholder.sum())),
                             dates[placeholder][0]))
    keep = ~(off_calendar | bad_price | placeholder)
    if not keep.any():
        issues.append(_issue(symbol, "no_bars", "error", "没有任何有效成交日"))
        return pd.DataFrame(columns=DERIVED_COLUMNS), issues
    dates = dates[keep]
    values = {c: v[keep] for c, v in values.items()}
    n = len(dates)
    open_, high, low, close = values["open"], values["high"], values["low"], values["close"]
    volume, amount = values["volume"], values["amount"]
    flag = np.zeros(n, dtype="int64")

    # ---- 2. 价格自洽性 ------------------------------------------------------
    ohlc_bad = ~(np.isfinite(open_) & np.isfinite(high) & np.isfinite(low)) | (open_ <= 0) | (low <= 0) \
        | (high < np.maximum(open_, close) - 1e-9) | (low > np.minimum(open_, close) + 1e-9)
    if ohlc_bad.any():
        flag[ohlc_bad] |= FLAG_OHLC
        issues.append(_issue(symbol, "ohlc_inconsistent", "warn",
                             "{} 行开高低收互相矛盾".format(int(ohlc_bad.sum())), dates[ohlc_bad][0]))
    with np.errstate(divide="ignore", invalid="ignore"):
        vwap = amount / volume
    vwap_bad = np.isfinite(vwap) & (amount > 0) & ((vwap < low * 0.97) | (vwap > high * 1.03))
    if vwap_bad.any():
        flag[vwap_bad] |= FLAG_VWAP
        issues.append(_issue(symbol, "vwap_out_of_range", "warn" if vwap_bad.mean() > 0.01 else "info",
                             "{} 行成交均价不在当日价格区间内（{} ~ {}）".format(
                                 int(vwap_bad.sum()), dates[vwap_bad][0], dates[vwap_bad][-1]), dates[vwap_bad][0]))

    # ---- 3. 停牌缺口 --------------------------------------------------------
    position = np.array([calendar_index[d] for d in dates], dtype="int64")
    gap = np.zeros(n, dtype="int64")
    gap[1:] = np.diff(position) - 1

    # ---- 4. 复权因子 --------------------------------------------------------
    factor = values["hfq_factor"].copy()
    factor[~(factor > 0)] = np.nan
    factor_src = np.full(n, FACTOR_SOURCE, dtype="int64")
    missing = ~np.isfinite(factor)
    estimated_days = np.zeros(n, dtype=bool)
    if is_stock:
        if missing.all():
            factor[:] = 1.0
            factor_src[:] = FACTOR_ASSUMED
            issues.append(_issue(symbol, "no_adj_factor", "warn",
                                 "来源没有提供复权因子，全部按 1 处理（若有分红送股，收益率会失真）",
                                 dataset="adj_factors"))
        elif missing.any():
            filled = pd.Series(factor).ffill().bfill().to_numpy()
            factor_src[missing] = FACTOR_FILLED
            issues.append(_issue(symbol, "adj_factor_filled", "warn",
                                 "{} 个成交日缺复权因子，已用相邻值填充".format(int(missing.sum())),
                                 dates[missing][0], dataset="adj_factors"))
            factor = filled
    else:
        # ETF 没有复权因子。现金分红很小，忽略；份额折算（拆分 / 合并）会让价格跳变数倍，
        # 这里按价格跳变估算折算比例，使折算日的复权收益率为 0，并把当日收益率置空。
        factor[:] = 1.0
        factor_src[:] = FACTOR_ASSUMED
        if n > 1:
            ratio = close[1:] / close[:-1]
            split = np.where((ratio > _SPLIT_UP) | (ratio < _SPLIT_DOWN))[0] + 1
            if len(split):
                step = np.ones(n)
                step[split] = close[split - 1] / close[split]
                factor = np.cumprod(step)
                estimated_days[split] = True
                factor_src[split[0]:] = FACTOR_ESTIMATED
                issues.append(_issue(symbol, "etf_split_estimated", "info",
                                     "按价格跳变识别出 {} 次份额折算：{}".format(len(split), "、".join(dates[split][:6])),
                                     dates[split[0]], dataset="adj_factors"))
    flag[factor_src != FACTOR_SOURCE] |= FLAG_FACTOR if is_stock else 0

    pre_close = ex_right_pre_close(close, factor)
    ret = adjusted_returns(close, factor)
    ret[estimated_days] = np.nan

    if is_stock and n > 1:
        change = factor[1:] / factor[:-1]
        decreased = np.where(change < 1 - 1e-9)[0] + 1
        if len(decreased):
            issues.append(_issue(symbol, "adj_factor_decrease", "info",
                                 "复权因子在 {} 下降（缩股或来源重置），复权收益率为 {:+.1%}".format(
                                     dates[decreased[0]], ret[decreased[0]]), dates[decreased[0]], dataset="adj_factors"))

    # ---- 5. 上市天数与新股窗口 ----------------------------------------------
    listed = None
    if list_date and len(str(list_date)) >= 8:
        text = str(list_date).replace("-", "")
        listed = "{}-{}-{}".format(text[:4], text[4:6], text[6:8])
    days_listed = np.full(n, np.nan)
    if listed:
        days_listed = (pd.to_datetime(pd.Series(dates)) - pd.Timestamp(listed)).dt.days.to_numpy(dtype="float64")
        if (days_listed < 0).any():
            issues.append(_issue(symbol, "bars_before_listing", "warn",
                                 "{} 行早于上市日 {}".format(int((days_listed < 0).sum()), listed), dates[0],
                                 dataset="instruments"))
    board = rules.board_of(symbol) if is_stock else rules.OTHER
    ipo_window = np.zeros(n, dtype=bool)
    if is_stock and listed and dates[0] <= listed:
        ipo_window[: rules.ipo_free_days(board, listed)] = True
    elif is_stock and listed and listed >= min(calendar_index) and dates[0] > listed:
        issues.append(_issue(symbol, "missing_head", "warn", "首个成交日 {} 晚于上市日 {}".format(dates[0], listed), dates[0]))

    # ---- 6. 涨跌停 ----------------------------------------------------------
    limit_pct = np.full(n, np.nan)
    up_limit = np.full(n, np.nan)
    down_limit = np.full(n, np.nan)
    limit_state = np.full(n, np.nan)
    one_word = np.zeros(n, dtype="int64")
    st_like = np.zeros(n, dtype="int64")
    st_src = np.full(n, ST_UNKNOWN, dtype="int64")
    jump = overshoot = np.zeros(n, dtype=bool)
    if is_stock:
        base = rules.round_price(pre_close)
        board_pct = np.array([rules.board_limit(board, d) or np.nan for d in dates], dtype="float64")
        with np.errstate(invalid="ignore", divide="ignore"):
            tick_tol = _CENT / base
            abs_ret = np.abs(ret)
            st_era = dates < rules.ST_LIMIT_END          # 主板 ST 仍适用 5% 涨跌幅的时期
            inferred = np.zeros(n, dtype="int64")
            inferable = np.zeros(n, dtype=bool)
            if board in (rules.SH_MAIN, rules.SZ_MAIN) and st_era.any():
                m = int(st_era.sum())                    # 日期升序，前 m 行属于 5% 时期
                up5, down5 = rules.limit_prices(base[:m], rules.ST_LIMIT)
                hit5 = ((np.abs(close[:m] - up5) < _CENT) & (high[:m] <= close[:m] + _CENT)) | \
                       ((np.abs(close[:m] - down5) < _CENT) & (low[:m] >= close[:m] - _CENT))
                hit5 &= np.isfinite(base[:m]) & ~ipo_window[:m]
                exceed5 = np.isfinite(abs_ret[:m]) & (abs_ret[:m] > rules.ST_LIMIT + tick_tol[:m] + 1e-4)
                # 风险警示股的特征：最近一段时间涨跌幅从不超过 5%，且多次恰好封在 5% 的价位上。
                # 窗口只向后看：某天的判断不能依赖之后的走势，否则股池会带上未来信息。
                regime = (_trailing_sum(exceed5, 21) == 0) & (_trailing_sum(hit5, 121) >= 2)
                inferred[:m] = regime.astype("int64")
                inferable[:m] = True
            st_like, st_src = st_status(dates, inferred, inferable, st_periods, st_coverage)
            limit_pct = np.where((st_like == 1) & st_era & (board in (rules.SH_MAIN, rules.SZ_MAIN)),
                                 rules.ST_LIMIT, board_pct)
            limit_pct[ipo_window | ~np.isfinite(base)] = np.nan
            up_limit, down_limit = rules.limit_prices(base, limit_pct)
            has_limit = np.isfinite(limit_pct)
            at_up = has_limit & (close >= up_limit - _CENT)
            at_down = has_limit & (close <= down_limit + _CENT)
            limit_state = np.where(has_limit, 0.0, np.nan)
            limit_state[at_up] = 1.0
            limit_state[at_down] = -1.0
            one_word = ((at_up | at_down) & (high - low < _CENT)).astype("int64")
            # 连续交易日、非新股，涨跌幅却超出板块上限：复权因子缺失或行情错误的信号。
            excess = np.where(np.isfinite(abs_ret) & (gap == 0) & ~ipo_window & np.isfinite(board_pct),
                              abs_ret - board_pct - tick_tol, -1.0)
            jump = excess > 0.02
            # 只超出一点点：多半是来源的收盘价差了几分钱，或除权参考价与因子推算值的取整差异。
            overshoot = (excess > 0.002) & ~jump
    if jump.any():
        flag[jump] |= FLAG_JUMP
        worst = int(np.nanargmax(np.where(jump, np.abs(ret), np.nan)))
        issues.append(_issue(symbol, "return_exceeds_limit", "error",
                             "{} 个连续交易日的复权涨跌幅超出涨跌幅限制，最大 {:+.1%}（{}）".format(
                                 int(jump.sum()), ret[worst], dates[worst]), dates[jump][0]))
    if overshoot.any():
        issues.append(_issue(symbol, "limit_overshoot", "info",
                             "{} 个交易日的涨跌幅略超涨跌停幅度（{:+.2%}，{}），价格或复权因子有细微误差".format(
                                 int(overshoot.sum()), ret[overshoot][0], dates[overshoot][0]), dates[overshoot][0]))

    # ---- 7. 流通股本、流通市值、换手率 ---------------------------------------
    float_share = values["outstanding_share"].copy()
    float_share[~(float_share > 0)] = np.nan
    if is_stock:
        float_share, realigned = align_float_share(float_share, factor)
        if realigned:
            issues.append(_issue(symbol, "float_share_realigned", "info",
                                 "{} 次送转股的流通股本变化被对齐到除权日".format(realigned)))
        no_float = ~np.isfinite(float_share)
        flag[no_float] |= FLAG_NO_FLOAT
        if no_float.any():
            issues.append(_issue(symbol, "float_share_missing", "info" if no_float.all() else "warn",
                                 "{} / {} 个成交日缺流通股本".format(int(no_float.sum()), n), dates[no_float][0]))
    with np.errstate(invalid="ignore", divide="ignore"):
        float_mv = close * float_share
        turnover = volume / float_share
    if is_stock:
        over = np.isfinite(turnover) & (turnover > 1.0)
        if over.any():
            issues.append(_issue(symbol, "turnover_above_one", "warn",
                                 "{} 个成交日换手率超过 100%（流通股本可能有误）".format(int(over.sum())), dates[over][0]))

    result = pd.DataFrame({
        "symbol": symbol, "trade_date": dates,
        "adj_factor": factor, "factor_src": factor_src,
        "pre_close": np.round(pre_close, 4), "ret": ret, "gap_days": gap,
        "days_listed": days_listed, "limit_pct": limit_pct,
        "up_limit": up_limit, "down_limit": down_limit,
        "limit_state": limit_state, "one_word": one_word, "st_like": st_like, "st_src": st_src,
        "float_share": float_share, "float_mv": float_mv, "turnover": turnover,
        "flag": flag,
    }, columns=list(DERIVED_COLUMNS))
    return result, issues
