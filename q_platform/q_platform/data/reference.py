"""参考数据：时点 ST 状态、指数历史成分、全部证券（含已退市）名单。写入原始库。

这些数据回答"某一天市场上的事实是什么"，是构建股池时避免未来函数的前提：

* 某天哪些股票是 ST——不能拿今天的 ST 名单去剔除过去的股票；
* 某天沪深 300 / 中证 500 / 中证 1000 的成分股是哪些——不能拿今天的成分股回测过去；
* 某天市场上一共有哪些股票（包括后来退市的）——用来衡量幸存者偏差。

    python -m q_platform.data.reference snapshot     # 记录当天的 ST 名单和指数成分（每个交易日收盘后运行，逐日积累）
    python -m q_platform.data.reference delisted     # 交易所的终止上市名单
    python -m q_platform.data.reference history      # 用 baostock 补齐 2010 年以来的 ST、指数成分和退市股票行情（需要 pip install baostock）

表结构（日期都是 ISO 字符串，区间两端都含）：

* ``st_periods(symbol, source, start_date, end_date)``：处于风险警示（ST、*ST）的区间；
* ``st_coverage(symbol, source, start_date, end_date)``：该来源确实检查过这只股票的区间。
  覆盖范围内、又不在任何 ST 区间里的日子，才能确认"不是 ST"；覆盖范围外的日子状态未知；
* ``index_snapshots(index_code, source, effective_date, symbol)``：自 effective_date 起生效的整份成分股名单；
* ``index_coverage(index_code, source, start_date, end_date)``：该来源的成分股名单可信的区间；
* ``security_list(symbol, source, name, list_date, delist_date)``：证券名单，包括已退市的。

"某天的 ST 状态"指当天收盘后已知的状态：交易所在实施风险警示之前会先发公告，
所以收盘后抓到的简称即使已经带上了次日生效的 ST，也是当时已公开的信息。
"""

from __future__ import annotations

import argparse
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger(__name__)

DDL = """
CREATE TABLE IF NOT EXISTS st_periods (
    symbol TEXT NOT NULL, source TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    PRIMARY KEY (symbol, source, start_date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS st_coverage (
    symbol TEXT NOT NULL, source TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    PRIMARY KEY (symbol, source, start_date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS index_snapshots (
    index_code TEXT NOT NULL, source TEXT NOT NULL, effective_date TEXT NOT NULL, symbol TEXT NOT NULL,
    PRIMARY KEY (index_code, source, effective_date, symbol)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS index_coverage (
    index_code TEXT NOT NULL, source TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
    PRIMARY KEY (index_code, source, start_date)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS security_list (
    symbol TEXT NOT NULL, source TEXT NOT NULL, name TEXT, list_date TEXT, delist_date TEXT,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (symbol, source)
) WITHOUT ROWID;
"""

# 指数代码 -> 名称；snapshot 默认记录这些指数
INDEXES = {"000016": "上证50", "000300": "沪深300", "000905": "中证500", "000852": "中证1000"}
SHANGHAI = timezone(timedelta(hours=8))


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=120)
    conn.executescript(DDL)
    conn.commit()
    return conn


def iso(value: Any) -> Optional[str]:
    """各种日期写法 -> YYYY-MM-DD；无法识别时返回 None。"""

    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if text.lower() in ("", "nan", "nat", "none", "-", "--"):
        return None
    digits = text.replace("-", "").replace("/", "")[:8]
    if len(digits) == 8 and digits.isdigit():
        return "{}-{}-{}".format(digits[:4], digits[4:6], digits[6:8])
    return None


def is_a_share(symbol: str) -> bool:
    """沪深京 A 股代码（不含 B 股、基金、指数）。"""

    s = str(symbol)
    return len(s) == 6 and s.isdigit() and s.startswith(
        ("600", "601", "603", "605", "688", "689", "000", "001", "002", "003", "300", "301", "302", "4", "8", "92"))


def is_st_name(name: Any) -> bool:
    return "ST" in str(name or "").upper().replace("Ｓ", "S").replace("Ｔ", "T")


def trading_days(conn: sqlite3.Connection) -> List[str]:
    return [row[0] for row in conn.execute("SELECT trade_date FROM trade_calendar WHERE is_open = 1 ORDER BY trade_date")]


