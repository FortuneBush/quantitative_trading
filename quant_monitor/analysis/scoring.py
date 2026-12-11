"""可解释的打分规则：情绪温度、大盘展望、个股展望、历史相似统计、预测验证。

这里全部是纯函数，输入是普通 dict / list，方便单元测试和调参。
每个因子给出 -2（明显偏空）到 +2（明显偏多）的分数和一句解释，按权重合成为
-100 到 100 的综合分。**这些是研究参考，不是交易指令，也不保证准确率。**
想改规则：调整下面的权重/阈值，或新增一个 ``_factor(...)`` 即可。
"""

from __future__ import annotations

import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence

from quant_monitor.analysis.indicators import (
    atr,
    clamp,
    max_drawdown,
    pct_return,
    rsi,
    sma,
    volatility,
)

BULLISH, NEUTRAL, BEARISH = "bullish", "neutral", "bearish"
DIRECTION_LABELS = {BULLISH: "偏多", NEUTRAL: "震荡", BEARISH: "偏空"}
DIRECTION_THRESHOLD = 15.0  # 综合分绝对值超过它才给出方向
INDEX_NEUTRAL_BAND = 0.5  # “震荡”判定命中的涨跌幅区间（%）
STOCK_NEUTRAL_BAND = 2.0
MIN_ANALOG_SAMPLES = 30


def _factor(key: str, name: str, score: float, weight: float, detail: str) -> Dict[str, Any]:
    return {"key": key, "name": name, "score": round(clamp(score, -2.0, 2.0), 2), "weight": weight, "detail": detail}


def _compose(factors: Sequence[Mapping[str, Any]], full_weight: float) -> Dict[str, Any]:
    total = sum(f["weight"] for f in factors)
    score = sum(f["weight"] * f["score"] for f in factors) / total / 2.0 * 100.0 if total else 0.0
    coverage = total / full_weight if full_weight else 0.0
    if score >= DIRECTION_THRESHOLD:
        direction = BULLISH
    elif score <= -DIRECTION_THRESHOLD:
        direction = BEARISH
    else:
        direction = NEUTRAL
    if coverage < 0.6:
        confidence = "low"
    elif abs(score) >= 40 and coverage >= 0.85:
        confidence = "high"
    elif abs(score) >= 20:
        confidence = "medium"
    else:
        confidence = "low"
    return {
        "score": round(score, 1),
        "direction": direction,
        "direction_label": DIRECTION_LABELS[direction],
        "confidence": confidence,
        "coverage": round(coverage, 2),
    }


def _signed(value: float, digits: int = 2) -> str:
    return "{:+.{}f}%".format(value, digits)


# ---- 情绪温度 -------------------------------------------------------------

def sentiment_label(score: float) -> str:
    if score < 20:
        return "冰点"
    if score < 40:
        return "低迷"
    if score < 60:
        return "中性"
    if score < 80:
        return "活跃"
    return "亢奋"


def market_sentiment(
    breadth: Optional[Mapping[str, Any]],
    limit: Optional[Mapping[str, Any]],
) -> Optional[Dict[str, Any]]:
    """0–100 的市场情绪温度，由若干 0–1 的分项按权重合成；缺失的分项自动跳过。"""

    parts: List[Dict[str, Any]] = []

    def add(key: str, name: str, unit: float, weight: float, display: str) -> None:
        parts.append({"key": key, "name": name, "value": round(clamp(unit, 0.0, 1.0), 3),
                      "weight": weight, "display": display})

    if breadth and breadth.get("up_ratio") is not None:
        add("up_ratio", "上涨占比", breadth["up_ratio"], 30, "{:.0f}%".format(breadth["up_ratio"] * 100))
        if breadth.get("median_pct") is not None:
            add("median", "涨跌中位数", (breadth["median_pct"] + 2.0) / 4.0, 10, _signed(breadth["median_pct"]))
    if limit:
        ups, downs, broken = limit.get("up_count"), limit.get("down_count"), limit.get("broken_count")
        if ups is not None and downs is not None and ups + downs > 0:
            add("limit_ratio", "涨停/跌停", ups / float(ups + downs), 20, "{} : {}".format(ups, downs))
        if limit.get("seal_rate") is not None:
            add("seal_rate", "封板率", limit["seal_rate"], 15, "{:.0f}%".format(limit["seal_rate"] * 100))
        if limit.get("max_boards"):
            add("height", "连板高度", (limit["max_boards"] - 1) / 6.0, 10, "{} 板".format(limit["max_boards"]))
        premium = (limit.get("prev_performance") or {}).get("avg_pct")
        if premium is not None:
            add("premium", "昨日涨停溢价", (premium + 5.0) / 10.0, 15, _signed(premium))
    if not parts:
        return None
    total = sum(p["weight"] for p in parts)
    score = sum(p["value"] * p["weight"] for p in parts) / total * 100.0
    return {"score": round(score, 1), "label": sentiment_label(score), "components": parts}


