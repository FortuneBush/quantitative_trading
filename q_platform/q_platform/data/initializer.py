"""Full-market and incremental data initialization orchestration.

The initializer is intentionally source-agnostic.  Any fetcher implementing
the methods used below (the AkShare adapter is one such implementation) can be
passed in, and a failed symbol does not abort a several-thousand-symbol run.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import logging
from typing import Sequence

import pandas as pd

from .storage import SQLiteStorage

logger = logging.getLogger(__name__)


def _today() -> str:
    return date.today().isoformat()


def _iso_date(value: str) -> str:
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return value[:10]


def _next_date(value: str) -> str:
    return (date.fromisoformat(value) + timedelta(days=1)).isoformat()


def _symbols(frame: pd.DataFrame | None) -> list[str]:
    if frame is None or frame.empty or "symbol" not in frame.columns:
        return []
    return [str(x).zfill(6) for x in frame["symbol"].dropna().tolist()]


@dataclass
class InitializationResult:
    """Counts and errors from one initialization run."""

    stocks: int = 0
    etfs: int = 0
    bars: int = 0
    factors: int = 0
    valuations: int = 0
    financial_reports: int = 0
    calendar: int = 0
    failures: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict:
        result = dict(self.__dict__)
        result["failures"] = list(self.failures)
        return result


class MarketInitializer:
    """Download and persist a complete universe, safely resumable by default."""

    def __init__(
        self,
        fetcher,
        storage: SQLiteStorage,
        start_date: str = "2000-01-01",
        end_date: str | None = None,
        *,
        include_factors: bool = True,
        include_valuation: bool = True,
        include_financial: bool = True,
        include_etf: bool = True,
        resume: bool = True,
        index_symbols: Sequence[str] | None = None,
        use_cached_instruments: bool = True,
        workers: int = 1,
    ) -> None:
        self.fetcher = fetcher
        self.storage = storage
        self.start_date = _iso_date(start_date)
        self.end_date = _iso_date(end_date or _today())
        self.include_factors = include_factors
        self.include_valuation = include_valuation
        self.include_financial = include_financial
        self.include_etf = include_etf
        self.resume = resume
        self.index_symbols = list(index_symbols or [])
        self.source_name = str(getattr(fetcher, "source_name", fetcher.__class__.__name__.lower()))
        self.use_cached_instruments = use_cached_instruments
        try:
            workers = int(workers)
        except (TypeError, ValueError) as exc:
            raise ValueError("workers must be a positive integer") from exc
        if workers < 1:
            raise ValueError("workers must be a positive integer")
        self.workers = workers

    def _record_failure(self, result: InitializationResult, symbol: str, stage: str, exc: Exception) -> None:
        logger.warning("%s %s failed: %s", stage, symbol, exc)
        result.failures.append({"symbol": symbol, "stage": stage, "error": str(exc)})

    def _date_range(self, table: str, symbol: str) -> tuple[str, str] | None:
        start = self.start_date
        if self.resume:
            latest = self.storage.latest_date(table, symbol)
            if latest:
                start = _next_date(latest)
        if start > self.end_date:
            return None
        return start, self.end_date

    def _persist_common_lists(self, result: InitializationResult) -> tuple[pd.DataFrame, pd.DataFrame]:
        if self.use_cached_instruments and self.storage.count("instruments"):
            stocks = pd.read_sql_query(
                "SELECT symbol, name, market, asset_type, list_date, sector FROM instruments WHERE asset_type = 'stock'",
                self.storage.conn,
            )
            etfs = pd.read_sql_query(
                "SELECT symbol, name, market, asset_type, list_date, sector FROM instruments WHERE asset_type = 'etf'",
                self.storage.conn,
            )
            result.stocks = len(stocks)
            result.etfs = len(etfs)
            return stocks, etfs
        stocks = self.fetcher.fetch_stock_list()
        if stocks is None:
            stocks = pd.DataFrame()
        if not stocks.empty:
            stocks = stocks.copy()
            stocks["source"] = self.source_name
            self.storage.upsert_dataframe("instruments", stocks)
        result.stocks = len(stocks)

        etfs = pd.DataFrame()
        if self.include_etf and hasattr(self.fetcher, "fetch_etf_list"):
            try:
                etfs = self.fetcher.fetch_etf_list()
                if etfs is None:
                    etfs = pd.DataFrame()
                if not etfs.empty:
                    etfs = etfs.copy()
                    etfs["source"] = self.source_name
                    self.storage.upsert_dataframe("instruments", etfs)
                result.etfs = len(etfs)
            except Exception as exc:
                self._record_failure(result, "*", "etf_list", exc)
        return stocks, etfs

    def _fetch_stock_data(
        self,
        symbol: str,
        date_range: tuple[str, str] | None,
    ) -> tuple[dict[str, pd.DataFrame], list[dict[str, str]]]:
        """Fetch one stock's datasets without touching SQLite.

        Fetching is safe to run in worker threads because the shared fetcher
        owns the thread-safe rate limiter.  The returned frames are persisted
        by the caller on the SQLite owner thread.
        """
        frames: dict[str, pd.DataFrame] = {}
        failures: list[dict[str, str]] = []

        def fetch(stage: str, method_name: str, *args: str) -> None:
            method = getattr(self.fetcher, method_name, None)
            if method is None:
                return
            try:
                frames[stage] = method(symbol, *args)
            except Exception as exc:
                failures.append({"stage": stage, "error": str(exc)})

        if date_range is not None:
            fetch("daily", "fetch_daily", *date_range)
        if self.include_factors:
            # Factors are calculated from complete raw/hfq histories by the
            # adapter.  Upsert the full result so prior corrections are stored.
            fetch("adjustment", "fetch_hfq_factor")
        if self.include_valuation:
            fetch("valuation", "fetch_valuation")
        if self.include_financial:
            fetch("financial", "fetch_financial_report")
        return frames, failures

    def _persist_stock_payload(
        self,
        symbol: str,
        payload: tuple[dict[str, pd.DataFrame], list[dict[str, str]]],
        result: InitializationResult,
    ) -> None:
        """Persist a worker payload on the SQLite owner thread."""
        frames, failures = payload
        for failure in failures:
            self._record_failure(result, symbol, failure["stage"], RuntimeError(failure["error"]))

        stages = (
            ("daily", "daily_bars", "bars"),
            ("adjustment", "adj_factors", "factors"),
            ("valuation", "valuations", "valuations"),
            ("financial", "financial_reports", "financial_reports"),
        )
        for stage, table, count_attr in stages:
            frame = frames.get(stage)
            if frame is None:
                continue
            try:
                count = self.storage.upsert_dataframe(table, frame)
            except Exception as exc:
                self._record_failure(result, symbol, stage, exc)
            else:
                setattr(result, count_attr, getattr(result, count_attr) + count)

    def _fetch_stock(self, symbol: str, result: InitializationResult) -> None:
        """Compatibility wrapper for callers that process one symbol directly."""
        date_range = self._date_range("daily_bars", symbol)
        self._persist_stock_payload(
            symbol,
            self._fetch_stock_data(symbol, date_range),
            result,
        )

    def _fetch_stocks(self, symbols: list[str], result: InitializationResult) -> None:
        """Fetch stocks concurrently while keeping all SQLite writes serial."""
        # Read resume positions before starting worker threads.  SQLiteStorage
        # is deliberately owned by the initializer thread and is never passed
        # into a worker.
        jobs = [(symbol, self._date_range("daily_bars", symbol)) for symbol in symbols]
        if self.workers == 1:
            for symbol, date_range in jobs:
                try:
                    self._persist_stock_payload(
                        symbol,
                        self._fetch_stock_data(symbol, date_range),
                        result,
                    )
                except Exception as exc:
                    self._record_failure(result, symbol, "stock", exc)
            return

        with ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="market-fetch") as pool:
            job_iter = iter(jobs)
            pending = {}

            def submit_next() -> bool:
                try:
                    symbol, date_range = next(job_iter)
                except StopIteration:
                    return False
                future = pool.submit(self._fetch_stock_data, symbol, date_range)
                pending[future] = symbol
                return True

            for _ in range(self.workers):
                if not submit_next():
                    break

            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    symbol = pending.pop(future)
                    try:
                        payload = future.result()
                        self._persist_stock_payload(symbol, payload, result)
                    except Exception as exc:
                        self._record_failure(result, symbol, "stock", exc)
                    submit_next()

    def _fetch_etf(self, symbol: str, result: InitializationResult) -> None:
        if not hasattr(self.fetcher, "fetch_etf_daily"):
            return
        date_range = self._date_range("daily_bars", symbol)
        if date_range is None:
            return
        bars = self.fetcher.fetch_etf_daily(symbol, *date_range)
        result.bars += self.storage.upsert_dataframe("daily_bars", bars)

    def initialize(self) -> InitializationResult:
        """Fetch all configured market datasets and return run statistics."""
        result = InitializationResult()
        try:
            stocks, etfs = self._persist_common_lists(result)
        except Exception as exc:
            self._record_failure(result, "*", "instrument_list", exc)
            return result

        if hasattr(self.fetcher, "fetch_trade_calendar"):
            try:
                calendar = self.fetcher.fetch_trade_calendar()
                result.calendar = self.storage.upsert_dataframe("trade_calendar", calendar)
            except Exception as exc:
                self._record_failure(result, "*", "trade_calendar", exc)

        self._fetch_stocks(_symbols(stocks), result)

        for symbol in _symbols(etfs):
            try:
                self._fetch_etf(symbol, result)
            except Exception as exc:
                self._record_failure(result, symbol, "etf", exc)

        if self.index_symbols and hasattr(self.fetcher, "fetch_index_daily"):
            for symbol in self.index_symbols:
                try:
                    date_range = self._date_range("daily_bars", symbol)
                    if date_range is not None:
                        bars = self.fetcher.fetch_index_daily(symbol, *date_range)
                        result.bars += self.storage.upsert_dataframe("daily_bars", bars)
                except Exception as exc:
                    self._record_failure(result, symbol, "index", exc)
        return result


def initialize_market(
    fetcher,
    db_path: str = "data/market.db",
    start_date: str = "2000-01-01",
    end_date: str | None = None,
    **kwargs,
) -> InitializationResult:
    """Convenience function for one-shot full-market initialization."""
    with SQLiteStorage(db_path) as storage:
        return MarketInitializer(fetcher, storage, start_date, end_date, **kwargs).initialize()

