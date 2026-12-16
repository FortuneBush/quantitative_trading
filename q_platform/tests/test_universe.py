"""股池与时点参考数据的测试。全部使用临时数据库里构造的小数据，不访问网络。"""

import sqlite3
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from q_platform.clean.pipeline import build
from q_platform.data import reference
from q_platform.data.storage import SQLiteStorage
from q_platform.universe import PoolData, PoolSpec, UncoveredDates, build_pool, rebalance_dates
from q_platform.universe.pool import csi_reviews


def weekdays(start: str, count: int):
    day, out = date.fromisoformat(start), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


DAYS = weekdays("2024-01-02", 520)                    # 2024-01-02 ~ 2025-12-29
SYMBOLS = ["600001", "600002", "600003", "600004", "600005", "600006", "300001"]
SIZE = {s: k + 1 for k, s in enumerate(SYMBOLS)}      # 600001 最小 … 300001 最大


def make_raw(path, *, last_day=None, suspend=None, st=None, indexes=None, young=None, hot_after=None):
    """构造一个原始库。st: {代码: (开始日, 结束日)}；indexes: {指数: [(生效日, {成分})]}，覆盖 DAYS 全程。"""

    days = [d for d in DAYS if last_day is None or d <= last_day]
    with SQLiteStorage(path) as db:
        db.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": DAYS, "is_open": 1}))
        db.upsert_dataframe("instruments", pd.DataFrame({
            "symbol": SYMBOLS, "name": SYMBOLS, "market": ["SH"] * 6 + ["SZ"], "asset_type": "stock",
            "list_date": [(young or {}).get(s, "20100104") for s in SYMBOLS]}))
        for symbol in SYMBOLS:
            k = SIZE[symbol]
            listed = (young or {}).get(symbol)
            sym_days = [d for d in days if listed is None or d >= "{}-{}-{}".format(listed[:4], listed[4:6], listed[6:])]
            sym_days = [d for d in sym_days if not (suspend and symbol in suspend and suspend[symbol][0] <= d <= suspend[symbol][1])]
            volume = np.full(len(sym_days), k * 1e6)
            if hot_after and symbol in hot_after:
                volume[np.array(sym_days) > hot_after[symbol]] = 10e6      # 换手率 10%
            close = 10.0 + 0.001 * np.arange(len(sym_days))
            db.upsert_dataframe("daily_bars", pd.DataFrame({
                "symbol": symbol, "trade_date": sym_days, "open": close, "high": close * 1.01, "low": close * 0.99,
                "close": close, "volume": volume, "amount": volume * close, "outstanding_share": 1e8}))
            db.upsert_dataframe("adj_factors", pd.DataFrame({"symbol": symbol, "trade_date": sym_days, "hfq_factor": 1.0}))
            db.upsert_dataframe("valuations", pd.DataFrame({
                "symbol": symbol, "trade_date": sym_days[::5], "total_mv": k * 1e9 * close[::5] / 10 / 1e8}))
    conn = reference.connect(str(path))
    with conn:
        for symbol, (start, end) in (st or {}).items():
            conn.execute("INSERT INTO st_periods VALUES (?, 'test', ?, ?)", (symbol, start, end))
        for symbol in SYMBOLS:
            conn.execute("INSERT INTO st_coverage VALUES (?, 'test', ?, ?)", (symbol, DAYS[0], DAYS[-1]))
        for code, snapshots in (indexes or {}).items():
            for effective, members in snapshots:
                conn.executemany("INSERT INTO index_snapshots VALUES (?, 'csindex', ?, ?)",
                                 [(code, effective, s) for s in members])
            conn.execute("INSERT INTO index_coverage VALUES (?, 'csindex', ?, ?)", (code, snapshots[0][0], DAYS[-1]))
    conn.close()


def pool_on(tmp_path, name, spec, dates, **raw):
    raw_path, clean_path = tmp_path / (name + "_raw.db"), tmp_path / (name + "_clean.db")
    make_raw(raw_path, **raw)
    build(raw_path, clean_path, log=lambda _m: None)
    with PoolData(clean_path, raw_path) as data:
        return build_pool(data, spec, dates)


# ---- 时点 ST：未来的 ST 不能剔除过去的股票 -------------------------------------------

