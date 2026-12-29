"""界面接口测试：临时目录里的小数据，本机回环上的真实 HTTP 服务。"""

import json
import os
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from q_platform.web.api import Api
from q_platform.web.server import make_handler


@pytest.fixture
def site(tmp_path):
    for d in ("live", "paper", "strategy/reversal_w", "logs"):
        (tmp_path / d).mkdir(parents=True)
    write = lambda p, v: (tmp_path / p).write_text(json.dumps(v, ensure_ascii=False), encoding="utf-8")  # noqa: E731
    write("live/live.json", {"at": "2026-12-22 14:00:00", "news": [{"title": "甲", "key": True}, {"title": "乙", "key": False}], "status": {"快讯": "正常"},
                             "watch": [{"symbol": "600001", "price": 11.0, "pct": 0.1}]})
    write("paper/a.json", {"name": "a", "cash": 100.0, "positions": [{"symbol": "600001", "shares": 100, "value": 1000.0}, {"symbol": "600002", "shares": 100, "value": 500.0}]})
    write("strategy/reversal_w/summary.json", {"strategy": "reversal_w", "label": "x", "summary": {}})
    (tmp_path / "strategy/reversal_w/nav.csv").write_text(
        "date,strategy,股池等权,exposure,positions,cash\n2024-12-30,1.0,1.0,0,0,1\n2024-12-31,1.2,1.1,1,3,0\n2025-01-02,0.9,1.21,1,3,0\n", encoding="utf-8")
    (tmp_path / "strategy/reversal_w/report.md").write_text("# x\n- 不是提示\n## 提示\n\n- 一条\n", encoding="utf-8")
    (tmp_path / "logs/daily-2026-12-21.log").write_text(
        "[2026-12-22 12:00:00] ▶ fast\n[2026-12-22 12:08:00] ◀ fast 退出码 0，用时 489s\n[2026-12-22 12:08:00] ▶ snapshot\n[2026-12-22 12:09:00] ◀ snapshot 退出码 2，用时 60s\n"
        "[2026-12-22 12:09:00] ▶ market\nx INFO incremental pass 1: 4 dataset jobs outstanding\nx INFO 1 daily_bars ok rows=1 a\n", encoding="utf-8")
    conn = sqlite3.connect(tmp_path / "market.db")
    conn.execute("CREATE TABLE instruments (symbol TEXT, name TEXT, asset_type TEXT, source TEXT)")
    conn.executemany("INSERT INTO instruments VALUES (?,?,'stock',?)", [("600001", "甲 公司", None), ("000001", "平安银行", None), ("600003", "已退市", "baostock_delisted")])
    conn.commit()
    conn.close()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]

    def call(path, body=None, **headers):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(base + path, data=data, headers=dict({"Content-Type": "application/json"} if data else {}, **headers))
        try:
            with urllib.request.urlopen(request) as r:
                raw = r.read()
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw.decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    yield call, base, tmp_path
    server.shutdown()


def test_live_and_paper_use_realtime_quotes(site):
    call, _, _ = site
    live = call("/api/live")[1]
    assert live["available"] and [n["title"] for n in live["headlines"]] == ["甲"] and "news" not in live
    a = call("/api/paper")[1][0]
    assert a["live"] == {"nav": 100 + 1100 + 500, "quoted": 1}                 # 有实时价的用实时价，没有的用昨收


def test_pulse_accepts_known_ranges_and_missing_tables(site):
    call, _, root = site
    conn = sqlite3.connect(root / "sentiment.db")
    conn.execute("CREATE TABLE pulse (taken_at TEXT PRIMARY KEY, up_ratio REAL)")     # 旧库还没有补算表
    conn.execute("INSERT INTO pulse VALUES ('2026-12-22 10:00:10', 0.4)")
    conn.commit()
    conn.close()
    assert call("/api/pulse")[1] == call("/api/pulse?days=5")[1] == [{"taken_at": "2026-12-22 10:00:10", "up_ratio": 0.4, "minute": 30, "filled": False}]
    assert call("/api/pulse?days=x")[0] == 400