def observation_day(calendar: Sequence[str], now: Optional[datetime] = None) -> str:
    """抓取时刻对应的交易日：不晚于今天的最后一个交易日（上海时间）。"""

    today = (now or datetime.now(SHANGHAI)).astimezone(SHANGHAI).date().isoformat()
    candidates = [d for d in calendar if d <= today]
    if not candidates:
        raise ValueError("交易日历里没有不晚于 {} 的交易日".format(today))
    return candidates[-1]


def _next_day(calendar: Sequence[str], day: str) -> Optional[str]:
    later = [d for d in calendar if d > day]
    return later[0] if later else None


def _previous_day(calendar: Sequence[str], day: str) -> Optional[str]:
    earlier = [d for d in calendar if d < day]
    return earlier[-1] if earlier else None


def _extend(conn: sqlite3.Connection, table: str, keys: Dict[str, str], day: str, previous: Optional[str]) -> None:
    """把一个"当天成立"的事实并入区间表：与上一区间首尾相接则延长，否则新开一个区间。"""

    where = " AND ".join("{} = ?".format(k) for k in keys)
    last = conn.execute("SELECT start_date, end_date FROM {} WHERE {} ORDER BY start_date DESC LIMIT 1".format(table, where),
                        list(keys.values())).fetchone()
    if last and last[1] >= day:
        return                                          # 已经记录过（同一天重复运行）
    if last and previous is not None and last[1] == previous:
        conn.execute("UPDATE {} SET end_date = ? WHERE {} AND start_date = ?".format(table, where),
                     [day] + list(keys.values()) + [last[0]])
        return
    columns = list(keys) + ["start_date", "end_date"]
    conn.execute("INSERT INTO {} ({}) VALUES ({})".format(table, ", ".join(columns), ",".join("?" * len(columns))),
                 list(keys.values()) + [day, day])


# ---- 写入 ----------------------------------------------------------------------

def record_st_snapshot(conn: sqlite3.Connection, day: str, names: Dict[str, str], calendar: Sequence[str],
                       source: str = "snapshot") -> Tuple[int, int]:
    """记录某个交易日全部 A 股的 ST 状态。names: {代码: 简称}。返回（股票数, ST 数）。"""

    previous = _previous_day(calendar, day)
    st_count = 0
    with conn:
        for symbol, name in names.items():
            if not is_a_share(symbol):
                continue
            _extend(conn, "st_coverage", {"symbol": symbol, "source": source}, day, previous)
            if is_st_name(name):
                st_count += 1
                _extend(conn, "st_periods", {"symbol": symbol, "source": source}, day, previous)
    return len(names), st_count


def record_index_snapshot(conn: sqlite3.Connection, index_code: str, day: str, members: Set[str],
                          calendar: Sequence[str], source: str = "csindex") -> bool:
    """记录某个交易日的整份成分股名单。名单与上一份相同时只延长覆盖区间。返回名单是否有变化。"""

    if not members:
        raise ValueError("{} 的成分股名单为空".format(index_code))
    previous = _previous_day(calendar, day)
    latest = conn.execute(
        "SELECT MAX(effective_date) FROM index_snapshots WHERE index_code = ? AND source = ? AND effective_date <= ?",
        (index_code, source, day)).fetchone()[0]
    stored = {row[0] for row in conn.execute(
        "SELECT symbol FROM index_snapshots WHERE index_code = ? AND source = ? AND effective_date = ?",
        (index_code, source, latest))} if latest else set()
    covered = conn.execute(
        "SELECT 1 FROM index_coverage WHERE index_code = ? AND source = ? AND end_date IN (?, ?)",
        (index_code, source, day, previous)).fetchone() is not None
    changed = stored != members or not covered
    with conn:
        if changed and latest != day:
            conn.executemany("INSERT OR IGNORE INTO index_snapshots VALUES (?, ?, ?, ?)",
                             [(index_code, source, day, s) for s in sorted(members)])
        elif changed:                                   # 同一天重复运行且名单不同：以最新的为准
            conn.execute("DELETE FROM index_snapshots WHERE index_code = ? AND source = ? AND effective_date = ?",
                         (index_code, source, day))
            conn.executemany("INSERT INTO index_snapshots VALUES (?, ?, ?, ?)",
                             [(index_code, source, day, s) for s in sorted(members)])
        _extend(conn, "index_coverage", {"index_code": index_code, "source": source}, day, previous)
    return stored != members


