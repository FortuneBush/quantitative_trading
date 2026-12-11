"""研究产出的读写：复盘文档、预测记录、自选、复盘笔记、采集记录。"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Dict, List, Optional, Sequence

from quant_monitor.domain.symbols import now_market
from quant_monitor.storage.database import Database


def _stamp() -> str:
    return now_market().isoformat(timespec="seconds")


class ReviewStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, day: date, payload: Dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO reviews(day, payload, generated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(day) DO UPDATE SET payload = excluded.payload, generated_at = excluded.generated_at",
            (day.isoformat(), json.dumps(payload, ensure_ascii=False), _stamp()),
        )

    def get(self, day: date) -> Optional[Dict[str, Any]]:
        row = self.db.one("SELECT payload FROM reviews WHERE day = ?", (day.isoformat(),))
        return json.loads(row[0]) if row else None

    def days(self, limit: int = 400) -> List[str]:
        return [row[0] for row in self.db.query("SELECT day FROM reviews ORDER BY day DESC LIMIT ?", (limit,))]

    def latest_day(self) -> Optional[date]:
        value = self.db.scalar("SELECT MAX(day) FROM reviews")
        return date.fromisoformat(value) if value else None

    def recent(self, end_day: date, limit: int = 30) -> List[Dict[str, Any]]:
        """最近若干份复盘（升序），用于画情绪、成交额等趋势。"""

        rows = self.db.query(
            "SELECT payload FROM reviews WHERE day <= ? ORDER BY day DESC LIMIT ?",
            (end_day.isoformat(), limit),
        )
        return [json.loads(row[0]) for row in reversed(rows)]


class ForecastStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, record: Dict[str, Any]) -> None:
        """保存一条预测；同一天对同一标的重复生成时覆盖（已验证的不再改动）。"""

        self.db.execute(
            "INSERT INTO forecasts(made_on, target_day, subject, subject_name, subject_type, direction, score, "
            "confidence, base_close, payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(made_on, subject) DO UPDATE SET target_day = excluded.target_day, "
            "subject_name = excluded.subject_name, direction = excluded.direction, score = excluded.score, "
            "confidence = excluded.confidence, base_close = excluded.base_close, payload = excluded.payload, "
            "created_at = excluded.created_at WHERE forecasts.outcome = 'pending'",
            (
                record["made_on"], record["target_day"], record["subject"], record["subject_name"],
                record["subject_type"], record["direction"], record["score"], record["confidence"],
                record.get("base_close"), json.dumps(record["payload"], ensure_ascii=False), _stamp(),
            ),
        )

    @staticmethod
    def _decode(row: Any) -> Dict[str, Any]:
        item = dict(row)
        item["payload"] = json.loads(item["payload"])
        return item

    def made_on(self, day: date) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM forecasts WHERE made_on = ? ORDER BY subject_type, subject", (day.isoformat(),)
        )
        return [self._decode(row) for row in rows]

    def latest_made_on(self) -> Optional[date]:
        value = self.db.scalar("SELECT MAX(made_on) FROM forecasts")
        return date.fromisoformat(value) if value else None

    def pending(self) -> List[Dict[str, Any]]:
        return [self._decode(r) for r in self.db.query("SELECT * FROM forecasts WHERE outcome = 'pending'")]

    def set_outcome(self, forecast_id: int, outcome: str, actual_pct: Optional[float]) -> None:
        self.db.execute(
            "UPDATE forecasts SET outcome = ?, actual_pct = ?, evaluated_at = ? WHERE id = ?",
            (outcome, actual_pct, _stamp(), forecast_id),
        )

    def history(
        self, subject: Optional[str] = None, subject_type: Optional[str] = None, limit: int = 60
    ) -> List[Dict[str, Any]]:
        sql = (
            "SELECT id, made_on, target_day, subject, subject_name, subject_type, direction, score, "
            "confidence, base_close, outcome, actual_pct FROM forecasts"
        )
        where, params = [], []  # type: List[str], List[Any]
        if subject:
            where.append("subject = ?")
            params.append(subject)
        if subject_type:
            where.append("subject_type = ?")
            params.append(subject_type)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY target_day DESC, subject_type, subject LIMIT ?"
        params.append(limit)
        return [dict(row) for row in self.db.query(sql, params)]

    def stats(self) -> List[Dict[str, Any]]:
        """按标的类型和方向统计命中率（只统计已验证的预测）。"""

        rows = self.db.query(
            "SELECT subject_type, direction, COUNT(*) AS total, "
            "SUM(CASE WHEN outcome = 'hit' THEN 1 ELSE 0 END) AS hits, AVG(actual_pct) AS avg_pct "
            "FROM forecasts WHERE outcome IN ('hit', 'miss') GROUP BY subject_type, direction"
        )
        return [dict(row) for row in rows]


class WatchlistStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def all(self) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT w.symbol, COALESCE(i.name, w.name, w.symbol) AS name, w.note, w.added_at "
            "FROM watchlist w LEFT JOIN instruments i ON i.symbol = w.symbol ORDER BY w.sort_order, w.added_at"
        )
        return [dict(row) for row in rows]

    def symbols(self) -> List[str]:
        return [row["symbol"] for row in self.all()]

    def contains(self, symbol: str) -> bool:
        return self.db.one("SELECT 1 FROM watchlist WHERE symbol = ?", (symbol,)) is not None

    def add(self, symbol: str, name: Optional[str] = None, note: str = "") -> None:
        order = (self.db.scalar("SELECT COALESCE(MAX(sort_order), 0) FROM watchlist") or 0) + 1
        self.db.execute(
            "INSERT INTO watchlist(symbol, name, note, sort_order, added_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET name = COALESCE(excluded.name, name)",
            (symbol, name, note, order, _stamp()),
        )

    def set_note(self, symbol: str, note: str) -> bool:
        return self.db.execute("UPDATE watchlist SET note = ? WHERE symbol = ?", (note, symbol)).rowcount > 0

    def set_name(self, symbol: str, name: str) -> None:
        self.db.execute("UPDATE watchlist SET name = ? WHERE symbol = ?", (name, symbol))

    def remove(self, symbol: str) -> bool:
        return self.db.execute("DELETE FROM watchlist WHERE symbol = ?", (symbol,)).rowcount > 0

    def seed(self, symbols: Sequence[str]) -> None:
        """仅在自选表从未初始化过时写入配置里的种子。"""

        if self.db.scalar("SELECT value FROM meta WHERE key = 'watchlist_seeded'"):
            return
        with self.db.transaction() as conn:
            for symbol in symbols:
                self.add(symbol)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('watchlist_seeded', '1')")


class JournalStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def get(self, day: date) -> Dict[str, Any]:
        row = self.db.one("SELECT content, updated_at FROM journal WHERE day = ?", (day.isoformat(),))
        if row is None:
            return {"day": day.isoformat(), "content": "", "updated_at": None}
        return {"day": day.isoformat(), "content": row["content"], "updated_at": row["updated_at"]}

    def save(self, day: date, content: str) -> Dict[str, Any]:
        if content.strip():
            self.db.execute(
                "INSERT INTO journal(day, content, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(day) DO UPDATE SET content = excluded.content, updated_at = excluded.updated_at",
                (day.isoformat(), content, _stamp()),
            )
        else:
            self.db.execute("DELETE FROM journal WHERE day = ?", (day.isoformat(),))
        return self.get(day)

    def days(self) -> List[str]:
        return [row[0] for row in self.db.query("SELECT day FROM journal ORDER BY day DESC")]


class SyncStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def start(self, trade_day: Optional[date]) -> int:
        cursor = self.db.execute(
            "INSERT INTO sync_runs(trade_day, started_at, status) VALUES (?, ?, 'running')",
            (trade_day.isoformat() if trade_day else None, _stamp()),
        )
        return int(cursor.lastrowid)

    def finish(self, run_id: int, status: str, steps: List[Dict[str, Any]]) -> None:
        self.db.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, steps = ? WHERE id = ?",
            (_stamp(), status, json.dumps(steps, ensure_ascii=False), run_id),
        )

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        rows = self.db.query("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,))
        result = []
        for row in rows:
            item = dict(row)
            item["steps"] = json.loads(item["steps"])
            result.append(item)
        return result

    def mark_interrupted(self) -> None:
        """进程上次异常退出时遗留的 running 记录改成 interrupted。"""

        self.db.execute(
            "UPDATE sync_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (_stamp(),)
        )
