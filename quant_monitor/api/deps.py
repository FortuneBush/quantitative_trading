"""路由共用的依赖与参数解析。"""

from __future__ import annotations

from datetime import date
from typing import Optional

from fastapi import HTTPException, Request

from quant_monitor.container import Container
from quant_monitor.domain.symbols import normalize_symbol


def get_container(request: Request) -> Container:
    return request.app.state.container


def parse_day_param(value: Optional[str]) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")


def parse_symbol(value: str) -> str:
    try:
        return normalize_symbol(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