def record_security_list(conn: sqlite3.Connection, rows: Iterable[Tuple[str, str, Optional[str], Optional[str]]],
                         source: str) -> int:
    """rows: (代码, 简称, 上市日, 退市日)。"""

    data = [(s, source, n, l, d) for s, n, l, d in rows if is_a_share(s)]
    with conn:
        conn.executemany(
            "INSERT INTO security_list(symbol, source, name, list_date, delist_date) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol, source) DO UPDATE SET name = excluded.name, list_date = excluded.list_date, "
            "delist_date = excluded.delist_date, updated_at = CURRENT_TIMESTAMP", data)
    return len(data)


# ---- 数据源：akshare（当前名单） -------------------------------------------------

def _akshare(module: Any = None) -> Any:
    if module is not None:
        return module
    import os
    os.environ.setdefault("TQDM_DISABLE", "1")
    import akshare
    return akshare


def current_names(ak: Any) -> Tuple[Dict[str, str], List[str]]:
    """三个交易所当前的 A 股简称。分别抓取，一个交易所失败不影响其他两个。返回（{代码: 简称}, 失败说明）。"""

    names: Dict[str, str] = {}
    failures: List[str] = []
    sources = (
        ("上交所主板", lambda: ak.stock_info_sh_name_code(symbol="主板A股"), "证券代码", "证券简称"),
        ("上交所科创板", lambda: ak.stock_info_sh_name_code(symbol="科创板"), "证券代码", "证券简称"),
        ("深交所", lambda: ak.stock_info_sz_name_code(symbol="A股列表"), "A股代码", "A股简称"),
        ("北交所", lambda: ak.stock_info_bj_name_code(), "证券代码", "证券简称"),
    )
    for label, load, code_col, name_col in sources:
        try:
            frame = load()
            got = {str(c).strip().zfill(6): str(n).strip() for c, n in zip(frame[code_col], frame[name_col])}
            if not got:
                raise ValueError("返回为空")
            names.update(got)
        except Exception as exc:  # noqa: BLE001
            failures.append("{}: {}".format(label, str(exc)[:120]))
    return names, failures


def snapshot(db_path: str, *, indexes: Sequence[str] = tuple(INDEXES), ak: Any = None,
             now: Optional[datetime] = None) -> Dict[str, Any]:
    """记录"当前"的 ST 名单与指数成分，归属到抓取时刻对应的交易日。每个交易日收盘后运行一次。"""

    ak = _akshare(ak)
    conn = connect(db_path)
    result: Dict[str, Any] = {"errors": []}
    try:
        calendar = trading_days(conn)
        day = observation_day(calendar, now)
        result["day"] = day
        names, failures = current_names(ak)
        for failure in failures:
            result["errors"].append("ST 名单 " + failure)
            LOG.warning("ST 名单 %s", failure)
        if names:
            # 只记录抓到的股票：没抓到的交易所，当天的 ST 状态仍是未知，而不是"不是 ST"。
            total, st = record_st_snapshot(conn, day, names, calendar)
            result["st"] = {"stocks": total, "st": st}
            LOG.info("%s ST 名单：%d 只股票中 %d 只 ST", day, total, st)
        for code in indexes:
            try:
                frame = ak.index_stock_cons_csindex(symbol=code)
                list_day = iso(frame["日期"].iloc[0]) if "日期" in frame.columns and len(frame) else day
                members = {str(s).strip().zfill(6) for s in frame["成分券代码"]}
                # 中证官网给出名单所属日期；它早于抓取日时，只能确认那一天的名单。
                as_of = min(list_day or day, day)
                changed = record_index_snapshot(conn, code, as_of, members, calendar)
                result.setdefault("indexes", {})[code] = {"as_of": as_of, "members": len(members), "changed": changed}
                LOG.info("%s %s 成分股 %d 只（名单日期 %s）%s", INDEXES.get(code, code), code, len(members), as_of,
                         "，有变化" if changed else "")
            except Exception as exc:  # noqa: BLE001
                result["errors"].append("{}: {}".format(code, exc))
                LOG.warning("指数 %s 失败: %s", code, exc)
    finally:
        conn.close()
    return result


def delisted(db_path: str, *, ak: Any = None) -> int:
    """沪深交易所的终止上市名单（北交所暂无公开接口）。"""

    ak = _akshare(ak)
    conn = connect(db_path)
    try:
        rows: List[Tuple[str, str, Optional[str], Optional[str]]] = []
        sh = ak.stock_info_sh_delist(symbol="全部")
        rows += [(str(r["公司代码"]).zfill(6), str(r["公司简称"]), iso(r["上市日期"]), iso(r["暂停上市日期"]))
                 for _, r in sh.iterrows()]
        sz = ak.stock_info_sz_delist(symbol="终止上市公司")
        rows += [(str(r["证券代码"]).zfill(6), str(r["证券简称"]), iso(r["上市日期"]), iso(r["终止上市日期"]))
                 for _, r in sz.iterrows()]
        count = record_security_list(conn, rows, "exchange_delist")
        LOG.info("终止上市 A 股 %d 只", count)
        return count
    finally:
        conn.close()


