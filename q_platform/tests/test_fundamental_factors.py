"""质量 / 估值 / 分红因子：时点对齐、分红折算、更正公告、筛选规则。不访问网络。"""

import sqlite3
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from q_platform.clean.pipeline import build
from q_platform.data import corrections, dividends
from q_platform.data.disclosure import DDL as DISCLOSURE_DDL
from q_platform.data.storage import SQLiteStorage
from q_platform.factors import FACTORS, MarketData, selection
from q_platform.factors.library import fields_for
from q_platform.universe import PoolData
from tests.test_factors import make_panel
from tests.test_universe import DAYS, make_raw

REPORTS = [  # 报告期, 实际披露日, 归母净利润（累计）, 净资产
    ("2022-12-31", "2023-04-20", 100.0, 1000.0), ("2023-09-30", "2023-10-25", 90.0, 1050.0), ("2023-12-31", "2024-04-18", 120.0, 1100.0),
    ("2024-03-31", "2024-04-18", 30.0, None), ("2024-06-30", "2024-08-20", 70.0, 1200.0)]


@pytest.fixture()
def data(tmp_path):
    raw, clean = tmp_path / "raw.db", tmp_path / "clean.db"
    make_raw(raw)
    with SQLiteStorage(raw) as db:
        db.upsert_dataframe("financial_reports", pd.DataFrame([
            {"symbol": "600001", "report_date": d, "report_type": "x", "announce_date": a, "net_profit_attr": p, "equity_attr": e, "data_source": "t"}
            for d, a, p, e in REPORTS]))
    conn = sqlite3.connect(raw)
    conn.executescript(DISCLOSURE_DDL + ";" + dividends.DDL)
    conn.executemany("INSERT INTO report_disclosures(symbol, report_date, disclose_date, source) VALUES ('600001', ?, ?, 'cninfo')",
                     [(d, a) for d, a, _, _ in REPORTS])
    conn.executemany("INSERT INTO dividends VALUES (?, 'eastmoney', ?, ?, ?, ?, ?, ?, NULL, NULL, ?)", [
        ("600001", "2023-12-31", "2024-04-18", "2024-06-03", "2024-06-07", "2024-06-08", 0.3, "实施分配"),        # 周六：记到下一个交易日
        ("600001", "2024-03-31", "2024-04-18", "2024-06-03", "2024-06-07", "2024-06-10", 0.2, "实施分配"),        # 同一天的第二笔，相加
        ("600002", "2023-12-31", "2024-04-18", "2024-04-18", None, None, 9.0, "董事会预案")])                      # 没实施，不算
    conn.commit()
    conn.close()
    build(raw, clean, log=lambda _m: None)
    with PoolData(clean, raw) as opened:
        yield opened


def test_reports_become_visible_the_day_after_disclosure(data):
    p = data.panel("2024-01-02", "2025-12-29", ["fin_net_profit_attr_ttm", "fin_equity_attr"])
    c = p.symbols.index("600001")
    at = lambda d: p.values["fin_equity_attr"][p.row(d), c]                       # noqa: E731
    assert at("2024-01-02") == 1050 and at("2024-04-18") == 1050                  # 披露当天还看不到（多在盘后发布）
    assert np.isnan(at("2024-04-19"))                                             # 最新一期（一季报）缺这个科目：不退回旧报告
    assert at("2024-08-20") != 1200 and at("2024-08-21") == 1200
    assert p.values["fin_net_profit_attr_ttm"][p.row("2024-01-02"), c] != 90      # 三季报累计值不是滚动四季值
    assert at("2025-04-25") == 1200 and np.isnan(at("2025-05-06"))                # 超过 300 天没有新财报
    assert np.isnan(p.values["fin_equity_attr"][:, p.symbols.index("600002")]).all()


def test_later_data_does_not_change_earlier_rows(data):
    full = data.panel("2024-01-02", "2025-12-29", ["fin_equity_attr", "div_cash"])
    cut = data.panel("2024-03-01", "2024-07-01", ["fin_equity_attr", "div_cash"])
    a = full.row(cut.dates[0])
    for name in cut.values:
        np.testing.assert_array_equal(full.values[name][a:a + len(cut.dates)], cut.values[name], err_msg=name)


def test_dividends_are_booked_on_ex_date(data):
    p = data.panel("2024-01-02", "2025-12-29", ["div_cash"])
    cash = p.values["div_cash"]
    assert cash[p.row("2024-06-10"), p.symbols.index("600001")] == pytest.approx(0.5) and cash.sum() == pytest.approx(0.5)


def test_dividend_yield_survives_a_later_split():
    panel = make_panel(np.zeros((300, 2)))
    cash = np.zeros((300, 2), dtype="float32")
    cash[100, 0] = 0.5                                                            # 10 元的股票每股分 0.5 元
    close, factor = np.full((300, 2), 10.0), np.ones((300, 2))
    close[200:, 0], factor[200:, 0] = 5.0, 2.0                                    # 之后十送十
    panel.values.update(div_cash=cash, close=close.astype("float32"), adj_factor=factor.astype("float32"))
    y = FACTORS["div_yield_12m"].compute(MarketData(panel))
    assert y[250] == pytest.approx([0.05, 0.0])                                   # 送股后每股 0.25 元 ÷ 5 元；没分过红是 0 不是缺失
    assert y[-1, 0] == pytest.approx(0.05) and FACTORS["div_yield_12m"].lookback == 244


