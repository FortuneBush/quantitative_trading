"""常驻进程互相守着：用假的 /proc、假的时钟和假的启动动作检验什么时候该拉、什么时候不该拉。"""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from q_platform import guard
from q_platform.web.api import Api
from q_platform.web.server import make_handler


def process(proc, pid, command):
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / str(pid) / "cmdline").write_bytes(command.replace(" ", "\0").encode())


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """项目根目录、data/live、一个假的 /proc；三个进程都在。"""

    folder, proc = tmp_path / "data" / "live", tmp_path / "proc"
    folder.mkdir(parents=True)
    for pid, (name, command) in enumerate([("live", "python3 -m q_platform.sentiment live"), ("web", "python3 -m q_platform.web"), ("auto", "python3 -m q_platform.auto run")], start=101):
        (folder / (name + ".pid")).write_text(str(pid), encoding="utf-8")
        process(proc, pid, command)
    monkeypatch.setattr(guard, "PROC", proc)
    return tmp_path


def kill(desk, pid):
    (desk / "proc" / str(pid) / "cmdline").unlink()
    (desk / "proc" / str(pid)).rmdir()


def test_alive_needs_the_pid_to_be_one_of_ours(desk):
    folder = desk / "data" / "live"
    assert guard.alive(folder, "live") and guard.down(folder) == []
    kill(desk, 103)
    assert not guard.alive(folder, "auto") and guard.down(folder) == ["自动更新"]
    process(desk / "proc", 103, "sleep 1000")                              # 号码被别的进程占了：不算
    assert not guard.alive(folder, "auto")
    (folder / "web.pid").write_text("x", encoding="utf-8")
    assert not guard.alive(folder, "web") and not guard.alive(folder, "nobody")
    (folder / "stopped").write_text("", encoding="utf-8")                  # 人主动停的不算"该在却不在"
    assert guard.down(folder) == []
    assert guard.alive(folder, "auto", proc=desk / "no-proc")              # 没有 /proc 的系统：一律当作在


def test_guard_restarts_a_missing_sibling_once_and_notes_it(desk):
    clock, started = [1000.0], []
    g = guard.Guard(desk, "live", clock=lambda: clock[0], start=lambda: started.append(clock[0]), pid=101)
    kill(desk, 102)
    assert g.check() == [] and not started                                 # 刚启动的头一分钟不看：别的进程可能还没轮到启动
    process(desk / "proc", 102, "python3 -m q_platform.web")
    clock[0] += 61
    assert g.check() == [] and not started                                 # 都在
    kill(desk, 103)
    assert g.check() == []                                                 # 一分钟内不重复看
    clock[0] += 61
    assert g.check() == ["auto"] and started == [1122.0]
    note = guard.events(desk / "data" / "live")
    assert len(note) == 1 and note[0]["by"] == "采集" and note[0]["gone"] == ["自动更新"] and len(note[0]["at"]) == 19
    clock[0] += 61
    assert g.check() == [] and len(started) == 1                           # 刚拉过，5 分钟内不再拉（它可能还在启动）
    clock[0] += 300
    assert g.check() == ["auto"] and len(started) == 2                     # 还是没起来：再拉一次
    process(desk / "proc", 103, "python3 -m q_platform.auto run")
    clock[0] += 400
    assert g.check() == [] and len(guard.events(desk / "data" / "live")) == 2


def test_guard_stands_down_when_stopped_or_not_started_by_the_script(desk):
    clock, started = [0.0], []
    kill(desk, 102)
    stranger = guard.Guard(desk, "live", clock=lambda: clock[0], start=lambda: started.append(1), pid=999)      # 手动另起的进程：进程号文件里不是它
    assert stranger.check() == []
    mine = guard.Guard(desk, "auto", clock=lambda: clock[0], start=lambda: started.append(1), pid=103)
    (desk / "data" / "live" / "stopped").write_text("", encoding="utf-8")
    assert mine.check() == [] and not started                              # live.sh stop 留了标记
    (desk / "data" / "live" / "stopped").unlink()
    clock[0] += 61
    assert mine.check() == ["web"] and started == [1]


def test_events_survive_a_broken_file_and_keep_only_the_latest(desk):
    folder = desk / "data" / "live"
    (folder / "guard.json").write_text("{broken", encoding="utf-8")
    assert guard.events(folder) == []
    clock = [0.0]
    g = guard.Guard(desk, "web", clock=lambda: clock[0], start=lambda: None, pid=102)
    kill(desk, 101)
    for _ in range(guard.KEEP + 3):
        clock[0] += guard.COOL + guard.EVERY
        assert g.check() == ["live"]
    assert len(guard.events(folder)) == guard.KEEP


def test_relaunch_runs_the_start_script_detached(desk, monkeypatch):
    seen = {}
    monkeypatch.setattr(guard.subprocess, "Popen", lambda command, **kw: seen.update(command=command, cwd=kw["cwd"], session=kw["start_new_session"]))
    guard.relaunch(desk)
    assert seen == {"command": ["bash", "scripts/live.sh", "start"], "cwd": str(desk), "session": True} and (desk / "data" / "live" / "guard.log").exists()


def test_status_line_and_api_tell_who_is_down(desk, capsys):
    folder = desk / "data" / "live"
    assert guard.main([str(folder)]) == 0 and capsys.readouterr().out.strip() == "进程：都在"
    kill(desk, 103)
    clock = [0.0]
    watch = guard.Guard(desk, "live", clock=lambda: clock[0], start=lambda: None, pid=101)
    clock[0] = 100.0
    assert watch.check() == ["auto"]
    guard.main([str(folder)])
    out = capsys.readouterr().out
    assert "进程：自动更新 没有在运行" in out and "自动更新不在了，由采集进程重新启动" in out
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(desk / "data")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % server.server_address[1]
    try:
        assert json.load(urllib.request.urlopen(base + "/api/live")) == {"available": False, "down": ["自动更新"]}
        (folder / "live.json").write_text(json.dumps({"at": "2026-12-29 10:00:00", "news": []}), encoding="utf-8")
        assert json.load(urllib.request.urlopen(base + "/api/live"))["down"] == ["自动更新"]
        assert json.load(urllib.request.urlopen(base + "/api/system"))["guard"][0]["gone"] == ["自动更新"]
    finally:
        server.shutdown()
        server.server_close()
