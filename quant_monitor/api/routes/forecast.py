"""次日展望与预测战绩。"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from quant_monitor.api.deps import get_container, parse_day_param
from quant_monitor.container import Container
from quant_monitor.domain.symbols import SHANGHAI_TZ

router = APIRouter(tags=["展望"])


@router.get("/outlook")
def outlook(day: Optional[str] = None, c: Container = Depends(get_container)) -> Dict[str, Any]:
    """某个交易日收盘后做出的展望；不传 ``day`` 时返回最新一批。"""

    document = c.forecast.document(parse_day_param(day))
    if document is None:
        raise HTTPException(status_code=404, detail="还没有展望数据，请先采集")
    latest_closed = c.calendar.latest_closed()
    document["is_current"] = document["made_on"] == latest_closed.isoformat()
    document["latest_closed_day"] = latest_closed.isoformat()
    # 收盘之后到下一交易日开盘之前的要闻，帮助判断隔夜消息面。
    since = datetime.combine(date.fromisoformat(document["made_on"]), time(15, 0), tzinfo=SHANGHAI_TZ)
    document["overnight_news"] = c.news.highlights(since, limit=10)
    return document


@router.get("/outlook/track-record")
def track_record(limit: int = Query(60, ge=1, le=300), c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.forecast.track_record(limit)
