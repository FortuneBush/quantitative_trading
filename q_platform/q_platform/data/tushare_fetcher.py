"""Optional Tushare Pro adapter for daily, adjustment and valuation data."""

from __future__ import annotations

import logging
from typing import Any

from .base_fetcher import BaseFetcher, RateLimiter

logger = logging.getLogger(__name__)


def _pd() -> Any:
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError("TushareFetcher requires pandas") from exc
    return pd


class TushareFetcher(BaseFetcher):
    """Tushare Pro source with the same daily interface as AkShareFetcher.

    A token is required by Tushare.  ``pro_api`` is injectable for tests and
    lets callers use an already configured Tushare client.
    """

    source_name = "tushare"

    def __init__(
        self,
        token: str = "",
        rate_limiter: RateLimiter | None = None,
        *,
        rpm: float = 50,
        pro_api: Any | None = None,
    ) -> None:
        super().__init__(rate_limiter, rpm=rpm)
        if not token and pro_api is None:
            raise ValueError("Tushare token is required")
        self.token = token
        self._pro = pro_api

    @property
    def pro(self) -> Any:
        if self._pro is None:
            try:
                import tushare as ts
            except ImportError as exc:  # pragma: no cover
                raise RuntimeError("install q-platform[tushare] to use Tushare") from exc
            self._pro = ts.pro_api(self.token)
        return self._pro

    @staticmethod
    def _ts_code(symbol: str) -> str:
        symbol = str(symbol).zfill(6)
        return f"{symbol}.SH" if symbol.startswith(("5", "6", "9")) else f"{symbol}.SZ"

    def fetch_stock_list(self) -> Any:
        pd = _pd()
        try:
            df = self._retry(
                self.pro.stock_basic,
                exchange="",
                list_status="L",
                fields="ts_code,symbol,name,market,list_date",
            )
        except Exception as exc:
            logger.warning("获取 Tushare 股票列表失败: %s", exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        result = df.copy()
        result["symbol"] = result["symbol"].astype(str).str.zfill(6)
        result["market"] = result["ts_code"].astype(str).str[-2:].str.upper()
        result["asset_type"] = "stock"
        result["sector"] = result["market"]
        result["source"] = "tushare"
        return result[["symbol", "name", "market", "asset_type", "list_date", "sector", "source"]]

    def fetch_etf_list(self) -> Any:
        pd = _pd()
        try:
            df = self._retry(self.pro.fund_basic, market="E", status="L", fields="ts_code,name,list_date")
        except Exception as exc:
            logger.warning("获取 Tushare ETF 列表失败: %s", exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        result = df.copy()
        result["symbol"] = result["ts_code"].astype(str).str[:6]
        result["market"] = result["ts_code"].astype(str).str[-2:].str.upper()
        result["asset_type"] = "etf"
        return result[["symbol", "name", "market", "asset_type", "list_date"]]

    def fetch_daily(self, symbol: str, start_date: str, end_date: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(
                self.pro.daily,
                ts_code=self._ts_code(symbol),
                start_date=start_date.replace("-", ""),
                end_date=end_date.replace("-", ""),
            )
        except Exception as exc:
            logger.warning("获取 %s 日线失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df["symbol"] = str(symbol).zfill(6)
        df = df.rename(columns={"vol": "volume"})
        keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
        return df[[c for c in keep if c in df.columns]].dropna(subset=["trade_date"]).reset_index(drop=True)

    def fetch_etf_daily(self, symbol: str, start_date: str, end_date: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(
                self.pro.fund_daily,
                ts_code=self._ts_code(symbol),
                start_date=start_date.replace("-", ""),
                end_date=end_date.replace("-", ""),
            )
        except Exception as exc:
            logger.warning("获取 ETF %s 日线失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df["symbol"] = str(symbol).zfill(6)
        df = df.rename(columns={"vol": "volume"})
        keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount"]
        return df[[c for c in keep if c in df.columns]].dropna(subset=["trade_date"]).reset_index(drop=True)

    def fetch_hfq_factor(self, symbol: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(self.pro.adj_factor, ts_code=self._ts_code(symbol), start_date="19900101")
        except Exception as exc:
            logger.warning("获取 %s 复权因子失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.rename(columns={"adj_factor": "hfq_factor"}).copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df["symbol"] = str(symbol).zfill(6)
        return df[["symbol", "trade_date", "hfq_factor"]].dropna(subset=["trade_date"])

    def fetch_valuation(self, symbol: str) -> Any:
        pd = _pd()
        try:
            df = self._retry(
                self.pro.daily_basic,
                ts_code=self._ts_code(symbol),
                start_date="19900101",
                fields="ts_code,trade_date,total_mv,pb,pe_ttm",
            )
        except Exception as exc:
            logger.warning("获取 %s 估值失败: %s", symbol, exc)
            return pd.DataFrame()
        if df is None or df.empty:
            return pd.DataFrame()
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df["symbol"] = str(symbol).zfill(6)
        return df[["trade_date", "symbol", "total_mv", "pb", "pe_ttm"]].dropna(subset=["trade_date"])

    def fetch_financial_report(self, symbol: str) -> Any:
        """Combine the Tushare income, balance-sheet and cash-flow endpoints.

        Tushare names some fields differently from Sina.  Missing fields are
        left null and the SQLite schema remains stable across both sources.
        """
        pd = _pd()
        ts_code = self._ts_code(symbol)
        calls = (
            ("income", "ts_code,ann_date,end_date,revenue,oper_cost,sell_exp,admin_exp,fin_exp,rd_exp,n_income,n_income_attr_p,eps"),
            ("balancesheet", "ts_code,ann_date,end_date,money_cap,accounts_receiv,inventory,goodwill,contract_liab,total_assets,total_liab,total_hldr_eqy_exc_min_int,tot_hldr_eqy_exc_min_int,st_borr,lt_borr,bonds_payable,non_cur_liab_due_1y,total_share"),
            ("cashflow", "ts_code,ann_date,end_date,n_cashflow_act,n_cashflow_inv_act,n_cash_flows_fnc_act,c_pay_acq_const_fiolta_intan,c_pay_assets"),
        )
        merged: Any | None = None
        for endpoint, fields in calls:
            try:
                frame = self._retry(getattr(self.pro, endpoint), ts_code=ts_code, fields=fields)
            except Exception as exc:
                logger.debug("Tushare %s %s 失败: %s", symbol, endpoint, exc)
                continue
            if frame is None or frame.empty or "end_date" not in frame.columns:
                continue
            frame = frame.copy().rename(columns={"end_date": "report_date", "ann_date": "announce_date"})
            frame["report_date"] = pd.to_datetime(frame["report_date"], errors="coerce").dt.strftime("%Y-%m-%d")
            if "announce_date" in frame:
                frame["announce_date"] = pd.to_datetime(frame["announce_date"], errors="coerce").dt.strftime("%Y-%m-%d")
            frame = frame.dropna(subset=["report_date"]).drop_duplicates("report_date")
            if merged is None:
                merged = frame
            else:
                merged = merged.merge(frame, on="report_date", how="outer", suffixes=("", "_new"))
                for col in frame.columns:
                    if col == "report_date" or f"{col}_new" not in merged.columns:
                        continue
                    merged[col] = merged[col].fillna(merged[f"{col}_new"])
                    merged = merged.drop(columns=f"{col}_new")
        if merged is None or merged.empty:
            return pd.DataFrame()

        rename = {
            "oper_cost": "operating_cost", "sell_exp": "sell_expense", "admin_exp": "admin_expense",
            "fin_exp": "finance_expense", "rd_exp": "rd_expense", "n_income": "net_profit",
            "n_income_attr_p": "net_profit_attr", "money_cap": "cash", "accounts_receiv": "accounts_receivable",
            "total_assets": "total_assets", "total_liab": "total_liabilities", "total_hldr_eqy_exc_min_int": "equity_attr",
            "tot_hldr_eqy_exc_min_int": "equity", "contract_liab": "contract_liability", "st_borr": "_short_loan",
            "lt_borr": "_long_loan", "bonds_payable": "_bond_payable", "non_cur_liab_due_1y": "_current_portion_noncurrent",
            "total_share": "_paid_in_capital", "n_cashflow_act": "operating_cf", "n_cashflow_inv_act": "investing_cf",
            "n_cash_flows_fnc_act": "financing_cf", "c_pay_acq_const_fiolta_intan": "capex",
        }
        merged = merged.rename(columns=rename)
        merged["report_type"] = merged["report_date"].map(self._infer_report_type)
        merged["interest_bearing_debt"] = merged.apply(lambda r: sum(float(r.get(c) or 0) for c in ("_short_loan", "_long_loan", "_bond_payable", "_current_portion_noncurrent")) or None, axis=1)
        merged["free_cf"] = merged.apply(lambda r: (r.get("operating_cf") - r.get("capex")) if pd.notna(r.get("operating_cf")) and pd.notna(r.get("capex")) else None, axis=1)
        merged["bvps"] = merged.apply(lambda r: (r.get("equity_attr") / r.get("_paid_in_capital")) if pd.notna(r.get("equity_attr")) and pd.notna(r.get("_paid_in_capital")) and r.get("_paid_in_capital") else None, axis=1)
        merged["symbol"] = str(symbol).zfill(6)
        merged["is_preliminary"] = 0
        merged["data_source"] = "tushare"
        merged = merged.drop(columns=[c for c in merged.columns if c.startswith("_")], errors="ignore")
        columns = [
            "symbol", "report_date", "report_type", "announce_date", "revenue", "operating_income", "operating_cost", "sell_expense", "admin_expense", "rd_expense", "finance_expense", "net_profit", "net_profit_attr", "eps", "total_assets", "total_liabilities", "equity_attr", "equity", "cash", "accounts_receivable", "inventory", "goodwill", "contract_liability", "interest_bearing_debt", "bvps", "operating_cf", "investing_cf", "financing_cf", "capex", "free_cf", "is_preliminary", "data_source", "is_audited",
        ]
        for col in columns:
            if col not in merged.columns:
                merged[col] = None
        return merged[columns].sort_values("report_date").reset_index(drop=True)

    def fetch_trade_calendar(self, start_year: int = 2010) -> Any:
        pd = _pd()
        try:
            df = self._retry(
                self.pro.trade_cal,
                exchange="SSE",
                start_date=f"{int(start_year):04d}0101",
                end_date="20991231",
                is_open="1",
            )
        except Exception as exc:
            logger.warning("获取 Tushare 交易日历失败: %s", exc)
            return pd.DataFrame(columns=["trade_date", "is_open"])
        if df is None or df.empty:
            return pd.DataFrame(columns=["trade_date", "is_open"])
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["cal_date"], errors="coerce").dt.strftime("%Y-%m-%d")
        df["is_open"] = 1
        return df[["trade_date", "is_open"]].dropna(subset=["trade_date"])

    @staticmethod
    def _infer_report_type(report_date: str) -> str:
        return {"03-31": "q1", "06-30": "interim", "09-30": "q3", "12-31": "annual"}.get(str(report_date)[4:10], "other")
