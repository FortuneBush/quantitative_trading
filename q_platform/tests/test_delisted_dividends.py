"""退市股财报 / 股本与分红采集：不访问网络。"""

import sqlite3
from datetime import date

import pandas as pd
import pytest

from q_platform.clean.pipeline import _capital_samples
from q_platform.data import delisted, dividends


def security_list(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE security_list (symbol TEXT, source TEXT, name TEXT, list_date TEXT, delist_date TEXT)")
    conn.executemany("INSERT INTO security_list VALUES (?, ?, 'x', '2000-01-01', ?)", rows)
    conn.commit()
    return conn


class FakeFetcher:
    def __init__(self, broken=()):
        self.broken, self.calls = set(broken), []

    def fetch_financial_report(self, symbol):
        self.calls.append(symbol)
        if symbol in self.broken:
            raise ConnectionError("断线")
        frame = pd.DataFrame({"symbol": symbol, "report_date": ["2006-12-31", "2017-12-31", "2018-03-31"], "report_type": ["annual", "annual", "q1"],
                              "announce_date": [None, "2019-04-30", "2018-04-28"], "revenue": [1.0, 2.0, 3.0]})
        frame.attrs["share_capital"] = {"2006-12-31": 1e8, "2017-12-31": 2e8, "2018-03-31": 0.0}
        return frame


class FakeAk:
    def stock_financial_analysis_indicator_em(self, symbol, indicator):
        assert symbol in ("600001.SH", "300001.SZ") and indicator == "按报告期"
        return pd.DataFrame({"REPORT_DATE": ["2017-12-31 00:00:00", "2018-03-31 00:00:00"], "NOTICE_DATE": ["2018-04-20 00:00:00", "2019-04-30 00:00:00"]})

    def stock_history_dividend_detail(self, symbol, indicator):
        if symbol == "300001":
            raise ConnectionError("断线")
        return pd.DataFrame({"公告日期": [date(2012, 6, 1)], "送股": [1], "转增": [2.0], "派息": [0.5], "进度": ["实施"],
                             "除权除息日": [date(2012, 6, 8)], "股权登记日": [date(2012, 6, 7)], "红股上市日": [pd.NaT]})


def test_delisted_reports_notices_and_capital(tmp_path):
    db = str(tmp_path / "m.db")
    conn = security_list(db, [("600001", "a", "2019-05-01"), ("600001", "b", None), ("300001", "a", "2020-07-21"), ("600002", "a", None),
                              ("900901", "a", "2019-01-01"), ("000003", "a", "2002-06-14")])
    fetcher = FakeFetcher(broken={"300001"})
    s = delisted.run(db, fetcher=fetcher, ak=FakeAk(), workers=2, wait=0)
    assert s["targets"] == 2 and s["ok"] == 1 and list(s["failed"]) == ["300001"]      # 在市、B 股、2010 年以前退市的不管
    assert conn.execute("SELECT report_date FROM financial_reports ORDER BY 1").fetchall() == [("2017-12-31",), ("2018-03-31",)]
    assert conn.execute("SELECT report_date, shares FROM share_capital").fetchall() == [("2017-12-31", 2e8)]
    # 2018 一季报的公告日晚了一年，是来源记成了次年的日期，不采用
    assert conn.execute("SELECT report_date, disclose_date, source FROM report_disclosures").fetchall() == [("2017-12-31", "2018-04-20", "eastmoney")]
    fetcher.broken, fetcher.calls = set(), []
    assert delisted.run(db, fetcher=fetcher, ak=FakeAk(), wait=0)["ok"] == 1 and fetcher.calls == ["300001"]   # 只补没成功的


def test_official_disclosure_is_not_overwritten(tmp_path):
    db = str(tmp_path / "m.db")
    conn = security_list(db, [("600001", "a", "2019-05-01")])
    from q_platform.data.disclosure import DDL
    conn.execute(DDL)
    conn.execute("INSERT INTO report_disclosures(symbol, report_date, disclose_date, source) VALUES ('600001', '2017-12-31', '2018-04-18', 'cninfo')")
    conn.commit()
    delisted.run(db, fetcher=FakeFetcher(), ak=FakeAk(), wait=0)
    assert conn.execute("SELECT disclose_date, source FROM report_disclosures WHERE report_date = '2017-12-31'").fetchone() == ("2018-04-18", "cninfo")


def item(symbol, **extra):
    return dict({"SECURITY_CODE": symbol, "PLAN_NOTICE_DATE": "2015-03-27 00:00:00", "NOTICE_DATE": "2015-06-17 00:00:00",
                 "EQUITY_RECORD_DATE": "2015-06-24 00:00:00", "EX_DIVIDEND_DATE": "2015-06-25 00:00:00", "PRETAX_BONUS_RMB": 2, "BONUS_RATIO": 5,
                 "IT_RATIO": None, "ASSIGN_PROGRESS": "实施分配"}, **extra)


def test_dividends_units_coverage_and_delisted_fallback(tmp_path):
    db = str(tmp_path / "m.db")
    conn = security_list(db, [("600001", "a", "2019-05-01"), ("300001", "a", "2020-07-21"), ("000027", "a", "2020-07-21")])
    asked = []

    def page_of(period, page):
        asked.append(period)
        if period == "2014-12-31":
            return [item("000027"), item("000028", EX_DIVIDEND_DATE=None, ASSIGN_PROGRESS="董事会预案")], 2
        if period == "2015-03-31":
            return [item("000029")], 2                                      # 来源说有 2 条却只给 1 条
        return [], 0

    kw = dict(start_year=2014, ak=FakeAk(), page_of=page_of, today=date(2015, 5, 1), tries=1, wait=0, refresh_recent=0)
    s = dividends.run(db, **kw)
    assert set(s["failed"]) == {"2015-03-31", "300001"} and s["delisted"] == 1
    assert conn.execute("SELECT cash, bonus, transfer, ex_date FROM dividends WHERE symbol = '000027'").fetchone() == (0.2, 0.5, None, "2015-06-25")
    assert conn.execute("SELECT ex_date FROM dividends WHERE symbol = '000028'").fetchone() == (None,)
    assert conn.execute("SELECT COUNT(*) FROM dividends WHERE symbol = '000029'").fetchone() == (0,)          # 半截数据不入库
    row = conn.execute("SELECT source, report_date, plan_date, ex_date, cash, bonus, transfer FROM dividends WHERE symbol = '600001'").fetchone()
    assert row[:4] == ("sina", "", "2012-06-01", "2012-06-08") and row[4:] == pytest.approx((0.05, 0.1, 0.2))
    asked.clear()
    dividends.run(db, **kw)
    assert asked == ["2015-03-31"]                                         # 空报告期也算取过，只重试失败的


def test_capital_samples_use_last_close_before_period_end():
    bars = pd.DataFrame({"trade_date": ["2018-03-29", "2018-04-02", "2018-06-29"], "close": [10.0, 11.0, 5.0]})
    out = _capital_samples(pd.DataFrame({"report_date": ["2017-12-31", "2018-03-31", "2018-06-30"], "shares": [1e8, 2e8, 4e8]}), bars)
    assert out["trade_date"].tolist() == ["2018-03-31", "2018-06-30"]       # 上市前没有价格
    assert out["total_mv"].tolist() == pytest.approx([20.0, 20.0])


def test_financial_companies_use_other_line_names():
    """银行 / 券商报表的科目名不同，漏掉就没有归母净利润和净资产。"""

    from q_platform.data.akshare_fetcher import AkShareFetcher

    class Sina:
        def stock_financial_report_sina(self, symbol, statement):
            base = {"报告日": ["20251231"], "公告日期": ["20260327"], "是否审计": ["是"]}
            return pd.DataFrame(dict(base, **{
                "利润表": {"净利润": [100.0], "归属于母公司的净利润": [98.0], "少数股东权益": [2.0]},
                "资产负债表": {"资产总计": [1000.0], "负债合计": [900.0], "所有者权益": [""], "所有者权益合计": [100.0],
                          "归属于母公司的股东权益合计": [95.0], "股本": [50.0]},
                "现金流量表": {"经营活动产生的现金流量净额": [10.0]}}[statement]))

    out = AkShareFetcher(ak_module=Sina(), rpm=60000).fetch_financial_report("601318")
    row = out.iloc[0]
    assert (row["net_profit"], row["net_profit_attr"], row["equity"], row["equity_attr"]) == (100.0, 98.0, 100.0, 95.0)
    assert row["bvps"] == pytest.approx(1.9) and out.attrs["share_capital"] == {"2025-12-31": 50.0}
