"""大盘全景：把全市场报价按申万行业、板块、市值分层汇总，给界面"大盘"页画热力图、分类对比和行业轮动，
"星图"页用其中逐只股票的那部分（stocks），并从这里取历史收盘给复盘用（closes）。

只用于展示，不写入行情库：涨跌幅和成交额来自实时采集的报价（新浪，沪深，不含北交所）；行业归属用当天有效的申万分类，
流通市值、近 20 个交易日的走势来自清洗库里最近一个交易日的数据。

* 分组涨跌幅按**上一个收盘的流通市值**加权（接近行业指数的算法），另给中位数和上涨家数看普涨还是只涨权重；
* 清洗库还没有今天的数据时（盘中，或收盘后更新之前），"近 5 日 / 近 20 日"= 库里前 4 / 19 天 × 今天的实时涨跌；
  库里已经有今天时直接用库里的 5 / 20 天，不重复计入今天；
* 清洗库落后不止今天一天时（中间还有没入库的交易日），近 5 日 / 近 20 日和"较上一日成交额"算不准，一律留空，
  行业轮动里那几天也留空；结果里的 gap_days 列出缺的是哪几天；
* 没有流通市值的股票只计家数，不参与加权，也不进热力图；没有行业归属的归到"未分类"；
* 近 60 日、今年以来（上一年最后一个交易日收盘到现在）要更长的行情，传进来的面板不够长就没有；
* 指数成分（沪深 300 等）只用来在星图里筛选范围：用库里最近一份名单，不是回测用的时点名单。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

from q_platform.clean import rules
from q_platform.sentiment import groups, industry
from q_platform.universe.pool import Panel, UncoveredDates

DAYS = 20                                     # 行业轮动看最近多少个交易日
HORIZONS = (5, 20, 60)
LONG = 262                                     # 面板取多长：够算近 60 日和今年以来
INDEXES = (("000300", "沪深300"), ("000905", "中证500"), ("000852", "中证1000"), ("000016", "上证50"))
BOARDS = ((rules.SH_MAIN, "沪市主板"), (rules.SZ_MAIN, "深市主板"), (rules.CHINEXT, "创业板"), (rules.STAR, "科创板"))
SIZES = (("大盘", 300), ("中盘", 800), ("小盘", 1800), ("小微盘", 3800), ("微盘", None))      # 按上一个交易日的流通市值排名：前 300、301~800……
SPECIAL = "ST|退|^N|^C(?=[\u4e00-\u9fa5])"     # 风险警示、退市整理、上市头几天：不计入涨跌停家数（和盘面统计一致）
TOL = 0.0051
UNKNOWN = "未分类"


def _number(value: Any, digits: int) -> Optional[float]:
    return round(float(value), digits) if value is not None and np.isfinite(value) else None


def _column(values: np.ndarray, digits: int, scale: float = 1.0) -> List[Optional[float]]:
    return [_number(v / scale, digits) for v in values]


def industry_names(conn: sqlite3.Connection) -> Tuple[Dict[str, str], Dict[str, str]]:
    """(一级行业代码前 2 位 -> 名称, 二级行业代码前 4 位 -> 名称)。"""

    conn.executescript(industry.DDL)
    one = {c[:2]: n for c, n in conn.execute("SELECT code, level1 FROM industry_names WHERE level1 IS NOT NULL AND level2 IS NULL")}
    return one, industry.level2_names(conn)


def float_caps(conn: sqlite3.Connection, dates: Sequence[str], symbols: Sequence[str]) -> np.ndarray:
    """清洗库里这些日子的流通市值（日期 × 股票，元）；停牌日沿用之前的。"""

    col, row = {s: i for i, s in enumerate(symbols)}, {d: i for i, d in enumerate(dates)}
    out = np.full((len(dates), len(symbols)), np.nan)
    for symbol, day, value in conn.execute("SELECT symbol, trade_date, float_mv FROM daily WHERE trade_date BETWEEN ? AND ?", (dates[0], dates[-1])):
        if symbol in col and day in row and value is not None:
            out[row[day], col[symbol]] = value
    return pd.DataFrame(out).ffill().to_numpy()


@dataclass
class Atlas:
    """一天算一次的部分。数组都和 symbols 同序；编号 -1 表示没有。"""

    symbols: List[str]
    last_date: str                                # 清洗库最近的交易日
    level1: np.ndarray
    level2: np.ndarray
    l1_names: List[str]
    l2_names: List[str]
    board: np.ndarray
    size: np.ndarray
    cap: np.ndarray                               # last_date 收盘的流通市值（元）
    back: Dict[int, np.ndarray]                   # 最近 j 个交易日的累计涨跌倍数（后复权收盘价之比）
    prev_amount: Dict[str, float]                 # 这些交易日的全市场成交额：{日期: 元}
    dates: List[str]                              # 行业轮动的日期
    history: np.ndarray                           # 日期 × 一级行业：流通市值加权日收益
    market: np.ndarray                            # 同期全市场
    calendar: Sequence[str] = ()                  # 交易日历：用来发现清洗库和报价之间缺了几天
    ytd: Optional[np.ndarray] = None              # 上一年最后一个交易日收盘到 last_date 的累计涨跌倍数；面板够不到上一年就没有
    index_names: Sequence[str] = ()               # 指数成分：名字，和每只股票属于哪几个（第 k 位是 1 表示在第 k 个指数里）
    index_mask: Optional[np.ndarray] = None
    closing: Optional[Tuple[List[str], np.ndarray, np.ndarray]] = None      # 最近这些交易日的收盘：日期、日涨跌幅、成交额（日期 × 股票）

    @classmethod
    def from_panel(cls, panel: Panel, caps: np.ndarray, rows: Sequence[Tuple[str, str, str]], one: Dict[str, str], two: Dict[str, str], today: str,
                   calendar: Sequence[str] = (), members: Optional[Dict[str, Set[str]]] = None) -> "Atlas":
        """panel：到最近一个交易日为止至少 DAYS + 1 行（更长的用来算近 60 日和今年以来），字段 close、adj_factor、ret、amount；
        caps：最后 DAYS + 1 天的流通市值；members：{指数名: 成分股代码}。"""

        symbols, n = list(panel.symbols), len(panel.dates)
        if n < DAYS + 1 or caps.shape != (DAYS + 1, len(symbols)):
            raise ValueError("大盘全景至少要 {} 个交易日的行情".format(DAYS + 1))
        main = np.array([s[0] in "036" for s in symbols])
        number2, codes2 = groups.industry_matrix(rows, [today], symbols, 4)
        l2_names = [two.get(c, UNKNOWN) for c in codes2]
        l1_codes = sorted({c[:2] for c in codes2})
        level2 = np.where(main, number2[0], -1)
        parent = np.array([l1_codes.index(c[:2]) for c in codes2] or [0])
        level1 = np.where(level2 >= 0, parent[np.clip(level2, 0, None)], -1)
        l1_names = [one.get(c, UNKNOWN) for c in l1_codes]

        order = [b for b, _ in BOARDS]
        board = np.array([order.index(b) if b in order else -1 for b in (rules.board_of(s) for s in symbols)])
        cap = np.where(main, caps[-1], np.nan)
        rank = np.full(len(symbols), -1)
        have = np.where(np.isfinite(cap))[0]
        rank[have[np.argsort(-cap[have], kind="stable")]] = np.arange(len(have))
        size = np.full(len(symbols), -1)
        floor = 0
        for i, (_, top) in enumerate(SIZES):
            size[(rank >= floor) & (rank < (top if top is not None else len(symbols)))] = i
            floor = top if top is not None else floor

        v = panel.values
        price = pd.DataFrame(v["close"].astype("float64") * v["adj_factor"].astype("float64")).ffill().to_numpy()
        with np.errstate(invalid="ignore", divide="ignore"):
            back = {j: price[-1] / price[-1 - j] for j in sorted({h - d for h in HORIZONS for d in (0, 1)}) if j < n}
            earlier = [i for i, d in enumerate(panel.dates) if d[:4] < today[:4]]      # 今年以来的起点：上一年最后一个交易日
            ytd = price[-1] / price[earlier[-1]] if earlier else None
        tail = slice(n - DAYS - 1, n)                                                  # 下面这些只看最后 DAYS + 1 天
        dates = list(panel.dates[tail])
        amount = np.where(main, v["amount"].astype("float64")[tail], np.nan)
        prev_amount = {d: float(np.nansum(amount[i])) for i, d in enumerate(dates)}

        ret, present = v["ret"].astype("float64")[tail], panel.present[tail]
        weight = np.vstack([np.full((1, len(symbols)), np.nan), caps[:-1]])            # 用前一天的流通市值加权
        history, market = np.full((DAYS, len(l1_names)), np.nan), np.full(DAYS, np.nan)
        for k in range(DAYS):
            i = k + 1
            ok = main & present[i] & np.isfinite(ret[i]) & np.isfinite(weight[i])
            market[k] = _weighted(ret[i], weight[i], ok)
            history[k] = _by_group(ret[i], weight[i], ok & (level1 >= 0), level1, len(l1_names))
        names = list(members or {})
        mask = np.zeros(len(symbols), dtype=np.int64)
        for k, label in enumerate(names):
            mask |= np.array([s in members[label] for s in symbols], dtype=np.int64) << k
        return cls(symbols, panel.dates[-1], level1, level2, l1_names, l2_names, board, size, cap, back, prev_amount,
                   dates[1:], history, market, list(calendar), ytd, names, mask,
                   (dates, np.where(main & present, ret, np.nan), np.where(present, amount, np.nan)))

    # ---- 每次报价更新算一次 ----
    def snapshot(self, q: pd.DataFrame, now: datetime) -> Dict[str, Any]:
        """q：实时报价（index 是代码；列 name、price、up、down、amount、pct、time）。返回可以直接写成 JSON 的结构。"""

        f = q.reindex(self.symbols)
        pct, amount = f["pct"].to_numpy(dtype="float64"), f["amount"].to_numpy(dtype="float64")
        ok = np.isfinite(pct)
        name = f["name"].fillna("").astype(str)
        plain = ok & ~name.str.contains(SPECIAL, regex=True).to_numpy()
        price = f["price"].to_numpy(dtype="float64")
        with np.errstate(invalid="ignore"):
            up = plain & (price >= f["up"].to_numpy(dtype="float64") - TOL)
            down = plain & (price <= f["down"].to_numpy(dtype="float64") + TOL)
        quote_time = str(q["time"].max())
        day = quote_time[:10]
        fresh = day > self.last_date                                   # 今天的行情还没进清洗库
        gap = [d for d in self.calendar if self.last_date < d < day]   # 中间还缺的交易日：有的话跨期的数字都算不准
        with np.errstate(invalid="ignore", divide="ignore"):
            base = self.cap if fresh else self.cap / (1 + pct)            # 上一个收盘的流通市值：加权用
            cap = base * (1 + pct)
            far = {h: (self.back[h - 1] * (1 + pct) - 1 if fresh else self.back[h] - 1) if (h - 1 if fresh else h) in self.back and not gap
                   else np.full(len(pct), np.nan) for h in HORIZONS}
            year = np.full(len(pct), np.nan) if self.ytd is None or gap else self.ytd * (1 + pct) - 1 if fresh else self.ytd - 1
        name = name.to_numpy()

        def summarize(index: np.ndarray, labels: Sequence[str], parents: Optional[np.ndarray] = None) -> List[Dict[str, Any]]:
            out = []
            for g, label in enumerate(labels):
                cols = np.where(ok & (index == g))[0]
                if not len(cols):
                    continue
                weighted = cols[np.isfinite(base[cols])]
                leaders = cols[np.argsort(-pct[cols], kind="stable")]
                item = {"id": g, "name": label, "count": int(len(cols)), "up": int((pct[cols] > 0).sum()), "down": int((pct[cols] < 0).sum()),
                        "pct": _number(_weighted(pct, base, weighted), 5), "median": _number(np.median(pct[cols]), 5),
                        "amount": _number(np.nansum(amount[cols]), 0), "cap": _number(np.nansum(cap[cols]), 0),
                        "limit_up": int(up[cols].sum()), "limit_down": int(down[cols].sum()),
                        "leaders": [[self.symbols[c], name[c], _number(pct[c], 4)] for c in leaders[:3]],
                        "laggards": [[self.symbols[c], name[c], _number(pct[c], 4)] for c in leaders[::-1][:3]]}
                for label, values in [("ret{}".format(h), far[h]) for h in HORIZONS] + [("ytd", year)]:
                    item[label] = _number(_weighted(values, base, weighted[np.isfinite(values[weighted])]), 5)
                if parents is not None:
                    item["parent"] = self.l1_names[int(parents[g])]
                out.append(item)
            return out

        every = np.where(ok)[0]
        weighted = every[np.isfinite(base[every])]
        total = float(np.nansum(amount[every]))
        market = {"count": int(len(every)), "up": int((pct[every] > 0).sum()), "down": int((pct[every] < 0).sum()), "flat": int((pct[every] == 0).sum()),
                  "pct": _number(_weighted(pct, base, weighted), 5), "median": _number(np.median(pct[every]) if len(every) else np.nan, 5),
                  "amount": _number(total, 0), "cap": _number(np.nansum(cap[every]), 0), "limit_up": int(up.sum()), "limit_down": int(down.sum()),
                  "prev_amount": None if gap else _number(self._amount_before(day), 0), "prev_day": None if gap else self._day_before(day),
                  "avg_amount": None if gap else _number(self._average_before(day), 0)}
        parents = np.zeros(len(self.l2_names), dtype=int)
        for g in range(len(self.l2_names)):
            members = self.level1[self.level2 == g]
            parents[g] = members[0] if len(members) else 0

        shown = every[np.isfinite(cap[every]) & (self.level1[every] >= 0)]
        shown = shown[np.argsort(-cap[shown], kind="stable")]             # 从大到小，前端截取前若干只时不用再排序
        stocks = {"symbol": [self.symbols[c] for c in shown], "name": [name[c] for c in shown],
                  "l1": [int(x) for x in self.level1[shown]], "l2": [int(x) for x in self.level2[shown]],
                  "board": [int(x) for x in self.board[shown]], "size": [int(x) for x in self.size[shown]],       # 对应 groups.board / groups.size 的 id
                  "limit": [1 if up[c] else -1 if down[c] else 0 for c in shown],                                # 1 涨停、-1 跌停（口径同上面的家数）
                  "pct": _column(pct[shown], 4), "cap": _column(cap[shown], 2, 1e8), "amount": _column(amount[shown], 4, 1e8),      # 亿元；成交额留到万元，星图用对数刻度画它
                  "ret5": _column(far[5][shown], 4), "ret20": _column(far[20][shown], 4), "ret60": _column(far[60][shown], 4), "ytd": _column(year[shown], 4),
                  "idx": [int(x) for x in (self.index_mask[shown] if self.index_mask is not None else np.zeros(len(shown), dtype=int))]}      # 属于 indexes 里的哪几个指数

        industries = summarize(self.level1, self.l1_names)
        dates, history, whole = list(self.dates), self.history, self.market
        if fresh:                                                        # 补上今天这一列
            today = np.full(len(self.l1_names), np.nan)
            for item in industries:
                today[item["id"]] = item["pct"] if item["pct"] is not None else np.nan
            dates = (dates + gap + [day])[-DAYS:]                         # 缺的那几天留空，再接上今天
            history = np.vstack([history, np.full((len(gap), history.shape[1]), np.nan), today])[-DAYS:]
            whole = np.concatenate([whole, np.full(len(gap), np.nan), [market["pct"] if market["pct"] is not None else np.nan]])[-DAYS:]
        rotation = {"dates": dates, "market": _column(whole, 5),
                    "rows": [{"name": label, "values": _column(history[:, g], 5)} for g, label in enumerate(self.l1_names)
                             if label != UNKNOWN and np.isfinite(history[:, g]).any()]}
        return {"available": True, "at": now.strftime("%Y-%m-%d %H:%M:%S"), "quote_time": quote_time, "day": day, "base_day": self.last_date, "fresh": bool(fresh), "gap_days": gap,
                "market": market, "l1": list(self.l1_names), "l2": list(self.l2_names), "indexes": list(self.index_names),
                "groups": {"industry": industries, "sector": summarize(self.level2, self.l2_names, parents),
                           "board": summarize(self.board, [label for _, label in BOARDS]),
                           "size": summarize(self.size, ["{} · {}".format(label, "前 {}".format(top) if not i else "{} 名以后".format(SIZES[i - 1][1]) if top is None
                                                                        else "{}~{}".format(SIZES[i - 1][1] + 1, top)) for i, (label, top) in enumerate(SIZES)])},
                "stocks": stocks, "rotation": rotation}

    def closes(self, count: int = 10) -> List[Tuple[str, List[str], List[Optional[float]], List[Optional[float]]]]:
        """最近 count 个交易日的收盘，给星图的复盘补历史：(日期, 代码, 当日涨跌幅, 成交额亿元)，只含当天有行情的沪深股票。"""

        if self.closing is None:
            return []
        dates, ret, amount = self.closing
        out = []
        for i in range(max(1, len(dates) - count), len(dates)):
            cols = np.where(np.isfinite(ret[i]))[0]
            out.append((dates[i], [self.symbols[c] for c in cols], _column(ret[i][cols], 4), _column(amount[i][cols], 4, 1e8)))
        return out

    def _day_before(self, day: str) -> Optional[str]:
        earlier = [d for d in self.prev_amount if d < day]
        return max(earlier) if earlier else None

    def _average_before(self, day: str) -> float:
        """day 之前最近 DAYS 个交易日的日均成交额；不足一半就不算。"""

        earlier = [v for d, v in sorted(self.prev_amount.items()) if d < day and v > 0][-DAYS:]
        return sum(earlier) / len(earlier) if len(earlier) >= DAYS // 2 else float("nan")

    def _amount_before(self, day: str) -> float:
        before = self._day_before(day)
        return self.prev_amount[before] if before else float("nan")


def _weighted(values: np.ndarray, weights: np.ndarray, where: np.ndarray) -> float:
    """where 是布尔掩码或下标。没有可用权重时返回 NaN。"""

    w = weights[where]
    total = float(np.sum(w)) if len(w) else 0.0
    return float(np.sum(values[where] * w) / total) if total > 0 else float("nan")


def _by_group(values: np.ndarray, weights: np.ndarray, ok: np.ndarray, group: np.ndarray, size: int) -> np.ndarray:
    total = np.bincount(group[ok], weights=weights[ok], minlength=size)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(total > 0, np.bincount(group[ok], weights=(values * weights)[ok], minlength=size) / total, np.nan)


def latest_members(data: Any, days: Sequence[str]) -> Dict[str, Set[str]]:
    """各指数最近一份成分名单：days 从近到远，取第一个有名单的日子。哪个指数没有数据就不出现。"""

    out: Dict[str, Set[str]] = {}
    for code, label in INDEXES:
        for day in days:
            try:
                out[label] = set(data.index_members(code, [day])[day])
                break
            except UncoveredDates:
                continue
            except sqlite3.Error:
                break
    return out


def build(data: Any, conn: sqlite3.Connection, panel: Panel, today: str) -> Atlas:
    """data：打开着的 PoolData；conn：情绪库（行业归属）；panel：已经加载好的行情面板（到最近一个交易日，含 close、adj_factor、ret、amount）。"""

    rows = slice(max(0, len(panel.dates) - LONG), None)
    tail = Panel(panel.dates[rows], panel.symbols, {k: panel.values[k][rows] for k in ("close", "adj_factor", "ret", "amount")}, panel.present[rows])
    one, two = industry_names(conn)
    recent = [d for d in data.calendar if d <= tail.dates[-1]][-10:][::-1]
    return Atlas.from_panel(tail, float_caps(data.conn, tail.dates[-(DAYS + 1):], panel.symbols), industry.load(conn), one, two, today, data.calendar,
                            latest_members(data, recent))
