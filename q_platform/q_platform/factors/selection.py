"""质量 / 估值 / 分红因子的筛选：规则写在这里，先提交、后运行，不按结果修改。

    python -m q_platform.factors select                   # 只用研发段（2015-2022），不碰 2023 年以后

规则（2026-12-22 定，运行之前提交）：

1. 候选只有 5 个，方向事先按经济含义定为"越大越好"，不看数据决定方向；
2. 每月最后一个交易日出信号、次日开盘买入、持有 20 个交易日；股池同策略默认股池；因子先对流通市值做中性化；
3. 月度 IC 均值为正，Newey-West t 值（滞后 3 期）达到按 5 个候选修正后的单侧 5% 水平；
4. 8 个年份里至少 6 年 IC 为正；
5. 最好的一组扣掉成本后仍跑赢股池（来回一次按 0.4%）；
6. 去掉"之后发过会计差错更正公告"的（公司, 日期）再算一遍，仍满足第 3 条，且 IC 不低于原来的 2/3；
7. 入选的两两截面相关高于 0.7 时，只留 t 值高的。

入选因子组成两个候选组合（见 candidates），只在研发段回测，取相对股池等权信息比率高的一个；
不到 0.3 就到此为止。只有这一个组合会看一次留出段，按 strategy.runner.PassRules 判定。
"""

from __future__ import annotations

import math
from concurrent.futures import ProcessPoolExecutor
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.factors.evaluate import forward_returns, period_records, standardize, summarize
from q_platform.factors.library import FACTORS, MarketData, fields_for, log_float_mv
from q_platform.universe.pool import PoolData, build_pool, rebalance_dates

CANDIDATES: Tuple[str, ...] = ("roe_ttm", "cash_quality", "ep_ttm", "bp", "div_yield_12m")
YEARS = tuple(range(2015, 2023))
DEV_END = "2022-11-30"             # 最后一次信号：持有期要在 2022 年内结束，不能用到 2023 年的价格
HORIZON = 20
NW_LAGS = 3
MIN_POSITIVE_YEARS = 6
ROUND_TRIP_COST = 0.004            # 佣金 + 印花税 + 两边滑点
MIN_KEPT_IC = 2.0 / 3.0
MAX_CORRELATION = 0.7
MIN_DEV_INFO_RATIO = 0.3


def newey_west_t(x: Sequence[float], lags: int = NW_LAGS) -> float:
    """均值的 t 值，允许相邻几期相关。慢变因子的月度 IC 往往连着几个月同号，普通 t 值会偏高。"""

    x = np.asarray([v for v in x if np.isfinite(v)], dtype="float64")
    n = len(x)
    if n < 12:
        return float("nan")
    e = x - x.mean()
    variance = e @ e / n
    for lag in range(1, lags + 1):
        variance += 2.0 * (1.0 - lag / (lags + 1.0)) * (e[lag:] @ e[:-lag]) / n
    return float(x.mean() / math.sqrt(variance / n)) if variance > 0 else float("nan")


def critical_value() -> float:
    from q_platform.strategy.metrics import critical_t

    return critical_t(len(CANDIDATES))


def clean_mask(dates: Sequence[str], symbols: Sequence[str], corrected: Dict[str, str]) -> np.ndarray:
    """当天之后没有再发差错更正公告的格子为 True。"""

    last = np.array([corrected.get(s, "") for s in symbols])
    return np.array(dates)[:, None] >= last[None, :]


