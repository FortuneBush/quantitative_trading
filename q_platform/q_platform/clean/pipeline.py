"""清洗流程编排：原始库（只读）-> 清洗库。

    python -m q_platform.clean build            # 增量：只重算原始数据有变化的证券
    python -m q_platform.clean build --full     # 清空后全量重建
    python -m q_platform.clean report           # 查看质量报告

增量依据是每只证券的"原始数据指纹"（行数、最新日期、价格/因子/估值的校验和）。
指纹变了就把这只证券整段重算——单只证券只有几千行，重算比做差分更可靠。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from q_platform.clean.bars import derive_daily
from q_platform.clean.fundamentals import build_fin_pit
from q_platform.clean.store import DAILY_COLUMNS, CleanStore
from q_platform.clean.valuation import rebuild_total_share

# 清洗逻辑的版本号：修改了派生字段的算法就加一，所有证券会在下次运行时自动重算。
LOGIC_VERSION = 3
BATCH = 100


def open_raw(path: Union[str, Path]) -> sqlite3.Connection:
    """以只读方式打开原始库，清洗流程不可能改动它。"""

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError("找不到原始库: {}".format(path))
    return sqlite3.connect("file:{}?mode=ro".format(path.as_posix()), uri=True)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def raw_fingerprints(raw: sqlite3.Connection, symbols: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """每只证券原始数据的指纹。"""

    where, params = "", []  # type: str, List[str]
    if symbols:
        where = " WHERE symbol IN ({})".format(",".join("?" * len(symbols)))
        params = list(symbols)
    parts: Dict[str, List[str]] = {}
    queries = [
        "SELECT symbol, COUNT(*), MAX(trade_date), TOTAL(close), TOTAL(volume), TOTAL(outstanding_share) FROM daily_bars{} GROUP BY symbol",
        "SELECT symbol, COUNT(*), MAX(trade_date), TOTAL(hfq_factor) FROM adj_factors{} GROUP BY symbol",
        "SELECT symbol, COUNT(*), MAX(trade_date), TOTAL(total_mv) FROM valuations{} GROUP BY symbol",
    ]
    if _table_exists(raw, "st_periods"):
        queries.append("SELECT symbol, COUNT(*), MAX(start_date), MAX(COALESCE(end_date, '-')) FROM st_periods{} GROUP BY symbol")
    if _table_exists(raw, "st_coverage"):
        queries.append("SELECT symbol, COUNT(*), MIN(start_date), MAX(end_date) FROM st_coverage{} GROUP BY symbol")
    if _table_exists(raw, "share_capital"):
        queries.append("SELECT symbol, COUNT(*), MAX(report_date), TOTAL(shares) FROM share_capital{} GROUP BY symbol")
    for sql in queries:
        for row in raw.execute(sql.format(where), params):
            parts.setdefault(row[0], []).append("|".join(
                "{:.6g}".format(v) if isinstance(v, float) else str(v) for v in row[1:]))
    listing = dict(raw.execute("SELECT symbol, COALESCE(asset_type,'') || '|' || COALESCE(list_date,'') FROM instruments"))
    return {symbol: "v{};{};{}".format(LOGIC_VERSION, listing.get(symbol, ""), ";".join(values))
            for symbol, values in parts.items()}


def _intervals(raw: sqlite3.Connection, table: str, batch: Sequence[str]) -> Dict[str, List[Tuple[str, Optional[str]]]]:
    """读取一批证券的区间表（st_periods / st_coverage），没有这张表时返回空。"""

    if not _table_exists(raw, table):
        return {}
    out: Dict[str, List[Tuple[str, Optional[str]]]] = {}
    rows = raw.execute("SELECT symbol, start_date, end_date FROM {} WHERE symbol IN ({}) ORDER BY symbol, start_date"
                       .format(table, ",".join("?" * len(batch))), list(batch))
    for symbol, start, end in rows:
        out.setdefault(symbol, []).append((start, end))
    return out


def _capital_samples(capital: pd.DataFrame, bars: pd.DataFrame) -> pd.DataFrame:
    """没有估值样本的股票（退市股）：用报表里的股本 × 报告期末最近的收盘价当总市值样本（亿元）。"""

    left = capital.rename(columns={"report_date": "trade_date"}).sort_values("trade_date")
    dates = bars["trade_date"].to_numpy()
    at = np.searchsorted(dates, left["trade_date"].to_numpy(), side="right") - 1
    # 上市前的报告期没有价格；期末之后股票已经停止交易的报告期没有意义
    left, at = left[at >= 0], at[at >= 0]
    close = bars["close"].to_numpy(dtype="float64")[at]
    return pd.DataFrame({"trade_date": left["trade_date"].to_numpy(), "total_mv": left["shares"].to_numpy(dtype="float64") * close / 1e8})


def _clean_symbol(symbol: str, meta: Dict[str, Any], bars: pd.DataFrame, samples: Optional[pd.DataFrame],
                  calendar_index: Dict[str, int], st_periods: Sequence[Tuple[str, Optional[str]]] = (),
                  st_coverage: Sequence[Tuple[str, Optional[str]]] = ()):
    derived, issues = derive_daily(
        bars, symbol=symbol, asset_type=meta["asset_type"], list_date=meta["list_date"],
        calendar_index=calendar_index, st_periods=st_periods, st_coverage=st_coverage,
    )
    derived["total_share"] = np.nan
    derived["total_mv"] = np.nan
    derived["mv_src"] = np.nan
    if meta["asset_type"] == "stock" and not derived.empty:
        close = bars.set_index("trade_date")["close"].reindex(derived["trade_date"]).to_numpy(dtype="float64")
        if samples is None or samples.empty:
            sample_dates, sample_mv = np.array([], dtype=object), np.array([], dtype="float64")
        else:
            sample_dates = samples["trade_date"].to_numpy()
            sample_mv = samples["total_mv"].to_numpy(dtype="float64")
        shares, source, mv_issues = rebuild_total_share(
            symbol, derived["trade_date"].to_numpy(), close, derived["adj_factor"].to_numpy(dtype="float64"),
            sample_dates, sample_mv)
        derived["total_share"] = shares
        derived["total_mv"] = shares * close
        derived["mv_src"] = source
        issues.extend(mv_issues)
        uncovered = int(np.isnan(shares).sum())
        if 0 < uncovered < len(shares):
            issues.append({"dataset": "valuations", "symbol": symbol, "trade_date": str(derived["trade_date"].iloc[0]),
                           "check": "total_mv_uncovered", "severity": "info",
                           "detail": "最早的 {} 个成交日早于首个总市值样本，总市值为空".format(uncovered)})
    return derived[list(DAILY_COLUMNS)], issues


def build(
    raw_path: Union[str, Path] = "data/market.db",
    out_path: Union[str, Path] = "data/clean.db",
    *,
    full: bool = False,
    symbols: Optional[Sequence[str]] = None,
    log: Callable[[str], None] = print,
) -> Dict[str, Any]:
    """运行清洗流程，返回本次运行的统计。"""

    started = time.time()
    raw = open_raw(raw_path)
    store = CleanStore(out_path)
    try:
        if full and not symbols:
            store.reset()
        empty = store.conn.execute("SELECT 1 FROM daily LIMIT 1").fetchone() is None
        instruments = pd.read_sql_query("SELECT symbol, name, asset_type, list_date FROM instruments", raw)
        meta = {row.symbol: {"asset_type": row.asset_type or "stock", "list_date": row.list_date, "name": row.name}
                for row in instruments.itertuples(index=False)}
        calendar = [row[0] for row in raw.execute("SELECT trade_date FROM trade_calendar WHERE is_open = 1 ORDER BY trade_date")]
        calendar_index = {day: i for i, day in enumerate(calendar)}
        last_market_date = raw.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0]

        log("计算原始数据指纹…")
        wanted = [s for s in symbols] if symbols else None
        current = raw_fingerprints(raw, wanted)
        built = store.fingerprints()
        todo = sorted(s for s, fp in current.items() if s in meta and (full or built.get(s) != fp))
        orphan = [s for s in current if s not in meta]
        if not wanted:
            gone = sorted(set(built) - set(current))
            if gone:
                store.remove_symbols(gone)
                log("原始库中已不存在的证券 {} 只，已从清洗库移除".format(len(gone)))
        log("证券 {} 只，需要重算 {} 只".format(len(current), len(todo)))

        rows_written = 0
        for offset in range(0, len(todo), BATCH):
            batch = todo[offset: offset + BATCH]
            marks = ",".join("?" * len(batch))
            bars = pd.read_sql_query(
                "SELECT b.symbol, b.trade_date, b.open, b.high, b.low, b.close, b.volume, b.amount, "
                "b.outstanding_share, f.hfq_factor FROM daily_bars b LEFT JOIN adj_factors f "
                "ON f.symbol = b.symbol AND f.trade_date = b.trade_date "
                "WHERE b.symbol IN ({}) ORDER BY b.symbol, b.trade_date".format(marks), raw, params=batch)
            samples = pd.read_sql_query(
                "SELECT symbol, trade_date, total_mv FROM valuations WHERE symbol IN ({}) AND total_mv IS NOT NULL "
                "ORDER BY symbol, trade_date".format(marks), raw, params=batch)
            bar_groups = dict(tuple(bars.groupby("symbol", sort=False)))
            sample_groups = dict(tuple(samples.groupby("symbol", sort=False)))
            if _table_exists(raw, "share_capital"):
                capital = pd.read_sql_query("SELECT symbol, report_date, shares FROM share_capital WHERE symbol IN ({}) ORDER BY symbol, report_date"
                                            .format(marks), raw, params=batch)
                for symbol, group in capital.groupby("symbol", sort=False):
                    if symbol not in sample_groups and symbol in bar_groups:
                        sample_groups[symbol] = _capital_samples(group, bar_groups[symbol])
            periods, coverage = _intervals(raw, "st_periods", batch), _intervals(raw, "st_coverage", batch)
            frames, issues, states = [], [], []
            for symbol in batch:
                frame, found = _clean_symbol(symbol, meta[symbol], bar_groups.get(symbol, bars.iloc[0:0]),
                                             sample_groups.get(symbol), calendar_index,
                                             periods.get(symbol, ()), coverage.get(symbol, ()))
                frames.append(frame)
                issues.extend(found)
                states.append((symbol, meta[symbol]["asset_type"], current[symbol], len(frame),
                               frame["trade_date"].iloc[0] if len(frame) else None,
                               frame["trade_date"].iloc[-1] if len(frame) else None))
            rows_written += store.replace_symbols(frames, issues, states, batch, diff=not empty)
            done = min(offset + BATCH, len(todo))
            log("  {:>5} / {}  已写入 {:,} 行  {:.0f}s".format(done, len(todo), rows_written, time.time() - started))

        store.ensure_indexes()

        # ---- 财报：数据量小，每次整表重算 ---------------------------------------
        fin_rows = 0
        if not wanted:
            log("处理财务报表…")
            reports = pd.read_sql_query("SELECT * FROM financial_reports", raw)
            disclosures = pd.read_sql_query("SELECT symbol, report_date, disclose_date FROM report_disclosures", raw) \
                if _table_exists(raw, "report_disclosures") else None
            stock_meta = instruments[instruments["asset_type"] == "stock"].set_index("symbol")["list_date"]
            pit, fin_issues = build_fin_pit(reports, disclosures, stock_meta)
            if disclosures is None:
                fin_issues.append({"dataset": "financial_reports", "symbol": None, "trade_date": None,
                                   "check": "no_disclosure_table", "severity": "warn",
                                   "detail": "原始库没有 report_disclosures 表：财报可用日期大多只能取法定截止日。"
                                             "运行 python -m q_platform.data.disclosure 可采集实际披露日"})
            fin_rows = store.replace_fin_pit(pit, fin_issues)
            store.replace_global_issues(universe_checks(raw, store.conn, meta, calendar, orphan))
            store.replace_check("stale_last_bar", stale_checks(store.conn, calendar))

        with store.conn:
            store.set_meta("raw_path", str(Path(raw_path).resolve()))
            store.set_meta("raw_last_date", str(last_market_date))
            store.set_meta("logic_version", str(LOGIC_VERSION))
            store.set_meta("built_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        summary = {
            "symbols_total": len(current), "symbols_rebuilt": len(todo), "daily_rows_written": rows_written,
            "fin_pit_rows": fin_rows, "raw_last_date": last_market_date, "seconds": round(time.time() - started, 1),
        }
        log("完成：重算 {symbols_rebuilt} 只证券，写入 {daily_rows_written:,} 行日线、{fin_pit_rows:,} 行财报，用时 {seconds}s".format(**summary))
        return summary
    finally:
        store.close()
        raw.close()


def stale_checks(clean: sqlite3.Connection, calendar: List[str]) -> List[Dict[str, Any]]:
    """最后一个成交日早于全市场最新交易日的证券：长期停牌，或者采集没有跟上。"""

    last_date = clean.execute("SELECT MAX(last_date) FROM symbol_state").fetchone()[0]
    if last_date is None:
        return []
    position = {day: i for i, day in enumerate(calendar)}
    issues = []
    for symbol, last in clean.execute("SELECT symbol, last_date FROM symbol_state WHERE last_date < ? ORDER BY symbol", (last_date,)):
        behind = position.get(last_date, 0) - position.get(last, 0)
        issues.append({"dataset": "daily_bars", "symbol": symbol, "trade_date": last, "check": "stale_last_bar",
                       "severity": "warn" if behind > 5 else "info",
                       "detail": "最后一个成交日 {}，比全市场最新交易日 {} 落后 {} 个交易日（停牌，或数据未更新）".format(
                           last, last_date, behind)})
    return issues


def index_bar_checks(raw: sqlite3.Connection, calendar: List[str], last_date: str,
                     issue: Any) -> List[Dict[str, Any]]:
    """指数日线：覆盖范围、区间内缺的交易日、落后于个股行情、单日涨跌超过成分股的涨跌幅上限（北证 30%，其余 20%）。"""

    issues: List[Dict[str, Any]] = []
    spans = raw.execute("SELECT index_code, MIN(trade_date), MAX(trade_date), COUNT(*), GROUP_CONCAT(DISTINCT source) "
                        "FROM index_bars GROUP BY index_code ORDER BY index_code").fetchall()
    if not spans:
        issues.append(issue("no_index_bars", "info", "指数行情表是空的（python -m q_platform.data.index_bars 采集）"))
        return issues
    issues.append(issue("index_bars_coverage", "info", "指数日线 {} 个：{}".format(
        len(spans), "，".join("{} {}~{}（{}）".format(code, first, last, source) for code, first, last, _, source in spans)),
        dataset="index_bars"))
    for code, first, last, count, _ in spans:
        expected = [d for d in calendar if first <= d <= min(last, last_date)]
        have = {row[0] for row in raw.execute("SELECT trade_date FROM index_bars WHERE index_code = ?", (code,))}
        missing = [d for d in expected if d not in have]
        if missing:
            issues.append(issue("index_bars_gap", "warn", "{} 有 {} 个交易日缺指数行情：{}".format(
                code, len(missing), "、".join(missing[:5])), missing[0], "index_bars"))
        if last < last_date:
            issues.append(issue("index_bars_stale", "warn", "{} 指数行情只到 {}，个股行情已到 {}".format(code, last, last_date),
                                last, "index_bars"))
        closes = pd.read_sql_query("SELECT trade_date, close FROM index_bars WHERE index_code = ? ORDER BY trade_date",
                                   raw, params=(code,))
        returns = closes["close"].pct_change()
        cap = 0.30 if code.startswith("899") else 0.20          # 北证 50 的成分股涨跌幅限制是 30%（2024-10-08 真实涨了 24.7%）
        jumps = closes[returns.abs() > cap]
        if len(jumps):
            issues.append(issue("index_bars_jump", "error", "{} 有 {} 天单日涨跌超过 {:.0%}：{}".format(
                code, len(jumps), cap, "、".join(jumps["trade_date"].head(5))), jumps["trade_date"].iloc[0], "index_bars"))
    return issues


def universe_checks(raw: sqlite3.Connection, clean: sqlite3.Connection, meta: Dict[str, Dict[str, Any]],
                    calendar: List[str], orphan: Sequence[str]) -> List[Dict[str, Any]]:
    """只能在全市场层面发现的问题：幸存者偏差、某个交易日整体缺数据、缺失的数据集。"""

    def issue(check: str, severity: str, detail: str, when: Optional[str] = None, dataset: str = "universe"):
        return {"dataset": dataset, "symbol": None, "trade_date": when, "check": check, "severity": severity, "detail": detail}

    issues: List[Dict[str, Any]] = []
    last_date = clean.execute("SELECT MAX(trade_date) FROM daily").fetchone()[0]
    if last_date is None:
        return issues
    stocks = [s for s, m in meta.items() if m["asset_type"] == "stock"]

    # 幸存者偏差：证券列表只有当前在市的股票时，历史上退市的公司完全不在样本里。
    cutoff = calendar[max(0, calendar.index(last_date) - 250)] if last_date in calendar else last_date
    dead = clean.execute(
        "SELECT COUNT(*) FROM symbol_state WHERE asset_type = 'stock' AND last_date < ?", (cutoff,)).fetchone()[0]
    if dead == 0:
        issues.append(issue(
            "survivorship_bias", "warn",
            "{} 只股票全部是当前在市的，库里没有任何已退市股票。用它回测会高估收益"
            "（尤其是小市值、低价、反转类策略），需要补充退市股票的历史行情".format(len(stocks))))

    # 某个交易日整体缺数据：当日有成交的股票数明显少于前后几天。
    counts = pd.read_sql_query(
        "SELECT d.trade_date, COUNT(*) AS n FROM daily d JOIN symbol_state s ON s.symbol = d.symbol "
        "WHERE s.asset_type = 'stock' GROUP BY d.trade_date ORDER BY d.trade_date", clean)
    if len(counts) > 11:
        typical = counts["n"].rolling(11, center=True, min_periods=5).median()
        thin = counts[counts["n"] < typical * 0.9]
        for row in thin.itertuples(index=False):
            issues.append(issue("thin_cross_section", "warn",
                                "当日只有 {} 只股票有成交，明显少于前后几天（约 {:.0f} 只）：大面积停牌，或当日数据不全".format(
                                    row.n, typical[counts["trade_date"] == row.trade_date].iloc[0]),
                                row.trade_date, "daily_bars"))
        have = set(counts["trade_date"])
        missing_days = [d for d in calendar if counts["trade_date"].iloc[0] <= d <= last_date and d not in have]
        if missing_days:
            issues.append(issue("calendar_day_without_bars", "error",
                                "{} 个交易日全市场没有任何日线：{}".format(len(missing_days), "、".join(missing_days[:5])),
                                missing_days[0], "daily_bars"))
    if calendar and calendar[-1] <= last_date:
        issues.append(issue("calendar_ends", "warn", "交易日历只到 {}，无法判断之后的停牌".format(calendar[-1]),
                            calendar[-1], "trade_calendar"))
    if orphan:
        issues.append(issue("bars_without_instrument", "warn",
                            "{} 只证券有行情但不在证券列表中，未处理：{}".format(len(orphan), "、".join(sorted(orphan)[:8])),
                            dataset="instruments"))

    # 研究中常用、但原始库目前没有的数据。
    present = {row[0] for row in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    columns = {row[1] for row in raw.execute("PRAGMA table_info(instruments)")}
    if not {"industry", "sw_industry"} & columns:
        issues.append(issue("no_industry", "info", "证券列表没有行业分类（sector 只是上市板块），无法做行业中性化", dataset="instruments"))
    if "index_bars" not in present:
        issues.append(issue("no_index_bars", "info", "没有指数行情（python -m q_platform.data.index_bars 采集），"
                                                     "业绩基准可暂用宽基 ETF（如 510300）代替"))
    else:
        issues.extend(index_bar_checks(raw, calendar, last_date, issue))
    st_rows = clean.execute(
        "SELECT st_src, COUNT(*) FROM daily d JOIN symbol_state s ON s.symbol = d.symbol "
        "WHERE s.asset_type = 'stock' GROUP BY st_src").fetchall()
    st_mix = {src: count for src, count in st_rows}
    total = sum(st_mix.values()) or 1
    unknown = st_mix.get(2, 0)
    if unknown:
        issues.append(issue(
            "st_status_unknown", "warn" if unknown / total > 0.05 else "info",
            "股票日线中 ST 状态：时点数据 {:.1%}、按涨跌停推断 {:.1%}、未知 {:.1%}（未知按非 ST 处理，股池无法剔除这些日子里的 ST 股）。"
            "运行 python -m q_platform.data.reference st-history 可采集时点 ST 记录".format(
                st_mix.get(0, 0) / total, st_mix.get(1, 0) / total, unknown / total)))
    no_fin = clean.execute(
        "SELECT COUNT(*) FROM symbol_state s WHERE s.asset_type = 'stock' "
        "AND NOT EXISTS (SELECT 1 FROM fin_pit f WHERE f.symbol = s.symbol)").fetchone()[0]
    if no_fin:
        issues.append(issue("stocks_without_financials", "info", "{} 只股票没有任何财报".format(no_fin),
                            dataset="financial_reports"))
    return issues


def report(out_path: Union[str, Path] = "data/clean.db", examples: int = 3) -> str:
    """生成文字版质量报告。"""

    path = Path(out_path)
    if not path.exists():
        raise FileNotFoundError("找不到清洗库: {}（先运行 build）".format(path))
    conn = sqlite3.connect("file:{}?mode=ro".format(path.as_posix()), uri=True)
    try:
        lines: List[str] = []
        info = dict(conn.execute("SELECT key, value FROM meta"))
        lines.append("清洗库 {}".format(path))
        lines.append("  构建时间 {}，原始数据截至 {}".format(info.get("built_at"), info.get("raw_last_date")))
        for kind, count, rows, first, last in conn.execute(
                "SELECT asset_type, COUNT(*), SUM(rows), MIN(first_date), MAX(last_date) FROM symbol_state GROUP BY asset_type"):
            lines.append("  {:<6} {:>5} 只  {:>12,} 行  {} ~ {}".format(kind, count, rows or 0, first, last))
        fin = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(report_date), MAX(report_date) FROM fin_pit").fetchone()
        lines.append("  财报   {:>5} 只  {:>12,} 行  {} ~ {}".format(fin[1], fin[0], fin[2], fin[3]))
        basis = conn.execute("SELECT avail_basis, COUNT(*) FROM fin_pit GROUP BY 1 ORDER BY 2 DESC").fetchall()
        if basis:
            lines.append("  财报可用日期来源：" + "，".join("{} {:,}".format(k, v) for k, v in basis))
        flagged = conn.execute("SELECT COUNT(*) FROM daily WHERE flag != 0").fetchone()[0]
        lines.append("  带质量标记的日线 {:,} 行".format(flagged))
        lines.append("")
        lines.append("质量问题（error 必须处理 / warn 使用时留意 / info 已自动处理或仅供了解）")
        order = "CASE severity WHEN 'error' THEN 0 WHEN 'warn' THEN 1 ELSE 2 END"
        for severity, dataset, check, count, symbols in conn.execute(
                "SELECT severity, dataset, check_name, COUNT(*), COUNT(DISTINCT symbol) FROM dq_issues "
                "GROUP BY 1, 2, 3 ORDER BY {}, 4 DESC".format(order)):
            scope = "{} 只证券".format(symbols) if symbols else "全局"
            lines.append("  [{:<5}] {:<18} {:<26} {:>6} 条  {}".format(severity, dataset, check, count, scope))
            for symbol, when, detail in conn.execute(
                    "SELECT symbol, trade_date, detail FROM dq_issues WHERE severity = ? AND dataset = ? AND check_name = ? "
                    "ORDER BY symbol LIMIT ?", (severity, dataset, check, examples if symbols else 5)):
                lines.append("            {} {}".format((symbol or "") + (" " + when if when else ""), detail).rstrip())
        return "\n".join(lines)
    finally:
        conn.close()
