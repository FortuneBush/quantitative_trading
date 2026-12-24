"""明日参考：历史上和今天最像的交易日，第二天多数股票是涨是跌。只是研究参考，不是买卖建议。

做法（先定规则，再看结果；不按结果回头调参数）：

* 每个交易日用 8 个数描述：情绪温度，以及上涨占比、涨跌幅中位数、成交额相对前 20 日、昨日涨停股今日表现、跌停家数（越少越高）、
  封板率、近 5 日累计涨跌——后 7 个都换成它在过去 250 个交易日里的分位（见 mood.py）。全部只用当天及以前的数据。
* 在今天之前、第二天结果已经知道的日子里，按这 8 个数的欧氏距离找最近的 K = 100 天；相邻 GAP = 5 个交易日以内的只取最近的一天，
  免得同一段行情被数很多遍。
* 结果 = 这些日子的下一个交易日"个股涨跌幅中位数"（收盘比收盘）：上涨的比例 p_up、均值，和全部历史日子（base）比；
  t = (相似日均值 − 全部均值) ÷ (相似日标准差 ÷ √K)。
* 判断：t ≥ 2 且 p_up 比平时高 5 个百分点以上记"偏多"；t ≤ −2 且低 5 个百分点以上记"偏空"；其余一律"中性"（看不出倾向）。
  历史不足 MIN_HISTORY 天、或凑不够 MIN_K 个相似日时不给判断。

evaluate() 把这套规则从 2013 年起逐日走一遍（每天只用当天以前的数据），分 2013-2022 和 2023 年以后两段看它准不准；另外看第二天
"开盘到收盘"那一段（判断是收盘后才有的，隔夜的跳空已经来不及）。2026-12-24 第一次跑，规则就是上面这一套，只跑了这一种，没有挑过。
界面上把这张成绩单和每天实际记下的判断、事后的结果一起摆出来。消息面（快讯）只有 2026-12 以后的数据，没法做历史检验，只列事实，不参与判断。

今天的数：清洗库里已经有今天时用库里的；还没有时（盘中、刚收盘）用实时报价估算，口径和库里略有出入（按简称剔除 ST 和新股）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import mood as moods
from q_platform.sentiment.tagging import KEY_LEVEL

FEATURES = ("temperature", "up_ratio", "median_ret", "turnover", "premium", "limit_down", "seal_rate", "trend5")
LABELS = {"temperature": "情绪温度", "up_ratio": "上涨占比", "median_ret": "涨跌幅中位数", "turnover": "成交额比前 20 日", "premium": "昨日涨停股今日",
          "limit_down": "跌停家数", "seal_rate": "封板率", "trend5": "近 5 日累计"}
K, GAP, MIN_K, MIN_HISTORY = 100, 5, 60, 750
T_BAR, P_BAR = 2.0, 0.05
START = "2013-01-01"                         # 检验从哪天起：之前的留给"历史"
SEGMENTS = (("2013-2022", "2013-01-01", "2022-12-31"), ("2023 年以后", "2023-01-01", "9999"))
RAW = ("up_ratio", "median_ret", "limit_up", "limit_down", "broken", "seal_rate", "height", "chain", "premium", "turnover", "amount", "temperature", "intraday")
EDGES = (-0.02, -0.01, -0.005, 0.0, 0.005, 0.01, 0.02)
BINS = ("−2% 以下", "−2 ~ −1%", "−1 ~ −0.5%", "−0.5 ~ 0", "0 ~ 0.5%", "0.5 ~ 1%", "1 ~ 2%", "2% 以上")
DDL = """
CREATE TABLE IF NOT EXISTS mood_days (
    trade_date TEXT PRIMARY KEY, up_ratio REAL, median_ret REAL, limit_up REAL, limit_down REAL, broken REAL, seal_rate REAL, height REAL, chain REAL,
    premium REAL, turnover REAL, amount REAL, temperature REAL, intraday REAL);
CREATE TABLE IF NOT EXISTS outlooks (
    made_for TEXT PRIMARY KEY, made_on TEXT NOT NULL, created_at TEXT NOT NULL, timely INTEGER NOT NULL, label TEXT NOT NULL, p_up REAL, base_p REAL,
    mean REAL, base_mean REAL, t REAL, k INTEGER, detail TEXT, actual REAL, actual_up REAL, actual_open REAL);