# ---- 数据源：baostock（历史） ----------------------------------------------------

_BAOSTOCK_INDEXES = {"000016": "query_sz50_stocks", "000300": "query_hs300_stocks", "000905": "query_zz500_stocks"}


def _bs_code(symbol: str) -> Optional[str]:
    s = str(symbol).zfill(6)
    if s.startswith(("6", "9")) and not s.startswith("92"):
        return "sh." + s
    if s.startswith(("0", "3")):
        return "sz." + s
    return None                                          # 北交所：baostock 不提供


def _proxy_address(env: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, int]]:
    """从 https_proxy / http_proxy 环境变量取 HTTP 代理地址（只支持 http://host:port）。"""

    import os
    from urllib.parse import urlsplit

    env = os.environ if env is None else env
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        value = (env.get(key) or "").strip()
        if value:
            parts = urlsplit(value if "://" in value else "http://" + value)
            if parts.scheme == "http" and parts.hostname:
                return parts.hostname, parts.port or 80
    return None


TUNNEL_TIMEOUT = 60.0


def _tunnel_socket_module(proxy: Tuple[str, int]) -> Any:
    """返回一个替身 socket 模块：socket().connect((host, port)) 先连代理，再用 HTTP CONNECT 打通到目标的隧道。"""

    import socket as real

    class TunnelSocket(real.socket):
        def connect(self, address: Any) -> None:  # type: ignore[override]
            host, port = address
            if self.gettimeout() is None:
                self.settimeout(TUNNEL_TIMEOUT)          # baostock 自己不设超时，断线会一直等
            super().connect(proxy)
            self.sendall("CONNECT {0}:{1} HTTP/1.1\r\nHost: {0}:{1}\r\n\r\n".format(host, port).encode("ascii"))
            head = b""
            while b"\r\n\r\n" not in head:  # 逐字节读，不吞掉隧道里的数据
                chunk = self.recv(1)
                if not chunk or len(head) > 8192:
                    raise ConnectionError("代理 {}:{} 没有正常应答 CONNECT".format(*proxy))
                head += chunk
            status = head.split(b"\r\n", 1)[0].split()
            if len(status) < 2 or status[1] != b"200":
                raise ConnectionError("代理拒绝连接 {}:{}：{}".format(host, port, head.split(b"\r\n", 1)[0].decode("latin-1")))

    class Module:
        socket = TunnelSocket

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    return Module()


def route_baostock_via_proxy(env: Optional[Dict[str, str]] = None) -> Optional[Tuple[str, int]]:
    """baostock 用原始 TCP（10030 端口）连服务器，不认 http_proxy；设置了代理时让它走 HTTP CONNECT 隧道。"""

    proxy = _proxy_address(env)
    if proxy is None:
        return None
    from baostock.util import socketutil  # type: ignore

    socketutil.socket = _tunnel_socket_module(proxy)
    LOG.info("baostock 经代理 %s:%s 连接", *proxy)
    return proxy


DENIED = 4                        # 进程退出码：数据源明确拒绝了这台机器，重试没有用，要人去处理


class Denied(RuntimeError):
    """数据源明确拒绝访问（baostock 把这台机器的出口地址列进了黑名单，错误 10001011）。

    重试、重新登录都没有用，只会让对方更不愿意放行：遇到就立刻停手，把话带到界面上，等人去联系对方。
    """


def is_denied(error: Any) -> bool:
    text = str(error)
    return isinstance(error, Denied) or "10001011" in text or "黑名单" in text


