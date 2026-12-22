"""单因子评估：IC、分组收益、多空收益、换手、分年度与分市场状态。

时间约定（日频 / 周频、收盘后决策）：
* t 日收盘后算出因子值和股池；
* t+1 日开盘买入，持有 horizon 个交易日，在 t+1+horizon 日开盘卖出（后复权价）；
* t+1 日停牌、或以涨停价开盘（买不进）的股票，不参与当期评估——动量类因子最容易被这一点高估；
* 卖出日停牌时，按停牌前最后一个收盘价计（略为乐观）。
* 调仓间隔不小于 horizon 时，各期收益互不重叠，t 统计量才有意义。

不含交易成本；个人账户来回一次约 0.1%~0.2%（佣金 + 印花税），换手高的因子要扣掉。
"""

from __future__ import annotations

import hashlib
import math
import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from q_platform.factors.library import Factor, MarketData, fields_for, log_float_mv, resolve
from q_platform.factors.timing import signals
from q_platform.universe.pool import PoolData, PoolSpec, build_pool, rebalance_dates

PERIODS_PER_YEAR = {"D": 244, "W": 50, "M": 12}


def forward_returns(m: MarketData, horizon: int):
    """返回 (fwd, buyable)：第 t 行是"t+1 开盘买入、t+1+horizon 开盘卖出"的收益，以及 t+1 能否买入。"""

    n = len(m.dates)
    entry = np.full(m.open_adj.shape, np.nan, dtype=np.float32)
    entry[:-1] = m.open_adj[1:]
    # 卖出价：当天有成交用开盘价，停牌用停牌前最后的收盘价
    exit_price = np.where(m.present, m.open_adj, pd.DataFrame(m.close_adj).ffill().shift(1).to_numpy())
    exit_price = exit_price.astype(np.float32)
    exit_ = np.full(m.open_adj.shape, np.nan, dtype=np.float32)
    if horizon + 1 < n:
        exit_[: n - horizon - 1] = exit_price[horizon + 1:]
    with np.errstate(invalid="ignore", divide="ignore"):
        fwd = exit_ / entry - 1.0
        next_present = np.zeros(m.present.shape, dtype=bool)
        next_present[:-1] = m.present[1:]
        next_open = np.full(m.open.shape, np.nan)
        next_open[:-1] = m.open[1:]
        next_limit = np.full(m.up_limit.shape, np.nan)
        next_limit[:-1] = m.up_limit[1:]
        limit_open = np.isfinite(next_limit) & (next_open >= next_limit - 0.0049)
    buyable = next_present & ~limit_open & np.isfinite(fwd)
    return fwd, buyable


def standardize(values: np.ndarray, size: Optional[np.ndarray] = None) -> np.ndarray:
    """单期截面处理：MAD 去极值（±5 倍）-> 标准化；给出 size 时再对对数市值做回归取残差（市值中性）。"""

    out = np.full(values.shape, np.nan)
    ok = np.isfinite(values) if size is None else np.isfinite(values) & np.isfinite(size)
    if ok.sum() < 30:
        return out
    x = values[ok].astype("float64")
    median = np.median(x)
    mad = np.median(np.abs(x - median)) * 1.4826
    if mad > 0:
        x = np.clip(x, median - 5 * mad, median + 5 * mad)
    if size is not None:
        design = np.column_stack([np.ones(ok.sum()), size[ok]])
        beta, *_ = np.linalg.lstsq(design, x, rcond=None)
        x = x - design @ beta
    std = x.std()
    out[ok] = (x - x.mean()) / std if std > 0 else 0.0
    return out


def _rank(x: np.ndarray) -> np.ndarray:
    return pd.Series(x).rank(method="average").to_numpy()


@dataclass
class FactorResult:
    factor: Factor
    per_period: pd.DataFrame                   # trade_date, ic, n, q1..qk, pool, turnover
    summary: Dict[str, Any] = field(default_factory=dict)
    yearly: pd.DataFrame = None


