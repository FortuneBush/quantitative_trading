"""分笔滚动回测（tranche）：逐日记账，现金 + 持仓 = 净值。

时间顺序（与因子评估一致，不用任何未来信息）：

    t 日收盘   在股池内按分数排序，选前 top_n 只（不超过股池的 max_pick_ratio）
    t+1 开盘   处理到期的分笔、买入新的一笔；以开盘价成交
    t+1+H 开盘 这一笔到期（周频 / 月频策略设 until_next_signal：持有到下一个调仓日的次日开盘，
               节假日让一周只有三四个交易日时，也不会出现两笔重叠、现金不够买新一笔的情况）

* 资金：同时最多有 ``tranches`` 笔在途，每笔用开盘时净值的 1/tranches（乘以择时仓位），不超过可用现金；
  例如每天出信号、持有 2 天 = 每笔半仓，即"半仓滚动"。没用掉的钱是现金，收益为 0。
  设了 ``exposure_by_count`` 时，降仓位是少选几只（top_n × 仓位，四舍五入）、每只金额不变：
  小资金每只只有一两手，没法每只减半。
* 续持：到期的股票如果又被新信号选中，直接转入新的一笔，不卖出再买回（省掉无谓的换手和成本）；
  它的市值偏离这一笔的等权目标超过 ``rebalance_band`` 时减仓或加仓回到目标，否则不动。
  不调权重的话，涨多了的股票会越拿越重，组合悄悄变成"重仓少数几只"。
* 持仓缓冲：给了 ``hold_ratio`` 时，手里的股票排名仍在股池前 hold_ratio 就优先保留，空出来的名额才从最高分往下补。
* 买不进：t+1 停牌、以涨停价开盘、或开盘涨幅超过 ``buy_gap_limit`` 的股票这一笔不买（不递补）。
* 卖不出：到期日停牌或以跌停价开盘，顺延到下一个能卖的开盘；股票此后再也没有成交（退市）时，
  按最后一个收盘价 × ``delist_recovery`` 强制了结并计数（默认 1.0 偏乐观，报告里会提示）。
* 股数：按不复权开盘价整手（100 股）买入；持仓用后复权价估值，分红送股不会产生假的盈亏。
* 成本：见 ``cost.CostModel``，按每一笔实际成交额计算（最低佣金对小资金影响很大）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd

from q_platform.factors.library import MarketData
from q_platform.strategy.cost import CostModel

LIMIT_TOL = 0.0049


@dataclass(frozen=True)
class BacktestConfig:
    hold_days: int = 5                   # 每笔持有的交易日数 H
    tranches: int = 1                    # 同时在途的笔数；每笔用 1/tranches 的净值
    top_n: int = 30
    max_pick_ratio: float = 0.2          # 选股数不超过当天可选股票的这个比例，避免"买整个池子"
    capital: float = 1_000_000.0
    cost: CostModel = CostModel()
    buy_gap_limit: Optional[float] = None
    lot_size: int = 100
    until_next_signal: bool = False      # True：持有到下一个调仓日（周频 / 月频），而不是固定 hold_days 天
    hold_ratio: Optional[float] = None   # 持仓缓冲：手里的股票只要排名还在股池前这个比例内就继续拿，掉出去才换
    delist_recovery: float = 1.0         # 退市了结时按最后收盘价的几成收回；压力测试时调低
    rebalance_band: float = 0.25         # 续持股票市值偏离目标超过 ±25% 才调整，避免为小偏差交易
    exposure_by_count: bool = False      # 仓位系数小于 1 时按比例少选几只（每只金额不变）；否则每只按比例少买


@dataclass
class Tranche:
    entry_row: int
    exit_row: int
    cols: np.ndarray
    units: np.ndarray                    # 后复权价计的"份数"：市值 = units × 后复权价


@dataclass
class BacktestResult:
    daily: pd.DataFrame                  # 每日：nav, cash, holdings, exposure, positions, bought, sold, cost
    trades: pd.DataFrame                 # 每笔成交：date, symbol, side, shares, price, amount, cost
    signals: pd.DataFrame                # 每个调仓日：picked, held, carried, blocked, budget
    notes: List[str] = field(default_factory=list)
    positions: Optional[pd.DataFrame] = None   # 最后一天收盘的持仓：symbol, units, value, due（到期没卖掉）


def _pick(score: np.ndarray, mask: np.ndarray, top_n: int, max_ratio: float,
          held: Sequence[int] = (), hold_ratio: Optional[float] = None) -> np.ndarray:
    """按分数从高到低选；给了 hold_ratio 时，已持有且排名仍在前 hold_ratio 的优先保留。"""

    ok = mask & np.isfinite(score)
    n = int(ok.sum())
    if n == 0:
        return np.array([], dtype=int)
    k = max(1, min(top_n, int(n * max_ratio)))
    cols = np.where(ok)[0]
    ranked = cols[np.argsort(-score[cols], kind="stable")]
    if hold_ratio is None or not len(held):
        return ranked[:k]
    kept = ranked[: max(k, int(n * hold_ratio))]
    kept = kept[np.isin(kept, np.asarray(list(held), dtype=int))][:k]
    fresh = ranked[~np.isin(ranked, kept)][: k - len(kept)]
    return np.concatenate([kept, fresh])


def _mark(open_row: np.ndarray, price_row: np.ndarray, present_row: np.ndarray, cols: np.ndarray) -> np.ndarray:
    """开盘估值：有成交用开盘价，停牌用之前的收盘价。"""

    return np.where(present_row[cols] & np.isfinite(open_row[cols]), open_row[cols], price_row[cols])


def run_backtest(m: MarketData, score: np.ndarray, pool: np.ndarray, signal_rows: Sequence[int],
                 config: BacktestConfig, exposure: Optional[Dict[int, float]] = None,
                 start_row: int = 0, down_limit: Optional[np.ndarray] = None,
                 delisted: Optional[np.ndarray] = None) -> BacktestResult:
    """score：日期 × 股票的分数（只在 signal_rows 上有意义）；exposure：调仓日 -> 仓位系数 [0, 1]。

    delisted：已知退市的股票（布尔向量）。不给时把"之后再无成交"当作退市；数据的最后几天会把停牌误判成退市，
    所以逐日推进的模拟盘必须给。
    """

    n, k = m.present.shape
    raw_open = m.open.astype("float64")
    open_adj = m.open_adj.astype("float64")
    price = m.price.astype("float64")                       # 后复权收盘价，停牌沿用之前的
    up_limit = m.up_limit.astype("float64")
    down = down_limit if down_limit is not None else m.panel.values.get("down_limit")
    down = np.full((n, k), np.nan) if down is None else down.astype("float64")
    raw_close = m.panel.values["close"].astype("float64")
    prev_close = np.vstack([np.full((1, k), np.nan), pd.DataFrame(raw_close).ffill().to_numpy()[:-1]])
    last_traded = np.where(m.present.any(axis=0), n - 1 - np.argmax(m.present[::-1], axis=0), -1)
    if delisted is not None:
        last_traded = np.where(delisted, last_traded, n)
    signal_set = set(int(r) for r in signal_rows)
    cost = config.cost
    H = max(1, int(config.hold_days))
    ordered = sorted(signal_set)
    next_signal = {a: b for a, b in zip(ordered, ordered[1:])}

    cash = float(config.capital)
    open_tranches: List[Tranche] = []
    lingering: List[Tranche] = []                          # 到期但没卖掉的部分
    daily_rows, trade_rows, signal_rows_out = [], [], []
    forced_exits = blocked_buys = suspended_days = limit_down_days = 0
    dates = m.dates

    for d in range(start_row, n):
        day = dates[d]
        bought = sold = paid = 0.0
        due = [t for t in open_tranches if t.exit_row <= d] + lingering
        open_tranches = [t for t in open_tranches if t.exit_row > d]
        lingering = []
        held = set(int(c) for t in due for c in t.cols)

        # ---- 今天开盘要建的一笔：信号来自前一个交易日收盘 ----
        s = d - 1
        is_signal = s >= 0 and s in signal_set
        picks = buy_cols = np.array([], dtype=int)
        blocked = 0
        share = 1.0
        if is_signal:
            share = 1.0 if exposure is None else float(exposure.get(s, 1.0))
            count = config.top_n
            if config.exposure_by_count and share < 1.0:
                count = int(config.top_n * max(0.0, share) + 0.5)
            if count > 0:
                picks = _pick(score[s], pool[s], count, config.max_pick_ratio, held, config.hold_ratio)
            ok = m.present[d, picks] & np.isfinite(raw_open[d, picks]) & (raw_open[d, picks] > 0)
            ok &= ~(np.isfinite(up_limit[d, picks]) & (raw_open[d, picks] >= up_limit[d, picks] - LIMIT_TOL))
            if config.buy_gap_limit is not None:
                with np.errstate(invalid="ignore"):
                    gap = raw_open[d, picks] / prev_close[d, picks] - 1.0
                ok &= ~(gap >= config.buy_gap_limit)
            blocked = sum(1 for c, can in zip(picks, ok) if not can and int(c) not in held)
            blocked_buys += blocked
            buy_cols = picks[ok]
        # 已经持有又被选中的，不管今天能不能买都继续拿着（涨停开盘、停牌不影响"不卖"）
        wanted = set(int(c) for c in picks if int(c) in held)

        # ---- 开盘：到期的分笔里，仍被选中的股票直接转入新的一笔（不卖不买），其余卖出 ----
        carried: Dict[int, float] = {}
        for t in due:
            keep = np.ones(len(t.cols), dtype=bool)
            for i, c in enumerate(t.cols):
                c = int(c)
                if c in wanted:
                    carried[c] = carried.get(c, 0.0) + float(t.units[i])
                    keep[i] = False
                    continue
                suspended = not bool(m.present[d, c])
                limit_down = (not suspended) and np.isfinite(down[d, c]) and raw_open[d, c] <= down[d, c] + LIMIT_TOL
                if not suspended and not limit_down:
                    value = t.units[i] * open_adj[d, c]
                    fee = cost.sell_cost(value, day, raw_open[d, c])
                    cash += value - fee
                    sold += value
                    paid += fee
                    trade_rows.append((day, m.symbols[c], "sell", value / raw_open[d, c], raw_open[d, c], value, fee))
                    keep[i] = False
                elif suspended and last_traded[c] < d:
                    value = t.units[i] * price[d, c] * config.delist_recovery      # 退市了结
                    fee = cost.sell_cost(value, day)
                    cash += value - fee
                    sold += value
                    paid += fee
                    forced_exits += 1
                    trade_rows.append((day, m.symbols[c], "delisted", np.nan, np.nan, value, fee))
                    keep[i] = False
                elif suspended:
                    suspended_days += 1
                else:
                    limit_down_days += 1
            if keep.any():
                lingering.append(Tranche(t.entry_row, d + 1, t.cols[keep], t.units[keep]))

        # ---- 开盘：买入新选中、手里还没有的股票 ----
        if is_signal:
            carried_cols = np.array(sorted(carried), dtype=int)
            carried_units = np.array([carried[c] for c in carried_cols])
            holdings_open = sum(float((t.units * _mark(open_adj[d], price[d], m.present[d], t.cols)).sum())
                                for t in open_tranches + lingering)
            if len(carried_cols):
                holdings_open += float((carried_units * _mark(open_adj[d], price[d], m.present[d], carried_cols)).sum())
            nav_open = cash + holdings_open
            target = nav_open * share / max(1, config.tranches)
            units_of = {int(c): float(u) for c, u in zip(carried_cols, carried_units)}
            members = len(set(int(c) for c in buy_cols) | set(carried))
            if members and target > 0:
                per = target / members
                # 续持的股票偏离目标市值超过 rebalance_band 时调回去：先减仓（回笼现金），再加仓和买新股
                for c in sorted(carried):
                    if not m.present[d, c] or (np.isfinite(down[d, c]) and raw_open[d, c] <= down[d, c] + LIMIT_TOL):
                        continue                                   # 停牌或开盘跌停，减不了仓
                    value = units_of[c] * open_adj[d, c]
                    if value > per * (1 + config.rebalance_band):
                        lots = int((value - per) / (raw_open[d, c] * config.lot_size))
                        if lots > 0:
                            amount = lots * config.lot_size * raw_open[d, c]
                            fee = cost.sell_cost(amount, day, raw_open[d, c])
                            cash += amount - fee
                            sold += amount
                            paid += fee
                            units_of[c] -= amount / open_adj[d, c]
                            trade_rows.append((day, m.symbols[c], "trim", lots * config.lot_size, raw_open[d, c],
                                               amount, fee))
                for c in buy_cols:
                    c = int(c)
                    want = per
                    if c in carried:
                        value = units_of[c] * open_adj[d, c]
                        if value >= per * (1 - config.rebalance_band):
                            continue
                        want = per - value
                    px = raw_open[d, c]
                    lot_value = px * config.lot_size
                    buy_rate = 1 + cost.commission_rate + cost.transfer_rate + cost.slippage(px)
                    lots = int(want / (lot_value * buy_rate))
                    # 现金略少于目标时（取整、最低佣金）按现金能买的手数买，而不是整只放弃
                    affordable = int(max(0.0, cash - cost.min_commission) / (lot_value * buy_rate))
                    lots = min(lots, affordable)
                    if lots <= 0:
                        continue
                    amount = lots * lot_value
                    fee = cost.buy_cost(amount, px)
                    if amount + fee > cash:
                        continue
                    cash -= amount + fee
                    bought += amount
                    paid += fee
                    units_of[c] = units_of.get(c, 0.0) + amount / open_adj[d, c]
                    trade_rows.append((day, m.symbols[c], "buy" if c not in carried else "add", lots * config.lot_size,
                                       px, amount, fee))
            got_cols = [c for c, u in units_of.items() if u > 0]
            got_units = [units_of[c] for c in got_cols]
            if got_cols:
                exit_row = d + H
                if config.until_next_signal:
                    exit_row = next_signal.get(s, s + H) + 1           # 下一个调仓日的次日开盘换仓
                open_tranches.append(Tranche(d, exit_row, np.array(got_cols, dtype=int), np.array(got_units)))
            signal_rows_out.append((dates[s], len(picks), len(got_cols), len(carried_cols), blocked, target))

        # ---- 收盘：估值 ----
        holdings = 0.0
        positions = 0
        for t in open_tranches + lingering:
            holdings += float((t.units * price[d, t.cols]).sum())
            positions += len(t.cols)
        nav = cash + holdings
        daily_rows.append((day, nav, cash, holdings, holdings / nav if nav > 0 else 0.0, positions, bought, sold, paid))

    daily = pd.DataFrame(daily_rows, columns=["date", "nav", "cash", "holdings", "exposure", "positions",
                                              "bought", "sold", "cost"]).set_index("date")
    trades = pd.DataFrame(trade_rows, columns=["date", "symbol", "side", "shares", "price", "amount", "cost"])
    signals = pd.DataFrame(signal_rows_out, columns=["date", "picked", "held", "carried", "blocked", "budget"]
                           ).set_index("date")
    notes = []
    if blocked_buys:
        notes.append("{} 次因次日停牌 / 开盘涨停{}买不进，该笔少买（不递补）".format(
            blocked_buys, " / 开盘涨幅过大" if config.buy_gap_limit is not None else ""))
    if suspended_days or limit_down_days:
        notes.append("到期该卖但卖不出、顺延到下一个开盘：停牌 {} 次、开盘跌停 {} 次（按持仓 × 天计）".format(
            suspended_days, limit_down_days))
    if forced_exits:
        notes.append("{} 次持仓股票之后再无成交（退市），按最后收盘价的 {:.0%} 了结{}".format(
            forced_exits, config.delist_recovery, "，结果偏乐观" if config.delist_recovery >= 1 else ""))
    held = [(m.symbols[int(c)], float(u), float(u * price[n - 1, int(c)]), late)
            for group, late in ((open_tranches, False), (lingering, True)) for t in group for c, u in zip(t.cols, t.units)]
    positions = pd.DataFrame(held, columns=["symbol", "units", "value", "due"])
    return BacktestResult(daily, trades, signals, notes, positions)