class _Session:
    """baostock 会话：网络中断（连接被断开、接收错误）时重新登录并重试。被对方拒绝（黑名单）时不重试，抛 Denied。"""

    def __init__(self, bs: Any, retries: int = 4, wait: float = 5.0) -> None:
        self.bs, self.retries, self.wait = bs, retries, wait

    def login(self) -> None:
        result = self.bs.login()
        if getattr(result, "error_code", "0") != "0":
            message = "baostock 登录失败: {}".format(getattr(result, "error_msg", ""))
            raise Denied(message) if is_denied(message) or is_denied(getattr(result, "error_code", "")) else RuntimeError(message)

    def rows(self, name: str, *args: Any, **kwargs: Any) -> List[List[str]]:
        import time

        for attempt in range(self.retries + 1):
            try:
                return _bs_rows(getattr(self.bs, name)(*args, **kwargs))
            except Exception as exc:  # noqa: BLE001
                if is_denied(exc):
                    raise Denied(str(exc)) from exc
                if attempt == self.retries or _is_request_error(exc):
                    raise
                LOG.warning("baostock %s 失败（%s），%.0f 秒后重新登录重试", name, str(exc)[:80], self.wait * (attempt + 1))
                time.sleep(self.wait * (attempt + 1))
                try:
                    self.bs.logout()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.login()
                except Denied:
                    raise
                except Exception as login_exc:  # noqa: BLE001
                    LOG.warning("重新登录失败: %s", str(login_exc)[:80])
        raise AssertionError("unreachable")


class BaostockError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__("baostock 错误 {}: {}".format(code, message))
        self.code = str(code)


def _is_request_error(exc: Exception) -> bool:
    """10004xxx 是参数错误（代码格式不对、日期越界等），重试没有用。"""

    return isinstance(exc, BaostockError) and exc.code.startswith("10004")


def _bs_rows(result: Any) -> List[List[str]]:
    if getattr(result, "error_code", "0") != "0":
        raise BaostockError(result.error_code, getattr(result, "error_msg", ""))
    rows = []
    while result.next():
        rows.append(result.get_row_data())
    return rows


def _week_ends(calendar: Sequence[str], start: str, end: str) -> List[str]:
    """每周最后一个交易日。按周查询成分股名单，同一个月里有两次调整也不会漏掉前一次。"""

    days = [d for d in calendar if start <= d <= end]
    week = [date.fromisoformat(d).isocalendar()[:2] for d in days]
    return [d for k, d in enumerate(days) if k + 1 == len(days) or week[k + 1] != week[k]]


def _month_samples(weeks: Sequence[str]) -> List[int]:
    """抽样位置：第一周（起点），加上每月最后一个周末交易日（含最后一周）。"""

    ends = [k for k, d in enumerate(weeks) if k + 1 == len(weeks) or weeks[k + 1][:7] != d[:7]]
    return sorted(set([0] + ends)) if weeks else []


def _index_history(conn: sqlite3.Connection, bs: Any, code: str, start: str, end: str,
                   calendar: Sequence[str]) -> Optional[Dict[str, Any]]:
    """某个指数的历史成分：按月抽样，名单有变化的月份再逐周细查；相同的相邻名单只保存一份。

    已有 baostock 历史时只续查覆盖结束日之后的几周，以最后一个已存版本为起点。
    """

    coverage = conn.execute("SELECT start_date, end_date FROM index_coverage WHERE index_code = ? AND source = 'baostock' "
                            "ORDER BY end_date DESC LIMIT 1", (code,)).fetchone()
    if coverage and coverage[1] >= end:
        LOG.info("%s 成分股历史已覆盖到 %s，跳过", code, coverage[1])
        return None
    last: Optional[Set[str]] = None
    if coverage:
        latest = conn.execute("SELECT MAX(effective_date) FROM index_snapshots WHERE index_code = ? AND source = 'baostock'",
                              (code,)).fetchone()[0]
        if latest:
            last = {r[0] for r in conn.execute("SELECT symbol FROM index_snapshots WHERE index_code = ? AND "
                                               "source = 'baostock' AND effective_date = ?", (code, latest))}
    resume = coverage is not None and last is not None
    first_new = _next_day(calendar, coverage[1]) if resume else None
    if resume and first_new is None:
        return None

    def members(day: str) -> Tuple[Optional[str], Set[str]]:
        rows = bs.rows(_BAOSTOCK_INDEXES[code], date=day)
        return (iso(rows[0][0]) if rows else None), {r[1].split(".")[1] for r in rows}

    weeks = _week_ends(calendar, first_new if resume else start, end)
    found: Dict[str, Set[str]] = {}
    previous_k, previous = (-1, last) if resume else (None, None)
    for k in _month_samples(weeks):
        update, current = members(weeks[k])
        if previous is not None and current != previous:
            for week in weeks[previous_k + 1: k]:              # 这个月有变化：逐周找出变化发生在哪一周
                u, m = members(week)
                if u and m:
                    found[u] = m
        if update and current:
            found[update] = current
        previous_k, previous = k, current
    if resume:
        # baostock 给的生效日是所查那一周的周一，可能早于上次的覆盖结束日；已覆盖的日子不改写
        shifted: Dict[str, Set[str]] = {}
        for effective in sorted(found):
            shifted[max(effective, first_new)] = found[effective]
        found = shifted
    elif not found:
        return None
    versions, previous_set = [], last
    for effective in sorted(found):
        if found[effective] != previous_set:
            versions.append((effective, found[effective]))
            previous_set = found[effective]
    with conn:
        if not resume:
            conn.execute("DELETE FROM index_snapshots WHERE index_code = ? AND source = 'baostock'", (code,))
            conn.execute("DELETE FROM index_coverage WHERE index_code = ? AND source = 'baostock'", (code,))
        for effective, symbols in versions:
            conn.executemany("INSERT OR REPLACE INTO index_snapshots VALUES (?, 'baostock', ?, ?)",
                             [(code, effective, s) for s in sorted(symbols)])
        if resume:
            conn.execute("UPDATE index_coverage SET end_date = ? WHERE index_code = ? AND source = 'baostock' "
                         "AND start_date = ?", (end, code, coverage[0]))
        else:
            conn.execute("INSERT INTO index_coverage VALUES (?, 'baostock', ?, ?)", (code, versions[0][0], end))
    LOG.info("%s 成分股历史%s：新增 %d 个版本，覆盖到 %s", code, "续查" if resume else "", len(versions), end)
    return {"versions": len(versions), "from": coverage[0] if resume else versions[0][0], "to": end}


