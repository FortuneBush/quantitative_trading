"""命令行：``python -m q_platform.factors list|eval|select``。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.factors", description="因子评估")
    parser.add_argument("--clean", default="data/clean.db")
    parser.add_argument("--cache", default="", help="宽表缓存目录（默认不缓存：分段评估每段的日期范围不同，缓存意义不大）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出因子")
    ev = sub.add_parser("eval", help="评估因子，输出 Markdown 报告")
    ev.add_argument("--start", default="2012-01-01")
    ev.add_argument("--end", default="2099-12-31")
    ev.add_argument("--freq", default="W", help="调仓频率 D / W / M")
    ev.add_argument("--horizon", type=int, default=None, help="持有交易日数，默认 D=1 W=5 M=20")
    ev.add_argument("--factors", default="", help="逗号分隔，默认全部")
    ev.add_argument("--base", default="all", help="股池：all / 000300 / 000905 / csi1000_proxy …")
    ev.add_argument("--rank-by", default=None)
    ev.add_argument("--top", type=int, default=None)
    ev.add_argument("--min-days", type=int, default=120)
    ev.add_argument("--boards", default="")
    ev.add_argument("--neutralize", action="store_true", help="对数市值中性")
    ev.add_argument("--out", default="data/factor_report.md")
    ev.add_argument("--checkpoint", default="data/factor_checkpoints", help="分段结果的断点目录；空字符串表示不保存")
    se = sub.add_parser("select", help="按事先写死的规则筛选质量 / 估值 / 分红因子，只用 2015-2022（规则见 selection.py）")
    se.add_argument("--out", default="data/factors/selection.md")
    se.add_argument("--workers", type=int, default=8)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    from q_platform.factors import FACTORS, report, run
    from q_platform.factors import selection
    from q_platform.factors.evaluate import as_json
    from q_platform.universe import PoolData, PoolSpec

    if args.command == "list":
        for factor in FACTORS.values():
            print("{:<16} {:<12} {:<8} {}".format(factor.name, factor.label, factor.family, factor.note))
        return 0
    if args.command == "select":
        result = selection.study(args.clean, args.workers)
        result.update(selection.backtest(args.clean, result["chosen"]))
        text = selection.report(result)
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8")
        Path(args.out).with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        print(text)
        return 0
    names = [f for f in args.factors.split(",") if f]
    if not names and args.end > selection.DEV_END:
        # 这几个因子还没看过 2023 年以后的结果，留给以后的正式检验；要看就点名，并登记到 EXTRA_TRIALS
        names = [n for n in FACTORS if n not in selection.CANDIDATES]
        print("默认不评估 {}：它们的留出段还没用过".format("、".join(selection.CANDIDATES)))
    spec = PoolSpec(base=args.base, rank_by=args.rank_by, top=args.top, min_days_listed=args.min_days,
                    boards=tuple(b for b in args.boards.split(",") if b) or None)
    with PoolData(args.clean, cache_dir=args.cache or None) as data:
        outcome = run(data, start=args.start, end=args.end, spec=spec,
                      factors=names or None, freq=args.freq,
                      horizon=args.horizon, neutralize=args.neutralize, checkpoint_dir=args.checkpoint or None)
    text = report(outcome)
    Path(args.out).write_text(text, encoding="utf-8")
    Path(args.out).with_suffix(".json").write_text(json.dumps(as_json(outcome), ensure_ascii=False), encoding="utf-8")
    print(text)
    print("报告已写入 {}".format(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
