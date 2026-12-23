"""总览页"归纳"的测试：给定汇总数字，检查写出来的句子和序列。不访问网络、不读库。"""

from datetime import date
from types import SimpleNamespace

import pytest

from q_platform.sentiment import brief, live

INDUSTRIES = [("石油石化", 0.0139, 0.027, 0.022), ("银行", 0.0124, 0.006, -0.043), ("煤炭", -0.0010, 0.014, 0.032), ("食品饮料", -0.0014, -0.010, -0.020),
              ("医药生物", -0.0110, -0.004, 0.010), ("机械设备", -0.0242, -0.015, 0.077), ("电子", -0.0316, -0.022, 0.034), ("通信", -0.0340, -0.006, 0.055)]
DAYS = ["2026-11-%02d" % d for d in range(2, 22)]                      # 20 个"交易日"，只当标签用


def snap(**changes):
    s = {"day": "2026-12-23", "base_day": "2026-12-22", "quote_time": "2026-12-23 15:00:03", "fresh": True, "gap_days": [],
         "market": {"count": 5224, "up": 695, "down": 4480, "flat": 49, "pct": -0.0107, "median": -0.0239, "amount": 1.31e12, "prev_amount": 1.36e12,
                    "avg_amount": 1.40e12, "limit_up": 32, "limit_down": 25},
         "groups": {"industry": [{"id": i, "name": n, "pct": p, "up": 3, "count": 40, "ret5": a, "ret20": b} for i, (n, p, a, b) in enumerate(INDUSTRIES)]
                    + [{"id": 9, "name": "未分类", "pct": 0.5, "up": 1, "count": 1, "ret5": 0.9, "ret20": 0.9}],
                    "board": [{"name": "沪市主板", "pct": -0.0021}, {"name": "深市主板", "pct": -0.0134}, {"name": "创业板", "pct": -0.027}, {"name": "科创板", "pct": -0.0293}],
                    "size": [{"name": "大盘 · 前 300", "pct": -0.0032}, {"name": "中盘 · 301~800", "pct": -0.0168}, {"name": "微盘 · 3800 名以后", "pct": -0.0277}]},
         "rotation": {"dates": DAYS, "market": [0.01, -0.01] * 8 + [0.0, 0.02, -0.005, -0.0107]}}
    s.update(changes)
    return s


MOOD = {"dates": DAYS[:-1] + ["2026-12-22"], "temperature": [35.0] + [50.0] * 17 + [58.0, 62.0], "limit_up": [40.0] * 15 + [60.0] * 5, "limit_down": [5.0] * 20,
        "amount": [1.0e12] * 15 + [1.5e12] * 5}
HOT = [{"name": "固态电池", "pct": 0.032, "limits": 5}, {"name": "机器人", "pct": 0.021, "limits": 0}, {"name": "白酒", "pct": -0.01, "limits": 0}]


def texts(items):
    return {x["label"]: x["text"] for x in items}


def test_percent_format_matches_the_page():
    assert [brief.pct(x) for x in (0.0139, -0.0107, 0.00001, -0.00001, None, float("nan"))] == ["+1.39%", "−1.07%", "0.00%", "0.00%", "—", "—"]
    assert brief.pct(0.0766, 1) == "+7.7%" and brief.pct(-0.04, 0) == "−4%"


def test_today_reads_like_a_market_wrap_and_states_only_facts():
    t = texts(brief.today(snap(), {"broken": 23}, HOT, MOOD))
    assert t["涨跌"] == "普跌：695 只上涨、4,480 只下跌，个股涨跌中位数 −2.39%。涨停 32 家、跌停 25 家，炸板 23 家。"
    assert t["风格"] == "权重股强于多数个股：按流通市值加权 −1.07%，中位数只有 −2.39%；大盘股 −0.32%，微盘股 −2.77%。"
    assert t["板块"] == "沪市主板最抗跌（−0.21%），科创板最弱（−2.93%）。"
    assert t["行业"] == "8 个申万一级行业里 2 个上涨。领涨：石油石化 +1.39%、银行 +1.24%、煤炭 −0.10%；领跌：通信 −3.40%、电子 −3.16%、机械设备 −2.42%。"
    assert t["量能"] == "两市成交 1.31 万亿，比上一个交易日缩小 4%，是此前 20 日均值的 94%。"
    assert t["情绪"] == "12-22 收盘情绪 62 度（活跃），前一天 58 度；近 20 个交易日在 35 到 62 度之间。"
    assert t["题材"] == "实时题材里涨幅靠前的是 固态电池 +3.20%（5 只涨停）、机器人 +2.10%。"
    assert list(t) == ["涨跌", "风格", "板块", "行业", "量能", "情绪", "题材"]
    assert not any(word in "".join(t.values()) for word in ("建议", "买入", "卖出", "应该"))


