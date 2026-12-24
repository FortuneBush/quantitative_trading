"""明日参考的测试：相似日怎么找、判断怎么下、怎么记录和对答案。用造出来的小数据，不访问网络、不读真实的库。"""

import sqlite3
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from q_platform.sentiment import live, outlook
from q_platform.sentiment import mood as moods
from q_platform.universe.pool import Panel

N = 1500
DAYS = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-12-23", periods=N)]


def history(signal=0.02, seed=7, n=N):
    """造一段情绪历史：第二天的涨跌幅中位数跟着今天的上涨占比走（signal 越大跟得越紧），其余各项是噪声。"""

    rng = np.random.default_rng(seed)
    up = rng.uniform(0.1, 0.9, n)
    median = np.empty(n)
    median[0] = 0.0
    median[1:] = signal * (up[:-1] - 0.5) + rng.normal(0, 0.004, n - 1)
    frame = pd.DataFrame({"up_ratio": up, "median_ret": median, "limit_up": rng.integers(10, 120, n).astype(float), "limit_down": rng.integers(0, 40, n).astype(float),
                          "broken": rng.integers(5, 40, n).astype(float), "seal_rate": rng.uniform(0.5, 0.95, n), "height": rng.integers(1, 9, n).astype(float),
                          "chain": rng.integers(0, 30, n).astype(float), "premium": rng.normal(0.01, 0.02, n), "turnover": rng.uniform(0.7, 1.4, n),
                          "amount": rng.uniform(0.8e12, 1.6e12, n), "intraday": median * 0.6}, index=DAYS[-n:])
    frame["temperature"] = moods.temperature(frame)
    return frame[list(outlook.RAW)]


def test_features_only_use_the_day_itself_and_earlier():
    mood = history()
    before = outlook.feature_frame(mood)
    changed = mood.copy()
    changed.iloc[-100:, :] = 0.5                                    # 改掉最后 100 天，前面的特征不能变
    after = outlook.feature_frame(changed)
    pd.testing.assert_frame_equal(before.iloc[:-100], after.iloc[:-100])
    assert list(before.columns) == list(outlook.FEATURES) and before.iloc[-1].between(0, 1).all()
    assert before.iloc[:100].isna().all().all()                    # 窗口不够的头几个月没有分位


def test_assess_uses_only_days_already_answered_and_spreads_them_out():
    x = np.tile(np.linspace(0, 1, 2000)[:, None], (1, 3))
    y = np.linspace(-0.01, 0.01, 2000)
    s = outlook.assess(x, y, 1500)
    assert s["k"] == outlook.K and s["index"].max() < 1500 and s["history"] == 1500          # 第 1500 天以后的一概不用
    gaps = np.diff(np.sort(s["index"]))
    assert gaps.min() >= outlook.GAP                                                         # 相邻几天只取一个
    assert s["index"][0] == 1499 and s["mean"] > s["base_mean"] and s["p_up"] == 1.0         # 最像的是紧挨着的前一天；这些日子的结果都偏高
    future = y.copy()
    future[1500:] = 99.0                                                                     # 后面的结果再离谱也不影响
    assert outlook.assess(x, future, 1500)["mean"] == s["mean"]
    assert outlook.assess(x, y, 1999, target=np.array([0.1, 0.1, 0.1]))["p_up"] == 0.0       # 也可以直接给"今天"的特征
    assert outlook.assess(x, y, 500) is None                                                 # 历史不够
    assert outlook.assess(x, y, 1500, target=np.array([0.5, np.nan, 0.5])) is None           # 今天的特征不全
    holes = y.copy()
    holes[:1450] = np.nan                                                                    # 有结果的日子太少
    assert outlook.assess(x, holes, 1500) is None


