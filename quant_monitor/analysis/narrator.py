"""把结构化的复盘 / 展望数据写成文字。

``Narrator`` 是预留给大模型的接口：默认的 ``RuleNarrator`` 用模板拼句子，离线可用、
结果可复现。以后想接入大模型（例如 Claude API）时：

1. 新建一个实现了 ``Narrator`` 三个方法的类，把传入的 dict 序列化后作为提示词上下文；
2. 在 ``build_narrator`` 里按 ``settings.narrator`` 的取值注册它；
3. API Key 只能从环境变量读取，调用失败时应退回 ``RuleNarrator`` 的结果。

文字只是对数据的转述，不构成投资建议。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Mapping, Optional, Sequence

from quant_monitor.config import Settings


def format_amount(value: Optional[float]) -> str:
    """元 -> ``1.71 万亿`` / ``8520 亿`` / ``3.2 亿`` / ``4500 万``。"""

    if value is None:
        return "—"
    if abs(value) >= 1e12:
        return "{:.2f} 万亿".format(value / 1e12)
    if abs(value) >= 1e10:
        return "{:.0f} 亿".format(value / 1e8)
    if abs(value) >= 1e8:
        return "{:.1f} 亿".format(value / 1e8)
    return "{:.0f} 万".format(value / 1e4)


def _pct(value: float) -> str:
    return "{:+.2f}%".format(value)


class Narrator(ABC):
    @abstractmethod
    def review_summary(self, review: Mapping[str, Any]) -> Dict[str, Any]:
        """返回 ``{"headline": str, "paragraphs": [str], "tags": [str]}``。"""

    @abstractmethod
    def market_outlook_summary(self, outlook: Mapping[str, Any], review: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """返回 ``{"headline": str, "scenarios": [str], "watch": [str]}``。"""

    @abstractmethod
    def stock_outlook_summary(self, name: str, outlook: Mapping[str, Any]) -> str:
        """一句话个股展望。"""


class RuleNarrator(Narrator):
    """基于模板的文字生成器。"""

    def review_summary(self, review: Mapping[str, Any]) -> Dict[str, Any]:
        paragraphs: List[str] = []
        tags: List[str] = []
        headline_parts: List[str] = []

        indices = [item for item in review.get("indices", []) if item.get("pct_change") is not None]
        if indices:
            main = indices[:3]
            ups = sum(1 for item in main if item["pct_change"] > 0)
            mood = "集体收涨" if ups == len(main) else "集体收跌" if ups == 0 else "涨跌互现"
            detail = "、".join("{} {}".format(item["name"], _pct(item["pct_change"])) for item in main)
            paragraphs.append("主要指数{}：{}。".format(mood, detail))
            headline_parts.append("指数{}，{}{}".format(mood, main[0]["name"], _pct(main[0]["pct_change"])))

        turnover = review.get("turnover") or {}
        if turnover.get("amount"):
            text = "{}成交 {}".format(turnover.get("label", "全市场"), format_amount(turnover["amount"]))
            change = turnover.get("change_pct")
            if change is not None:
                word = "放量" if change > 0 else "缩量"
                text += "，较上一交易日{} {:.1f}%".format(word, abs(change))
                if abs(change) >= 8:
                    tags.append("明显" + word)
                elif abs(change) >= 3:
                    tags.append(word)
            paragraphs.append(text + "。")

        breadth = review.get("breadth")
        if breadth:
            ratio = breadth["up_ratio"]
            effect = "赚钱效应较好" if ratio >= 0.6 else "赚钱效应较差" if ratio <= 0.4 else "个股分化"
            tags.append("普涨" if ratio >= 0.7 else "普跌" if ratio <= 0.3 else "涨多跌少" if ratio > 0.5 else "跌多涨少")
            paragraphs.append(
                "个股上涨 {} 家、下跌 {} 家，涨跌中位数 {}，{}。".format(
                    breadth["up"], breadth["down"], _pct(breadth["median_pct"]), effect
                )
            )
            headline_parts.append("{} 涨 {} 跌".format(breadth["up"], breadth["down"]))

        limit = review.get("limit")
        sentiment = review.get("sentiment")
        if limit:
            text = "涨停 {} 家、跌停 {} 家".format(limit["up_count"], limit["down_count"])
            if limit.get("seal_rate") is not None:
                text += "，封板率 {:.0f}%".format(limit["seal_rate"] * 100)
            if limit.get("max_boards", 0) >= 2:
                leaders = [s["name"] for s in limit["ladder"][0]["stocks"][:2]]
                text += "；最高 {} 连板（{}）".format(limit["max_boards"], "、".join(leaders))
            previous = limit.get("prev_performance")
            if previous and previous.get("avg_pct") is not None:
                text += "；昨日涨停股今日平均 {}".format(_pct(previous["avg_pct"]))
            paragraphs.append(text + "。")
            hot = [item["name"] for item in limit.get("industries", [])[:3]]
            if hot:
                paragraphs.append("涨停集中在 {}。".format("、".join(hot)))
        if sentiment:
            tags.append("情绪" + sentiment["label"])
            headline_parts.append("情绪{}（{:.0f}）".format(sentiment["label"], sentiment["score"]))

        industry = (review.get("sectors") or {}).get("industry") or {}
        if industry.get("top"):
            top = "、".join("{}（{}）".format(s["name"], _pct(s["pct_change"])) for s in industry["top"][:3])
            bottom = "、".join("{}（{}）".format(s["name"], _pct(s["pct_change"])) for s in industry["bottom"][:3])
            # 普涨 / 普跌的日子里，垫底（或居前）的板块方向与“领跌 / 领涨”不符，换个说法。
            first, last = industry["top"][0]["pct_change"], industry["bottom"][0]["pct_change"]
            lead = "行业领涨" if first is None or first > 0 else "行业跌幅最小"
            lag = "领跌" if last is None or last < 0 else "涨幅靠后"
            paragraphs.append("{}：{}；{}：{}。".format(lead, top, lag, bottom))

        watch = [item for item in review.get("watchlist", []) if item.get("pct_change") is not None]
        if watch:
            ordered = sorted(watch, key=lambda item: item["pct_change"], reverse=True)
            ups = sum(1 for item in watch if item["pct_change"] > 0)
            text = "自选 {} 只中 {} 只上涨".format(len(watch), ups)
            text += "，最强 {}（{}）".format(ordered[0]["name"], _pct(ordered[0]["pct_change"]))
            if len(ordered) > 1:
                text += "，最弱 {}（{}）".format(ordered[-1]["name"], _pct(ordered[-1]["pct_change"]))
            paragraphs.append(text + "。")

        headline = "；".join(headline_parts) if headline_parts else "当日数据尚未采集完整"
        return {"headline": headline, "paragraphs": paragraphs, "tags": tags}

    def market_outlook_summary(self, outlook: Mapping[str, Any], review: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        direction, score = outlook["direction"], outlook["score"]
        confidence = {"high": "较高", "medium": "中等", "low": "较低"}[outlook["confidence"]]
        ordered = sorted(outlook["factors"], key=lambda f: f["score"] * f["weight"])
        drags = [f["name"] for f in ordered if f["score"] < -0.3][:2]
        boosts = [f["name"] for f in reversed(ordered) if f["score"] > 0.3][:2]
        if direction == "bullish":
            headline = "综合分 {:+.0f}，偏多看待，信心{}".format(score, confidence)
        elif direction == "bearish":
            headline = "综合分 {:+.0f}，偏空看待，信心{}".format(score, confidence)
        else:
            headline = "综合分 {:+.0f}，多空信号不一致，按震荡看待".format(score)
        if boosts:
            headline += "；支撑来自{}".format("、".join(boosts))
        if drags:
            headline += "；拖累来自{}".format("、".join(drags))

        levels = outlook["levels"]
        last = levels["last"]
        supports = [lv for lv in levels["levels"] if lv["role"] == "support"]
        resistances = [lv for lv in levels["levels"] if lv["role"] == "resistance"]
        scenarios: List[str] = []
        if resistances:
            near = resistances[-1]
            scenarios.append("向上：放量站上 {}（{:.2f}）后，上方看 {}。".format(
                near["name"], near["value"],
                "{}（{:.2f}）".format(resistances[-2]["name"], resistances[-2]["value"]) if len(resistances) > 1 else "前高"))
        else:
            scenarios.append("向上：已站上全部均线与 20 日高点，关注量能能否持续。")
        if supports:
            near = supports[0]
            scenarios.append("向下：若跌破 {}（{:.2f}），下一支撑在 {}。".format(
                near["name"], near["value"],
                "{}（{:.2f}）".format(supports[1]["name"], supports[1]["value"]) if len(supports) > 1 else "前低"))
        else:
            scenarios.append("向下：已跌破全部均线与 20 日低点，下方暂无明确技术支撑，注意控制风险。")
        if levels.get("expected_range"):
            scenarios.append("按近 14 日平均波幅估算，正常波动区间约 {:.2f} – {:.2f}（现价 {:.2f}）。".format(
                levels["expected_range"][0], levels["expected_range"][1], last))

        watch: List[str] = []
        sentiment = (review or {}).get("sentiment")
        if sentiment and sentiment["score"] >= 80:
            watch.append("情绪处于亢奋区，留意高位股分歧与炸板率上升。")
        if sentiment and sentiment["score"] <= 20:
            watch.append("情绪处于冰点区，留意是否出现放量修复。")
        limit = (review or {}).get("limit")
        if limit and limit.get("max_boards", 0) >= 3:
            leader = limit["ladder"][0]["stocks"][0]["name"]
            watch.append("最高连板 {}（{} 板）的次日表现，决定短线情绪的延续性。".format(leader, limit["max_boards"]))
        if limit and limit.get("industries"):
            watch.append("涨停最集中的 {} 方向能否有持续性。".format(limit["industries"][0]["name"]))
        turnover = (review or {}).get("turnover") or {}
        if turnover.get("change_pct") is not None and abs(turnover["change_pct"]) >= 8:
            watch.append("成交额较上日{}{:.0f}%，观察量能变化是否延续。".format(
                "放大" if turnover["change_pct"] > 0 else "萎缩", abs(turnover["change_pct"])))
        analog = outlook.get("analog")
        if analog and analog.get("enough"):
            watch.append("历史相似情形 {} 次，次日上涨概率 {:.0f}%（仅为统计参考）。".format(
                analog["samples"], analog["up_probability"] * 100))
        return {"headline": headline, "scenarios": scenarios, "watch": watch}

    def stock_outlook_summary(self, name: str, outlook: Mapping[str, Any]) -> str:
        ordered = sorted(outlook["factors"], key=lambda f: abs(f["score"] * f["weight"]), reverse=True)
        reasons = "；".join(f["detail"] for f in ordered[:2])
        text = "{}：综合分 {:+.0f}，{}。{}".format(name, outlook["score"], outlook["direction_label"], reasons)
        if outlook.get("risks"):
            text += "。风险：" + outlook["risks"][0]
        return text


def build_narrator(settings: Settings) -> Narrator:
    """按配置创建文字生成器。新增实现时在这里显式注册（不支持任意 import 路径）。"""

    if settings.narrator == "rules":
        return RuleNarrator()
    raise ValueError("未知的 narrator: {}（目前只支持 rules）".format(settings.narrator))
