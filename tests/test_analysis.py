from datetime import datetime

import pytest

from quant_monitor.analysis import indicators as ind
from quant_monitor.analysis import news_rules, scoring
from quant_monitor.domain import NewsItem
from quant_monitor.domain.symbols import SHANGHAI_TZ


def test_moving_averages():
    values = [1, 2, 3, 4, 5, 6]
    assert ind.sma(values, 3) == pytest.approx(5.0)
    assert ind.sma(values, 10) is None
    assert ind.sma_series(values, 3) == [None, None, 2.0, 3.0, 4.0, 5.0]
    assert len(ind.ema_series(values, 3)) == len(values)


def test_returns_rsi_and_drawdown():
    rising = [100 + i for i in range(40)]
    falling = rising[::-1]
    assert ind.pct_return(rising, 5) == pytest.approx((139 / 134 - 1) * 100)
    assert ind.pct_return(rising, 100) is None
    assert ind.rsi(rising) == pytest.approx(100.0)
    assert ind.rsi(falling) == pytest.approx(0.0)
    assert ind.rsi([1, 2, 3]) is None
    assert ind.max_drawdown(rising) == pytest.approx(0.0)
    assert ind.max_drawdown([100, 120, 90, 110]) == pytest.approx(-25.0)
    assert ind.clamp(5, 0, 1) == 1 and ind.clamp(-5, 0, 1) == 0


def _bars(closes, volume=1_000_000.0):
    return [{"day": "2026-01-01", "close": c, "open": c, "high": c * 1.01, "low": c * 0.99,
             "volume": volume, "pct_change": None if i == 0 else (c / closes[i - 1] - 1) * 100}
            for i, c in enumerate(closes)]


def test_market_outlook_follows_trend():
    up = _bars([100 * 1.004 ** i for i in range(120)])
    down = _bars([100 * 0.996 ** i for i in range(120)])
    bullish, bearish = scoring.market_outlook(up), scoring.market_outlook(down)
    assert bullish["direction"] == scoring.BULLISH and bullish["score"] > 15
    assert bearish["direction"] == scoring.BEARISH and bearish["score"] < -15
    assert -100 <= bearish["score"] <= bullish["score"] <= 100
    assert {f["key"] for f in bullish["factors"]} >= {"trend", "momentum"}
    assert all(-2 <= f["score"] <= 2 for f in bullish["factors"])
    assert scoring.market_outlook(up[:10]) is None  # 数据不足时不强行给结论


def test_stock_outlook_needs_enough_history():
    assert scoring.stock_outlook(_bars([10.0] * 10)) is None
    result = scoring.stock_outlook(_bars([10 * 1.005 ** i for i in range(90)]), market_score=30.0)
    assert result["direction"] == scoring.BULLISH
    assert "levels" in result and "risks" in result


@pytest.mark.parametrize("direction, actual, band, expected", [
    ("bullish", 0.3, 0.5, "hit"),
    ("bullish", -0.1, 0.5, "miss"),
    ("bearish", -0.8, 0.5, "hit"),
    ("bearish", 0.0, 0.5, "miss"),
    ("neutral", 0.4, 0.5, "hit"),
    ("neutral", -0.6, 0.5, "miss"),
])
def test_judge(direction, actual, band, expected):
    assert scoring.judge(direction, actual, band) == expected


def test_market_sentiment_range_and_missing_inputs():
    assert scoring.market_sentiment(None, None) is None
    hot = scoring.market_sentiment({"up_ratio": 0.9, "median_pct": 2.5},
                                   {"up_count": 120, "down_count": 1, "seal_rate": 0.9, "max_boards": 8,
                                    "prev_performance": {"avg_pct": 5.0}})
    cold = scoring.market_sentiment({"up_ratio": 0.08, "median_pct": -3.0},
                                    {"up_count": 3, "down_count": 90, "seal_rate": 0.3, "max_boards": 1,
                                     "prev_performance": {"avg_pct": -6.0}})
    assert hot["score"] > 85 and hot["label"] == "亢奋"
    assert cold["score"] < 15 and cold["label"] == "冰点"
    only_breadth = scoring.market_sentiment({"up_ratio": 0.5, "median_pct": 0.0}, None)
    assert only_breadth["score"] == pytest.approx(50.0)


def test_key_levels_split_support_and_resistance():
    levels = scoring.key_levels(_bars([100 + (i % 7) for i in range(80)]))
    assert levels["levels"]
    for level in levels["levels"]:
        assert level["role"] in ("support", "resistance")
        assert (level["role"] == "support") == (level["distance_pct"] < 0)


def test_news_rules_classify_sentiment_and_links():
    linker = news_rules.SymbolLinker({"贵州茅台": "600519.SH", "宁德时代": "300750.SZ", "平安": "000001.SZ"})
    item = NewsItem(source="测试", published_at=datetime(2026, 6, 11, 10, 0, tzinfo=SHANGHAI_TZ),
                    title="", content="【贵州茅台：净利润同比增长20% 拟回购股份】公司公告称……代码 300750 也被提及")
    record = news_rules.enrich(item, linker)
    assert record["title"] == "贵州茅台：净利润同比增长20% 拟回购股份"
    assert record["symbols"] == ["600519.SH", "300750.SZ"]
    assert record["sentiment"] > 0
    assert record["published_at"].endswith("+08:00")
    assert "平安" not in "".join(record["symbols"])  # 过短的简称不参与匹配
    bad = news_rules.sentiment_of("公司被立案调查，股价跌停，业绩预亏")
    assert bad < 0


def test_news_dedupe_helpers():
    a = "何立峰在全国金融系统工作会议上强调：健全用好资本市场稳市机制 促进资本市场平稳运行"
    b = "何立峰：健全用好资本市场稳市机制 促进资本市场平稳运行"
    assert news_rules.similar_titles(a, b)
    assert not news_rules.similar_titles(a, "印度10月CPI同比升至6.09%")
    assert news_rules.digest_of("央行：下调存款准备金率", "") == news_rules.digest_of("央行: 下调存款准备金率 ", "x")