@pytest.mark.parametrize("t, p_up, expect", [(2.5, 0.60, "偏多"), (2.5, 0.53, "中性"), (1.9, 0.70, "中性"), (-2.5, 0.40, "偏空"), (-2.5, 0.47, "中性"), (-1.0, 0.30, "中性")])
def test_verdict_needs_both_a_clear_t_and_five_points(t, p_up, expect):
    assert outlook.verdict({"t": t, "p_up": p_up, "base_p": 0.50}) == expect
    assert outlook.verdict(None) is None


def test_walk_finds_a_planted_signal_and_stays_neutral_on_noise():
    walked = outlook.walk(history(signal=0.02), start=DAYS[900])
    rows = {r["label"]: r for r in outlook.evaluate(walked, (("全段", DAYS[0], "9999"),))}
    assert rows["偏多"]["days"] > 30 and rows["偏空"]["days"] > 30
    assert rows["偏多"]["mean"] > rows["全部"]["mean"] > rows["偏空"]["mean"] and rows["偏多"]["t"] > 3 and rows["偏空"]["t"] < -3
    assert rows["偏多"]["open_mean"] > rows["偏空"]["open_mean"] and rows["全部"]["t"] is None
    assert abs(sum(rows[k]["share"] for k in ("偏多", "中性", "偏空")) - 1) < 1e-9
    noise = outlook.walk(history(signal=0.0, seed=3), start=DAYS[900])
    share = (noise["label"] != "中性").mean()
    assert share < 0.15                                                                      # 没有规律时绝大多数日子给不出倾向
    assert outlook.evaluate(outlook.walk(history(), start="2099-01-01")) == []


def test_study_carries_the_rules_with_the_scores():
    s = outlook.study(history())
    assert s["as_of"] == DAYS[-1] and s["rules"] == {"k": 100, "gap": 5, "t": 2.0, "p": 0.05, "features": [outlook.LABELS[f] for f in outlook.FEATURES]}
    assert {r["segment"] for r in s["rows"]} <= {"2013-2022", "2023 年以后"} and s["days"] > 0


def test_compose_judges_today_from_an_estimate_or_from_the_database():
    mood = history()
    past, last = mood.iloc[:-1], mood.iloc[-1]
    estimate = dict(last.to_dict(), up_ratio=0.88, temperature=float("nan"))                 # 今天还没入库：用实时估算，温度现算
    view = outlook.compose(past, estimate, DAYS[-1], "2026-12-24", True, DAYS[-1] + " 15:00:03")
    assert view["available"] and view["estimated"] and view["final"] and view["for"] == "2026-12-24" and view["made_on"] == DAYS[-1]
    assert view["label"] == "偏多" and view["stats"]["k"] == 100 and view["stats"]["p_up"] > view["stats"]["base_p"]
    assert [f["key"] for f in view["features"]] == list(outlook.FEATURES) and view["features"][1]["value"] == "88%"
    assert abs(sum(view["near"]) - 1) < 1e-3 and abs(sum(view["base"]) - 1) < 1e-3 and len(view["near"]) == len(view["bins"]) == 8
    assert len(view["analogs"]) == 8 and all(a["day"] < DAYS[-1] for a in view["analogs"])
    assert [n["label"] for n in view["notes"]] == ["相似日", "读数", "热点"] and "记为偏多" in view["notes"][0]["text"] and "上涨占比 88%，高于其中" in view["notes"][1]["text"]
    settled = outlook.compose(mood, None, DAYS[-1], "2026-12-24", True, DAYS[-1] + " 15:00:03")     # 今天已经在库里：直接用库里的
    assert settled["available"] and not settled["estimated"] and settled["features"][1]["value"] == "{:.0%}".format(last["up_ratio"])
    low = outlook.compose(past, dict(estimate, up_ratio=0.12), DAYS[-1], "2026-12-24", False, DAYS[-1] + " 10:31:00")
    assert low["label"] == "偏空" and not low["final"] and "上涨占比 12%，低于其中" in low["notes"][1]["text"]