def test_ratios_and_missing_fields():
    panel = make_panel(np.zeros((5, 3)))
    f32 = lambda *x: np.tile(np.array(x, dtype="float32"), (5, 1))                # noqa: E731
    panel.values.update(fin_net_profit_attr_ttm=f32(10, -10, 10), fin_equity_attr=f32(100, 100, -5), total_mv=f32(200, 200, 200),
                        fin_operating_cf_ttm=f32(30, 0, 0), fin_net_profit_ttm=f32(10, 0, 0), fin_total_assets=f32(400, 1, 1))
    m = MarketData(panel)
    assert FACTORS["roe_ttm"].compute(m)[0] == pytest.approx([0.1, -0.1, np.nan], nan_ok=True)      # 资不抵债：比率没有意义
    assert FACTORS["bp"].compute(m)[0] == pytest.approx([0.5, 0.5, np.nan], nan_ok=True)
    assert FACTORS["ep_ttm"].compute(m)[0] == pytest.approx([0.05, -0.05, 0.05])
    assert FACTORS["cash_quality"].compute(m)[0, 0] == pytest.approx(0.05)
    del panel.values["fin_equity_attr"]
    with pytest.raises(ValueError, match="fin_equity_attr"):
        FACTORS["roe_ttm"].compute(MarketData(panel))
    assert "fin_equity_attr" in fields_for(["bp"]) and "fin_equity_attr" not in fields_for(["mom_5"])


def test_corrections_collect_filter_and_resume(tmp_path):
    db, asked = str(tmp_path / "m.db"), []
    ms = lambda d: int(datetime.fromisoformat(d + "T00:00:00+08:00").timestamp() * 1000)          # noqa: E731

    def fetch(start, end, page):
        asked.append((start, page))
        if start == "2020-04-01":
            items = [{"secCode": "600001", "announcementTitle": "关于前期会计<em>差错更正</em>的公告", "announcementTime": ms("2020-04-29")}] * 30
            return (items, 31) if page == 1 else ([{"secCode": "600002", "announcementTitle": "年报重大差错更正制度", "announcementTime": ms("2020-05-01")}], 31)
        if start == "2020-01-01":
            return [], 5                                                          # 来源说有 5 条却没给
        return [], 0

    s = corrections.run(db, start_year=2020, today=date(2020, 8, 1), refresh_recent=0, fetch=fetch, tries=1, wait=0)
    assert list(s["failed"]) == ["2020-01-01"]
    conn = sqlite3.connect(db)
    assert corrections.last_corrections(conn, "report_corrections") == {"600001": "2020-04-29"}   # 制度文件不算
    asked.clear()
    corrections.run(db, start_year=2020, today=date(2020, 8, 1), refresh_recent=0, fetch=fetch, tries=1, wait=0)
    assert {a for a, _ in asked} == {"2020-01-01"}
    mask = selection.clean_mask(["2020-04-28", "2020-04-29"], ["600001", "600002"], {"600001": "2020-04-29"})
    assert mask.tolist() == [[False, True], [True, True]]


def test_newey_west_discounts_persistent_series():
    rng = np.random.default_rng(0)
    noise = rng.normal(0.02, 0.1, 96)
    plain = noise.mean() / noise.std() * np.sqrt(96)
    assert selection.newey_west_t(noise, 0) == pytest.approx(plain)
    slow = np.repeat(rng.normal(0.02, 0.1, 24), 4)                                # 每 4 个月一个样：有效样本只有四分之一
    assert abs(selection.newey_west_t(slow)) < 0.75 * abs(selection.newey_west_t(slow, 0))


def test_selection_rules_and_candidates():
    good = {"ic_mean": 0.03, "t": 4.0, "positive_years": 7, "net_excess_ann": 0.02, "clean_ic": 0.028, "clean_t": 3.5}
    stats = {"a": dict(good), "b": dict(good, t=3.0), "c": dict(good, t=5.0, clean_ic=0.015), "d": dict(good, positive_years=5),
             "e": dict(good, net_excess_ann=-0.01), "f": dict(good, t=2.0), "g": dict(good, ic_mean=-0.03, t=-4.0)}
    corr = pd.DataFrame(np.eye(7), index=list(stats), columns=list(stats))
    corr.loc["a", "b"] = corr.loc["b", "a"] = 0.8
    assert selection.judge(stats, corr, selection.critical_value()) == ["a"]
    assert "相关" in stats["b"]["reasons"][0] and "更正" in stats["c"]["reasons"][0] and all(stats[k]["reasons"] for k in "defg")
    assert selection.candidates([]) == []
    one, two = selection.candidates(["bp"])
    assert one.factors == (("bp", 1),) and one.tranches == 1 and len(two.factors) == 6 and one.top_n == 25
    assert set(selection.CANDIDATES) <= set(FACTORS) and selection.critical_value() == pytest.approx(2.32, abs=0.01)


def test_portfolio_decision_and_trial_count():
    from q_platform.strategy.library import EXTRA_TRIALS, STRATEGIES
    from q_platform.strategy.runner import trial_count

    weak, strong = {"name": "a", "label": "甲", "info_ratio": 0.29}, {"name": "b", "label": "乙", "info_ratio": 0.31}
    assert selection.decide([])["winner"] is None and selection.decide([weak])["winner"] is None
    assert selection.decide([dict(weak, info_ratio=float("nan"))])["winner"] is None
    assert selection.decide([weak, strong])["winner"] == "b"
    # 没看过留出段的因子不计入试验次数
    assert trial_count() == len(STRATEGIES) + len(EXTRA_TRIALS) + len(FACTORS) - len(selection.CANDIDATES)
