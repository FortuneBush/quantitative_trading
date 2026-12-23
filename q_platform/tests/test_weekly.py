"""周度步骤触发条件的测试：只看上次做完的目标日和交易日历，不看星期几。"""

import json
import sqlite3
from datetime import datetime

from q_platform.data import weekly
from q_platform.data.reference import SHANGHAI

# 2026-12-14 是周一；12-19、12-20、12-26、12-27 是周末
DAYS = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
        "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28"]


def test_due_counts_trading_days_since_the_last_run_not_weekdays():
    assert weekly.due(None, "2026-12-21", DAYS)                      # 从没做过
    assert not weekly.due("2026-12-15", "2026-12-21", DAYS)          # 周二做过，下周一才过了 4 个交易日
    assert weekly.due("2026-12-15", "2026-12-22", DAYS)              # 满 5 个交易日：目标日是周二也该跑
    assert weekly.due("2026-12-18", "2026-12-25", DAYS)              # 每天都更新时就是每周五
    assert not weekly.due("2026-12-18", "2026-12-24", DAYS)
    assert not weekly.due("2026-12-25", "2026-12-25", DAYS)          # 同一个目标日重跑
    assert not weekly.due("2026-12-25", "2026-12-16", DAYS)          # 补跑更早的目标日


def test_marker_only_moves_forward_and_bad_files_mean_never_done(tmp_path):
    logs = tmp_path / "logs"
    assert weekly.last_done(logs) is None
    now = datetime(2026, 12, 22, 16, 30, tzinfo=SHANGHAI)
    assert weekly.mark(logs, "2026-12-21", now) == "2026-12-21"
    assert json.loads((logs / weekly.MARKER).read_text(encoding="utf-8")) == {"target": "2026-12-21", "finished_at": "2026-12-22T16:30:00+08:00"}
    assert weekly.mark(logs, "2026-12-15", now) == "2026-12-21"      # 不往回改
    assert weekly.last_done(logs) == "2026-12-21"
    assert weekly.mark(logs, "2026-12-28", now) == "2026-12-28"
    for broken in ("", "[]", '{"target": 20261228}', '{"target": "下周"}'):
        (logs / weekly.MARKER).write_text(broken, encoding="utf-8")
        assert weekly.last_done(logs) is None


def test_command_line_reads_the_calendar_from_the_database(tmp_path, capsys):
    db = tmp_path / "market.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trade_calendar (trade_date TEXT PRIMARY KEY, is_open INTEGER NOT NULL)")
    conn.executemany("INSERT INTO trade_calendar VALUES (?, 1)", [(d,) for d in DAYS])
    conn.executemany("INSERT INTO trade_calendar VALUES (?, 0)", [("2026-12-19",), ("2026-12-20",)])
    conn.commit()
    conn.close()
    logs = tmp_path / "logs"
    common = ["--db", str(db), "--logs", str(logs)]

    def answer(*words):
        assert weekly.main(list(words) + common) == 0
        return capsys.readouterr().out.strip()

    assert answer("due", "2026-12-21") == "1"
    assert answer("done", "2026-12-21") == "周度步骤记到 2026-12-21"
    assert answer("due", "2026-12-25") == "0"                        # 12-22 ~ 12-25 只有 4 个交易日
    assert answer("due", "2026-12-28") == "1"
