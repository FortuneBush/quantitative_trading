"""把股池、因子合成、择时和回测串起来；输出逐日净值、成交、报告，以及最新一期的选股清单。"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from q_platform.factors.library import FACTORS, MarketData, fields_for
from q_platform.factors.selection import CANDIDATES
from q_platform.factors.timing import market_index
from q_platform.strategy import metrics, risk
from q_platform.strategy.backtest import BacktestConfig, BacktestResult, _pick, run_backtest
from q_platform.strategy.cost import CostModel
from q_platform.strategy.library import EXTRA_TRIALS, STEP, STRATEGIES, DrawdownStop, StrategySpec, TimingRule, VolTarget
from q_platform.strategy.signals import Composite, composite, excluded
from q_platform.universe.pool import PoolData, build_pool, rebalance_dates

# 用全收益指数（含分红再投资）：策略和股池等权都按后复权价算，本来就含分红，拿价格指数比会高估超额
BENCHMARKS = {"H00300": "沪深300", "H00852": "中证1000", "H00985": "中证全指"}
TIMING_WARMUP = 65


@dataclass(frozen=True)
class PassRules:
    """留出段（样本外）的晋级门槛：开跑前定好，不看结果改。

    2026-12-22 改严：默认计入滑点；主动收益要显著，并按试过的方案数修正。改动在重跑之前提交。
    """

    min_info_ratio: float = 0.3          # 相对股池等权的信息比率
    min_active_annual: float = 0.0
    max_drawdown: float = -0.45
    min_positive_year_ratio: float = 0.6  # 全区间逐年跑赢股池等权的年份比例
    alpha: float = 0.05                  # 主动收益显著性水平（单侧），对全部试过的方案合计


def trial_count() -> int:
    """看过留出段的方案总数：内置策略 + 登记过的参数变体 + 单因子（方向是看全样本结果定的）。

    selection.CANDIDATES 只在研发段评估过，不算；哪天看了它们 2023 年以后的结果，就登记到 EXTRA_TRIALS。
    """

    return len(STRATEGIES) + len(EXTRA_TRIALS) + len(set(FACTORS) - set(CANDIDATES))


@dataclass
class Outcome:
    spec: StrategySpec
    start: str
    end: str
    dev_end: str
    config: BacktestConfig
    result: BacktestResult
    returns: pd.Series
    benchmarks: pd.DataFrame             # 日期 × 基准的日收益；第一列是股池等权
    weights: pd.DataFrame
    pool_notes: List[str]
    pool_size: float
    summary: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    verdict: str = ""
    reasons: List[str] = field(default_factory=list)
    gate: Dict[str, Any] = field(default_factory=dict)
    screen: Dict[str, float] = field(default_factory=dict)   # 排除条件的统计（没有排除条件时为空）
    targets: Optional[pd.Series] = None                      # 调仓日 -> 仓位规则给出的仓位系数（没有规则时为 None）


def apply_exclusion(m: MarketData, spec: StrategySpec, pool: np.ndarray, rows: Sequence[int], score: np.ndarray) -> Dict[str, float]:
    """按 spec.exclude 把被排除的股票在调仓日的分数改成缺失（就地修改 score），返回每个调仓日的平均情况。

    排除分数只用调仓日当天及以前的数据（和打分用的是同一个 composite）；股池等权基准不受影响。
    """

    if spec.exclude is None:
        return {}
    screen = composite(m, spec.exclude.factors, pool, rows, neutralize_size=True).score
    removed, unscored, members, hit = [], [], [], []
    for r in rows:
        out = excluded(screen[r], pool[r], spec.exclude.fraction)
        ok = pool[r] & np.isfinite(score[r])
        top = np.where(ok)[0][np.argsort(-score[r][ok], kind="stable")[:spec.top_n]]
        hit.append(float(out[top].sum()))
        removed.append(float(out.sum()))
        unscored.append(float((pool[r] & ~np.isfinite(screen[r])).sum()))
        members.append(float(pool[r].sum()))
        score[r, out] = np.nan
    total = max(1.0, float(np.sum(members)))
    return {"removed": float(np.mean(removed)) if rows else 0.0, "removed_share": float(np.sum(removed)) / total,
            "unscored_share": float(np.sum(unscored)) / total, "top_hit": float(np.mean(hit)) if rows else 0.0}


def _screen_note(spec: StrategySpec, screen: Dict[str, float]) -> List[str]:
    if not screen:
        return []
    return ["排除条件：平均每个调仓日排除 {:.0f} 只（股池的 {:.0%}），原本分数最高的 {} 只里有 {:.1f} 只被挡掉；"
            "另有 {:.1%} 的股票算不出排除分数，没有被排除".format(screen["removed"], screen["removed_share"], spec.top_n,
                                                 screen["top_hit"], screen["unscored_share"])]


def _index_returns(data: PoolData, dates: Sequence[str]) -> pd.DataFrame:
    tables = {r[0] for r in data.conn.execute("SELECT name FROM raw.sqlite_master WHERE type = 'table'")}
    out = pd.DataFrame(index=list(dates))
    if "index_bars" not in tables:
        return out
    for code, label in BENCHMARKS.items():
        rows = data.conn.execute("SELECT trade_date, close FROM raw.index_bars WHERE index_code = ? AND trade_date BETWEEN ? "
                                 "AND ? ORDER BY trade_date", (code, dates[0], dates[-1])).fetchall()
        if rows:
            close = pd.Series(dict(rows), dtype="float64").reindex(list(dates))
            out[label] = close.pct_change()
    return out


def run_strategy(data: PoolData, spec: StrategySpec, *, start: str, end: str, capital: float = 1_000_000.0,
                 cost: CostModel = CostModel(), dev_end: str = "2022-12-31", rules: PassRules = PassRules(),
                 delist_recovery: float = 1.0,
                 log: Callable[[str], None] = print) -> Outcome:
    end = min(end, data.last_date)
    calendar = data.calendar
    position = {d: i for i, d in enumerate(calendar)}
    trading = [d for d in calendar if start <= d <= end]
    if len(trading) < 60:
        raise ValueError("{} ~ {} 交易日太少".format(start, end))
    signal_dates = [d for d in rebalance_dates(calendar, trading[0], end, spec.freq) if d < trading[-1]]
    lookback = max(FACTORS[n].lookback for n in spec.factor_names) + max(TIMING_WARMUP, getattr(spec.timing, "warmup", 0))
    first = calendar[max(0, position[trading[0]] - lookback)]
    log("{}：加载 {} ~ {} 行情…".format(spec.name, first, end))
    m = MarketData(data.panel(first, end, fields_for(spec.factor_names, "down_limit")))
    row = {d: i for i, d in enumerate(m.dates)}
    col = {s: i for i, s in enumerate(m.symbols)}

    log("{}：计算 {} 个调仓日的股池…".format(spec.name, len(signal_dates)))
    pool_result = build_pool(data, spec.pool, signal_dates)
    pool = np.zeros(m.present.shape, dtype=bool)
    members = pool_result.members
    if len(members):
        pool[members["trade_date"].map(row).to_numpy(), members["symbol"].map(col).to_numpy()] = True
    rows = [row[d] for d in signal_dates]

    log("{}：合成因子分数…".format(spec.name))
    comp: Composite = composite(m, spec.factors, pool, rows, weighting=spec.weighting, horizon=spec.hold_days,
                                neutralize_size=spec.neutralize_size)
    screen = apply_exclusion(m, spec, pool, rows, comp.score)
    config = BacktestConfig(hold_days=spec.hold_days, tranches=spec.tranches, top_n=spec.top_n, capital=capital,
                            cost=cost, buy_gap_limit=spec.buy_gap_limit, until_next_signal=spec.freq != "D",
                            hold_ratio=spec.hold_ratio, delist_recovery=delist_recovery, exposure_by_count=spec.scale_by_count)
    log("{}：逐日回测…".format(spec.name))
    exposure = None
    if isinstance(spec.timing, DrawdownStop):
        # 止损看的是满仓版自己的净值：先不带仓位规则跑一遍，调仓日只用到当天为止的净值
        shadow = run_backtest(m, comp.score, pool, rows, config, start_row=row[trading[0]]).daily["nav"]
        exposure = risk.stop_exposure(shadow, m.dates, rows, spec.timing)
    elif isinstance(spec.timing, VolTarget):
        exposure = risk.vol_exposure(market_index(m), rows, spec.timing)
    elif isinstance(spec.timing, TimingRule):
        exposure = risk.trend_exposure(market_index(m), rows, spec.timing)
    result = run_backtest(m, comp.score, pool, rows, config, exposure=exposure, start_row=row[trading[0]])
    nav = result.daily["nav"]
    returns = nav.pct_change()
    returns.iloc[0] = nav.iloc[0] / capital - 1.0

    # 基准：股池等权（上一个调仓日的股池成员，收盘到收盘），以及宽基指数
    member_row = np.full(len(m.dates), -1)
    last, signal_set = -1, set(rows)
    for i in range(len(m.dates)):
        member_row[i] = last
        if i in signal_set:
            last = i
    ew = []
    for d in trading:
        i = row[d]
        s = member_row[i]
        if s < 0:
            ew.append(np.nan)
            continue
        r = m.ret[i, pool[s]]
        r = r[np.isfinite(r)]
        ew.append(float(np.clip(r, -0.5, 1.0).mean()) if len(r) else 0.0)
    benchmarks = pd.DataFrame({"股池等权": ew}, index=trading).join(_index_returns(data, trading))

    outcome = Outcome(spec, trading[0], trading[-1], dev_end, config, result, returns, benchmarks, comp.weights,
                      pool_result.notes + comp.notes + _screen_note(spec, screen), float(pool_result.diagnostics["final"].mean()),
                      screen=screen, targets=None if exposure is None else pd.Series({m.dates[r]: exposure[r] for r in rows}))
    _summarize(outcome, rules)
    return outcome


def _summarize(o: Outcome, rules: PassRules) -> None:
    segments = {"全区间": (o.start, o.end), "研发段": (o.start, o.dev_end), "留出段": (_after(o.dev_end), o.end)}
    for label, (a, b) in segments.items():
        r = o.returns.loc[a:b]
        if len(r) < 30:
            continue
        stats = metrics.performance(r)
        bench = o.benchmarks.loc[a:b]
        for name in bench.columns:
            rel = metrics.relative(r, bench[name])
            if rel:
                stats["vs " + name] = rel
        daily = o.result.daily.loc[a:b]
        stats["turnover"] = metrics.turnover(daily)
        stats["cost_drag"] = metrics.cost_drag(daily)
        stats["avg_exposure"] = float(daily["exposure"].mean())
        stats["avg_positions"] = float(daily["positions"].mean())
        o.summary[label] = stats
    hold = o.summary.get("留出段", {})
    rel = hold.get("vs 股池等权", {})
    reasons = []
    trials = trial_count()
    need = metrics.critical_t(trials, rules.alpha)
    o.gate = dict(asdict(rules), trials=trials, critical_t=need)
    if not hold:
        reasons.append("没有留出段（结束日早于 {}）".format(o.dev_end))
    else:
        if rel.get("info_ratio", float("-inf")) < rules.min_info_ratio:
            reasons.append("留出段相对股池等权信息比率 {:.2f} < {}".format(rel.get("info_ratio", float("nan")),
                                                                     rules.min_info_ratio))
        if rel.get("active_annual", float("-inf")) <= rules.min_active_annual:
            reasons.append("留出段主动收益 {:.1%} ≤ {:.0%}".format(rel.get("active_annual", float("nan")),
                                                              rules.min_active_annual))
        t = rel.get("t_stat", float("nan"))
        if not t >= need:                                          # 算不出来（NaN）也算没过
            reasons.append("留出段主动收益不显著：t 值 {:.2f} < {:.2f}（按试过 {} 个方案修正）".format(t, need, trials))
        if hold.get("max_drawdown", 0) < rules.max_drawdown:
            reasons.append("留出段最大回撤 {:.1%} 超过 {:.0%}".format(hold["max_drawdown"], rules.max_drawdown))
    years = metrics.yearly(o.returns, o.benchmarks[["股池等权"]])
    if len(years):
        ratio = float((years["excess"] > 0).mean())
        if ratio < rules.min_positive_year_ratio:
            reasons.append("跑赢股池等权的年份 {:.0%} < {:.0%}".format(ratio, rules.min_positive_year_ratio))
    o.verdict = "通过" if not reasons else "未通过"
    o.reasons = reasons


def _after(day: str) -> str:
    return (pd.Timestamp(day) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")


# ---- 报告 ------------------------------------------------------------------------------

def _pct(x: Optional[float], digits: int = 1) -> str:
    if x is None or not isinstance(x, (int, float)) or not math.isfinite(x):
        return "—"
    return "{:+.{}f}%".format(x * 100, digits)


def _num(x: Optional[float], digits: int = 2) -> str:
    if x is None or not isinstance(x, (int, float)) or not math.isfinite(x):
        return "—"
    return "{:.{}f}".format(x, digits)


def report(o: Outcome) -> str:
    s = o.spec
    lines = ["# {}（{}）".format(s.label, s.name), "", s.description, "",
             "- 区间：{} ~ {}；研发段到 {}，之后为留出段".format(o.start, o.end, o.dev_end),
             "- " + s.describe().replace("；", "\n- "),
             "- 初始资金 {:,.0f} 元；成本：{}".format(o.config.capital, o.config.cost.describe()),
             "- 股池平均 {:.0f} 只".format(o.pool_size),
             "- 结论：**{}**{}".format(o.verdict, "" if not o.reasons else "（" + "；".join(o.reasons) + "）"), ""]
    lines += ["## 绩效", "", "| 指标 | " + " | ".join(o.summary) + " |", "| --- |" + " ---: |" * len(o.summary)]
    rows = [("年化收益", "annual_return", _pct), ("年化波动", "annual_vol", _pct), ("夏普", "sharpe", _num),
            ("最大回撤", "max_drawdown", _pct), ("卡玛", "calmar", _num), ("累计收益", "total_return", _pct),
            ("年化换手（单边）", "turnover", lambda x: _num(x, 1) + " 倍" if x == x else "—"),
            ("成本拖累（年化）", "cost_drag", _pct), ("平均仓位", "avg_exposure", lambda x: _pct(x, 0).lstrip("+")),
            ("平均持股数", "avg_positions", lambda x: _num(x, 1))]
    for label, key, fmt in rows:
        lines.append("| {} | {} |".format(label, " | ".join(fmt(v.get(key)) for v in o.summary.values())))
    for bench in o.benchmarks.columns:
        key = "vs " + bench
        if any(key in v for v in o.summary.values()):
            lines.append("| 相对{} 超额年化 | {} |".format(bench, " | ".join(
                _pct(v.get(key, {}).get("excess_annual")) for v in o.summary.values())))
            lines.append("| 相对{} 信息比率 | {} |".format(bench, " | ".join(
                _num(v.get(key, {}).get("info_ratio")) for v in o.summary.values())))
            lines.append("| 相对{} t 值 | {} |".format(bench, " | ".join(
                _num(v.get(key, {}).get("t_stat")) for v in o.summary.values())))
    dd = metrics.max_drawdown_period(o.returns)
    if dd:
        lines += ["", "最大回撤：{} 见顶，{} 见底，{}。".format(dd["peak"], dd["trough"],
                                                      "尚未修复" if dd["recovered"] == "未修复" else dd["recovered"] + " 修复")]
    years = metrics.yearly(o.returns, o.benchmarks)
    lines += ["", "## 逐年收益", "", "| 年份 | 策略 | " + " | ".join(o.benchmarks.columns) + " | 超额（相对股池等权） |",
              "| --- |" + " ---: |" * (len(o.benchmarks.columns) + 2)]
    for year, r in years.iterrows():
        lines.append("| {} | {} | {} | {} |".format(year, _pct(r["strategy"]), " | ".join(
            _pct(r[c]) for c in o.benchmarks.columns), _pct(r.get("excess"))))
    if s.weighting == "ic" and len(o.weights.dropna()):
        w = o.weights.dropna()
        lines += ["", "## 滚动 IC 权重（含方向）", "", "| 因子 | 平均权重 | 为正的期数占比 |", "| --- | ---: | ---: |"]
        for name in w.columns:
            lines.append("| {} | {:+.2f} | {:.0%} |".format(name, w[name].mean(), (w[name] > 0).mean()))
    sig = o.result.signals
    notes = list(o.result.notes) + list(o.pool_notes)
    if len(sig):
        notes.append("平均每次选出 {:.1f} 只、实际持有 {:.1f} 只，其中 {:.1f} 只是上一笔续持（整手、现金不足或买不进时少买）".format(
            sig["picked"].mean(), sig["held"].mean(), sig["carried"].mean()))
    if notes:
        lines += ["", "## 提示", ""] + ["- " + n for n in notes]
    lines += ["", "沪深 300、中证 1000、中证全指是全收益指数（含分红）。",
              "回测是日线近似：按开盘价加固定滑点成交，不按成交量模拟冲击；只用于研究，不构成投资建议。"]
    return "\n".join(lines) + "\n"


def save(o: Outcome, out_dir: Path) -> Dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    nav = (1.0 + o.returns.fillna(0.0)).cumprod().rename("strategy").to_frame()
    for name in o.benchmarks.columns:
        nav[name] = (1.0 + o.benchmarks[name].fillna(0.0)).cumprod()
    nav = nav.join(o.result.daily[["exposure", "positions", "cash"]])
    paths = {"report": out_dir / "report.md", "nav": out_dir / "nav.csv", "trades": out_dir / "trades.csv",
             "summary": out_dir / "summary.json"}
    paths["report"].write_text(report(o), encoding="utf-8")
    nav.to_csv(paths["nav"], index_label="date", float_format="%.6f")
    o.result.trades.to_csv(paths["trades"], index=False, float_format="%.4f")
    paths["summary"].write_text(json.dumps({
        "strategy": o.spec.name, "label": o.spec.label, "start": o.start, "end": o.end, "dev_end": o.dev_end,
        "verdict": o.verdict, "reasons": o.reasons, "capital": o.config.capital,
        "cost": o.config.cost.describe(), "gate": _jsonable(o.gate),
        "summary": _jsonable(o.summary)}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {k: str(v) for k, v in paths.items()}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (np.floating, np.integer)):
        return _jsonable(value.item())
    return value


def compare(outcomes: Sequence[Outcome]) -> str:
    """多个策略的一张对比表（全区间与留出段）。"""

    return compare_saved([{"strategy": o.spec.name, "label": o.spec.label, "verdict": o.verdict, "summary": o.summary} for o in outcomes])


def compare_saved(results: Sequence[Dict[str, Any]]) -> str:
    """同一张表，从各策略的 summary.json 生成（分开并行跑时用）。"""

    lines = ["| 策略 | 结论 | 全区间年化 | 全区间夏普 | 最大回撤 | 留出段年化 | 留出段超额（股池等权） | 留出段信息比率 | 留出段 t 值 | 年化换手 | 成本拖累 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for o in results:
        full, hold = o["summary"].get("全区间", {}), o["summary"].get("留出段", {})
        rel = hold.get("vs 股池等权", {})
        lines.append("| {}（{}） | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            o["label"], o["strategy"], o["verdict"], _pct(full.get("annual_return")), _num(full.get("sharpe")),
            _pct(full.get("max_drawdown")), _pct(hold.get("annual_return")), _pct(rel.get("excess_annual")),
            _num(rel.get("info_ratio")), _num(rel.get("t_stat")), _num(full.get("turnover"), 1), _pct(full.get("cost_drag"))))
    return "\n".join(lines) + "\n"


# ---- 最新一期选股 -----------------------------------------------------------------------

def score_on(data: PoolData, spec: StrategySpec, day: str):
    """某个交易日收盘后的股池与分数，只加载当天及以前的数据。返回 (行情, 当天行号, 股池, 分数)。"""

    calendar = data.calendar
    position = {d: i for i, d in enumerate(calendar)}
    history = 60 if spec.weighting == "fixed" else 400
    lookback = max(FACTORS[n].lookback for n in spec.factor_names) + TIMING_WARMUP + history
    first = calendar[max(0, position[day] - lookback)]
    m = MarketData(data.panel(first, day, fields_for(spec.factor_names, "down_limit")))
    row = {d: i for i, d in enumerate(m.dates)}
    col = {s: i for i, s in enumerate(m.symbols)}
    if spec.weighting == "ic":
        dates = [d for d in rebalance_dates(calendar, m.dates[0], day, spec.freq)][-80:]
        if dates[-1] != day:
            dates.append(day)
    else:
        dates = [day]
    pool_result = build_pool(data, spec.pool, dates)
    pool = np.zeros(m.present.shape, dtype=bool)
    members = pool_result.members
    if len(members):
        pool[members["trade_date"].map(row).to_numpy(), members["symbol"].map(col).to_numpy()] = True
    comp = composite(m, spec.factors, pool, [row[d] for d in dates], weighting=spec.weighting, horizon=spec.hold_days,
                     neutralize_size=spec.neutralize_size)
    apply_exclusion(m, spec, pool, [row[day]], comp.score)
    return m, row[day], pool[row[day]], comp.score[row[day]]


def latest_picks(data: PoolData, spec: StrategySpec, day: Optional[str] = None,
                 held: Sequence[str] = ()) -> pd.DataFrame:
    """某个交易日收盘后（默认最新一天）的选股清单：下一个交易日开盘买入的候选。

    held：手里已有的股票；策略带持仓缓冲时，排名还够的继续持有，其余列在 attrs["sell"] 里。
    """

    day = day or data.last_date
    m, r, members, score = score_on(data, spec, day)
    col = {s: i for i, s in enumerate(m.symbols)}
    ok = members & np.isfinite(score)
    n = int(ok.sum())
    held_cols = [col[s] for s in held if s in col]
    order = _pick(score, ok, spec.top_n, 0.2, held_cols, spec.hold_ratio)
    close = m.panel.values["close"][r]
    frame = pd.DataFrame({"rank": np.arange(1, len(order) + 1), "symbol": [m.symbols[c] for c in order],
                          "score": score[order], "close": close[order]})
    for name, _ in spec.factors:
        frame[name] = FACTORS[name].compute(m)[r, order]
    frame.insert(2, "action", ["继续持有" if s in set(held) else "买入" for s in frame["symbol"]])
    frame.attrs["day"] = day
    frame.attrs["sell"] = [s for s in held if s not in set(frame["symbol"])]
    frame.attrs["pool"] = n
    return frame
