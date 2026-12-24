"""星图的复盘：把全市场每只股票在几个固定时点的涨跌幅和累计成交额存下来，界面上点时间就能看当时的盘面。

只用于展示，不写入行情库。每个交易日一个文件 ``<目录>/<日期>.json``::

    {"day": "2026-12-24", "symbols": [...], "marks": {"11:30": {"pct": [...], "amount": [...], "source": "live"}, ...}}

* 时点是 09:30、10:00……15:00。实时采集每算出一版大盘数据就看它落在哪个时点上（见 mark_of），那个时点还没记过就记下；
  报价是滚动取的（约 3 分钟一轮），所以"10:00"实际是 10:00 之后几分钟内的那一版，个别股票的报价会早两三分钟。
* 午休时的报价就是 11:30 的，收盘后的就是 15:00 的；其余时点只认整点、半点之后 WINDOW 分钟内的那一版，错过了就没有，不拿别的时刻充数。
* 历史上没有记录的日子只有收盘（15:00）一个时点，来自清洗库的日涨跌幅（source = "close"）。
* 已经记过的时点不覆盖。只留最近 KEEP 个交易日。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

MARKS = ("09:30", "10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00")
WINDOW = 8                                    # 整点、半点之后多少分钟内的报价算这个时点的
KEEP = 12
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def mark_of(quote_time: str) -> Optional[str]:
    """报价时间（"2026-12-24 10:02:31"）落在哪个时点上；不在任何时点上返回 None。"""

    clock = quote_time[11:16]
    if not re.fullmatch(r"\d{2}:\d{2}", clock):
        return None
    if clock >= "15:00":
        return "15:00"
    if "11:30" <= clock < "13:00":
        return "11:30"
    minutes = int(clock[:2]) * 60 + int(clock[3:])
    base = minutes - minutes % 30
    mark = "{:02d}:{:02d}".format(base // 60, base % 60)
    return mark if mark in MARKS and minutes - base < WINDOW else None


def _write(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def index(folder: Path) -> Dict[str, Any]:
    """有哪些天、每天有哪些时点：{"days": [{"day": ..., "marks": [...]}]}，日期从近到远。"""

    path = folder / "index.json"
    if not path.exists():
        return {"days": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"days": []}


def has(folder: Path, day: str, mark: str) -> bool:
    return any(d["day"] == day and mark in d["marks"] for d in index(folder)["days"])


def load(folder: Path, day: str) -> Optional[Dict[str, Any]]:
    path = folder / "{}.json".format(day)
    if not DAY.fullmatch(day) or not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def record(folder: Path, day: str, mark: str, symbols: Sequence[str], pct: Sequence[Optional[float]], amount: Sequence[Optional[float]],
           source: str = "live", keep: int = KEEP) -> bool:
    """记下一个时点。symbols、pct（小数）、amount（亿元）同序。已经有这个时点就不动，返回 False。"""

    if not DAY.fullmatch(day) or mark not in MARKS or not (len(symbols) == len(pct) == len(amount)):
        raise ValueError("复盘快照的日期、时点或长度不对：{} {}".format(day, mark))
    if has(folder, day, mark):
        return False
    folder.mkdir(parents=True, exist_ok=True)
    body = load(folder, day) or {"day": day, "symbols": [], "marks": {}}
    if mark in body["marks"]:                                              # 目录和文件对不上：以文件为准，补好目录
        _reindex(folder, body, keep)
        return False
    place = {s: i for i, s in enumerate(body["symbols"])}
    for s in symbols:                                                      # 后来才有报价的股票接在后面，之前的时点补空
        if s not in place:
            place[s] = len(body["symbols"])
            body["symbols"].append(s)
    size = len(body["symbols"])
    for old in body["marks"].values():
        for key in ("pct", "amount"):
            old[key].extend([None] * (size - len(old[key])))
    new: Dict[str, Any] = {"pct": [None] * size, "amount": [None] * size, "source": source}
    for s, p, a in zip(symbols, pct, amount):
        new["pct"][place[s]], new["amount"][place[s]] = p, a
    body["marks"][mark] = new
    body["marks"] = {m: body["marks"][m] for m in MARKS if m in body["marks"]}
    _write(folder / "{}.json".format(day), body)
    _reindex(folder, body, keep)
    return True


def _reindex(folder: Path, body: Dict[str, Any], keep: int) -> None:
    days = {d["day"]: d["marks"] for d in index(folder)["days"]}
    days[body["day"]] = list(body["marks"])
    order: List[str] = sorted(days, reverse=True)
    for old in order[keep:]:
        (folder / "{}.json".format(old)).unlink(missing_ok=True)
    _write(folder / "index.json", {"days": [{"day": d, "marks": days[d]} for d in order[:keep]]})
