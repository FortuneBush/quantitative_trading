"""行情类数据的读写：交易日历、证券名录、指数/个股日线、涨停池、板块。"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from quant_monitor.domain import DailyBar, LimitStock, SectorQuote
from quant_monitor.domain.symbols import now_market
from quant_monitor.storage.database import Database

RAW = "raw"
QFQ = "qfq"

_BAR_COLUMNS = "day, open, high, low, close, pre_close, volume, amount, pct_change"


def _rows(rows: Iterable[Any]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


class MarketStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---- 交易日历 ---------------------------------------------------------
    def replace_calendar(self, days: Iterable[date]) -> int:
        values = sorted({day.isoformat() for day in days})
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM trade_calendar")
            conn.executemany("INSERT INTO trade_calendar(day) VALUES (?)", [(v,) for v in values])
        return len(values)

    def calendar_days(self) -> List[date]:
        return [
            date.fromisoformat(row[0])
            for row in self.db.query("SELECT day FROM trade_calendar ORDER BY day")
        ]

    # ---- 证券名录 ---------------------------------------------------------
    def upsert_instruments(self, items: Iterable[Tuple[str, str]]) -> None:
        stamp = now_market().isoformat(timespec="seconds")
        self.db.executemany(
            "INSERT INTO instruments(symbol, name, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at",
            [(symbol, name, stamp) for symbol, name in items if name],
        )

    def instrument_name(self, symbol: str) -> Optional[str]:
        return self.db.scalar("SELECT name FROM instruments WHERE symbol = ?", (symbol,))

    def instrument_names(self) -> Dict[str, str]:
        """``{名称: 代码}``，用于把新闻关联到个股。"""

        return {row["name"]: row["symbol"] for row in self.db.query("SELECT symbol, name FROM instruments")}

    def instrument_count(self) -> int:
        return self.db.scalar("SELECT COUNT(*) FROM instruments") or 0

    def search_instruments(self, keyword: str, limit: int = 20) -> List[Dict[str, Any]]:
        text = keyword.strip()
        if not text:
            return []
        like = "%{}%".format(text.replace("%", "").replace("_", ""))
        rows = self.db.query(
            "SELECT symbol, name FROM instruments WHERE symbol LIKE ? OR name LIKE ? "
            "ORDER BY (symbol LIKE ?) DESC, (name LIKE ?) DESC, symbol LIMIT ?",
            (like, like, text + "%", text + "%", limit),
        )
        return _rows(rows)

    # ---- 指数日线 ---------------------------------------------------------
    def upsert_index_bars(self, bars: Iterable[DailyBar]) -> int:
        rows = [
            (b.symbol, b.day.isoformat(), b.open, b.high, b.low, b.close, b.pre_close,
             b.volume, b.amount, b.pct_change)
            for b in bars
        ]
        # 历史接口通常不带成交额/昨收，用 COALESCE 避免覆盖掉快照里已有的值。
        self.db.executemany(
            "INSERT INTO index_bars(symbol, day, open, high, low, close, pre_close, volume, amount, pct_change) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, day) DO UPDATE SET "
            "open = COALESCE(excluded.open, open), high = COALESCE(excluded.high, high), "
            "low = COALESCE(excluded.low, low), close = excluded.close, "
            "pre_close = COALESCE(excluded.pre_close, pre_close), "
            "volume = COALESCE(excluded.volume, volume), amount = COALESCE(excluded.amount, amount), "
            "pct_change = COALESCE(excluded.pct_change, pct_change)",
            rows,
        )
        return len(rows)

    def index_bars(
        self, symbol: str, end_day: Optional[date] = None, limit: int = 260
    ) -> List[Dict[str, Any]]:
        """按日期升序返回最近 ``limit`` 根指数日线，并补齐缺失的涨跌幅。"""

        end = (end_day or date.max).isoformat()
        rows = _rows(
            self.db.query(
                "SELECT {} FROM index_bars WHERE symbol = ? AND day <= ? ORDER BY day DESC LIMIT ?".format(
                    _BAR_COLUMNS
                ),
                (symbol, end, limit + 1),
            )
        )
        rows.reverse()
        for prev, row in zip(rows, rows[1:]):
            if row["pre_close"] is None:
                row["pre_close"] = prev["close"]
            if row["pct_change"] is None and row["pre_close"]:
                row["pct_change"] = (row["close"] / row["pre_close"] - 1.0) * 100.0
        return rows[1:] if len(rows) > limit else rows

    def index_bar_count(self, symbol: str) -> int:
        return self.db.scalar("SELECT COUNT(*) FROM index_bars WHERE symbol = ?", (symbol,)) or 0

    def latest_index_day(self, symbol: str) -> Optional[date]:
        value = self.db.scalar("SELECT MAX(day) FROM index_bars WHERE symbol = ?", (symbol,))
        return date.fromisoformat(value) if value else None

    # ---- 个股日线 ---------------------------------------------------------
    @staticmethod
    def _stock_row(bar: DailyBar, adjust: str) -> Sequence[Any]:
        return (bar.symbol, bar.day.isoformat(), adjust, bar.open, bar.high, bar.low, bar.close,
                bar.pre_close, bar.volume, bar.amount, bar.pct_change, bar.turnover_rate)

    _STOCK_INSERT = (
        "INSERT OR REPLACE INTO stock_bars(symbol, day, adjust, open, high, low, close, pre_close, "
        "volume, amount, pct_change, turnover_rate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )

    def save_snapshot(self, bars: Sequence[DailyBar]) -> int:
        """保存一次收盘快照（未复权），同时更新证券名录。"""

        with self.db.transaction():
            self.db.executemany(self._STOCK_INSERT, [self._stock_row(b, RAW) for b in bars])
            self.upsert_instruments((b.symbol, b.name) for b in bars if b.name)
        return len(bars)

    def replace_stock_history(self, symbol: str, bars: Sequence[DailyBar], adjust: str = QFQ) -> int:
        """整段替换一只股票的复权历史（复权价会随除权变化，不能增量追加）。"""

        with self.db.transaction() as conn:
            conn.execute("DELETE FROM stock_bars WHERE symbol = ? AND adjust = ?", (symbol, adjust))
            conn.executemany(self._STOCK_INSERT, [self._stock_row(b, adjust) for b in bars])
        return len(bars)

    def stock_bars(
        self, symbol: str, adjust: str = QFQ, end_day: Optional[date] = None, limit: int = 260
    ) -> List[Dict[str, Any]]:
        end = (end_day or date.max).isoformat()
        rows = _rows(
            self.db.query(
                "SELECT {}, turnover_rate FROM stock_bars WHERE symbol = ? AND adjust = ? AND day <= ? "
                "ORDER BY day DESC LIMIT ?".format(_BAR_COLUMNS),
                (symbol, adjust, end, limit + 1),
            )
        )
        rows.reverse()
        for prev, row in zip(rows, rows[1:]):
            if row["pre_close"] is None:
                row["pre_close"] = prev["close"]
            if row["pct_change"] is None and row["pre_close"]:
                row["pct_change"] = (row["close"] / row["pre_close"] - 1.0) * 100.0
        return rows[1:] if len(rows) > limit else rows

    def latest_stock_day(self, symbol: str, adjust: str = QFQ) -> Optional[date]:
        value = self.db.scalar(
            "SELECT MAX(day) FROM stock_bars WHERE symbol = ? AND adjust = ?", (symbol, adjust)
        )
        return date.fromisoformat(value) if value else None

    def snapshot_rows(self, day: date) -> List[Dict[str, Any]]:
        """某交易日全市场快照行（含名称）。"""

        return _rows(
            self.db.query(
                "SELECT b.symbol, COALESCE(i.name, b.symbol) AS name, b.open, b.high, b.low, b.close, "
                "b.pre_close, b.volume, b.amount, b.pct_change, b.turnover_rate "
                "FROM stock_bars b LEFT JOIN instruments i ON i.symbol = b.symbol "
                "WHERE b.day = ? AND b.adjust = ?",
                (day.isoformat(), RAW),
            )
        )

    def snapshot_row(self, symbol: str, day: date) -> Optional[Dict[str, Any]]:
        row = self.db.one(
            "SELECT symbol, open, high, low, close, pre_close, volume, amount, pct_change, turnover_rate "
            "FROM stock_bars WHERE symbol = ? AND day = ? AND adjust = ?",
            (symbol, day.isoformat(), RAW),
        )
        return dict(row) if row else None

    def snapshot_count(self, day: date) -> int:
        return self.db.scalar(
            "SELECT COUNT(*) FROM stock_bars WHERE day = ? AND adjust = ?", (day.isoformat(), RAW)
        ) or 0

    def snapshot_days(self, limit: int = 400) -> List[str]:
        return [
            row[0]
            for row in self.db.query(
                "SELECT DISTINCT day FROM stock_bars WHERE adjust = ? ORDER BY day DESC LIMIT ?",
                (RAW, limit),
            )
        ]

    # ---- 涨停池 -----------------------------------------------------------
    def replace_limit_pool(self, day: date, kind: str, stocks: Sequence[LimitStock]) -> int:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM limit_pool WHERE day = ? AND kind = ?", (day.isoformat(), kind))
            conn.executemany(
                "INSERT OR REPLACE INTO limit_pool(day, kind, symbol, name, pct_change, price, amount, boards, "
                "first_time, last_time, open_count, seal_amount, industry, turnover_rate, float_cap, stat) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (day.isoformat(), kind, s.symbol, s.name, s.pct_change, s.price, s.amount, s.boards,
                     s.first_time, s.last_time, s.open_count, s.seal_amount, s.industry,
                     s.turnover_rate, s.float_cap, s.stat)
                    for s in stocks
                ],
            )
        self.set_meta("limit_pool:{}:{}".format(day.isoformat(), kind), str(len(stocks)))
        return len(stocks)

    def limit_pool(self, day: date, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM limit_pool WHERE day = ?"
        params: List[Any] = [day.isoformat()]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY boards DESC, COALESCE(first_time, '99') ASC, symbol"
        return _rows(self.db.query(sql, params))

    def has_limit_pool(self, day: date, kind: str = "up") -> bool:
        """是否已经采集过该日涨停池（即使当天一只都没有也算采集过）。"""

        return self.get_meta("limit_pool:{}:{}".format(day.isoformat(), kind)) is not None

    # ---- 板块 -------------------------------------------------------------
    def replace_sectors(self, day: date, kind: str, quotes: Sequence[SectorQuote]) -> int:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM sectors WHERE day = ? AND kind = ?", (day.isoformat(), kind))
            conn.executemany(
                "INSERT OR REPLACE INTO sectors(day, kind, name, pct_change, amount, net_inflow, up_count, "
                "down_count, leader_name, leader_pct) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (day.isoformat(), kind, q.name, q.pct_change, q.amount, q.net_inflow, q.up_count,
                     q.down_count, q.leader_name, q.leader_pct)
                    for q in quotes
                ],
            )
        return len(quotes)

    def sectors(self, day: date, kind: str) -> List[Dict[str, Any]]:
        return _rows(
            self.db.query(
                "SELECT name, pct_change, amount, net_inflow, up_count, down_count, leader_name, leader_pct "
                "FROM sectors WHERE day = ? AND kind = ? ORDER BY pct_change DESC",
                (day.isoformat(), kind),
            )
        )

    # ---- 键值元数据 -------------------------------------------------------
    def set_meta(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> Optional[str]:
        return self.db.scalar("SELECT value FROM meta WHERE key = ?", (key,))