def test_compose_says_why_when_it_cannot_judge():
    mood = history()
    gone = outlook.compose(mood.iloc[:-1], dict(mood.iloc[-1].to_dict(), premium=float("nan"), temperature=float("nan")), DAYS[-1], "2026-12-24", True, "x")
    assert not gone["available"] and gone["reason"] == "今天的昨日涨停股今日还算不出来" and gone["features"][4]["pct"] is None
    short = history(n=500)
    assert outlook.compose(short, None, DAYS[-1], "2026-12-24", True, "x")["reason"].startswith("历史上可以比的日子还不够")
    assert outlook.compose(mood.iloc[:-1], None, DAYS[-1], "2026-12-24", True, "x")["reason"] == "还没有 {} 的盘面数据".format(DAYS[-1])


def test_notes_put_limit_downs_the_right_way_round():
    features = [{"key": "temperature", "label": "情绪温度", "value": "15 度", "pct": 0.02}, {"key": "limit_down", "label": "跌停家数", "value": "80 家", "pct": 0.03},
                {"key": "up_ratio", "label": "上涨占比", "value": "50%", "pct": 0.5}]
    stats = {"k": 100, "mean": -0.004, "p_up": 0.3, "since": "2011-01-04", "history": 3000, "base_mean": -0.001, "base_p": 0.46, "t": -2.6}
    notes = outlook.sentences("偏空", stats, features, 15.0)
    assert "跌停家数 80 家，比其中 97% 的日子都多" in notes[1]["text"] and "冰点" in notes[1]["text"] and "上涨占比" not in notes[1]["text"]
    assert notes[0]["text"] == ("历史上和今天最像的 100 个交易日里，第二天过半股票上涨的占 30%，个股涨跌幅中位数平均 −0.40%；"
                                "2011 年以来全部 3,000 个交易日是 46% 和 −0.10%。差别明显（t = −2.6），记为偏空。") and "情绪偏冷" in notes[2]["text"]
    calm = outlook.sentences("中性", dict(stats, t=0.3), features[2:], 50.0)
    assert "看不出倾向" in calm[0]["text"] and "常见范围" in calm[1]["text"]


