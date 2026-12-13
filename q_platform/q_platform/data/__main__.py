"""Command line entry point: ``python -m q_platform.data``."""

from __future__ import annotations

import argparse
import json
import os

from .base_fetcher import RateLimiter


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialize A-share market data into SQLite")
    parser.add_argument("--db", default="data/market.db")
    parser.add_argument("--source", choices=("akshare", "tushare"), default="akshare")
    parser.add_argument("--start-date", default="2000-01-01")
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--rpm", type=float, default=50)
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="concurrent stock fetch workers; SQLite writes remain serial (default: 4)",
    )
    parser.add_argument("--no-etf", action="store_true")
    parser.add_argument("--no-factors", action="store_true")
    parser.add_argument("--no-valuation", action="store_true")
    parser.add_argument("--no-financial", action="store_true")
    parser.add_argument("--daily-only", action="store_true", help="only update daily OHLCV and calendar")
    parser.add_argument("--bars-and-factors", action="store_true", help="update daily OHLCV and adjustment factors only")
    parser.add_argument("--no-resume", action="store_true")
    parser.add_argument("--refresh-instruments", action="store_true", help="refresh stock/ETF lists from source")
    parser.add_argument("--token", default=os.getenv("TUSHARE_TOKEN", ""))
    args = parser.parse_args()

    # Delay optional pandas/AkShare/Tushare imports until after ``--help`` has
    # been handled, so the command remains discoverable in a fresh checkout.
    from .akshare_fetcher import AkShareFetcher
    from .initializer import initialize_market
    from .tushare_fetcher import TushareFetcher

    limiter = RateLimiter(rpm=args.rpm, capacity=1)
    if args.source == "tushare":
        fetcher = TushareFetcher(args.token, rate_limiter=limiter)
    else:
        fetcher = AkShareFetcher(rate_limiter=limiter)

    result = initialize_market(
        fetcher,
        db_path=args.db,
        start_date=args.start_date,
        end_date=args.end_date,
        include_etf=not args.no_etf,
        include_factors=not (args.no_factors or args.daily_only),
        include_valuation=not (args.no_valuation or args.daily_only or args.bars_and_factors),
        include_financial=not (args.no_financial or args.daily_only or args.bars_and_factors),
        resume=not args.no_resume,
        use_cached_instruments=not args.refresh_instruments,
        workers=args.workers,
    )
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    return 0 if not result.failures else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