def test_stock_designated_st_later_stays_in_earlier_pools(tmp_path):
    st_from = DAYS[300]
    pool = pool_on(tmp_path, "st", PoolSpec(min_days_listed=0), [DAYS[299], DAYS[300], DAYS[400]],
                   st={"600002": (st_from, DAYS[-1])})
    assert "600002" in pool.on(DAYS[299])                 # 被 ST 之前：正常入池
    assert "600002" not in pool.on(DAYS[300])             # 当天起剔除
    assert "600002" not in pool.on(DAYS[400])
    diag = pool.diagnostics.set_index("trade_date")
    assert diag.loc[DAYS[299], "st"] == 0 and diag.loc[DAYS[300], "st"] == 1
    assert diag["st_unknown"].sum() == 0                  # 每天的 ST 状态都有时点依据


def test_removed_from_st_rejoins_the_pool(tmp_path):
    pool = pool_on(tmp_path, "unst", PoolSpec(min_days_listed=0), [DAYS[100], DAYS[150], DAYS[201]],
                   st={"600003": (DAYS[120], DAYS[200])})
    assert ["600003" in pool.on(d) for d in (DAYS[100], DAYS[150], DAYS[201])] == [True, False, True]


# ---- 停牌、次新 ------------------------------------------------------------------

def test_suspended_and_new_listings_are_excluded(tmp_path):
    listed = DAYS[250].replace("-", "")
    spec = PoolSpec(min_days_listed=60)
    pool = pool_on(tmp_path, "susp", spec, [DAYS[260], DAYS[402], DAYS[420]],
                   suspend={"600004": (DAYS[400], DAYS[410])}, young={"600006": listed})
    assert "600004" not in pool.on(DAYS[402]) and "600004" in pool.on(DAYS[420])
    assert "600006" not in pool.on(DAYS[260])             # 上市 10 个交易日
    assert "600006" in pool.on(DAYS[420])                 # 上市满 60 个自然日
    diag = pool.diagnostics.set_index("trade_date")
    assert diag.loc[DAYS[402], "suspended"] == 1
    assert diag.loc[DAYS[260], "new_listing"] == 1
    assert diag.loc[DAYS[260], "base"] == len(SYMBOLS)    # 当天已上市的全部股票


# ---- 排序股池：只看过去 -------------------------------------------------------------

def test_rank_pool_uses_trailing_window_only(tmp_path):
    spec = PoolSpec(rank_by="turnover", window=20, top=2, min_days_listed=0)
    hot = DAYS[300]                                       # 600001 之后成交突然放大
    pool = pool_on(tmp_path, "rank", spec, [DAYS[300], DAYS[305], DAYS[330]], hot_after={"600001": hot})
    assert pool.on(DAYS[300]) == ["300001", "600006"]     # 换手率最高的两只
    assert pool.on(DAYS[305]) == ["300001", "600006"]     # 放量 5 天，20 日均值还没超过
    assert pool.on(DAYS[330])[0] == "600001"              # 20 日均值已经最高
    scores = pool.members.set_index(["trade_date", "symbol"])["score"]
    assert scores[(DAYS[300], "300001")] == pytest.approx(0.07)


def test_pool_on_a_date_does_not_depend_on_later_data(tmp_path):
    """核心性质：t 日的股池与 t 日之后有没有数据、数据是什么完全无关。"""

    cut = DAYS[350]
    spec = PoolSpec(rank_by="amount", window=20, top=3, min_days_listed=60)
    kwargs = dict(st={"600005": (DAYS[360], DAYS[-1])}, hot_after={"600002": DAYS[351]},
                  suspend={"600003": (DAYS[352], DAYS[355])})
    full = pool_on(tmp_path, "full", spec, [DAYS[340], cut], **kwargs)
    truncated = pool_on(tmp_path, "cut", spec, [DAYS[340], cut], last_day=cut, **kwargs)
    pd.testing.assert_frame_equal(full.members, truncated.members)
    pd.testing.assert_frame_equal(full.diagnostics, truncated.diagnostics)


# ---- 指数股池：只用当时有效的成分名单 -------------------------------------------------

