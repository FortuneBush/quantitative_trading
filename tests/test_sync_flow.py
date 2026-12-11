"""采集 → 复盘 → 展望 → 次日验证 的端到端流程（模拟数据源 + 固定时钟）。"""

from datetime import date

from quant_monitor.domain import LimitKind
from quant_monitor.providers import ProviderError

DAY1 = date(2026, 6, 11)
DAY2 = date(2026, 6, 12)


def test_full_sync_builds_review_and_outlook(synced):
    state = synced.sync.state()
    assert [step["status"] for step in state["steps"]] == ["ok"] * 9
    assert state["trade_day"] == DAY1.isoformat()
    assert not synced.sync.needs_sync()

    review = synced.review.get(DAY1)
    assert review["coverage"] == {"indices": True, "snapshot": True, "limit_pool": True, "sectors": True}
    breadth = review["breadth"]
    assert breadth["up"] + breadth["down"] + breadth["flat"] == breadth["total"] == 320
    assert sum(bucket["count"] for bucket in breadth["distribution"]) == breadth["total"]
    assert 0 <= review["sentiment"]["score"] <= 100
    assert review["limit"]["source"] == "provider"
    assert review["limit"]["up_count"] == sum(len(level["stocks"]) for level in review["limit"]["ladder"])
    assert len(review["watchlist"]) == 8
    assert review["summary"]["headline"] and review["summary"]["paragraphs"]
    assert len(review["indices"]) == len(synced.settings.indices)
    assert all(item["close"] > 0 for item in review["indices"])

    outlook = synced.forecast.document()
    assert outlook["made_on"] == DAY1.isoformat() and outlook["target_day"] == DAY2.isoformat()
    assert outlook["market"]["direction"] in ("bullish", "neutral", "bearish")
    assert -100 <= outlook["market"]["score"] <= 100
    assert outlook["market"]["outcome"] == "pending"
    assert len(outlook["stocks"]) == 8 and len(outlook["indices"]) == len(synced.settings.indices) - 1


def test_second_sync_is_idempotent(synced):
    before = (synced.market.snapshot_count(DAY1), len(synced.forecasts.made_on(DAY1)), synced.news_store.count())
    state = synced.sync.run()
    assert state["status"] == "ok"
    assert {step["key"]: step["status"] for step in state["steps"]}["snapshot"] == "skipped"
    after = (synced.market.snapshot_count(DAY1), len(synced.forecasts.made_on(DAY1)), synced.news_store.count())
    assert after == before


def test_next_day_sync_verifies_previous_forecasts(container, clock):
    assert container.sync.run()["status"] == "ok"
    pending = container.forecasts.made_on(DAY1)
    assert pending and all(item["outcome"] == "pending" for item in pending)

    clock.set(2026, 6, 12)
    assert container.sync.run()["status"] == "ok"
    judged = container.forecasts.made_on(DAY1)
    assert all(item["outcome"] in ("hit", "miss") for item in judged)
    assert all(item["actual_pct"] is not None for item in judged)
    # 命中规则与入库的实际涨跌幅一致
    for item in judged:
        if item["direction"] == "bullish":
            assert (item["outcome"] == "hit") == (item["actual_pct"] > 0)
        elif item["direction"] == "bearish":
            assert (item["outcome"] == "hit") == (item["actual_pct"] < 0)
    record = container.forecast.track_record()
    assert sum(group["total"] for group in record["stats"].values()) == len(judged)
    assert container.review.get(DAY2)["trend"][-1]["day"] == DAY2.isoformat()
    assert container.review.get(DAY2)["navigation"]["previous"] == DAY1.isoformat()


def test_intraday_sync_does_not_store_unfinished_day(container, clock):
    clock.set(2026, 6, 11, 10, 30)  # 盘中：只能复盘上一个交易日，且不能拿盘中快照冒充收盘数据
    state = container.sync.run()
    assert state["trade_day"] == "2026-06-10"
    assert container.market.snapshot_count(DAY1) == 0
    assert container.market.snapshot_count(date(2026, 6, 10)) == 0
    review = container.review.get(date(2026, 6, 10))
    assert review["coverage"]["indices"] and not review["coverage"]["snapshot"]
    assert review["breadth"] is None  # 缺失就是缺失，不用 0 填充


def test_limit_pool_falls_back_to_snapshot_then_upgrades(container, monkeypatch):
    provider = container.provider
    original = provider.limit_pool

    def broken(day, kind):
        raise ProviderError("涨停池接口不可用")

    monkeypatch.setattr(provider, "limit_pool", broken)
    state = container.sync.run()
    step = {s["key"]: s for s in state["steps"]}["limit_pool"]
    assert step["status"] == "ok" and "推算" in step["detail"]
    assert container.market.get_meta("limit_pool_source:2026-06-11") == "derived"
    review = container.review.get(DAY1)
    assert review["limit"]["source"] == "derived"
    derived_up = {row["symbol"] for row in container.market.limit_pool(DAY1, LimitKind.UP.value)}
    for row in container.market.snapshot_rows(DAY1):
        if row["symbol"] in derived_up:
            assert row["pct_change"] > 4.5

    monkeypatch.setattr(provider, "limit_pool", original)  # 接口恢复后，下一次采集自动换成正式数据
    container.sync.run()
    assert container.market.get_meta("limit_pool_source:2026-06-11") == "provider"
    assert container.review.get(DAY1)["limit"]["source"] == "provider"


def test_one_failing_step_does_not_block_the_rest(container, monkeypatch):
    def broken(day, kind):
        raise ProviderError("板块接口不可用")

    monkeypatch.setattr(container.provider, "sectors", broken)
    state = container.sync.run()
    steps = {s["key"]: s["status"] for s in state["steps"]}
    assert state["status"] == "partial"
    assert steps["sectors"] == "failed" and steps["review"] == "ok" and steps["forecast"] == "ok"
    review = container.review.get(DAY1)
    assert review["coverage"]["sectors"] is False and review["sectors"]["industry"] is None
    assert container.sync_runs.recent(1)[0]["status"] == "partial"