"""


def signed(x: Optional[float], digits: int = 2) -> str:
    """+0.12% / −0.35%（负号用 U+2212，和界面上的数字一致）。"""

    if x is None or x != x:
        return "—"
    text = "{:.{}f}%".format(abs(x) * 100, digits)
    return text if float(text[:-1]) == 0 else ("+" if x > 0 else "−") + text


def following(calendar: Sequence[str], day: str) -> str:
    """day 之后的第一个交易日；日历还没排到那儿（交易所没公布下一年）时退回下一个工作日。"""

    for d in calendar:
        if d > day:
            return d
    step = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)
    while step.weekday() >= 5:
        step += timedelta(days=1)
    return step.strftime("%Y-%m-%d")


def feature_frame(mood: pd.DataFrame) -> pd.DataFrame:
    """每天的 8 个数（0~1）。mood 是 mood.mood() 的结果，或 mood_days 表读出来的同样几列。"""

    pct = lambda s: moods.trailing_percentile(s) / 100  # noqa: E731
    out = pd.DataFrame({"temperature": mood["temperature"] / 100, "up_ratio": pct(mood["up_ratio"]), "median_ret": pct(mood["median_ret"]),
                        "turnover": pct(mood["turnover"]), "premium": pct(mood["premium"]), "limit_down": pct(-mood["limit_down"]),
                        "seal_rate": pct(mood["seal_rate"]), "trend5": pct(mood["median_ret"].rolling(5, min_periods=5).sum())}, index=mood.index)
    return out[list(FEATURES)]


def next_day(mood: pd.DataFrame, column: str = "median_ret") -> pd.Series:
    """每天对应的结果：下一个交易日的个股涨跌幅中位数。最后一天还没有。"""

    return mood[column].shift(-1)


def assess(x: np.ndarray, y: np.ndarray, at: int, target: Optional[np.ndarray] = None, k: int = K, gap: int = GAP) -> Optional[Dict[str, Any]]:
    """给第 at 天找相似日。x：按交易日排的特征；y[i]：第 i 天的下一个交易日的结果。只用下标 < at 的日子（它们的结果在第 at 天收盘时都已知道）。
    target 给了就用它当"今天"的特征（今天还不在 x 里时，at 取 len(x)）。条件不够时返回 None。"""

    target = x[at] if target is None else np.asarray(target, dtype="float64")
    if not np.isfinite(target).all():
        return None
    usable = np.where(np.isfinite(x[:at]).all(1) & np.isfinite(y[:at]))[0]
    if len(usable) < MIN_HISTORY:
        return None
    distance = np.sqrt(((x[usable] - target) ** 2).sum(1))
    free = np.ones(at, dtype=bool)
    picked: List[Tuple[int, float]] = []
    for j in np.argsort(distance, kind="stable"):
        i = int(usable[j])
        if not free[i]:
            continue
        picked.append((i, float(distance[j])))
        free[max(0, i - gap + 1): i + gap] = False                 # 同一段行情只取最像的那一天
        if len(picked) == k:
            break
    if len(picked) < MIN_K:
        return None
    index = np.array([p[0] for p in picked])
    near, base = y[index], y[usable]
    sd = float(near.std(ddof=1))
    return {"k": len(index), "p_up": float((near > 0).mean()), "mean": float(near.mean()), "sd": sd, "base_p": float((base > 0).mean()),
            "base_mean": float(base.mean()), "t": float((near.mean() - base.mean()) / (sd / np.sqrt(len(index)))) if sd > 0 else 0.0,
            "history": int(len(usable)), "usable": usable, "index": index, "distance": np.array([p[1] for p in picked])}


def verdict(stats: Optional[Dict[str, Any]]) -> Optional[str]:
    if stats is None:
        return None
    if stats["t"] >= T_BAR and stats["p_up"] - stats["base_p"] >= P_BAR:
        return "偏多"
    if stats["t"] <= -T_BAR and stats["base_p"] - stats["p_up"] >= P_BAR:
        return "偏空"
    return "中性"


# ---- 历史检验 ----------------------------------------------------------------------

def walk(mood: pd.DataFrame, start: str = START) -> pd.DataFrame:
    """从 start 起逐日给判断，每天只用当天以前的数据。列：label、p_up、base_p、mean、t、next（第二天实际的中位数）、
    next_open（第二天开盘到收盘的中位数，mood 里有 intraday 列时才有）。"""

    x, y = feature_frame(mood).to_numpy(dtype="float64"), next_day(mood).to_numpy(dtype="float64")
    later = next_day(mood, "intraday").to_numpy(dtype="float64") if "intraday" in mood else np.full(len(mood), np.nan)
    rows = []
    for at, day in enumerate(mood.index):
        if str(day) < start:
            continue
        stats = assess(x, y, at)
        if stats is not None:
            rows.append({"day": str(day), "label": verdict(stats), "p_up": stats["p_up"], "base_p": stats["base_p"], "mean": stats["mean"], "t": stats["t"],
                         "next": y[at], "next_open": later[at]})
    return pd.DataFrame(rows, columns=["day", "label", "p_up", "base_p", "mean", "t", "next", "next_open"]).set_index("day")


def evaluate(walked: pd.DataFrame, segments: Sequence[Tuple[str, str, str]] = SEGMENTS) -> List[Dict[str, Any]]:
    """每段、每种判断：出现多少天，第二天中位数的均值、上涨的比例、和同一段全部日子比的 t 值，以及第二天开盘到收盘那一段的均值和 t 值。"""

    def t_value(rows: pd.Series, everyone: pd.Series) -> Optional[float]:
        rows = rows.dropna()
        sd = float(rows.std(ddof=1)) if len(rows) > 2 else 0.0
        return float((rows.mean() - everyone.mean()) / (sd / len(rows) ** 0.5)) if sd > 0 else None

    out = []
    for name, first, last in segments:
        part = walked[(walked.index >= first) & (walked.index <= last)].dropna(subset=["next"])
        if part.empty:
            continue
        for label in ("偏多", "中性", "偏空", "全部"):
            rows = part if label == "全部" else part[part["label"] == label]
            n, whole = len(rows), label == "全部"
            later = rows["next_open"].dropna()
            out.append({"segment": name, "label": label, "days": n, "share": n / len(part), "mean": float(rows["next"].mean()) if n else None,
                        "up": float((rows["next"] > 0).mean()) if n else None, "t": None if whole else t_value(rows["next"], part["next"]),
                        "open_mean": float(later.mean()) if len(later) else None, "open_up": float((later > 0).mean()) if len(later) else None,
                        "open_t": None if whole else t_value(rows["next_open"], part["next_open"].dropna())})
    return out


def study(mood: pd.DataFrame) -> Dict[str, Any]:
    """整张成绩单，连同规则一起：写成 data/sentiment/outlook_study.json 给界面。"""

    walked = walk(mood)
    return {"as_of": str(mood.index[-1]), "from": str(walked.index[0]) if len(walked) else None, "days": int(len(walked)),
            "rules": {"k": K, "gap": GAP, "t": T_BAR, "p": P_BAR, "features": [LABELS[f] for f in FEATURES]}, "rows": evaluate(walked)}


# ---- 今天的判断 --------------------------------------------------------------------

def _show(key: str, raw: pd.Series) -> str:
    v = raw.get(key)
    if v is None or v != v:
        return "—"
    if key == "temperature":
        return "{:.0f} 度".format(v)
    if key in ("up_ratio", "seal_rate"):
        return "{:.0%}".format(v)
    if key == "turnover":
        return "{:.2f} 倍".format(v)
    if key == "limit_down":
        return "{:.0f} 家".format(v)
    return signed(float(v))


def compose(history: pd.DataFrame, today: Optional[Dict[str, float]], day: str, target: str, final: bool, quote_time: str) -> Dict[str, Any]:
    """history：mood_days（到上一个交易日，或已经含今天）；today：今天各项的估算值（库里已经有今天时给 None）。返回界面用的结构。"""

    head = {"for": target, "made_on": day, "final": bool(final), "quote_time": quote_time, "estimated": today is not None}
    frame = history
    if today is not None:
        row = pd.DataFrame([{k: today.get(k, np.nan) for k in RAW}], index=[day], dtype="float64")
        frame = pd.concat([history[history.index < day], row])
        if row["temperature"].isna().all():                           # 今天的温度：和库里同一条规则，用最近一段算
            tail = frame.tail(moods.WINDOW + 150)
            frame.loc[day, "temperature"] = moods.temperature(tail).iloc[-1]
    if len(frame) == 0 or frame.index[-1] != day:
        return dict(head, available=False, reason="还没有 {} 的盘面数据".format(day))
    x, y = feature_frame(frame), next_day(frame)
    at = len(frame) - 1
    stats = assess(x.to_numpy(dtype="float64"), y.to_numpy(dtype="float64"), at)
    raw = frame.iloc[-1].copy()
    raw["trend5"] = frame["median_ret"].tail(5).sum() if len(frame) >= 5 else np.nan
    features = [{"key": k, "label": LABELS[k], "value": _show(k, raw), "pct": None if x.iloc[-1][k] != x.iloc[-1][k] else round(float(x.iloc[-1][k]), 3)} for k in FEATURES]
    if stats is None:
        missing = [f["label"] for f in features if f["pct"] is None]
        return dict(head, available=False, features=features,
                    reason="今天的{}还算不出来".format("、".join(missing)) if missing else "历史上可以比的日子还不够（要 {} 个交易日）".format(MIN_HISTORY))
    label, yv = verdict(stats), y.to_numpy(dtype="float64")
    near, base = yv[stats["index"]], yv[stats["usable"]]
    share = lambda v: [round(float(c) / len(v), 4) for c in np.bincount(np.searchsorted(EDGES, v, side="right"), minlength=len(BINS))]  # noqa: E731
    numbers = {k: round(float(stats[k]), 5) for k in ("p_up", "base_p", "mean", "base_mean", "t")}
    numbers.update(k=int(stats["k"]), history=int(stats["history"]), since=str(frame.index[int(stats["usable"][0])]))
    order = np.argsort(stats["distance"], kind="stable")[:8]
    return dict(head, available=True, label=label, stats=numbers, features=features, bins=list(BINS), near=share(near), base=share(base),
                analogs=[{"day": str(frame.index[int(stats["index"][j])]), "next": round(float(near[j]), 5)} for j in order],
                notes=sentences(label, numbers, features, float(raw["temperature"])))


def sentences(label: str, s: Dict[str, Any], features: Sequence[Dict[str, Any]], temperature: float) -> List[Dict[str, str]]:
    """把判断和今天的读数写成几句话。只陈述历史统计和事实。"""

    t = "{:.1f}".format(s["t"]).replace("-", "−")
    verdict_text = {"偏多": "差别明显（t = {}），记为偏多".format(t), "偏空": "差别明显（t = {}），记为偏空".format(t), "中性": "差别不明显（t = {}），看不出倾向".format(t)}[label]
    out = [{"label": "相似日", "text": "历史上和今天最像的 {} 个交易日里，第二天过半股票上涨的占 {:.0%}，个股涨跌幅中位数平均 {}；"
            "{} 年以来全部 {:,} 个交易日是 {:.0%} 和 {}。{}。".format(s["k"], s["p_up"], signed(s["mean"]), s["since"][:4], s["history"], s["base_p"], signed(s["base_mean"]), verdict_text)}]
    def placed(f: Dict[str, Any]) -> str:
        high = f["pct"] >= 0.9
        if f["key"] == "limit_down":                                  # 这一项是反着排的：分位高 = 跌停少
            return "{} {}，比其中 {:.0%} 的日子都{}".format(f["label"], f["value"], f["pct"] if high else 1 - f["pct"], "少" if high else "多")
        return "{} {}，{}于其中 {:.0%} 的日子".format(f["label"], f["value"], "高" if high else "低", f["pct"] if high else 1 - f["pct"])

    extreme = [f for f in features if f["key"] != "temperature" and f["pct"] is not None and (f["pct"] >= 0.9 or f["pct"] <= 0.1)]
    reading = "情绪温度 {:.0f} 度，{}。".format(temperature, moods.stage(temperature))
    if extreme:
        reading += "和过去 250 个交易日比：" + "；".join(placed(f) for f in extreme) + "。"
    else:
        reading += "其余各项都在过去 250 个交易日的常见范围里。"
    out.append({"label": "读数", "text": reading})
    chase = ("情绪偏热。历史上这种时候热点次日高开最多，开盘追进去平均跑输其他板块最明显（2023 年以后，1 天约跑输 0.26%，5 天约 0.76%）。" if temperature >= 60
             else "情绪偏冷。热点延续性差，历史上追热点没有可靠收益。" if temperature < 40 else "情绪中性。热点会延续，但历史上次日开盘追进去平均没有超额收益。")
    out.append({"label": "热点", "text": chase})
    return out


def digest(news: Sequence[Dict[str, Any]], since: str, heating: Sequence[Tuple[str, int, float]] = ()) -> Dict[str, Any]:
    """消息面：since 之后的快讯有多少、重要的有多少、按关键词偏多偏空各几条、哪些题材被反复提到。只列事实，不参与判断。"""

    fresh = [n for n in news if n["time"] >= since]
    key = [n for n in fresh if n.get("key", n.get("importance", 0) >= KEY_LEVEL)]      # 采集进程里的快讯还没有 key 这一项，按重要度现算
    pos, neg = sum(n["tone"] > 0 for n in key), sum(n["tone"] < 0 for n in key)
    text = "{} 以来共 {} 条快讯，其中重要的 {} 条".format(since[5:16], len(fresh), len(key))
    text += "：按关键词偏多 {} 条、偏空 {} 条。".format(pos, neg) if key else "。"
    if heating:
        text += "近 3 小时被反复提到的题材：{}。".format("、".join("{}（{} 条）".format(name, n) for name, n, _ in list(heating)[:5]))
    return {"since": since, "count": len(fresh), "key": len(key), "pos": pos, "neg": neg, "text": text}


# ---- 存取 --------------------------------------------------------------------------

def save_mood(conn: sqlite3.Connection, mood: pd.DataFrame, tail: Optional[int] = None) -> int:
    """把情绪各项存进 mood_days（已有的日子覆盖）。tail：只存最后这么多天——用一段较短的行情算出来的结果，前面窗口不满的那些天不能存。"""

    conn.executescript(DDL)
    frame = mood.dropna(subset=["temperature"])
    if tail is not None:
        frame = frame.iloc[-tail:]
    rows = [(str(day),) + tuple(None if k not in r or r[k] != r[k] else float(r[k]) for k in RAW) for day, r in frame.iterrows()]
    with conn:
        conn.executemany("INSERT OR REPLACE INTO mood_days VALUES ({})".format(",".join("?" * (len(RAW) + 1))), rows)
    return len(rows)


def load_mood(conn: sqlite3.Connection) -> pd.DataFrame:
    conn.executescript(DDL)
    rows = conn.execute("SELECT trade_date, {} FROM mood_days ORDER BY trade_date".format(", ".join(RAW))).fetchall()
    return pd.DataFrame([r[1:] for r in rows], index=[r[0] for r in rows], columns=list(RAW), dtype="float64")


def record(conn: sqlite3.Connection, view: Dict[str, Any], created_at: str, timely: bool) -> bool:
    """把一天的判断记下来留着对答案；同一个目标日已经记过就不动。只记收盘后、给得出判断的。"""

    conn.executescript(DDL)
    if not view.get("available") or not view.get("final") or conn.execute("SELECT 1 FROM outlooks WHERE made_for = ?", (view["for"],)).fetchone():
        return False
    s = view["stats"]
    detail = json.dumps({"features": {f["key"]: f["value"] for f in view["features"]}, "quote_time": view.get("quote_time"), "estimated": view.get("estimated")}, ensure_ascii=False)
    with conn:
        conn.execute("INSERT INTO outlooks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL)",
                     (view["for"], view["made_on"], created_at, int(timely), view["label"], s["p_up"], s["base_p"], s["mean"], s["base_mean"], s["t"], s["k"], detail))
    return True


def settle(conn: sqlite3.Connection) -> int:
    """目标日的行情到了：把那天实际的个股涨跌幅中位数、上涨占比、开盘到收盘的中位数填上。"""

    conn.executescript(DDL)
    with conn:
        return conn.execute("UPDATE outlooks SET actual = (SELECT median_ret FROM mood_days WHERE trade_date = made_for), "
                            "actual_up = (SELECT up_ratio FROM mood_days WHERE trade_date = made_for), "
                            "actual_open = (SELECT intraday FROM mood_days WHERE trade_date = made_for) "
                            "WHERE actual IS NULL AND made_for IN (SELECT trade_date FROM mood_days)").rowcount


def recorded(conn: sqlite3.Connection, limit: int = 60) -> List[Dict[str, Any]]:
    conn.executescript(DDL)
    keys = ("for", "made_on", "created_at", "timely", "label", "p_up", "base_p", "mean", "t", "actual", "actual_up", "actual_open")
    rows = conn.execute("SELECT made_for, made_on, created_at, timely, label, p_up, base_p, mean, t, actual, actual_up, actual_open FROM outlooks "
                        "ORDER BY made_for DESC LIMIT ?", (limit,))
    return [dict(zip(keys, r)) for r in rows]


def load_study(folder: Path) -> Optional[Dict[str, Any]]:
    path = folder / "outlook_study.json"
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    except ValueError:
        return None
