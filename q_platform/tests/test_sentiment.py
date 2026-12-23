"""情绪、题材与消息面测试：构造的小数据，不访问网络。"""

from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from q_platform.data.reference import SHANGHAI
from q_platform.sentiment import daily, groups, industry, model, mood, store
from q_platform.universe.pool import Panel
from tests.test_factors import make_panel


def panel_of(returns, present=None, highs=None):
    base = make_panel(returns, present=present)
    v = dict(base.values)
    close = v["close"].astype(float)
    prev = np.vstack([np.full((1, close.shape[1]), 10.0), pd.DataFrame(close).ffill().to_numpy()[:-1]])
    v["high"] = np.fmax(v["open"], v["close"]) if highs is None else np.where(np.isnan(highs), np.fmax(v["open"], v["close"]), highs)
    v["up_limit"], v["down_limit"] = prev * 1.1, prev * 0.9
    v["st_like"], v["days_listed"] = np.zeros(close.shape), np.full(close.shape, 999.0)
    return Panel(base.dates, base.symbols, v, base.present)


def test_limit_flags_streak_and_broken_board():
    r = np.zeros((6, 4))
    r[1:4, 0] = 0.1                                                # 三连板
    r[1, 1] = r[3, 1] = 0.1                                        # 涨停、停牌一天、再涨停：连板不断
    present = np.ones((6, 4), bool)
    present[2, 1] = False
    highs = np.full((6, 4), np.nan)
    highs[2, 2] = 11.0                                             # 触板没封住
    f = mood.limit_flags(panel_of(r, present, highs))
    assert list(f["streak"][:, 0]) == [0, 1, 2, 3, 0, 0]
    assert f["streak"][3, 1] == 2
    assert f["broken"][2, 2] and not f["up"][2, 2]


def test_mood_and_heat_use_only_past_data():
    rng = np.random.default_rng(0)
    r = rng.normal(0, 0.03, (330, 48)).clip(-0.1, 0.1)
    other = r.copy()
    other[301:] = -other[301:]
    group = np.tile(np.repeat(np.arange(4), 12), (330, 1))
    out = []
    for x in (r, other):
        p = panel_of(x)
        f = mood.limit_flags(p)
        g = groups.features(p, f, group, 4)
        out.append((mood.mood(p, f)["temperature"], g["heat"], model.design(g, mood.mood(p, f)["temperature"].to_numpy())))
    a, b = out
    pd.testing.assert_series_equal(a[0].iloc[:301], b[0].iloc[:301])
    np.testing.assert_allclose(a[1][:301], b[1][:301])
    np.testing.assert_allclose(a[2][:301], b[2][:301])
    assert a[0].iloc[-1] == a[0].iloc[-1] and 0 <= a[0].iloc[-1] <= 100


