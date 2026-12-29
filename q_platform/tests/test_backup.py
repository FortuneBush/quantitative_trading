"""备份的测试：服务器端那段程序在本地临时目录里真跑一遍，不经 SSH、不访问网络。"""

import io
import sqlite3
import subprocess
import sys
import tarfile
from datetime import datetime

import pytest

from q_platform.data import backup


def make_server(root, trades=3, news=5):
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name, tables in (("paper.db", {"signals": 1, "trades": trades, "nav": 2}), ("sentiment.db", {"news": news, "predictions": 1})):
        path = data / name
        if path.exists():
            path.unlink()
        conn = sqlite3.connect(path)
        for table, rows in tables.items():
            conn.execute("CREATE TABLE {} (id INTEGER PRIMARY KEY, note TEXT)".format(table))
            conn.executemany("INSERT INTO {} (note) VALUES (?)".format(table), [("x",)] * rows)
        conn.commit()
        conn.close()
    (data / "watchlist.txt").write_text("600519  # 贵州茅台\n", encoding="utf-8")
    return root


def packed(root, files=backup.FILES):
    """在 root 下运行服务器端程序，返回它写到标准输出的压缩包。"""

    done = subprocess.run([sys.executable, "-", *files], input=backup.REMOTE.encode("utf-8"), cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    return done.stdout


def at(hour):
    return datetime(2026, 12, 23, hour, 0, 0)


def test_pull_takes_consistent_copies_verifies_them_and_keeps_the_newest(tmp_path):
    server, out = make_server(tmp_path / "server"), tmp_path / "backup"
    (out / "手动留的").mkdir(parents=True)
    first = backup.pull(lambda: packed(server), out, keep=2, now=at(16))
    assert first["folder"].name == "20261223-160000" and first["files"] == list(backup.FILES) and not first["missing"]
    assert first["rows"]["paper.db"] == {"signals": 1, "trades": 3, "nav": 2} and first["rows"]["sentiment.db"]["news"] == 5
    assert (first["folder"] / "watchlist.txt").read_text(encoding="utf-8") == "600519  # 贵州茅台\n"
    assert not first["shrunk"] and not first["removed"]

    (server / "data" / "watchlist.txt").unlink()                      # 服务器上没有的文件：跳过并说明，不算失败
    second = backup.pull(lambda: packed(server), out, keep=2, now=at(17))
    assert second["missing"] == ["watchlist.txt"]
    third = backup.pull(lambda: packed(server), out, keep=2, now=at(18))
    assert third["removed"] == ["20261223-160000"]
    assert sorted(p.name for p in out.iterdir()) == ["20261223-170000", "20261223-180000", "手动留的"]   # 不是备份的目录不动


def test_a_shrunken_ledger_is_reported_and_old_copies_are_kept(tmp_path):
    server, out = make_server(tmp_path / "server", trades=25, news=2600), tmp_path / "backup"
    backup.pull(lambda: packed(server), out, keep=1, now=at(16))
    make_server(server, trades=0, news=2700)                          # 账本被重置了，快讯照常增长
    result = backup.pull(lambda: packed(server), out, keep=1, now=at(17))
    assert result["shrunk"] == ["paper.db 的 trades：25 行 → 0 行"] and not result["removed"]
    assert [p.name for p in backup.snapshots(out)] == ["20261223-160000", "20261223-170000"]
    (server / "data" / "paper.db").unlink()                           # 整个账本不见了
    assert backup.pull(lambda: packed(server), out, keep=1, now=at(18))["shrunk"] == ["paper.db 上一份有、这次服务器上没有"]
    assert len(backup.snapshots(out)) == 3


def test_only_listed_plain_files_are_unpacked(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name in ("../evil.txt", "sub/paper.db", "notes.md", "watchlist.txt"):
            info = tarfile.TarInfo(name)
            info.size = 2
            tar.addfile(info, io.BytesIO(b"hi"))
        link = tarfile.TarInfo("paper.db")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        tar.addfile(link)
    folder = tmp_path / "x" / "copy"
    assert backup.unpack(buffer.getvalue(), folder) == ["watchlist.txt"]
    assert [p.name for p in folder.iterdir()] == ["watchlist.txt"] and [p.name for p in (tmp_path / "x").iterdir()] == ["copy"]


def test_a_damaged_copy_is_rejected_and_leaves_nothing_behind(tmp_path):
    def archive(content):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name, body in content.items():
                info = tarfile.TarInfo(name)
                info.size = len(body)
                tar.addfile(info, io.BytesIO(body))
        return buffer.getvalue()

    out = tmp_path / "backup"
    with pytest.raises(ValueError, match="paper.db"):
        backup.pull(lambda: archive({"paper.db": b"this is not a database" * 100}), out, now=at(16))
    with pytest.raises(ValueError, match="没有取到任何数据库"):
        backup.pull(lambda: archive({"watchlist.txt": b"600519\n"}), out, now=at(16))
    with pytest.raises(tarfile.TarError):
        backup.pull(lambda: b"ssh printed an error instead of an archive", out, now=at(16))
    assert not backup.snapshots(out) and not list(out.iterdir())


def test_command_line_reports_a_failed_connection(tmp_path, monkeypatch, capsys):
    seen = {}

    def run(command, **kw):
        seen["command"], seen["input"] = command, kw["input"]
        return subprocess.CompletedProcess(command, 255, b"", "ssh: connect to host: 超时".encode("utf-8"))

    monkeypatch.setattr(backup.subprocess, "run", run)
    assert backup.main(["--ssh", "box", "--remote", "/srv/q platform", "--out", str(tmp_path / "b")]) == 1
    assert seen["command"][-2:] == ["box", "cd '/srv/q platform' && python3 - paper.db sentiment.db watchlist.txt"]
    assert seen["input"] == backup.REMOTE.encode("utf-8") and "BatchMode=yes" in seen["command"]
    assert "备份失败" in capsys.readouterr().err
    assert not backup.snapshots(tmp_path / "b")


def test_command_line_can_keep_a_log_for_runs_nobody_watches(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backup.subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 255, b"", "ssh: connect to host: 超时".encode("utf-8")))
    log = tmp_path / "logs" / "backup.log"
    assert backup.main(["--ssh", "box", "--out", str(tmp_path / "b"), "--log", str(log)]) == 1
    assert backup.main(["--ssh", "box", "--out", str(tmp_path / "b"), "--log", str(log)]) == 1
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and all("备份失败" in x and x[:2] == "20" and x[19] == " " for x in lines)        # 每次一行，带时间，追加不覆盖
    assert "备份失败" in capsys.readouterr().err
