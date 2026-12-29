"""自动更新：常驻进程隔一段时间检查一次，数据源发布了新交易日的行情就运行 scripts/daily_update.sh。

    scripts/live.sh start                          # 和实时采集、界面一起常驻
    python -m q_platform.auto set --minutes 60     # 改检查间隔；--off 关闭，--on 打开（界面"数据与系统"页也能改）
    python -m q_platform.auto status
    python -m q_platform.auto probe 2026-12-23     # 问数据源这一天的日线发布了没有

行情是日线，一个交易日只需要更新一次，所以"间隔"是多久看一眼，不是多久重跑一遍：

* 目标日 = 最近一个行情应该已经发布的交易日（当天 18:00 以后才算，baostock 约 17:30 发布）；
* 目标日已经更新过就什么也不做。"更新过"看核心数据：到清洗为止的几步（CORE）都成功、清洗库到了目标日，就算完成（judge）——
  策略、模拟盘、情绪要的数据这时已经齐了；后面的步骤（股票名单、ETF 与北交所补漏、模拟盘记账等）没成功，不值得把十几个小时的全流程重跑；
* 完成了但有几步没成功：隔 1 小时、3 小时各重试一次，**只重跑那几步**（ONLY=... 传给更新脚本），之后等人来看；
* 否则先问数据源有没有这一天的日线，有了才启动更新。没发布就启动的话，全市场会落到新浪慢通道，要十几个小时；
* 收盘后、发布前（15:00~18:00）不为更早的交易日启动更新，等当天的一起做；
* 核心数据没齐时隔 1 小时、3 小时各重试一次全流程，一个交易日最多 3 次，之后等人来看；
* 别处已经有更新在跑（手动启动的，或本进程重启前启动的）就等它结束。

本进程只用标准库，探测另起进程（带时限）。停掉本进程不会打断已经在跑的更新。更新运行的是脚本的副本
（scripts/.daily_update.auto.sh），所以更新期间同步代码不会把它跑乱。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

LOG = logging.getLogger(__name__)
SHANGHAI = timezone(timedelta(hours=8))
STAMP = "%Y-%m-%d %H:%M:%S"
CLOSE, READY = "15:00", "18:00"
MAX_ATTEMPTS, RETRY_HOURS = 3, (1, 3)             # 第 2、3 次尝试前至少等这么多小时
MINUTES = (5, 1440)
DEFAULT = {"enabled": True, "minutes": 30}
PUBLISHED, PENDING, BUSY = 0, 3, 3                # 探测进程的退出码；daily_update.sh 发现别处在跑时也退出 3
DENIED, BLOCK_HOURS = 4, 2                        # 数据源明确拒绝了这台机器（baostock 的黑名单）：探测和更新步骤都用退出码 4；隔这么多小时再问一次
BLOCKED = "baostock 把这台服务器列进了黑名单，{} 的行情取不到；{} 以后再问一次。要联系 baostock 解除"
TICK, PROBE_BUDGET, ALIVE = 15.0, 150.0, 200.0    # 多久醒一次；探测最多等多久；心跳超过这么多秒没更新就当进程不在了（要比探测时限长）
# 行情、指数、当天的 ST 与成分、清洗：这几步过了，策略、模拟盘、情绪要的数据就齐了（见 scripts/daily_update.sh）。
# baostock 补充那一步不在里面：它补的是快速日线没覆盖到的少数股票的逐日 ST、新退市股票和指数成分历史，都是续查，
# 这次没做成下次接着补；2026-12-29 它被数据源拒绝时行情和清洗库都已经齐了，不该因此说"行情取不到"、把全流程重跑。
CORE = ("fast", "index", "snapshot", "clean")
STEP_LABELS = {"fast": "沪深日线与除权", "index": "指数日线", "snapshot": "ST 与指数成分", "baostock": "逐日 ST 与退市股", "clean": "清洗", "paper": "模拟盘记账",
               "themes": "题材成分", "news": "快讯", "sentiment": "情绪日报", "universe": "股票名单", "market": "ETF、北交所与补漏", "dividends": "分红送转",
               "delisted": "退市股财报", "corrections": "差错更正", "clean_rest": "再次清洗", "report": "质量报告", "pool": "股池复核", "factors": "因子评估"}


def now_shanghai() -> datetime:
    return datetime.now(SHANGHAI).replace(tzinfo=None)


def md(day: str) -> str:
    return day[5:10]


# ---- 设置与状态文件 ----
def _read(path: Path) -> Dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return body if isinstance(body, dict) else {}


def _write(path: Path, value: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp{}".format(os.getpid()))
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def check_config(enabled: Any, minutes: Any) -> Dict[str, Any]:
    if not isinstance(enabled, bool) or isinstance(minutes, bool) or not isinstance(minutes, int) or not MINUTES[0] <= minutes <= MINUTES[1]:
        raise ValueError("enabled 要是 true / false，minutes 要是 {}~{} 的整数".format(*MINUTES))
    return {"enabled": enabled, "minutes": minutes}


def read_config(data: Path) -> Dict[str, Any]:
    """data/auto/config.json；没有或写坏了就用默认值（打开，30 分钟）。"""

    body = _read(data / "auto" / "config.json")
    try:
        return check_config(body.get("enabled"), body.get("minutes"))
    except ValueError:
        return dict(DEFAULT)


def write_config(data: Path, enabled: Any, minutes: Any) -> Dict[str, Any]:
    config = check_config(enabled, minutes)
    _write(data / "auto" / "config.json", config)
    return config


# ---- 交易日与更新结果 ----
def load_calendar(db: Path) -> Tuple[List[str], str]:
    """(开市日, 日历覆盖到哪天)。没有库或没有日历时是 ([], "")。"""

    if not db.exists():
        return [], ""
    conn = sqlite3.connect("file:{}?mode=ro".format(db.as_posix()), uri=True, timeout=30)
    try:
        days = [r[0] for r in conn.execute("SELECT trade_date FROM trade_calendar WHERE is_open = 1 ORDER BY trade_date")]
        return days, conn.execute("SELECT MAX(trade_date) FROM trade_calendar").fetchone()[0] or ""
    except sqlite3.OperationalError:
        return [], ""
    finally:
        conn.close()


def may_trade(day: date, days: Sequence[str], covered_to: str) -> bool:
    """日历覆盖到的日子按日历，之外的按周一到周五猜。"""

    text = day.isoformat()
    if text > covered_to:
        return day.weekday() < 5
    k = bisect_right(days, text)
    return bool(k) and days[k - 1] == text


def due_day(now: datetime, days: Sequence[str], covered_to: str) -> Tuple[Optional[str], bool]:
    """(最近一个行情应该已经发布的交易日, 是不是日历确认过的)。日历之外的是猜的，要靠数据源探测确认。"""

    day = now.date() if now.strftime("%H:%M") >= READY else now.date() - timedelta(days=1)
    while day.isoformat() > covered_to:
        if day.weekday() < 5:
            return day.isoformat(), False
        day -= timedelta(days=1)
    k = bisect_right(days, day.isoformat())
    return (days[k - 1] if k else None), True


def judge(status: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """(这一天算不算更新完了, 没成功的步骤)。退出码 0 是成功，2 是部分成功（少数证券没取到），都算过；其余算没成功。

    完成 = CORE 里的步骤都跑过而且都过了，清洗库也到了目标日。没有逐步记录的（老格式、手写的）就按它自己的 complete。
    """

    steps = status.get("steps")
    if not isinstance(steps, dict) or not steps:
        return status.get("complete") is True, []
    bad = [name for name, s in steps.items() if not (isinstance(s, dict) and s.get("exit") in (0, 2))]
    core = all(name in steps and name not in bad for name in CORE)
    return bool(core and status.get("target") and status.get("clean_last_date") == status.get("target")), bad


def outcome(data: Path, day: str) -> Tuple[bool, List[str]]:
    return judge(_read(data / "logs" / "status-{}.json".format(day)))


def denied(data: Path, day: str) -> bool:
    """这一天的更新里有没有哪一步是被数据源拒绝的（退出码 4）。"""

    steps = _read(data / "logs" / "status-{}.json".format(day)).get("steps")
    return isinstance(steps, dict) and any(isinstance(v, dict) and v.get("exit") == DENIED for v in steps.values())


def finished(data: Path, day: str) -> bool:
    return outcome(data, day)[0]


def labels(steps: Sequence[str]) -> str:
    return "、".join(STEP_LABELS.get(s, s) for s in steps)


def describe(data: Path, day: str, steps: Sequence[str]) -> str:
    """和 labels 一样，只是把被数据源拒绝的那几步标出来。"""

    seen = _read(data / "logs" / "status-{}.json".format(day)).get("steps")
    seen = seen if isinstance(seen, dict) else {}
    return "、".join(STEP_LABELS.get(s, s) + ("（被数据源拒绝）" if isinstance(seen.get(s), dict) and seen[s].get("exit") == DENIED else "") for s in steps)


def latest_finished(data: Path) -> Optional[str]:
    logs = data / "logs"
    for path in sorted(logs.glob("status-????-??-??.json"), reverse=True) if logs.exists() else []:
        if finished(data, path.stem[7:]):
            return path.stem[7:]
    return None


# ---- 检查 ----
class Updater:
    """probe(日) -> (退出码, 说明)；launch(日, 只重跑哪几步或 None) -> 带 poll() 的进程；busy() -> 别处是否有更新在跑。"""

    def __init__(self, data: Path, probe: Callable[[str], Tuple[int, str]], launch: Callable[[str, Optional[List[str]]], Any], busy: Callable[[], bool],
                 clock: Callable[[], datetime] = now_shanghai) -> None:
        self.data, self.probe, self.launch, self.busy, self.clock = data, probe, launch, busy, clock
        old = _read(data / "auto" / "status.json")                       # 重启后接着算尝试次数
        tries = old.get("tries") if isinstance(old.get("tries"), dict) else {}
        self.tries: Dict[str, Any] = {"day": tries.get("day"), "count": int(tries.get("count") or 0), "ended": tries.get("ended")}
        self.history: List[Dict[str, Any]] = [h for h in old.get("history", []) if isinstance(h, dict)][-10:] if isinstance(old.get("history"), list) else []
        self.blocked: Optional[str] = old.get("blocked") if isinstance(old.get("blocked"), str) else None      # 数据源上次拒绝我们是什么时候
        self.child: Any = None
        self.child_day: Optional[str] = None
        self.child_only: List[str] = []
        self.started: Optional[datetime] = None
        self.checked: Optional[datetime] = None
        self.elsewhere = False
        self.view: Dict[str, Any] = {"state": "starting", "message": "刚启动", "target": None, "checked": None}

    def step(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        now = now or self.clock()
        config = read_config(self.data)
        if self.child is not None:
            code = self.child.poll()
            if code is None:
                return self._publish(now, config)
            self._record(now, code)
        if not config["enabled"]:
            self.checked = None                                             # 再打开时马上检查
            self._say("off", "自动更新已关闭")
        elif self.elsewhere and self.busy():
            pass                                                            # 别处的更新还没结束
        elif self.checked is None or self.elsewhere or now >= self.checked + timedelta(minutes=config["minutes"]):
            self._check(now, config)
        return self._publish(now, config)

    def _check(self, now: datetime, config: Dict[str, Any]) -> None:
        waited = self.elsewhere                                             # 上一轮在等别处启动的更新
        self.checked, self.elsewhere = now, False
        days, covered_to = load_calendar(self.data / "market.db")
        target, known = due_day(now, days, covered_to)
        self.view["target"] = target
        if target is None:
            return self._say("idle", "交易日历里还没有可以更新的交易日")
        if self.tries["day"] != target:
            self.tries = {"day": target, "count": 0, "ended": None}
        done, failed = outcome(self.data, target)
        if done and not failed:
            return self._say("idle", "行情已更新到 {}".format(md(target)))
        if self.busy():
            self.elsewhere = True
            return self._say("running", "另一个更新正在运行，等它结束")
        if waited and _read(self.data / "logs" / "status-{}.json".format(target)):
            # 别处启动的更新（手动的，或本进程重启前启动的）刚跑完这一天：当作一次尝试，隔一阵再重试，而不是马上重来
            self.tries["count"], self.tries["ended"] = max(1, self.tries["count"]), now.strftime(STAMP)
            if denied(self.data, target):
                self.blocked = now.strftime(STAMP)
        if target != now.date().isoformat() and CLOSE <= now.strftime("%H:%M") < READY and may_trade(now.date(), days, covered_to):
            return self._say("waiting", "今天的行情 {} 以后发布，到时连同 {} 一起更新".format(READY, md(target)))
        count, ended = self.tries["count"], self.tries["ended"]
        if count >= MAX_ATTEMPTS:
            if done:
                return self._say("partial", "行情已更新到 {}；{}没成功，重试过了，要看日志 data/logs/daily-{}.log".format(md(target), describe(self.data, target, failed), target))
            return self._say("failed", "{} 试了 {} 次都没有完成，要看日志 data/logs/daily-{}.log".format(md(target), count, target))
        if count and ended:
            again = datetime.strptime(ended, STAMP) + timedelta(hours=RETRY_HOURS[count - 1])
            if done and self.blocked and denied(self.data, target):         # 有一步是被数据源拒绝的：至少等够再问的间隔
                try:
                    again = max(again, datetime.strptime(self.blocked, STAMP) + timedelta(hours=BLOCK_HOURS))
                except ValueError:
                    pass
            if now < again:
                if done:
                    return self._say("partial", "行情已更新到 {}；{}没成功，{} 以后只重试这几步".format(md(target), describe(self.data, target, failed), again.strftime("%m-%d %H:%M")))
                return self._say("waiting", "{} 的更新没有完成，{} 以后重试".format(md(target), again.strftime("%m-%d %H:%M")))
        if done:                                                            # 数据已经齐了：不用再问数据源，只把没成功的几步重跑
            self.child, self.child_day, self.child_only, self.started = self.launch(target, list(failed)), target, list(failed), now
            self.tries["count"] = count + 1
            return self._say("running", "行情已更新到 {}，正在重试没成功的几步：{}".format(md(target), labels(failed)))
        if self.blocked:                                                    # 被拒绝过：隔一阵再问，不一直去敲
            try:
                again = datetime.strptime(self.blocked, STAMP) + timedelta(hours=BLOCK_HOURS)
            except ValueError:
                again = now
            if now < again:
                return self._say("blocked", BLOCKED.format(md(target), again.strftime("%m-%d %H:%M")))
        self._say("waiting", "正在问数据源有没有 {} 的行情".format(md(target)))
        self._publish(now, config)                                          # 探测可能要一两分钟，先让界面知道
        code, note = self.probe(target)
        if code == DENIED:
            self.blocked = now.strftime(STAMP)
            return self._say("blocked", BLOCKED.format(md(target), (now + timedelta(hours=BLOCK_HOURS)).strftime("%m-%d %H:%M")))
        if code in (PUBLISHED, PENDING):
            self.blocked = None
        if code == PENDING:
            doubt = "" if known else "（交易日历只到 {}，这一天也可能休市）".format(covered_to or "空")
            return self._say("waiting", "数据源还没有发布 {} 的行情{}".format(md(target), doubt))
        if code != PUBLISHED:
            return self._say("waiting", "没能问到数据源：{}".format(note or "退出码 {}".format(code)))
        self.child, self.child_day, self.child_only, self.started = self.launch(target, None), target, [], now
        self.tries["count"] = count + 1
        self._say("running", "正在更新 {}{}".format(md(target), "（第 {} 次）".format(count + 1) if count else ""))

    def _record(self, now: datetime, code: int) -> None:
        day, started = self.child_day or "", self.started or now
        self.child, self.checked = None, None                                # 跑完马上再看一眼
        if code == BUSY and not finished(self.data, day):                    # 撞上了别处启动的更新：不算一次尝试，下一轮再看
            self.tries["count"], self.checked = max(0, self.tries["count"] - 1), now
            return self._say("running", "另一个更新正在运行，等它结束")
        self.tries["ended"] = now.strftime(STAMP)
        done, failed = outcome(self.data, day)
        refused = denied(self.data, day)
        if refused:                                                          # 被数据源拒绝：隔一阵再问
            self.blocked = now.strftime(STAMP)
            if not done:                                                     # 行情没取成：不算一次尝试（重试没有用），放行了接着跑
                self.tries["count"] = max(0, self.tries["count"] - 1)
        refused = refused and not done                                       # 下面记的是"这次更新被拒绝拦下了"
        self.history = (self.history + [{"target": day, "started": started.strftime(STAMP), "finished": now.strftime(STAMP), "seconds": int((now - started).total_seconds()),
                                         "complete": done, "failed": failed if done else [], "only": list(self.child_only), "denied": refused}])[-10:]
        LOG.info("%s 的%s结束：%s", day, "重试" if self.child_only else "更新",
                 "被数据源拒绝，停下了" if refused else "没有完成（退出码 {}）".format(code) if not done else "完成，{}没成功".format(labels(failed)) if failed else "完成")

    def _say(self, state: str, message: str) -> None:
        if (state, message) != (self.view.get("state"), self.view.get("message")):
            LOG.info("%s", message)
        self.view.update(state=state, message=message)

    def _publish(self, now: datetime, config: Dict[str, Any]) -> Dict[str, Any]:
        waits = self.view["state"] in ("idle", "waiting", "failed") and self.checked is not None
        self.view.update(
            beat=now.strftime(STAMP), pid=os.getpid(), enabled=config["enabled"], minutes=config["minutes"],
            checked=self.checked.strftime(STAMP) if self.checked else self.view.get("checked"),
            next=(self.checked + timedelta(minutes=config["minutes"])).strftime(STAMP) if waits else None,   # type: ignore[operator]
            started=self.started.strftime(STAMP) if self.child is not None and self.started else None, tries=dict(self.tries), history=list(self.history),
            blocked=self.blocked)
        _write(self.data / "auto" / "status.json", self.view)
        return self.view


def summary(data: Path, now: Optional[datetime] = None) -> Dict[str, Any]:
    """给界面和命令行看的现状：设置以 config.json 为准，其余来自常驻进程写的 status.json。"""

    now = now or now_shanghai()
    config, status = read_config(data), _read(data / "auto" / "status.json")
    try:
        alive = (now - datetime.strptime(str(status.get("beat")), STAMP)).total_seconds() < ALIVE
    except ValueError:
        alive = False
    state, message = status.get("state"), status.get("message")
    if not alive:
        state, message = "down", "自动更新进程没有在运行"
    elif not config["enabled"]:
        state, message = "off", "自动更新已关闭"
    elif state == "off":
        state, message = "waiting", "已打开，马上开始检查"
    history = [dict(h, failed=labels(h.get("failed") or []), only=labels(h.get("only") or [])) for h in (status.get("history") or [])[-5:] if isinstance(h, dict)]
    out = dict(config, alive=alive, state=state, message=message, have=latest_finished(data), history=history)
    out.update({k: status.get(k) for k in ("target", "checked")})
    out["started"] = status.get("started") if alive and state == "running" else None
    try:                                                                    # 按现在的间隔算，改了间隔不用等常驻进程醒来
        waits = alive and state in ("idle", "waiting", "failed") and status.get("next")
        out["next"] = (datetime.strptime(str(status.get("checked")), STAMP) + timedelta(minutes=config["minutes"])).strftime(STAMP) if waits else None
    except ValueError:
        out["next"] = None
    return out


# ---- 真正去做的三件事：探测、启动更新、看锁 ----
def published(db: Path, day: str, sample: int = 20, share: float = 0.8, rows: Optional[Callable[[str], List[List[str]]]] = None) -> Tuple[bool, str]:
    """数据源（baostock）发布 day 的日线了没有：在沪深股票里均匀抽 sample 只，八成以上有这一天的记录才算。rows 供测试替换。"""

    from q_platform.data.reference import _Session, _bs_code, route_baostock_via_proxy

    conn = sqlite3.connect("file:{}?mode=ro".format(Path(db).as_posix()), uri=True, timeout=30)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT symbol FROM instruments WHERE asset_type = 'stock' AND COALESCE(source, '') != 'baostock_delisted' ORDER BY symbol") if _bs_code(r[0])]
    finally:
        conn.close()
    if not names:
        raise RuntimeError("库里没有沪深股票，无从探测")
    pick = names if len(names) <= sample else [names[i * len(names) // sample] for i in range(sample)]
    session = None
    if rows is None:
        import baostock as bs  # type: ignore

        route_baostock_via_proxy()
        session = _Session(bs, retries=1)
        session.login()
        rows = lambda code: session.rows("query_history_k_data_plus", code, "date,close,tradestatus", start_date=day, end_date=day,  # noqa: E731
                                         frequency="d", adjustflag="3")
    try:
        got = sum(any(r and r[0] == day for r in rows(_bs_code(s))) for s in pick)   # type: ignore[arg-type]
    finally:
        if session is not None:
            session.bs.logout()
    return got >= share * len(pick), "抽查 {} 只，{} 只有 {} 的日线".format(len(pick), got, day)


def probe_process(data: Path, day: str, budget: float = PROBE_BUDGET) -> Tuple[int, str]:
    """另起进程探测：baostock 会改全局状态，断线时还可能一直等。"""

    command = [sys.executable, "-m", "q_platform.auto", "--data", str(data), "probe", day]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=budget)
    except subprocess.TimeoutExpired:
        return -1, "超过 {:.0f} 秒没有回答".format(budget)
    except OSError as exc:
        return -1, str(exc)[:120]
    said = [x for x in (done.stdout if done.returncode in (PUBLISHED, PENDING, DENIED) else done.stderr).decode("utf-8", "replace").splitlines() if x.strip()]
    return done.returncode, (said[-1].strip() if said else "")[:160]


def start_update(script: Path, day: str, only: Optional[Sequence[str]] = None) -> Any:
    """运行脚本的一份副本：bash 边读边执行，更新要跑几个小时，这期间同步代码改写了原脚本也不会跑乱。

    副本和原脚本放在同一个目录（脚本靠自己的位置找项目根目录）。输出进本进程的日志，详细的在 data/logs/daily-<日>.log。
    only：只重跑这几步（通过环境变量 ONLY 告诉脚本）。
    """

    copy = script.with_name(".{}.auto{}".format(script.stem, script.suffix))
    temporary = copy.with_name(copy.name + ".tmp")
    shutil.copyfile(script, temporary)
    temporary.replace(copy)                                                  # 换成新文件而不是改写旧的
    return subprocess.Popen(["bash", str(copy), day], stdin=subprocess.DEVNULL, env=dict(os.environ, ONLY=" ".join(only)) if only else None)


def locked(path: Path) -> bool:
    """daily_update.sh 运行时用 flock 占着这个文件。没有 fcntl 的系统一律当作没人占，由脚本自己的检查兜底（退出码 3）。"""

    try:
        import fcntl
    except ImportError:
        return False
    try:
        handle = open(path, "a")
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    finally:
        handle.close()


def run(data: Path, script: Path, once: bool = False) -> None:
    from q_platform.guard import Guard

    updater = Updater(data, lambda day: probe_process(data, day), lambda day, only: start_update(script, day, only), lambda: locked(data / "logs" / "daily_update.lock"))
    watch = Guard(Path.cwd(), "auto")                                        # 顺便守着采集和界面
    LOG.info("自动更新启动：数据目录 %s，更新脚本 %s", data, script)
    while True:
        try:
            updater.step()
            if not once:
                watch.check()
        except Exception:  # noqa: BLE001 - 常驻进程不能因一次异常退出
            LOG.exception("本轮检查失败")
            if once:
                raise
        if once and updater.child is None:
            return
        time.sleep(TICK)
