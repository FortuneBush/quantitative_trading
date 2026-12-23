"""把入选的基本面因子当排除条件加到反转策略上：规则写在这里，先提交、后运行，不按结果修改。

    python -m q_platform.strategy exclude                 # 只用研发段（2015-2022），不碰 2023 年以后

背景：factors.selection 的结论是四个因子有效，但主要体现在"避开最差的一组"，单独组成组合没有超额。
所以换一个用法：不靠它们挑股票，只用它们把基本面最差的一批挡在外面，其余照旧。

规则（2026-12-23 定，运行之前提交）：

1. 底子是 reversal_small_w（10 万本金、25 只、掉出前 50% 才卖），参数一个不动；
2. 排除分数 = 四个入选因子（股息率、盈利收益率、账面市值比、利润含金量）市值中性后等权合成，和 fund_m 用的是同一个分数；
3. 每个调仓日，股池里排除分数最低的 20%（即因子评估时最差的那一组）不买，已持有的到下一个调仓日卖出；
   算不出分数的股票不因此被排除；
4. 只在研发段比较"加"与"不加"，10 万本金、默认成本。配对比较：加了之后的日收益减去不加的日收益，
   这个差年化为正、信息比率 ≥ 0.3，并且 8 年里至少 5 年加了之后收益更高，才算达标；
5. 排除 10% 和 30% 也各跑一遍，只看结论稳不稳，不参与判定，也不会因为它们更好就换比例；
6. 不达标就到此为止，不看留出段。达标的话，只有"排除 20%"这一个方案看一次留出段：
   登记进 strategy.library.STRATEGIES（显著性门槛随之提高），按 strategy.runner.PassRules 判定；
   留出段上"加"与"不加"的差只作参考，不作为放行的依据。

注意：四个因子本身就是在 2015-2022 年选出来的，研发段的比较对它们有利；所以研发段达标只换来看一次留出段的资格。
"""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from q_platform.strategy import metrics
from q_platform.strategy.library import Exclusion, StrategySpec, get
from q_platform.universe.pool import PoolData

BASE = "reversal_small_w"
SCREEN: Tuple[Tuple[str, int], ...] = (("div_yield_12m", 1), ("ep_ttm", 1), ("bp", 1), ("cash_quality", 1))   # factors.selection 的入选结果
FRACTION = 0.2
SENSITIVITY: Tuple[float, ...] = (0.1, 0.3)
START, DEV_END = "2015-01-01", "2022-12-31"
CAPITAL = 100_000.0
MIN_PAIRED_INFO_RATIO = 0.3
MIN_BETTER_YEARS = 5


def variant(fraction: Optional[float]) -> StrategySpec:
    """fraction 为 None 是不加排除的底子；FRACTION 是参与判定的那一个，其余是参考。"""

    base = get(BASE)
    if fraction is None:
        return base
    name = "reversal_screen_w" if fraction == FRACTION else "reversal_screen_w@{:.0%}".format(fraction)
    return replace(base, name=name, label="周频反转组合（10 万本金版 + 基本面排除）",
                   description="和 reversal_small_w 完全一样，只是先把股息率、盈利收益率、账面市值比、利润含金量合成分数最差的 {:.0%} 挡在外面。".format(fraction),
                   exclude=Exclusion(SCREEN, fraction), tags=base.tags + ("基本面排除",))


def _run(job: Tuple[str, Optional[float]]) -> Dict[str, Any]:
    clean_path, fraction = job
    from q_platform.strategy.runner import run_strategy

    spec = variant(fraction)
    with PoolData(clean_path) as data:
        end = [d for d in data.calendar if d <= DEV_END][-1]
        o = run_strategy(data, spec, start=START, end=end, capital=CAPITAL, log=lambda _m: None)
    if "留出段" in o.summary or o.returns.index[-1] > DEV_END:
        raise RuntimeError("研发段回测不能包含留出段")
    dev = o.summary["研发段"]
    rel = dev["vs 股池等权"]
    return {"fraction": fraction, "name": spec.name, "returns": o.returns, "screen": o.screen,
            "stats": {"annual_return": dev["annual_return"], "annual_vol": dev["annual_vol"], "sharpe": dev["sharpe"], "max_drawdown": dev["max_drawdown"],
                      "turnover": dev["turnover"], "cost_drag": dev["cost_drag"], "avg_positions": dev["avg_positions"],
                      "excess_annual": rel["excess_annual"], "info_ratio": rel["info_ratio"], "t_stat": rel["t_stat"]}}


def paired(filtered: pd.Series, base: pd.Series) -> Dict[str, Any]:
    """加了排除的日收益减去不加的：年化差、这个差的信息比率和 t 值，以及逐年谁更高。"""

    rel = metrics.relative(filtered, base)
    years = metrics.yearly(filtered, base.rename("base").to_frame())
    return {"diff_annual": rel["active_annual"], "tracking_error": rel["tracking_error"], "info_ratio": rel["info_ratio"], "t_stat": rel["t_stat"],
            "yearly_diff": {str(y): float(v) for y, v in years["excess"].items()}, "better_years": int((years["excess"] > 0).sum()),
            "years": int(len(years))}


