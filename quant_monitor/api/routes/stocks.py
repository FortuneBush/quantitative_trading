"""自选与个股。"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from quant_monitor.api.deps import get_container, parse_symbol
from quant_monitor.container import Container

router = APIRouter(tags=["自选与个股"])


class WatchlistAdd(BaseModel):
    symbol: str = Field(min_length=6, max_length=12)
    note: str = Field(default="", max_length=200)


class WatchlistNote(BaseModel):
    note: str = Field(default="", max_length=200)


@router.get("/watchlist")
def watchlist(c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.stocks.watchlist_overview()


@router.post("/watchlist", status_code=201)
def watchlist_add(body: WatchlistAdd, c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.stocks.add_to_watchlist(parse_symbol(body.symbol), body.note)


@router.patch("/watchlist/{symbol}")
def watchlist_note(symbol: str, body: WatchlistNote, c: Container = Depends(get_container)) -> Dict[str, Any]:
    if not c.watchlist.set_note(parse_symbol(symbol), body.note):
        raise HTTPException(status_code=404, detail="{} 不在自选中".format(symbol))
    return {"symbol": parse_symbol(symbol), "note": body.note}


@router.delete("/watchlist/{symbol}")
def watchlist_remove(symbol: str, c: Container = Depends(get_container)) -> Dict[str, Any]:
    if not c.watchlist.remove(parse_symbol(symbol)):
        raise HTTPException(status_code=404, detail="{} 不在自选中".format(symbol))
    return {"removed": parse_symbol(symbol)}


@router.get("/stocks/search")
def stock_search(q: str = Query("", max_length=20), c: Container = Depends(get_container)) -> Dict[str, Any]:
    """按代码或名称搜索（名录来自最近一次全市场快照）。"""

    items = c.market.search_instruments(q, limit=12)
    text = q.strip()
    if not items and len(text) == 6 and text.isdigit():
        # 名录还没采集时，允许直接用 6 位代码添加。
        symbol = parse_symbol(text)
        items = [{"symbol": symbol, "name": c.market.instrument_name(symbol) or symbol}]
    watching = set(c.watchlist.symbols())
    for item in items:
        item["in_watchlist"] = item["symbol"] in watching
    return {"items": items, "catalogue_size": c.market.instrument_count()}


@router.get("/stocks/{symbol}")
def stock_detail(symbol: str, c: Container = Depends(get_container)) -> Dict[str, Any]:
    return c.stocks.detail(parse_symbol(symbol))
