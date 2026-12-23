"""Resume a fixed market snapshot. Only the coordinator writes SQLite."""

import argparse
import faulthandler
import logging
import sqlite3
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from .akshare_fetcher import AkShareFetcher
from .storage import SQLiteStorage

LOG = logging.getLogger(__name__)
STAGES = ("daily_bars", "adj_factors", "valuations", "financial_reports")
DDL = """
CREATE TABLE IF NOT EXISTS backfill_jobs (
  since TEXT NOT NULL, target TEXT NOT NULL, symbol TEXT NOT NULL, stage TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
  rows_written INTEGER NOT NULL DEFAULT 0, detail TEXT, updated_at TEXT,
  PRIMARY KEY (since,target,symbol,stage)
) WITHOUT ROWID
"""


def prepare(db, stocks, start, end):
    if stocks.symbol.duplicated().any() or not stocks.symbol.str.fullmatch(r"[0-9]{6}").all():
        raise ValueError("Invalid or duplicate stock codes")
    if set(stocks.market) != {"BJ", "SH", "SZ"} or stocks.empty:
        raise ValueError("Expected all three exchanges")
    db.upsert_dataframe("instruments", stocks.assign(source="exchange"))
    rows = list(stocks[["symbol", "asset_type", "list_date", "market"]].itertuples(index=False, name=None))
    rows += db.conn.execute("SELECT symbol,asset_type,list_date,market FROM instruments WHERE asset_type='etf'").fetchall()
    # Interleave exchanges so every segment starts receiving data on the first pass.
    groups = defaultdict(list)
    for sym, kind, listed, market in rows:
        listed = str(listed or "").replace("-", "")
        since = max(start, date.fromisoformat(f"{listed[:4]}-{listed[4:6]}-{listed[6:]}").isoformat()) if len(listed)==8 and listed.isdigit() else start
        if since <= end:
            groups[(kind, market)].append((sym, kind, since))
    universe = [group[i] for i in range(max(map(len, groups.values()))) for group in groups.values() if i < len(group)]
    with db.conn:
        db.conn.execute(DDL)
        db.conn.executemany("INSERT OR IGNORE INTO backfill_jobs(since,target,symbol,stage) VALUES(?,?,?,?)",
                            ((start, end, sym, stage) for sym, kind, _ in universe
                             for stage in (STAGES if kind == "stock" else STAGES[:1])))
    return universe


def _listed_since(start, listed):
    listed = str(listed or "").replace("-", "")
    if len(listed) == 8 and listed.isdigit():
        try:
            return max(start, date.fromisoformat(f"{listed[:4]}-{listed[4:6]}-{listed[6:]}").isoformat())
        except ValueError:
            pass
    return start


def _next_stored_date(db, table, symbol, fallback, end):
    row = db.conn.execute(f"SELECT MAX(trade_date) FROM {table} WHERE symbol=?", (symbol,)).fetchone()
    latest = row[0] if row else None
    if not latest:
        return fallback
    next_date = (date.fromisoformat(latest) + timedelta(days=1)).isoformat()
    return max(fallback, next_date)


def prepare_incremental(db, stocks, start, end, include_financial=False, include_valuation=True):
    """Create jobs that begin after each symbol's latest persisted observation."""
    if stocks.symbol.duplicated().any() or not stocks.symbol.str.fullmatch(r"[0-9]{6}").all():
        raise ValueError("Invalid or duplicate stock codes")
    if set(stocks.market) != {"BJ", "SH", "SZ"} or stocks.empty:
        raise ValueError("Expected all three exchanges")
    db.upsert_dataframe("instruments", stocks.assign(source="exchange"))
    rows = list(stocks[["symbol", "asset_type", "list_date", "market"]].itertuples(index=False, name=None))
    rows += db.conn.execute("SELECT symbol,asset_type,list_date,market FROM instruments WHERE asset_type='etf'").fetchall()
    groups = defaultdict(list)
    for sym, kind, listed, market in rows:
        listed_since = _listed_since(start, listed)
        stages = ["daily_bars"]
        if kind == "stock":
            stages += ["adj_factors"] + (["valuations"] if include_valuation else [])
            if include_financial:
                stages.append("financial_reports")
        for stage in stages:
            table = stage
            fallback = listed_since
            if stage == "financial_reports":
                # Recheck the recent report periods so revised disclosures are
                # included without downloading every historical report row.
                row = db.conn.execute(
                    "SELECT MAX(report_date) FROM financial_reports WHERE symbol=?", (sym,)
                ).fetchone()
                fallback = max(start, "2025-01-01") if not row or not row[0] else max(start, row[0][:4] + "-01-01")
            else:
                fallback = _next_stored_date(db, table, sym, fallback, end)
            if fallback <= end:
                groups[(kind, market)].append((sym, kind, fallback, stage))
    universe = {}
    for (kind, market), entries in groups.items():
        for sym, item_kind, since, stage in entries:
            universe.setdefault(sym, {"kind": item_kind, "stages": {}})["stages"][stage] = since
    with db.conn:
        db.conn.execute(DDL)
        db.conn.executemany(
            "INSERT OR IGNORE INTO backfill_jobs(since,target,symbol,stage) VALUES(?,?,?,?)",
            ((since, end, sym, stage)
             for sym, item in universe.items()
             for stage, since in item["stages"].items()),
        )
    return [(sym, item["kind"], item["stages"]) for sym, item in universe.items()]


