"""回撤控制：给 reversal_small_w 加仓位规则有没有用。规则写在这里，先提交、后运行，不按结果修改。

    python -m q_platform.strategy drawdown                # 只用研发段（2015-2022），不碰 2023 年以后

背景：reversal_small_w 研发段最大回撤 -44.8%。只做多、不能对冲的账户想降回撤，只能在某些时候少持股票。
但"永远少买一点"也能降回撤，代价是收益按比例减少。所以仓位规则要证明的是：它比固定少买更划算。

规则（2026-12-23 定，运行之前提交）：

1. 底子是 reversal_small_w（10 万本金、25 只），选股和参数一个不动，只改每周持多少只。
   降仓位时按比例少持几只（半仓 = 13 只，每只金额不变）：10 万本金下每只约 4000 元，没法每只减半；
2. 候选只有三个，各用一组常见参数，不调：
   vol    波动率目标：等权全 A 近 20 日波动高于它过去三年（750 日）的中位数时，仓位 = 中位数 ÷ 当前波动，两成一档，最低两成；
   trend  均线过滤：等权全 A 在 60 日均线下方时半仓；
   stop   回撤止损：满仓版净值比过去一年（250 日）的最高点低 15% 以上时半仓；
3. 只在研发段比较，10 万本金、默认成本。达标要同时满足：
   a. 最大回撤的幅度至少比满仓小四分之一；
   b. 把满仓版每天按固定比例持有、降到和它同样的最大回撤（"固定少买"，不计交易成本，对规则偏严），
      规则的日收益减去固定少买的日收益：年化为正、信息比率 ≥ 0.3；
4. 每个候选另有一组参考参数（60 日波动、120 日均线、止损线 20%），只看结论稳不稳，不参与判定，也不会因为它们更好就换参数；
5. 都不达标就到此为止，不看留出段。有达标的，取 b 的信息比率最高的一个看一次留出段：
   登记到 strategy.library.EXTRA_TRIALS，留出段上仍按 a、b 两条判定（对照是留出段的满仓版）。

注意：trend 和内置的 reversal_timing_w 方向相反。那个策略是看过全样本、发现均线下方反转更强之后才设成"上方半仓"的；
这里按降回撤的常规做法设成"下方半仓"，结果怎样由数据说。最大回撤只取决于最深的一两段下跌，
所以报告里另列逐年回撤，看改善是不是只来自某一年。
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from q_platform.strategy import metrics
from q_platform.strategy.library import DrawdownStop, StrategySpec, TimingRule, VolTarget, get
from q_platform.universe.pool import PoolData

BASE = "reversal_small_w"
LABELS = {"vol": "波动率目标", "trend": "均线过滤", "stop": "回撤止损"}
CANDIDATES: Dict[str, Any] = {"vol": VolTarget(), "trend": TimingRule(above=1.0, below=0.5), "stop": DrawdownStop()}
REFERENCE: Dict[str, Any] = {"vol": VolTarget(window=60), "trend": TimingRule(above=1.0, below=0.5, window=120), "stop": DrawdownStop(trigger=0.20)}
START, DEV_END = "2015-01-01", "2022-12-31"
CAPITAL = 100_000.0
MIN_DRAWDOWN_CUT = 0.25
MIN_INFO_RATIO = 0.3
STATIC_SHARES = (0.75, 0.5)          # 报告里列出的"固定少买"参考线，只是满仓版日收益乘以比例，不是另跑的回测


def variant(key: Optional[str], reference: bool = False) -> StrategySpec:
    """key 为 None 是满仓的底子；reference=True 是只作参考的那组参数。"""

    base = get(BASE)
    if key is None:
        return base
    rule = (REFERENCE if reference else CANDIDATES)[key]
    return replace(base, name="reversal_guard_{}{}_w".format(key, "_ref" if reference else ""),
                   label="周频反转组合（10 万本金版 + {}）".format(LABELS[key]),
                   description="选股和 reversal_small_w 完全一样，只是按仓位规则决定每周持多少只：{}。".format(rule.describe()),
                   timing=rule, scale_by_count=True, tags=base.tags + ("回撤控制",))


def max_drawdown(returns: pd.Series) -> float:
    nav = (1.0 + returns.fillna(0.0)).cumprod()
    return float((nav / nav.cummax() - 1.0).min())


def deepest(returns: pd.Series) -> Dict[str, str]:
    """最大回撤从哪天见顶、哪天见底。"""

    found = metrics.max_drawdown_period(returns)
    return {"peak": found.get("peak", ""), "trough": found.get("trough", "")}


def static_line(base: pd.Series) -> List[Dict[str, float]]:
    """满仓版每天固定只持一部分时的年化和最大回撤（不计再平衡成本，现金收益记 0）。"""

    return [dict(share=share, annual_return=metrics.performance(base * share)["annual_return"], max_drawdown=max_drawdown(base * share))
            for share in STATIC_SHARES]


def yearly_drawdown(returns: pd.Series) -> Dict[str, float]:
    """每个自然年内部的最大回撤（年初重新起算），用来看改善集中在哪几年。"""

    years = pd.Index([d[:4] for d in returns.index])
    return {str(y): max_drawdown(g) for y, g in returns.groupby(years)}


def matched_share(base: pd.Series, depth: float) -> float:
    """满仓版每天固定持有多大比例，最大回撤正好是 depth（负数）。depth 不比满仓浅时返回 1。"""

    if not depth > max_drawdown(base):
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(50):
        mid = (low + high) / 2.0
        if max_drawdown(base * mid) < depth:
            high = mid
        else:
            low = mid
    return low


def compare(candidate: pd.Series, base: pd.Series) -> Dict[str, Any]:
    """和满仓比回撤，再和"回撤相同的固定仓位"比收益。"""

    depth, full = max_drawdown(candidate), max_drawdown(base)
    share = matched_share(base, depth)
    static = base * share
    rel = metrics.relative(candidate, static)
    return {"max_drawdown": depth, "base_drawdown": full, "cut": 1.0 - depth / full if full < 0 else 0.0, "static_share": share,
            "static_annual": metrics.performance(static)["annual_return"], "diff_annual": rel["active_annual"],
            "info_ratio": rel["info_ratio"], "t_stat": rel["t_stat"]}


def judge(c: Dict[str, Any]) -> List[str]:
    """不达标的原因；空列表就是达标。"""

    reasons: List[str] = []
    if not c["cut"] >= MIN_DRAWDOWN_CUT:
        how = "只比满仓的 {:.1%} 浅 {:.0%}".format(c["base_drawdown"], c["cut"]) if c["cut"] >= 0.005 else "没有比满仓的 {:.1%} 浅".format(c["base_drawdown"])
        reasons.append("最大回撤 {:.1%}，{}，要求至少浅 {:.0%}".format(c["max_drawdown"], how, MIN_DRAWDOWN_CUT))
    if not (c["diff_annual"] > 0 and c["info_ratio"] >= MIN_INFO_RATIO):
        reasons.append("和回撤相同的固定仓位（{:.0%}）相比每年 {:+.1%}，信息比率 {:.2f}，要求为正且 ≥ {}".format(
            c["static_share"], c["diff_annual"], c["info_ratio"], MIN_INFO_RATIO))
    return reasons


def decide(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    passed = [r for r in rows if r["decides"] and r["passed"]]
    if not passed:
        return {"winner": None, "decision": "三个候选在研发段都不达标，不看留出段"}
    best = max(passed, key=lambda r: r["compare"]["info_ratio"])
    return {"winner": best["key"], "decision": "{}在研发段达标，只有它可以看一次留出段".format(LABELS[best["key"]])}


def _run(job: Tuple[str, Optional[str], bool]) -> Dict[str, Any]:
    clean_path, key, reference = job
    from q_platform.strategy.runner import run_strategy

    spec = variant(key, reference)
    with PoolData(clean_path) as data:
        end = [d for d in data.calendar if d <= DEV_END][-1]
        o = run_strategy(data, spec, start=START, end=end, capital=CAPITAL, log=lambda _m: None)
    if "留出段" in o.summary or o.returns.index[-1] > DEV_END:
        raise RuntimeError("研发段回测不能包含留出段")
    dev = o.summary["研发段"]
    targets = o.targets
    return {"key": key, "reference": reference, "name": spec.name, "rule": spec.timing.describe() if spec.timing else "", "returns": o.returns,
            "stats": {k: dev[k] for k in ("annual_return", "annual_vol", "sharpe", "max_drawdown", "calmar", "turnover", "cost_drag",
                                          "avg_exposure", "avg_positions")},
            "reduced_share": 0.0 if targets is None else float((targets < 1.0).mean()),
            "avg_target": 1.0 if targets is None else float(targets.mean())}


def study(clean_path: str = "data/clean.db") -> Dict[str, Any]:
    jobs = [(str(clean_path), None, False)] + [(str(clean_path), k, ref) for k in CANDIDATES for ref in (False, True)]
    with ProcessPoolExecutor(max_workers=len(jobs)) as pool:
        runs = list(pool.map(_run, jobs))
    base = runs[0]
    rows = []
    for run in runs[1:]:
        c = compare(run["returns"], base["returns"])
        reasons = judge(c)
        rows.append({"key": run["key"], "label": LABELS[run["key"]], "decides": not run["reference"], "name": run["name"], "rule": run["rule"],
                     "stats": run["stats"], "compare": c, "passed": not reasons, "reasons": reasons, "reduced_share": run["reduced_share"],
                     "avg_target": run["avg_target"], "yearly_drawdown": yearly_drawdown(run["returns"]), "deepest": deepest(run["returns"])})
    return dict(decide(rows), base={"name": base["name"], "stats": base["stats"], "yearly_drawdown": yearly_drawdown(base["returns"]),
                                    "deepest": deepest(base["returns"])},
                variants=rows, static=static_line(base["returns"]), period=[base["returns"].index[0], base["returns"].index[-1]], capital=CAPITAL,
                rules={"min_drawdown_cut": MIN_DRAWDOWN_CUT, "min_info_ratio": MIN_INFO_RATIO})


def report(s: Dict[str, Any]) -> str:
    b = s["base"]["stats"]
    lines = ["# 回撤控制：给 {} 加仓位规则有没有用".format(s["base"]["name"]), "",
             "- 只用 {} ~ {}，{:,.0f} 元本金，默认成本（含滑点）；降仓位时按比例少持几只".format(s["period"][0], s["period"][1], s["capital"]),
             "- 达标：最大回撤至少比满仓浅 {:.0%}；并且比“回撤相同的固定仓位”收益更高，日收益差的信息比率 ≥ {}".format(
                 s["rules"]["min_drawdown_cut"], s["rules"]["min_info_ratio"]), "",
             "**{}。**".format(s["decision"]), "",
             "| 方案 | 年化 | 最大回撤 | 夏普 | 平均仓位 | 降仓的周数 | 回撤相同的固定仓位 | 它的年化 | 相比每年 | 信息比率 | t 值 | 结论 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
             "| 满仓 | {:+.1%} | {:.1%} | {:.2f} | {:.0%} | — | — | — | — | — | — | — |".format(
                 b["annual_return"], b["max_drawdown"], b["sharpe"], b["avg_exposure"])]
    for v in s["variants"]:
        t, c = v["stats"], v["compare"]
        lines.append("| {}{} | {:+.1%} | {:.1%} | {:.2f} | {:.0%} | {:.0%} | {:.0%} | {:+.1%} | {:+.1%} | {:.2f} | {:.2f} | {} |".format(
            v["label"], "" if v["decides"] else "（参考）", t["annual_return"], t["max_drawdown"], t["sharpe"], t["avg_exposure"], v["reduced_share"],
            c["static_share"], c["static_annual"], c["diff_annual"], c["info_ratio"], c["t_stat"],
            "达标" if v["passed"] else "不达标" if v["decides"] else "—"))
    lines += ["| 固定 {:.0%} 仓位（参考线） | {:+.1%} | {:.1%} | — | {:.0%} | — | — | — | — | — | — | — |".format(
        x["share"], x["annual_return"], x["max_drawdown"], x["share"] * b["avg_exposure"]) for x in s["static"]]
    lines += ["", "固定仓位参考线是满仓版的日收益乘以比例算出来的，没有另跑回测，也不计再平衡成本。", "", "最大回撤发生在哪一段", "",
              "- 满仓：{} 见顶，{} 见底".format(s["base"]["deepest"]["peak"], s["base"]["deepest"]["trough"])]
    lines += ["- {}{}：{} 见顶，{} 见底".format(v["label"], "" if v["decides"] else "（参考）", v["deepest"]["peak"], v["deepest"]["trough"]) for v in s["variants"]]
    lines += ["", "规则和不达标的原因", ""]
    lines += ["- {}{}：{}。{}".format(v["label"], "" if v["decides"] else "（参考）", v["rule"], "；".join(v["reasons"]) or "两条都满足") for v in s["variants"]]
    years = list(s["base"]["yearly_drawdown"])
    lines += ["", "逐年回撤（每年年初重新起算）", "", "| 方案 | " + " | ".join(years) + " |", "| --- |" + " ---: |" * len(years),
              "| 满仓 | " + " | ".join("{:.0%}".format(s["base"]["yearly_drawdown"][y]) for y in years) + " |"]
    lines += ["| {}{} | {} |".format(v["label"], "" if v["decides"] else "（参考）", " | ".join("{:.0%}".format(v["yearly_drawdown"][y]) for y in years))
              for v in s["variants"]]
    return "\n".join(lines) + "\n"
