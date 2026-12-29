"""把服务器上重建不了的数据拉回本机留一份：模拟盘账本、情绪与资讯库、自选股名单。

    python -m q_platform.data.backup --ssh 8x-5090            # 在本机的 q_platform 目录下运行；副本在 data/backup/<时间>/
    python -m q_platform.data.backup --ssh 8x-5090 --keep 30

行情库和清洗库可以重新采集、重新计算；这三样不行——账本只追加，快讯 / 人气榜 / 题材成分没有历史接口。
它们原来只在服务器容器的系统盘上，容器重建就没了。

* 服务器端用 SQLite 的在线备份取一致的副本，采集进程正在写也不受影响；那段程序只用标准库，经标准输入送过去，
  所以不依赖服务器上的代码版本；
* 拉回来先做完整性检查，通过了才算数；
* 只保留最近 keep 份。新副本里账本或快讯的行数比上一份少（这些表只增不减，变少说明服务器那边出了事）时报警，
  并且不删旧副本——这时候旧的才是要留的。
"""

from __future__ import annotations

import argparse
import io
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from q_platform.data.reference import SHANGHAI

FILES = ("paper.db", "sentiment.db", "watchlist.txt")
GROWING = {"paper.db": ("signals", "trades", "nav"), "sentiment.db": ("news", "predictions")}   # 只增不减的表
STAMP = re.compile(r"\d{8}-\d{6}")
# 在服务器的 q_platform 目录下运行：python3 - <文件名…>，把 data/ 里这些文件打成 tar.gz 写到标准输出
REMOTE = r'''
import os, sqlite3, sys, tarfile, tempfile
with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as tar:
    for name in sys.argv[1:]:
        source, copy = os.path.join("data", name), os.path.join(tmp, name)
        if not os.path.exists(source):
            continue
        if name.endswith(".db"):
            a, b = sqlite3.connect("file:{}?mode=ro".format(source), uri=True, timeout=120), sqlite3.connect(copy)
            a.backup(b)
            a.close(); b.close()
        else:
            with open(source, "rb") as f, open(copy, "wb") as g:
                g.write(f.read())
        tar.add(copy, arcname=name)
'''


def fetch_over_ssh(alias: str, remote: str, files: Sequence[str] = FILES, timeout: float = 900.0) -> bytes:
    command = "cd {} && python3 - {}".format(shlex.quote(remote), " ".join(shlex.quote(f) for f in files))
    done = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", alias, command], input=REMOTE.encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if done.returncode != 0:
        raise RuntimeError("服务器端打包失败（退出码 {}）：{}".format(done.returncode, done.stderr.decode("utf-8", "replace").strip()[-300:]))
    return done.stdout


def unpack(archive: bytes, folder: Path, files: Sequence[str] = FILES) -> List[str]:
    """只取名单里的普通文件，写到 folder；压缩包里别的东西（包括带路径的名字）一律不碰。"""

    folder.mkdir(parents=True, exist_ok=True)
    got = []
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            if member.name in files and member.isfile() and member.name not in got:
                (folder / member.name).write_bytes(tar.extractfile(member).read())   # type: ignore[union-attr]
                got.append(member.name)
    return got


def counts(path: Path) -> Dict[str, int]:
    """完整性检查，返回每张表的行数；库坏了抛 ValueError。"""

    conn = sqlite3.connect("file:{}?mode=ro".format(path.as_posix()), uri=True)
    try:
        verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if verdict != "ok":
            raise ValueError("{} 完整性检查没通过：{}".format(path.name, verdict))
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        return {t: conn.execute('SELECT COUNT(*) FROM "{}"'.format(t.replace('"', '""'))).fetchone()[0] for t in tables}
    except sqlite3.DatabaseError as exc:
        raise ValueError("{} 打不开：{}".format(path.name, exc)) from exc
    finally:
        conn.close()


def snapshots(out: Path) -> List[Path]:
    return sorted(p for p in out.iterdir() if p.is_dir() and STAMP.fullmatch(p.name)) if out.exists() else []


