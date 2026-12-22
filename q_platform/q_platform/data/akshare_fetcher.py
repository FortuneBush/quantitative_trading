"""AkShare data source adapter.

The adapter keeps the source-specific column names and market prefixes in one
place.  Pandas and AkShare are imported lazily so that the SQLite/rate-limiter
parts of this package can be used in a small environment and unit tested
without network packages installed.
"""

from __future__ import annotations

import logging
import inspect
import threading
from typing import Any

from .base_fetcher import BaseFetcher, RateLimiter

logger = logging.getLogger(__name__)


def _pd() -> Any:
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise RuntimeError("AkShareFetcher requires pandas; install q-platform") from exc
    return pd


def _iso_date(value: str) -> str:
    value = str(value).strip()
    if len(value) == 8 and value.isdigit():
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    return value[:10]


def _etf_prefix(symbol: str) -> str:
    return f"sz{symbol}" if str(symbol).startswith(("15", "16")) else f"sh{symbol}"


def _index_prefix(symbol: str) -> str:
    symbol = str(symbol)
    if symbol.startswith("000"):
        return f"sh{symbol}"
    if symbol.startswith(("399", "880")):
        return f"sz{symbol}"
    return f"sh{symbol}"


class AkShareFetcher(BaseFetcher):
    """Fetch A-share, ETF, index, valuation and financial data from AkShare.

    Pass one ``RateLimiter(rpm=50)`` instance to all fetchers used by a run.
    ``ak_module`` is intentionally injectable for tests and for applications
    that already imported/configured AkShare.
    """

    source_name = "akshare"

    def __init__(
        self,
        rate_limiter: RateLimiter | None = None,
        *,
        rpm: float = 50,
        ak_module: Any | None = None,
    ) -> None:
        super().__init__(rate_limiter, rpm=rpm)
        self._ak_module = ak_module
        # One full history date index per worker avoids a second OHLCV request
        # when the legacy initializer fetches daily bars and factors together.
        self._daily_dates = threading.local()

    @property
    def ak(self) -> Any:
        if self._ak_module is None:
            try:
                import akshare as ak
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("AkShareFetcher requires akshare; install q-platform") from exc
            self._ak_module = ak
        return self._ak_module

    @staticmethod
    def _prefix(symbol: str) -> str:
        symbol = str(symbol).zfill(6)
        if symbol.startswith(("4", "8", "92")):
            return "bj"
        return "sh" if symbol.startswith(("6", "9")) else "sz"

    @staticmethod
    def _date_filter(df: Any, start_date: str, end_date: str, *, date_col: str = "trade_date") -> Any:
        pd = _pd()
        if df is None or df.empty:
            return df
        start_date, end_date = _iso_date(start_date), _iso_date(end_date)
        df = df.copy()
        df[date_col] = pd.to_datetime(df[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
        df = df[df[date_col].notna()]
        return df[(df[date_col] >= start_date) & (df[date_col] <= end_date)]

    def fetch_stock_list(self) -> Any:
        """Return all stock symbols with ``symbol/name/market/asset_type``."""
        pd = _pd()
        records: list[dict[str, Any]] = []

        def append_sh(symbol_kind: str, sector: str) -> None:
            try:
                df = self._retry(self.ak.stock_info_sh_name_code, symbol=symbol_kind)
            except Exception as exc:
                logger.warning("获取沪市%s列表失败: %s", sector, exc)
                return
            for _, row in df.iterrows():
                symbol = str(row.get("证券代码", "")).strip().zfill(6)
                if symbol == "000000":
                    continue
                records.append({
                    "symbol": symbol,
                    "name": str(row.get("证券简称", "")).strip(),
                    "market": "SH",
                    "asset_type": "stock",
                    "list_date": str(row.get("上市日期", "")).replace("-", ""),
                    "sector": sector,
                })

        try:
            df_sz = self._retry(self.ak.stock_info_sz_name_code)
            for _, row in df_sz.iterrows():
                symbol = str(row.get("A股代码", "")).strip().zfill(6)
                if symbol == "000000":
                    continue
                records.append({
                    "symbol": symbol,
                    "name": str(row.get("A股简称", "")).strip(),
                    "market": "SZ",
                    "asset_type": "stock",
                    "list_date": str(row.get("A股上市日期", "")).replace("-", ""),
                    "sector": str(row.get("板块", "")),
                })
        except Exception as exc:
            logger.warning("获取深市股票列表失败: %s", exc)
        append_sh("主板A股", "主板")
        append_sh("科创板", "科创板")
        try:
            df_bj = self._retry(self.ak.stock_info_bj_name_code)
            for _, row in df_bj.iterrows():
                symbol = str(row.get("证券代码", row.get("代码", ""))).strip().zfill(6)
                if symbol == "000000":
                    continue
                records.append({
                    "symbol": symbol,
                    "name": str(row.get("证券简称", row.get("名称", ""))).strip(),
                    "market": "BJ",
                    "asset_type": "stock",
                    "list_date": str(row.get("上市日期", "")).replace("-", ""),
                    "sector": "北交所",
                })
        except Exception as exc:
            logger.warning("获取北交所股票列表失败: %s", exc)
        # Exchange list endpoints occasionally time out or are renamed.  The
        # Sina spot endpoint is a slower but broad fallback for a complete
        # universe in that case.
        if len(records) < 100:
            try:
                spot = self._retry(self.ak.stock_zh_a_spot_sina)
                for _, row in spot.iterrows():
                    raw = str(row.get("代码", row.get("symbol", ""))).strip()
                    symbol = raw.replace("sh", "").replace("sz", "").zfill(6)
                    if not symbol.isdigit() or symbol == "000000":
                        continue
                    records.append({
                        "symbol": symbol,
                        "name": str(row.get("名称", row.get("name", ""))).strip(),
                        "market": "SH" if symbol.startswith(("5", "6", "9")) else "SZ",
                        "asset_type": "stock",
                        "list_date": "",
                        "sector": "",
                    })
            except Exception as exc:
                logger.warning("新浪股票列表兜底失败: %s", exc)
        if not records:
            return pd.DataFrame(columns=["symbol", "name", "market", "asset_type", "list_date", "sector"])
        result = pd.DataFrame(records).drop_duplicates("symbol")
        return result[result["symbol"].str.fullmatch(r"\d{6}")].reset_index(drop=True)

    def fetch_etf_list(self) -> Any:
        pd = _pd()
        try:
            df = self._retry(self.ak.fund_etf_category_sina, symbol="ETF基金")
        except Exception as exc:
            logger.warning("获取 ETF 列表失败: %s", exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        records = []
        for _, row in df.iterrows():
            code = str(row.get("代码", ""))
            symbol = code.replace("sh", "").replace("sz", "").zfill(6)
            records.append({
                "symbol": symbol,
                "name": row.get("名称", ""),
                "market": "SH" if code.startswith("sh") else "SZ",
                "asset_type": "etf",
                "list_date": "",
            })
        return pd.DataFrame(records).drop_duplicates("symbol")

    def _sina_daily_api(self) -> Any:
        """Resolve the current AkShare name and its pre-rename equivalent."""
        method = getattr(self.ak, "stock_zh_a_hist_sina", None)
        if method is None:
            method = getattr(self.ak, "stock_zh_a_daily", None)
        if method is None:
            raise RuntimeError("AkShare does not provide a Sina daily history API")
        return method

    def fetch_daily(self, symbol: str, start_date: str, end_date: str) -> Any:
        """Fetch raw OHLCV, including Beijing stocks, and filter locally.

        Sina downloads a complete compressed history even when AkShare is
        given a narrow date range. Retaining its full date index per worker
        lets ``fetch_hfq_factor`` reuse it without downloading prices again.
        Volume is in shares, amount in yuan, and turnover is a fraction.
        """
        pd = _pd()
        symbol = str(symbol).zfill(6)
        full_symbol = f"{self._prefix(symbol)}{symbol}"
        self._daily_dates.cached = None
        try:
            # AkShare's CDR reader uses the identical compressed history URL
            # for any Sina symbol, but skips the separate share-count lookup.
            # That optional endpoint can fail for BJ stocks while their actual
            # OHLCV history remains available. No share values are substituted.
            raw_reader = None
            if self._prefix(symbol) == "bj":
                raw_reader = getattr(self.ak, "stock_zh_a_cdr_hist_sina", None)
                if raw_reader is None:
                    raw_reader = getattr(self.ak, "stock_zh_a_cdr_daily", None)
            kwargs = {
                "symbol": full_symbol, "start_date": "19900101",
                "end_date": "21000101",
            }
            if raw_reader is None:
                raw_reader = self._sina_daily_api()
                kwargs["adjust"] = ""
            df = self._retry(raw_reader, **kwargs)
        except Exception as exc:
            logger.warning("获取 %s 日线失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.rename(columns={
            "date": "trade_date", "日期": "trade_date",
            "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
            "成交量": "volume", "成交额": "amount", "换手率": "turnover_rate",
            "turnover": "turnover_rate",
        })
        if "trade_date" not in df.columns:
            return pd.DataFrame()
        df = self._date_filter(df, "1990-01-01", "2100-01-01")
        df = df.drop_duplicates("trade_date", keep="last").sort_values("trade_date")
        self._daily_dates.cached = (symbol, df[["trade_date"]].copy())
        df = self._date_filter(df, start_date, end_date)
        df["symbol"] = symbol
        keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "turnover_rate", "outstanding_share"]
        return df[[c for c in keep if c in df.columns]].reset_index(drop=True)

    def fetch_shares(self, symbol: str) -> dict[str, Any]:
        full_symbol = f"{self._prefix(symbol)}{str(symbol).zfill(6)}"
        daily_api = getattr(self.ak, "stock_zh_a_daily", None) or getattr(self.ak, "stock_zh_a_hist_sina", None)
        if daily_api is None:
            return {}
        try:
            kwargs = {"symbol": full_symbol, "adjust": ""}
            if daily_api.__name__ == "stock_zh_a_hist_sina":
                kwargs.update(start_date="19900101", end_date="21000101")
            df = self._retry(daily_api, **kwargs)
            if df is None or df.empty:
                return {}
            latest = df.iloc[-1]
            outstanding = float(latest.get("outstanding_share", 0) or 0)
            return {"symbol": str(symbol).zfill(6), "outstanding_share": outstanding, "circ_share": outstanding}
        except Exception as exc:
            logger.debug("获取 %s 股本失败: %s", symbol, exc)
            return {}

    def fetch_factor_events(self, symbol: str) -> Any:
        """Return Sina's official sparse HFQ events, without invented values.

        Event dates include the provider's initial baseline when present.
        Missing or invalid factors raise so callers can record an incomplete
        adjustment dataset instead of treating the stock as unadjusted.
        """
        pd = _pd()
        symbol = str(symbol).zfill(6)
        events = self._retry(
            self._sina_daily_api(),
            symbol=f"{self._prefix(symbol)}{symbol}",
            adjust="hfq-factor",
        )
        if events is None or events.empty:
            raise ValueError(f"{symbol}: official HFQ factor events are unavailable")
        events = events.rename(columns={"date": "trade_date"}).copy()
        if not {"trade_date", "hfq_factor"}.issubset(events.columns):
            raise ValueError(f"{symbol}: unexpected HFQ factor fields: {list(events.columns)}")
        events["trade_date"] = pd.to_datetime(events["trade_date"], errors="coerce")
        events["hfq_factor"] = pd.to_numeric(events["hfq_factor"], errors="coerce")
        invalid = (
            events["trade_date"].isna() | events["hfq_factor"].isna()
            | (events["hfq_factor"] <= 0)
            | events["hfq_factor"].isin([float("inf"), float("-inf")])
        )
        if invalid.any():
            raise ValueError(f"{symbol}: official HFQ series contains invalid dates or factors")
        if (events.groupby("trade_date")["hfq_factor"].nunique() > 1).any():
            raise ValueError(f"{symbol}: conflicting HFQ factors on the same date")
        events["trade_date"] = events["trade_date"].dt.strftime("%Y-%m-%d")
        events["symbol"] = symbol
        return (
            events[["symbol", "trade_date", "hfq_factor"]]
            .drop_duplicates("trade_date").sort_values("trade_date").reset_index(drop=True)
        )

    def fetch_hfq_factor(self, symbol: str) -> Any:
        """Expand official event factors onto real trading dates.

        This preserves the legacy dense daily output. The full-market runner
        can use ``fetch_factor_events`` directly and expand against persisted
        bar dates, avoiding a history download on factor-only updates.
        """
        pd = _pd()
        symbol = str(symbol).zfill(6)
        events = self.fetch_factor_events(symbol)
        cached = getattr(self._daily_dates, "cached", None)
        if cached is None or cached[0] != symbol:
            bars = self.fetch_daily(symbol, "1990-01-01", "2100-01-01")
            if bars.empty:
                raise ValueError(f"{symbol}: raw trading dates are unavailable for HFQ expansion")
            dates = bars[["trade_date"]].copy()
        else:
            dates = cached[1].copy()
        dates["trade_date"] = pd.to_datetime(dates["trade_date"])
        events["trade_date"] = pd.to_datetime(events["trade_date"])
        result = pd.merge_asof(
            dates.sort_values("trade_date"),
            events.sort_values("trade_date"),
            on="trade_date", direction="backward",
        )
        if result["hfq_factor"].isna().any():
            raise ValueError(f"{symbol}: no official HFQ factor covers some historical trading dates")
        result["trade_date"] = result["trade_date"].dt.strftime("%Y-%m-%d")
        result["symbol"] = symbol
        return result[["symbol", "trade_date", "hfq_factor"]].reset_index(drop=True)

    def fetch_etf_daily(self, symbol: str, start_date: str, end_date: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(self.ak.fund_etf_hist_sina, symbol=_etf_prefix(str(symbol).zfill(6)))
        except Exception as exc:
            logger.warning("获取 ETF %s 日线失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.rename(columns={"date": "trade_date"})
        df = self._date_filter(df, start_date, end_date)
        df["symbol"] = str(symbol).zfill(6)
        keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
        return df[[c for c in keep if c in df.columns]].reset_index(drop=True)

    def fetch_index_daily(self, symbol: str, start_date: str, end_date: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(self.ak.stock_zh_index_daily, symbol=_index_prefix(str(symbol).zfill(6)))
        except Exception as exc:
            logger.warning("获取指数 %s 失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = self._date_filter(df.rename(columns={"date": "trade_date"}), start_date, end_date)
        df["symbol"] = str(symbol).zfill(6)
        keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
        return df[[c for c in keep if c in df.columns]].reset_index(drop=True)

    def fetch_trade_calendar(self, start_year: int = 2010) -> Any:
        pd = _pd()
        try:
            calendar_api = getattr(self.ak, "tool_trade_date_hist_sina", None) or getattr(self.ak, "calendar_trade_date_hist_sina", None)
            if calendar_api is None:
                return pd.DataFrame(columns=["trade_date", "is_open"])
            df = self._retry(calendar_api)
        except Exception as exc:
            logger.warning("获取交易日历失败: %s", exc)
            return pd.DataFrame(columns=["trade_date", "is_open"])
        if df is None or df.empty:
            return pd.DataFrame(columns=["trade_date", "is_open"])
        df = df.rename(columns={df.columns[0]: "trade_date"})
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df = df[df["trade_date"] >= f"{int(start_year):04d}-01-01"].copy()
        df["is_open"] = 1
        return df[["trade_date", "is_open"]].reset_index(drop=True)

    def fetch_valuation(self, symbol: str, start_date: str | None = None) -> Any:
        """Observed valuation dates only; market cap in 亿元, PB and PE in multiples."""
        pd = _pd()
        symbol = str(symbol).zfill(6)
        start = _iso_date(start_date) if start_date else None
        values = ["total_mv", "pb", "pe_ttm"]

        def normalize(df, renames):
            frame = df.loc[:, list(renames)].rename(columns=renames).copy()
            frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
            frame = frame.dropna(subset=["trade_date"]).drop_duplicates("trade_date").set_index("trade_date")
            return frame.apply(pd.to_numeric, errors="coerce").dropna(how="all")

        daily = pd.DataFrame(columns=values, index=pd.Index([], name="trade_date"))
        try:
            response = self._retry(self.ak.stock_value_em, symbol=symbol, retries=1)
            daily = normalize(response, {"数据日期": "trade_date", "总市值": "total_mv", "市净率": "pb", "PE(TTM)": "pe_ttm"})
            daily["total_mv"] /= 1e8
        except Exception as exc:
            logger.info("东财 %s 估值不可用，使用百度历史: %s", symbol, exc)

        if daily.empty or not start or daily.index.min() > start:
            # Baidu samples each indicator on its own dates. Never forward-fill
            # across them; an unavailable metric is not a new observation.
            series = []
            for label, col in zip(("总市值", "市净率", "市盈率(TTM)"), values):
                response = self._retry(self.ak.stock_zh_valuation_baidu, symbol=symbol, indicator=label, period="全部")
                if response is None or response.empty:
                    raise ValueError(f"{symbol}: 未返回{label}历史数据")
                frame = normalize(response, {"date": "trade_date", "value": col})
                if frame.empty and col == "total_mv":
                    raise ValueError(f"{symbol}: 总市值历史没有有效值")
                series.append(frame)
            daily = daily.combine_first(pd.concat(series, axis=1))
        if start:
            daily = daily.loc[daily.index >= start]
        if daily.empty or not daily["total_mv"].notna().any():
            raise ValueError(f"{symbol}: 查询时段没有有效估值")
        return daily[values].sort_index().reset_index().assign(symbol=symbol)

    # 银行、券商、保险的报表科目叫法不同（新浪）；统一到一般企业的名称。规范名称本身有值时以它为准。
    _FINANCIAL_ALIASES = {
        "归属于母公司的净利润": "归属于母公司所有者的净利润",
        "归属于母公司股东的权益": "归属于母公司股东权益合计", "归属于母公司的股东权益合计": "归属于母公司股东权益合计",
        "股东权益": "所有者权益(或股东权益)合计", "所有者权益": "所有者权益(或股东权益)合计", "所有者权益合计": "所有者权益(或股东权益)合计",
        "股本": "实收资本(或股本)", "实收资本净额": "实收资本(或股本)",
    }

    def fetch_financial_report(self, symbol: str) -> Any:
        """Fetch and combine Sina income, balance and cash-flow statements."""
        pd = _pd()
        prefix = self._prefix(symbol)
        full_symbol = f"{prefix}{str(symbol).zfill(6)}"
        maps = {
            "利润表": {
                "报告日": "report_date", "营业收入": "revenue", "营业总收入": "operating_income", "营业成本": "operating_cost",
                "销售费用": "sell_expense", "管理费用": "admin_expense", "研发费用": "rd_expense", "财务费用": "finance_expense",
                "净利润": "net_profit", "归属于母公司所有者的净利润": "net_profit_attr", "基本每股收益": "eps", "公告日期": "announce_date", "是否审计": "is_audited",
            },
            "资产负债表": {
                "报告日": "report_date", "货币资金": "cash", "应收账款": "accounts_receivable", "存货": "inventory", "商誉": "goodwill",
                "合同负债": "contract_liability", "资产总计": "total_assets", "负债合计": "total_liabilities", "归属于母公司股东权益合计": "equity_attr",
                "所有者权益(或股东权益)合计": "equity", "短期借款": "_short_loan", "长期借款": "_long_loan", "应付债券": "_bond_payable",
                "一年内到期的非流动负债": "_current_portion_noncurrent", "实收资本(或股本)": "_paid_in_capital", "公告日期": "announce_date",
            },
            "现金流量表": {
                "报告日": "report_date", "经营活动产生的现金流量净额": "operating_cf", "投资活动产生的现金流量净额": "investing_cf",
                "筹资活动产生的现金流量净额": "financing_cf", "购建固定资产、无形资产和其他长期资产所支付的现金": "capex", "公告日期": "announce_date",
            },
        }
        statements = []
        financial_api = self.ak.stock_financial_report_sina
        # Both SDK signatures put the stock first and statement type second.
        for statement, mapping in maps.items():
            response = self._retry(financial_api, full_symbol, statement)
            if response is None or response.empty or "报告日" not in response:
                raise ValueError(f"{symbol}: 未返回{statement}")
            response = response.copy()
            for alias, name in self._FINANCIAL_ALIASES.items():
                if alias in response:
                    value = pd.to_numeric(response[alias], errors="coerce")
                    response[name] = pd.to_numeric(response[name], errors="coerce").combine_first(value) if name in response else value
            frame = response.loc[:, response.columns.intersection(mapping)].rename(columns=mapping).copy()
            frame["report_date"] = pd.to_datetime(frame["report_date"].astype(str), errors="coerce")
            frame["announce_date"] = pd.to_datetime(frame["announce_date"].astype(str), errors="coerce") if "announce_date" in frame else pd.NaT
            frame = frame.dropna(subset=["report_date"]).sort_values("announce_date", na_position="first")
            frame = frame.drop_duplicates("report_date", keep="last").set_index("report_date")
            frame["announce_date"] = frame["announce_date"].where(frame["announce_date"] >= frame.index)
            metrics = frame.columns.difference(["announce_date", "is_audited"])
            frame[metrics] = frame[metrics].apply(pd.to_numeric, errors="coerce")
            if not frame[metrics].notna().any().any():
                raise ValueError(f"{symbol}: {statement}无有效财务字段")
            statements.append(frame)

        # Preserve periods with partial coverage but never date a merged row
        # earlier than the latest disclosure (including restated statements).
        announcements = pd.concat([frame.pop("announce_date") for frame in statements], axis=1)
        merged = pd.concat(statements, axis=1)
        merged["announce_date"] = announcements.max(axis=1, skipna=False).dt.strftime("%Y-%m-%d")
        merged = merged.reset_index()
        merged["report_date"] = merged["report_date"].dt.strftime("%Y-%m-%d")
        debt_cols = ["_short_loan", "_long_loan", "_bond_payable", "_current_portion_noncurrent"]
        merged["interest_bearing_debt"] = merged.reindex(columns=debt_cols).sum(axis=1, min_count=1)
        merged["free_cf"] = merged.get("operating_cf", float("nan")) - merged.get("capex", float("nan"))
        if {"equity_attr", "_paid_in_capital"} <= set(merged.columns):
            capital = merged["_paid_in_capital"]
            merged["bvps"] = merged["equity_attr"] / capital.where(capital > 0)
        capital = merged.set_index("report_date").reindex(columns=["_paid_in_capital"])["_paid_in_capital"].dropna()
        merged["report_type"] = merged["report_date"].map(self._infer_report_type)
        merged["symbol"] = str(symbol).zfill(6)
        merged["is_preliminary"] = 0
        merged["data_source"] = "sina"
        merged = merged.drop(columns=[c for c in merged.columns if c.startswith("_")], errors="ignore")
        cols = [
            "symbol", "report_date", "report_type", "announce_date", "revenue", "operating_income", "operating_cost", "sell_expense", "admin_expense", "rd_expense", "finance_expense", "net_profit", "net_profit_attr", "eps", "total_assets", "total_liabilities", "equity_attr", "equity", "cash", "accounts_receivable", "inventory", "goodwill", "contract_liability", "interest_bearing_debt", "bvps", "operating_cf", "investing_cf", "financing_cf", "capex", "free_cf", "is_preliminary", "data_source", "is_audited",
        ]
        for col in cols:
            if col not in merged.columns:
                merged[col] = None
        result = merged[cols].sort_values("report_date").reset_index(drop=True)
        result.attrs["share_capital"] = {day: float(value) for day, value in capital.items()}   # 总股本（股），退市股补总市值用
        return result

    @staticmethod
    def _to_iso_date(value: Any) -> str:
        if value is None:
            return ""
        text = str(value).strip()
        if not text or text.lower() in {"nan", "nat", "none"}:
            return ""
        if len(text) == 8 and text.isdigit():
            return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
        return text[:10]

    @staticmethod
    def _infer_report_type(report_date: str) -> str:
        return {"0331": "q1", "0630": "interim", "0930": "q3", "1231": "annual"}.get(str(report_date).replace("-", "")[-4:], "other")
