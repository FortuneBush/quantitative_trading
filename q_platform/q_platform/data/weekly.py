"""周度步骤（估值、财报刷新、分红、退市股、差错更正、股池复核、因子评估）这一次该不该跑。

    python -m q_platform.data.weekly due 2026-12-25      # 打印 1（该跑）或 0
    python -m q_platform.data.weekly done 2026-12-25     # 记下以这一天为目标日做过了

更新不是每天都跑。原来按"目标日是周五"判断，不在周五更新就一直轮不到：2026-12 连续两次更新的目标日是周二和周一，
估值样本停了一周多。现在看上一次做完的目标日：从那以后满 GAP 个交易日，或者从没做过，就该跑。

"做过"记在 data/logs/weekly.json，由 scripts/daily_update.sh 在周度的行情 / 财报刷新没有失败时写入。
不从 status-<目标日>.json 推断：同一个目标日重跑时那个文件会被覆盖。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence

from q_platform.data.reference import SHANGHAI, trading_days

GAP = 5
MARKER = "weekly.json"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def last_done(logs: Path) -> Optional[str]:
    """上一次做完周度步骤的目标日；没有记录或文件坏了都当作没做过。"""

    try:
        day = json.loads((logs / MARKER).read_text(encoding="utf-8")).get("target")
    except (OSError, ValueError, AttributeError):
        return None
    return day if isinstance(day, str) and DAY.fullmatch(day) else None


def due(last: Optional[str], target: str, days: Sequence[str], gap: int = GAP) -> bool:
    """days 是交易日历。上次的目标日之后、到这次目标日为止满 gap 个交易日就该跑；补跑更早的目标日不算。"""

    if last is None:
        return True
    return sum(1 for d in days if last < d <= target) >= gap


def mark(logs: Path, target: str, now: Optional[datetime] = None) -> str:
    """记下 target 做过了，返回记录里的目标日。只往后推：补跑更早的目标日不会把记录改回去。"""

    last = last_done(logs)
    if last is not None and last >= target:
        return last
    logs.mkdir(parents=True, exist_ok=True)
    body = {"target": target, "finished_at": (now or datetime.now(SHANGHAI)).isoformat(timespec="seconds")}
    temporary = logs / (MARKER + ".tmp")
    temporary.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, logs / MARKER)
    return target


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.weekly", description="周度步骤该不该跑（上次做完之后满 {} 个交易日）".format(GAP))
    parser.add_argument("command", choices=("due", "done"))
    parser.add_argument("target", help="目标交易日，如 2026-12-25")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--logs", default="data/logs")
    args = parser.parse_args(argv)
    if not DAY.fullmatch(args.target):
        parser.error("日期写成 2026-12-25 这样")
    logs = Path(args.logs)
    if args.command == "done":
        print("周度步骤记到 {}".format(mark(logs, args.target)))
        return 0
    conn = sqlite3.connect("file:{}?mode=ro".format(Path(args.db).as_posix()), uri=True)
    try:
        print(int(due(last_done(logs), args.target, trading_days(conn))))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
