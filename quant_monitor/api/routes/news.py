"""消息：检索、标签统计、手动刷新。"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from quant_monitor.api.deps import get_container, parse_day_param, parse_symbol
from quant_monitor.container import Container

router = APIRouter(tags=["消息"])


@router.get("/news")
def news_feed(
    scope: str = Query("all", pattern="^(all|important|watchlist)$"),
    tag: str = "",
    q: str = Query("", max_length=60),
    day: Optional[str] = None,
    symbol: Optional[str] = None,
    sentiment: str = Query("", pattern="^(|positive|negative)$"),
    before: Optional[int] = None,
    limit: int = Query(40, ge=1, le=100),
    c: Container = Depends(get_container),
) -> Dict[str, Any]:
    items = c.news.feed(
        day=parse_day_param(day), keyword=q, tag=tag, scope=scope,
        symbol=parse_symbol(symbol) if symbol else None,
        sentiment=sentiment, before_id=before, limit=limit,
    )
    return {"items": items, "has_more": len(items) == limit, "last_refresh": c.news.last_refresh}


@router.get("/news/tags")
def news_tags(days: int = Query(3, ge=1, le=30), c: Container = Depends(get_container)) -> Dict[str, Any]:
    return {"tags": c.news.tags(days)}


@router.post("/news/refresh")
def news_refresh(c: Container = Depends(get_container)) -> Dict[str, Any]:
    """立即拉取一次资讯（含自选股新闻）。"""

    return c.news.refresh(include_watchlist=True)
