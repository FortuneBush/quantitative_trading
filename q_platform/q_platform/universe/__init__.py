"""股池：某一天、某个策略下允许参与打分、排序和买卖的股票集合（只用当天收盘时已知的信息）。"""

from q_platform.universe.pool import (
    BASES,
    Pool,
    PoolData,
    PoolSpec,
    UncoveredDates,
    build_pool,
    csi1000_proxy,
    rebalance_dates,
    survivorship,
)

__all__ = ["BASES", "Pool", "PoolData", "PoolSpec", "UncoveredDates", "build_pool", "csi1000_proxy",
           "rebalance_dates", "survivorship"]