def _year(job: Tuple[str, int]) -> Dict[str, Any]:
    clean_path, year = job
    from q_platform.data.corrections import last_corrections
    from q_platform.strategy.library import DEFAULT_POOL

    with PoolData(clean_path) as data:
        dates = rebalance_dates(data.calendar, "{}-01-01".format(year), min("{}-12-31".format(year), DEV_END), "M")
        at = {d: i for i, d in enumerate(data.calendar)}
        first = data.calendar[max(0, at[dates[0]] - max(FACTORS[n].lookback for n in CANDIDATES) - 5)]
        last = data.calendar[at[dates[-1]] + HORIZON + 1]
        if last > "2022-12-31":
            raise ValueError("研发段不能用到 2023 年的价格：{}".format(last))
        m = MarketData(data.panel(first, last, fields_for(CANDIDATES)))
        members = build_pool(data, DEFAULT_POOL, dates).members
        corrected = last_corrections(data.conn)
    row, col = {d: i for i, d in enumerate(m.dates)}, {s: i for i, s in enumerate(m.symbols)}
    pool = np.zeros(m.present.shape, dtype=bool)
    pool[members["trade_date"].map(row).to_numpy(), members["symbol"].map(col).to_numpy()] = True
    rows = [row[d] for d in dates]
    fwd, buyable = forward_returns(m, HORIZON)
    kept = pool & clean_mask(m.dates, m.symbols, corrected)
    regime = pd.Series(dtype="float64")
    out: Dict[str, Any] = {"all": {}, "clean": {}, "corr": [], "excluded": 1.0 - kept[rows].sum() / pool[rows].sum(), "coverage": {}}
    for name in CANDIDATES:
        out["all"][name] = period_records(m, FACTORS[name], rows, pool, fwd, buyable, regime, neutralize=True)
        out["clean"][name] = period_records(m, FACTORS[name], rows, kept, fwd, buyable, regime, neutralize=True)
    size = log_float_mv(m)
    values = {n: FACTORS[n].compute(m) for n in CANDIDATES}
    for n in CANDIDATES:
        out["coverage"][n] = float(np.isfinite(values[n][rows])[pool[rows]].mean())
    for r in rows:
        z = pd.DataFrame({n: standardize(np.where(pool[r], values[n][r], np.nan), size[r]) for n in CANDIDATES})
        out["corr"].append(z.rank().corr())
    return out


def judge(stats: Dict[str, Dict[str, Any]], correlation: pd.DataFrame, need: float) -> List[str]:
    """按模块说明里的规则逐条判定，写入 stats[name]["reasons"]，返回入选的因子（t 值从高到低）。"""

    for s in stats.values():
        s["reasons"] = []
        if not (s["ic_mean"] > 0 and s["t"] >= need):
            s["reasons"].append("IC 不显著：t 值 {:.2f}，要求 ≥ {:.2f}".format(s["t"], need))
        if s["positive_years"] < MIN_POSITIVE_YEARS:
            s["reasons"].append("只有 {} 年 IC 为正".format(s["positive_years"]))
        if not s["net_excess_ann"] > 0:
            s["reasons"].append("最好一组扣成本后跑输股池 {:.1%}".format(s["net_excess_ann"]))
        if not (s["clean_t"] >= need and s["clean_ic"] >= MIN_KEPT_IC * s["ic_mean"]):
            s["reasons"].append("去掉财报被更正过的公司后不成立：IC {:.3f}，t 值 {:.2f}".format(s["clean_ic"], s["clean_t"]))
    chosen: List[str] = []
    for name in sorted((n for n in stats if not stats[n]["reasons"]), key=lambda n: -stats[n]["t"]):
        twin = next((c for c in chosen if correlation.loc[name, c] > MAX_CORRELATION), None)
        if twin:
            stats[name]["reasons"].append("和 {} 相关 {:.2f}，只留 t 值高的".format(twin, correlation.loc[name, twin]))
        else:
            chosen.append(name)
    return chosen


