"""自动更新：用假的探测、假的更新进程和可拨动的时钟检验什么时候该启动、什么时候该等。不访问网络。"""

import json
import sqlite3
from datetime import date, datetime, timedelta

import pytest

from q_platform.auto import updater
from q_platform.auto.updater import PENDING, PUBLISHED, Updater, due_day


def at(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


class Process:
    def __init__(self):
        self.code = None

    def poll(self):
        return self.code


class Desk:
    """临时数据目录加一个 Updater：answers 是探测依次给出的回答，最后一个一直沿用。"""

    def __init__(self, root, answers=((PUBLISHED, ""),)):
        self.root, self.answers, self.probed, self.runs, self.locked = root, list(answers), [], [], False
        conn = sqlite3.connect(root / "market.db")
        conn.execute("CREATE TABLE trade_calendar (trade_date TEXT PRIMARY KEY, is_open INTEGER)")
        day = date(2026, 12, 1)
        while day <= date(2026, 12, 31):                                   # 日历只到年底，周一到周五开市
            conn.execute("INSERT INTO trade_calendar VALUES (?, ?)", (day.isoformat(), int(day.weekday() < 5)))
            day += timedelta(days=1)
        conn.commit()
        conn.close()
        self.updater = self.fresh()

    def fresh(self):
        return Updater(self.root, self._probe, self._launch, lambda: self.locked)

    def _probe(self, day):
        self.probed.append(day)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    def _launch(self, day):
        self.runs.append((day, Process()))
        return self.runs[-1][1]

    def step(self, text):
        return self.updater.step(at(text))

    def finish(self, complete, code=0):
        day, process = self.runs[-1]
        if complete:
            (self.root / "logs").mkdir(exist_ok=True)
            (self.root / "logs" / "status-{}.json".format(day)).write_text(json.dumps({"target": day, "complete": True}), encoding="utf-8")
        process.code = code


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def test_due_day_follows_calendar_and_publication_time():
    days = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28", "2026-12-31"]
    assert due_day(at("2026-12-23 17:59"), days, "2026-12-31") == ("2026-12-22", True)      # 当天的要到 18:00 才算
    assert due_day(at("2026-12-23 18:00"), days, "2026-12-31") == ("2026-12-23", True)
    assert due_day(at("2026-12-27 12:00"), days, "2026-12-31") == ("2026-12-25", True)      # 周末
    assert due_day(at("2026-12-30 20:00"), days, "2026-12-31") == ("2026-12-28", True)      # 日历里的休市日
    assert due_day(at("2026-12-01 09:00"), days, "2026-12-31") == (None, True)


def test_due_day_guesses_weekdays_beyond_the_calendar():
    days = ["2026-12-30", "2026-12-31"]
    assert due_day(at("2027-01-01 10:00"), days, "2026-12-31") == ("2026-12-31", True)
    assert due_day(at("2027-01-01 19:00"), days, "2026-12-31") == ("2027-01-01", False)     # 元旦：日历没覆盖，只能猜
    assert due_day(at("2027-01-03 19:00"), days, "2026-12-31") == ("2027-01-01", False)
    assert due_day(at("2027-01-04 19:00"), [], "") == ("2027-01-04", False)


def test_waits_for_the_source_then_updates_once(tmp_path):
    desk = Desk(tmp_path, [(PENDING, ""), (PUBLISHED, "")])
    view = desk.step("2026-12-23 18:00")
    assert view["state"] == "waiting" and "还没有发布 12-23" in view["message"] and view["next"] == "2026-12-23 18:30:00" and not desk.runs
    desk.step("2026-12-23 18:10")
    assert desk.probed == ["2026-12-23"]                                   # 没到间隔不再问
    view = desk.step("2026-12-23 18:30")
    assert view["state"] == "running" and view["started"] == "2026-12-23 18:30:00" and [d for d, _ in desk.runs] == ["2026-12-23"]
    desk.step("2026-12-23 20:00")
    assert len(desk.probed) == 2 and len(desk.runs) == 1                   # 更新在跑的时候什么也不做
    desk.finish(True)
    view = desk.step("2026-12-23 22:00")
    assert view["state"] == "idle" and view["message"] == "行情已更新到 12-23" and view["started"] is None
    assert view["history"] == [{"target": "2026-12-23", "started": "2026-12-23 18:30:00", "finished": "2026-12-23 22:00:00", "seconds": 12600, "complete": True}]
    desk.step("2026-12-24 10:00")
    assert len(desk.probed) == 2 and len(desk.runs) == 1                   # 一个交易日只更新一次


def test_retries_twice_then_waits_for_a_person(desk):
    desk.step("2026-12-23 18:00")
    desk.finish(False)
    view = desk.step("2026-12-23 18:20")
    assert view["state"] == "waiting" and "12-23 19:20 以后重试" in view["message"]
    desk.step("2026-12-23 19:00")
    assert len(desk.runs) == 1
    assert "第 2 次" in desk.step("2026-12-23 19:30")["message"]            # 到了重试时间之后的下一次检查
    desk.finish(False)
    desk.step("2026-12-23 19:40")
    desk.step("2026-12-23 22:30")
    assert len(desk.runs) == 2                                             # 第三次要再等 3 小时
    desk.step("2026-12-23 23:00")
    desk.finish(False)
    view = desk.step("2026-12-23 23:10")
    assert view["state"] == "failed" and "试了 3 次" in view["message"] and "daily-2026-12-23.log" in view["message"]
    desk.step("2026-12-24 12:00")
    assert len(desk.runs) == 3 and [h["complete"] for h in view["history"]] == [False, False, False]
    assert desk.step("2026-12-24 18:00")["state"] == "running" and desk.runs[-1][0] == "2026-12-24"   # 新的交易日重新算次数


def test_restart_remembers_attempts(desk):
    desk.step("2026-12-23 18:00")
    desk.finish(False)
    desk.step("2026-12-23 18:20")
    desk.updater = desk.fresh()
    assert desk.step("2026-12-23 18:40")["state"] == "waiting" and len(desk.runs) == 1
    assert desk.step("2026-12-23 19:21")["state"] == "running" and len(desk.runs) == 2


def test_waits_for_an_update_started_elsewhere(desk):
    desk.locked = True
    view = desk.step("2026-12-23 18:00")
    assert view["state"] == "running" and "另一个更新" in view["message"] and not desk.probed and not desk.runs
    desk.runs.append(("2026-12-23", Process()))                            # 那个更新把结果写好、放开了锁
    desk.finish(True)
    desk.runs.clear()
    desk.locked = False
    assert desk.step("2026-12-23 18:01")["state"] == "idle" and not desk.probed   # 不用等到下一个间隔


def test_lock_collision_is_not_an_attempt(desk):
    desk.step("2026-12-23 18:00")
    desk.finish(False, code=updater.BUSY)
    view = desk.step("2026-12-23 18:01")
    assert view["state"] == "running" and view["tries"]["count"] == 0 and view["history"] == []
    desk.step("2026-12-23 18:10")
    assert len(desk.runs) == 1                                             # 下一个间隔再看，不会连着重启


def test_holds_between_close_and_publication(desk):
    view = desk.step("2026-12-23 15:30")                                   # 12-22 还没更新，但今天的再过两个多小时就有了
    assert view["state"] == "waiting" and "18:00 以后发布" in view["message"] and "12-22" in view["message"] and not desk.probed
    assert desk.step("2026-12-23 18:00")["state"] == "running" and desk.runs[0][0] == "2026-12-23"


def test_catches_up_before_the_close(desk):
    assert desk.step("2026-12-23 10:00")["state"] == "running" and desk.runs[0][0] == "2026-12-22"
    assert desk.step("2026-12-26 15:30")["state"] == "running"             # 周六下午不用等


def test_switch_and_interval(desk):
    updater.write_config(desk.root, False, 30)
    view = desk.step("2026-12-23 18:00")
    assert (view["state"], view["enabled"], view["next"]) == ("off", False, None) and not desk.probed
    desk.answers = [(PENDING, "")]
    updater.write_config(desk.root, True, 5)
    assert desk.step("2026-12-23 18:01")["minutes"] == 5 and len(desk.probed) == 1   # 打开后马上检查
    desk.step("2026-12-23 18:05")
    assert len(desk.probed) == 1
    desk.step("2026-12-23 18:06")
    assert len(desk.probed) == 2
    updater.write_config(desk.root, True, 120)
    desk.step("2026-12-23 19:00")
    assert len(desk.probed) == 2
    desk.step("2026-12-23 20:06")
    assert len(desk.probed) == 3


def test_turning_off_leaves_a_running_update_alone(desk):
    desk.step("2026-12-23 18:00")
    updater.write_config(desk.root, False, 30)
    assert desk.step("2026-12-23 18:30")["state"] == "running"
    desk.finish(True)
    view = desk.step("2026-12-23 19:00")
    assert view["state"] == "off" and view["history"][0]["complete"] and len(desk.runs) == 1


def test_probe_trouble_is_reported_and_not_counted(tmp_path):
    desk = Desk(tmp_path, [(1, "RuntimeError: baostock 登录失败"), (-1, "")])
    view = desk.step("2026-12-23 18:00")
    assert view["state"] == "waiting" and view["message"] == "没能问到数据源：RuntimeError: baostock 登录失败" and view["tries"]["count"] == 0
    assert desk.step("2026-12-23 18:30")["message"] == "没能问到数据源：退出码 -1" and not desk.runs


def test_guessed_day_says_it_may_be_a_holiday(tmp_path):
    desk = Desk(tmp_path, [(PENDING, "")])
    view = desk.step("2027-01-01 19:00")
    assert view["target"] == "2027-01-01" and "交易日历只到 2026-12-31，这一天也可能休市" in view["message"]


def test_config_is_validated(tmp_path):
    for enabled, minutes in ((True, 4), (True, 1441), ("yes", 30), (True, "30"), (True, True), (None, 30), (True, 30.0)):
        with pytest.raises(ValueError):
            updater.write_config(tmp_path, enabled, minutes)
    assert updater.read_config(tmp_path) == {"enabled": True, "minutes": 30}
    assert updater.write_config(tmp_path, False, 1440) == updater.read_config(tmp_path) == {"enabled": False, "minutes": 1440}
    (tmp_path / "auto" / "config.json").write_text('{"enabled": "x"}', encoding="utf-8")
    assert updater.read_config(tmp_path) == {"enabled": True, "minutes": 30}                # 写坏了就用默认值


def test_summary_tells_whether_the_process_is_alive(desk):
    assert updater.summary(desk.root, at("2026-12-23 18:00"))["state"] == "down"            # 还没跑过
    desk.step("2026-12-23 18:00")
    desk.finish(True)
    desk.step("2026-12-23 21:00")
    seen = updater.summary(desk.root, at("2026-12-23 21:01"))
    assert (seen["alive"], seen["state"], seen["have"], seen["next"]) == (True, "idle", "2026-12-23", "2026-12-23 21:30:00") and len(seen["history"]) == 1
    updater.write_config(desk.root, False, 30)                                              # 常驻进程还没醒来，界面先按设置说话
    assert updater.summary(desk.root, at("2026-12-23 21:01"))["state"] == "off"
    stale = updater.summary(desk.root, at("2026-12-23 21:10"))
    assert (stale["alive"], stale["state"], stale["next"], stale["have"]) == (False, "down", None, "2026-12-23")


def test_published_needs_most_of_the_sample(tmp_path):
    conn = sqlite3.connect(tmp_path / "market.db")
    conn.execute("CREATE TABLE instruments (symbol TEXT, name TEXT, asset_type TEXT, source TEXT)")
    conn.executemany("INSERT INTO instruments VALUES (?, '', ?, ?)", [("{:06d}".format(600000 + i), "stock", None) for i in range(40)]
                     + [("830001", "stock", None), ("600900", "stock", "baostock_delisted"), ("510300", "etf", None)])
    conn.commit()
    conn.close()
    asked = []

    def rows(have):
        def answer(code):
            asked.append(code)
            return [["2026-12-23", "10.0", "1"]] if len(asked) <= have else []
        return answer

    assert updater.published(tmp_path / "market.db", "2026-12-23", rows=rows(16)) == (True, "抽查 20 只，16 只有 2026-12-23 的日线")
    assert asked[:2] == ["sh.600000", "sh.600002"] and len(asked) == 20                      # 均匀抽样；北交所、退市股和 ETF 不在内
    asked.clear()
    assert updater.published(tmp_path / "market.db", "2026-12-23", rows=rows(15))[0] is False
    asked.clear()
    assert updater.published(tmp_path / "market.db", "2026-12-23", rows=lambda code: [["2026-12-22", "10.0", "1"]])[0] is False
