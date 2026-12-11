"""资讯的读写与检索。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from quant_monitor.domain.symbols import now_market
from quant_monitor.storage.database import Database


class NewsStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def insert(self, records: Sequence[Dict[str, Any]]) -> int:
        """写入加工后的资讯，按 ``digest`` 去重，返回新增条数。"""

        inserted = 0
        stamp = now_market().isoformat(timespec="seconds")
        with self.db.transaction() as conn:
            for item in records:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO news(digest, source, published_at, title, content, url, tags, "
                    "sentiment, importance, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item["digest"], item["source"], item["published_at"], item["title"],
                        item["content"], item.get("url"),
                        json.dumps(item.get("tags", []), ensure_ascii=False),
                        item.get("sentiment", 0.0), item.get("importance", 0), stamp,
                    ),
                )
                if cursor.rowcount:
                    inserted += 1
                    conn.executemany(
                        "INSERT OR IGNORE INTO news_symbols(news_id, symbol) VALUES (?, ?)",
                        [(cursor.lastrowid, symbol) for symbol in item.get("symbols", [])],
                    )
        return inserted

    def search(
        self,
        *,
        day: Optional[date] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        keyword: str = "",
        tag: str = "",
        symbols: Optional[Sequence[str]] = None,
        min_importance: int = 0,
        sentiment: str = "",
        before_id: Optional[int] = None,
        order: str = "time",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        where: List[str] = []
        params: List[Any] = []
        if day is not None:
            where.append("n.published_at >= ? AND n.published_at < ?")
            params += [day.isoformat(), (day + timedelta(days=1)).isoformat()]
        if since is not None:
            where.append("n.published_at >= ?")
            params.append(since.isoformat(timespec="seconds"))
        if until is not None:
            where.append("n.published_at < ?")
            params.append(until.isoformat(timespec="seconds"))
        if keyword.strip():
            like = "%{}%".format(keyword.strip())
            where.append("(n.title LIKE ? OR n.content LIKE ?)")
            params += [like, like]
        if tag:
            where.append("EXISTS (SELECT 1 FROM json_each(n.tags) WHERE json_each.value = ?)")
            params.append(tag)
        if symbols is not None:
            if not symbols:
                return []
            marks = ",".join("?" * len(symbols))
            where.append(
                "EXISTS (SELECT 1 FROM news_symbols s WHERE s.news_id = n.id AND s.symbol IN ({}))".format(marks)
            )
            params += list(symbols)
        if min_importance > 0:
            where.append("n.importance >= ?")
            params.append(min_importance)
        if sentiment == "positive":
            where.append("n.sentiment > 0")
        elif sentiment == "negative":
            where.append("n.sentiment < 0")
        if before_id is not None:
            anchor = self.db.one("SELECT published_at FROM news WHERE id = ?", (before_id,))
            if anchor is not None:
                where.append("(n.published_at < ? OR (n.published_at = ? AND n.id < ?))")
                params += [anchor[0], anchor[0], before_id]
        sql = "SELECT n.* FROM news n"
        if where:
            sql += " WHERE " + " AND ".join(where)
        if order == "importance":
            sql += " ORDER BY n.importance DESC, n.published_at DESC, n.id DESC LIMIT ?"
        else:
            sql += " ORDER BY n.published_at DESC, n.id DESC LIMIT ?"
        params.append(limit)
        rows = [dict(row) for row in self.db.query(sql, params)]
        return self._attach_symbols(rows)

    def _attach_symbols(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not rows:
            return rows
        ids = [row["id"] for row in rows]
        marks = ",".join("?" * len(ids))
        links: Dict[int, List[Dict[str, str]]] = {}
        for link in self.db.query(
            "SELECT s.news_id, s.symbol, COALESCE(i.name, s.symbol) AS name FROM news_symbols s "
            "LEFT JOIN instruments i ON i.symbol = s.symbol WHERE s.news_id IN ({})".format(marks),
            ids,
        ):
            links.setdefault(link["news_id"], []).append({"symbol": link["symbol"], "name": link["name"]})
        for row in rows:
            row["tags"] = json.loads(row["tags"])
            row["symbols"] = links.get(row["id"], [])
            row.pop("digest", None)
        return rows

    def tag_counts(self, since: datetime) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT json_each.value AS tag, COUNT(*) AS count FROM news n, json_each(n.tags) "
            "WHERE n.published_at >= ? GROUP BY json_each.value ORDER BY count DESC",
            (since.isoformat(timespec="seconds"),),
        )
        return [dict(row) for row in rows]

    def count(self) -> int:
        return self.db.scalar("SELECT COUNT(*) FROM news") or 0

    def latest_time(self) -> Optional[str]:
        return self.db.scalar("SELECT MAX(published_at) FROM news")

    def prune(self, before: datetime) -> int:
        """删除发布时间早于 ``before`` 的资讯。"""

        cursor = self.db.execute("DELETE FROM news WHERE published_at < ?", (before.isoformat(timespec="seconds"),))
        return cursor.rowcount