def test_strategy_detail(site):
    call, _, tmp = site
    s = call("/api/strategies/reversal_w")[1]
    assert s["drawdown"] == [0.0, 0.0, -0.25] and s["notes"] == ["一条"] and s["risk"] is None
    for stamp, (base, shown) in enumerate((("other_w", False), ("reversal_w", True))):   # 回撤控制的对比只挂在它的底子策略上
        (tmp / "strategy/drawdown.json").write_text(json.dumps({"base": {"name": base}, "decision": "x"}), encoding="utf-8")
        os.utime(tmp / "strategy/drawdown.json", (1_700_000_000 + stamp, 1_700_000_000 + stamp))   # 缓存按修改时间判断，连写两次可能落在同一个时间刻度
        assert (call("/api/strategies/reversal_w")[1]["risk"] is not None) == shown
    assert [y["year"] for y in s["yearly"]] == ["2024", "2025"] and s["yearly"][1]["策略"] == -0.25 and s["yearly"][1]["股池等权"] == pytest.approx(0.1)
    assert call("/api/strategies/nope")[0] == 404


def test_system_reports_steps_and_progress(site):
    call, _, _ = site
    u = call("/api/system")[1]["update"]
    assert u["target"] == "2026-12-21" and u["running"] and [s["state"] for s in u["steps"]] == ["ok", "partial", "running"]
    assert u["steps"][-1]["progress"] == 0.25


def test_system_shows_only_the_latest_run_of_a_day_and_marks_a_refusal(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "daily-2026-12-28.log").write_text(
        "== 每日更新 目标日 2026-12-28（周度步骤: 0）\n[2026-12-29 10:03:45] ▶ fast\nx WARNING 黑名单用户\n"            # 第一遍被中断，没有结束标记
        "== 每日更新 目标日 2026-12-28（周度步骤: 0）\n[2026-12-29 10:37:17] ▶ fast\n[2026-12-29 10:40:38] ◀ fast 退出码 4，用时 201s\n", encoding="utf-8")
    u = Api(tmp_path).system()["update"]
    assert [(s["name"], s["state"], s["at"]) for s in u["steps"]] == [("fast", "denied", "2026-12-29 10:37:17")] and not u["running"]


def test_missing_results_are_null_not_errors(tmp_path):
    api = Api(tmp_path)
    assert api.live() == {"available": False, "down": []} and api.mood() is None and api.factors() is None and api.paper() == [] and api.strategies() == [] and api.pulse() == []
    assert api.system()["update"] is None


def test_watchlist_round_trip_and_guards(site):
    call, base, root = site
    assert call("/api/search?q=%E5%B9%B3%E5%AE%89")[1] == [{"symbol": "000001", "name": "平安银行"}]
    assert call("/api/watchlist", {"action": "add", "symbol": "000001"})[1] == [{"symbol": "000001", "name": "平安银行"}]
    assert call("/api/watchlist", {"action": "add", "symbol": "999999"})[0] == 404 and call("/api/watchlist", {"action": "add", "symbol": "../x"})[0] == 400
    assert call("/api/watchlist", {"action": "add", "symbol": "600001"}, Origin="http://evil.example")[0] == 403
    assert call("/api/watchlist", {"action": "remove", "symbol": "000001"}, Origin=base)[1] == []


def test_auto_update_switch_round_trip_and_guards(site):
    call, base, root = site
    assert call("/api/auto")[1] == {"enabled": True, "minutes": 30, "alive": False, "state": "down", "message": "自动更新进程没有在运行", "have": None, "history": [],
                                    "target": None, "checked": None, "next": None, "started": None}
    saved = call("/api/auto", {"enabled": False, "minutes": 60}, Origin=base)[1]
    assert (saved["enabled"], saved["minutes"]) == (False, 60) and json.loads((root / "auto" / "config.json").read_text(encoding="utf-8")) == {"enabled": False, "minutes": 60}
    for bad in ({"enabled": True, "minutes": 1}, {"enabled": "true", "minutes": 30}, {"minutes": 30}, {"enabled": True, "minutes": "30"}, [True, 30]):
        assert call("/api/auto", bad)[0] == 400
    assert call("/api/auto", {"enabled": True, "minutes": 15}, Origin="http://evil.example")[0] == 403
    assert call("/api/auto", {"enabled": True, "minutes": 15}, Host="evil.example")[0] == 403
    assert call("/api/auto")[1]["minutes"] == 60                                       # 被拒绝的都没有写进去
    (root / "logs" / "status-2026-12-21.json").write_text(json.dumps({"complete": True}), encoding="utf-8")
    assert call("/api/auto")[1]["have"] == "2026-12-21"


def test_host_check_and_static_files(site):
    call, _, _ = site
    assert call("/api/live", Host="evil.example")[0] == 403
    status, page = call("/")
    assert status == 200 and "<script" in page
    for path in ("/../api.py", "/%2e%2e/server.py", "/js/../../api.py", "/none.js"):
        assert call(path)[0] == 404
