"""清洗库（clean.db）的表结构与读写。

清洗库与原始库分开存放：原始库只由采集程序写入，清洗库完全由原始库推导而来，
随时可以删掉重建。两者用 SQLite 的 ATTACH 联合查询（见 loader.py）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Union

import numpy as np
import pandas as pd

from q_platform.clean.bars import DERIVED_COLUMNS
from q_platform.clean.fundamentals import PIT_COLUMNS

SCHEMA_VERSION = 2
WRITE_CHUNK = 50000
DAILY_COLUMNS = tuple(DERIVED_COLUMNS) + ("total_share", "total_mv", "mv_src")

_TEXT = {"symbol", "trade_date", "report_date", "report_type", "avail_date", "avail_basis", "announce_date"}
_INTEGER = {"factor_src", "gap_days", "one_word", "st_like", "st_src", "flag", "fiscal_year", "period", "restated",
            "superseded", "audited"}


def _column_ddl(name: str) -> str:
    kind = "TEXT" if name in _TEXT else "INTEGER" if name in _INTEGER else "REAL"
    return '"{}" {}'.format(name, kind)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS symbol_state (
    symbol TEXT PRIMARY KEY,
    asset_type TEXT,
    fingerprint TEXT,       -- 原始数据指纹；与当前原始库不一致时该证券需要重算
    rows INTEGER,
    first_date TEXT,
    last_date TEXT,
    built_at TEXT
);

CREATE TABLE IF NOT EXISTS daily (
    {daily},
    PRIMARY KEY (symbol, trade_date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS fin_pit (
    {fin},
    PRIMARY KEY (symbol, report_date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS dq_issues (
    dataset TEXT NOT NULL,      -- 问题所在的原始表
    symbol TEXT,                -- 为空表示全局性问题
    trade_date TEXT,            -- 首次出现的日期（如适用）
    check_name TEXT NOT NULL,
    severity TEXT NOT NULL,     -- error 必须处理 / warn 使用时要留意 / info 已自动处理或仅供了解
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_fin_pit_avail ON fin_pit(symbol, avail_date);
CREATE INDEX IF NOT EXISTS idx_dq_symbol ON dq_issues(symbol);
CREATE INDEX IF NOT EXISTS idx_dq_check ON dq_issues(check_name);
""".format(
    daily=",\n    ".join(_column_ddl(c) for c in DAILY_COLUMNS),
    fin=",\n    ".join(_column_ddl(c) for c in PIT_COLUMNS),
)


def _records(frame: pd.DataFrame, columns: Sequence[str]) -> List[tuple]:
    """DataFrame -> 可直接写入 SQLite 的元组列表（NaN 转为 NULL，numpy 标量转为 Python 值）。"""

    data = frame[list(columns)]
    arrays = []
    for name in columns:
        series = data[name]
        if series.dtype.kind == "f":
            values = series.to_numpy(dtype="float64")
            cells = values.astype(object)
            cells[~np.isfinite(values)] = None
            if name in _INTEGER:
                cells = np.array([None if v is None else int(v) for v in cells], dtype=object)
        elif series.dtype.kind in "iub":
            cells = series.to_numpy().astype(object)
        else:
            cells = series.astype(object).where(series.notna(), None).to_numpy()
        arrays.append(cells)
    return list(zip(*arrays))