def test_index_pool_uses_constituents_effective_on_each_date(tmp_path):
    indexes = {"000300": [(DAYS[100], {"600001", "600002"}), (DAYS[200], {"600001", "600004", "999999"})]}
    spec = PoolSpec(base="000300", min_days_listed=0)
    pool = pool_on(tmp_path, "idx", spec, [DAYS[100], DAYS[199], DAYS[200], DAYS[300]], indexes=indexes)
    assert pool.on(DAYS[199]) == ["600001", "600002"]
    assert pool.on(DAYS[200]) == ["600001", "600004"]
    diag = pool.diagnostics.set_index("trade_date")
    assert diag.loc[DAYS[300], "no_data"] == 1            # 999999 在库里没有行情（如已退市）
    assert any("幸存者偏差" in note for note in pool.notes)


def test_index_pool_refuses_dates_without_point_in_time_constituents(tmp_path):
    indexes = {"000300": [(DAYS[100], {"600001", "600002"})]}
    raw_path, clean_path = tmp_path / "raw.db", tmp_path / "clean.db"
    make_raw(raw_path, indexes=indexes)
    build(raw_path, clean_path, log=lambda _m: None)
    with PoolData(clean_path, raw_path) as data:
        with pytest.raises(UncoveredDates, match="不能用当前名单代替历史名单"):
            build_pool(data, PoolSpec(base="000300"), [DAYS[50]])     # 名单生效之前
        with pytest.raises(UncoveredDates):
            build_pool(data, PoolSpec(base="000905"), [DAYS[150]])    # 完全没有这个指数的数据


# ---- 中证 1000 近似 ----------------------------------------------------------------

def test_csi_review_schedule():
    calendar = weekdays("2025-12-01", 300)
    reviews = dict((e, c) for c, e in csi_reviews(calendar, 2026, 2026))
    # 2026 年 6 月 12 日、12 月 11 日是第二个星期五，次一交易日生效；数据截至 4/30、10/30（10/31 是周六）
    assert reviews == {"2026-06-15": "2026-04-30", "2026-12-14": "2026-10-30"}


def test_csi1000_proxy_excludes_csi800_and_illiquid_and_changes_only_on_review_dates(tmp_path):
    indexes = {"000300": [(DAYS[0], {"300001"})], "000905": [(DAYS[0], {"600006"})]}
    spec = PoolSpec(base="csi1000_proxy", min_days_listed=0)
    june, december = "2024-06-17", "2024-12-16"
    dates = [june, "2024-07-01", "2024-12-13", december]
    pool = pool_on(tmp_path, "csi", spec, dates, indexes=indexes, hot_after={"600001": "2024-11-01"})
    members = {d: set(pool.on(d)) for d in dates}
    assert "300001" not in members[june] and "600006" not in members[june]   # 中证 800 成分
    assert "600001" not in members[june]                  # 成交额后 20%
    assert members[june] == {"600002", "600003", "600004", "600005"}
    assert members["2024-07-01"] == members[june] == members["2024-12-13"]  # 两次定期调整之间不变
    # 11 月才放量：12 月调整的数据截至 10/31，不会用到 11 月的成交
    assert "600001" not in members[december]


def test_rebalance_dates():
    calendar = weekdays("2024-01-01", 40)
    weekly = rebalance_dates(calendar, "2024-01-01", "2024-02-23", "W")
    assert weekly[:3] == ["2024-01-05", "2024-01-12", "2024-01-19"] and all(pd.Timestamp(d).weekday() == 4 for d in weekly)
    assert rebalance_dates(calendar, "2024-01-01", "2024-02-23", "M") == ["2024-01-31", "2024-02-23"]


def test_pool_spec_validation():
    with pytest.raises(ValueError):
        PoolSpec(base="hs300")
    with pytest.raises(ValueError):
        PoolSpec(top=100)                                 # 只给数量没给排序字段
    assert "剔除 ST" in PoolSpec(rank_by="turnover", top=1000).describe()


# ---- 参考数据的写入 -----------------------------------------------------------------

