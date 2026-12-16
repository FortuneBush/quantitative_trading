"""研究用的读取接口：把原始行情、清洗后的派生字段和时点化财报拼成可直接使用的表。

    from q_platform.clean import CleanData

    with CleanData("data/clean.db") as data:
        bars = data.bars(start="2020-01-01", end="2024-12-31", adjust="hfq")
        bars = data.with_valuation(bars)                 # 加上 pe_ttm / pb / ps_ttm
        pool = data.tradable(bars, min_days_listed=120)  # 剔除次新、风险警示、一字板

价格列的约定：``open/high/low/close`` 永远是不复权价（与涨跌停价、成交额、市值可比）；
复权价在 ``open_adj/high_adj/low_adj/close_adj``；收益率直接用 ``ret``。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, List, Optional, Sequence, Union

import numpy as np
import pandas as pd

from q_platform.clean.adjust import apply_adjustment
from q_platform.clean.fundamentals import asof_fundamentals

_RAW_COLUMNS = ("open", "high", "low", "close", "volume", "amount")


class CleanData:
    def __init__(self, clean_path: Union[str, Path] = "data/clean.db", raw_path: Union[str, Path, None] = None) -> None:
        clean_path = Path(clean_path)
        if not clean_path.exists():
            raise FileNotFoundError("找不到清洗库 {}，先运行 python -m q_platform.clean build".format(clean_path))
        self.conn = sqlite3.connect("file:{}?mode=ro".format(clean_path.as_posix()), uri=True)
        if raw_path is None:
            row = self.conn.execute("SELECT value FROM meta WHERE key = 'raw_path'").fetchone()
            raw_path = row[0] if row else None
            if raw_path is None or not Path(raw_path).exists():
                raw_path = clean_path.with_name("market.db")
        raw_path = Path(raw_path)
        if not raw_path.exists():
            raise FileNotFoundError("找不到原始库 {}".format(raw_path))
        self.conn.execute("ATTACH DATABASE ? AS raw", ("file:{}?mode=ro".format(raw_path.as_posix()),))
        self._fin: Optional[pd.DataFrame] = None

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "CleanData":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ---- 行情 ---------------------------------------------------------------
    def bars(
        self,
        symbols: Optional[Sequence[str]] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        *,
        adjust: str = "hfq",
        asof: Optional[str] = None,
        asset_type: Optional[str] = "stock",
    ) -> pd.DataFrame:
        """日线：不复权 OHLCV + 派生字段 + 复权价。只包含实际有成交的交易日。

        adjust: ``"hfq"`` 后复权（回测用，默认）、``"qfq"`` 前复权、``"none"`` 不加复权价。
        asof:   前复权的基准日，默认取 ``end``。回测中它应当是"当时"的日期：把 asof 设成
                比所用数据更晚的日期，等于让历史价格带上了未来的分红送股信息。
        """

        where, params = [], []  # type: List[str], List[Any]
        if symbols is not None:
            symbols = [str(s).zfill(6) for s in symbols]
            where.append("d.symbol IN ({})".format(",".join("?" * len(symbols))))
            params += symbols
        if start:
            where.append("d.trade_date >= ?")
            params.append(start)
        if end:
            where.append("d.trade_date <= ?")
            params.append(end)
        if asset_type:
            where.append("s.asset_type = ?")
            params.append(asset_type)
        sql = (
            "SELECT d.symbol, d.trade_date, {raw}, d.* FROM daily d "
            "JOIN symbol_state s ON s.symbol = d.symbol "
            "JOIN raw.daily_bars b ON b.symbol = d.symbol AND b.trade_date = d.trade_date {where} "
            "ORDER BY d.symbol, d.trade_date"
        ).format(raw=", ".join("b." + c for c in _RAW_COLUMNS), where=("WHERE " + " AND ".join(where)) if where else "")
        frame = pd.read_sql_query(sql, self.conn, params=params)
        frame = frame.loc[:, ~frame.columns.duplicated()]
        if adjust not in ("hfq", "qfq", "none", None):
            raise ValueError("adjust 只能是 'hfq'、'qfq' 或 'none'")
        if frame.empty or adjust in ("none", None):
            return frame
        if adjust == "qfq" and (asof or end):
            # 基准日的因子不一定在所取区间内（例如只取了基准日之前的一段），单独查一次。
            return self._with_qfq_base(frame, asof or end)
        return apply_adjustment(frame, adjust, factor_col="adj_factor", suffix="_adj")

    def _with_qfq_base(self, frame: pd.DataFrame, asof: str) -> pd.DataFrame:
        symbols = frame["symbol"].unique().tolist()
        base = {}
        for offset in range(0, len(symbols), 500):
            chunk = symbols[offset: offset + 500]
            rows = self.conn.execute(
                "SELECT d.symbol, d.adj_factor FROM daily d JOIN (SELECT symbol, MAX(trade_date) AS t FROM daily "
                "WHERE symbol IN ({}) AND trade_date <= ? GROUP BY symbol) m ON m.symbol = d.symbol AND m.t = d.trade_date"
                .format(",".join("?" * len(chunk))), chunk + [asof]).fetchall()
            base.update(rows)
        result = frame.copy()
        multiplier = result["adj_factor"] / result["symbol"].map(base).astype("float64")
        for column in ("open", "high", "low", "close"):
            result[column + "_adj"] = result[column] * multiplier
        return result

    def trade_dates(self, start: Optional[str] = None, end: Optional[str] = None) -> List[str]:
        rows = self.conn.execute(
            "SELECT trade_date FROM raw.trade_calendar WHERE is_open = 1 AND trade_date >= ? AND trade_date <= ? ORDER BY 1",
            (start or "0000", end or "9999")).fetchall()
        return [row[0] for row in rows]

    # ---- 财务 ---------------------------------------------------------------
    def fundamentals(self, symbols: Optional[Sequence[str]] = None) -> pd.DataFrame:
        """时点化财报表 fin_pit（字段说明见 fundamentals.py）。"""

        if symbols is None:
            if self._fin is None:
                self._fin = pd.read_sql_query("SELECT * FROM fin_pit", self.conn)
            return self._fin
        symbols = [str(s).zfill(6) for s in symbols]
        return pd.read_sql_query(
            "SELECT * FROM fin_pit WHERE symbol IN ({})".format(",".join("?" * len(symbols))), self.conn, params=symbols)

    def with_fundamentals(self, panel: pd.DataFrame, columns: Sequence[str]) -> pd.DataFrame:
        """给 ``symbol, trade_date`` 面板附加"当日已公布的最新一期财报"的指定字段。"""

        symbols = panel["symbol"].unique().tolist()
        fin = self.fundamentals(symbols if len(symbols) <= 500 else None)
        joined = asof_fundamentals(panel, fin, list(columns))
        result = panel.reset_index(drop=True).copy()
        for column in ["report_date"] + list(columns):
            result[column] = joined[column].to_numpy()
        return result

    def with_valuation(self, panel: pd.DataFrame) -> pd.DataFrame:
        """附加由总市值和时点化财报计算的估值倍数：pe_ttm、pb、ps_ttm。

        分母非正（亏损、净资产为负）时倍数为空——做因子时建议改用倒数
        （ep = 净利润 / 市值），它在亏损时仍然有意义。
        """

        result = self.with_fundamentals(panel, ["net_profit_attr_ttm", "equity_attr", "revenue_ttm"])
        mv = result["total_mv"]

        def multiple(denominator: pd.Series) -> pd.Series:
            return (mv / denominator.where(denominator > 0)).astype("float64")

        result["pe_ttm"] = multiple(result["net_profit_attr_ttm"])
        result["pb"] = multiple(result["equity_attr"])
        result["ps_ttm"] = multiple(result["revenue_ttm"])
        return result

    # ---- 可交易股票池 ---------------------------------------------------------
    @staticmethod
    def tradable(panel: pd.DataFrame, *, min_days_listed: int = 120, exclude_st: bool = True,
                 exclude_one_word: bool = True, exclude_flagged: bool = True) -> pd.DataFrame:
        """常用的股票池过滤。停牌日本来就不在表里，不需要额外处理。

        min_days_listed:   上市不满这么多自然日的次新股不要（新股行情不具代表性）。
        exclude_st:        去掉当天处于风险警示的股票（st_like，只用当天及以前的信息）。
        exclude_one_word:  去掉当日一字涨跌停的股票（买不进或卖不出）。
        exclude_flagged:   去掉价格 / 成交数据有质量标记的行。
        """

        keep = np.ones(len(panel), dtype=bool)
        if min_days_listed:
            keep &= (panel["days_listed"].fillna(10 ** 6) >= min_days_listed).to_numpy()
        if exclude_st:
            keep &= (panel["st_like"] == 0).to_numpy()
        if exclude_one_word:
            keep &= (panel["one_word"] == 0).to_numpy()
        if exclude_flagged:
            keep &= ((panel["flag"].astype("int64") & 7) == 0).to_numpy()   # OHLC / 成交均价 / 异常跳变
        return panel[keep]

    # ---- 质量问题 -------------------------------------------------------------
    def issues(self, severity: Optional[str] = None, symbol: Optional[str] = None) -> pd.DataFrame:
        where, params = [], []  # type: List[str], List[Any]
        if severity:
            where.append("severity = ?")
            params.append(severity)
        if symbol:
            where.append("symbol = ?")
            params.append(str(symbol).zfill(6))
        return pd.read_sql_query(
            "SELECT * FROM dq_issues {} ORDER BY dataset, check_name, symbol".format(
                ("WHERE " + " AND ".join(where)) if where else ""), self.conn, params=params)