def test_overlapping_theme_features_match_plain_groups():
    rng = np.random.default_rng(1)
    p = panel_of(rng.normal(0, 0.02, (90, 30)))
    f = mood.limit_flags(p)
    group = np.tile(np.repeat(np.arange(3), 10), (90, 1))
    matrix, keys = groups.member_matrix({str(k): [s for i, s in enumerate(p.symbols) if i // 10 == k] for k in range(3)}, p.symbols)
    a, b = groups.features(p, f, group, 3), groups.theme_features(p, f, matrix)
    for k in ("ret1", "ret5", "ret20", "surge", "limit_share"):
        np.testing.assert_allclose(a[k], b[k], rtol=1e-4, atol=1e-6, equal_nan=True)


def test_industry_matrix_is_point_in_time():
    rows = [("600000", "2020-01-01", "110101"), ("600000", "2020-01-08", "220101"), ("600001", "2020-01-06", "110102")]
    g, codes = groups.industry_matrix(rows, ["2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08"], ["600000", "600001", "600002"])
    assert codes == ["1101", "2201"]
    assert g[:, 0].tolist() == [0, 0, 0, 1] and g[:, 1].tolist() == [-1, 0, 0, 0] and (g[:, 2] == -1).all()


def test_logistic_fit_recovers_signal_and_model_file_is_current():
    rng = np.random.default_rng(2)
    x = rng.normal(size=(20000, 2))
    y = (rng.random(20000) < 1 / (1 + np.exp(1.0 - 0.8 * x[:, 0]))).astype(float)
    w = model.fit(x, y)
    np.testing.assert_allclose(w, [-1.0, 0.8, 0.0], atol=0.07)
    assert len(model.load()) == len(model.NAMES) + 1


def member(code, name, symbol, precise="0"):
    return {"NEW_BOARD_CODE": code, "BOARD_NAME": name, "SECURITY_CODE": symbol, "IS_PRECISE": precise, "SELECTED_BOARD_REASON": "理由"}


def test_theme_membership_is_kept_as_intervals(tmp_path):
    conn = store.connect(str(tmp_path / "s.db"))
    big = [member("BK%04d" % (i // 100), "题材%d" % (i // 100), "%06d" % (600000 + i)) for i in range(1500)]
    store.record_members(conn, big, "2026-12-21")
    store.record_members(conn, big[1:] + [member("BK0000", "题材0", "300001")], "2026-12-23")
    assert "600000" in store.members_on(conn, "2026-12-22")[1]["BK0000"]            # 22 日只能用 21 日的快照
    after = store.members_on(conn, "2026-12-23")[1]["BK0000"]
    assert "600000" not in after and "300001" in after
    assert store.members_on(conn, "2026-12-20") == (None, {}, {})                   # 第一次快照之前没有数据，不倒填
    with pytest.raises(ValueError, match="拒绝入库"):
        store.record_members(conn, big[:10], "2026-12-24")


@pytest.mark.parametrize("name, kind", [("人形机器人", "theme"), ("算力概念", "theme"), ("融资融券", "other"), ("昨日连板", "other"), ("机构重仓", "other"),
                                        ("北京板块", "region"), ("半导体", "industry"), ("固态电池", "theme"), ("2026三季报预增", "other"), ("养老金", "other"), ("趋势股", "other"),
                                        ("半导体Ⅲ", "industry"), ("商业航天", "theme"), ("光通信模块", "theme"), ("参股银行", "other")])
def test_board_kinds(name, kind):
    assert store.board_kind(name, "BK1", ["半导体"]) == kind


def test_news_are_deduplicated_across_sources_and_keep_first_seen(tmp_path):
    conn = store.connect(str(tmp_path / "n.db"))

    def broken(_ak):
        raise ConnectionError("x")

    got = store.collect_news(conn, None, {
        "甲": lambda _: [("固态电池量产", "【固态电池量产】某公司宣布，固态电池进入量产。", "2026-12-22 09:00:00")],
        "乙": lambda _: [("", "财联社12月22日电，某公司宣布，固态电池进入量产。", "2026-12-22 09:01:00"), ("", "", "2026-12-22 09:01:00")],
        "丙": broken})
    assert got["甲"] == 1 and got["乙"] == 0 and got["丙"].startswith("失败")
    assert conn.execute("SELECT source, title FROM news").fetchall() == [("甲", "固态电池量产")]


def test_related_news_needs_title_or_leader():
    news = [("2026-12-22 10:00", "某公司成立", "经营范围含软件开发"), ("2026-12-22 09:00", "软件开发板块走强", ""), ("2026-12-22 08:00", "公告", "拓尔思签订合同"),
            ("2026-12-22 07:00", "公告", "拓尔思签订合同")]
    n, hits = daily.related_news(news, "软件开发", ["拓尔思"])
    assert n == 2 and hits[0][1] == "软件开发板块走强"


def test_themes_of_one_story_are_merged():
    m = np.zeros((4, 40), bool)
    m[0, :10], m[1, 2:12], m[2, 9:30], m[3, 30:40] = True, True, True, True       # 1 与 0 成分重叠；2 与 0 只共享第 9 只
    up = np.zeros(40, bool)
    assert daily.main_lines([0, 1, 2, 3], m, up, 3) == [(0, [1]), (2, []), (3, [])]
    m[2, 8] = True
    up[[8, 9]] = True                                                            # 当天涨停的是同一批：算同一主线
    assert daily.main_lines([0, 1, 2, 3], m, up, 2) == [(0, [1, 2]), (3, [])]
    move = np.random.default_rng(0).normal(size=(60, 4))
    move[:, 3] = move[:, 0] + 0.1 * move[:, 3]                                   # 走势同步
    assert daily.main_lines([0, 1, 2, 3], m, up, 2, moves=move) == [(0, [1, 2, 3])]


def test_predictions_are_frozen_once_and_marked_late(tmp_path):
    conn = store.connect(str(tmp_path / "p.db"))
    frame = pd.DataFrame([{"key": "BK1", "name": "甲", "p": 0.3, "heat": 90.0, "ret1": 0.02, "limits": 3}])
    result = {"day": "2026-12-21", "for": "2026-12-22", "groups": {"theme": frame}}
    at = lambda t: datetime.fromisoformat(t).replace(tzinfo=SHANGHAI)  # noqa: E731
    assert daily.freeze(conn, result, at("2026-12-22T09:20:00")) == 1
    assert daily.freeze(conn, {**result, "groups": {"theme": frame.assign(key="BK2")}}, at("2026-12-22T10:00:00")) == 0
    assert conn.execute("SELECT key, timely FROM predictions").fetchall() == [("BK1", 0)]
    daily.freeze(conn, {**result, "for": "2026-12-23"}, at("2026-12-22T20:00:00"))
    assert conn.execute("SELECT timely FROM predictions WHERE made_for = '2026-12-23'").fetchone() == (1,)


def test_industry_table_rejects_broken_files(tmp_path):
    conn = store.connect(str(tmp_path / "i.db"))
    names = pd.DataFrame({"行业代码": ["110000", "110100"], "一级行业名称": "农林牧渔", "二级行业名称": [None, "种植业"], "三级行业名称": None})
    with pytest.raises(ValueError, match="异常"):
        industry.store(conn, pd.DataFrame({"股票代码": ["1"], "计入日期": ["x"], "行业代码": ["y"]}), names)
    good = pd.DataFrame({"股票代码": [str(i) for i in range(1, 5201)], "计入日期": "2020-01-01 00:00:00", "行业代码": "110101"})
    assert industry.store(conn, good, names)["stocks"] == 5200 and industry.level2_names(conn) == {"1101": "种植业"}


def test_hot_ranks_come_from_the_rank_endpoint_only_and_names_from_our_own_data(tmp_path, monkeypatch):
    import sqlite3

    import requests

    calls = []

    class Answer:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": self.data}

    def post(url, json=None, timeout=None):
        calls.append((url, json["pageSize"], timeout))
        return Answer([{"sc": "SZ000158", "rk": 1}, {"sc": "SH600519", "rk": 2}, {"sc": "SZ300750", "rk": 3}])

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("不该再向 push2 取简称和价格"))
    assert store.fetch_hot() == [(1, "000158"), (2, "600519"), (3, "300750")]
    assert calls == [(store.HOT_URL, 100, 15.0)]

    market = tmp_path / "market.db"
    raw = sqlite3.connect(market)
    raw.execute("CREATE TABLE instruments (symbol TEXT PRIMARY KEY, name TEXT, asset_type TEXT)")
    raw.executemany("INSERT INTO instruments VALUES (?,?,?)", [("000158", "常山 北明", "stock"), ("600519", "贵州茅台", "stock"), ("510300", "沪深300ETF", "etf")])
    raw.commit()
    raw.close()
    names = store.stock_names(market)
    assert names == {"000158": "常山北明", "600519": "贵州茅台"} and store.stock_names(tmp_path / "none.db") == {}

    conn = store.connect(str(tmp_path / "h.db"))
    monkeypatch.setattr(store, "now", lambda: datetime(2026, 12, 23, 15, 30, tzinfo=SHANGHAI))
    assert store.collect_hot(conn, names) == 3
    assert conn.execute("SELECT rank, symbol, name FROM hot_stocks ORDER BY rank").fetchall() == [
        (1, "000158", "常山北明"), (2, "600519", "贵州茅台"), (3, "300750", None)]             # 查不到简称就留空
    monkeypatch.setattr(store, "now", lambda: datetime(2026, 12, 23, 16, 0, tzinfo=SHANGHAI))
    assert store.collect_hot(conn, {}, lambda: [(1, "600519"), (2, "000001")]) == 2          # 没给简称：沿用以前采到过的
    assert conn.execute("SELECT rank, symbol, name FROM hot_stocks WHERE taken_at = '2026-12-23 16:00:00' ORDER BY rank").fetchall() == [
        (1, "600519", "贵州茅台"), (2, "000001", None)]

    monkeypatch.setattr(requests, "post", lambda *a, **k: Answer([]))
    with pytest.raises(ValueError, match="人气榜"):
        store.fetch_hot()
