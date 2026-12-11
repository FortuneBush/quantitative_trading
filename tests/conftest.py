"""测试公共夹具。所有测试都使用模拟数据源和固定时钟，不访问网络。"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_monitor.config import Settings  # noqa: E402
from quant_monitor.container import Container  # noqa: E402
from quant_monitor.domain.symbols import SHANGHAI_TZ  # noqa: E402


class FakeClock:
    """可以拨动的时钟。默认停在 2026-06-11（周四）18:00，已收盘。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, year: int, month: int, day: int, hour: int = 18, minute: int = 0) -> None:
        self.now = datetime(year, month, day, hour, minute, tzinfo=SHANGHAI_TZ)


def make_clock() -> FakeClock:
    return FakeClock(datetime(2026, 6, 11, 18, 0, tzinfo=SHANGHAI_TZ))


def make_settings(directory: Path, **overrides) -> Settings:
    values = dict(data_provider="mock", database_path=str(directory / "test.db"), auto_sync=False)
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def clock() -> FakeClock:
    return make_clock()


@pytest.fixture
def container(tmp_path, clock):
    """空库的应用容器（未采集）。"""

    instance = Container(make_settings(tmp_path), clock=clock)
    yield instance
    instance.close()


@pytest.fixture(scope="module")
def synced(tmp_path_factory):
    """已经完成一次采集的容器；模块内共享，测试只读使用。"""

    instance = Container(make_settings(tmp_path_factory.mktemp("synced")), clock=make_clock())
    state = instance.sync.run()
    assert state["status"] == "ok", state
    yield instance
    instance.close()
