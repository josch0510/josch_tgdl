"""Dashboard + Server-Sent Events stream."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse

from ...core.priority import level_of
from ...storage.repo import HistoryFilter
from ..common import core, render, require_session
from ..pagination import Pager, get_pager, qs_with
from ..security import SESSION_COOKIE, Session, SessionManager

if TYPE_CHECKING:
    from ...app import App

router = APIRouter()

SSE_PING_SECONDS = 15
QUEUE_PAGE_SIZE = 10      # dashboard queue: fixed page size
SSE_RECHECK_SESSION_SECONDS = 60
# Event types the browser cares about (others stay server-side).
SSE_TYPES = {"progress", "job_start", "job_end", "queue", "flood", "pool", "backfill", "monitors",
             "log"}


async def dashboard_data(app: "App", pager: Pager) -> dict[str, Any]:
    tz = app.settings.tz
    today_start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    today_count, today_bytes = await app.repo.download_stats_since(today_start)
    counts = await app.repo.job_counts()
    pool = app.pool.status()
    for a in pool["active"]:
        a["percent"] = int(a["done"] * 100 / a["total"]) if a["total"] else 0
        a["eta"] = (a["total"] - a["done"]) / a["speed"] if a["speed"] and a["total"] else None
    return {
        "today_count": today_count,
        "today_bytes": today_bytes,
        "pending": counts.get("pending", 0),
        "running": counts.get("running", 0),
        "failed": counts.get("failed", 0),
        "pool": pool,
        # combined throughput of all running downloads (bytes/s)
        "total_speed": sum(a["speed"] or 0 for a in pool["active"]),
        "limit_total": app.settings.get("download_limit_total"),
        "limit_per": app.settings.get("download_limit_per"),
        "per_chat": await app.repo.per_chat_stats(
            today_start, limit=pager.per_page,
            offset=pager.set_total(await app.repo.count_download_chats()).offset),
        "per_chat_pager": pager,
        "backfills": [p for p in app.backfill.progress.values() if p["status"] == "running"],
        "monitors_enabled": app.monitors.enabled_count,
        "monitors_total": len(app.monitors.monitors),
        "floods": app.flood_status(),
        "now": time.time(),
    }


def dashboard_back(request: Request) -> str:
    """The dashboard URL with the current list state (used by remove forms;
    partial requests carry the same query as the page)."""
    qs = qs_with(request.query_params, drop=("ok", "err", "n"))
    return "/" + ("?" + qs if qs else "")


async def queue_data(request: Request) -> dict[str, Any]:
    """Waiting files in download order, filtered by chat / filename."""
    app = core(request)
    qp = request.query_params
    try:
        chat_id = int(qp["chat"]) if qp.get("chat") else None
    except ValueError:
        chat_id = None
    f = HistoryFilter(chat_id=chat_id, query=qp.get("q", "")[:200].strip())
    qpager = get_pager(request, "dashqueue", "q_", choices=(QUEUE_PAGE_SIZE,))
    rows, total = await app.repo.search_queue(f, limit=qpager.per_page, offset=qpager.offset,
                                              waiting_only=True)
    qpager.set_total(total)
    if not rows and total:
        rows, _ = await app.repo.search_queue(f, limit=qpager.per_page, offset=qpager.offset,
                                              waiting_only=True)
    for i, r in enumerate(rows):
        r["position"] = qpager.offset + i + 1
        r["level"] = level_of((app.monitors.monitors.get(r["chat_id"]) or {}).get("priority"))
    return {"queue_rows": rows, "qpager": qpager, "dash_back": dashboard_back(request)}


@router.get("/")
async def dashboard(request: Request, _s: Session = Depends(require_session)) -> Response:
    app = core(request)
    pager = get_pager(request, "perchat", "c_")
    return render(request, "dashboard.html", d=await dashboard_data(app, pager), pager=pager,
                  queue_chats=await app.repo.history_chats(), **await queue_data(request))


@router.get("/partials/dashboard")
async def dashboard_partial(request: Request, _s: Session = Depends(require_session)) -> Response:
    pager = get_pager(request, "perchat", "c_")
    return render(request, "partials/dashboard_live.html", d=await dashboard_data(core(request), pager),
                  pager=pager, query=dict(request.query_params), dash_back=dashboard_back(request))


@router.get("/partials/queue")
async def queue_partial(request: Request, _s: Session = Depends(require_session)) -> Response:
    return render(request, "partials/queue_list.html", query=dict(request.query_params),
                  **await queue_data(request))


@router.get("/partials/flood")
async def flood_partial(request: Request, _s: Session = Depends(require_session)) -> Response:
    return render(request, "partials/flood.html")


@router.get("/events")
async def events(request: Request, _s: Session = Depends(require_session)) -> Response:
    app = core(request)
    sessions: SessionManager = request.app.state.sessions
    token = request.cookies.get(SESSION_COOKIE)

    async def stream() -> AsyncIterator[str]:
        yield "retry: 3000\n\n"
        last_ping = last_check = time.monotonic()
        async with app.bus.subscribe() as q:
            while not app.shutting_down.is_set():
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=1.0)
                except TimeoutError:
                    ev = None
                now = time.monotonic()
                if now - last_check >= SSE_RECHECK_SESSION_SECONDS:
                    last_check = now
                    if await sessions.validate(token) is None:
                        yield "event: logout\ndata: {}\n\n"
                        return
                if await request.is_disconnected():
                    return
                if ev is not None and ev.type in SSE_TYPES:
                    yield f"event: {ev.type}\ndata: {json.dumps(ev.data, default=str)}\n\n"
                elif now - last_ping >= SSE_PING_SECONDS:
                    last_ping = now
                    yield ": ping\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