def study(clean_path: str = "data/clean.db", workers: int = 8) -> Dict[str, Any]:
    with ProcessPoolExecutor(max_workers=workers) as pool:
        parts = list(pool.map(_year, [(str(clean_path), y) for y in YEARS]))
    stats: Dict[str, Dict[str, Any]] = {}
    for name in CANDIDATES:
        full = summarize(FACTORS[name], [r for p in parts for r in p["all"][name]], 12)
        clean = summarize(FACTORS[name], [r for p in parts for r in p["clean"][name]], 12)
        frame = full.per_period.dropna(subset=["ic"])
        # 方向事先定为越大越好，所以固定看 q5，不用 summarize 按 IC 符号挑的那一端
        net = (frame["q5"] - frame["pool"]).mean() - frame["turnover_top"].mean() * ROUND_TRIP_COST
        stats[name] = {
            "label": FACTORS[name].label, "family": FACTORS[name].family, "months": len(frame), "stocks": float(frame["n"].mean()),
            "coverage": float(np.mean([p["coverage"][name] for p in parts])),
            "ic_mean": float(frame["ic"].mean()), "t": newey_west_t(frame["ic"]), "yearly": full.yearly.to_dict(),
            "positive_years": int((full.yearly > 0).sum()), "groups": [float(frame["q{}".format(q)].mean()) for q in range(1, 6)],
            "turnover": float(frame["turnover_top"].mean()), "net_excess_ann": float((1.0 + net) ** 12 - 1.0),
            "clean_ic": float(clean.per_period["ic"].mean()), "clean_t": newey_west_t(clean.per_period["ic"])}
    correlation = sum(c for p in parts for c in p["corr"]) / sum(len(p["corr"]) for p in parts)
    need = critical_value()
    chosen = judge(stats, correlation, need)
    return {"years": [YEARS[0], YEARS[-1]], "critical_t": need, "excluded": float(np.mean([p["excluded"] for p in parts])), "factors": stats,
            "correlation": {a: {b: float(correlation.loc[a, b]) for b in correlation} for a in correlation.index}, "chosen": chosen}


def candidates(chosen: Sequence[str]) -> List[Any]:
    """入选因子能组成的两个组合。参数沿用 reversal_small_w（10 万本金、25 只、掉出前 50% 才卖），不调参。"""

    from q_platform.strategy.library import REVERSAL, StrategySpec

    picked = tuple((n, 1) for n in chosen)
    common = dict(neutralize_size=True, freq="M", hold_days=20, top_n=25, hold_ratio=0.5)
    return [
        StrategySpec("fund_m", "月频基本面组合", "研发段选出的质量 / 估值 / 分红因子等权合成。", picked, tags=("基本面", "月频", "小资金"), **common),
        StrategySpec("fund_reversal_m", "月频基本面 + 反转组合", "同上，再加五个反转 / 低波 / 低换手因子，等权合成。", picked + REVERSAL,
                     tags=("基本面", "反转", "月频", "小资金"), **common),
    ] if picked else []


def _backtest(job: Tuple[str, Tuple[str, ...], int]) -> Dict[str, Any]:
    clean_path, chosen, which = job
    from q_platform.strategy import metrics
    from q_platform.strategy.runner import run_strategy

    spec = candidates(chosen)[which]
    with PoolData(clean_path) as data:
        end = [d for d in data.calendar if d <= "2022-12-31"][-1]
        o = run_strategy(data, spec, start="2015-01-01", end=end, capital=100_000.0, log=lambda _m: None)
    if "留出段" in o.summary or o.returns.index[-1] > "2022-12-31":
        raise RuntimeError("研发段回测不能包含留出段")
    dev = o.summary["研发段"]
    years = metrics.yearly(o.returns, o.benchmarks[["股池等权"]])
    return {"name": spec.name, "label": spec.label, "annual_return": dev["annual_return"], "max_drawdown": dev["max_drawdown"], "sharpe": dev["sharpe"],
            "excess_annual": dev["vs 股池等权"]["excess_annual"], "info_ratio": dev["vs 股池等权"]["info_ratio"], "t_stat": dev["vs 股池等权"]["t_stat"],
            "yearly_excess": {str(y): float(v) for y, v in years["excess"].items()}}


