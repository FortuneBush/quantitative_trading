"""Data acquisition and persistence helpers.

The rate limiter is lightweight and imported eagerly. Optional dependencies
such as pandas and AkShare are loaded only when their classes are requested.
"""

from .base_fetcher import BaseFetcher, RateLimiter

__all__ = [
    "BaseFetcher", "RateLimiter", "AkShareFetcher", "TushareFetcher",
    "InitializationResult", "MarketInitializer", "initialize_market",
    "SQLiteStorage", "Storage",
    "apply_hfq", "apply_qfq",
]


def __getattr__(name: str):
    if name == "AkShareFetcher":
        from .akshare_fetcher import AkShareFetcher
        return AkShareFetcher
    if name == "TushareFetcher":
        from .tushare_fetcher import TushareFetcher
        return TushareFetcher
    if name in {"InitializationResult", "MarketInitializer", "initialize_market"}:
        from .initializer import InitializationResult, MarketInitializer, initialize_market
        return {
            "InitializationResult": InitializationResult,
            "MarketInitializer": MarketInitializer,
            "initialize_market": initialize_market,
        }[name]
    if name in {"SQLiteStorage", "Storage"}:
        from .storage import SQLiteStorage, Storage
        return {"SQLiteStorage": SQLiteStorage, "Storage": Storage}[name]
    if name in {"apply_hfq", "apply_qfq"}:
        from .adjustment import apply_hfq, apply_qfq
        return {"apply_hfq": apply_hfq, "apply_qfq": apply_qfq}[name]
    raise AttributeError(name)

