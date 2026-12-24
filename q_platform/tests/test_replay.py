"""星图复盘快照的测试：时点怎么认、文件怎么记、接口怎么给。不访问网络。"""

import json
import threading
import urllib.error
import urllib.request
from datetime import date
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from q_platform.sentiment import live, replay
from q_platform.web.api import Api
from q_platform.web.server import make_handler


@pytest.mark.parametrize("clock, mark", [
    ("09:25:00", None), ("09:30:03", "09:30"), ("09:37:59", "09:30"), ("09:38:00", None), ("10:02:31", "10:00"), ("10:29:59", None),
    ("11:30:00", "11:30"), ("12:15:00", "11:30"), ("12:59:59", "11:30"), ("13:00:05", None), ("13:31:00", "13:30"), ("14:45:00", None),
    ("15:00:00", "15:00"), ("15:04:11", "15:00"), ("21:00:00", "15:00")])
def test_a_quote_time_belongs_to_a_mark_only_just_after_it(clock, mark):
    assert replay.mark_of("2026-12-24 " + clock) == mark


def test_garbage_times_belong_to_no_mark():
    assert replay.mark_of("") is None and replay.mark_of("2026-12-24") is None


def test_record_keeps_the_first_snapshot_of_each_mark_and_aligns_late_symbols(tmp_path):
    assert replay.index(tmp_path) == {"days": []} and replay.load(tmp_path, "2026-12-24") is None
    assert replay.record(tmp_path, "2026-12-24", "10:00", ["600001", "000001"], [0.01, -0.02], [1.5, 0.3])
    assert not replay.record(tmp_path, "2026-12-24", "10:00", ["600001"], [0.09], [9.0])                    # 记过的不覆盖
    assert replay.record(tmp_path, "2026-12-24", "09:30", ["000001", "300001"], [0.0, 0.05], [0.1, None])   # 新出现的代码接在后面
    body = replay.load(tmp_path, "2026-12-24")
    assert body["symbols"] == ["600001", "000001", "300001"] and list(body["marks"]) == ["09:30", "10:00"]  # 时点按时间排
    assert body["marks"]["10:00"] == {"pct": [0.01, -0.02, None], "amount": [1.5, 0.3, None], "source": "live"}
    assert body["marks"]["09:30"]["pct"] == [None, 0.0, 0.05] and body["marks"]["09:30"]["amount"] == [None, 0.1, None]
    assert replay.index(tmp_path) == {"days": [{"day": "2026-12-24", "marks": ["09:30", "10:00"]}]}
    assert replay.has(tmp_path, "2026-12-24", "10:00") and not replay.has(tmp_path, "2026-12-24", "15:00")


def test_record_rejects_what_it_cannot_file(tmp_path):
    for day, mark, pct in [("2026-12-24", "10:15", [0.0]), ("../x", "10:00", [0.0]), ("2026-12-24", "10:00", [0.0, 0.1])]:
        with pytest.raises(ValueError):
            replay.record(tmp_path, day, mark, ["600001"], pct, [1.0])
    assert not list(tmp_path.iterdir())
    assert replay.load(tmp_path, "../x") is None


def test_only_the_latest_days_are_kept(tmp_path):
    for d in range(1, 6):
        replay.record(tmp_path, "2026-12-{:02d}".format(d), "15:00", ["600001"], [0.01 * d], [1.0], source="close", keep=3)
    assert [x["day"] for x in replay.index(tmp_path)["days"]] == ["2026-12-05", "2026-12-04", "2026-12-03"]
    assert sorted(p.name for p in tmp_path.glob("2026-*.json")) == ["2026-12-03.json", "2026-12-04.json", "2026-12-05.json"]
    assert replay.load(tmp_path, "2026-12-05")["marks"]["15:00"]["source"] == "close"
    replay.record(tmp_path, "2026-12-01", "15:00", ["600001"], [0.5], [1.0], keep=3)                   # 比留着的都早：记了也留不下
    assert replay.load(tmp_path, "2026-12-01") is None and len(replay.index(tmp_path)["days"]) == 3