def test_st_snapshots_build_contiguous_periods(tmp_path):
    path = str(tmp_path / "ref.db")
    conn = reference.connect(path)
    calendar = weekdays("2026-12-01", 10)
    names = {"600001": "*ST甲", "600002": "乙股份", "900901": "B股"}
    reference.record_st_snapshot(conn, calendar[0], names, calendar)
    reference.record_st_snapshot(conn, calendar[1], names, calendar)
    reference.record_st_snapshot(conn, calendar[1], names, calendar)                 # 同一天重复运行
    reference.record_st_snapshot(conn, calendar[2], {"600001": "甲公司", "600002": "ST乙"}, calendar)
    reference.record_st_snapshot(conn, calendar[5], {"600001": "甲公司", "600002": "ST乙"}, calendar)  # 中间漏了两天
    periods = conn.execute("SELECT symbol, start_date, end_date FROM st_periods ORDER BY 1, 2").fetchall()
    coverage = conn.execute("SELECT symbol, start_date, end_date FROM st_coverage WHERE symbol = '600001' ORDER BY 2").fetchall()
    assert periods == [("600001", calendar[0], calendar[1]), ("600002", calendar[2], calendar[2]),
                       ("600002", calendar[5], calendar[5])]
    assert coverage == [("600001", calendar[0], calendar[2]), ("600001", calendar[5], calendar[5])]
    assert conn.execute("SELECT COUNT(*) FROM st_coverage WHERE symbol = '900901'").fetchone()[0] == 0   # 不是 A 股
    conn.close()


def test_index_snapshots_store_only_changes(tmp_path):
    conn = reference.connect(str(tmp_path / "ref.db"))
    calendar = weekdays("2026-12-01", 10)
    assert reference.record_index_snapshot(conn, "000300", calendar[0], {"600001", "600002"}, calendar)
    assert not reference.record_index_snapshot(conn, "000300", calendar[1], {"600001", "600002"}, calendar)
    assert reference.record_index_snapshot(conn, "000300", calendar[2], {"600001", "600003"}, calendar)
    versions = conn.execute("SELECT effective_date, COUNT(*) FROM index_snapshots GROUP BY 1 ORDER BY 1").fetchall()
    assert versions == [(calendar[0], 2), (calendar[2], 2)]
    assert conn.execute("SELECT start_date, end_date FROM index_coverage").fetchall() == [(calendar[0], calendar[2])]
    conn.close()


class FakeResult:
    def __init__(self, rows, error_code="0"):
        self.rows, self.error_code, self.error_msg = list(rows), error_code, ""

    def next(self):
        return bool(self.rows)

    def get_row_data(self):
        return self.rows.pop(0)


class FakeBaostock:
    """模仿 baostock 的接口形状：login / query_* 返回带 next() / get_row_data() 的结果集。"""

    def __init__(self, calendar):
        self.calendar, self.k_calls, self.index_calls = calendar, [], []

    def login(self):
        return FakeResult([])

    def logout(self):
        return None

    def query_stock_basic(self):
        return FakeResult([["sh.600001", "甲", "2010-01-04", "", "1", "1"],
                           ["sz.000002", "乙退", "2010-01-04", self.calendar[5], "1", "0"],
                           ["sh.000001", "上证指数", "1991-07-15", "", "2", "1"]])

    def query_hs300_stocks(self, date):
        self.index_calls.append(date)
        # 名单在第 3 周换了一次；返回的 updateDate 是所在周的周一
        monday = (pd.Timestamp(date) - pd.Timedelta(days=pd.Timestamp(date).weekday())).strftime("%Y-%m-%d")
        members = ["sh.600001", "sz.000002"] if date < self.calendar[10] else ["sh.600001"]
        return FakeResult([[monday, code, "x"] for code in members])

    def query_history_k_data_plus(self, code, fields, start_date, end_date, frequency, adjustflag):
        self.k_calls.append((code, fields, start_date))
        flags = {"sh.600001": "0011100", "sz.000002": "1100000"}[code]
        days = [d for d in self.calendar if start_date <= d <= end_date]
        if fields == "date,isST":
            return FakeResult([[d, flags[self.calendar.index(d) % 7]] for d in days])
        rows = []
        for d in days:
            k = self.calendar.index(d)
            close = 10.0 if k < 3 else 4.75                      # 第 3 天：10 送 10 并派 0.5 元 -> 参考价 4.75
            status = "0" if k == 4 else "1"                      # 第 4 天停牌
            rows.append([d, str(close), str(close), str(close), str(close), "0" if status == "0" else "1000",
                         "0" if status == "0" else str(close * 1000), "" if status == "0" else "0.5", status,
                         flags[k % 7]])
        return FakeResult(rows)

    def query_adjust_factor(self, code, start_date, end_date):
        return FakeResult([[code, self.calendar[3], "0.5", "2.105263", "0.5"]])


