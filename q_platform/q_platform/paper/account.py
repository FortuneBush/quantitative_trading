"""模拟盘账本（data/paper.db）。

* 每个调仓日收盘后，用当天及以前的数据算出全股池分数，**冻结入账**，以后不再改；
* 成交、持仓、净值由"冻结的分数 + 实际行情"用回测的同一个引擎重放得到，口径与回测完全一致；
* 每个信号记录生成时间：早于成交日 09:15 的是"事前"，否则是"补录"（数据更新晚了，按当时该有的信号补记）；
* 净值和成交只追加。重放结果与已入账的历史不一致时（来源修订了行情），保留原账并报警；
* 账户绑定策略的全部参数，参数变了拒绝续跑，只能另开账户。开户以后策略定义里新加的字段，只要这个策略没用上（还是默认值），
  不算参数变了（见 same_spec）：2026-12-23 给策略加了"排除条件""按只数降仓"两个可选项，账户曾因此被误拦了一个星期。
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from q_platform.data.reference import SHANGHAI
from q_platform.factors.library import PANEL_FIELDS, MarketData
from q_platform.strategy import library
from q_platform.strategy.backtest import BacktestConfig, BacktestResult, _pick, run_backtest
from q_platform.strategy.cost import CostModel
from q_platform.strategy.runner import _index_returns, score_on
from q_platform.universe.pool import PoolData

DDL = """
CREATE TABLE IF NOT EXISTS accounts (
    name TEXT PRIMARY KEY, strategy TEXT NOT NULL, spec TEXT NOT NULL, capital REAL NOT NULL,
    first_signal TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals (
    account TEXT NOT NULL, signal_date TEXT NOT NULL, exec_date TEXT NOT NULL, created_at TEXT NOT NULL,
    timely INTEGER NOT NULL, stocks INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (account, signal_date));
CREATE TABLE IF NOT EXISTS scores (
    account TEXT NOT NULL, signal_date TEXT NOT NULL, symbol TEXT NOT NULL, score REAL NOT NULL,
    PRIMARY KEY (account, signal_date, symbol)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS nav (
    account TEXT NOT NULL, date TEXT NOT NULL, nav REAL NOT NULL, cash REAL NOT NULL, holdings REAL NOT NULL,
    positions INTEGER NOT NULL, bought REAL NOT NULL, sold REAL NOT NULL, cost REAL NOT NULL, pool_ew REAL,
    recorded_at TEXT NOT NULL, PRIMARY KEY (account, date));
CREATE TABLE IF NOT EXISTS trades (
    account TEXT NOT NULL, date TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, shares REAL, price REAL,
    amount REAL NOT NULL, cost REAL NOT NULL, PRIMARY KEY (account, date, symbol, side));
"""
OPEN_TIME = "09:15"
# 账本按开户时的成本口径重放，不跟着回测默认值变：回测 2026-12-22 起默认计滑点，改这里会让已入账的净值和成交对不上
PAPER_COST = CostModel(slippage_rate=0.0, slippage_ticks=0.0)
MIN_COVERAGE = 0.97            # 最新一天有行情的股票数低于前几天的这个比例，视为数据还没更新完


class PaperError(RuntimeError):
    pass


@dataclass
class Replay:
    result: BacktestResult
    pool_ew: pd.Series
    market: MarketData
    account: Dict[str, Any]
    signals: List[Dict[str, Any]]


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    return conn


def _now(now: Optional[datetime]) -> datetime:
    return (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI)


def _week(day: str):
    return pd.Timestamp(day).isocalendar()[:2]


def next_trading_day(calendar: List[str], day: str) -> str:
    later = [d for d in calendar if d > day]
    if not later:
        raise PaperError("交易日历只到 {}，不知道下一个交易日，先更新交易日历".format(calendar[-1]))
    return later[0]


def signal_days(calendar: List[str], start: str, end: str) -> List[str]:
    """[start, end] 里每周最后一个交易日。用完整日历判断：数据只到周三时，周三不是调仓日。"""

    out = []
    for i, d in enumerate(calendar):
        if start <= d <= end:
            if i + 1 >= len(calendar):
                raise PaperError("交易日历只到 {}，无法判断它是不是本周最后一个交易日，先更新交易日历".format(d))
            if _week(calendar[i + 1]) != _week(d):
                out.append(d)
    return out


def _text(value: Any, stored: str) -> str:
    """和 repr() 一样的写法，只是省掉"stored 里没有、而且现在还是默认值"的字段。"""

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        parts = []
        for f in dataclasses.fields(value):
            if not f.repr:
                continue
            v = getattr(value, f.name)
            default = f.default if f.default is not dataclasses.MISSING else f.default_factory() if f.default_factory is not dataclasses.MISSING else dataclasses.MISSING
            known = re.search(r"(?<![A-Za-z0-9_]){}=".format(re.escape(f.name)), stored) is not None
            if not known and default is not dataclasses.MISSING and v == default:
                continue
            parts.append("{}={}".format(f.name, _text(v, stored)))
        return "{}({})".format(type(value).__qualname__, ", ".join(parts))
    if isinstance(value, tuple) and any(dataclasses.is_dataclass(x) for x in value):
        return "({}{})".format(", ".join(_text(x, stored) for x in value), "," if len(value) == 1 else "")
    return repr(value)


def same_spec(spec: Any, stored: str) -> bool:
    """现在的策略定义和开户时存下的那一份（repr 文本）是不是同一套参数。

    开户之后策略定义里新加的字段，如果这个策略没用上（值还是默认值），不算改了参数；开户时就有的字段变了值，或者新字段被启用了，都算。
    判断"开户时有没有这个字段"看存下的文本里有没有"字段名="，认错了只会多拦，不会放过。
    """

    return _text(spec, stored) == stored


def _code_version() -> str:
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha1()
    for name in ("strategy/backtest.py", "strategy/signals.py", "strategy/cost.py", "factors/library.py", "universe/pool.py"):
        digest.update((root / name).read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:12]


def check_ready(data: PoolData) -> None:
    """最新一天的行情必须基本到齐，否则信号和净值都是错的。"""

    days = [d for d in data.calendar if d <= data.last_date][-6:]
    counts = [data.conn.execute("SELECT COUNT(*) FROM daily WHERE trade_date = ? AND substr(symbol, 1, 1) IN ('0', '3', '6') "
                                "AND symbol IN (SELECT symbol FROM symbol_state WHERE asset_type = 'stock')", (d,)).fetchone()[0]
              for d in days]
    usual = float(np.median(counts[:-1])) if len(counts) > 1 else counts[-1]
    if counts[-1] < MIN_COVERAGE * usual:
        raise PaperError("{} 只有 {} 只沪深股票有行情（前几天约 {:.0f} 只），数据还没更新完".format(days[-1], counts[-1], usual))


def _account(conn: sqlite3.Connection, name: str) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise PaperError("没有模拟账户 {}".format(name))
    return dict(row)


def create(conn: sqlite3.Connection, data: PoolData, strategy: str, *, name: Optional[str] = None, capital: float = 300_000.0,
           first_signal: Optional[str] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """开户。first_signal 默认是数据里最近一个调仓日。"""

    spec = library.get(strategy)
    if spec.freq != "W" or spec.timing is not None:
        raise PaperError("模拟盘目前只支持周频、不带择时的策略")
    name = name or strategy
    if conn.execute("SELECT 1 FROM accounts WHERE name = ?", (name,)).fetchone():
        raise PaperError("账户 {} 已经存在".format(name))
    recent = signal_days(data.calendar, data.calendar[max(0, data.calendar.index(data.last_date) - 10)], data.last_date)
    first_signal = first_signal or recent[-1]
    if first_signal not in signal_days(data.calendar, first_signal, first_signal):
        raise PaperError("{} 不是调仓日（每周最后一个交易日）".format(first_signal))
    with conn:
        conn.execute("INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?)",
                     (name, strategy, repr(spec), float(capital), first_signal, _now(now).isoformat(timespec="seconds")))
    return _account(conn, name)


def _freeze_signals(conn: sqlite3.Connection, data: PoolData, account: Dict[str, Any], now: datetime) -> List[str]:
    spec = library.get(account["strategy"])
    done = {r[0] for r in conn.execute("SELECT signal_date FROM signals WHERE account = ?", (account["name"],))}
    added = []
    for day in signal_days(data.calendar, account["first_signal"], data.last_date):
        if day in done:
            continue
        m, _, members, score = score_on(data, spec, day)
        ok = np.where(members & np.isfinite(score))[0]
        if len(ok) < 5 * spec.top_n:
            raise PaperError("{} 只有 {} 只股票有分数，数据不完整".format(day, len(ok)))
        execute = next_trading_day(data.calendar, day)
        timely = now.strftime("%Y-%m-%d %H:%M") < "{} {}".format(execute, OPEN_TIME)
        with conn:
            conn.execute("INSERT INTO signals VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (account["name"], day, execute, now.isoformat(timespec="seconds"), int(timely), len(ok), _code_version()))
            conn.executemany("INSERT INTO scores VALUES (?, ?, ?, ?)",
                             [(account["name"], day, m.symbols[c], float(score[c])) for c in ok])
        added.append(day)
    return added


def _config(account: Dict[str, Any]) -> BacktestConfig:
    spec = library.get(account["strategy"])
    return BacktestConfig(hold_days=spec.hold_days, tranches=1, top_n=spec.top_n, capital=account["capital"], cost=PAPER_COST,
                          buy_gap_limit=spec.buy_gap_limit, until_next_signal=True, hold_ratio=spec.hold_ratio)


def replay(conn: sqlite3.Connection, data: PoolData, name: str) -> Replay:
    account = _account(conn, name)
    if not same_spec(library.get(account["strategy"]), account["spec"]):
        raise PaperError("策略 {} 的参数在开户后改过，账户 {} 不能续跑；请另开账户".format(account["strategy"], name))
    signals = [dict(r) for r in conn.execute("SELECT * FROM signals WHERE account = ? ORDER BY signal_date", (name,))]
    if not signals:
        raise PaperError("账户 {} 还没有信号".format(name))
    m = MarketData(data.panel(signals[0]["signal_date"], data.last_date, list(PANEL_FIELDS) + ["down_limit"]))
    row = {d: i for i, d in enumerate(m.dates)}
    col = {s: i for i, s in enumerate(m.symbols)}
    score = np.full(m.present.shape, np.nan)
    for s in signals:
        for symbol, value in conn.execute("SELECT symbol, score FROM scores WHERE account = ? AND signal_date = ?",
                                          (name, s["signal_date"])):
            if symbol in col:
                score[row[s["signal_date"]], col[symbol]] = value
    pool = np.isfinite(score)
    rows = [row[s["signal_date"]] for s in signals]
    gone = {r[0] for r in data.conn.execute("SELECT symbol FROM raw.security_list WHERE delist_date IS NOT NULL AND delist_date <= ?",
                                            (data.last_date,))}
    delisted = np.array([s in gone for s in m.symbols])
    result = run_backtest(m, score, pool, rows, _config(account), start_row=rows[0], delisted=delisted)
    ew, last = [], None
    for i in range(len(m.dates)):
        r = m.ret[i, pool[last]] if last is not None else np.array([])
        r = r[np.isfinite(r)]
        ew.append(float(np.clip(r, -0.5, 1.0).mean()) if len(r) else 0.0)
        if i in rows:
            last = i
    return Replay(result, pd.Series(ew, index=m.dates), m, account, signals)


def update(conn: sqlite3.Connection, data: PoolData, name: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """补上缺的信号，重放到最新一天，把新的净值和成交追加入账。"""

    check_ready(data)
    moment = _now(now)
    account = _account(conn, name)
    if not same_spec(library.get(account["strategy"]), account["spec"]):
        raise PaperError("策略 {} 的参数在开户后改过，账户 {} 不能续跑；请另开账户".format(account["strategy"], name))
    added = _freeze_signals(conn, data, account, moment)
    r = replay(conn, data, name)
    booked = {x["date"]: x["nav"] for x in conn.execute("SELECT date, nav FROM nav WHERE account = ?", (name,))}
    revised = [(d, booked[d], float(v)) for d, v in r.result.daily["nav"].items() if d in booked and abs(v / booked[d] - 1) > 1e-6]
    fresh = [d for d in r.result.daily.index if d not in booked]
    stamp = moment.isoformat(timespec="seconds")
    with conn:
        for d in fresh:
            x = r.result.daily.loc[d]
            conn.execute("INSERT INTO nav VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (name, d, float(x.nav), float(x.cash), float(x.holdings), int(x.positions), float(x.bought), float(x.sold),
                          float(x.cost), float(r.pool_ew[d]), stamp))
        for t in r.result.trades[r.result.trades["date"].isin(fresh)].itertuples(index=False):
            conn.execute("INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)", (name, t.date, t.symbol, t.side,
                         None if t.shares != t.shares else float(t.shares), None if t.price != t.price else float(t.price),
                         float(t.amount), float(t.cost)))
    return {"account": name, "new_signals": added, "new_days": fresh, "revised": revised, "replay": r}


def orders(conn: sqlite3.Connection, data: PoolData, name: str, r: Optional[Replay] = None) -> Optional[Dict[str, Any]]:
    """最近一个信号还没成交时，下一个交易日开盘的计划：买入（按最新收盘价估算手数）、卖出、继续持有。"""

    r = r or replay(conn, data, name)
    last = r.signals[-1]
    if last["exec_date"] <= data.last_date:
        return None
    m, config = r.market, _config(r.account)
    col = {s: i for i, s in enumerate(m.symbols)}
    held = r.result.positions.groupby("symbol")["units"].sum() if len(r.result.positions) else pd.Series(dtype=float)
    score = np.full(len(m.symbols), np.nan)
    for symbol, value in conn.execute("SELECT symbol, score FROM scores WHERE account = ? AND signal_date = ?",
                                      (name, last["signal_date"])):
        if symbol in col:
            score[col[symbol]] = value
    picks = [m.symbols[c] for c in _pick(score, np.isfinite(score), config.top_n, config.max_pick_ratio,
                                         [col[s] for s in held.index], config.hold_ratio)]
    nav = float(r.result.daily["nav"].iloc[-1])
    per = nav / len(picks)
    close = pd.DataFrame(m.panel.values["close"]).ffill().to_numpy()[-1]
    buy = []
    for s in picks:
        if s not in held.index:
            px = float(close[col[s]])
            buy.append({"symbol": s, "close": round(px, 2), "shares": int(per / (px * config.lot_size)) * config.lot_size})
    return {"signal_date": last["signal_date"], "exec_date": last["exec_date"], "buy": buy,
            "sell": [s for s in held.index if s not in picks], "hold": [s for s in picks if s in held.index]}


def status(conn: sqlite3.Connection, data: PoolData, name: str, r: Optional[Replay] = None) -> str:
    """Markdown 状态报告。"""

    r = r or replay(conn, data, name)
    a, spec = r.account, library.get(r.account["strategy"])
    nav = pd.read_sql_query("SELECT * FROM nav WHERE account = ? ORDER BY date", conn, params=(name,)).set_index("date")
    names = dict(data.conn.execute("SELECT symbol, name FROM raw.instruments").fetchall())
    total = nav["nav"].iloc[-1] / a["capital"] - 1
    created = a["created_at"][:10]
    lines = ["# 模拟盘：{}（{}）".format(spec.label, name), "",
             "- 本金 {:,.0f} 元，{} 开户，首个信号 {}；数据到 {}".format(a["capital"], created, a["first_signal"], nav.index[-1]),
             "- 净值 {:,.0f} 元（{:+.2%}），现金 {:,.0f} 元，持仓 {} 只；累计成本 {:,.0f} 元".format(
                 nav["nav"].iloc[-1], total, nav["cash"].iloc[-1], int(nav["positions"].iloc[-1]), nav["cost"].sum())]
    days = list(nav.index)
    index = _index_returns(data, days) if len(days) > 1 else pd.DataFrame(index=days)
    ret = nav["nav"].pct_change()
    ret.iloc[0] = nav["nav"].iloc[0] / a["capital"] - 1
    frame = pd.DataFrame({"模拟盘": ret, "股池等权": nav["pool_ew"]}).join(index)
    # 开户那天之前的行情在开户时已经可见，只有开户当天及以后才算真正的事前检验
    lines += ["", "| 区间 | 交易日 | " + " | ".join(frame.columns) + " |", "| --- | ---: |" + " ---: |" * len(frame.columns)]
    for label, part in (("全部", frame.iloc[1:]), ("开户以后（事前检验）", frame[frame.index >= created])):
        cells = " | ".join("{:+.2%}".format((1 + part[c].fillna(0)).prod() - 1) if len(part) else "—" for c in frame.columns)
        lines.append("| {} | {} | {} |".format(label, len(part), cells))
    lines += ["", "## 信号", "", "| 信号日 | 成交日 | 生成时间 | 性质 |", "| --- | --- | --- | --- |"]
    for s in r.signals[-8:]:
        lines.append("| {} | {} | {} | {} |".format(s["signal_date"], s["exec_date"], s["created_at"][:16].replace("T", " "),
                                                    "事前" if s["timely"] else "补录"))
    plan = orders(conn, data, name, r)
    if plan:
        show = lambda s: "{} {}".format(s, names.get(s, ""))  # noqa: E731
        lines += ["", "## {} 开盘计划（按 {} 信号）".format(plan["exec_date"], plan["signal_date"]), "",
                  "- 卖出 {} 只：{}".format(len(plan["sell"]), "、".join(map(show, plan["sell"])) or "无"),
                  "- 继续持有 {} 只".format(len(plan["hold"])), "- 买入 {} 只（按最新收盘价估算）：".format(len(plan["buy"])), "",
                  "| 代码 | 名称 | 收盘价 | 估算股数 |", "| --- | --- | ---: | ---: |"]
        lines += ["| {} | {} | {:.2f} | {} |".format(b["symbol"], names.get(b["symbol"], ""), b["close"], b["shares"]) for b in plan["buy"]]
    else:
        lines += ["", "下一个调仓信号在本周最后一个交易日收盘后产生。"]
    if len(r.result.positions):
        m = r.market
        col = {s: i for i, s in enumerate(m.symbols)}
        close = pd.DataFrame(m.panel.values["close"]).ffill().to_numpy()[-1]
        factor = pd.DataFrame(m.panel.values["adj_factor"]).ffill().to_numpy()[-1]
        p = r.result.positions.sort_values("value", ascending=False)
        lines += ["", "## 持仓", "", "| 代码 | 名称 | 股数 | 收盘价 | 市值 | 占比 |", "| --- | --- | ---: | ---: | ---: | ---: |"]
        for x in p.itertuples(index=False):
            c = col[x.symbol]
            lines.append("| {} | {} | {:.0f} | {:.2f} | {:,.0f} | {:.1%}{} |".format(
                x.symbol, names.get(x.symbol, ""), x.units * factor[c], close[c], x.value, x.value / nav["nav"].iloc[-1],
                "（待卖）" if x.due else ""))
    if r.result.notes:
        lines += ["", "## 提示", ""] + ["- " + n for n in r.result.notes]
    lines += ["", "模拟成交按日线开盘价，不计滑点（回测默认计滑点，比这里严）；只做研究记录，不下单，不构成投资建议。"]
    return "\n".join(lines) + "\n"


def snapshot(conn: sqlite3.Connection, data: PoolData, name: str, r: Optional[Replay] = None) -> Dict[str, Any]:
    """给界面用的账户快照：净值序列、持仓（含成本）、成交、信号、下一次计划。"""

    r = r or replay(conn, data, name)
    a, spec = r.account, library.get(r.account["strategy"])
    names = dict(data.conn.execute("SELECT symbol, name FROM raw.instruments").fetchall())
    nav = pd.read_sql_query("SELECT * FROM nav WHERE account = ? ORDER BY date", conn, params=(name,)).set_index("date")
    index = _index_returns(data, list(nav.index)) if len(nav) > 1 else pd.DataFrame(index=nav.index)
    curves = {"模拟盘": nav["nav"] / a["capital"], "股池等权": (1 + nav["pool_ew"].fillna(0)).cumprod()}
    for c in index.columns:
        curves[c] = (1 + index[c].fillna(0)).cumprod()
    m = r.market
    col = {s: i for i, s in enumerate(m.symbols)}
    close = pd.DataFrame(m.panel.values["close"]).ffill().to_numpy()[-1]
    factor = pd.DataFrame(m.panel.values["adj_factor"]).ffill().to_numpy()[-1]
    paid: Dict[str, float] = {}
    since: Dict[str, str] = {}
    trades = conn.execute("SELECT date, symbol, side, shares, price, amount, cost FROM trades WHERE account = ? ORDER BY date, rowid", (name,)).fetchall()
    for t in trades:
        if t["side"] in ("buy", "add"):
            paid[t["symbol"]] = paid.get(t["symbol"], 0.0) + t["amount"] + t["cost"]
            since.setdefault(t["symbol"], t["date"])
        else:                                                                 # 减仓、卖出：收回的钱冲减投入，卖光后清零
            paid[t["symbol"]] = paid.get(t["symbol"], 0.0) - t["amount"] + t["cost"]
            if t["side"] in ("sell", "delisted"):
                paid.pop(t["symbol"], None)
                since.pop(t["symbol"], None)
    positions = []
    for symbol, group in (r.result.positions.groupby("symbol") if len(r.result.positions) else []):
        c = col[symbol]
        positions.append({"symbol": symbol, "name": names.get(symbol, symbol), "shares": round(float(group["units"].sum() * factor[c])),
                          "close": float(close[c]), "value": float(group["value"].sum()), "paid": paid.get(symbol), "since": since.get(symbol),
                          "due": bool(group["due"].any())})
    plan = orders(conn, data, name, r)
    if plan:
        for b in plan["buy"]:
            b["name"] = names.get(b["symbol"], "")
        plan["sell"], plan["hold"] = ([{"symbol": s, "name": names.get(s, "")} for s in plan[k]] for k in ("sell", "hold"))
    calendar = data.calendar
    ahead = [d for i, d in enumerate(calendar[:-1]) if d >= data.last_date and _week(calendar[i + 1]) != _week(d)
             and d not in {s["signal_date"] for s in r.signals}]
    return {"name": name, "strategy": a["strategy"], "label": spec.label, "description": spec.description, "rules": spec.describe(), "capital": a["capital"],
            "created_at": a["created_at"], "first_signal": a["first_signal"], "date": nav.index[-1], "nav": float(nav["nav"].iloc[-1]),
            "cash": float(nav["cash"].iloc[-1]), "cost": float(nav["cost"].sum()), "dates": list(nav.index),
            "curves": {k: [round(float(x), 6) for x in v] for k, v in curves.items()}, "positions": sorted(positions, key=lambda p: -p["value"]),
            "trades": [dict(t, name=names.get(t["symbol"], "")) for t in map(dict, trades[::-1][:300])],
            "signals": [{k: s[k] for k in ("signal_date", "exec_date", "created_at", "timely", "stocks")} for s in r.signals[::-1]],
            "plan": plan, "next_signal": ahead[0] if ahead else None, "notes": r.result.notes}
