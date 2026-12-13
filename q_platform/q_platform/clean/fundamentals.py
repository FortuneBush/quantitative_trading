"""财务报表的时点化（point-in-time）处理。

回测里使用财务数据，唯一安全的问题是："在某个交易日，市场上能看到的最新财报是哪一期？"
原始表里的 ``announce_date`` 回答不了这个问题——来源（新浪）给的是这条记录**最近一次
更新**的公告日，多数情况是一年后披露下一年同期报告时顺带重述的日期，比首次披露晚
12–16 个月。直接使用会把基本面信息白白推迟一年。

这里为每一期报告确定 ``avail_date``（市场首次能看到它的日期），优先级：

1. ``disclosed``  巨潮资讯的实际披露日（表 ``report_disclosures``，由
   ``python -m q_platform.data.disclosure`` 采集）；
2. ``announced``  来源公告日不晚于法定截止日后 92 天时，认为它就是首次披露日；
3. ``deadline``   否则取法定披露截止日（一季报 4/30、半年报 8/31、三季报 10/31、年报次年 4/30）。
   这比真实披露日晚，但不会早，所以不引入未来信息；
4. ``prospectus`` 上市前的报告期随招股书公开，取上市日。

公告通常在收盘后发布，使用时应要求 ``avail_date < 交易日``（严格小于）。

注意：数值本身是来源保留的**最新版本**。``restated = 1`` 的行表示来源在首次披露之后
又更新过，数值可能与当时公布的不同（会计差错更正、同一控制下合并追溯等），严格的
时点回测应知道这一点。原始表没有保留历史版本，这个偏差无法在清洗阶段消除。

另外把利润表、现金流量表的"年初至今累计值"拆成单季值（``_q``）和滚动四季值（``_ttm``）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from q_platform.clean import rules

# 流量指标：来源给的是年初至今累计值
FLOW_COLUMNS = (
    "revenue", "operating_income", "operating_cost", "sell_expense", "admin_expense", "rd_expense",
    "finance_expense", "net_profit", "net_profit_attr", "operating_cf", "investing_cf", "financing_cf",
    "capex", "free_cf",
)
# 存量指标：期末时点值，不需要拆分
STOCK_COLUMNS = (
    "total_assets", "total_liabilities", "equity_attr", "equity", "cash", "accounts_receivable",
    "inventory", "goodwill", "contract_liability", "interest_bearing_debt", "bvps",
)
OTHER_COLUMNS = ("eps",)
LATE_GRACE_DAYS = 92   # 公告日晚于法定截止日这么多天以内，仍视为首次披露（延期披露）

PIT_COLUMNS = (
    ("symbol", "report_date", "report_type", "fiscal_year", "period", "avail_date", "avail_basis",
     "announce_date", "restated", "superseded", "audited")
    + FLOW_COLUMNS + tuple(c + "_q" for c in FLOW_COLUMNS) + tuple(c + "_ttm" for c in FLOW_COLUMNS)
    + STOCK_COLUMNS + OTHER_COLUMNS
)


def _issue(symbol: Optional[str], check: str, severity: str, detail: str, when: Optional[str] = None) -> Dict[str, Any]:
    return {"dataset": "financial_reports", "symbol": symbol, "trade_date": when, "check": check,
            "severity": severity, "detail": detail}


def _iso(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    text = str(value).strip().replace("-", "")
    if len(text) < 8 or not text[:8].isdigit():
        return None
    return "{}-{}-{}".format(text[:4], text[4:6], text[6:8])


def build_fin_pit(
    reports: pd.DataFrame,
    disclosures: Optional[pd.DataFrame] = None,
    list_dates: Optional[pd.Series] = None,
) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    """把原始财报表加工成时点化财报表。

    reports:     原始 ``financial_reports`` 的全部列。
    disclosures: 可选，列 ``symbol, report_date, disclose_date``（实际披露日）。
    list_dates:  可选，index 为 symbol 的上市日（任意常见日期格式）。
    """

    issues: List[Dict[str, Any]] = []
    if reports is None or reports.empty:
        return pd.DataFrame(columns=PIT_COLUMNS), issues
    data = reports.copy()
    data["symbol"] = data["symbol"].astype(str).str.zfill(6)
    data["report_date"] = data["report_date"].astype(str).str[:10]
    data["period"] = data["report_date"].map(rules.report_period)
    odd = data["period"].isna()
    if odd.any():
        issues.append(_issue(None, "non_standard_period", "info",
                             "{} 行报告期不是标准季末（多为 2010 年以前的旧数据），已排除".format(int(odd.sum()))))
        data = data[~odd]
    data["period"] = data["period"].astype(int)
    data["fiscal_year"] = data["report_date"].str[:4].astype(int)
    duplicated = data.duplicated(["symbol", "report_date"], keep="last")
    if duplicated.any():
        issues.append(_issue(None, "duplicate_period", "warn", "{} 行同一报告期重复，保留最后一条".format(int(duplicated.sum()))))
        data = data[~duplicated]
    data = data.sort_values(["symbol", "report_date"]).reset_index(drop=True)
    for column in FLOW_COLUMNS + STOCK_COLUMNS + OTHER_COLUMNS:
        data[column] = pd.to_numeric(data.get(column), errors="coerce")
    data["announce_date"] = data["announce_date"].map(_iso)
    data["audited"] = data.get("is_audited").astype(str).str.strip().isin(["是", "1", "1.0"]).astype(int) \
        if "is_audited" in data.columns else 0

    # ---- 可用日期 ------------------------------------------------------------
    deadline = data["report_date"].map(rules.statutory_deadline)
    deadline_ts = pd.to_datetime(deadline)
    announce_ts = pd.to_datetime(data["announce_date"])
    report_ts = pd.to_datetime(data["report_date"])
    avail = deadline_ts.copy()
    basis = pd.Series("deadline", index=data.index)
    first_hand = announce_ts.notna() & (announce_ts <= deadline_ts + pd.Timedelta(days=LATE_GRACE_DAYS)) \
        & (announce_ts >= report_ts)
    avail[first_hand] = announce_ts[first_hand]
    basis[first_hand] = "announced"
    if disclosures is not None and not disclosures.empty:
        known = disclosures.copy()
        known["symbol"] = known["symbol"].astype(str).str.zfill(6)
        known["report_date"] = known["report_date"].astype(str).str[:10]
        known = known.dropna(subset=["disclose_date"]).drop_duplicates(["symbol", "report_date"], keep="last")
        merged = data[["symbol", "report_date"]].merge(known[["symbol", "report_date", "disclose_date"]],
                                                       on=["symbol", "report_date"], how="left")
        disclosed_ts = pd.to_datetime(merged["disclose_date"], errors="coerce")
        disclosed_ts.index = data.index
        # 披露日不可能早于报告期末，也不应比法定期限晚一年以上；不合理的值弃用。
        usable = disclosed_ts.notna() & (disclosed_ts >= report_ts) \
            & (disclosed_ts <= deadline_ts + pd.Timedelta(days=366))
        rejected = int((disclosed_ts.notna() & ~usable).sum())
        if rejected:
            issues.append(_issue(None, "disclose_date_rejected", "info", "{} 条实际披露日不合理，未采用".format(rejected)))
        avail[usable] = disclosed_ts[usable]
        basis[usable] = "disclosed"
    if list_dates is not None and len(list_dates):
        listed = pd.to_datetime(data["symbol"].map(list_dates.map(_iso)), errors="coerce")
        before_listing = listed.notna() & (avail < listed)
        avail[before_listing] = listed[before_listing]
        basis[before_listing] = "prospectus"
    data["avail_date"] = avail.dt.strftime("%Y-%m-%d")
    data["avail_basis"] = basis
    data["restated"] = (announce_ts.notna() & (announce_ts > avail + pd.Timedelta(days=LATE_GRACE_DAYS))).astype(int)

    # 同一只股票里，如果某期报告可用时已经有更新一期的报告可用，它对"最新一期财报"的
    # 时点查询没有意义（查询不应从新报告退回旧报告）。
    order = data.sort_values(["symbol", "avail_date", "report_date"])[["symbol", "avail_date"]].copy()
    order["_period"] = data["fiscal_year"] * 10 + data["period"]
    newest_so_far = order.groupby("symbol")["_period"].cummax()
    newer_same_day = order.groupby(["symbol", "avail_date"])["_period"].transform("max")
    data["superseded"] = ((order["_period"] < newest_so_far) | (order["_period"] < newer_same_day)) \
        .astype(int).reindex(data.index)

    # ---- 累计值 -> 单季值、滚动四季值 -----------------------------------------
    key = data[["symbol", "fiscal_year", "period"]].copy()
    cumulative = data[list(FLOW_COLUMNS)]
    lookup = pd.concat([key, cumulative], axis=1)

    def shifted(year_offset: int, period: Optional[pd.Series], suffix: str) -> pd.DataFrame:
        """取同一只股票另一期报告的累计值，按当前行对齐。"""

        target = pd.DataFrame({
            "symbol": key["symbol"],
            "fiscal_year": key["fiscal_year"] + year_offset,
            "period": key["period"] if period is None else period,
        })
        found = target.merge(lookup, on=["symbol", "fiscal_year", "period"], how="left")[list(FLOW_COLUMNS)]
        found.index = data.index
        return found.add_suffix(suffix)

    previous_period = shifted(0, key["period"] - 1, "")
    single = cumulative - previous_period
    first_period = key["period"] == 1
    single[first_period] = cumulative[first_period]
    single.columns = [c + "_q" for c in FLOW_COLUMNS]

    last_annual = shifted(-1, pd.Series(4, index=key.index), "")
    last_same = shifted(-1, None, "")
    ttm = cumulative + last_annual - last_same
    annual = key["period"] == 4
    ttm[annual] = cumulative[annual]
    ttm.columns = [c + "_ttm" for c in FLOW_COLUMNS]
    data = pd.concat([data, single, ttm], axis=1)

    # ---- 质量检查 ------------------------------------------------------------
    counts = basis.value_counts().to_dict()
    issues.append(_issue(None, "avail_date_basis", "info",
                         "可用日期来源：" + "，".join("{} {} 条".format(k, v) for k, v in sorted(counts.items()))))
    issues.append(_issue(None, "restated_rows", "info",
                         "{} / {} 条报告在首次披露后被来源更新过（数值为最新版本）".format(int(data["restated"].sum()), len(data))))
    balance = data[["total_assets", "total_liabilities", "equity"]].dropna()
    broken = balance[(balance["total_assets"] - balance["total_liabilities"] - balance["equity"]).abs()
                     > 0.01 * balance["total_assets"].abs()]
    for index in broken.index:
        row = data.loc[index]
        issues.append(_issue(row["symbol"], "balance_identity", "warn",
                             "资产 ≠ 负债 + 权益（相差超过 1%）", row["report_date"]))
    negative = data[data["revenue"] < 0]
    for _, row in negative.iterrows():
        issues.append(_issue(row["symbol"], "negative_revenue", "warn", "营业收入为负", row["report_date"]))
    no_ttm = int((data["net_profit_attr"].notna() & data["net_profit_attr_ttm"].isna()).sum())
    issues.append(_issue(None, "ttm_unavailable", "info",
                         "{} 条报告因缺少上年同期或上年年报，无法计算滚动四季值".format(no_ttm)))
    return data[list(PIT_COLUMNS)].reset_index(drop=True), issues


def asof_fundamentals(panel: pd.DataFrame, fin_pit: pd.DataFrame, columns: List[str]) -> pd.DataFrame:
    """把时点化财报按"交易日当天已经可见的最新一期"对齐到 ``symbol, trade_date`` 面板。

    只使用 ``avail_date`` 严格早于交易日的报告，因此不会用到当日盘后才公布的数据。
    返回与 ``panel`` 行数、顺序相同的表，附加 ``report_date`` 和所请求的列。
    """

    frontier = fin_pit[fin_pit["superseded"] == 0][["symbol", "avail_date", "report_date"] + list(columns)].copy()
    frontier["_key"] = pd.to_datetime(frontier["avail_date"])
    left = panel[["symbol", "trade_date"]].copy()
    left["_order"] = np.arange(len(left))
    left["_key"] = pd.to_datetime(left["trade_date"])
    merged = pd.merge_asof(
        left.sort_values("_key"), frontier.sort_values("_key").drop(columns=["avail_date"]),
        on="_key", by="symbol", direction="backward", allow_exact_matches=False,
    )
    merged = merged.sort_values("_order").drop(columns=["_key", "_order"]).reset_index(drop=True)
    return merged
