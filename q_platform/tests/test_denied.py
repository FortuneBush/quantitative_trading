"""数据源明确拒绝这台机器（baostock 的黑名单）时：立刻停手，不重试、不重新登录，用退出码 4 把话带出去。"""

import sqlite3

import pytest

from q_platform.auto import __main__ as auto_cli
from q_platform.auto import updater
from q_platform.data import fast_bars, reference
from q_platform.data.reference import DENIED, BaostockError, Denied, _Session, is_denied


class Result:
    def __init__(self, code="0", message="", rows=()):
        self.error_code, self.error_msg, self._rows, self._at = code, message, list(rows), -1

    def next(self):
        self._at += 1
        return self._at < len(self._rows)

    def get_row_data(self):
        return self._rows[self._at]


class Bao:
    """假的 baostock：前 allow 次查询正常，之后一律"黑名单用户"；记下登录和查询各发生了几次。"""

    def __init__(self, allow=0, flaky=0):
        self.allow, self.flaky, self.logins, self.queries, self.logouts = allow, flaky, 0, 0, 0

    def login(self):
        self.logins += 1
        return Result() if self.queries < self.allow or self.flaky else Result("10001011", "黑名单用户，请与管理员联系")

    def logout(self):
        self.logouts += 1

    def query_history_k_data_plus(self, code, fields, **kw):
        self.queries += 1
        if self.flaky:
            self.flaky -= 1
            return Result("10002007", "网络接收错误")
        if self.queries > self.allow:
            return Result("10001011", "黑名单用户，请与管理员联系")
        return Result(rows=[[kw["end_date"], "1"]])


def test_is_denied_knows_the_blacklist_from_other_failures():
    assert is_denied(BaostockError("10001011", "黑名单用户，请与管理员联系")) and is_denied("baostock 登录失败: 黑名单用户，请与管理员联系") and is_denied(Denied("x"))
    assert not is_denied(BaostockError("10002007", "网络接收错误")) and not is_denied(RuntimeError("超时")) and not is_denied("")
    assert issubclass(Denied, RuntimeError)                                # 原来接 RuntimeError 的地方照样接得住


