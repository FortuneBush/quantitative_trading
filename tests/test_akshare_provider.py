"""AKShare 适配器测试：注入一个假的 akshare 模块，全程不访问网络。"""

from datetime import date

import pandas as pd
import pytest

from quant_monitor.config import IndexSpec
from quant_monitor.domain import LimitKind
from quant_monitor.providers import ProviderError
from quant_monitor.providers.akshare_provider import AkShareProvider

DAY = date(2026, 6, 11)


class FakeAk:
    """只实现测试用到的接口；``fail`` 里的接口名会抛异常，用来测试降级。"""

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    def _hit(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise ConnectionError(name + " down")

    def _spot(self, count, volume_unit):
        rows = []
        for i in range(count):
            code = "{:06d}".format(600000 + i)
            rows.append({"代码": code, "名称": "股票{}".format(i), "最新价": 10.0 + i * 0.01, "涨跌幅": 1.0,
                         "昨收": 9.9, "今开": 9.95, "最高": 10.5 + i * 0.01, "最低": 9.9,
                         "成交量": 1000.0 * volume_unit, "成交额": 1_000_000.0, "换手率": 1.2})
        rows.append({"代码": "688999", "名称": "停牌股", "最新价": 0.0, "涨跌幅": 0.0, "昨收": 5.0,
                     "今开": 0.0, "最高": 0.0, "最低": 0.0, "成交量": 0.0, "成交额": 0.0, "换手率": 0.0})
        return pd.DataFrame(rows)

    def stock_zh_a_spot(self):
        self._hit("stock_zh_a_spot")
        frame = self._spot(1200, 100)   # 新浪：成交量单位是股
        frame["代码"] = "sh" + frame["代码"]
        return frame

    def stock_zh_a_spot_em(self):
        self._hit("stock_zh_a_spot_em")
        return self._spot(1200, 1)     # 东方财富：成交量单位是手

    def stock_zh_index_spot_sina(self):
        self._hit("stock_zh_index_spot_sina")
        return pd.DataFrame([{"代码": "sh000001", "名称": "上证指数", "最新价": 3500.0, "涨跌幅": 0.5,
                              "昨收": 3482.59, "今开": 3490.0, "最高": 3510.0, "最低": 3480.0,
                              "成交量": 4.0e8, "成交额": 5.0e11}])

    def stock_zh_index_spot_em(self, symbol="沪深重要指数"):
        self._hit("stock_zh_index_spot_em")
        return pd.DataFrame([{"代码": "000001", "名称": "上证指数", "最新价": 3501.0, "涨跌幅": 0.53,
                              "昨收": 3482.59, "今开": 3490.0, "最高": 3510.0, "最低": 3480.0,
                              "成交量": 4.0e8, "成交额": 5.0e11}])

    def stock_zt_pool_em(self, date):
        self._hit("stock_zt_pool_em")
        return pd.DataFrame([{"代码": "000002", "名称": "万  科Ａ", "涨跌幅": 10.0, "最新价": 11.0, "成交额": 2.0e8,
                              "流通市值": 1.0e10, "换手率": 3.1, "封板资金": 5.0e7, "首次封板时间": "093000",
                              "最后封板时间": "141500", "炸板次数": 1, "涨停统计": "3/3", "连板数": 3,
                              "所属行业": "房地产"}])

    def stock_zh_a_daily(self, symbol, start_date, end_date, adjust):
        self._hit("stock_zh_a_daily")
        assert symbol == "sh600519" and adjust == "qfq"
        return pd.DataFrame([
            {"date": "2026-06-09", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1.0e6, "amount": 1.0e8, "turnover": 0.01},
            {"date": "2026-06-10", "open": 101.0, "high": 104.0, "low": 100.0, "close": 103.02, "volume": 1.2e6, "amount": 1.2e8, "turnover": 0.012},
        ])

    def stock_info_global_cls(self, symbol="全部"):
        self._hit("stock_info_global_cls")
        return pd.DataFrame([{"标题": "央行宣布降准", "内容": "【央行宣布降准】释放长期资金约1万亿元。",
                              "发布日期": date(2026, 6, 11), "发布时间": "10:05:00"}])


def provider(fake):
    return AkShareProvider(module=fake, timeout=5, snapshot_timeout=5, pause=0)


def test_snapshot_normalizes_units_and_skips_suspended():
    snapshot = provider(FakeAk()).market_snapshot(DAY)
    assert snapshot.source == "sina" and len(snapshot.bars) == 1200 and snapshot.suspended == 1
    bar = snapshot.bars[0]
    assert bar.symbol == "600000.SH" and bar.day == DAY
    assert bar.volume == pytest.approx(100_000.0)       # 股
    assert all(item.symbol != "688999.SH" for item in snapshot.bars)  # 停牌不生成 K 线


def test_snapshot_falls_back_and_converts_lots_to_shares():
    fake = FakeAk(fail={"stock_zh_a_spot"})
    source = provider(fake)
    snapshot = source.market_snapshot(DAY)
    assert snapshot.source == "eastmoney"
    assert snapshot.bars[0].volume == pytest.approx(100_000.0)  # 1000 手 = 100000 股
    fake.calls.clear()
    source.market_snapshot(DAY)
    assert fake.calls == ["stock_zh_a_spot_em"]  # 失败的来源进入冷却，不再每次都先撞一遍


def test_all_sources_failing_raises_provider_error():
    fake = FakeAk(fail={"stock_zh_a_spot", "stock_zh_a_spot_em"})
    with pytest.raises(ProviderError):
        provider(fake).market_snapshot(DAY)


def test_incomplete_snapshot_is_rejected():
    fake = FakeAk()
    fake._spot = lambda count, unit, original=fake._spot: original(50, unit)
    with pytest.raises(ProviderError):
        provider(fake).market_snapshot(DAY)


def test_index_quotes_prefer_sina_then_eastmoney():
    spec = [IndexSpec("000001.SH", "上证指数")]
    bar = provider(FakeAk()).index_quotes(spec, DAY)[0]
    assert bar.close == 3500.0 and bar.pct_change == 0.5 and bar.name == "上证指数"
    fallback = provider(FakeAk(fail={"stock_zh_index_spot_sina"})).index_quotes(spec, DAY)[0]
    assert fallback.close == 3501.0


def test_limit_pool_mapping():
    stock = provider(FakeAk()).limit_pool(DAY, LimitKind.UP)[0]
    assert stock.symbol == "000002.SZ" and stock.name == "万科A"   # 全角字符与空格被规整
    assert stock.boards == 3 and stock.open_count == 1 and stock.first_time == "09:30:00"
    assert stock.industry == "房地产" and stock.seal_amount == 5.0e7


def test_stock_history_is_qfq_with_derived_pct_change():
    bars = provider(FakeAk()).stock_history("600519.SH", 60)
    assert [bar.day for bar in bars] == [date(2026, 6, 9), date(2026, 6, 10)]
    assert bars[-1].pre_close == 101.0 and bars[-1].pct_change == pytest.approx(2.0)
    assert bars[-1].turnover_rate == pytest.approx(1.2)  # 新浪的换手率是小数，统一成百分数


def test_flash_news_survives_partial_source_failure():
    items = provider(FakeAk()).flash_news()   # 其余来源在假模块里不存在，应被隔离而不是整体失败
    assert len(items) == 1
    item = items[0]
    assert item.source == "财联社" and item.published_at.isoformat() == "2026-06-11T10:05:00+08:00"
