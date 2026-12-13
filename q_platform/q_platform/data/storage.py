"""SQLite persistence for the market data pipeline.

The storage layer deliberately accepts pandas ``DataFrame`` objects.  Fetchers
can therefore return their native data without knowing anything about SQLite,
while the initializer can safely be re-run after an interrupted download.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable, Sequence

import pandas as pd


_FINANCIAL_COLUMNS = (
    "symbol", "report_date", "report_type", "announce_date", "revenue",
    "operating_income", "operating_cost", "sell_expense", "admin_expense",
    "rd_expense", "finance_expense", "net_profit", "net_profit_attr", "eps",
    "total_assets", "total_liabilities", "equity_attr", "equity", "cash",
    "accounts_receivable", "inventory", "goodwill", "contract_liability",
    "interest_bearing_debt", "bvps", "operating_cf", "investing_cf",
    "financing_cf", "capex", "free_cf", "is_preliminary", "data_source",
    "is_audited",
)


SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS instruments (
    symbol TEXT PRIMARY KEY,
    name TEXT,
    market TEXT,
    asset_type TEXT NOT NULL DEFAULT 'stock',
    list_date TEXT,
    sector TEXT,
    source TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS daily_bars (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL,
    volume REAL, amount REAL, turnover_rate REAL,
    outstanding_share REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS adj_factors (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    hfq_factor REAL,
    qfq_factor REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS valuations (
    symbol TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    total_mv REAL, pb REAL, pe_ttm REAL,
    PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS financial_reports (
    {', '.join(c + (' TEXT' if c in ('symbol', 'report_date', 'report_type', 'announce_date', 'data_source') else ' REAL') for c in _FINANCIAL_COLUMNS)},
    PRIMARY KEY (symbol, report_date, report_type)
);

CREATE TABLE IF NOT EXISTS trade_calendar (
    trade_date TEXT PRIMARY KEY,
    is_open INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars(trade_date);
CREATE INDEX IF NOT EXISTS idx_valuation_date ON valuations(trade_date);
CREATE INDEX IF NOT EXISTS idx_financial_report_date ON financial_reports(report_date);
"""


class SQLiteStorage:
    """Small idempotent SQLite repository used by the market initializer."""

    TABLE_COLUMNS = {
        "instruments": ("symbol", "name", "market", "asset_type", "list_date", "sector", "source", "updated_at"),
        "daily_bars": ("symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "turnover_rate", "outstanding_share"),
        "adj_factors": ("symbol", "trade_date", "hfq_factor", "qfq_factor"),
        "valuations": ("symbol", "trade_date", "total_mv", "pb", "pe_ttm"),
        "financial_reports": _FINANCIAL_COLUMNS,
        "trade_calendar": ("trade_date", "is_open"),
    }

    CONFLICT_COLUMNS = {
        "instruments": ("symbol",),
        "daily_bars": ("symbol", "trade_date"),
        "adj_factors": ("symbol", "trade_date"),
        "valuations": ("symbol", "trade_date"),
        "financial_reports": ("symbol", "report_date", "report_type"),
        "trade_calendar": ("trade_date",),
    }

    def __init__(self, path: str | Path = "data/market.db") -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.initialize_schema()

    def initialize_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "SQLiteStorage":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _table_columns(self, table: str) -> tuple[str, ...]:
        if table not in self.TABLE_COLUMNS:
            raise ValueError(f"unsupported table: {table}")
        return self.TABLE_COLUMNS[table]

    @staticmethod
    def _value(value):
        if value is None or value is pd.NA:
            return None
        if isinstance(value, (pd.Timestamp,)):
            return value.strftime("%Y-%m-%d")
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        # numpy scalar values are accepted by sqlite in most environments, but
        # converting them makes the repository independent of sqlite adapters.
        if hasattr(value, "item"):
            try:
                return value.item()
            except (ValueError, TypeError):
                pass
        return value

    def upsert_dataframe(
        self,
        table: str,
        frame: pd.DataFrame,
        conflict_columns: Sequence[str] | None = None,
    ) -> int:
        """Upsert *frame* and return the number of input rows.

        Unknown columns are ignored so a newer data source can be used with an
        older database schema.  Existing rows are replaced column by column,
        which also makes this operation suitable for daily incremental runs.
        """
        if frame is None or frame.empty:
            return 0
        columns = tuple(c for c in self._table_columns(table) if c in frame.columns)
        if not columns:
            return 0
        conflicts = tuple(conflict_columns or self.CONFLICT_COLUMNS[table])
        if not set(conflicts).issubset(columns):
            raise ValueError(f"missing conflict columns for {table}: {conflicts}")
        quoted = ", ".join(f'"{c}"' for c in columns)
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f'"{c}" = excluded."{c}"' for c in columns if c not in conflicts
        )
        conflict = ", ".join(f'"{c}"' for c in conflicts)
        action = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
        sql = f'INSERT INTO "{table}" ({quoted}) VALUES ({placeholders}) ON CONFLICT ({conflict}) {action}'
        rows = (tuple(map(self._value, row))
                for row in frame[list(columns)].itertuples(index=False, name=None))
        with self.conn:
            self.conn.executemany(sql, rows)
        return len(frame)

    def upsert(self, table: str, rows: Iterable[dict]) -> int:
        rows = list(rows)
        return self.upsert_dataframe(table, pd.DataFrame(rows))

    def count(self, table: str) -> int:
        if table not in self.TABLE_COLUMNS:
            raise ValueError(f"unsupported table: {table}")
        return int(self.conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])

    def latest_date(self, table: str, symbol: str | None = None) -> str | None:
        if table not in {"daily_bars", "valuations", "adj_factors"}:
            raise ValueError(f"latest_date unsupported for {table}")
        sql = f'SELECT MAX(trade_date) FROM "{table}"'
        args: tuple[object, ...] = ()
        if symbol is not None:
            sql += " WHERE symbol = ?"
            args = (symbol,)
        value = self.conn.execute(sql, args).fetchone()[0]
        return str(value) if value is not None else None


# A short alias is useful for callers that do not want to couple themselves to
# the implementation name.
Storage = SQLiteStorage

