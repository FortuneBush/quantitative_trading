"""股池：某一天、某个策略下，允许参与打分、排序和买卖的股票集合。

原则：**t 日的股池只用 t 日收盘时已经知道的信息**（t 日收盘后选股，t+1 日交易）。具体来说：

* ST：用"t 日当时"的 ST 状态（清洗库的 st_like，来源见 st_src），不用今天的 ST 名单；
* 停牌：t 日没有成交的股票不进股池（t+1 日能不能买进卖出，是回测撮合要处理的事）；
* 指数成分：用 t 日当时有效的成分股名单；没有那一天的时点名单就报错，绝不拿当前名单代替；
* 排序（如换手率前 1000）：只用截至 t 日（含）的回看窗口；
* 中证 1000 近似：按编制规则用定期调整前的数据重新计算，调整生效日之前不会用到新名单。

用法::

    from q_platform.universe import PoolData, PoolSpec, build_pool, rebalance_dates

    with PoolData("data/clean.db") as data:
        dates = rebalance_dates(data.calendar, "2020-01-01", "2024-12-31", "W")
        pool = build_pool(data, PoolSpec(base="all", rank_by="turnover", top=1000), dates)
        pool.members      # trade_date, symbol, score
        pool.diagnostics  # 每个日期各个过滤步骤剔除了多少只
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import numpy as np
import pandas as pd

from q_platform.clean import rules

INDEX_NAMES = {"000016": "上证50", "000300": "沪深300", "000905": "中证500", "000852": "中证1000"}
BASES = dict(INDEX_NAMES, all="全部 A 股", csi1000_proxy="中证1000（按编制规则近似）")
BOARD_NAMES = {"SH_MAIN": "沪市主板", "SZ_MAIN": "深市主板", "CHINEXT": "创业板", "STAR": "科创板", "BJ": "北交所"}
RANK_FIELDS = {"turnover": "换手率", "amount": "成交额", "float_mv": "流通市值", "total_mv": "总市值"}
_CLEAN_FIELDS = {"st_like", "st_src", "days_listed", "flag", "turnover", "float_mv", "total_mv", "adj_factor", "ret",
                 "gap_days", "pre_close", "up_limit", "down_limit", "limit_state", "one_word", "limit_pct"}
_RAW_FIELDS = {"open", "high", "low", "close", "volume", "amount"}
# 财务字段：fin_<fin_pit 列名>，取"当天已经可见的最新一期"；div_cash：当天除息的每股现金（税前，没有为 0）
_FUND_FIELDS = {"fin_" + c for c in ("net_profit_attr_ttm", "net_profit_ttm", "operating_cf_ttm", "revenue_ttm", "equity_attr", "total_assets")} | {"div_cash"}
REPORT_MAX_AGE_DAYS = 300                          # 报告期末距今超过这么久还没有新财报，视为没有财务数据（三季报最久用到次年 4 月底，约 212 天）
SOURCE_PRIORITY = ("baostock", "csindex")          # 同一天有多个来源的指数名单时，按这个顺序取
QUALITY_FLAGS = 1 | 2 | 4                          # 开高低收矛盾 / 成交均价异常 / 涨跌幅超限


class UncoveredDates(ValueError):
    """请求的日期没有可用的时点数据。"""


@dataclass(frozen=True)
class PoolSpec:
    """股池定义。

    base:            "all" 全部 A 股；指数代码 000016 / 000300 / 000905 / 000852（需要时点成分数据）；
                     "csi1000_proxy" 按中证 1000 编制规则近似。
    rank_by:         排序字段 turnover 换手率 / amount 成交额 / float_mv 流通市值 / total_mv 总市值；
                     取回看 window 个交易日（含当天）的平均值。
    top:             按 rank_by 取前 top 只（ascending=True 时取最小的）。
    exclude_st:      剔除当天处于风险警示的股票。
    min_days_listed: 上市不满这么多自然日的不要（新股行情不具代表性）。
    boards:          只保留这些板块（rules.SH_MAIN / SZ_MAIN / CHINEXT / STAR / BJ）。
    exclude_flagged: 剔除当天行情有质量问题的股票。
    min_price:       剔除收盘价（不复权）低于这个值的股票。
    min_coverage:    回看窗口里至少这么多比例的交易日有成交，排序值才算数。
    """

    base: str = "all"
    rank_by: Optional[str] = None
    window: int = 20
    top: Optional[int] = None
    ascending: bool = False
    exclude_st: bool = True
    min_days_listed: int = 60
    boards: Optional[Tuple[str, ...]] = None
    exclude_flagged: bool = True
    min_price: Optional[float] = None
    min_coverage: float = 0.8

    def __post_init__(self) -> None:
        if self.base not in BASES:
            raise ValueError("base 只能是 {}".format("、".join(BASES)))
        if self.rank_by is not None and self.rank_by not in RANK_FIELDS:
            raise ValueError("rank_by 只能是 {}".format("、".join(RANK_FIELDS)))
        if self.top is not None and (self.top <= 0 or self.rank_by is None):
            raise ValueError("top 必须是正数，并且需要同时给出 rank_by")
        if self.window < 1 or not 0 < self.min_coverage <= 1:
            raise ValueError("window 至少为 1，min_coverage 在 (0, 1] 之间")

    def describe(self) -> str:
        parts = [BASES[self.base]]
        if self.rank_by:
            parts.append("{}日均{}{}{}".format(self.window, RANK_FIELDS[self.rank_by],
                                              "最低" if self.ascending else "最高",
                                              " {} 只".format(self.top) if self.top else "（只排序）"))
        if self.exclude_st:
            parts.append("剔除 ST")
        parts.append("剔除停牌")
        if self.min_days_listed:
            parts.append("上市满 {} 天".format(self.min_days_listed))
        if self.boards:
            parts.append("板块限" + "、".join(BOARD_NAMES.get(b, b) for b in self.boards))
        if self.min_price:
            parts.append("股价 ≥ {}".format(self.min_price))
        return "，".join(parts)


@dataclass
class Panel:
    """一段日期 × 全部股票的宽表。缺失（未上市、停牌、退市）为 NaN。"""

    dates: List[str]
    symbols: List[str]
    values: Dict[str, np.ndarray]
    present: np.ndarray                     # 当天有成交

    def row(self, day: str) -> int:
        return self.dates.index(day)


@dataclass
class Pool:
    spec: PoolSpec
    members: pd.DataFrame                   # trade_date, symbol, score
    diagnostics: pd.DataFrame               # 每个日期的过滤明细
    notes: List[str] = field(default_factory=list)

    def on(self, day: str) -> List[str]:
        return self.members.loc[self.members["trade_date"] == day, "symbol"].tolist()


class PoolData:
    """股池需要的数据：清洗库（日线派生字段）+ 原始库（价格、成交额、指数成分）。只读。"""

    def __init__(self, clean_path: Union[str, Path] = "data/clean.db", raw_path: Union[str, Path, None] = None,
                 cache_dir: Union[str, Path, None] = None) -> None:
        clean_path = Path(clean_path)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        if not clean_path.exists():
            raise FileNotFoundError("找不到清洗库 {}，先运行 python -m q_platform.clean build".format(clean_path))
        self.conn = sqlite3.connect("file:{}?mode=ro".format(clean_path.as_posix()), uri=True)
        if raw_path is None:
            row = self.conn.execute("SELECT value FROM meta WHERE key = 'raw_path'").fetchone()
            raw_path = row[0] if row and Path(row[0]).exists() else clean_path.with_name("market.db")
        self.conn.execute("ATTACH DATABASE ? AS raw", ("file:{}?mode=ro".format(Path(raw_path).as_posix()),))
        self.calendar: List[str] = [r[0] for r in self.conn.execute(
            "SELECT trade_date FROM raw.trade_calendar WHERE is_open = 1 ORDER BY trade_date")]
        self.symbols: List[str] = [r[0] for r in self.conn.execute(
            "SELECT symbol FROM symbol_state WHERE asset_type = 'stock' ORDER BY symbol")]
        spans = self.conn.execute("SELECT symbol, first_date, last_date FROM symbol_state WHERE asset_type = 'stock' "
                                  "ORDER BY symbol").fetchall()
        self.first_dates = np.array([s[1] or "9999" for s in spans])
        self.last_dates = np.array([s[2] or "0000" for s in spans])
        self.last_date: Optional[str] = max(self.last_dates) if len(spans) else None
        self._tables = {r[0] for r in self.conn.execute("SELECT name FROM raw.sqlite_master WHERE type = 'table'")}

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "PoolData":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ---- 宽表 ---------------------------------------------------------------
    def panel(self, start: str, end: str, fields: Sequence[str]) -> Panel:
        """日期 × 股票的宽表。present 表示当天有成交（清洗库里有这一行）；原始库的价格只在 present 的格子里保留。

        清洗库和原始库分两次按（证券, 日期）主键顺序扫描，不做跨库联表——后者在千万行规模上是随机读，非常慢。
        给了 cache_dir 时，每个字段的宽表会缓存成 .npy，清洗库重建后自动失效。
        """

        unknown = set(fields) - _CLEAN_FIELDS - _RAW_FIELDS - _FUND_FIELDS
        if unknown:
            raise ValueError("不支持的字段: {}".format(sorted(unknown)))
        dates = [d for d in self.calendar if start <= d <= end]
        fields = list(dict.fromkeys(fields))
        shape = (len(dates), len(self.symbols))
        cached = {name: self._cached(name, start, end, shape) for name in ["__present__"] + fields}
        present = cached["__present__"]
        clean_needed = [f for f in fields if f in _CLEAN_FIELDS and cached[f] is None]
        raw_needed = [f for f in fields if f in _RAW_FIELDS and cached[f] is None]
        values: Dict[str, np.ndarray] = {f: cached[f] for f in fields if cached[f] is not None}
        if present is None or clean_needed:
            got, present_now = self._scan("main.daily", clean_needed, dates, start, end)
            values.update(got)
            if present is None:
                present = present_now
                self._store("__present__", start, end, present)
        if raw_needed:
            got, _ = self._scan("raw.daily_bars", raw_needed, dates, start, end)
            for name, matrix in got.items():
                matrix[~present] = np.nan                  # 停牌占位行（成交量为 0）不算成交
                values[name] = matrix
        for name in clean_needed + raw_needed:
            self._store(name, start, end, values[name])
        fund = [f for f in fields if f in _FUND_FIELDS]                  # 不缓存：分红在原始库，清洗库的版本号管不到
        if "div_cash" in fund:
            values["div_cash"] = self._dividends(dates)
        if any(f != "div_cash" for f in fund):
            values.update(self._reports([f for f in fund if f != "div_cash"], dates))
        return Panel(dates, list(self.symbols), {f: values[f] for f in fields}, present)

    def _reports(self, fields: Sequence[str], dates: Sequence[str]) -> Dict[str, np.ndarray]:
        """每个（日期, 股票）取可用日严格早于当天的最新一期财报；最新一期缺这个科目就是 NaN，不退回旧报告。"""

        frame = pd.read_sql_query("SELECT symbol, avail_date, report_date, {} FROM main.fin_pit WHERE superseded = 0 AND avail_date < ? "
                                  "ORDER BY symbol, avail_date, report_date".format(", ".join(f[4:] for f in fields)), self.conn, params=(dates[-1],))
        frame["row"] = np.searchsorted(np.array(dates), frame["avail_date"].to_numpy(dtype=str), side="right")
        frame["col"] = pd.Categorical(frame["symbol"], categories=self.symbols).codes
        frame = frame[frame["col"] >= 0].drop_duplicates(["row", "col"], keep="last").reset_index(drop=True)
        which = np.full((len(dates), len(self.symbols)), -1, dtype=np.int32)
        which[frame["row"].to_numpy(), frame["col"].to_numpy()] = np.arange(len(frame))
        which = np.maximum.accumulate(which, axis=0)                      # 同一只股票的行号随可用日递增
        if frame.empty:
            return {f: np.full(which.shape, np.nan, dtype="float32") for f in fields}
        today = pd.to_datetime(pd.Series(dates)).to_numpy()[:, None]
        age = (today - pd.to_datetime(frame["report_date"]).to_numpy()[which]) / np.timedelta64(1, "D")
        usable = (which >= 0) & (age <= REPORT_MAX_AGE_DAYS)
        return {f: np.where(usable, frame[f[4:]].to_numpy(dtype="float64")[which], np.nan).astype("float32") for f in fields}

    def _dividends(self, dates: Sequence[str]) -> np.ndarray:
        """每股现金分红记在除息日（停牌期间除息的记在当天那一行）；只算已经除息的，不用预案。"""

        if "dividends" not in self._tables:
            raise ValueError("原始库没有分红数据，先运行 python -m q_platform.data.dividends")
        out = np.zeros((len(dates), len(self.symbols)), dtype="float32")
        frame = pd.read_sql_query("SELECT symbol, ex_date, SUM(cash) cash FROM raw.dividends WHERE cash > 0 AND ex_date BETWEEN ? AND ? "
                                  "GROUP BY symbol, ex_date", self.conn, params=(dates[0], dates[-1]))
        cols = pd.Categorical(frame["symbol"], categories=self.symbols).codes
        rows = np.searchsorted(np.array(dates), frame["ex_date"].to_numpy(dtype=str))
        ok = cols >= 0
        np.add.at(out, (rows[ok], cols[ok]), frame["cash"].to_numpy(dtype="float32")[ok])
        return out

    def _scan(self, table: str, fields: Sequence[str], dates: Sequence[str], start: str, end: str):
        shape = (len(dates), len(self.symbols))
        values = {f: np.full(shape, np.nan, dtype="float32") for f in fields}
        present = np.zeros(shape, dtype=bool)
        sql = ("SELECT t.symbol, t.trade_date{} FROM symbol_state s CROSS JOIN {} t ON t.symbol = s.symbol "
               "WHERE s.asset_type = 'stock' AND t.trade_date BETWEEN ? AND ?").format(
            "".join(", t." + f for f in fields), table)
        cursor = self.conn.execute(sql, (start, end))
        while True:
            chunk = cursor.fetchmany(200000)
            if not chunk:
                break
            cols = list(zip(*chunk))
            r = pd.Categorical(cols[1], categories=dates).codes
            c = pd.Categorical(cols[0], categories=self.symbols).codes
            ok = (r >= 0) & (c >= 0)
            r, c = r[ok], c[ok]
            present[r, c] = True
            for k, name in enumerate(fields):
                values[name][r, c] = np.array(cols[2 + k], dtype="float64")[ok]
        return values, present

    def _cache_path(self, name: str, start: str, end: str) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        row = self.conn.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()
        stamp = (row[0] if row else "na").replace(":", "").replace(" ", "_")
        return self.cache_dir / "{}_{}_{}_{}.npy".format(stamp, start, end, name)

    def _cached(self, name: str, start: str, end: str, shape: Tuple[int, int]) -> Optional[np.ndarray]:
        path = self._cache_path(name, start, end)
        if path is None or not path.exists():
            return None
        array = np.load(path)
        return array if array.shape == shape else None

    def _store(self, name: str, start: str, end: str, array: np.ndarray) -> None:
        path = self._cache_path(name, start, end)
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            np.save(path, array)

    # ---- 指数成分 -----------------------------------------------------------
    def index_members(self, index_code: str, dates: Sequence[str]) -> Dict[str, Set[str]]:
        """每个日期当时有效的成分股名单。任何一个日期没有时点名单都会报错。"""

        if not {"index_snapshots", "index_coverage"} <= self._tables:
            raise UncoveredDates("原始库还没有指数成分数据：运行 python -m q_platform.data.reference snapshot（逐日记录）"
                                 "或 history（baostock 历史）")
        coverage: Dict[str, List[Tuple[str, str]]] = {}
        for source, start, end in self.conn.execute(
                "SELECT source, start_date, end_date FROM raw.index_coverage WHERE index_code = ?", (index_code,)):
            coverage.setdefault(source, []).append((start, end))
        snapshots: Dict[str, Dict[str, Set[str]]] = {}
        for source, effective, symbol in self.conn.execute(
                "SELECT source, effective_date, symbol FROM raw.index_snapshots WHERE index_code = ?", (index_code,)):
            snapshots.setdefault(source, {}).setdefault(effective, set()).add(symbol)
        order = [s for s in SOURCE_PRIORITY if s in coverage] + sorted(set(coverage) - set(SOURCE_PRIORITY))
        result: Dict[str, Set[str]] = {}
        missing: List[str] = []
        for day in dates:
            for source in order:
                if any(start <= day <= end for start, end in coverage[source]):
                    effective = [e for e in snapshots.get(source, {}) if e <= day]
                    if effective:
                        result[day] = snapshots[source][max(effective)]
                        break
            else:
                missing.append(day)
        if missing:
            spans = "、".join("{}..{}".format(s, e) for src in order for s, e in coverage[src]) or "无"
            raise UncoveredDates("{}（{}）在 {} 个日期没有时点成分数据，例如 {}；已有数据覆盖：{}。"
                                 "不能用当前名单代替历史名单（会引入未来信息）".format(
                                     INDEX_NAMES.get(index_code, index_code), index_code, len(missing),
                                     "、".join(missing[:3]), spans))
        return result

    def has_index_data(self, index_code: str, day: str) -> bool:
        try:
            self.index_members(index_code, [day])
            return True
        except UncoveredDates:
            return False


# ---- 日期工具 --------------------------------------------------------------------

def rebalance_dates(calendar: Sequence[str], start: str, end: str, freq: str = "W") -> List[str]:
    """调仓日：D 每个交易日；W 每周最后一个交易日；M 每月最后一个交易日。"""

    days = [d for d in calendar if start <= d <= end]
    if freq == "D":
        return days
    if freq == "W":
        key = [pd.Timestamp(d).isocalendar()[:2] for d in days]
    elif freq == "M":
        key = [d[:7] for d in days]
    else:
        raise ValueError("freq 只能是 D / W / M")
    return [d for k, d in enumerate(days) if k + 1 == len(days) or key[k + 1] != key[k]]


def _trailing_mean(matrix: np.ndarray, window: int, min_periods: int) -> np.ndarray:
    frame = pd.DataFrame(matrix.astype("float64"))
    return frame.rolling(window, min_periods=min_periods).mean().to_numpy()


def _lookback_start(calendar: Sequence[str], day: str, rows: int) -> str:
    index = calendar.index(day)
    return calendar[max(0, index - rows)]


# ---- 中证 1000 近似 --------------------------------------------------------------

def csi_reviews(calendar: Sequence[str], start_year: int, end_year: int) -> List[Tuple[str, str]]:
    """中证指数定期调整：每年 6 月、12 月第二个星期五的下一个交易日生效，
    分别使用截至 4 月 30 日、10 月 31 日的数据。返回 [(数据截止日, 生效日)]。"""

    reviews = []
    for year in range(start_year, end_year + 1):
        for month, cutoff in ((6, "{}-04-30".format(year)), (12, "{}-10-31".format(year))):
            first = pd.Timestamp(year, month, 1)
            second_friday = first + pd.Timedelta(days=(4 - first.weekday()) % 7 + 7)
            after = [d for d in calendar if d > second_friday.strftime("%Y-%m-%d")]
            before = [d for d in calendar if d <= cutoff]
            if after and before:
                reviews.append((before[-1], after[0]))
    return reviews


def csi1000_proxy(data: PoolData, dates: Sequence[str], lookback: int = 250) -> Tuple[Dict[str, Set[str]], List[str]]:
    """按中证 1000 编制规则近似计算每个日期的成分股。

    规则（中证指数公司公开的编制方法，简化）：样本空间为上市满一个季度、非 ST 的 A 股；剔除中证 800
    成分股（沪深 300 + 中证 500）；按过去一年日均成交额剔除后 20%；再按过去一年日均总市值取前 1000。
    中证 800 有时点成分数据时直接剔除，否则用"日均总市值前 800"近似。不处理临时调整（退市、重大事项）。
    """

    notes: List[str] = []
    first, last = min(dates), max(dates)
    reviews = csi_reviews(data.calendar, int(first[:4]) - 1, int(last[:4]))
    used = []
    for k, (cutoff, effective) in enumerate(reviews):
        next_effective = reviews[k + 1][1] if k + 1 < len(reviews) else "9999-12-31"
        if effective <= last and next_effective > first:
            used.append((cutoff, effective, next_effective))
    if not used or used[0][1] > first:
        raise UncoveredDates("中证 1000 近似：{} 早于第一次可计算的定期调整生效日".format(first))
    start = _lookback_start(data.calendar, used[0][0], lookback)
    panel = data.panel(start, used[-1][0], ["total_mv", "amount", "st_like", "days_listed"])
    mv = _trailing_mean(panel.values["total_mv"], lookback, 20)
    amount = _trailing_mean(panel.values["amount"], lookback, 20)
    recent = pd.DataFrame(panel.present).rolling(20, min_periods=1).sum().to_numpy() > 0
    members_by_review: Dict[str, Set[str]] = {}
    proxy_800 = 0
    for cutoff, effective, _next in used:
        r = panel.row(cutoff)
        eligible = recent[r] & (np.nan_to_num(panel.values["st_like"][r], nan=0) == 0) \
            & (np.nan_to_num(panel.values["days_listed"][r], nan=0) >= 90) & np.isfinite(mv[r]) & np.isfinite(amount[r])
        symbols = np.array(panel.symbols)
        try:
            csi800 = data.index_members("000300", [effective])[effective] | data.index_members("000905", [effective])[effective]
            exclude = np.isin(symbols, list(csi800))
        except UncoveredDates:
            proxy_800 += 1
            order = np.argsort(-np.where(eligible, mv[r], -np.inf))
            exclude = np.zeros(len(symbols), dtype=bool)
            exclude[order[:800]] = True
        candidates = eligible & ~exclude
        liquidity = np.where(candidates, amount[r], np.nan)
        threshold = np.nanpercentile(liquidity, 20) if np.isfinite(liquidity).any() else np.inf
        candidates &= liquidity >= threshold
        order = np.argsort(-np.where(candidates, mv[r], -np.inf))
        chosen = order[:1000][candidates[order[:1000]]]
        members_by_review[effective] = set(symbols[chosen])
    if proxy_800:
        notes.append("中证 1000 近似：{} 次定期调整没有沪深 300 / 中证 500 的时点成分，用日均总市值前 800 近似剔除中证 800".format(proxy_800))
    effective_dates = sorted(members_by_review)
    result = {}
    for day in dates:
        applicable = [e for e in effective_dates if e <= day]
        result[day] = members_by_review[applicable[-1]]
    return result, notes


# ---- 构建 ----------------------------------------------------------------------

def build_pool(data: PoolData, spec: PoolSpec, dates: Sequence[str]) -> Pool:
    """按 spec 计算每个日期的股池。dates 必须是交易日。"""

    dates = sorted(set(dates))
    if not dates:
        raise ValueError("没有给出日期")
    calendar = set(data.calendar)
    bad = [d for d in dates if d not in calendar]
    if bad:
        raise ValueError("不是交易日: {}".format("、".join(bad[:5])))
    if data.last_date and dates[-1] > data.last_date:
        raise UncoveredDates("清洗库的数据只到 {}，无法计算 {} 的股池".format(data.last_date, dates[-1]))
    notes: List[str] = []

    if spec.base in INDEX_NAMES:
        base_sets: Optional[Dict[str, Set[str]]] = data.index_members(spec.base, dates)
    elif spec.base == "csi1000_proxy":
        base_sets, proxy_notes = csi1000_proxy(data, dates)
        notes += proxy_notes
    else:
        base_sets = None

    lookback = spec.window - 1 if spec.rank_by else 0
    fields = ["close", "st_like", "st_src", "days_listed", "flag"] + ([spec.rank_by] if spec.rank_by else [])
    panel = data.panel(_lookback_start(data.calendar, dates[0], lookback), dates[-1], fields)
    score = None
    if spec.rank_by:
        score = _trailing_mean(panel.values[spec.rank_by], spec.window, max(1, math.ceil(spec.window * spec.min_coverage)))
    symbols = np.array(panel.symbols)
    position = {s: i for i, s in enumerate(panel.symbols)}
    boards = np.array([rules.board_of(s) for s in panel.symbols])

    member_frames, diag = [], []
    for day in dates:
        r = panel.row(day)
        info: Dict[str, Any] = {"trade_date": day}
        if base_sets is None:
            # 全部 A 股：当天已上市、尚未退市的股票（库里第一个成交日 ≤ 当天 ≤ 最后一个成交日，或当天有成交）
            base = ((data.first_dates <= day) & (data.last_dates >= day)) | panel.present[r]
            info["base"] = int(base.sum())
            info["no_data"] = 0
        else:
            wanted = base_sets[day]
            base = np.zeros(len(symbols), dtype=bool)
            idx = [position[s] for s in wanted if s in position]
            base[idx] = True
            info["base"] = len(wanted)
            info["no_data"] = len(wanted) - len(idx)          # 成分股在库里完全没有行情：多半已退市
        keep = base & panel.present[r]
        info["suspended"] = int((base & ~panel.present[r]).sum())
        st = np.nan_to_num(panel.values["st_like"][r], nan=0) == 1
        if spec.exclude_st:
            info["st"] = int((keep & st).sum())
            keep &= ~st
        info["st_unknown"] = int((keep & (np.nan_to_num(panel.values["st_src"][r], nan=2) == 2)).sum())
        if spec.min_days_listed:
            young = np.nan_to_num(panel.values["days_listed"][r], nan=np.inf) < spec.min_days_listed
            info["new_listing"] = int((keep & young).sum())
            keep &= ~young
        if spec.boards:
            outside = ~np.isin(boards, list(spec.boards))
            info["board"] = int((keep & outside).sum())
            keep &= ~outside
        if spec.exclude_flagged:
            bad_rows = (np.nan_to_num(panel.values["flag"][r], nan=0).astype("int64") & QUALITY_FLAGS) != 0
            info["flagged"] = int((keep & bad_rows).sum())
            keep &= ~bad_rows
        if spec.min_price:
            cheap = panel.values["close"][r] < spec.min_price
            info["low_price"] = int((keep & cheap).sum())
            keep &= ~cheap
        values = None
        if score is not None:
            values = score[r]
            unscored = ~np.isfinite(values)
            info["no_score"] = int((keep & unscored).sum())
            keep &= ~unscored
            if spec.top:
                ranked = np.where(keep, values if spec.ascending else -values, np.inf)
                order = np.argsort(ranked, kind="stable")[: spec.top]
                chosen = np.zeros(len(symbols), dtype=bool)
                chosen[order[keep[order]]] = True
                info["rank_cut"] = int(keep.sum() - chosen.sum())
                keep = chosen
        info["final"] = int(keep.sum())
        diag.append(info)
        frame = pd.DataFrame({"trade_date": day, "symbol": symbols[keep]})
        frame["score"] = values[keep] if values is not None else np.nan
        member_frames.append(frame)

    members = pd.concat(member_frames, ignore_index=True)
    if spec.rank_by:
        members = members.sort_values(["trade_date", "score"], ascending=[True, spec.ascending]).reset_index(drop=True)
    diagnostics = pd.DataFrame(diag).fillna(0)
    for column in diagnostics.columns[1:]:
        diagnostics[column] = diagnostics[column].astype(int)
    unknown_share = diagnostics["st_unknown"].sum() / max(1, diagnostics["base"].sum())
    if spec.exclude_st and unknown_share > 0.01:
        notes.append("有 {:.0%} 的入选股票当天 ST 状态未知（按非 ST 处理）。补齐时点 ST 数据："
                     "python -m q_platform.data.reference history".format(unknown_share))
    if base_sets is not None and diagnostics["no_data"].sum():
        notes.append("指数成分中有 {} 个（股票, 日期）在库里没有任何行情（多半已退市），无法进入股池——这部分就是幸存者偏差".format(
            int(diagnostics["no_data"].sum())))
    return Pool(spec, members, diagnostics, notes)


def survivorship(data: PoolData, dates: Sequence[str]) -> pd.DataFrame:
    """每个日期：当时在市的 A 股有多少只、其中库里有行情的多少只。需要 security_list（退市名单）。"""

    if "security_list" not in data._tables:
        raise UncoveredDates("原始库没有退市名单：运行 python -m q_platform.data.reference delisted")
    delisted = pd.read_sql_query(
        "SELECT symbol, MIN(list_date) AS list_date, MAX(delist_date) AS delist_date FROM raw.security_list "
        "WHERE delist_date IS NOT NULL GROUP BY symbol", data.conn)
    have = set(data.symbols)
    delisted = delisted[~delisted["symbol"].isin(have)]
    first = pd.read_sql_query("SELECT symbol, first_date FROM symbol_state WHERE asset_type = 'stock'", data.conn)
    rows = []
    for day in dates:
        ours = int((first["first_date"] <= day).sum())
        gone = int(((delisted["list_date"].fillna("0000") <= day) & (delisted["delist_date"] > day)).sum())
        rows.append({"trade_date": day, "in_db": ours, "delisted_missing": gone,
                     "missing_share": gone / max(1, ours + gone)})
    return pd.DataFrame(rows)
