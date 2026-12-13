"""A 股交易制度规则：板块划分、涨跌幅限制、价格取整、财报法定披露期限。

这里只有纯函数，不读数据库。规则都是"常规情形"的近似：不识别股改复牌、
重大资产重组复牌首日等不设涨跌幅的特殊交易日，调用方应把结果当作标记而不是事实。
"""

from __future__ import annotations

from datetime import date
from typing import Optional

import numpy as np

SH_MAIN, SZ_MAIN, CHINEXT, STAR, BJ, OTHER = "SH_MAIN", "SZ_MAIN", "CHINEXT", "STAR", "BJ", "OTHER"

CHINEXT_REFORM = "2020-08-24"      # 创业板注册制：涨跌幅 10% -> 20%，新股前 5 日不设涨跌幅
MAIN_REGISTRATION = "2023-04-10"   # 主板注册制：新股前 5 日不设涨跌幅
ST_LIMIT = 0.05
# 主板风险警示股票的涨跌幅自这一天起由 5% 放宽到 10%（与普通股票相同）。
# 日期取自行情数据本身：当天起 ST 股票不再封在 5% 的价位上，而是封在 10%。
ST_LIMIT_END = "2026-07-06"


def board_of(symbol: str) -> str:
    """按代码前缀判断板块。"""

    s = str(symbol).zfill(6)
    if s.startswith(("688", "689")):
        return STAR
    if s.startswith(("300", "301", "302")):
        return CHINEXT
    if s.startswith(("600", "601", "603", "605")):
        return SH_MAIN
    if s.startswith(("000", "001", "002", "003")):
        return SZ_MAIN
    if s.startswith(("4", "8", "92")):
        return BJ
    return OTHER


def board_limit(board: str, trade_date: str) -> Optional[float]:
    """板块的常规涨跌幅比例（不含 ST）。``trade_date`` 为 ISO 字符串。"""

    if board in (SH_MAIN, SZ_MAIN):
        return 0.10
    if board == CHINEXT:
        return 0.20 if trade_date >= CHINEXT_REFORM else 0.10
    if board == STAR:
        return 0.20
    if board == BJ:
        return 0.30
    return None


def ipo_free_days(board: str, list_date: str) -> int:
    """新股上市后不设（或采用特殊）涨跌幅限制的交易日数。

    核准制下首日涨幅上限 44%，这里同样当作"不适用常规涨跌幅"处理。
    """

    if board == STAR:
        return 5
    if board == CHINEXT:
        return 5 if list_date >= CHINEXT_REFORM else 1
    if board in (SH_MAIN, SZ_MAIN):
        return 5 if list_date >= MAIN_REGISTRATION else 1
    if board == BJ:
        return 1
    return 0


def round_price(values, decimals: int = 2):
    """交易所价格取整：四舍五入到分（不是银行家舍入），支持标量和数组。"""

    scale = 10 ** decimals
    return np.floor(np.asarray(values, dtype="float64") * scale + 0.5 + 1e-6) / scale


def limit_prices(pre_close, pct):
    """由前收盘价和涨跌幅比例计算（涨停价, 跌停价）。"""

    pre_close = np.asarray(pre_close, dtype="float64")
    pct = np.asarray(pct, dtype="float64")
    return round_price(pre_close * (1.0 + pct)), round_price(pre_close * (1.0 - pct))


def statutory_deadline(report_date: str) -> Optional[str]:
    """定期报告的法定披露截止日。

    一季报 4/30、半年报 8/31、三季报 10/31、年报次年 4/30。
    个别年份监管允许延期（如 2020 年疫情），那类情形由实际公告日覆盖。
    """

    year, month_day = int(report_date[:4]), report_date[5:10]
    if month_day == "03-31":
        return date(year, 4, 30).isoformat()
    if month_day == "06-30":
        return date(year, 8, 31).isoformat()
    if month_day == "09-30":
        return date(year, 10, 31).isoformat()
    if month_day == "12-31":
        return date(year + 1, 4, 30).isoformat()
    return None


def report_period(report_date: str) -> Optional[int]:
    """报告期在会计年度中的序号：1=一季报 2=半年报 3=三季报 4=年报。"""

    return {"03-31": 1, "06-30": 2, "09-30": 3, "12-31": 4}.get(report_date[5:10])
