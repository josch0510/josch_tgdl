"""Download history: search/filter, retry failed jobs, re-download
records whose file is missing."""

from __future__ import annotations

import asyncio
import os
from datetime import date
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from starlette.datastructures import QueryParams

from ...app import remove_stale_parts
from ...core.categories import CATEGORIES
from ...core.priority import level_of
from ...storage.repo import DuplicateDownload, HistoryFilter
from ...telegram.backfill import BackfillError, local_range_to_utc
from ..common import (
    audit_web, core, current_url, redirect, render, require_csrf, require_session,
)
from ..pagination import get_pager
from ..security import Session

router = APIRouter()

def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


TABS = ("done", "queue", "failed")


def _filters(request: Request, qp: Any = None) -> tuple[dict[str, Any], HistoryFilter, str | None]:
    """Filters from the query string (or from ``qp``, e.g. the query of the
    page a bulk action was made from)."""
    qp = request.query_params if qp is None else qp
    raw = {
        "tab": qp.get("tab") if qp.get("tab") in TABS else "done",
        "chat": qp.get("chat", ""),
        "category": qp.get("category") if qp.get("category") in CATEGORIES else "",
        "q": qp.get("q", "")[:200],
        "date_from": qp.get("date_from", ""),
        "date_to": qp.get("date_to", ""),
    }
    d_from, d_to = _date(raw["date_from"]), _date(raw["date_to"])
    since = until = None
    error = None
    tz = core(request).settings.tz
    try:
        if d_from or d_to:
            since, until = local_range_to_utc(d_from or date(1970, 1, 1), d_to or date(9999, 12, 30), tz)
            since = since if d_from else None
            until = until if d_to else None
    except BackfillError:
        error = "history.bad_range"
    f = HistoryFilter(chat_id=_int(raw["chat"]), category=raw["category"] or None,
                      query=raw["q"].strip(), since=since, until=until)
    return raw, f, error


@router.get("/history")
async def history_page(request: Request, _s: Session = Depends(require_session)) -> Response:
    app = core(request)
    raw, f, error = _filters(request)
    pager = get_pager(request, "history")
    search = {"failed": app.repo.search_failed_jobs, "queue": app.repo.search_queue,
              "done": app.repo.search_downloads}[raw["tab"]]
    rows, total = await search(f, limit=pager.per_page, offset=pager.offset)
    pager.set_total(total)
    if not rows and total:  # page beyond the end (e.g. after removals): show the last page
        rows, _ = await search(f, limit=pager.per_page, offset=pager.offset)
    if raw["tab"] == "done":
        exists = await asyncio.to_thread(lambda: [os.path.exists(r["saved_path"]) for r in rows])
        for r, e in zip(rows, exists, strict=True):
            r["exists"] = e
    elif raw["tab"] == "queue":
        for i, r in enumerate(rows):
            r["position"] = pager.offset + i + 1
            r["level"] = level_of((app.monitors.monitors.get(r["chat_id"]) or {}).get("priority"))
            active = app.pool.active.get(r["id"])
            r["percent"] = int(active.done * 100 / active.total) if active and active.total else None
    counts = await app.repo.job_counts()
    base_qs = {k: v for k, v in raw.items() if v}
    return render(
        request, "history.html", raw=raw, rows=rows, total=total, pager=pager,
        error=error, categories=CATEGORIES, chats=await app.repo.history_chats(),
        failed_count=counts.get("failed", 0),
        queued_count=counts.get("pending", 0) + counts.get("running", 0),
        tab_qs={t: urlencode({**base_qs, "tab": t}) for t in TABS},
        back=current_url(request),
    )


def _back(form: Any) -> str:
    target = str(form.get("back", "/history"))
    return target if target.startswith("/history") else "/history"