def test_baostock_history_with_fake_module(tmp_path):
    path = str(tmp_path / "ref.db")
    calendar = weekdays("2026-11-02", 30)
    with SQLiteStorage(path) as db:
        db.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": calendar, "is_open": 1}))
        db.upsert_dataframe("instruments", pd.DataFrame({"symbol": ["600001"], "name": ["甲"], "market": ["SH"],
                                                         "asset_type": ["stock"], "list_date": ["20100104"]}))
        db.upsert_dataframe("daily_bars", pd.DataFrame({"symbol": "600001", "trade_date": calendar, "open": 10.0,
                                                        "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1.0}))
    fake = FakeBaostock(calendar)
    summary = reference.history(path, start=calendar[0], bs=fake, indexes=["000300"])
    assert summary["securities"] == 2 and summary["st_symbols"] == 1          # 退市股票的 ST 在补行情时已经写入
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT symbol, delist_date FROM security_list ORDER BY 1").fetchall() == [
        ("000002", calendar[5]), ("600001", None)]
    # 指数：只保留两个不同的版本，变化所在的周通过逐周细查找到
    versions = conn.execute("SELECT effective_date, COUNT(*) FROM index_snapshots GROUP BY 1 ORDER BY 1").fetchall()
    assert [n for _, n in versions] == [2, 1] and versions[1][0] == "2026-11-16"
    assert len(fake.index_calls) < len(reference._week_ends(calendar, calendar[0], calendar[-1])) + 2
    assert conn.execute("SELECT end_date FROM index_coverage").fetchone()[0] == calendar[-1]
    # 退市股票：停牌日不写日线；送转前后的后复权因子 1 -> 2.105263
    bars = conn.execute("SELECT trade_date, close, volume, turnover_rate, outstanding_share FROM daily_bars "
                        "WHERE symbol = '000002' ORDER BY 1").fetchall()
    assert [b[0] for b in bars] == [calendar[k] for k in (0, 1, 2, 3, 5)]
    assert bars[0][1:] == (10.0, 1000.0, 0.005, 200000.0)
    factors = [f for _, f in conn.execute("SELECT trade_date, hfq_factor FROM adj_factors WHERE symbol = '000002' ORDER BY 1")]
    assert factors == [1.0, 1.0, 1.0, pytest.approx(2.105263), pytest.approx(2.105263)]
    assert 10.0 * 1.0 == pytest.approx(4.75 * 2.105263, rel=1e-6)         # 复权后除权日没有假的涨跌
    assert conn.execute("SELECT source, list_date FROM instruments WHERE symbol = '000002'").fetchone() == (
        "baostock_delisted", "20100104")
    assert conn.execute("SELECT symbol, start_date, end_date FROM st_periods ORDER BY 1").fetchall() == [
        ("000002", calendar[0], calendar[1]), ("600001", calendar[2], calendar[4]), ("600001", calendar[9], calendar[11]),
        ("600001", calendar[16], calendar[18]), ("600001", calendar[23], calendar[25])]
    # 再跑一次：都已覆盖，不再请求逐日数据；退市股票也不会重复补采
    fake.k_calls.clear()
    reference.history(path, start=calendar[0], bs=fake, indexes=[])
    assert fake.k_calls == []
    conn.close()


def test_baostock_session_relogs_in_and_retries_after_network_errors(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class Flaky:
        def __init__(self):
            self.calls, self.logins = 0, 0

        def login(self):
            self.logins += 1
            return FakeResult([])

        def logout(self):
            return None

        def query_stock_basic(self):
            self.calls += 1
            if self.calls < 3:
                return FakeResult([], error_code="10002007")         # 网络接收错误
            return FakeResult([["sh.600001", "甲", "2010-01-04", "", "1", "1"]])

    flaky = Flaky()
    session = reference._Session(flaky, retries=4, wait=0)
    assert session.rows("query_stock_basic") == [["sh.600001", "甲", "2010-01-04", "", "1", "1"]]
    assert flaky.calls == 3 and flaky.logins == 2
    always = reference._Session(type("Down", (Flaky,), {"query_stock_basic": lambda self: FakeResult([], "10002007")})(),
                                retries=2, wait=0)
    with pytest.raises(RuntimeError, match="10002007"):
        always.rows("query_stock_basic")


def test_proxy_address_parsing():
    assert reference._proxy_address({}) is None
    assert reference._proxy_address({"https_proxy": "http://10.0.0.1:3128"}) == ("10.0.0.1", 3128)
    assert reference._proxy_address({"HTTP_PROXY": "10.0.0.2:8080"}) == ("10.0.0.2", 8080)
    assert reference._proxy_address({"https_proxy": "socks5://10.0.0.3:1080"}) is None   # 只支持 HTTP 代理


def _fake_proxy(reply: bytes):
    """本机回环上的假代理：收到 CONNECT 后回 reply；隧道建立后把收到的数据原样加前缀返回。"""
    import socket
    import threading

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    seen = {}

    def serve():
        conn, _ = server.accept()
        with conn:
            head = b""
            while b"\r\n\r\n" not in head:
                head += conn.recv(1024)
            seen["request"] = head.split(b"\r\n", 1)[0]
            conn.sendall(reply)
            if reply.startswith(b"HTTP/1.1 200"):
                conn.sendall(b"echo:" + conn.recv(1024))
        server.close()

    threading.Thread(target=serve, daemon=True).start()
    return server.getsockname(), seen


def test_tunnel_socket_connects_through_proxy():
    proxy, seen = _fake_proxy(b"HTTP/1.1 200 Connection established\r\n\r\n")
    module = reference._tunnel_socket_module(proxy)
    sock = module.socket(module.AF_INET, module.SOCK_STREAM)
    sock.settimeout(5)
    sock.connect(("public-api.baostock.com", 10030))
    sock.sendall(b"hello")
    assert sock.recv(1024) == b"echo:hello"
    sock.close()
    assert seen["request"] == b"CONNECT public-api.baostock.com:10030 HTTP/1.1"


def test_tunnel_socket_reports_refusal():
    proxy, _ = _fake_proxy(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    module = reference._tunnel_socket_module(proxy)
    sock = module.socket(module.AF_INET, module.SOCK_STREAM)
    sock.settimeout(5)
    with pytest.raises(ConnectionError, match="403"):
        sock.connect(("public-api.baostock.com", 10030))
    sock.close()


def test_session_does_not_retry_request_errors():
    class FakeResult:
        error_code, error_msg = "10004011", "股票代码未标识sh或sz"

    class Bad:
        calls = 0

        def query_history_k_data_plus(self, *args, **kwargs):
            Bad.calls += 1
            return FakeResult()

    session = reference._Session(Bad(), retries=4, wait=0)
    with pytest.raises(reference.BaostockError, match="10004011"):
        session.rows("query_history_k_data_plus", "bj.920001", "date")
    assert Bad.calls == 1


@pytest.mark.parametrize("first_end", [5, 8, 12])
def test_index_history_resumes_after_coverage(tmp_path, first_end):
    """分两次采集（先到第 first_end 天，再到最后）与一次采完结果相同；续查只请求覆盖之后的几周。"""
    calendar = weekdays("2026-11-02", 30)

    def fresh(name):
        path = str(tmp_path / name)
        with SQLiteStorage(path) as db:
            db.upsert_dataframe("trade_calendar", pd.DataFrame({"trade_date": calendar, "is_open": 1}))
        return path

    def versions(path):
        conn = sqlite3.connect(path)
        try:
            return (conn.execute("SELECT effective_date, GROUP_CONCAT(symbol) FROM index_snapshots "
                                 "GROUP BY 1 ORDER BY 1").fetchall(),
                    conn.execute("SELECT start_date, end_date FROM index_coverage").fetchall())
        finally:
            conn.close()

    once = fresh("once.db")
    reference.history(once, start=calendar[0], end=calendar[-1], bs=FakeBaostock(calendar), indexes=["000300"],
                      st=False, delisted_bars=False)
    twice = fresh("twice.db")
    reference.history(twice, start=calendar[0], end=calendar[first_end], bs=FakeBaostock(calendar), indexes=["000300"],
                      st=False, delisted_bars=False)
    fake = FakeBaostock(calendar)
    reference.history(twice, start=calendar[0], end=calendar[-1], bs=fake, indexes=["000300"],
                      st=False, delisted_bars=False)
    assert versions(twice) == versions(once)
    assert versions(once)[0] == [("2026-11-02", "000002,600001"), ("2026-11-16", "600001")]
    assert all(day > calendar[first_end] for day in fake.index_calls)