def test_today_adapts_its_wording_and_drops_what_it_cannot_say():
    up = snap(market=dict(snap()["market"], up=4400, down=700, pct=0.004, median=0.021, prev_amount=None, avg_amount=None), quote_time="2026-12-23 10:30:00")
    up["groups"]["board"] = [{"name": "创业板", "pct": 0.03}, {"name": "沪市主板", "pct": 0.004}]
    up["groups"]["industry"] = [dict(x, pct=abs(x["pct"])) for x in up["groups"]["industry"]]
    t = texts(brief.today(up))
    assert t["涨跌"].startswith("普涨：4,400 只上涨") and "炸板" not in t["涨跌"]
    assert t["风格"].startswith("多数个股强于权重股：中位数 +2.10%，按流通市值加权只有 +0.40%")
    assert t["板块"] == "创业板最强（+3.00%），沪市主板涨得最少（+0.40%）。"
    assert "全部上涨" in t["行业"] and "涨得最少：煤炭 +0.10%" in t["行业"] and "未分类" not in t["行业"]
    assert t["量能"] == "截至 10:30 两市成交 1.31 万亿（盘中累计，收盘后再和前几天比）。"
    assert "情绪" not in t and "题材" not in t                                   # 没有情绪序列、没有上涨的题材：这两句不写
    flat = snap(market=dict(snap()["market"], up=2600, down=2500, pct=-0.001, median=0.001))
    assert texts(brief.today(flat))["涨跌"].startswith("涨跌互现") and texts(brief.today(flat))["风格"].startswith("大小盘同步")
    assert brief.today(snap(market=dict(snap()["market"], count=0))) == []


def test_index_returns_follow_the_same_calendar_rules_as_the_groups():
    live_rows = [{"code": "sh000001", "name": "上证指数", "pct": -0.01}, {"code": "sz399006", "name": "创业板指", "pct": 0.02}, {"code": "sh000688", "name": "科创50", "pct": 0.0}]
    close = [100.0 * 1.01 ** i for i in range(21)]
    tails = {"000001": {"dates": DAYS + ["2026-12-22"], "close": close}, "399006": {"dates": DAYS + ["2026-12-21"], "close": close}}   # 创业板指的库落后一天
    rows = {x["name"]: x for x in brief.index_returns(live_rows, tails, snap())}
    assert rows["上证指数"]["ret5"] == pytest.approx(1.01 ** 4 * 0.99 - 1) and rows["上证指数"]["ret20"] == pytest.approx(1.01 ** 19 * 0.99 - 1)
    assert rows["创业板指"]["ret5"] is None and rows["科创50"]["ret20"] is None and rows["创业板指"]["pct"] == 0.02
    stored = {x["name"]: x for x in brief.index_returns(live_rows, tails, snap(fresh=False, day="2026-12-22"))}
    assert stored["上证指数"]["ret5"] == pytest.approx(1.01 ** 5 - 1) and stored["上证指数"]["ret20"] == pytest.approx(1.01 ** 20 - 1)   # 今天已入库：不重复计入
    assert brief.index_returns(live_rows, tails, snap(gap_days=["2026-12-22"]))[0]["ret5"] is None