def test_mood_days_round_trip_and_tail(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db")
    mood = history()
    assert outlook.load_mood(conn).empty
    saved = outlook.save_mood(conn, mood)
    back = outlook.load_mood(conn)
    assert saved == len(back) == mood["temperature"].notna().sum() and list(back.columns) == list(outlook.RAW)       # 温度还算不出来的头几个月不存
    pd.testing.assert_series_equal(back["median_ret"], mood["median_ret"].loc[back.index], check_names=False)
    changed = mood.copy()
    changed["up_ratio"] = 0.5
    assert outlook.save_mood(conn, changed.drop(columns=["intraday"]), tail=10) == 10                               # 只覆盖最后 10 天；没有的列存空
    again = outlook.load_mood(conn)
    assert (again["up_ratio"].iloc[-10:] == 0.5).all() and again["up_ratio"].iloc[-11] == mood["up_ratio"].iloc[-11] and again["intraday"].iloc[-10:].isna().all()


def test_only_a_final_judgment_is_recorded_once_and_later_scored(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db")
    mood = history()
    view = outlook.compose(mood.iloc[:-1], dict(mood.iloc[-1].to_dict(), up_ratio=0.88, temperature=float("nan")), DAYS[-2], DAYS[-1], False, DAYS[-2] + " 14:30:00")
    view["made_on"] = DAYS[-2]
    assert not outlook.record(conn, view, "2026-12-22 14:30:05", True)                                   # 盘中的不记
    assert not outlook.record(conn, {"available": False, "final": True, "for": DAYS[-1]}, "x", True)     # 给不出判断的不记
    assert outlook.record(conn, dict(view, final=True), "2026-12-22 15:01:00", True)
    assert not outlook.record(conn, dict(view, final=True, label="偏空"), "2026-12-22 19:00:00", True)   # 记过就不改
    row = outlook.recorded(conn)[0]
    assert (row["for"], row["made_on"], row["label"], row["timely"], row["actual"]) == (DAYS[-1], DAYS[-2], "偏多", 1, None)
    assert outlook.settle(conn) == 0                                                                     # 目标日的行情还没到
    outlook.save_mood(conn, mood)
    assert outlook.settle(conn) == 1 and outlook.settle(conn) == 0
    row = outlook.recorded(conn)[0]
    assert row["actual"] == pytest.approx(mood["median_ret"].iloc[-1]) and row["actual_up"] == pytest.approx(mood["up_ratio"].iloc[-1]) and row["actual_open"] == pytest.approx(mood["intraday"].iloc[-1])


def test_digest_counts_what_came_after_the_close():
    news = [{"time": "2026-12-24 16:10:00", "key": True, "tone": 2}, {"time": "2026-12-24 15:30:00", "key": True, "tone": -1}, {"time": "2026-12-24 15:20:00", "key": False, "tone": 3},
            {"time": "2026-12-24 14:00:00", "key": True, "tone": 5}]
    d = outlook.digest(news, "2026-12-24 15:00:00", [("机器人", 6, 3.0), ("算力", 4, float("nan"))])
    assert (d["count"], d["key"], d["pos"], d["neg"]) == (3, 2, 1, 1)
    assert d["text"] == "12-24 15:00 以来共 3 条快讯，其中重要的 2 条：按关键词偏多 1 条、偏空 1 条。近 3 小时被反复提到的题材：机器人（6 条）、算力（4 条）。"
    assert outlook.digest([], "2026-12-24 15:00:00")["text"] == "12-24 15:00 以来共 0 条快讯，其中重要的 0 条。"
    raw = [{"time": "2026-12-24 15:10:00", "importance": 3, "tone": -2}, {"time": "2026-12-24 15:11:00", "importance": 2, "tone": 4}]      # 采集进程里的原始快讯：只有重要度
    assert (outlook.digest(raw, "2026-12-24 15:00:00")["key"], outlook.digest(raw, "2026-12-24 15:00:00")["neg"]) == (1, 1)


def test_following_day_comes_from_the_calendar_or_the_next_weekday():
    calendar = ["2026-12-23", "2026-12-24", "2026-12-28"]
    assert outlook.following(calendar, "2026-12-24") == "2026-12-28" and outlook.following(calendar, "2026-12-22") == "2026-12-23"
    assert outlook.following(calendar, "2026-12-31") == "2027-01-01" and outlook.following(calendar, "2027-01-01") == "2027-01-04"       # 日历没排到：下一个工作日
    assert outlook.signed(0.0012) == "+0.12%" and outlook.signed(-0.0035) == "−0.35%" and outlook.signed(0.00001) == "0.00%" and outlook.signed(None) == "—"


def test_temperature_and_day_moves_follow_the_mood_rules():
    mood = history()
    again = moods.temperature(mood)
    pd.testing.assert_series_equal(again, mood["temperature"], check_names=False)
    assert again.iloc[:100].isna().all() and again.iloc[-1] == pytest.approx(again.iloc[-1]) and 0 <= again.iloc[-1] <= 100
    close = np.array([[10.0, 20.0, 5.0], [11.0, 19.0, 5.0]])
    panel = Panel(["d1", "d2"], ["600001", "000001", "300001"], {"open": np.array([[10.0, 20.0, 5.0], [10.0, 20.0, 0.0]]), "close": close}, np.ones((2, 3), bool))
    moves = moods.day_moves(panel, {"ok": np.array([[True, True, True], [True, True, True]])})
    assert moves.tolist() == pytest.approx([0.0, (0.1 - 0.05) / 2])                                      # 没有开盘价的不算


def quotes(day, clock, rows):
    frame = pd.DataFrame([(s, name, price, 10.0, opened, high, min(price, opened), 11.0, 9.0, 1e8, "{} {}".format(day, clock)) for s, name, price, opened, high in rows],
                         columns=live.QUOTE_COLUMNS).set_index("symbol")
    frame["pct"] = frame["price"] / frame["prev"] - 1
    return frame


def test_board_estimates_today_from_quotes():
    board = live.Board.__new__(live.Board)
    board.streak, board.amount20 = {"600001": 2, "600002": 1, "600003": 1, "000001": 0, "000002": 0}, 2.5e8
    q = quotes("2026-12-24", "15:00:02", [("600001", "甲", 11.0, 10.5, 11.0), ("600002", "乙", 10.5, 10.0, 11.0), ("600003", "丙", 9.0, 10.0, 10.2),
                                          ("000001", "丁", 10.2, 10.0, 10.4), ("000002", "ST戊", 9.0, 9.5, 9.6)])
    t = board.today(q)
    assert (t["limit_up"], t["broken"], t["limit_down"]) == (1.0, 1.0, 1.0) and t["seal_rate"] == 0.5          # ST 不计：只剩 4 只
    assert t["up_ratio"] == 0.75 and t["median_ret"] == pytest.approx(0.035) and t["height"] == 3.0 and t["chain"] == 1.0
    assert t["premium"] == pytest.approx((0.10 + 0.05 - 0.10) / 3) and t["turnover"] == pytest.approx(5e8 / 2.5e8) and t["amount"] == 5e8      # 成交额含 ST
    assert t["intraday"] == pytest.approx(np.median([11 / 10.5 - 1, 0.05, -0.1, 0.02])) and t["temperature"] != t["temperature"]


def test_live_judges_after_quotes_and_records_the_close(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db")
    mood = history()
    today = dict(mood.iloc[-1].to_dict(), up_ratio=0.88, temperature=float("nan"))
    board = SimpleNamespace(mood_days=mood.iloc[:-1], calendar=DAYS + ["2026-12-24"], built="b1", today=lambda q: today, last_date=DAYS[-2])
    lv = live.Live.__new__(live.Live)
    lv.conn, lv.board = conn, board
    q = quotes(DAYS[-1], "10:31:00", [("600001", "甲", 10.5, 10.0, 10.6)])
    lv._outlook(q)
    assert lv.outlook_view["label"] == "偏多" and not lv.outlook_view["final"] and lv.outlook_view["for"] == "2026-12-24" and outlook.recorded(conn) == []
    first = lv.outlook_view
    lv._outlook(q)
    assert lv.outlook_view is first                                                                      # 报价没变：不重算
    lv._outlook(quotes(DAYS[-1], "15:00:03", [("600001", "甲", 10.5, 10.0, 10.6)]))
    assert lv.outlook_view["final"] and [(r["for"], r["label"], r["timely"]) for r in outlook.recorded(conn)] == [("2026-12-24", "偏多", 0)]      # 现在早已过了那天开盘：算补录
    board.mood_days = mood.iloc[:-3]                                                                     # 库落后两天：不硬算
    lv._outlook(quotes(DAYS[-1], "15:00:09", [("600001", "甲", 10.5, 10.0, 10.6)]))
    assert not lv.outlook_view["available"] and "缺 {}、{} 的行情".format(DAYS[-3][5:], DAYS[-2][5:]) in lv.outlook_view["reason"]
    board.mood_days = None
    lv._outlook(quotes(DAYS[-1], "15:00:12", [("600001", "甲", 10.5, 10.0, 10.6)]))
    assert "python -m q_platform.sentiment outlook" in lv.outlook_view["reason"]
    board.mood_days, board.today = mood.iloc[:-1], lambda q: 1 / 0                                       # 出错：保留上一份，不抛出
    kept = lv.outlook_view
    lv._outlook(quotes(DAYS[-1], "15:00:15", [("600001", "甲", 10.5, 10.0, 10.6)]))
    assert lv.outlook_view is kept
