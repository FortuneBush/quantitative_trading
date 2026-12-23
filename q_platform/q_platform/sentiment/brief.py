"""总览页的"归纳"：把今天和最近二十个交易日的盘面写成几句话，并给出画图用的序列。

输入都是别处已经算好的：全市场分类汇总（atlas.Atlas.snapshot 的结果）、盘面统计、实时题材、情绪序列和指数收盘。
这里只做比较和措辞：**只陈述事实，不给买卖建议**；算不出来的那一句就不写，跨期数字缺了就留空（见 atlas 模块的说明）。
句子里的涨跌幅统一写成 +1.23% / −1.23%（界面按这个格式给数字上色）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from q_platform.sentiment.mood import stage

DAYS = 20
FLAT = 0.004                                   # 加权涨跌和中位数相差不到这么多，就算大小盘同步


def pct(value: Optional[float], digits: int = 2) -> str:
    if value is None or value != value:
        return "—"
    text = "{:.{}f}%".format(abs(value) * 100, digits)
    return text if float(text[:-1]) == 0 else ("+" if value > 0 else "−") + text


def _list(items: Sequence[Dict[str, Any]], key: str = "pct", digits: int = 2) -> str:
    return "、".join("{} {}".format(x["name"], pct(x[key], digits)) for x in items)


def _ranked(items: Sequence[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    return sorted((x for x in items if x.get(key) is not None and x["name"] != "未分类"), key=lambda x: -x[key])


def _compound(values: Sequence[Optional[float]]) -> Optional[float]:
    """一段日收益的累计；里面有缺的就不算。"""

    total = 1.0
    for v in values:
        if v is None:
            return None
        total *= 1 + v
    return total - 1 if values else None


def index_returns(indices: Sequence[Dict[str, Any]], tails: Dict[str, Dict[str, List[Any]]], snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """indices：实时指数（code、name、pct）；tails：{代码: {dates, close}}，到清洗库最近一个交易日为止的收盘点位。

    近 5 日 / 近 20 日的算法和 atlas 一致：库里还没有今天，就用库里前 4 / 19 天再乘上今天的实时涨跌；中间缺交易日就留空。
    """

    fresh, gap, base = snapshot["fresh"], bool(snapshot["gap_days"]), snapshot["base_day"]
    out = []
    for item in indices:
        tail = tails.get(str(item["code"])[-6:]) or {}
        close = tail.get("close") or []
        usable = bool(close) and tail["dates"][-1] == base and not gap

        def over(days: int) -> Optional[float]:
            back = days - 1 if fresh else days
            if not usable or len(close) <= back or not close[-1 - back]:
                return None
            return close[-1] / close[-1 - back] * (1 + item["pct"] if fresh else 1) - 1

        out.append({"name": item["name"], "pct": item["pct"], "ret5": over(5), "ret20": over(DAYS)})
    return out


def today(snapshot: Dict[str, Any], pulse: Optional[Dict[str, Any]] = None, hot: Sequence[Dict[str, Any]] = (),
          mood: Optional[Dict[str, List[Any]]] = None) -> List[Dict[str, str]]:
    """今天的盘面，几句话：[{label, text}]。"""

    m, g = snapshot["market"], snapshot["groups"]
    out: List[Dict[str, str]] = []
    if not m["count"]:
        return out
    share = m["up"] / m["count"]
    word = "普涨" if share >= 0.8 else "多数上涨" if share >= 0.6 else "普跌" if share <= 0.2 else "多数下跌" if share <= 0.4 else "涨跌互现"
    out.append({"label": "涨跌", "text": "{}：{:,} 只上涨、{:,} 只下跌，个股涨跌中位数 {}。涨停 {} 家、跌停 {} 家{}。".format(
        word, m["up"], m["down"], pct(m["median"]), m["limit_up"], m["limit_down"], "，炸板 {} 家".format(pulse["broken"]) if pulse and pulse.get("broken") is not None else "")})

    sizes = [x for x in g["size"] if x.get("pct") is not None]
    if m["pct"] is not None and m["median"] is not None:
        spread = m["pct"] - m["median"]
        ends = "；{}股 {}，{}股 {}".format(sizes[0]["name"].split(" · ")[0], pct(sizes[0]["pct"]), sizes[-1]["name"].split(" · ")[0], pct(sizes[-1]["pct"])) if len(sizes) >= 2 else ""
        if abs(spread) < FLAT:
            text = "大小盘同步：按流通市值加权 {}，中位数 {}{}。".format(pct(m["pct"]), pct(m["median"]), ends)
        elif spread > 0:
            text = "权重股强于多数个股：按流通市值加权 {}，中位数只有 {}{}。".format(pct(m["pct"]), pct(m["median"]), ends)
        else:
            text = "多数个股强于权重股：中位数 {}，按流通市值加权只有 {}{}。".format(pct(m["median"]), pct(m["pct"]), ends)
        out.append({"label": "风格", "text": text})

    boards = _ranked(g["board"], "pct")
    if len(boards) >= 2:
        best, worst = boards[0], boards[-1]
        out.append({"label": "板块", "text": "{}{}（{}），{}{}（{}）。".format(
            best["name"], "最强" if best["pct"] > 0 else "最抗跌", pct(best["pct"]), worst["name"], "最弱" if worst["pct"] < 0 else "涨得最少", pct(worst["pct"]))})

    rows = _ranked(g["industry"], "pct")
    if len(rows) >= 6:
        rising = sum(1 for x in rows if x["pct"] > 0)
        count = "全部上涨" if rising == len(rows) else "全部下跌" if rising == 0 else "里 {} 个上涨".format(rising)
        out.append({"label": "行业", "text": "{} 个申万一级行业{}。{}：{}；{}：{}。".format(
            len(rows), count, "领涨" if rising else "跌得最少", _list(rows[:3]), "领跌" if rising < len(rows) else "涨得最少", _list(rows[:-4:-1]))})

    if m["amount"]:
        clock = snapshot["quote_time"][11:16]
        if clock < "15:00":
            text = "截至 {} 两市成交 {:.2f} 万亿（盘中累计，收盘后再和前几天比）。".format(clock, m["amount"] / 1e12)
        else:
            text = "两市成交 {:.2f} 万亿".format(m["amount"] / 1e12)
            if m.get("prev_amount"):
                change = m["amount"] / m["prev_amount"] - 1
                text += "，比上一个交易日{} {}".format("放大" if change >= 0 else "缩小", pct(abs(change), 0).lstrip("+"))
            if m.get("avg_amount"):
                text += "，是此前 {} 日均值的 {:.0%}".format(DAYS, m["amount"] / m["avg_amount"])
            text += "。"
        out.append({"label": "量能", "text": text})

    heat = [(d, t) for d, t in zip((mood or {}).get("dates", []), (mood or {}).get("temperature", [])) if t is not None]
    if heat:
        (day, now), window = heat[-1], [t for _, t in heat[-DAYS:]]
        text = "{}收盘情绪 {:.0f} 度（{}）".format("今天" if day == snapshot["day"] else "{} ".format(day[5:]), now, stage(now))
        if len(heat) >= 2:
            text += "，前一天 {:.0f} 度".format(heat[-2][1])
        if len(window) >= 5:
            text += "；近 {} 个交易日在 {:.0f} 到 {:.0f} 度之间".format(len(window), min(window), max(window))
        out.append({"label": "情绪", "text": text + "。"})

    leading = [t for t in hot if t.get("pct") is not None and t["pct"] > 0][:3]
    if leading:
        out.append({"label": "题材", "text": "实时题材里涨幅靠前的是 {}。".format("、".join(
            "{} {}{}".format(t["name"], pct(t["pct"]), "（{} 只涨停）".format(t["limits"]) if t.get("limits") else "") for t in leading))})
    return out


def recent(snapshot: Dict[str, Any], mood: Optional[Dict[str, List[Any]]], indices: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """最近二十个交易日：几句话 + 画图用的序列。"""

    r, g = snapshot["rotation"], snapshot["groups"]
    days, moves = r["dates"], r["market"]
    r5, r20 = _compound(moves[-5:]), _compound(moves)
    cumulative, level = [], 1.0
    for v in moves:                                                # 缺的那天按不变画，另在 gap_days 里说明
        level *= 1 + (v or 0.0)
        cumulative.append(round(level - 1, 5))
    notes: List[Dict[str, str]] = []
    known = [v for v in moves if v is not None]
    if r20 is not None:
        notes.append({"label": "走势", "text": "近 5 个交易日全市场（流通市值加权）{}，近 {} 日 {}；{} 天里 {} 天上涨。".format(
            pct(r5), len(moves), pct(r20), len(moves), sum(1 for v in known if v > 0))})
    elif known:
        notes.append({"label": "走势", "text": "近 {} 个交易日里有 {} 天的行情还没入库，累计涨跌暂时算不了；有数据的 {} 天里 {} 天上涨。".format(
            len(moves), len(moves) - len(known), len(known), sum(1 for v in known if v > 0))})

    ranked = _ranked(indices, "ret20")
    if len(ranked) >= 2:
        notes.append({"label": "指数", "text": "近 {} 日{}最强（{}），{}最弱（{}）；近 5 日分别是 {} 和 {}。".format(
            DAYS, ranked[0]["name"], pct(ranked[0]["ret20"], 1), ranked[-1]["name"], pct(ranked[-1]["ret20"], 1), pct(ranked[0]["ret5"], 1), pct(ranked[-1]["ret5"], 1))})

    leaders: Dict[str, Dict[str, List[List[Any]]]] = {}
    for key in ("ret5", "ret20"):
        rows = _ranked(g["industry"], key)
        if len(rows) >= 6:
            leaders[key] = {"top": [[x["name"], x[key]] for x in rows[:3]], "bottom": [[x["name"], x[key]] for x in rows[:-4:-1]]}
    if "ret20" in leaders:
        text = "近 {} 日领涨的行业是 {}，领跌的是 {}".format(DAYS, _pairs(leaders["ret20"]["top"]), _pairs(leaders["ret20"]["bottom"]))
        if "ret5" in leaders:
            text += "；近 5 日领涨 {}，领跌 {}".format(_pairs(leaders["ret5"]["top"]), _pairs(leaders["ret5"]["bottom"]))
        notes.append({"label": "行业", "text": text + "。"})

    series = {k: list((mood or {}).get(k, []))[-DAYS:] for k in ("dates", "temperature", "limit_up", "limit_down", "amount")}
    heat = [t for t in series["temperature"] if t is not None]
    amounts = [a for a in series["amount"] if a]
    if len(heat) >= 10 and len(amounts) >= 10:
        late, early = amounts[-5:], amounts[:-5]
        change = (sum(late) / len(late)) / (sum(early) / len(early)) - 1
        ups = [u for u in series["limit_up"] if u is not None]
        notes.append({"label": "情绪量能", "text": "情绪温度 {} 个交易日前 {:.0f} 度，最近 {:.0f} 度；近 5 日日均成交 {:.2f} 万亿，比此前 {} 日均值{} {}；近 5 日日均涨停 {:.0f} 家，此前 {:.0f} 家。".format(
            len(heat), heat[0], heat[-1], sum(late) / len(late) / 1e12, len(early), "高" if change >= 0 else "低", pct(abs(change), 0).lstrip("+"),
            sum(ups[-5:]) / max(1, len(ups[-5:])), sum(ups[:-5]) / max(1, len(ups[:-5])))})
    return {"notes": notes, "dates": days, "market": moves, "cumulative": cumulative, "ret5": r5, "ret20": r20,
            "indices": list(indices), "leaders": leaders, "mood": series}


def _pairs(rows: Sequence[Sequence[Any]]) -> str:
    return "、".join("{} {}".format(name, pct(value, 1)) for name, value in rows)


def build(snapshot: Dict[str, Any], pulse: Optional[Dict[str, Any]], hot: Sequence[Dict[str, Any]], mood: Optional[Dict[str, List[Any]]],
          indices: Sequence[Dict[str, Any]], tails: Dict[str, Dict[str, List[Any]]]) -> Dict[str, Any]:
    """总览页要的全部内容。snapshot 是 atlas 的汇总结果（不需要其中的 stocks）。"""

    table = index_returns(indices, tails, snapshot)
    rows = _ranked(snapshot["groups"]["industry"], "pct")
    return {"day": snapshot["day"], "quote_time": snapshot["quote_time"], "base_day": snapshot["base_day"], "gap_days": list(snapshot["gap_days"]),
            "today": today(snapshot, pulse, hot, mood), "recent": recent(snapshot, mood, table),
            "industries": [{"id": x["id"], "name": x["name"], "pct": x["pct"], "up": x["up"], "count": x["count"]} for x in rows]}