@router.post("/history/retry/{job_id}")
async def retry_one(request: Request, job_id: int, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    result = await app.repo.retry_job(job_id)
    form = await request.form()
    if result == "queued":
        await app.queue.notify()
        audit_web(request, "job_retry", f"job={job_id}")
        return redirect(_back(form), ok="job_requeued")
    return redirect(_back(form), err="job_" + result)


@router.post("/history/retry-failed")
async def retry_all(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    queued = 0
    for job_id in await app.repo.failed_job_ids():
        if await app.repo.retry_job(job_id) == "queued":
            queued += 1
    await app.queue.notify()
    audit_web(request, "job_retry_all", f"queued={queued}")
    return redirect(_back(await request.form()), ok="jobs_requeued", n=str(queued))


@router.post("/history/redownload/{download_id}")
async def redownload_one(request: Request, download_id: int,
                         _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    form = await request.form()
    d = await app.repo.get_download(download_id)
    if d is None:
        return redirect(_back(form), err="bad_request")
    if await asyncio.to_thread(os.path.exists, d["saved_path"]):
        return redirect(_back(form), err="file_exists")
    try:
        job_id = await app.repo.requeue_download(download_id)
    except DuplicateDownload:
        return redirect(_back(form), err="job_skipped")
    await app.queue.notify()
    audit_web(request, "redownload", f"download={download_id} job={job_id} chat={d['chat_id']} "
                                     f"msg={d['message_id']}")
    return redirect(_back(form), ok="redownload_queued")


@router.post("/history/redownload-missing")
async def redownload_missing(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    paths = await app.repo.download_paths()
    missing = await asyncio.to_thread(lambda: [i for i, p in paths if not os.path.exists(p)])
    queued = 0
    for download_id in missing:
        try:
            if await app.repo.requeue_download(download_id) is not None:
                queued += 1
        except DuplicateDownload:
            pass
    await app.queue.notify()
    audit_web(request, "redownload_missing", f"missing={len(missing)} queued={queued}")
    return redirect(_back(await request.form()), ok="missing_requeued", n=str(queued))


# ------------------------------------------------------------ removal
def _filters_of(request: Request, back: str) -> HistoryFilter:
    """The filter of the list a bulk action was made from."""
    _, f, _ = _filters(request, QueryParams(urlsplit(back).query))
    return f


@router.post("/history/remove/{job_id}")
async def remove_queued(request: Request, job_id: int, _s: Session = Depends(require_csrf)) -> Response:
    """Remove a queued file; a file being downloaded is stopped and its
    partial file deleted."""
    app = core(request)
    back = _back(await request.form())
    result, part = await app.repo.remove_pending_job(job_id)
    if result == "running":
        task = app.pool.cancel_job(job_id)
        if task is None:
            return redirect(back, err="job_busy")
        await asyncio.wait({task}, timeout=15)
        result = "removed"
    if result != "removed":
        return redirect(back, err="job_not_queued")
    if part:
        await app.pipeline.discard_part({"id": job_id, "part_path": part})
    await app.queue.publish_counts()
    audit_web(request, "job_remove", f"job={job_id}")
    return redirect(back, ok="job_removed")


@router.post("/history/remove-queued")
async def remove_all_queued(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    """Remove every waiting file in the current (filtered) queue list.
    Files already downloading keep going."""
    app = core(request)
    back = _back(await request.form())
    count, parts = await app.repo.remove_pending_matching(_filters_of(request, back))
    if parts:
        await remove_stale_parts(app.cfg, parts)
    await app.queue.publish_counts()
    audit_web(request, "job_remove_all", f"removed={count} filter={urlsplit(back).query!r}")
    return redirect(back, ok="jobs_removed", n=str(count))


@router.post("/history/remove-failed/{job_id}")
async def remove_failed(request: Request, job_id: int, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    back = _back(await request.form())
    if not await app.repo.remove_failed_job(job_id):
        return redirect(back, err="job_not_failed")
    audit_web(request, "job_remove_failed", f"job={job_id}")
    return redirect(back, ok="job_removed")


@router.post("/history/remove-failed-all")
async def remove_all_failed(request: Request, _s: Session = Depends(require_csrf)) -> Response:
    app = core(request)
    back = _back(await request.form())
    count = await app.repo.remove_failed_matching(_filters_of(request, back))
    audit_web(request, "job_remove_failed_all", f"removed={count} filter={urlsplit(back).query!r}")
    return redirect(back, ok="jobs_removed", n=str(count))
