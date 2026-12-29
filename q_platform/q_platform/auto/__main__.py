"""命令行：python -m q_platform.auto run | set | status | probe

    python -m q_platform.auto run                  # 常驻（用 scripts/live.sh 启停）；--once 只检查一次，要更新就等它跑完
    python -m q_platform.auto set --minutes 60     # 检查间隔；--off 关闭，--on 打开
    python -m q_platform.auto status
    python -m q_platform.auto probe 2026-12-23     # 数据源发布这一天的日线了没有：退出码 0 发布了，3 还没有
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from pathlib import Path

from q_platform.auto import updater


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.auto", description="隔一段时间检查一次，有新交易日的行情就自动更新")
    parser.add_argument("--data", default="data")
    sub = parser.add_subparsers(dest="command", required=True)
    loop = sub.add_parser("run", help="常驻检查")
    loop.add_argument("--once", action="store_true", help="只检查一次")
    loop.add_argument("--script", default="scripts/daily_update.sh")
    change = sub.add_parser("set", help="打开、关闭或改检查间隔")
    switch = change.add_mutually_exclusive_group()
    switch.add_argument("--on", dest="enabled", action="store_const", const=True)
    switch.add_argument("--off", dest="enabled", action="store_const", const=False)
    change.add_argument("--minutes", type=int, help="多少分钟检查一次（{}~{}）".format(*updater.MINUTES))
    sub.add_parser("status", help="现在的状态")
    sub.add_parser("probe", help="数据源发布某个交易日的日线了没有").add_argument("day")
    args = parser.parse_args(argv)
    data = Path(args.data)
    if args.command == "run":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        updater.run(data, Path(args.script), once=args.once)
        return 0
    if args.command == "probe":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.day):
            parser.error("日期写成 2026-12-23 这样")
        logging.basicConfig(level=logging.WARNING)
        from q_platform.data.reference import Denied

        try:
            ok, note = updater.published(data / "market.db", args.day)
        except Denied as exc:                                               # 数据源把这台机器拒之门外：不是"还没发布"，也不是网络问题
            print(str(exc)[:160], flush=True)
            return updater.DENIED
        print(note, flush=True)
        return updater.PUBLISHED if ok else updater.PENDING
    if args.command == "set":
        config = updater.read_config(data)
        try:
            updater.write_config(data, config["enabled"] if args.enabled is None else args.enabled, config["minutes"] if args.minutes is None else args.minutes)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    s = updater.summary(data)
    print("自动更新：{}，每 {} 分钟检查一次".format("开" if s["enabled"] else "关", s["minutes"]))
    print("状态：{}{}".format(s["message"], "；上次检查 {}".format(s["checked"]) if s["checked"] else "") + ("，下次 {}".format(s["next"]) if s["next"] else ""))
    for h in s["history"]:
        result = "被数据源拒绝，停下了" if h.get("denied") else "没有完成" if not h["complete"] else "完成，{}没成功".format(h["failed"]) if h.get("failed") else "完成"
        print("  {target}  {finished} 结束，用时 {seconds} 秒，{0}{1}".format(result, "（只重试 {}）".format(h["only"]) if h.get("only") else "", **h))
    return 0


if __name__ == "__main__":
    sys.exit(main())