def decide(portfolios: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    best = max(portfolios, key=lambda p: p["info_ratio"], default=None)
    if best is None:
        return {"winner": None, "decision": "没有因子入选，不组成策略"}
    if not best["info_ratio"] >= MIN_DEV_INFO_RATIO:
        return {"winner": None, "decision": "研发段信息比率最高只有 {:.2f}，不到 {}，不看留出段".format(best["info_ratio"], MIN_DEV_INFO_RATIO)}
    return {"winner": best["name"], "decision": "{} 可以看一次留出段".format(best["label"])}


def backtest(clean_path: str, chosen: Sequence[str]) -> Dict[str, Any]:
    """两个候选组合只在研发段回测，按规则决定要不要看留出段。"""

    jobs = [(str(clean_path), tuple(chosen), i) for i in range(len(candidates(chosen)))]
    if jobs:
        with ProcessPoolExecutor(max_workers=len(jobs)) as pool:
            portfolios = list(pool.map(_backtest, jobs))
    else:
        portfolios = []
    return dict(decide(portfolios), portfolios=portfolios)


def report(s: Dict[str, Any]) -> str:
    lines = ["# 质量 / 估值 / 分红因子筛选", "",
             "- 只用 {} ~ {} 年；每月调仓、持有 {} 个交易日、流通市值中性；t 值要求 ≥ {:.2f}".format(s["years"][0], s["years"][1], HORIZON, s["critical_t"]),
             "- “剔除更正”：去掉之后发过会计差错更正公告的（公司, 日期），占股池 {:.0%}".format(s["excluded"]), "",
             "| 因子 | 覆盖 | IC | t 值 | IC 为正的年份 | 最好一组净超额（年化） | 月换手 | 剔除更正后 IC | t 值 | 结论 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for name, f in s["factors"].items():
        lines.append("| {}（{}） | {:.0%} | {:+.3f} | {:.2f} | {} / 8 | {:+.1%} | {:.0%} | {:+.3f} | {:.2f} | {} |".format(
            f["label"], name, f["coverage"], f["ic_mean"], f["t"], f["positive_years"], f["net_excess_ann"], f["turnover"], f["clean_ic"], f["clean_t"],
            "入选" if name in s["chosen"] else "；".join(f["reasons"])))
    years = [str(y) for y in range(s["years"][0], s["years"][1] + 1)]
    lines += ["", "## 逐年 IC", "", "| 因子 | " + " | ".join(years) + " |", "| --- |" + " ---: |" * len(years)]
    lines += ["| {} | {} |".format(f["label"], " | ".join("{:+.3f}".format(f["yearly"].get(y, float("nan"))) for y in years)) for f in s["factors"].values()]
    lines += ["", "## 五组月均收益（从小到大）", ""] + ["- {}：{}".format(f["label"], " / ".join("{:+.2%}".format(g) for g in f["groups"])) for f in s["factors"].values()]
    names = list(s["correlation"])
    lines += ["", "## 截面相关", "", "| | " + " | ".join(names) + " |", "| --- |" + " ---: |" * len(names)]
    lines += ["| {} | {} |".format(a, " | ".join("{:.2f}".format(s["correlation"][a][b]) for b in names)) for a in names]
    if "decision" in s:
        lines += ["", "## 组合（只用研发段，10 万本金，计滑点）", "", "**{}。**".format(s["decision"]), "",
                  "| 组合 | 年化 | 最大回撤 | 相对股池等权超额 | 信息比率 | t 值 |", "| --- | ---: | ---: | ---: | ---: | ---: |"]
        lines += ["| {label}（{name}） | {annual_return:+.1%} | {max_drawdown:.1%} | {excess_annual:+.1%} | {info_ratio:.2f} | {t_stat:.2f} |".format(**p)
                  for p in s["portfolios"]]
        lines += ["", "逐年超额："] + ["- {}：{}".format(p["label"], "，".join("{} {:+.0%}".format(y, v) for y, v in p["yearly_excess"].items()))
                                  for p in s["portfolios"]]
    return "\n".join(lines) + "\n"
