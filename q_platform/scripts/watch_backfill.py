"""Watch one backfill snapshot without opening the market database for writing."""

import argparse
from contextlib import closing
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
import subprocess
import time


def snapshot(args):
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if args.since == "*":
            rows = db.execute("""
                SELECT stage, status, COUNT(*) FROM backfill_jobs
                WHERE target=? GROUP BY stage, status
            """, (args.target,)).fetchall()
        else:
            rows = db.execute("""
                SELECT stage, status, COUNT(*) FROM backfill_jobs
                WHERE since=? AND target=? GROUP BY stage, status
            """, (args.since, args.target)).fetchall()
    stages = {}
    for stage, status, count in rows:
        stages.setdefault(stage, {})[status] = count
    total = sum(r[2] for r in rows)
    ok = sum(r[2] for r in rows if r[1] == "ok")
    service = subprocess.check_output(
        ["systemctl", "show", args.unit, "-p", "ActiveState", "--value"],
        text=True, timeout=10).strip()
    if ok == total == args.expected and total > 0:
        state = "complete"
    elif service in {"inactive", "failed"}:
        state = "interrupted"
    else:
        state = "running"
    return dict(target=args.target, since=args.since, state=state, service=service,
                expected=args.expected, found=total, ok=ok, stages=stages,
                checked_at=datetime.now().astimezone().isoformat(timespec="seconds"))


def notify(args, message):
    cmd = ["tmux", "-S", args.socket]
    clients = subprocess.run(cmd + ["list-clients", "-t", args.session, "-F",
                                    "#{session_id} #{client_tty}"], capture_output=True,
                             text=True, timeout=5)
    sent = False
    for line in clients.stdout.splitlines():
        session, _, tty = line.partition(" ")
        if session != args.session or not tty:
            continue
        result = subprocess.run(cmd + ["display-message", "-c", tty, "-t", args.pane,
                                       "-d", "0", message], capture_output=True, timeout=5)
        if result.returncode == 0:
            sent = True
    return sent


def cycle(args):
    previous = json.loads(args.status.read_text()) if args.status.exists() else {}
    record = snapshot(args)
    state = record["state"]
    sent = previous.get("notified", False) and previous.get("state") == state
    # Confirm an incomplete stop on two polls to allow a manual restart.
    alert = state == "complete" or (state == "interrupted" and previous.get("state") == state)
    if alert and not sent:
        label = "下载完成，校验通过" if state == "complete" else "下载已停止，尚未全部通过校验"
        message = f"A股 {args.target}：{label} {record['ok']}/{args.expected}。详情：{args.status.name}"
        sent = notify(args, message)
    record["notified"] = sent
    temporary = args.status.with_suffix(".tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(args.status)
    if state != previous.get("state") or sent != previous.get("notified"):
        logging.info("state=%s ok=%d/%d tmux_delivered=%s", state, record["ok"], args.expected, sent)
    return state == "complete" and sent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="*")
    for arg in ("target", "unit", "socket", "session", "pane"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--expected", type=int, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--status", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            if cycle(args):
                return
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            logging.exception("Could not verify snapshot or deliver notification; retrying")
        time.sleep(60)


if __name__ == "__main__":
    main()