# ---- 关键价位 -------------------------------------------------------------

def key_levels(bars: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    closes = [b["close"] for b in bars]
    last = closes[-1]
    highs = [b.get("high") or b["close"] for b in bars]
    lows = [b.get("low") or b["close"] for b in bars]
    candidates = [("5日线", sma(closes, 5)), ("10日线", sma(closes, 10)), ("20日线", sma(closes, 20)),
                  ("60日线", sma(closes, 60))]
    if len(bars) >= 21:
        candidates += [("20日高点", max(highs[-21:-1])), ("20日低点", min(lows[-21:-1]))]
    levels = []
    for name, value in candidates:
        if value is None:
            continue
        levels.append({
            "name": name, "value": round(value, 2),
            "role": "support" if value < last else "resistance",
            "distance_pct": round((value / last - 1.0) * 100.0, 2),
        })
    levels.sort(key=lambda item: item["value"], reverse=True)
    swing = atr(highs, lows, closes, 14)
    return {
        "last": round(last, 2),
        "levels": levels,
        "atr": round(swing, 2) if swing else None,
        "expected_range": [round(last - swing, 2), round(last + swing, 2)] if swing else None,
    }


# ---- 历史相似统计 ---------------------------------------------------------

def _move_bucket(pct: float) -> str:
    if pct < -1.0:
        return "大跌"
    if pct < -0.3:
        return "小跌"
    if pct <= 0.3:
        return "平盘"
    if pct <= 1.0:
        return "小涨"
    return "大涨"


def historical_analog(bars: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """统计历史上“与今天状态相同”的交易日，次日的涨跌分布。

    状态 = 收盘在 20 日线上方/下方 × 当日涨跌幅分档。样本太少时返回 None。
    """

    closes = [b["close"] for b in bars]
    if len(closes) < 60:
        return None

    def state(i: int) -> Optional[str]:
        if i < 20 or not closes[i - 1]:
            return None
        ma20 = sum(closes[i - 19 : i + 1]) / 20.0
        pct = (closes[i] / closes[i - 1] - 1.0) * 100.0
        return ("20日线上方" if closes[i] >= ma20 else "20日线下方") + "·" + _move_bucket(pct)

    today = state(len(closes) - 1)
    if today is None:
        return None
    following = [
        (closes[i + 1] / closes[i] - 1.0) * 100.0
        for i in range(20, len(closes) - 1)
        if state(i) == today
    ]
    if len(following) < MIN_ANALOG_SAMPLES:
        return {"state": today, "samples": len(following), "enough": False}
    return {
        "state": today,
        "samples": len(following),
        "enough": True,
        "up_probability": round(sum(1 for r in following if r > 0) / len(following), 3),
        "mean_pct": round(statistics.mean(following), 3),
        "median_pct": round(statistics.median(following), 3),
        "history_days": len(closes),
    }


# ---- 共用因子 -------------------------------------------------------------

def _trend_factor(closes: Sequence[float], weight: float) -> Optional[Dict[str, Any]]:
    last, score, parts = closes[-1], 0.0, []
    for label, window in (("5日线", 5), ("20日线", 20), ("60日线", 60)):
        average = sma(closes, window)
        if average is None:
            continue
        above = last >= average
        score += 0.5 if above else -0.5
        parts.append(("站上" if above else "跌破") + label)
    now20, before20 = sma(closes, 20), sma(closes[:-5], 20)
    if now20 is not None and before20 is not None:
        rising = now20 > before20
        score += 0.5 if rising else -0.5
        parts.append("20日线" + ("上行" if rising else "下行"))
    return _factor("trend", "趋势", score, weight, "、".join(parts)) if parts else None


def _momentum_factor(closes: Sequence[float], weight: float, scale: float) -> Optional[Dict[str, Any]]:
    r5 = pct_return(closes, 5)
    if r5 is None:
        return None
    score, parts = clamp(r5 / scale, -1.5, 1.5), ["5日涨跌 " + _signed(r5)]
    r20 = pct_return(closes, 20)
    if r20 is not None:
        parts.append("20日 " + _signed(r20))
    strength = rsi(closes, 14)
    if strength is not None:
        parts.append("RSI {:.0f}".format(strength))
        if strength >= 78:
            score -= 0.5
            parts.append("短线超买")
        elif strength <= 22:
            score += 0.5
            parts.append("短线超卖")
    return _factor("momentum", "动量", score, weight, "，".join(parts))


def _volume_factor(bars: Sequence[Mapping[str, Any]], weight: float) -> Optional[Dict[str, Any]]:
    volumes = [b.get("volume") for b in bars[-6:]]
    pct = bars[-1].get("pct_change")
    if len(volumes) < 6 or any(not v for v in volumes) or pct is None:
        return None
    ratio = volumes[-1] / (sum(volumes[:-1]) / 5.0)
    rising = pct > 0
    if ratio >= 1.15:
        score, label = (1.5, "放量上涨") if rising else (-1.5, "放量下跌")
    elif ratio <= 0.85:
        score, label = (0.5, "缩量上涨") if rising else (-0.5, "缩量下跌")
    else:
        score, label = (0.8, "平量上涨") if rising else (-0.8, "平量下跌")
    if abs(pct) < 0.15:
        score, label = 0.0, "量能平稳" if 0.85 < ratio < 1.15 else ("放量滞涨" if ratio >= 1.15 else "缩量整理")
    return _factor("volume", "量能", score, weight, "{}（量比 {:.2f}）".format(label, ratio))


# ---- 大盘展望 -------------------------------------------------------------

def market_outlook(
    bars: Sequence[Mapping[str, Any]],
    breadth: Optional[Mapping[str, Any]] = None,
    sentiment: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """基于基准指数日线、市场广度和情绪给出下一交易日的展望。"""

    if len(bars) < 30:
        return None
    closes = [b["close"] for b in bars]
    factors = [
        _trend_factor(closes, 25),
        _momentum_factor(closes, 15, 1.5),
        _volume_factor(bars, 15),
    ]
    if breadth and breadth.get("up_ratio") is not None:
        detail = "上涨占比 {:.0f}%".format(breadth["up_ratio"] * 100)
        if breadth.get("median_pct") is not None:
            detail += "，涨跌中位数 " + _signed(breadth["median_pct"])
        factors.append(_factor("breadth", "广度", (breadth["up_ratio"] - 0.5) * 6.0, 20, detail))
    if sentiment and sentiment.get("score") is not None:
        temp = sentiment["score"]
        score, detail = (temp - 50.0) / 20.0, "情绪温度 {:.0f}（{}）".format(temp, sentiment.get("label", ""))
        if temp >= 85:
            score, detail = score - 1.5, detail + "，情绪过热，次日易分歧"
        elif temp <= 15:
            score, detail = score + 1.5, detail + "，情绪冰点，存在修复预期"
        factors.append(_factor("sentiment", "情绪", score, 15, detail))
    analog = historical_analog(bars)
    if analog and analog.get("enough"):
        factors.append(
            _factor(
                "analog", "历史相似", (analog["up_probability"] - 0.5) * 12.0, 10,
                "历史上“{}”共 {} 次，次日上涨概率 {:.0f}%，平均 {}".format(
                    analog["state"], analog["samples"], analog["up_probability"] * 100, _signed(analog["mean_pct"])
                ),
            )
        )
    factors = [f for f in factors if f]
    result = _compose(factors, 100.0)
    result.update({"factors": factors, "levels": key_levels(bars), "analog": analog})
    return result


# ---- 个股展望 -------------------------------------------------------------

def stock_outlook(
    bars: Sequence[Mapping[str, Any]], market_score: Optional[float] = None
) -> Optional[Dict[str, Any]]:
    """基于前复权日线给出个股下一交易日的展望与风险提示。"""

    if len(bars) < 30:
        return None
    closes = [b["close"] for b in bars]
    highs = [b.get("high") or b["close"] for b in bars]
    lows = [b.get("low") or b["close"] for b in bars]
    last = closes[-1]
    factors = [
        _trend_factor(closes, 30),
        _momentum_factor(closes, 20, 4.0),
        _volume_factor(bars, 15),
    ]
    high20, low20 = max(highs[-21:-1]), min(lows[-21:-1])
    if last >= high20:
        factors.append(_factor("position", "位置", 2.0, 20, "收盘突破前 20 日高点 {:.2f}".format(high20)))
    elif last <= low20:
        factors.append(_factor("position", "位置", -2.0, 20, "收盘跌破前 20 日低点 {:.2f}".format(low20)))
    elif high20 > low20:
        place = (last - low20) / (high20 - low20)
        factors.append(
            _factor("position", "位置", (place - 0.5) * 2.0, 20, "处于 20 日区间的 {:.0f}% 分位".format(place * 100))
        )
    if market_score is not None:
        factors.append(_factor("market", "大盘环境", market_score / 40.0, 15, "大盘综合分 {:+.0f}".format(market_score)))
    factors = [f for f in factors if f]
    result = _compose(factors, 100.0)

    risks: List[str] = []
    annual_vol = volatility(closes, 20)
    if annual_vol is not None and annual_vol >= 60:
        risks.append("近 20 日年化波动率 {:.0f}%，波动偏大".format(annual_vol))
    drawdown = max_drawdown(closes, 60)
    if drawdown is not None and drawdown <= -20:
        risks.append("近 60 日最大回撤 {:.0f}%".format(drawdown))
    strength = rsi(closes, 14)
    if strength is not None and strength >= 80:
        risks.append("RSI {:.0f}，短线超买".format(strength))
    pct = bars[-1].get("pct_change")
    if pct is not None and pct >= 9.7:
        risks.append("当日大涨 {}，次日关注承接与溢价".format(_signed(pct)))
    if pct is not None and pct <= -7:
        risks.append("当日大跌 {}，注意情绪惯性".format(_signed(pct)))
    result.update({
        "factors": factors,
        "levels": key_levels(bars),
        "risks": risks,
        "metrics": {
            "rsi": round(strength, 1) if strength is not None else None,
            "volatility": round(annual_vol, 1) if annual_vol is not None else None,
            "drawdown60": round(drawdown, 1) if drawdown is not None else None,
            "return5": pct_return(closes, 5),
            "return20": pct_return(closes, 20),
        },
    })
    return result


# ---- 预测验证 -------------------------------------------------------------

def judge(direction: str, actual_pct: float, neutral_band: float) -> str:
    """偏多：次日收涨算命中；偏空：收跌算命中；震荡：涨跌幅在区间内算命中。"""

    if direction == BULLISH:
        return "hit" if actual_pct > 0 else "miss"
    if direction == BEARISH:
        return "hit" if actual_pct < 0 else "miss"
    return "hit" if abs(actual_pct) <= neutral_band else "miss"