_K_FIELDS = "date,open,high,low,close,volume,amount,turn,tradestatus,isST"


def _sector(symbol: str) -> str:
    if symbol.startswith(("688", "689")):
        return "科创板"
    if symbol.startswith(("300", "301", "302")):
        return "创业板"
    return "主板"


def _delisted_bars(conn: sqlite3.Connection, bs: Any, listing: Sequence[Tuple[str, str, Optional[str], Optional[str]]],
                   start: str, end: str, calendar: Sequence[str], log_every: int = 50) -> Dict[str, Any]:
    """已退市股票的不复权日线、后复权因子和逐日 ST，写入原始库（与现有新浪数据同一口径）。

    证券列表最后写：中途中断时，没写完的股票下次会重新采集。总市值（估值表）没有来源，留空。
    """

    import pandas as pd

    existing = {row[0] for row in conn.execute("SELECT symbol FROM instruments")}
    targets = [(s, n, ipo, out) for s, n, ipo, out in listing
               if out and out > start and s not in existing and _bs_code(s)]
    LOG.info("需要补采的退市股票 %d 只", len(targets))
    done, failed = 0, []
    for k, (symbol, name, ipo, out) in enumerate(targets):
        code = _bs_code(symbol)
        try:
            rows = bs.rows("query_history_k_data_plus", code, _K_FIELDS, start_date=max(start, ipo or start),
                           end_date=min(out, end), frequency="d", adjustflag="3")
            events = bs.rows("query_adjust_factor", code=code, start_date="1990-01-01", end_date=end)
        except Denied:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append(symbol)
            LOG.warning("%s 退市股票行情失败: %s", symbol, exc)
            continue
        frame = pd.DataFrame(rows, columns=_K_FIELDS.split(","))
        frame = frame.where(frame != "", None)
        if frame.empty:
            failed.append(symbol)
            continue
        write_st_rows(conn, symbol, [(iso(d), f == "1") for d, f in zip(frame["date"], frame["isST"]) if iso(d)],
                      "baostock", calendar)
        for column in ("open", "high", "low", "close", "volume", "amount", "turn"):
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
        bars = frame[(frame["tradestatus"] == "1") & (frame["volume"] > 0) & (frame["close"] > 0)].copy()
        bars["trade_date"] = bars["date"].map(iso)
        bars["turnover_rate"] = bars["turn"] / 100.0
        bars["outstanding_share"] = bars["volume"] / bars["turnover_rate"].where(bars["turnover_rate"] > 0)
        factors = pd.DataFrame([(iso(e[1]), float(e[3])) for e in events if iso(e[1]) and e[3]],
                               columns=["trade_date", "hfq_factor"]).sort_values("trade_date")
        if len(factors):
            merged = pd.merge_asof(bars[["trade_date"]].assign(_t=pd.to_datetime(bars["trade_date"])).sort_values("_t"),
                                   factors.assign(_t=pd.to_datetime(factors["trade_date"]))[["_t", "hfq_factor"]],
                                   on="_t", direction="backward")
            bars["hfq_factor"] = merged["hfq_factor"].fillna(1.0).to_numpy()   # 第一次除权之前，后复权因子为 1
        else:
            bars["hfq_factor"] = 1.0
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO daily_bars(symbol, trade_date, open, high, low, close, volume, amount, "
                "turnover_rate, outstanding_share) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(symbol, r.trade_date, r.open, r.high, r.low, r.close, r.volume, r.amount,
                  None if r.turnover_rate != r.turnover_rate else r.turnover_rate,
                  None if r.outstanding_share != r.outstanding_share else r.outstanding_share)
                 for r in bars.itertuples(index=False)])
            conn.executemany("INSERT OR REPLACE INTO adj_factors(symbol, trade_date, hfq_factor) VALUES (?,?,?)",
                             [(symbol, d, float(f)) for d, f in zip(bars["trade_date"], bars["hfq_factor"])])
            conn.execute(
                "INSERT OR REPLACE INTO instruments(symbol, name, market, asset_type, list_date, sector, source, updated_at) "
                "VALUES (?, ?, ?, 'stock', ?, ?, 'baostock_delisted', CURRENT_TIMESTAMP)",
                (symbol, name, "SH" if code.startswith("sh.") else "SZ", (ipo or "").replace("-", ""), _sector(symbol)))
        done += 1
        if log_every and (k + 1) % log_every == 0:
            LOG.info("退市股票 %d / %d", k + 1, len(targets))
    return {"targets": len(targets), "done": done, "failed": failed}