def judge(p: Dict[str, Any]) -> Dict[str, Any]:
    reasons: List[str] = []
    if not (p["diff_annual"] > 0 and p["info_ratio"] >= MIN_PAIRED_INFO_RATIO):
        reasons.append("加了之后每年 {:+.1%}，信息比率 {:.2f}，要求为正且 ≥ {}".format(p["diff_annual"], p["info_ratio"], MIN_PAIRED_INFO_RATIO))
    if p["better_years"] < MIN_BETTER_YEARS:
        reasons.append("{} 年里只有 {} 年更好，要求至少 {} 年".format(p["years"], p["better_years"], MIN_BETTER_YEARS))
    return {"passed": not reasons, "reasons": reasons,
            "decision": "研发段达标，排除 {:.0%} 这一个方案可以看一次留出段".format(FRACTION) if not reasons else "研发段不达标，不看留出段"}


def study(clean_path: str = "data/clean.db") -> Dict[str, Any]:
    from q_platform.factors.library import FACTORS

    fractions: List[Optional[float]] = [None, FRACTION, *SENSITIVITY]
    with ProcessPoolExecutor(max_workers=len(fractions)) as pool:
        runs = list(pool.map(_run, [(str(clean_path), f) for f in fractions]))
    base = runs[0]
    rows = []
    for run in runs[1:]:
        rows.append({"fraction": run["fraction"], "name": run["name"], "decides": run["fraction"] == FRACTION, "stats": run["stats"],
                     "screen": run["screen"], "paired": paired(run["returns"], base["returns"])})
    main = next(r for r in rows if r["decides"])
    return dict(judge(main["paired"]), base={"name": base["name"], "stats": base["stats"]}, variants=sorted(rows, key=lambda r: r["fraction"]),
                period=[base["returns"].index[0], base["returns"].index[-1]], capital=CAPITAL, fraction=FRACTION,
                screen=[FACTORS[n].label for n, _ in SCREEN],
                rules={"min_info_ratio": MIN_PAIRED_INFO_RATIO, "min_better_years": MIN_BETTER_YEARS})


def report(s: Dict[str, Any]) -> str:
    lines = ["# 基本面排除条件：加到 {} 上有没有用".format(s["base"]["name"]), "",
             "- 只用 {} ~ {}，{:,.0f} 元本金，默认成本（含滑点）".format(s["period"][0], s["period"][1], s["capital"]),
             "- 排除分数：{}，市值中性后等权合成；股池里最差的一批不买、已持有的卖出".format("、".join(s["screen"])),
             "- 判定只看排除 {:.0%}：和不加相比，日收益的差年化为正、信息比率 ≥ {}，且至少 {} 年更好".format(
                 s["fraction"], s["rules"]["min_info_ratio"], s["rules"]["min_better_years"]), "",
             "**{}。**{}".format(s["decision"], "" if s["passed"] else "（" + "；".join(s["reasons"]) + "）"), "",
             "| 方案 | 年化 | 最大回撤 | 夏普 | 相对股池等权超额 | 年化换手 | 和不加相比每年 | 差的信息比率 | t 值 | 更好的年份 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    b = s["base"]["stats"]
    lines.append("| 不加排除 | {:+.1%} | {:.1%} | {:.2f} | {:+.1%} | {:.1f} 倍 | — | — | — | — |".format(
        b["annual_return"], b["max_drawdown"], b["sharpe"], b["excess_annual"], b["turnover"]))
    for v in s["variants"]:
        t, p = v["stats"], v["paired"]
        lines.append("| 排除 {:.0%}{} | {:+.1%} | {:.1%} | {:.2f} | {:+.1%} | {:.1f} 倍 | {:+.1%} | {:.2f} | {:.2f} | {} / {} |".format(
            v["fraction"], "" if v["decides"] else "（参考）", t["annual_return"], t["max_drawdown"], t["sharpe"], t["excess_annual"], t["turnover"],
            p["diff_annual"], p["info_ratio"], p["t_stat"], p["better_years"], p["years"]))
    lines += ["", "逐年：加了之后的年收益减去不加的", ""]
    lines += ["- 排除 {:.0%}：{}".format(v["fraction"], "，".join("{} {:+.1%}".format(y, d) for y, d in v["paired"]["yearly_diff"].items())) for v in s["variants"]]
    lines += ["", "排除条件实际挡掉了多少", ""]
    lines += ["- 排除 {:.0%}：平均每个调仓日 {:.0f} 只，原本分数最高的 25 只里有 {:.1f} 只被挡掉；{:.1%} 的股票算不出排除分数、没有被排除".format(
        v["fraction"], v["screen"]["removed"], v["screen"]["top_hit"], v["screen"]["unscored_share"]) for v in s["variants"]]
    return "\n".join(lines) + "\n"
