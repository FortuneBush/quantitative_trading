"""系统状态与采集任务。"""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends

from quant_monitor import __version__
from quant_monitor.api.deps import get_container
from quant_monitor.container import Container

router = APIRouter(tags=["系统"])


@router.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "version": __version__}


@router.get("/status")
def status(c: Container = Depends(get_container)) -> Dict[str, Any]:
    now = c.clock()
    latest_closed = c.calendar.latest_closed(now)
    latest_review = c.reviews.latest_day()
    return {
        "version": __version__,
        "now": now.isoformat(timespec="seconds"),
        "config": c.settings.public_dict(),
        "market": {
            "phase": c.calendar.phase(now),
            "is_trading_day": c.calendar.is_trading_day(now.date()),
            "latest_closed_day": latest_closed.isoformat(),
            "next_trading_day": c.calendar.next(latest_closed).isoformat(),
            "calendar_source": c.calendar.source,
        },
        "data": {
            "latest_review_day": latest_review.isoformat() if latest_review else None,
            "review_is_current": latest_review == latest_closed,
            "needs_sync": c.sync.needs_sync(),
            "review_days": len(c.reviews.days()),
            "snapshot_days": len(c.market.snapshot_days()),
            "instruments": c.market.instrument_count(),
            "news_count": c.news_store.count(),
            "latest_news_at": c.news_store.latest_time(),
            "news_last_refresh": c.news.last_refresh,
            "watchlist": len(c.watchlist.symbols()),
            "database": c.db.path,
        },
        "sync": c.sync.state(),
    }


@router.get("/sync")
def sync_state(c: Container = Depends(get_container)) -> Dict[str, Any]:
    return {"current": c.sync.state(), "history": c.sync_runs.recent(12)}


@router.post("/sync", status_code=202)
def sync_start(force: bool = False, c: Container = Depends(get_container)) -> Dict[str, Any]:
    """启动一次后台采集；已有任务在运行时返回当前进度。"""

    return c.sync.start(force=force)