def test_session_does_not_retry_or_log_in_again_once_refused(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    bao = Bao(allow=1)
    session = _Session(bao, retries=4, wait=0)
    session.login()
    assert session.rows("query_history_k_data_plus", "sh.600000", "date,isST", end_date="2026-12-28") == [["2026-12-28", "1"]]
    with pytest.raises(Denied, match="黑名单"):
        session.rows("query_history_k_data_plus", "sh.600001", "date,isST", end_date="2026-12-28")
    assert bao.queries == 2 and bao.logins == 1                            # 只碰了一次壁：没有再试，也没有重新登录
    with pytest.raises(Denied):
        session.login()
    flaky = Bao(allow=9, flaky=2)                                          # 普通的网络错误照旧重新登录再试
    assert _Session(flaky, retries=4, wait=0).rows("query_history_k_data_plus", "sh.600000", "date,isST", end_date="2026-12-28") and flaky.logins == 2


def make_db(path, symbols):
    conn = reference.connect(str(path))
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS instruments (symbol TEXT PRIMARY KEY, asset_type TEXT, source TEXT);
        CREATE TABLE IF NOT EXISTS daily_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL,
                                               turnover_rate REAL, outstanding_share REAL, PRIMARY KEY (symbol, trade_date));
        CREATE TABLE IF NOT EXISTS adj_factors (symbol TEXT, trade_date TEXT, hfq_factor REAL, PRIMARY KEY (symbol, trade_date));
        CREATE TABLE IF NOT EXISTS trade_calendar (trade_date TEXT PRIMARY KEY, is_open INTEGER);
    """)
    for day in ("2026-12-23", "2026-12-24", "2026-12-25", "2026-12-28"):
        conn.execute("INSERT OR REPLACE INTO trade_calendar VALUES (?, 1)", (day,))
    for s in symbols:
        conn.execute("INSERT INTO instruments VALUES (?, 'stock', 'sina')", (s,))
        for day in ("2026-12-24", "2026-12-25"):
            conn.execute("INSERT INTO daily_bars VALUES (?,?,10,10,10,10,1000,10000,1,100000)", (s, day))
            conn.execute("INSERT INTO adj_factors VALUES (?,?,1.0)", (s, day))
    conn.commit()
    conn.close()


def bar(day, close=10.0, pre=10.0):
    return [day, str(close), str(close), str(close), str(close), str(pre), "1000", "10000", "1.0", "1", "0"]


def test_fast_bars_stops_at_the_first_refusal_and_exits_with_the_denied_code(tmp_path, monkeypatch, caplog):
    symbols = ["60000{}".format(i) for i in range(6)]
    make_db(tmp_path / "m.db", symbols)
    good = [bar("2026-12-24"), bar("2026-12-25"), bar("2026-12-28", 10.2)]
    asked = []

    def results():                                                         # 前两只正常，第三只起被拒绝；后面的不该再被取
        for k, s in enumerate(symbols):
            asked.append(s)
            yield (s, good, "") if k < 2 else (s, [], "baostock 错误 10001011: 黑名单用户，请与管理员联系")

    summary = fast_bars.update(str(tmp_path / "m.db"), "2026-12-28", results=results())
    assert summary["stocks"] == 2 and summary["left"] == 4 and "黑名单" in summary["denied"] and summary["skipped"] == {} and asked == symbols[:3]
    conn = sqlite3.connect(tmp_path / "m.db")
    assert conn.execute("SELECT COUNT(*) FROM daily_bars WHERE trade_date = '2026-12-28'").fetchone()[0] == 2      # 取到的照常入库
    conn.close()
    monkeypatch.setattr(fast_bars, "refresh_calendar", lambda db: None)
    monkeypatch.setattr(fast_bars, "update", lambda db, end, workers=3: dict(summary))
    with caplog.at_level("ERROR"):
        assert fast_bars.main(["--db", str(tmp_path / "m.db"), "--end", "2026-12-28"]) == DENIED == 4
    assert "已经停手，还有 4 只没有取" in caplog.text


def test_a_refused_worker_sends_nothing_more(monkeypatch):
    bao = Bao(allow=1)
    monkeypatch.setattr(fast_bars, "_SESSION", None)
    monkeypatch.setattr(fast_bars, "_DENIED", "")
    fast_bars._open_session(bao)
    assert fast_bars._fetch(("600000", "2026-12-24", "2026-12-28"))[2] == ""
    assert "黑名单" in fast_bars._fetch(("600001", "2026-12-24", "2026-12-28"))[2] and bao.queries == 2
    for s in ("600002", "600003", "600004"):
        assert "黑名单" in fast_bars._fetch((s, "2026-12-24", "2026-12-28"))[2]
    assert bao.queries == 2 and bao.logins == 1                            # 之后的请求没有发出去
    shut = Bao(allow=0)                                                    # 一上来登录就被拒绝：不抛错（否则进程池整个垮掉），也不发请求
    fast_bars._open_session(shut)
    assert "黑名单" in fast_bars._fetch(("600000", "2026-12-24", "2026-12-28"))[2] and shut.queries == 0 and shut.logins == 1


def test_history_step_and_probe_report_a_refusal_with_the_denied_code(tmp_path, monkeypatch, capsys):
    make_db(tmp_path / "market.db", ["600000"])
    bao = Bao(allow=0)
    with pytest.raises(Denied):
        reference.history(str(tmp_path / "market.db"), end="2026-12-28", bs=bao)
    assert bao.logins == 1 and bao.queries == 0

    def refuse(*a, **kw):
        raise Denied("baostock 登录失败: 黑名单用户，请与管理员联系")

    monkeypatch.setattr(reference, "history", refuse)
    assert reference.main(["--db", str(tmp_path / "market.db"), "history", "--end", "2026-12-28"]) == DENIED
    monkeypatch.setattr(updater, "published", refuse)
    assert auto_cli.main(["--data", str(tmp_path), "probe", "2026-12-28"]) == updater.DENIED == DENIED
    assert "黑名单" in capsys.readouterr().out
