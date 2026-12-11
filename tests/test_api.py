import pytest
from fastapi.testclient import TestClient

from quant_monitor.api.app import create_app


@pytest.fixture(scope="module")
def client(synced):
    app = create_app(synced.settings, container=synced)
    # 不进入 lifespan：容器由 synced 夹具管理，避免模块结束前被关闭。
    app.state.container = synced
    return TestClient(app)


def test_health_and_status(client):
    assert client.get("/api/health").json()["status"] == "ok"
    status = client.get("/api/status").json()
    assert status["config"]["data_provider"] == "mock"
    assert status["market"]["latest_closed_day"] == "2026-06-11"
    assert status["data"]["review_is_current"] is True
    assert status["data"]["needs_sync"] is False


def test_review_endpoints(client):
    latest = client.get("/api/reviews/latest").json()
    assert latest["day"] == "2026-06-11"
    assert client.get("/api/reviews/2026-06-11").json()["summary"] == latest["summary"]
    assert client.get("/api/reviews").json()["days"] == ["2026-06-11"]
    missing = client.get("/api/reviews/2020-01-01")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "http_404"
    assert client.get("/api/reviews/not-a-day").status_code == 400


def test_index_bars_with_indicators(client):
    data = client.get("/api/indices/000001.SH/bars?limit=60").json()
    assert len(data["bars"]) == 60 and data["bars"][-1]["day"] == "2026-06-11"
    assert len(data["indicators"]["ma20"]) == 60
    assert client.get("/api/indices/000001.SH/bars?limit=5").status_code == 422


def test_outlook_and_track_record(client):
    outlook = client.get("/api/outlook").json()
    assert outlook["target_day"] == "2026-06-12" and outlook["is_current"] is True
    assert outlook["market"]["factors"]
    record = client.get("/api/outlook/track-record").json()
    assert len(record["recent"]) == 14


def test_news_feed_filters(client):
    feed = client.get("/api/news?limit=5").json()
    assert 0 < len(feed["items"]) <= 5
    assert all(item["published_at"].endswith("+08:00") for item in feed["items"])
    important = client.get("/api/news?scope=important").json()["items"]
    assert all(item["importance"] >= 3 for item in important)
    assert client.get("/api/news?scope=bogus").status_code == 422
    assert isinstance(client.get("/api/news/tags").json()["tags"], list)


def test_stock_search_and_detail(client):
    found = client.get("/api/stocks/search?q=银行").json()["items"]
    assert found and all("银行" in item["name"] for item in found)
    symbol = found[0]["symbol"]
    detail = client.get("/api/stocks/" + symbol).json()
    assert detail["symbol"] == symbol and len(detail["bars"]) >= 60
    assert detail["outlook"]["direction"] in ("bullish", "neutral", "bearish")
    assert client.get("/api/stocks/xyz").status_code == 400


def test_watchlist_crud(client):
    before = {item["symbol"] for item in client.get("/api/watchlist").json()["items"]}
    candidate = next(item["symbol"] for item in client.get("/api/stocks/search?q=0").json()["items"]
                     if item["symbol"] not in before)
    assert client.post("/api/watchlist", json={"symbol": candidate[:6], "note": "测试"}).status_code == 201
    items = {item["symbol"]: item for item in client.get("/api/watchlist").json()["items"]}
    assert items[candidate]["note"] == "测试" and items[candidate]["close"] is not None
    assert client.patch("/api/watchlist/" + candidate, json={"note": "改"}).status_code == 200
    assert client.delete("/api/watchlist/" + candidate).status_code == 200
    assert candidate not in {item["symbol"] for item in client.get("/api/watchlist").json()["items"]}
    assert client.delete("/api/watchlist/" + candidate).status_code == 404


def test_journal_roundtrip(client):
    assert client.get("/api/journal/2026-06-11").json()["content"] == ""
    saved = client.put("/api/journal/2026-06-11", json={"content": "今天追高了，明天减仓。"}).json()
    assert saved["content"] == "今天追高了，明天减仓。"
    assert client.get("/api/journal/2026-06-11").json()["content"] == saved["content"]
    assert "2026-06-11" in client.get("/api/reviews").json()["journal_days"]
    client.put("/api/journal/2026-06-11", json={"content": ""})


def test_cross_site_writes_are_rejected(client):
    blocked = client.post("/api/sync", headers={"origin": "http://evil.example"})
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "forbidden_origin"
    allowed = client.put("/api/journal/2026-06-11", json={"content": ""}, headers={"origin": "http://testserver"})
    assert allowed.status_code == 200


def test_dashboard_is_served_without_external_resources(client):
    page = client.get("/")
    assert page.status_code == 200 and "复盘台" in page.text
    for marker in ('src="http', 'href="http', "src='http", "href='http", 'src="//', 'href="//'):
        assert marker not in page.text  # 无 CDN，离线可用
    assert client.get("/static/js/main.js").status_code == 200
    assert client.get("/static/vendor/echarts.min.js").status_code == 200