def fetch(source, stage, sym, kind, since, end):
    if stage == "daily_bars":
        return (source.fetch_daily if kind == "stock" else source.fetch_etf_daily)(sym, since, end)
    if stage == "adj_factors":
        return source.fetch_factor_events(sym)
    if stage == "valuations":
        return source.fetch_valuation(sym, start_date=since)
    return source.fetch_financial_report(sym)


def persist(db, stage, sym, frame, since, end):
    if frame is None or frame.empty or set(frame["symbol"]) != {sym}:
        raise ValueError("source returned empty data or a different symbol")
    frame = frame.copy()
    if stage == "adj_factors":
        days = pd.read_sql_query("SELECT trade_date FROM daily_bars WHERE symbol=? AND trade_date BETWEEN ? AND ? ORDER BY trade_date",
                                 db.conn, params=(sym, since, end))
        if days.empty:
            raise ValueError("no bars on which to verify factors")
        for data in (days, frame):
            data["trade_date"] = pd.to_datetime(data["trade_date"])
        frame = pd.merge_asof(days, frame.sort_values("trade_date"), on="trade_date", direction="backward")
        if not frame.hfq_factor.gt(0).all():
            raise ValueError("official factors do not cover all stored bars")
        frame["trade_date"] = frame.trade_date.dt.strftime("%Y-%m-%d")
    key = "report_date" if stage == "financial_reports" else "trade_date"
    frame = frame[frame[key].between(since, end)].copy()
    if stage == "financial_reports":
        frame = frame[(frame.announce_date.isna()) | (frame.announce_date == "") | (frame.announce_date <= end)]
    if frame.empty or frame[key].duplicated().any():
        raise ValueError("no rows in requested period or duplicate dates")
    if stage == "daily_bars":
        prices = frame[["open", "high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
        vol = pd.to_numeric(frame.volume, errors="coerce")
        if not (prices.gt(0).all().all() and vol.ge(0).all()):
            raise ValueError("invalid OHLCV")
    count = db.upsert_dataframe(stage, frame)
    if stage == "financial_reports":
        with db.conn:
            db.conn.executemany("DELETE FROM financial_reports WHERE symbol=? AND report_date=? AND report_type='other'",
                                ((sym, d) for d in frame.loc[frame.report_type.ne("other"), key]))
    latest = frame[key].max()
    state = "stale" if stage == "daily_bars" and latest < end else "ok"
    return count, state, f"{frame[key].min()}..{latest}"


def run(db, source, stocks, start, end, workers, passes):
    universe = prepare(db, stocks, start, end)
    for attempt in range(passes):
        todo = defaultdict(set)
        for sym, stage in db.conn.execute("SELECT symbol,stage FROM backfill_jobs WHERE since=? AND target=? AND status!='ok'", (start, end)):
            todo[sym].add(stage)
        LOG.info("pass %s: %s dataset jobs outstanding", attempt + 1, sum(map(len, todo.values())))
        items = iter((sym, kind, since, iter([s for s in STAGES if s in todo[sym]]))
                     for sym, kind, since in universe if sym in todo)
        # Both Sina bar readers decode JS via native V8. Keep those readers
        # on one dedicated thread; the other datasets can overlap network IO.
        with ThreadPoolExecutor(workers) as pool, ThreadPoolExecutor(1) as decoder:
            pending = {}

            def enqueue(item=None):
                while True:
                    if item is None:
                        item = next(items, None)
                    if item is None:
                        return
                    sym, kind, since, stages = item
                    stage = next(stages, None)
                    if stage is not None:
                        executor = decoder if stage == "daily_bars" else pool
                        future = executor.submit(fetch, source, stage, sym, kind, since, end)
                        pending[future] = (item, stage)
                        return
                    item = None

            for _ in range(workers):
                enqueue()
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    item, stage = pending.pop(future)
                    sym, kind, since, _ = item
                    try:
                        floor = start if stage == "financial_reports" else since
                        n, state, detail = persist(db, stage, sym, future.result(), floor, end)
                    except (sqlite3.DatabaseError, OSError):
                        # Network errors can be OSErrors: handle fetch failures below,
                        # but do not mask a broken or full database.
                        if future.exception() is None:
                            raise
                        n, state, detail = 0, "failed", str(future.exception())[:400]
                    except Exception as exc:
                        n, state, detail = 0, "failed", str(exc)[:400]
                    with db.conn:
                        db.conn.execute("""UPDATE backfill_jobs SET status=?,attempts=attempts+1,rows_written=?,
                                           detail=?,updated_at=CURRENT_TIMESTAMP WHERE since=? AND target=? AND symbol=? AND stage=?""",
                                        (state, n, detail, start, end, sym, stage))
                        if stage == "daily_bars" and state == "ok" and kind == "stock" and "adj_factors" not in todo[sym]:
                            # A formerly stale/suspended security may now have new dates.
                            db.conn.execute("UPDATE backfill_jobs SET status='pending' WHERE since=? AND target=? AND symbol=? AND stage='adj_factors'",
                                            (start, end, sym))
                    LOG.info("%s %s %s rows=%d %s", sym, stage, state, n, detail)
                    enqueue(item)
    return db.conn.execute("SELECT count(*) FROM backfill_jobs WHERE since=? AND target=? AND status!='ok'", (start, end)).fetchone()[0]


def run_incremental(db, source, stocks, start, end, workers, passes, include_financial=False, include_valuation=True):
    """Run one current-date snapshot using per-symbol incremental cursors."""
    universe = prepare_incremental(db, stocks, start, end, include_financial=include_financial,
                                   include_valuation=include_valuation)
    for attempt in range(passes):
        rows = db.conn.execute(
            "SELECT since,symbol,stage FROM backfill_jobs WHERE target=? AND status NOT IN ('ok')",
            (end,),
        ).fetchall()
        by_symbol = defaultdict(dict)
        for since, sym, stage in rows:
            by_symbol[sym][stage] = since
        kinds = {sym: kind for sym, kind, _ in universe}
        items = iter(
            (sym, kinds[sym], stages, iter([s for s in STAGES if s in stages]))
            for sym, stages in by_symbol.items()
        )
        LOG.info("incremental pass %s: %d dataset jobs outstanding", attempt + 1, len(rows))
        with ThreadPoolExecutor(workers) as pool, ThreadPoolExecutor(1) as decoder:
            pending = {}

            def enqueue(item=None):
                while True:
                    if item is None:
                        item = next(items, None)
                    if item is None:
                        return
                    sym, kind, stages, stage_iter = item
                    stage = next(stage_iter, None)
                    if stage is not None:
                        executor = decoder if stage == "daily_bars" else pool
                        since = stages[stage]
                        future = executor.submit(fetch, source, stage, sym, kind, since, end)
                        pending[future] = (item, stage, since)
                        return
                    item = None

            for _ in range(workers):
                enqueue()
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    item, stage, since = pending.pop(future)
                    sym, kind, _, _ = item
                    try:
                        n, state, detail = persist(db, stage, sym, future.result(), since, end)
                    except Exception as exc:
                        n, state, detail = 0, "failed", str(exc)[:400]
                    with db.conn:
                        db.conn.execute(
                            """UPDATE backfill_jobs SET status=?,attempts=attempts+1,rows_written=?,
                               detail=?,updated_at=CURRENT_TIMESTAMP
                               WHERE since=? AND target=? AND symbol=? AND stage=?""",
                            (state, n, detail, since, end, sym, stage),
                        )
                    LOG.info("%s %s %s rows=%d %s", sym, stage, state, n, detail)
                    enqueue(item)
    return db.conn.execute(
        "SELECT count(*) FROM backfill_jobs WHERE target=? AND status NOT IN ('ok')", (end,)
    ).fetchone()[0]


def main():
    faulthandler.enable()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--universe", default="data/stocks_current.csv")
    parser.add_argument("--start", default="2010-01-01")
    parser.add_argument("--end", required=True)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--passes", type=int, default=3)
    parser.add_argument("--direct", action="store_true", help="connect to the data providers without environment proxies")
    parser.add_argument("--incremental", action="store_true", help="start each symbol after its latest stored observation")
    parser.add_argument("--financial-refresh", action="store_true", help="also refresh recent financial reports during incremental runs")
    parser.add_argument("--no-valuation", action="store_true", help="skip valuations in incremental runs (they are sampled weekly)")
    args = parser.parse_args()
    if not (date.fromisoformat(args.start) <= date.fromisoformat(args.end) and args.passes >= 1 and args.workers >= 1):
        parser.error("invalid date range, workers or passes")
    from .transport import limited_http
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        import fcntl  # not on Windows: importing this module (tests, tooling) must still work there
    except ImportError:
        parser.error("backfill needs fcntl file locks; run it on the Linux server")
    with Path(args.db + ".backfill.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with SQLiteStorage(args.db) as db, limited_http(50, direct=args.direct):
            stocks = pd.read_csv(args.universe, dtype=str)
            runner = run_incremental if args.incremental else run
            n = runner(db, AkShareFetcher(), stocks, args.start, args.end, args.workers, args.passes,
                       include_financial=args.financial_refresh, include_valuation=not args.no_valuation) if args.incremental else runner(
                           db, AkShareFetcher(), stocks, args.start, args.end, args.workers, args.passes)
    LOG.info("Finished passes; %d dataset jobs unresolved", n)
    return 2 if n else 0


if __name__ == "__main__":
    raise SystemExit(main())
