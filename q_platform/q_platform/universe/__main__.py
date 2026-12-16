"""命令行：``python -m q_platform.universe show|export|survivorship``。"""

from __future__ import annotations

import argparse
import sys

import pandas as pd


def _spec(args):
    from q_platform.universe import PoolSpec

    return PoolSpec(base=args.base, rank_by=args.rank_by, window=args.window, top=args.top, ascending=args.ascending,
                    exclude_st=not args.keep_st, min_days_listed=args.min_days,
                    boards=tuple(b.strip() for b in args.boards.split(",")) if args.boards else None,
                    min_price=args.min_price)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.universe", description="按时点构建股池")
    parser.add_argument("--clean", default="data/clean.db")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("show", "查看某一天的股池"), ("export", "导出一段时间每个调仓日的股池")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--base", default="all", help="all / 000016 / 000300 / 000905 / 000852 / csi1000_proxy")
        p.add_argument("--rank-by", default=None, help="turnover / amount / float_mv / total_mv")
        p.add_argument("--window", type=int, default=20)
        p.add_argument("--top", type=int, default=None)
        p.add_argument("--ascending", action="store_true")
        p.add_argument("--keep-st", action="store_true", help="不剔除 ST")
        p.add_argument("--min-days", type=int, default=60, help="上市满多少自然日")
        p.add_argument("--boards", default="", help="SH_MAIN,SZ_MAIN,CHINEXT,STAR,BJ")
        p.add_argument("--min-price", type=float, default=None)
        if name == "show":
            p.add_argument("--date", default=None, help="默认为最新交易日")
        else:
            p.add_argument("--start", required=True)
            p.add_argument("--end", required=True)
            p.add_argument("--freq", default="W", help="D / W / M")
            p.add_argument("--out", required=True, help="输出 CSV")
    s = sub.add_parser("survivorship", help="每年年末：库里缺了多少当时在市、后来退市的股票")
    s.add_argument("--start", default="2010-01-01")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    pd.set_option("display.width", 200)

    from q_platform.universe import PoolData, UncoveredDates, build_pool, rebalance_dates, survivorship

    with PoolData(args.clean) as data:
        try:
            if args.command == "survivorship":
                dates = rebalance_dates(data.calendar, args.start, data.last_date, "M")
                dates = [d for d in dates if d[5:7] == "12"] + [data.last_date]
                print(survivorship(data, dates).to_string(index=False, formatters={"missing_share": "{:.1%}".format}))
                return 0
            spec = _spec(args)
            if args.command == "show":
                day = args.date or data.last_date
                pool = build_pool(data, spec, [day])
            else:
                dates = rebalance_dates(data.calendar, args.start, min(args.end, data.last_date), args.freq)
                pool = build_pool(data, spec, dates)
                pool.members.to_csv(args.out, index=False)
        except UncoveredDates as exc:
            print("无法构建：{}".format(exc))
            return 2
    print("股池：" + spec.describe())
    print(pool.diagnostics.to_string(index=False) if len(pool.diagnostics) <= 30 else pool.diagnostics.describe().round(0).to_string())
    for note in pool.notes:
        print("注意：" + note)
    if args.command == "show":
        print("前 20 只：" + "、".join(pool.members["symbol"].head(20)))
    else:
        print("已写入 {}（{} 行）".format(args.out, len(pool.members)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