def test_recent_gives_sentences_and_series():
    table = [{"name": "上证指数", "pct": -0.007, "ret5": -0.012, "ret20": 0.031}, {"name": "创业板指", "pct": -0.025, "ret5": -0.03, "ret20": 0.084},
             {"name": "科创50", "pct": -0.027, "ret5": None, "ret20": None}]
    r = brief.recent(snap(), MOOD, table)
    t = texts(r["notes"])
    five = 0.99 * 1.0 * 1.02 * 0.995 * 0.9893 - 1
    assert r["ret5"] == pytest.approx(five) and r["ret20"] == pytest.approx((1.01 * 0.99) ** 8 * 1.02 * 0.995 * 0.9893 - 1)
    assert t["走势"] == "近 5 个交易日全市场（流通市值加权）{}，近 20 日 {}；20 天里 9 天上涨。".format(brief.pct(r["ret5"]), brief.pct(r["ret20"]))
    assert t["指数"] == "近 20 日创业板指最强（+8.4%），上证指数最弱（+3.1%）；近 5 日分别是 −3.0% 和 −1.2%。"
    assert t["行业"] == "近 20 日领涨的行业是 机械设备 +7.7%、通信 +5.5%、电子 +3.4%，领跌的是 银行 −4.3%、食品饮料 −2.0%、医药生物 +1.0%；近 5 日领涨 石油石化 +2.7%、煤炭 +1.4%、银行 +0.6%，领跌 电子 −2.2%、机械设备 −1.5%、食品饮料 −1.0%。"
    assert t["情绪量能"] == "情绪温度 20 个交易日前 35 度，最近 62 度；近 5 日日均成交 1.50 万亿，比此前 15 日均值高 50%；近 5 日日均涨停 60 家，此前 40 家。"
    assert r["dates"] == DAYS and len(r["cumulative"]) == 20 and r["cumulative"][0] == 0.01 and r["cumulative"][-1] == pytest.approx(r["ret20"], abs=1e-5)
    assert r["leaders"]["ret5"]["top"][0] == ["石油石化", 0.027] and r["mood"]["dates"][-1] == "2026-12-22" and r["indices"] == table


def test_recent_leaves_blanks_when_days_are_missing():
    gap = snap(gap_days=["2026-12-22"])
    gap["rotation"] = {"dates": DAYS, "market": [0.01] * 18 + [None, -0.01]}
    gap["groups"]["industry"] = [dict(x, ret5=None, ret20=None) for x in gap["groups"]["industry"]]
    r = brief.recent(gap, None, [{"name": "上证指数", "pct": -0.007, "ret5": None, "ret20": None}])
    assert r["ret5"] is None and r["ret20"] is None and r["leaders"] == {} and r["mood"]["temperature"] == []
    assert texts(r["notes"]) == {"走势": "近 20 个交易日里有 1 天的行情还没入库，累计涨跌暂时算不了；有数据的 19 天里 18 天上涨。"}
    assert r["cumulative"][-2] == r["cumulative"][-3]                           # 缺的那天按不变画


def test_build_and_the_live_view_carry_everything_the_page_needs():
    out = brief.build(snap(), {"broken": 23}, HOT, MOOD, [{"code": "sh000001", "name": "上证指数", "pct": -0.007}], {})
    assert set(out) == {"day", "quote_time", "base_day", "gap_days", "today", "recent", "industries"}
    assert [x["name"] for x in out["industries"]][:2] == ["石油石化", "银行"] and out["industries"][-1] == {"id": 7, "name": "通信", "pct": -0.034, "up": 3, "count": 40}
    assert len(out["industries"]) == 8                                           # 未分类不列

    lv = live.Live.__new__(live.Live)
    lv.pulse, lv.board = {"broken": 23}, SimpleNamespace(day=date(2026, 12, 23), mood_tail=MOOD, index_tail={})
    lv.feed = SimpleNamespace(indices=[{"code": "sh000001", "name": "上证指数", "pct": -0.007}])
    assert lv._brief(HOT) is None                                                # 还没有全市场汇总
    lv.atlas_view = snap()
    assert lv._brief(HOT)["today"][0]["label"] == "涨跌"
    lv.atlas_view = {"broken": True}                                             # 出错不影响别的内容
    assert lv._brief(HOT) is None