def pull(fetch: Callable[[], bytes], out: Path, keep: int = 14, now: Optional[datetime] = None, files: Sequence[str] = FILES) -> Dict[str, object]:
    """取一份、检查、落盘、清理旧的。返回 {folder, files, missing, rows, shrunk, removed}。"""

    if keep < 1:
        raise ValueError("至少保留 1 份")
    earlier = snapshots(out)
    stamp = (now or datetime.now(SHANGHAI)).strftime("%Y%m%d-%H%M%S")
    partial = out / (stamp + ".partial")
    shutil.rmtree(partial, ignore_errors=True)
    try:
        got = unpack(fetch(), partial, files)
        if not any(name.endswith(".db") for name in got):
            raise ValueError("没有取到任何数据库")
        rows = {name: counts(partial / name) for name in got if name.endswith(".db")}
    except Exception:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    folder = out / stamp
    partial.rename(folder)

    shrunk = []
    for name, tables in GROWING.items():
        before = next((p / name for p in reversed(earlier) if (p / name).exists()), None)
        if before is None:
            continue
        if name not in rows:
            shrunk.append("{} 上一份有、这次服务器上没有".format(name))
            continue
        try:
            old = counts(before)
        except ValueError:
            continue
        shrunk += ["{} 的 {}：{} 行 → {} 行".format(name, t, old[t], rows[name].get(t, 0)) for t in tables if rows[name].get(t, 0) < old.get(t, 0)]
    removed = []
    if not shrunk:
        for old_folder in snapshots(out)[:-keep]:
            shutil.rmtree(old_folder)
            removed.append(old_folder.name)
    return {"folder": folder, "files": got, "missing": [f for f in files if f not in got], "rows": rows, "shrunk": shrunk, "removed": removed}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.backup", description="把服务器上重建不了的数据（模拟盘账本、情绪与资讯库、自选股）拉回本机")
    parser.add_argument("--ssh", required=True, metavar="别名", help="服务器的 SSH 别名（密钥登录）")
    parser.add_argument("--remote", default="/root/quant/q_platform", help="服务器上的 q_platform 目录")
    parser.add_argument("--out", default="data/backup", help="本机存放副本的目录")
    parser.add_argument("--keep", type=int, default=14, help="保留最近几份")
    parser.add_argument("--log", default=None, metavar="文件", help="把每次的结果追加到这个文件（计划任务里没有窗口，只能事后看这里）")
    args = parser.parse_args(argv)

    def say(text: str, error: bool = False) -> None:
        print(text, file=sys.stderr if error else sys.stdout)
        if args.log:
            try:
                Path(args.log).parent.mkdir(parents=True, exist_ok=True)
                with Path(args.log).open("a", encoding="utf-8") as f:
                    f.write("{} {}\n".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text))
            except OSError:
                pass

    try:
        result = pull(lambda: fetch_over_ssh(args.ssh, args.remote), Path(args.out), args.keep)
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
        say("备份失败：{}".format(exc), error=True)
        return 1
    folder: Path = result["folder"]  # type: ignore[assignment]
    say("已备份到 {}".format(folder))
    for name in result["files"]:  # type: ignore[union-attr]
        tables = result["rows"].get(name)  # type: ignore[union-attr]
        detail = "，".join("{} {} 行".format(t, tables[t]) for t in GROWING.get(name, ()) if t in tables) if tables else ""
        say("  {}  {:,} 字节{}".format(name, (folder / name).stat().st_size, "（" + detail + "）" if detail else ""))
    if result["missing"]:
        say("  服务器上没有：{}".format("、".join(result["missing"])))  # type: ignore[arg-type]
    if result["removed"]:
        say("  清理了旧副本：{}".format("、".join(result["removed"])))  # type: ignore[arg-type]
    if result["shrunk"]:
        say("警告：这些只增不减的数据变少了，服务器上的库可能被重置过；旧副本都留着没删，先别覆盖服务器上的数据：", error=True)
        for line in result["shrunk"]:  # type: ignore[union-attr]
            say("  " + line, error=True)
        return 2
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
