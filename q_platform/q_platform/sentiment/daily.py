"""每日情绪与题材日报，以及预测留痕、事后验证。

预测在生成时冻结进 predictions 表；目标日行情到了之后再与实际比较写进 outcomes，日报里展示累计命中率和随机基准。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from q_platform.sentiment import groups, industry, model, store
from q_platform.sentiment import mood as moods
from q_platform.universe.pool import PoolData

HISTORY = 420                       # 情绪温度要 250 天分位，热度要 60 天
PICKS = {"theme": 10, "industry": 5}
LABEL = {"theme": "题材", "industry": "申万二级行业"}
OVERLAP = 0.5
SAME_MOVE = 0.7


class SentimentError(RuntimeError):
    pass


def next_day(calendar: List[str], day: str) -> str:
    later = [d for d in calendar if d > day]
    if not later:
        raise SentimentError("交易日历只到 {}，先更新".format(calendar[-1]))
    return later[0]


def main_lines(order: List[int], membership: np.ndarray, limit_up: np.ndarray, count: int, limit: float = OVERLAP,
               moves: Optional[np.ndarray] = None) -> List[Tuple[int, List[int]]]:
    """把同一条主线的题材合并：成分高度重叠，当天的涨停股大半是同一批（各至少 2 只），
    或近 60 天剔除大盘后的涨跌高度同步（moves：日期 × 题材的相对涨幅）。

    返回 [(排在最前的题材, [并进来的其他题材])]，最多 count 条；已经凑满后仍继续把后面的同类并进来。
    """

    together = None
    if moves is not None:
        together = pd.DataFrame(moves).corr(min_periods=30).to_numpy() > SAME_MOVE
    lines: List[Tuple[int, List[int]]] = []
    for i in order:
        mine, hot = membership[i], membership[i] & limit_up
        for head, others in lines:
            theirs, their_hot = membership[head], membership[head] & limit_up
            same = (mine & theirs).sum() > limit * min(mine.sum(), theirs.sum())
            small = min(hot.sum(), their_hot.sum())
            if same or (together is not None and together[i, head]) or (small >= 2 and (hot & their_hot).sum() > limit * small):
                others.append(i)
                break
        else:
            if len(lines) < count:
                lines.append((i, []))
    return lines


def short_name(name: str) -> str:
    return re.sub(r"(概念股?|板块|Ⅱ|\(.*?\)|（.*?）)$", "", name).strip() or name


ROUNDUP = re.compile("涨停分析|涨停复盘|收评|午评|开盘|龙虎榜|融资|公告汇总|公告精选")         # 盘面综述类标题


def related_news(news: List[Tuple[str, str, str]], name: str, leaders: List[str], limit: int = 3) -> Tuple[int, List[Tuple[str, str]]]:
    """标题提到题材名、或标题 / 短讯正文提到领头股的快讯：条数，以及最近几条（时间, 标题）。

    题材名只在标题里找：正文里的经营范围、背景介绍常顺带提到"软件开发"之类的词，不算相关；
    罗列几十只股票的长篇盘面综述也不算。
    """

    topic, stocks = short_name(name), [s for s in leaders if len(s) >= 3]
    hits: Dict[str, str] = {}
    for when, title, content in news:
        if ROUNDUP.search(title):
            continue
        if (len(topic) >= 2 and topic in title) or any(s in title or (len(content) <= 200 and s in content) for s in stocks):
            hits.setdefault(title, when)
    return len(hits), [(when, title) for title, when in hits.items()][:limit]


def analyse(data: PoolData, conn: sqlite3.Connection, day: Optional[str] = None) -> Dict[str, Any]:
    day = day or data.last_date
    calendar = data.calendar
    start = calendar[max(0, calendar.index(day) - HISTORY)]
    panel = moods.load_panel(data, start, day)
    if panel.dates[-1] != day:
        raise SentimentError("{} 没有行情".format(day))
    flags = moods.limit_flags(panel)
    mood = moods.mood(panel, flags)
    mood["intraday"] = moods.day_moves(panel, flags)                 # 明日参考对答案时用（见 outlook.py）
    weights = np.array(model.load())
    temperature = mood["temperature"].to_numpy()
    names = dict(data.conn.execute("SELECT symbol, name FROM raw.instruments").fetchall())
    out: Dict[str, Any] = {"day": day, "for": next_day(calendar, day), "mood": mood, "groups": {}, "names": names}

    def describe(f: Dict[str, np.ndarray], keys: List[str], labels: Dict[str, str], members: np.ndarray, count: int) -> pd.DataFrame:
        p = model.predict(model.design(f, temperature), weights)[-1]
        rank = pd.DataFrame(f["ret1"]).rank(axis=1, pct=True).to_numpy()
        streak = np.zeros(len(keys), dtype=int)
        for row in rank[::-1]:
            alive = (row > model.HOT) & (streak == rank_index(streak))
            streak = np.where(alive, streak + 1, streak)
            if not alive.any():
                break
        order = [i for i in np.argsort(-np.nan_to_num(p, nan=-1)) if np.isfinite(p[i])]
        rows = []
        moves = f["ret1"][-60:] - np.nanmean(f["ret1"][-60:], axis=1, keepdims=True)
        for i, same in main_lines(order, members, flags["up"][-1], count, moves=moves):
            inside = np.where(members[i] & flags["up"][-1])[0]
            leaders = sorted(inside, key=lambda c: (-flags["streak"][-1][c], -np.nan_to_num(panel.values["amount"][-1][c])))[:3]
            if not leaders:
                alive = np.where(members[i] & flags["ok"][-1])[0]
                leaders = sorted(alive, key=lambda c: -np.nan_to_num(panel.values["ret"][-1][c], nan=-9))[:3]
            rows.append({"key": keys[i], "name": labels.get(keys[i], keys[i]), "p": float(p[i]), "heat": float(f["heat"][-1][i]),
                         "ret1": float(f["ret1"][-1][i]), "ret5": float(f["ret5"][-1][i]), "limits": int(f["limit_count"][-1][i]),
                         "count": int(f["count"][-1][i]), "days": int(streak[i]),
                         "same": [labels.get(keys[j], keys[j]) for j in same if p[j] > 0.3][:4],
                         "leaders": [(panel.symbols[c], names.get(panel.symbols[c], ""), int(flags["streak"][-1][c])) for c in leaders]})
        return pd.DataFrame(rows)

    snap, themes, theme_names = store.members_on(conn, store.now().strftime("%Y-%m-%d") if day == data.last_date else day)
    if themes:
        matrix, keys = groups.member_matrix(themes, panel.symbols)
        keep = [i for i in range(len(keys)) if 8 <= (matrix[i] & flags["ok"][-1]).sum() <= 400]
        matrix, keys = matrix[keep], [keys[i] for i in keep]
        out["groups"]["theme"] = describe(groups.theme_features(panel, flags, matrix), keys, theme_names, matrix, PICKS["theme"])
        out["snapshot"], out["themes"] = snap, len(keys)
    rows = industry.load(conn)
    if rows:
        group, codes = groups.industry_matrix(rows, panel.dates, panel.symbols)
        members = np.stack([group[-1] == i for i in range(len(codes))])
        out["groups"]["industry"] = describe(groups.features(panel, flags, group, len(codes)), codes, industry.level2_names(conn), members, PICKS["industry"])
    since = (datetime.strptime(day, "%Y-%m-%d")).strftime("%Y-%m-%d 15:00:00")
    out["news"] = conn.execute("SELECT published_at, title, content FROM news WHERE published_at >= ? ORDER BY published_at DESC", (since,)).fetchall()
    out["hot"] = conn.execute("SELECT rank, symbol, name FROM hot_stocks WHERE taken_at = (SELECT MAX(taken_at) FROM hot_stocks) ORDER BY rank LIMIT 10").fetchall()
    return out


def rank_index(streak: np.ndarray) -> int:
    """已经数到第几天：连续天数的当前最大值（只有一直没断的板块才等于它）。"""

    return int(streak.max())


def freeze(conn: sqlite3.Connection, result: Dict[str, Any], moment: Optional[datetime] = None) -> int:
    """预测入账；同一个目标日已经有预测时不覆盖。"""

    moment = moment or store.now()
    timely = int(moment.strftime("%Y-%m-%d %H:%M") < result["for"] + " 09:15")
    added = 0
    for kind, frame in result["groups"].items():
        if conn.execute("SELECT 1 FROM predictions WHERE made_for = ? AND kind = ? LIMIT 1", (result["for"], kind)).fetchone():
            continue
        with conn:
            for i, r in enumerate(frame.to_dict("records")):
                detail = json.dumps({"heat": round(r["heat"], 1), "ret1": round(r["ret1"], 4), "limits": r["limits"], "from": result["day"]}, ensure_ascii=False)
                conn.execute("INSERT INTO predictions VALUES (?,?,?,?,?,?,?,?,?)",
                             (result["for"], kind, r["key"], r["name"], i + 1, r["p"], detail, store.stamp(moment), timely))
                added += 1
    return added


def verify(data: PoolData, conn: sqlite3.Connection) -> int:
    """目标日行情到了的预测，与实际比较：当天是否进前 20%，以及开盘买入持有 1 天的超额。"""

    due = conn.execute("SELECT DISTINCT made_for, kind FROM predictions p WHERE made_for < ? AND NOT EXISTS "
                       "(SELECT 1 FROM outcomes o WHERE o.made_for = p.made_for AND o.kind = p.kind)", (data.last_date,)).fetchall()
    done = 0
    for made_for, kind in due:
        calendar = data.calendar
        i = calendar.index(made_for)
        panel = moods.load_panel(data, calendar[i - 1], calendar[i + 1])
        flags = moods.limit_flags(panel)
        ok = panel.present & np.array([s[0] in "036" for s in panel.symbols]) & (panel.values["st_like"] != 1) & (panel.values["days_listed"] > 60)
        if kind == "theme":
            _, themes, _ = store.members_on(conn, calendar[i - 1])
            if not themes:                                        # 首次快照晚于信号日：只能用最早一次快照
                first = conn.execute("SELECT MIN(day) FROM snapshots").fetchone()[0]
                _, themes, _ = store.members_on(conn, first)
            matrix, keys = groups.member_matrix(themes, panel.symbols)
        else:
            group, keys = groups.industry_matrix(industry.load(conn), panel.dates, panel.symbols)
            matrix = np.stack([group[0] == j for j in range(len(keys))])
        v = panel.values
        ret = np.where(ok[1], np.clip(v["ret"][1], -0.3, 0.3), np.nan)
        with np.errstate(invalid="ignore", divide="ignore"):
            hold = np.where(panel.present[1] & panel.present[2] & ~(v["open"][1] >= v["up_limit"][1] - groups.TOL_OPEN),
                            v["open"][2] * v["adj_factor"][2] / (v["open"][1] * v["adj_factor"][1]) - 1, np.nan)
        members = [matrix[j] & flags["ok"][0] for j in range(len(keys))]
        size = np.array([(x & np.isfinite(ret)).sum() for x in members])
        mean = lambda a: np.array([np.nanmean(a[x]) if n >= 8 and np.isfinite(a[x]).any() else np.nan for x, n in zip(members, size)])  # noqa: E731
        day_ret, day_hold = mean(ret), mean(hold)
        pct = pd.Series(day_ret).rank(pct=True).to_numpy()
        where = {k: j for j, k in enumerate(keys)}
        with conn:
            for (key,) in conn.execute("SELECT key FROM predictions WHERE made_for = ? AND kind = ?", (made_for, kind)).fetchall():
                j = where.get(key)
                hot = None if j is None or not np.isfinite(pct[j]) else int(pct[j] > model.HOT)
                extra = None if j is None or not np.isfinite(day_hold[j]) else float(day_hold[j] - np.nanmean(day_hold))
                conn.execute("INSERT OR REPLACE INTO outcomes VALUES (?,?,?,?,?,?)", (made_for, kind, key, 1, hot, extra))
        done += 1
    return done


def scoreboard(conn: sqlite3.Connection) -> List[Tuple]:
    return conn.execute(
        "SELECT p.kind, p.timely, COUNT(DISTINCT p.made_for), COUNT(o.still_hot), AVG(o.still_hot), AVG(p.score), AVG(o.excess) FROM predictions p "
        "JOIN outcomes o USING (made_for, kind, key) WHERE o.still_hot IS NOT NULL GROUP BY p.kind, p.timely ORDER BY p.kind, p.timely DESC").fetchall()


def advice(temperature: float) -> str:
    """只复述历史检验的结论，不是买卖建议。"""

    if temperature >= 60:
        return "情绪偏热。历史上这种时候热点次日高开最多，开盘追进去平均跑输其他板块最明显（2023 年以后，1 天约跑输 0.26%，5 天约 0.76%）。**只看不追。**"
    if temperature < 40:
        return "情绪偏冷。热点延续性差，历史上追热点没有可靠收益。"
    return "情绪中性。热点会延续，但历史上次日开盘追进去平均没有超额收益。"


def render(result: Dict[str, Any], conn: sqlite3.Connection) -> str:
    m = result["mood"]
    now, before = m.iloc[-1], m.iloc[-2]
    pct = lambda x: "—" if x != x else "{:+.2%}".format(x)  # noqa: E731
    lines = ["# 情绪与题材日报：{}".format(result["day"]), "",
             "## 市场情绪：{:.0f} 度，{}（前一天 {:.0f}）".format(now.temperature, moods.stage(now.temperature), before.temperature), "",
             advice(now.temperature), "", "| 日期 | 温度 | 上涨占比 | 涨停 | 跌停 | 封板率 | 最高连板 | 昨日涨停今日 | 成交额（万亿） |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for d, r in m.tail(6).iloc[::-1].iterrows():
        lines.append("| {} | {:.0f} | {:.0%} | {:.0f} | {:.0f} | {:.0%} | {:.0f} | {} | {:.2f} |".format(
            d, r.temperature, r.up_ratio, r.limit_up, r.limit_down, r.seal_rate, r.height, pct(r.premium), r.amount / 1e12))
    for kind, frame in result["groups"].items():
        lines += ["", "## {} 值得关注的{}".format(result["for"], LABEL[kind]), "",
                  "按模型给出的\"当天涨幅进前 20%\"的概率排序（随机为 20%）。是关注名单，不是买入名单。", "",
                  "| {} | 概率 | 今日 | 5 日 | 涨停 | 连热 | 领头股 | 同一主线 | 快讯 |".format(LABEL[kind]),
                  "| --- | ---: | ---: | ---: | ---: | ---: | --- | --- | ---: |"]
        cited = []
        for r in frame.to_dict("records"):
            n, hits = related_news(result["news"], r["name"], [x[1] for x in r["leaders"]])
            cited += [(r["name"], when, title) for when, title in hits[:2]]
            leaders = "、".join(name + ("（{}连板）".format(k) if k >= 2 else "（涨停）" if k == 1 else "") for _, name, k in r["leaders"])
            lines.append("| {} | {:.0%} | {} | {} | {}/{} | {} | {} | {} | {} |".format(
                r["name"], r["p"], pct(r["ret1"]), pct(r["ret5"]), r["limits"], r["count"], "{} 天".format(r["days"]) if r["days"] else "—", leaders,
                "、".join(r["same"]) or "—", n or "—"))
        if cited:
            lines += ["", "相关快讯："] + ["- **{}** {} {}".format(name, when[5:16], title) for name, when, title in cited[:10]]
    if result["hot"]:
        lines += ["", "## 人气榜前十", "", "、".join("{}（{}）".format(name, symbol) if name else symbol for _, symbol, name in result["hot"])]
    board = scoreboard(conn)
    lines += ["", "## 预测成绩单", ""]
    if board:
        lines += ["| 类型 | 性质 | 天数 | 条数 | 命中率 | 模型预期 | 开盘追入 1 天超额 |", "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
        lines += ["| {} | {} | {} | {} | {:.0%} | {:.0%} | {} |".format(LABEL[k], "事前" if t else "补录", d, n, hit, p, pct(e if e is not None else float("nan")))
                  for k, t, d, n, hit, p, e in board]
    else:
        lines.append("还没有到期的预测。随机命中率是 20%，历史样本外约 32%。")
    lines += ["", "题材成分来自 {} 的快照（{} 个题材）。模型只在申万行业上检验过，用在题材上的效果以成绩单为准。只做研究，不构成投资建议。".format(
        result.get("snapshot", "—"), result.get("themes", 0))]
    return "\n".join(lines) + "\n"


def as_json(result: Dict[str, Any], conn: sqlite3.Connection) -> Dict[str, Any]:
    """给界面用：情绪历史、下一交易日的关注名单、预测成绩单。"""

    def clean(v: Any) -> Any:
        return None if isinstance(v, float) and v != v else v

    mood = result["mood"].dropna(subset=["temperature"])
    keep = ["temperature", "up_ratio", "limit_up", "limit_down", "seal_rate", "height", "premium", "amount"]
    return {"day": result["day"], "for": result["for"], "advice": advice(float(mood["temperature"].iloc[-1])).replace("**", ""),
            "dates": list(mood.index), "mood": {k: [clean(round(float(x), 5)) for x in mood[k]] for k in keep},
            "forecast": {k: [{a: clean(b) for a, b in row.items()} for row in f.to_dict("records")] for k, f in result["groups"].items()},
            "themes": result.get("themes", 0), "snapshot": result.get("snapshot"),
            "scoreboard": [dict(zip(("kind", "timely", "days", "count", "hit", "expected", "excess"), row)) for row in scoreboard(conn)]}