def period_records(m: MarketData, factor: Factor, rows: Sequence[int], pool: np.ndarray, fwd: np.ndarray,
                   buyable: np.ndarray, regime: pd.Series, quantiles: int = 5,
                   neutralize: bool = False) -> List[Dict[str, Any]]:
    """逐期计算 IC 和分组收益。每条记录带上两端分组的股票集合，换手率在汇总时再算（可以跨分段拼接）。"""

    values = factor.compute(m)
    size = log_float_mv(m) if neutralize else None
    columns = np.arange(len(m.symbols), dtype=np.int32)    # 列号即股票（各段宽表的股票顺序相同）
    records = []
    for r in rows:
        mask = pool[r] & buyable[r]
        x = np.where(mask, values[r], np.nan)
        z = standardize(x, size[r] if size is not None else None)
        ok = np.isfinite(z) & np.isfinite(fwd[r])
        record: Dict[str, Any] = {"trade_date": m.dates[r], "n": int(ok.sum())}
        if ok.sum() >= 50:
            zr, y = z[ok], fwd[r][ok].astype("float64")
            ranks = _rank(zr)
            record["ic"] = float(np.corrcoef(ranks, _rank(y))[0, 1])
            bucket = np.minimum((ranks - 1) * quantiles // len(zr), quantiles - 1).astype(int)
            for q in range(quantiles):
                chosen = bucket == q
                record["q{}".format(q + 1)] = float(y[chosen].mean()) if chosen.any() else np.nan
            record["pool"] = float(y.mean())
            picked = columns[ok]
            record["_top"], record["_bottom"] = picked[bucket == quantiles - 1], picked[bucket == 0]
            record["regime"] = regime.get(m.dates[r], np.nan)
        records.append(record)
    return records


def summarize(factor: Factor, records: List[Dict[str, Any]], periods_per_year: int, quantiles: int = 5) -> FactorResult:
    frame = pd.DataFrame(records).sort_values("trade_date").reset_index(drop=True)
    for side in ("top", "bottom"):
        sets = frame.get("_" + side)
        turnover = [np.nan]
        if sets is not None:
            for previous, current in zip(sets.iloc[:-1], sets.iloc[1:]):
                ok = isinstance(previous, np.ndarray) and isinstance(current, np.ndarray) and len(current)
                turnover.append(1.0 - len(np.intersect1d(current, previous)) / len(current) if ok else np.nan)
        frame["turnover_" + side] = turnover[: len(frame)]
    frame = frame.drop(columns=[c for c in ("_top", "_bottom") if c in frame])
    result = FactorResult(factor, frame)
    valid = frame.dropna(subset=["ic"]) if "ic" in frame else frame.iloc[0:0]
    if valid.empty:
        result.summary = {"periods": 0}
        return result
    ic = valid["ic"]
    sign = 1 if ic.mean() >= 0 else -1                      # 按 IC 方向决定哪一端是"多头"
    long_q, short_q = ("q{}".format(quantiles), "q1") if sign > 0 else ("q1", "q{}".format(quantiles))
    spread = valid[long_q] - valid[short_q]
    excess = valid[long_q] - valid["pool"]
    group_means = [valid["q{}".format(q + 1)].mean() for q in range(quantiles)]
    monotonic = float(np.corrcoef(np.arange(quantiles), group_means)[0, 1])
    turnover = valid["turnover_top" if sign > 0 else "turnover_bottom"].mean()
    by_regime = valid.groupby("regime")["ic"].mean()
    result.summary = {
        "periods": int(len(valid)),
        "stocks": float(valid["n"].mean()),
        "ic_mean": float(ic.mean()),
        "ic_std": float(ic.std()),
        "icir": float(ic.mean() / ic.std()) if ic.std() > 0 else np.nan,
        "ic_t": float(ic.mean() / ic.std() * math.sqrt(len(ic))) if ic.std() > 0 else np.nan,
        "ic_positive": float((ic > 0).mean()),
        "direction": "正向（越大越好）" if sign > 0 else "反向（越小越好）",
        "long_short_ann": float((1 + spread.mean()) ** periods_per_year - 1),
        "long_short_t": float(spread.mean() / spread.std() * math.sqrt(len(spread))) if spread.std() > 0 else np.nan,
        "long_excess_ann": float((1 + excess.mean()) ** periods_per_year - 1),
        "long_excess_win": float((excess > 0).mean()),
        "monotonicity": monotonic * sign,
        "long_turnover": float(turnover) if pd.notna(turnover) else np.nan,
        "ic_up_market": float(by_regime.get(1.0, np.nan)),
        "ic_down_market": float(by_regime.get(0.0, np.nan)),
        "group_returns": group_means,
    }
    result.yearly = valid.assign(year=valid["trade_date"].str[:4]).groupby("year")["ic"].mean()
    return result


def evaluate_one(m: MarketData, factor: Factor, rows: Sequence[int], pool: np.ndarray, fwd: np.ndarray,
                 buyable: np.ndarray, regime: pd.Series, periods_per_year: int, quantiles: int = 5,
                 neutralize: bool = False) -> FactorResult:
    """在一段已加载的数据上评估一个因子。"""

    records = period_records(m, factor, rows, pool, fwd, buyable, regime, quantiles, neutralize)
    return summarize(factor, records, periods_per_year, quantiles)


def run(
    data: PoolData,
    *,
    start: str,
    end: str,
    spec: PoolSpec = PoolSpec(min_days_listed=120),
    factors: Optional[List[str]] = None,
    freq: str = "W",
    horizon: Optional[int] = None,
    quantiles: int = 5,
    neutralize: bool = False,
    block_periods: Optional[int] = None,
    checkpoint_dir: Optional[str] = None,
    log=print,
) -> Dict[str, Any]:
    """在一个股池、一段时间上评估一组因子。

    按调仓日分段（默认约一年一段）加载数据：每段只加载"回看窗口 + 本段 + 持有期"，
    全市场十几年的评估峰值内存也只有一两百 MB。分段不影响结果——每个调仓日用到的数据完全相同。
    """

    chosen = resolve(factors)
    horizon = horizon or {"D": 1, "W": 5, "M": 20}[freq]
    end = min(end, data.last_date)
    dates = rebalance_dates(data.calendar, start, end, freq)
    if not dates:
        raise ValueError("{} ~ {} 没有调仓日".format(start, end))
    lookback = max(max(f.lookback for f in chosen), 60) + 5      # 60：择时信号的均线
    block_periods = block_periods or {"D": 244, "W": 52, "M": 12}[freq]
    position = {d: i for i, d in enumerate(data.calendar)}
    records: Dict[str, List[Dict[str, Any]]] = {f.name: [] for f in chosen}
    timing_rows, pool_notes, pool_sizes, blocked = [], [], [], 0
    st_unknown = pool_base = 0
    built = data.conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
    for offset in range(0, len(dates), block_periods):
        block = dates[offset: offset + block_periods]
        saved = None
        if checkpoint_dir:
            # 断点：同一份清洗库、同样的参数、同一段日期，算过就直接读结果
            key = repr((built[0] if built else "", spec, [f.name for f in chosen], horizon, quantiles, neutralize,
                        block[0], block[-1], lookback))
            saved = Path(checkpoint_dir) / "block_{}.pkl".format(hashlib.sha1(key.encode("utf-8")).hexdigest()[:16])
            if saved.exists():
                part = pickle.loads(saved.read_bytes())
                log("{} ~ {}：读取已完成的结果".format(block[0], block[-1]))
                for name, items in part["records"].items():
                    records[name] += items
                timing_rows.append(part["timing"])
                pool_notes += [n for n in part["notes"] if n not in pool_notes]
                pool_sizes += part["sizes"]
                blocked += part["blocked"]
                st_unknown += part.get("st_unknown", 0)
                pool_base += part.get("base", 0)
                continue
        first = data.calendar[max(0, position[block[0]] - lookback)]
        last = data.calendar[min(len(data.calendar) - 1, position[block[-1]] + horizon + 1)]
        last = min(last, data.last_date)
        log("{} ~ {}：加载行情、计算股池…".format(block[0], block[-1]))
        m = MarketData(data.panel(first, last, fields_for([f.name for f in chosen])))
        pool_result = build_pool(data, spec, block)
        block_notes = [n for n in pool_result.notes if "ST 状态未知" not in n]     # 汇总后统一提示一次
        block_sizes = pool_result.diagnostics["final"].tolist()
        block_unknown = int(pool_result.diagnostics["st_unknown"].sum())
        block_base = int(pool_result.diagnostics["base"].sum())
        st_unknown += block_unknown
        pool_base += block_base
        pool_notes += [n for n in block_notes if n not in pool_notes]
        pool_sizes += block_sizes
        pool = np.zeros(m.present.shape, dtype=bool)
        col = {s: i for i, s in enumerate(m.symbols)}
        row = {d: i for i, d in enumerate(m.dates)}
        members = pool_result.members
        if len(members):
            pool[members["trade_date"].map(row).to_numpy(), members["symbol"].map(col).to_numpy()] = True
        rows = [row[d] for d in block]
        fwd, buyable = forward_returns(m, horizon)
        states = signals(m)
        forward_index = states["ew_index"].shift(-horizon) / states["ew_index"] - 1.0
        block_timing = pd.DataFrame({"trend": states["trend"], "breadth": states["breadth"],
                                     "forward": forward_index}).loc[block]
        timing_rows.append(block_timing)
        block_blocked = int(sum((pool[r] & ~buyable[r] & np.isfinite(fwd[r])).sum() for r in rows))
        blocked += block_blocked
        block_records = {}
        for factor in chosen:
            block_records[factor.name] = period_records(m, factor, rows, pool, fwd, buyable, states["trend"],
                                                        quantiles, neutralize)
            records[factor.name] += block_records[factor.name]
        if saved is not None:
            saved.parent.mkdir(parents=True, exist_ok=True)
            saved.write_bytes(pickle.dumps({"records": block_records, "timing": block_timing, "notes": block_notes,
                                            "sizes": block_sizes, "blocked": block_blocked,
                                            "st_unknown": block_unknown, "base": block_base}))
        del m, pool, fwd, buyable, states
    if spec.exclude_st and pool_base and st_unknown / pool_base > 0.01:
        pool_notes.append("股池中有 {:.0%} 的（股票, 日期）当天 ST 状态未知，按非 ST 处理。补齐时点 ST 数据："
                          "python -m q_platform.data.reference history".format(st_unknown / pool_base))
    results = [summarize(f, records[f.name], PERIODS_PER_YEAR[freq], quantiles) for f in chosen]
    timing_frame = pd.concat(timing_rows)
    timing = {
        "trend": _timing_stats(timing_frame["trend"], timing_frame["forward"]),
        "breadth_high": _timing_stats((timing_frame["breadth"] > 0.6).astype(float).where(timing_frame["breadth"].notna()),
                                      timing_frame["forward"]),
    }
    return {"results": results, "dates": dates, "horizon": horizon, "freq": freq, "spec": spec,
            "neutralize": neutralize, "pool_notes": pool_notes, "blocked_entries": blocked,
            "pool_size": float(np.mean(pool_sizes)) if pool_sizes else 0.0, "timing": timing,
            "timing_frame": timing_frame}


def _timing_stats(state: pd.Series, forward: pd.Series) -> Dict[str, Dict[str, float]]:
    frame = pd.DataFrame({"state": state, "forward": forward}).dropna()
    return {str(value): {"periods": int(len(g)), "mean": float(g["forward"].mean()),
                         "win_rate": float((g["forward"] > 0).mean())}
            for value, g in frame.groupby("state")}


def as_json(outcome: Dict[str, Any]) -> Dict[str, Any]:
    """给界面用的结构化结果；NaN 转为 null。"""

    def clean(v: Any) -> Any:
        if isinstance(v, dict):
            return {str(k): clean(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v]
        if isinstance(v, (float, np.floating)):
            return float(v) if math.isfinite(v) else None
        return int(v) if isinstance(v, np.integer) else v

    return clean({
        "start": outcome["dates"][0], "end": outcome["dates"][-1], "periods": len(outcome["dates"]), "freq": outcome["freq"],
        "horizon": outcome["horizon"], "pool": outcome["spec"].describe(), "pool_size": outcome["pool_size"], "neutralize": outcome["neutralize"],
        "factors": [dict(r.summary, name=r.factor.name, label=r.factor.label, family=r.factor.family, note=r.factor.note,
                         yearly={} if r.yearly is None else r.yearly.to_dict()) for r in outcome["results"]],
        "timing": outcome["timing"]})


def report(outcome: Dict[str, Any]) -> str:
    """Markdown 格式的评估报告。"""

    results: List[FactorResult] = outcome["results"]
    dates = outcome["dates"]
    lines = [
        "# 单因子评估",
        "",
        "- 区间：{} ~ {}，{} 个调仓日（{}），持有 {} 个交易日；t 日收盘出信号，t+1 日开盘买入".format(
            dates[0], dates[-1], len(dates), {"D": "每日", "W": "每周", "M": "每月"}[outcome["freq"]], outcome["horizon"]),
        "- 股池：{}，平均 {:.0f} 只；{}".format(outcome["spec"].describe(), outcome["pool_size"],
                                         "因子已做市值中性" if outcome["neutralize"] else "未做市值中性"),
        "- 次日停牌或开盘涨停、买不进而被剔除的（股票, 期）共 {:,} 个".format(outcome["blocked_entries"]),
        "- 不含交易成本",
        "",
        "## 总表",
        "",
        "| 因子 | 名称 | 方向 | IC 均值 | ICIR | IC t值 | IC>0 | 多空年化 | 多头超额年化 | 多头跑赢期占比 | 单调性 | 多头换手 | 上行市 IC | 下行市 IC |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    ordered = sorted(results, key=lambda r: -abs(r.summary.get("icir", 0) or 0))
    for r in ordered:
        s = r.summary
        if not s.get("periods"):
            lines.append("| {} | {} | 数据不足 |".format(r.factor.name, r.factor.label))
            continue
        lines.append("| {} | {} | {} | {:+.3f} | {:+.2f} | {:+.1f} | {:.0%} | {:+.1%} | {:+.1%} | {:.0%} | {:+.2f} | {:.0%} | {:+.3f} | {:+.3f} |".format(
            r.factor.name, r.factor.label, "+" if s["direction"].startswith("正") else "−", s["ic_mean"], s["icir"],
            s["ic_t"], s["ic_positive"], s["long_short_ann"], s["long_excess_ann"], s["long_excess_win"],
            s["monotonicity"], s["long_turnover"], s["ic_up_market"], s["ic_down_market"]))
    lines += [
        "",
        "读法：IC 是因子值与下期收益的秩相关；|IC| 0.02~0.03 已有参考价值，0.05 以上算强。ICIR = IC 均值 / IC 标准差，"
        "衡量稳定性。方向“−”表示越小越好（反转）。多头 = 按方向最好的五分之一，超额相对股池等权平均。"
        "上行 / 下行市：t 日等权全 A 指数在 60 日均线之上 / 之下。",
        "",
        "## 分组收益（每期平均，%）",
        "",
        "| 因子 | " + " | ".join("Q{}".format(q + 1) for q in range(len(ordered[0].summary.get("group_returns", [0] * 5)))) + " |",
        "| --- |" + " ---: |" * len(ordered[0].summary.get("group_returns", [0] * 5)),
    ]
    for r in ordered:
        groups = r.summary.get("group_returns")
        if groups:
            lines.append("| {} | {} |".format(r.factor.name, " | ".join("{:+.2f}".format(g * 100) for g in groups)))
    years = sorted({y for r in results if r.yearly is not None for y in r.yearly.index})
    lines += ["", "## 分年度 IC 均值", "", "| 因子 | " + " | ".join(years) + " |", "| --- |" + " ---: |" * len(years)]
    for r in ordered:
        if r.yearly is not None:
            lines.append("| {} | {} |".format(r.factor.name, " | ".join(
                "{:+.3f}".format(r.yearly[y]) if y in r.yearly.index else "" for y in years)))
    lines += ["", "## 择时信号（等权全 A，下一期收益）", "", "| 信号 | 状态 | 期数 | 平均收益 | 上涨占比 |", "| --- | --- | ---: | ---: | ---: |"]
    labels = {"trend": {"1.0": "60日均线上", "0.0": "60日均线下"}, "breadth_high": {"1.0": "超过 60% 的股票在 20 日线上", "0.0": "不到 60%"}}
    for name, states in outcome["timing"].items():
        for state, stats in states.items():
            lines.append("| {} | {} | {} | {:+.2%} | {:.0%} |".format(name, labels[name].get(state, state), stats["periods"],
                                                                     stats["mean"], stats["win_rate"]))
    if outcome["pool_notes"]:
        lines += ["", "## 股池提示", ""] + ["- " + n for n in outcome["pool_notes"]]
    return "\n".join(lines) + "\n"
