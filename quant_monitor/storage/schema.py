"""SQLite 表结构与顺序迁移。

改表结构时 **追加** 新的迁移条目，不要修改已发布的条目。
"""

from __future__ import annotations

from typing import List, Tuple

MIGRATIONS: List[Tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE trade_calendar (
            day TEXT PRIMARY KEY
        ) WITHOUT ROWID;

        CREATE TABLE instruments (
            symbol TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        ) WITHOUT ROWID;
        CREATE INDEX idx_instruments_name ON instruments(name);

        CREATE TABLE index_bars (
            symbol TEXT NOT NULL,
            day TEXT NOT NULL,
            open REAL, high REAL, low REAL,
            close REAL NOT NULL,
            pre_close REAL, volume REAL, amount REAL, pct_change REAL,
            PRIMARY KEY (symbol, day)
        ) WITHOUT ROWID;

        -- adjust = 'raw'：收盘快照累积的未复权全市场日线；
        -- adjust = 'qfq'：自选股的前复权历史，每次整段刷新。
        CREATE TABLE stock_bars (
            symbol TEXT NOT NULL,
            day TEXT NOT NULL,
            adjust TEXT NOT NULL,
            open REAL, high REAL, low REAL,
            close REAL NOT NULL,
            pre_close REAL, volume REAL, amount REAL,
            pct_change REAL, turnover_rate REAL,
            PRIMARY KEY (symbol, day, adjust)
        ) WITHOUT ROWID;
        CREATE INDEX idx_stock_bars_day ON stock_bars(day, adjust);

        CREATE TABLE limit_pool (
            day TEXT NOT NULL,
            kind TEXT NOT NULL,
            symbol TEXT NOT NULL,
            name TEXT NOT NULL,
            pct_change REAL, price REAL, amount REAL,
            boards INTEGER NOT NULL DEFAULT 1,
            first_time TEXT, last_time TEXT,
            open_count INTEGER, seal_amount REAL,
            industry TEXT, turnover_rate REAL, float_cap REAL, stat TEXT,
            PRIMARY KEY (day, kind, symbol)
        ) WITHOUT ROWID;

        CREATE TABLE sectors (
            day TEXT NOT NULL,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            pct_change REAL NOT NULL,
            amount REAL, net_inflow REAL,
            up_count INTEGER, down_count INTEGER,
            leader_name TEXT, leader_pct REAL,
            PRIMARY KEY (day, kind, name)
        ) WITHOUT ROWID;

        CREATE TABLE news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            digest TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL,
            published_at TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            url TEXT,
            tags TEXT NOT NULL DEFAULT '[]',
            sentiment REAL NOT NULL DEFAULT 0,
            importance INTEGER NOT NULL DEFAULT 0,
            fetched_at TEXT NOT NULL
        );
        CREATE INDEX idx_news_published ON news(published_at);

        CREATE TABLE news_symbols (
            news_id INTEGER NOT NULL REFERENCES news(id) ON DELETE CASCADE,
            symbol TEXT NOT NULL,
            PRIMARY KEY (news_id, symbol)
        ) WITHOUT ROWID;
        CREATE INDEX idx_news_symbols_symbol ON news_symbols(symbol);

        CREATE TABLE reviews (
            day TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            generated_at TEXT NOT NULL
        ) WITHOUT ROWID;

        CREATE TABLE forecasts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            made_on TEXT NOT NULL,
            target_day TEXT NOT NULL,
            subject TEXT NOT NULL,
            subject_name TEXT NOT NULL,
            subject_type TEXT NOT NULL,
            direction TEXT NOT NULL,
            score REAL NOT NULL,
            confidence TEXT NOT NULL,
            base_close REAL,
            payload TEXT NOT NULL,
            outcome TEXT NOT NULL DEFAULT 'pending',
            actual_pct REAL,
            evaluated_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (made_on, subject)
        );
        CREATE INDEX idx_forecasts_target ON forecasts(target_day);

        CREATE TABLE watchlist (
            symbol TEXT PRIMARY KEY,
            name TEXT,
            note TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            added_at TEXT NOT NULL
        ) WITHOUT ROWID;

        CREATE TABLE journal (
            day TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        ) WITHOUT ROWID;

        CREATE TABLE sync_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_day TEXT,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            status TEXT NOT NULL,
            steps TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        ) WITHOUT ROWID;
        """,
    ),
]

SCHEMA_VERSION = MIGRATIONS[-1][0]
