"""每日复盘、指数日线与复盘笔记。"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from quant_monitor.analysis.indicators import sma_series
from quant_monitor.api.deps import get_container, parse_day_param
from quant_monitor.container import Container

router = APIRouter(tags=["复盘"])


class JournalBody(BaseModel):
    content: str = Field(default="", max_length=20000)


@router.get("/reviews")
def review_days(c: Container = Depends(get_container)) -> Dict[str, Any]:
    return {"days": c.reviews.days(), "journal_days": c.journal.days()}


@router.get("/reviews/latest")
def latest_review(c: Container = Depends(get_container)) -> Dict[str, Any]:
    day = c.reviews.latest_day()
    if day is None:
        raise HTTPException(status_code=404, detail="还没有复盘数据，请先采集")
    return c.review.get(day)  # type: ignore[return-value]


@router.get("/reviews/{day}")
def review_of(day: str, c: Container = Depends(get_container)) -> Dict[str, Any]:
    target = parse_day_param(day)
    review = c.review.get(target) if target else None
    if review is None:
        raise HTTPException(status_code=404, detail="{} 没有复盘数据".format(day))
    return review


@router.get("/journal/{day}")
def journal_get(day: str, c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.journal.get(parse_day_param(day))  # type: ignore[arg-type]


@router.put("/journal/{day}")
def journal_put(day: str, body: JournalBody, c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.journal.save(parse_day_param(day), body.content)  # type: ignore[arg-type]


@router.get("/indices/{symbol}/bars")
def index_bars(
    symbol: str,
    limit: int = Query(180, ge=20, le=2500),
    end: Optional[str] = None,
    c: Container = Depends(get_container),
) -> Dict[str, Any]:
    spec = next((item for item in c.settings.indices if item.symbol == symbol.upper()), None)
    if spec is None:
        raise HTTPException(status_code=404, detail="未跟踪的指数 {}".format(symbol))
    bars = c.market.index_bars(spec.symbol, end_day=parse_day_param(end), limit=limit)
    closes = [bar["close"] for bar in bars]
    return {
        "symbol": spec.symbol, "name": spec.name, "bars": bars,
        "indicators": {"ma5": sma_series(closes, 5), "ma20": sma_series(closes, 20), "ma60": sma_series(closes, 60)},
    }