def history(db_path: str, *, start: str = "2010-01-01", end: Optional[str] = None, bs: Any = None,
            indexes: Sequence[str] = tuple(_BAOSTOCK_INDEXES), st: bool = True, delisted_bars: bool = True,
            symbols: Optional[Sequence[str]] = None, log_every: int = 200) -> Dict[str, Any]:
    """用 baostock 补齐历史：证券名单（含退市）、退市股票行情、指数成分、逐日 ST 状态。可中断后重跑。

    end 默认取原始库日线的最后一天（ST 和指数成分只需要覆盖到有行情的日子）。
    """

    if bs is None:
        try:
            import baostock as bs  # type: ignore
        except ImportError as exc:
            raise RuntimeError("需要先安装 baostock：pip install baostock") from exc
        route_baostock_via_proxy()
    conn = connect(db_path)
    raw_bs, bs = bs, _Session(bs)
    try:
        bs.login()
    except Exception:
        conn.close()
        raise
    summary: Dict[str, Any] = {"indexes": {}, "st_symbols": 0, "st_failed": []}
    try:
        calendar = trading_days(conn)
        if end is None:
            has_bars = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'daily_bars'").fetchone()
            end = (conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0] if has_bars else None) \
                or observation_day(calendar)

        # 1. 证券名单（含已退市）
        basics = bs.rows("query_stock_basic")
        listing = [(row[0].split(".")[1], row[1], iso(row[2]), iso(row[3]))
                   for row in basics if row[4] == "1" and "." in row[0]]
        summary["securities"] = record_security_list(conn, listing, "baostock")
        LOG.info("证券名单 %d 只（其中已退市 %d 只）", len(listing), sum(1 for r in listing if r[3]))

        # 2. 已退市股票的行情（补上幸存者偏差）
        if delisted_bars:
            summary["delisted"] = _delisted_bars(conn, bs, listing, start, end, calendar)

        # 3. 指数成分
        for code in indexes:
            summary["indexes"][code] = _index_history(conn, bs, code, start, end, calendar)

        # 4. 逐只股票的逐日 ST 标记
        if st:
            delisted_on = {r[0]: r[3] for r in listing}
            if symbols is None:
                symbols = sorted({r[0] for r in listing if (r[3] or "9999") >= start and (r[2] or "0000") <= end})
            done = {row[0]: row[1] for row in conn.execute(
                "SELECT symbol, MAX(end_date) FROM st_coverage WHERE source = 'baostock' GROUP BY symbol")}
            todo = [s for s in symbols if _bs_code(s) and not (
                s in done and (done[s] >= end or (delisted_on.get(s) and delisted_on[s] <= end)))]
            LOG.info("逐日 ST：%d 只股票需要采集", len(todo))
            for k, symbol in enumerate(todo):
                since = start if symbol not in done else (date.fromisoformat(done[symbol]) + timedelta(days=1)).isoformat()
                try:
                    rows = bs.rows("query_history_k_data_plus", _bs_code(symbol), "date,isST", start_date=since,
                                   end_date=end, frequency="d", adjustflag="3")
                except Denied:
                    raise
                except Exception as exc:  # noqa: BLE001
                    summary["st_failed"].append(symbol)
                    LOG.warning("%s ST 历史失败: %s", symbol, exc)
                    continue
                write_st_rows(conn, symbol, [(iso(d), flag == "1") for d, flag in rows if iso(d)], "baostock", calendar)
                summary["st_symbols"] += 1
                if log_every and (k + 1) % log_every == 0:
                    LOG.info("逐日 ST %d / %d", k + 1, len(todo))
    finally:
        raw_bs.logout()
        conn.close()
    return summary