class CleanStore:
    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self.conn.execute("PRAGMA temp_store = MEMORY")
        self.conn.execute("PRAGMA cache_size = -100000")   # 约 100 MB 页缓存
        self.conn.executescript(SCHEMA_SQL)
        self._migrate()
        self.set_meta("schema_version", str(SCHEMA_VERSION))
        self.conn.commit()

    def _migrate(self) -> None:
        """给旧版清洗库补上新增的列（值为空，随后由逻辑版本号触发的重算填上）。"""

        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(daily)")}
        for column in DAILY_COLUMNS:
            if column not in existing:
                self.conn.execute("ALTER TABLE daily ADD COLUMN {}".format(_column_ddl(column)))

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "CleanStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ---- meta ------------------------------------------------------------
    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                          (key, value))

    def get_meta(self, key: str) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    # ---- 逐证券的派生日线 ---------------------------------------------------
    def fingerprints(self) -> Dict[str, str]:
        return dict(self.conn.execute("SELECT symbol, fingerprint FROM symbol_state"))

    def reset(self) -> None:
        """清空全部派生数据（全量重建前调用）。"""

        with self.conn:
            # 按日期的索引在批量写入时是随机写，先删掉，写完再由 ensure_indexes 重建。
            self.conn.execute("DROP INDEX IF EXISTS idx_daily_date")
            for table in ("daily", "fin_pit", "dq_issues", "symbol_state"):
                self.conn.execute("DELETE FROM {}".format(table))

    def ensure_indexes(self) -> None:
        with self.conn:
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_date ON daily(trade_date)")

    def _changed_rows(self, new: pd.DataFrame, symbols: Sequence[str]):
        """与库里已有的行比较，返回（需要写入的行, 需要删除的 (symbol, trade_date)）。

        日常增量时，一只证券只是末尾多了几行，绝大部分历史行不变；只写有变化的行
        可以把写入量减少两到三个数量级，结果与整段替换完全相同。
        """

        old = pd.read_sql_query(
            "SELECT * FROM daily WHERE symbol IN ({})".format(",".join("?" * len(symbols))), self.conn, params=list(symbols))
        if old.empty:
            return new, []
        merged = new.merge(old, on=["symbol", "trade_date"], how="left", suffixes=("", "__old"), indicator=True)
        changed = (merged["_merge"] == "left_only").to_numpy()
        for column in DAILY_COLUMNS[2:]:
            a = pd.to_numeric(merged[column], errors="coerce").to_numpy(dtype="float64")
            b = pd.to_numeric(merged[column + "__old"], errors="coerce").to_numpy(dtype="float64")
            same = (np.isnan(a) & np.isnan(b)) | np.isclose(a, b, rtol=1e-12, atol=0.0)
            changed |= ~same
        stale = old[["symbol", "trade_date"]].merge(new[["symbol", "trade_date"]], on=["symbol", "trade_date"],
                                                    how="left", indicator=True)
        removed = stale.loc[stale["_merge"] == "left_only", ["symbol", "trade_date"]]
        return new[changed], list(removed.itertuples(index=False, name=None))

    def replace_symbols(self, frames: Iterable[pd.DataFrame], issues: List[Dict[str, Any]],
                        states: List[tuple], symbols: Sequence[str], diff: bool = True) -> int:
        """在一个事务里更新一批证券的派生日线、质量问题和构建状态，返回实际写入的行数。

        diff=True 时只写与库中不同的行（增量运行）；False 时直接整段写入（空库全量构建）。
        """

        marks = ",".join("?" * len(symbols))
        placeholders = ",".join("?" * len(DAILY_COLUMNS))
        frames = [frame for frame in frames if not frame.empty]
        new = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=DAILY_COLUMNS)
        removed: List[tuple] = []
        if diff:
            new, removed = self._changed_rows(new, symbols)
        with self.conn:
            if not diff:
                self.conn.execute("DELETE FROM daily WHERE symbol IN ({})".format(marks), list(symbols))
            self.conn.executemany("DELETE FROM daily WHERE symbol = ? AND trade_date = ?", removed)
            self.conn.execute(
                "DELETE FROM dq_issues WHERE symbol IN ({}) AND dataset IN ('daily_bars','adj_factors','valuations','instruments')"
                .format(marks), list(symbols))
            rows = len(new)
            sql = "INSERT OR REPLACE INTO daily ({}) VALUES ({})".format(
                ", ".join('"{}"'.format(c) for c in DAILY_COLUMNS), placeholders)
            for start in range(0, rows, WRITE_CHUNK):          # 分块转换，避免一次生成上百万个 Python 对象
                self.conn.executemany(sql, _records(new.iloc[start: start + WRITE_CHUNK], DAILY_COLUMNS))
            self.add_issues(issues)
            self.conn.executemany(
                "INSERT INTO symbol_state(symbol, asset_type, fingerprint, rows, first_date, last_date, built_at) "
                "VALUES(?,?,?,?,?,?,datetime('now','localtime')) ON CONFLICT(symbol) DO UPDATE SET "
                "asset_type=excluded.asset_type, fingerprint=excluded.fingerprint, rows=excluded.rows, "
                "first_date=excluded.first_date, last_date=excluded.last_date, built_at=excluded.built_at", states)
        return rows

    def remove_symbols(self, symbols: Sequence[str]) -> None:
        """原始库里已经不存在的证券，从清洗库里一并移除。"""

        with self.conn:
            for symbol in symbols:
                for table in ("daily", "symbol_state"):
                    self.conn.execute("DELETE FROM {} WHERE symbol = ?".format(table), (symbol,))
                self.conn.execute("DELETE FROM dq_issues WHERE symbol = ? AND dataset != 'financial_reports'", (symbol,))

    # ---- 财报与全局问题 -----------------------------------------------------
    def replace_fin_pit(self, frame: pd.DataFrame, issues: List[Dict[str, Any]]) -> int:
        placeholders = ",".join("?" * len(PIT_COLUMNS))
        with self.conn:
            self.conn.execute("DELETE FROM fin_pit")
            self.conn.execute("DELETE FROM dq_issues WHERE dataset = 'financial_reports'")
            self.conn.executemany("INSERT INTO fin_pit VALUES ({})".format(placeholders), _records(frame, PIT_COLUMNS))
            self.add_issues(issues)
        return len(frame)

    def replace_global_issues(self, issues: List[Dict[str, Any]]) -> None:
        """替换全市场层面的问题（symbol 为空；财报相关的由 replace_fin_pit 负责清理）。"""

        with self.conn:
            self.conn.execute("DELETE FROM dq_issues WHERE symbol IS NULL AND dataset != 'financial_reports'")
            self.conn.execute("DELETE FROM dq_issues WHERE symbol IS NULL AND check_name = 'stocks_without_financials'")
            self.add_issues(issues)

    def replace_check(self, check_name: str, issues: List[Dict[str, Any]]) -> None:
        """整体替换某一类问题（依赖全市场状态、不能逐只证券增量维护的检查）。"""

        with self.conn:
            self.conn.execute("DELETE FROM dq_issues WHERE check_name = ?", (check_name,))
            self.add_issues(issues)

    def add_issues(self, issues: List[Dict[str, Any]]) -> None:
        self.conn.executemany(
            "INSERT INTO dq_issues(dataset, symbol, trade_date, check_name, severity, detail) VALUES(?,?,?,?,?,?)",
            [(i["dataset"], i.get("symbol"), i.get("trade_date"), i["check"], i["severity"], i.get("detail")) for i in issues])
