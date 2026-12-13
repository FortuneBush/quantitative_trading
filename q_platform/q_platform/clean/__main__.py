"""命令行入口：``python -m q_platform.clean build|report``。"""

from __future__ import annotations

import argparse
import sys


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.clean", description="A 股原始数据的清洗与质量检查")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="由原始库生成 / 更新清洗库")
    build.add_argument("--raw", default="data/market.db", help="原始库路径（只读）")
    build.add_argument("--out", default="data/clean.db", help="清洗库路径")
    build.add_argument("--full", action="store_true", help="清空清洗库后全量重建")
    build.add_argument("--symbols", default="", help="只处理这些证券代码（逗号分隔），用于排查")

    report = sub.add_parser("report", help="打印质量报告")
    report.add_argument("--out", default="data/clean.db", help="清洗库路径")
    report.add_argument("--examples", type=int, default=3, help="每类问题展示的例子数")

    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    from q_platform.clean import pipeline

    if args.command == "build":
        symbols = [s.strip().zfill(6) for s in args.symbols.split(",") if s.strip()]
        pipeline.build(args.raw, args.out, full=args.full, symbols=symbols or None)
        return 0
    print(pipeline.report(args.out, args.examples))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
