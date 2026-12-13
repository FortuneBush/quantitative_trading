"""Apply the persisted adjustment factors to raw OHLC data."""

from __future__ import annotations

from typing import Any


def _pd() -> Any:
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("adjustment helpers require pandas") from exc
    return pd


def apply_hfq(bars: Any, factors: Any, *, price_columns: tuple[str, ...] = ("open", "high", "low", "close")) -> Any:
    """Return post-adjusted prices while keeping raw volume/turnover fields.

    ``factors`` must contain ``symbol``, ``trade_date`` and ``hfq_factor``.
    The operation is a new DataFrame and does not mutate the input bars.
    """
    pd = _pd()
    return _apply(bars, factors, "hfq_factor", price_columns, pd)


def apply_qfq(bars: Any, factors: Any, *, price_columns: tuple[str, ...] = ("open", "high", "low", "close"),
              asof: str | None = None) -> Any:
    """Return forward-adjusted prices with the price on the base date unchanged.

    ``asof`` is the base date ("as seen on that day"). Without it the base is
    the last date in ``factors``, which makes every historical price depend on
    corporate actions that happened later: fine for charts, but a look-ahead
    in a backtest. Returns are identical under hfq and qfq, so prefer
    ``apply_hfq`` (or the ``ret`` column of the clean layer) for backtests.
    """
    pd = _pd()
    if factors is None or factors.empty:
        return bars.copy()
    factor_frame = factors.copy()
    factor_frame["trade_date"] = pd.to_datetime(factor_frame["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    factor_frame["hfq_factor"] = pd.to_numeric(factor_frame["hfq_factor"], errors="coerce")
    factor_frame = factor_frame.sort_values(["symbol", "trade_date"])
    known = factor_frame if asof is None else factor_frame[factor_frame["trade_date"] <= str(asof)[:10]]
    latest = factor_frame["symbol"].map(known.groupby("symbol")["hfq_factor"].last())
    factor_frame["qfq_factor"] = factor_frame["hfq_factor"] / latest
    return _apply(bars, factor_frame, "qfq_factor", price_columns, pd)


def _apply(bars: Any, factors: Any, factor_column: str, price_columns: tuple[str, ...], pd: Any) -> Any:
    if bars is None or bars.empty or factors is None or factors.empty:
        return bars.copy() if bars is not None else pd.DataFrame()
    required = {"symbol", "trade_date", factor_column}
    missing = required.difference(factors.columns)
    if missing:
        raise ValueError(f"factors missing columns: {sorted(missing)}")
    result = bars.copy()
    result["symbol"] = result["symbol"].astype(str).str.zfill(6)
    result["trade_date"] = pd.to_datetime(result["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    factor_frame = factors[["symbol", "trade_date", factor_column]].copy()
    factor_frame["symbol"] = factor_frame["symbol"].astype(str).str.zfill(6)
    factor_frame["trade_date"] = pd.to_datetime(factor_frame["trade_date"], errors="coerce").dt.strftime("%Y-%m-%d")
    result = result.merge(factor_frame, on=["symbol", "trade_date"], how="left", validate="many_to_one")
    # A bar without a factor stays NaN after adjustment. Treating it as
    # "factor 1" would silently mix adjusted and unadjusted prices.
    result[factor_column] = pd.to_numeric(result[factor_column], errors="coerce")
    for column in price_columns:
        if column in result.columns:
            result[column] = pd.to_numeric(result[column], errors="coerce") * result[factor_column]
    return result.drop(columns=[factor_column])
