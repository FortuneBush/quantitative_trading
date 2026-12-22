"""命令行：python -m q_platform.paper create | update | status

    python -m q_platform.paper create --strategy reversal_buffer_w --capital 300000
    python -m q_platform.paper update            # 所有账户：补信号、记账、写报告（数据更新后运行）
    python -m q_platform.paper status
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from q_platform.paper import account as paper
from q_platform.universe.pool import PoolData


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.paper", description="模拟盘（只做研究记录，不下单）")
    parser.add_argument("--clean", default="data/clean.db")
    parser.add_argument("--paper", default="data/paper.db")
    parser.add_argument("--out", default="data/paper")
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("create", help="开模拟账户")
    new.add_argument("--strategy", required=True)
    new.add_argument("--name", default=None)
    new.add_argument("--capital", type=float, default=300_000.0)
    new.add_argument("--first-signal", default=None, help="首个信号日，默认数据里最近一个调仓日")
    for command, text in (("update", "补信号、记账、写报告"), ("status", "只看状态")):
        sub.add_parser(command, help=text).add_argument("--name", default=None)
    args = parser.parse_args(argv)
    conn = paper.connect(args.paper)
    failed = 0
    with PoolData(args.clean) as data:
        try:
            if args.command == "create":
                a = paper.create(conn, data, args.strategy, name=args.name, capital=args.capital, first_signal=args.first_signal)
                print("已开模拟账户 {}：本金 {:,.0f} 元，首个信号 {}。运行 update 开始记账".format(a["name"], a["capital"], a["first_signal"]))
                return 0
            names = [args.name] if args.name else [r[0] for r in conn.execute("SELECT name FROM accounts ORDER BY created_at")]
            if not names:
                print("还没有模拟账户")
            for name in names:
                try:
                    if args.command == "status":
                        print(paper.status(conn, data, name))
                        continue
                    done = paper.update(conn, data, name)
                    text = paper.status(conn, data, name, done["replay"])
                    out = Path(args.out) / (name + ".md")
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(text, encoding="utf-8")
                    out.with_suffix(".json").write_text(json.dumps(paper.snapshot(conn, data, name, done["replay"]), ensure_ascii=False), encoding="utf-8")
                    print("{}：新增信号 {}，新记账 {} 天 → {}".format(name, "、".join(done["new_signals"]) or "无", len(done["new_days"]), out))
                    for d, old, now in done["revised"][:3]:
                        print("  警告：{} 的净值按现在的行情应为 {:,.2f}，账上是 {:,.2f}（来源修订了历史数据，保留原账）".format(d, now, old))
                except paper.PaperError as exc:
                    failed += 1
                    print("{}：{}".format(name, exc), file=sys.stderr)
        except (paper.PaperError, KeyError) as exc:
            print(exc, file=sys.stderr)
            return 1
        finally:
            conn.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
