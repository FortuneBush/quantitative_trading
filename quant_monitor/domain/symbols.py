"""证券代码、市场时区与板块涨跌幅规则。"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Tuple, Union

# 中国没有夏令时，用固定偏移即可，避免 Windows 缺少 IANA 时区库的问题。
SHANGHAI_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

_CANONICAL = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")
_PREFIXED = re.compile(r"^(SH|SZ|BJ)(\d{6})$")
_BARE = re.compile(r"^\d{6}$")


def now_market() -> datetime:
    """当前上海时间（带时区）。"""

    return datetime.now(tz=SHANGHAI_TZ)


def ensure_market_time(value: datetime) -> datetime:
    """校验时间戳带时区，并归一化到上海时间。"""

    if not isinstance(value, datetime):
        raise TypeError("timestamp must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return value.astimezone(SHANGHAI_TZ)


def parse_day(value: Union[str, date, datetime]) -> date:
    """把 ``2026-12-11`` / ``20261211`` / date / datetime 统一成 date。"""

    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        text = "{}-{}-{}".format(text[:4], text[4:6], text[6:])
    return date.fromisoformat(text[:10])


def exchange_of(code: str) -> str:
    """按 6 位股票代码推断交易所（仅用于股票，指数必须显式带后缀）。"""

    if code.startswith(("92", "4", "8")):
        return "BJ"
    if code.startswith(("6", "9", "5")):
        return "SH"
    return "SZ"


def normalize_symbol(symbol: str) -> str:
    """返回 ``600519.SH`` 形式的规范代码。

    接受 ``600519``、``sh600519``、``600519.sh`` 等常见写法；无法识别时抛出
    ``ValueError``。
    """

    text = str(symbol).strip().upper()
    if _CANONICAL.fullmatch(text):
        return text
    match = _PREFIXED.fullmatch(text)
    if match:
        return "{}.{}".format(match.group(2), match.group(1))
    if _BARE.fullmatch(text):
        return "{}.{}".format(text, exchange_of(text))
    raise ValueError("无法识别的证券代码: {!r}（应为 600519 或 600519.SH）".format(symbol))


def symbol_code(symbol: str) -> str:
    """``600519.SH`` -> ``600519``。"""

    return normalize_symbol(symbol)[:6]


def limit_prices(pre_close: float, ratio: float) -> Tuple[float, float]:
    """按昨收和涨跌幅比例计算（涨停价, 跌停价），四舍五入到分。"""

    base = Decimal(str(pre_close))
    cent = Decimal("0.01")
    up = (base * Decimal(str(1 + ratio))).quantize(cent, rounding=ROUND_HALF_UP)
    down = (base * Decimal(str(1 - ratio))).quantize(cent, rounding=ROUND_HALF_UP)
    return float(up), float(down)


def limit_ratio(symbol: str, name: Optional[str] = None) -> float:
    """常规涨跌幅限制比例。

    这是近似规则：不识别新股上市首日、退市整理等特殊情形，只用于在没有
    涨停池数据时粗略统计涨跌停家数。
    """

    code = symbol[:6]
    exchange = symbol[-2:] if "." in symbol else exchange_of(code)
    if exchange == "BJ":
        return 0.30
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if name and "ST" in name.upper():
        return 0.05
    return 0.10
