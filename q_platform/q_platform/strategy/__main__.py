"""命令行：python -m q_platform.strategy list | run | picks

    python -m q_platform.strategy list
    python -m q_platform.strategy run --strategy reversal_w --start 2015-01-01
    python -m q_platform.strategy run --all --capital 300000 --out data/strategy
    python -m q_platform.strategy picks --strategy reversal_w            # 最新交易日收盘后的选股清单
    python -m q_platform.strategy exclude                                # 基本面排除条件：只在研发段比较加与不加
    python -m q_platform.strategy drawdown                               # 回撤控制：只在研发段比较三种仓位规则
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from pathlib import Path

from q_platform.strategy import library
from q_platform.strategy.cost import CostModel
from q_platform.strategy.runner import _jsonable, compare, compare_saved, latest_picks, run_strategy, save
from q_platform.universe.pool import PoolData


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.strategy", description="策略回测与选股（只做研究，不下单）")
    parser.add_argument("--clean", default="data/clean.db")
    parser.add_argument("--cache", default=None, help="宽表缓存目录（加速重复回测）")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="内置策略")
    run = sub.add_parser("run", help="回测")
    run.add_argument("--strategy", action="append", help="策略名，可重复；不给且带 --all 时跑全部")
    run.add_argument("--all", action="store_true")
    run.add_argument("--start", default="2015-01-01")
    run.add_argument("--end", default="2099-12-31")
    run.add_argument("--dev-end", default="2022-12-31", help="研发段结束日，之后是留出段（样本外）")
    run.add_argument("--capital", type=float, default=1_000_000.0)
    run.add_argument("--commission", type=float, default=0.00025, help="佣金费率，默认万 2.5")
    run.add_argument("--min-commission", type=float, default=5.0)
    run.add_argument("--slippage", type=float, default=CostModel.slippage_rate, help="单边滑点（成交额比例），默认 0.001")
    run.add_argument("--slippage-ticks", type=float, default=CostModel.slippage_ticks, help="单边滑点至少几分钱，默认 1；与上面取较大")
    run.add_argument("--delist-recovery", type=float, default=1.0, help="退市时按最后收盘价的几成收回，压力测试用")
    run.add_argument("--top-n", type=int, default=None, help="覆盖策略的选股数")
    run.add_argument("--out", default="data/strategy")
    table = sub.add_parser("compare", help="把已有回测结果汇总成对比表 compare.md（分开并行跑之后用）")
    table.add_argument("--out", default="data/strategy")
    picks = sub.add_parser("picks", help="最新交易日收盘后的选股清单")
    picks.add_argument("--strategy", required=True)
    picks.add_argument("--date", default=None)
    picks.add_argument("--held", default="", help="手里已有的股票代码，逗号分隔；会标出继续持有的和该卖的")
    screen = sub.add_parser("exclude", help="基本面排除条件加到反转策略上有没有用（只用研发段，规则见 strategy/exclusion.py）")
    screen.add_argument("--out", default="data/strategy")
    guard = sub.add_parser("drawdown", help="仓位规则能不能降回撤（只用研发段，规则见 strategy/drawdown.py）")
    guard.add_argument("--out", default="data/strategy")
    args = parser.parse_args(argv)

    if args.command == "list":
        for spec in library.STRATEGIES.values():
            print("{:<20} {}".format(spec.name, spec.label))
            print("    " + spec.description)
            print("    " + spec.describe())
        return 0

    if args.command in ("exclude", "drawdown"):
        from q_platform.strategy import drawdown, exclusion

        module, stem = (exclusion, "exclusion") if args.command == "exclude" else (drawdown, "drawdown")
        result = module.study(args.clean)
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / (stem + ".json")).write_text(json.dumps(_jsonable(result), ensure_ascii=False, indent=2), encoding="utf-8")
        text = module.report(result)
        (Path(args.out) / (stem + ".md")).write_text(text, encoding="utf-8")
        print(text)
        return 0

    if args.command == "compare":
        files = [Path(args.out) / name / "summary.json" for name in library.names()]
        text = compare_saved([json.loads(f.read_text(encoding="utf-8")) for f in files if f.exists()])
        (Path(args.out) / "compare.md").write_text("# 策略对比\n\n" + text, encoding="utf-8")
        print(text)
        return 0

    with PoolData(args.clean, cache_dir=args.cache) as data:
        if args.command == "picks":
            spec = library.get(args.strategy)
            frame = latest_picks(data, spec, args.date, [s.strip() for s in args.held.split(",") if s.strip()])
            print("{} 收盘后 {}：股池 {} 只，选出 {} 只（下一个交易日开盘买入的候选）".format(
                frame.attrs["day"], spec.label, frame.attrs["pool"], len(frame)))
            print(frame.to_string(index=False, float_format=lambda x: "{:.4f}".format(x)))
            if frame.attrs["sell"]:
                print("该卖出：" + "、".join(frame.attrs["sell"]))
            return 0
        chosen = library.names() if args.all else (args.strategy or [])
        if not chosen:
            parser.error("给出 --strategy 或 --all")
        cost = CostModel(commission_rate=args.commission, min_commission=args.min_commission, slippage_rate=args.slippage,
                         slippage_ticks=args.slippage_ticks)
        outcomes = []
        for name in chosen:
            spec = library.get(name)
            if args.top_n:
                spec = replace(spec, top_n=args.top_n)
            t0 = time.time()
            outcome = run_strategy(data, spec, start=args.start, end=args.end, capital=args.capital, cost=cost,
                                   dev_end=args.dev_end, delist_recovery=args.delist_recovery)
            paths = save(outcome, Path(args.out) / name)
            full = outcome.summary.get("全区间", {})
            print("{}：{}，全区间年化 {:+.1%}、夏普 {:.2f}、最大回撤 {:.1%}，用时 {:.0f}s → {}".format(
                name, outcome.verdict, full.get("annual_return", float("nan")), full.get("sharpe", float("nan")),
                full.get("max_drawdown", float("nan")), time.time() - t0, paths["report"]), flush=True)
            outcomes.append(outcome)
        if len(outcomes) > 1:
            table = compare(outcomes)
            (Path(args.out) / "compare.md").write_text("# 策略对比\n\n" + table, encoding="utf-8")
            print(table)
    return 0


if __name__ == "__main__":
    sys.exit(main())