def test_an_index_that_lost_a_mark_is_repaired_instead_of_overwriting(tmp_path):
    replay.record(tmp_path, "2026-12-24", "10:00", ["600001"], [0.01], [1.0])
    (tmp_path / "index.json").write_text("{broken", encoding="utf-8")
    assert not replay.record(tmp_path, "2026-12-24", "10:00", ["600001"], [0.09], [9.0])
    assert replay.load(tmp_path, "2026-12-24")["marks"]["10:00"]["pct"] == [0.01] and replay.has(tmp_path, "2026-12-24", "10:00")


def test_live_records_marks_and_fills_past_closes_once_per_day_data(tmp_path):
    calls = []

    class Board:
        def closes(self):
            calls.append("closes")
            return [("2026-12-22", ["600001"], [0.03], [2.0]), ("2026-12-23", ["600001", "000001"], [-0.01, 0.02], [1.0, 4.0])]

    def snap(clock, pct):
        return {"quote_time": "2026-12-24 " + clock, "day": "2026-12-24", "stocks": {"symbol": ["600001", "000001"], "pct": pct, "amount": [1.0, 2.0]}}

    lv = live.Live.__new__(live.Live)
    lv.out = tmp_path
    board = Board()
    lv._replay(board, snap("10:01:00", [0.01, 0.02]))
    lv._replay(board, snap("10:04:00", [0.05, 0.06]))               # 同一个时点的第二版：不覆盖
    lv._replay(board, snap("10:20:00", [0.07, 0.08]))               # 不在任何时点上：不记
    lv._replay(board, snap("12:10:00", [0.03, 0.04]))               # 午休：就是 11:30 的
    folder = tmp_path / "replay"
    assert calls == ["closes"]                                       # 历史收盘只补一次
    assert replay.index(folder)["days"] == [{"day": "2026-12-24", "marks": ["10:00", "11:30"]}, {"day": "2026-12-23", "marks": ["15:00"]}, {"day": "2026-12-22", "marks": ["15:00"]}]
    today = replay.load(folder, "2026-12-24")["marks"]
    assert today["10:00"]["pct"] == [0.01, 0.02] and today["11:30"]["pct"] == [0.03, 0.04]
    assert replay.load(folder, "2026-12-23")["marks"]["15:00"] == {"pct": [-0.01, 0.02], "amount": [1.0, 4.0], "source": "close"}
    lv._replay(Board(), snap("15:00:30", [0.0, 0.0]))                # 换了一版日终数据：再补一次，已有的不动
    assert calls == ["closes", "closes"] and replay.load(folder, "2026-12-23")["marks"]["15:00"]["pct"] == [-0.01, 0.02]
    lv._replay(SimpleNamespace(), {"available": True})               # 没有个股、没有时间的快照：什么也不做，也不出错
    lv.out = tmp_path / "file"
    lv.out.write_text("x", encoding="utf-8")
    lv._replay(board, snap("14:00:10", [0.0, 0.0]))                  # 写不了：记日志，不抛出


def test_api_lists_the_days_and_serves_one_day(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/api/replay" % server.server_address[1]
    try:
        assert json.load(urllib.request.urlopen(url)) == {"days": []}
        replay.record(tmp_path / "live" / "replay", "2026-12-24", "10:00", ["600001"], [0.01], [1.0])
        assert json.load(urllib.request.urlopen(url)) == {"days": [{"day": "2026-12-24", "marks": ["10:00"]}]}
        assert json.load(urllib.request.urlopen(url + "?day=2026-12-24"))["marks"]["10:00"]["pct"] == [0.01]
        for bad, status in [("2026-12-23", 404), ("..%2F..%2Fx", 400), ("20261224", 400)]:
            with pytest.raises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(url + "?day=" + bad)
            assert caught.value.code == status
    finally:
        server.shutdown()
        server.server_close()
