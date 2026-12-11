"""SQLite 连接封装：WAL、外键、线程安全、顺序迁移。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, List, Optional, Sequence, Union

from quant_monitor.storage.schema import MIGRATIONS, SCHEMA_VERSION


class Database:
    """一个进程共享一条连接，用可重入锁串行化访问。

    采集任务在后台线程写、API 在线程池里读，访问量很小，一把锁足够。
    不要让多个应用进程同时写同一个数据库文件。
    """

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            current = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if current > SCHEMA_VERSION:
                raise RuntimeError(
                    "数据库版本 {} 高于程序支持的 {}，请升级程序".format(current, SCHEMA_VERSION)
                )
            for version, script in MIGRATIONS:
                if version <= current:
                    continue
                self._conn.executescript(
                    "BEGIN;\n{}\nPRAGMA user_version = {};\nCOMMIT;".format(script, version)
                )

    @property
    def schema_version(self) -> int:
        return self.scalar("PRAGMA user_version")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """把多条写入合并成一个事务；可嵌套（内层复用外层事务）。"""

        with self._lock:
            if self._conn.in_transaction:
                yield self._conn
                return
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        with self.transaction() as conn:
            conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] = ()) -> Any:
        row = self.one(sql, params)
        return row[0] if row is not None else None

    def close(self) -> None:
        with self._lock:
            self._conn.close()