def write_st_rows(conn: sqlite3.Connection, symbol: str, rows: Sequence[Tuple[str, bool]], source: str,
                  calendar: Optional[Sequence[str]] = None) -> None:
    """把一段连续的逐日 ST 标记（按日期升序，相邻行是相邻的交易日）并入区间表。"""

    if not rows:
        return
    rows = sorted(rows)
    calendar = calendar if calendar is not None else trading_days(conn)
    with conn:
        _merge(conn, "st_coverage", symbol, source, [(rows[0][0], rows[-1][0])], calendar)
        spans: List[Tuple[str, str]] = []
        for k, (day, flag) in enumerate(rows):
            if not flag:
                continue
            if spans and k > 0 and rows[k - 1][1] and spans[-1][1] == rows[k - 1][0]:
                spans[-1] = (spans[-1][0], day)
            else:
                spans.append((day, day))
        _merge(conn, "st_periods", symbol, source, spans, calendar)


def _merge(conn: sqlite3.Connection, table: str, symbol: str, source: str, spans: Sequence[Tuple[str, str]],
           calendar: Sequence[str]) -> None:
    """新区间与已有区间首尾相接（已有区间的结束日是新区间开始前的最后一个交易日）时合并。"""

    for start, end in spans:
        previous = _previous_day(calendar, start)
        last = conn.execute(
            "SELECT start_date FROM {} WHERE symbol = ? AND source = ? AND end_date = ?".format(table),
            (symbol, source, previous)).fetchone() if previous else None
        if last:
            conn.execute("UPDATE {} SET end_date = ? WHERE symbol = ? AND source = ? AND start_date = ?".format(table),
                         (end, symbol, source, last[0]))
        else:
            conn.execute("INSERT OR REPLACE INTO {} (symbol, source, start_date, end_date) VALUES (?, ?, ?, ?)".format(table),
                         (symbol, source, start, end))


# ---- 命令行 ----------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.data.reference", description="时点参考数据（ST、指数成分、退市名单）")
    parser.add_argument("--db", default="data/market.db")
    sub = parser.add_subparsers(dest="command", required=True)
    shot = sub.add_parser("snapshot", help="记录当天的 ST 名单和指数成分")
    shot.add_argument("--indexes", default=",".join(INDEXES))
    sub.add_parser("delisted", help="终止上市名单")
    hist = sub.add_parser("history", help="用 baostock 补齐历史 ST 与指数成分")
    hist.add_argument("--start", default="2010-01-01")
    hist.add_argument("--end", default=None)
    hist.add_argument("--no-st", action="store_true", help="不补逐日 ST")
    hist.add_argument("--no-delisted", action="store_true", help="不补退市股票行情")
    hist.add_argument("--no-index", action="store_true", help="不补指数成分")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "snapshot":
        result = snapshot(args.db, indexes=[c.strip() for c in args.indexes.split(",") if c.strip()])
        return 2 if result["errors"] else 0
    if args.command == "delisted":
        delisted(args.db)
        return 0
    try:
        summary = history(args.db, start=args.start, end=args.end, st=not args.no_st, delisted_bars=not args.no_delisted,
                          indexes=() if args.no_index else tuple(_BAOSTOCK_INDEXES))
    except Denied as exc:
        LOG.error("baostock 拒绝访问（%s）：已经停手，没有再试。要联系 baostock 解除", exc)
        return DENIED
    LOG.info("完成：%s", {k: v for k, v in summary.items() if k != "st_failed"})
    return 2 if summary["st_failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
