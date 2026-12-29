"""常驻进程互相守着。服务器是容器，没有 systemd / cron，进程没了不会自己回来（2026-12-28 自动更新无声退出，一夜没人知道）。

采集、界面、自动更新三个进程各自隔一分钟看一眼另外两个的进程号文件（data/live/<名字>.pid）：对应的进程不在了，就运行
scripts/live.sh start（它只启动没在跑的，并且自己排队，不会启动两份），并在 data/live/guard.json 记一笔，界面"数据与系统"页会列出来。

* scripts/live.sh stop 会留下 data/live/stopped 标记，有这个标记时谁也不拉——那是人主动停的。
* 只有由 live.sh 启动的进程才守别人（自己的进程号文件里写的就是自己）：手动另起一个界面看东西时，不会顺手把采集也拉起来。
* 刚拉过的 5 分钟内不再拉，免得起不来的进程被反复启动。自己刚启动的头一分钟也不看：live.sh start 是一个一个启动的，
  先起来的不该把还没轮到的当成"不在了"。
* 三个要同时没了才会全停（比如容器重启），那时还是得手动 scripts/live.sh start。
* 只认 /proc：没有 /proc 的系统（在 Windows 上预览、跑测试）一律当作都在，什么也不做。

    python -m q_platform.guard            # 看谁在、最近拉起过谁
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

LOG = logging.getLogger(__name__)
NAMES = {"live": "采集", "web": "界面", "auto": "自动更新"}
EVERY, COOL, KEEP = 60.0, 300.0, 30           # 多久看一眼；拉过之后多久之内不再拉；记多少笔
SHANGHAI = timezone(timedelta(hours=8))
PROC = Path("/proc")


def pid_of(folder: Path, name: str) -> Optional[int]:
    try:
        return int((folder / (name + ".pid")).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def alive(folder: Path, name: str, proc: Optional[Path] = None) -> bool:
    """进程号文件指着的进程还在不在（而且确实是我们的进程，不是号码被别的进程占了）。没有 /proc 时一律当作在。"""

    proc = proc or PROC
    if not proc.exists():
        return True
    pid = pid_of(folder, name)
    if pid is None:
        return False
    try:
        return b"q_platform" in (proc / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False


def down(folder: Path, proc: Optional[Path] = None) -> List[str]:
    """现在该在却不在的进程（中文名）：留着进程号文件、进程却没了的。人主动停掉的、从没启动过的不算。"""

    if (folder / "stopped").exists():
        return []
    return [label for name, label in NAMES.items() if (folder / (name + ".pid")).exists() and not alive(folder, name, proc)]


def events(folder: Path) -> List[Dict[str, Any]]:
    try:
        body = json.loads((folder / "guard.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = body.get("events") if isinstance(body, dict) else None
    return [e for e in rows if isinstance(e, dict)] if isinstance(rows, list) else []


def relaunch(root: Path) -> None:
    """scripts/live.sh start：只启动没在跑的。另起会话，输出进 data/live/guard.log。"""

    folder = root / "data" / "live"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "guard.log").open("ab") as log:
        subprocess.Popen(["bash", "scripts/live.sh", "start"], cwd=str(root), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)


class Guard:
    """me：自己是三个里的哪一个。check() 可以放心地频繁调用，它自己控制多久真看一次。"""

    def __init__(self, root: Path, me: str, *, clock: Callable[[], float] = time.time, is_alive: Callable[[Path, str], bool] = alive,
                 start: Optional[Callable[[], None]] = None, pid: Optional[int] = None) -> None:
        self.root, self.me, self.folder = Path(root), me, Path(root) / "data" / "live"
        self.clock, self.is_alive, self.start, self.pid = clock, is_alive, start or (lambda: relaunch(self.root)), pid or os.getpid()
        self.looked, self.kicked = self.clock(), float("-inf")           # 启动后过一个间隔才开始看

    def check(self) -> List[str]:
        """返回这次拉起了谁（名字）；没到时间、被人停了、自己不是 live.sh 启动的、或都在时是空的。"""

        now = self.clock()
        if now - self.looked < EVERY:
            return []
        self.looked = now
        if (self.folder / "stopped").exists() or pid_of(self.folder, self.me) != self.pid:
            return []
        gone = [name for name in NAMES if name != self.me and not self.is_alive(self.folder, name)]
        if not gone or now - self.kicked < COOL:
            return []
        self.kicked = now
        LOG.warning("%s不在了，重新启动", "、".join(NAMES[n] for n in gone))
        self.start()
        self._note(gone)
        return gone

    def _note(self, gone: List[str]) -> None:
        rows = (events(self.folder) + [{"at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"), "by": NAMES[self.me], "gone": [NAMES[n] for n in gone]}])[-KEEP:]
        temporary = self.folder / "guard.json.tmp{}".format(self.pid)
        temporary.write_text(json.dumps({"events": rows}, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.folder / "guard.json")

    def watch(self, pause: float = 20.0) -> None:
        """给没有自己的循环的进程（界面）用：放在后台线程里一直看。"""

        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001 - 守护不能把被守护的进程带垮
                LOG.exception("守护检查失败")
            time.sleep(pause)


def main(argv: Optional[List[str]] = None) -> int:
    folder = Path(argv[0] if argv else "data/live")
    gone = down(folder)
    print("进程：{}".format("都在" if not gone else "、".join(gone) + " 没有在运行") + ("（已用 live.sh stop 停掉）" if (folder / "stopped").exists() else ""))
    for e in events(folder)[-5:]:
        print("  {} {}不在了，由{}进程重新启动".format(e.get("at"), "、".join(e.get("gone") or []), e.get("by")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
