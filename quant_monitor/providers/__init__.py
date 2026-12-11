"""数据源适配器。新增数据源必须在 ``build_provider`` 里显式注册。"""

from quant_monitor.config import Settings
from quant_monitor.domain.symbols import now_market
from quant_monitor.providers.base import DataProvider, ProviderError, brief_error


def build_provider(settings: Settings, clock=now_market) -> DataProvider:
    if settings.data_provider == "mock":
        from quant_monitor.providers.mock import MockProvider

        return MockProvider(seed=settings.mock_seed, clock=clock)
    if settings.data_provider == "akshare":
        from quant_monitor.providers.akshare_provider import AkShareProvider

        return AkShareProvider()
    raise ValueError("未知数据源: {}".format(settings.data_provider))


__all__ = ["DataProvider", "ProviderError", "brief_error", "build_provider"]
