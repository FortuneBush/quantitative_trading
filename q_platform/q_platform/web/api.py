"""界面接口：把各模块已经算好的结果整理成 JSON。除自选股名单和自动更新的开关、间隔外全部只读，不触发任何计算。"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from q_platform import guard
from q_platform.auto.updater import STEP_LABELS
from q_platform.data.reference import SHANGHAI


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Api:
    def __init__(self, data: Path) -> None:
        self.data = data
        self._cache: Dict[str, Tuple[float, Any, Any]] = {}
        self._lock = threading.Lock()

    # ---- 小工具 ----
    def _cached(self, key: str, stamp: Any, seconds: float, build: Callable[[], Any]) -> Any:
        """stamp 不变且没超过 seconds 时直接用上次结果。"""

        with self._lock:
            hit = self._cache.get(key)
        if hit and hit[1] == stamp and time.time() - hit[0] < seconds:
            return hit[2]
        value = build()
        with self._lock:
            self._cache[key] = (time.time(), stamp, value)
        return value

    def _json(self, *parts: str) -> Any:
        path = self.data.joinpath(*parts)
        if not path.exists():
            return None
        stamp = path.stat().st_mtime_ns
        return self._cached("json:" + str(path), stamp, 1e9, lambda: json.loads(path.read_text(encoding="utf-8")))

    def _db(self, name: str) -> Optional[sqlite3.Connection]:
        path = self.data / name
        if not path.exists():
            return None
        conn = sqlite3.connect("file:{}?mode=ro".format(path.as_posix()), uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- 接口 ----
    def live(self) -> Dict[str, Any]:
        body = self._json("live", "live.json")
        gone = guard.down(self.data / "live")                           # 该在却不在的常驻进程：顶栏会提醒
        if body is None:
            return {"available": False, "down": gone}
        now = datetime.now(SHANGHAI).replace(tzinfo=None)
        age = (now - datetime.strptime(body["at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
        return dict({k: v for k, v in body.items() if k != "news"}, available=True, age=max(0, round(age)), headlines=[n for n in body["news"] if n["key"]][:8], down=gone)

    def pulse(self, days: int = 1) -> List[Dict[str, Any]]:
        """最近 days 天的盘中走势（上涨占比、涨跌停等）；minute 是交易日里的第几分钟，filled 表示由 5 分钟线补算。"""

        from q_platform.sentiment import intraday

        conn = self._db("sentiment.db")
        if conn is None:
            return []
        try:
            return intraday.merged(conn, days)
        finally:
            conn.close()

    def news(self) -> List[Dict[str, Any]]:
        body = self._json("live", "live.json")
        return body["news"] if body else []

    def atlas(self) -> Dict[str, Any]:
        """大盘页：实时采集算好的分类汇总、热力图和行业轮动（data/live/atlas.json）。"""

        return self._json("live", "atlas.json") or {"available": False}

    def replay(self, day: Optional[str] = None) -> Dict[str, Any]:
        """星图的复盘：不给日期时列出有哪些天、哪些时点；给日期时是那一天各时点全市场的涨跌幅和成交额（data/live/replay/）。"""

        if day is None:
            return self._json("live", "replay", "index.json") or {"days": []}
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ApiError(400, "日期格式不对")
        body = self._json("live", "replay", day + ".json")
        if body is None:
            raise ApiError(404, "没有 {} 的复盘数据".format(day))
        return body

    def mood(self) -> Optional[Dict[str, Any]]:
        return self._json("sentiment", "latest.json")

    def paper(self) -> List[Dict[str, Any]]:
        """模拟账户快照，叠加实时报价估算的当前净值。"""

        quotes = {w["symbol"]: w for w in (self._json("live", "live.json") or {}).get("watch", [])}
        out = []
        for path in sorted((self.data / "paper").glob("*.json")) if (self.data / "paper").exists() else []:
            a = dict(self._json("paper", path.name))
            positions, live_value, known = [], 0.0, 0
            for p in a["positions"]:
                q = quotes.get(p["symbol"])
                price = q["price"] if q and q.get("price") else None
                known += price is not None
                value = p["shares"] * price if price is not None else p["value"]
                live_value += value
                positions.append(dict(p, price=price, pct=q.get("pct") if q else None, live_value=value))
            a["positions"] = positions
            a["live"] = {"nav": a["cash"] + live_value, "quoted": known} if known else None
            out.append(a)
        return out

    def strategies(self) -> List[Dict[str, Any]]:
        from q_platform.strategy.library import STRATEGIES

        out = []
        for name, spec in STRATEGIES.items():
            s = self._json("strategy", name, "summary.json")
            if s:
                out.append(dict(s, description=spec.description, tags=list(spec.tags), rules=spec.describe()))
        return out

    def strategy(self, name: str) -> Dict[str, Any]:
        found = next((s for s in self.strategies() if s["strategy"] == name), None)
        path = self.data / "strategy" / name / "nav.csv"
        if found is None or not path.exists():
            raise ApiError(404, "没有策略 {} 的回测结果".format(name))

        def build() -> Dict[str, Any]:
            with path.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            names = [c for c in rows[0] if c not in ("date", "exposure", "positions", "cash")]
            series = {("策略" if c == "strategy" else c): [round(float(r[c]), 4) if r[c] else None for r in rows] for c in names}
            peak, drawdown = 0.0, []
            for v in series["策略"]:
                peak = max(peak, v)
                drawdown.append(round(v / peak - 1, 4))
            yearly: List[Dict[str, Any]] = []
            before: Dict[str, float] = {k: 1.0 for k in series}
            for year in sorted({r["date"][:4] for r in rows}):
                last = max(i for i, r in enumerate(rows) if r["date"][:4] == year)
                yearly.append(dict({"year": year}, **{k: round(v[last] / before[k] - 1, 4) for k, v in series.items()}))
                before = {k: v[last] for k, v in series.items()}
            report = path.with_name("report.md")
            notes = re.findall(r"^- (.+)$", report.read_text(encoding="utf-8").split("## 提示")[-1], re.M) if report.exists() and "## 提示" in report.read_text(encoding="utf-8") else []
            return {"dates": [r["date"] for r in rows], "series": series, "drawdown": drawdown, "exposure": [round(float(r["exposure"] or 0), 3) for r in rows],
                    "yearly": yearly, "notes": notes}

        risk = self._json("strategy", "drawdown.json")            # 回撤控制的研发段对比，只挂在它的底子策略上
        return dict(found, risk=risk if risk and risk["base"]["name"] == name else None, **self._cached("nav:" + name, path.stat().st_mtime_ns, 1e9, build))

    def factors(self) -> Optional[Dict[str, Any]]:
        found = self._json("factors", "latest.json")
        return dict(found, selection=self._json("factors", "selection.json"), exclusion=self._json("strategy", "exclusion.json")) if found else None

    def system(self) -> Dict[str, Any]:
        logs = sorted((self.data / "logs").glob("daily-????-??-??.log")) if (self.data / "logs").exists() else []
        update = self._cached("update", logs[-1].stat().st_mtime_ns if logs else 0, 60, lambda: self._update(logs[-1])) if logs else None
        live = self._json("live", "live.json") or {}
        return {"update": update, "coverage": self._cached("coverage", int(time.time() // 900), 1800, self._coverage),
                "sources": live.get("status", {}), "live_at": live.get("at"), "files": self._files(), "guard": guard.events(self.data / "live")[-6:]}

    def _update(self, path: Path) -> Dict[str, Any]:
        steps: List[Dict[str, Any]] = []
        jobs = total = 0
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("== 每日更新"):                       # 同一个目标日又跑了一遍（重试，或上一遍被中断）：只看最近这一遍
                    steps, jobs, total = [], 0, 0
                    continue
                m = re.match(r"\[(\S+ \S+)\] ([▶◀]) (\w+)(?: 退出码 (\d+)，用时 (\d+)s)?", line)
                if m and m.group(2) == "▶":
                    steps.append({"name": m.group(3), "label": STEP_LABELS.get(m.group(3), m.group(3)), "at": m.group(1), "state": "running"})
                elif m and steps:
                    steps[-1].update(state={"0": "ok", "2": "partial", "4": "denied"}.get(m.group(4), "failed"), seconds=int(m.group(5)))
                elif " rows=" in line:
                    jobs += 1
                elif "dataset jobs outstanding" in line and not total:
                    total = int(re.search(r"(\d+) dataset jobs", line).group(1))  # type: ignore[union-attr]
        if steps and steps[-1]["name"] == "market" and steps[-1]["state"] == "running" and total:
            steps[-1]["progress"] = min(0.99, jobs / total)
        return {"target": path.stem[6:], "steps": steps, "running": bool(steps) and steps[-1]["state"] == "running"}

    def _coverage(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []

        def add(label: str, db: str, sql: str, unit: str, note: str = "") -> None:
            conn = self._db(db)
            if conn is None:
                return
            try:
                row = conn.execute(sql).fetchone()
                out.append({"label": label, "count": row[0], "unit": unit, "first": row[1], "last": row[2], "note": note})
            except sqlite3.OperationalError:
                pass
            finally:
                conn.close()

        add("股票日线", "clean.db", "SELECT SUM(rows), MIN(first_date), MAX(last_date) FROM symbol_state WHERE asset_type = 'stock'", "行", "含 2010 年以来退市的股票")
        add("ETF 日线", "clean.db", "SELECT SUM(rows), MIN(first_date), MAX(last_date) FROM symbol_state WHERE asset_type = 'etf'", "行")
        add("股票", "clean.db", "SELECT COUNT(*), MIN(first_date), MAX(last_date) FROM symbol_state WHERE asset_type = 'stock'", "只")
        add("指数日线", "market.db", "SELECT COUNT(DISTINCT index_code), MIN(trade_date), MAX(trade_date) FROM index_bars", "个", "宽基指数")
        add("时点 ST 记录", "market.db", "SELECT COUNT(DISTINCT symbol), MIN(start_date), MAX(end_date) FROM st_coverage", "只", "不含北交所历史")
        add("申万行业归属", "sentiment.db", "SELECT COUNT(DISTINCT symbol), MIN(start_date), MAX(start_date) FROM industry", "只", "按当时归属")
        add("题材成分", "sentiment.db", "SELECT COUNT(*), MIN(first_seen), MAX(last_seen) FROM boards WHERE kind = 'theme'", "个", "逐日快照积累")
        add("快讯", "sentiment.db", "SELECT COUNT(*), MIN(published_at), MAX(published_at) FROM news", "条", "持续积累")
        return out

    def _files(self) -> List[Dict[str, Any]]:
        out = []
        for name, label in (("market.db", "原始库"), ("clean.db", "清洗库"), ("sentiment.db", "情绪与资讯库"), ("paper.db", "模拟盘账本")):
            path = self.data / name
            if path.exists():
                out.append({"name": name, "label": label, "bytes": path.stat().st_size})
        return out

    # ---- 自选股 ----
    def _names(self) -> Dict[str, str]:
        def build() -> Dict[str, str]:
            conn = self._db("market.db")
            if conn is None:
                return {}
            try:
                return {r[0]: re.sub(r"\s+", "", r[1] or "") for r in conn.execute("SELECT symbol, name FROM instruments WHERE asset_type = 'stock' AND COALESCE(source, '') != 'baostock_delisted'")}
            finally:
                conn.close()

        return self._cached("names", 0, 3600, build)

    def search(self, text: str) -> List[Dict[str, str]]:
        text = text.strip()
        if not text:
            return []
        hits = [(s, n) for s, n in self._names().items() if s.startswith(text) or text in n]
        return [{"symbol": s, "name": n} for s, n in sorted(hits, key=lambda x: (not x[1].startswith(text), x[0]))[:8]]

    def watchlist(self) -> List[Dict[str, str]]:
        path = self.data / "watchlist.txt"
        names = self._names()
        codes = [line.split("#")[0].strip() for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [{"symbol": c, "name": names.get(c, c)} for c in dict.fromkeys(codes) if re.fullmatch(r"\d{6}", c)]

    def change_watchlist(self, action: str, symbol: str) -> List[Dict[str, str]]:
        if action not in ("add", "remove") or not re.fullmatch(r"\d{6}", symbol or ""):
            raise ApiError(400, "参数不对")
        if action == "add" and symbol not in self._names():
            raise ApiError(404, "没有代码 {}".format(symbol))
        path = self.data / "watchlist.txt"
        with self._lock:
            lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
            lines = [x for x in lines if x.split("#")[0].strip() != symbol]
            if action == "add":
                lines.append("{}  # {}".format(symbol, self._cache.get("names", (0, 0, {}))[2].get(symbol, "")))
            temporary = path.with_suffix(".tmp")
            temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
            temporary.replace(path)
        return self.watchlist()

    # ---- 自动更新 ----
    def auto(self) -> Dict[str, Any]:
        """自动更新的开关、间隔和现状（常驻进程 q_platform.auto 写的）。"""

        from q_platform.auto import updater

        return updater.summary(self.data)

    def set_auto(self, enabled: Any, minutes: Any) -> Dict[str, Any]:
        """只改设置文件，常驻进程下次醒来（十几秒内）照新的做；这里不启动任何更新。"""

        from q_platform.auto import updater

        try:
            updater.write_config(self.data, enabled, minutes)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        return self.auto()
