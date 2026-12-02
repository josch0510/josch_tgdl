"""Download worker pool: concurrency adjustable at runtime, FloodWait
pausing, retry with exponential backoff, graceful shutdown."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from telethon.errors import (
    FileReferenceExpiredError, RPCError, ServerError, TimedOutError,
)

from ..core.paths import PathNotAllowed, TemplateError
from ..events import EventBus
from ..logging_setup import log_event
from ..settings import SettingsService
from ..storage.repo import Repository
from .download import SizeMismatch
from .flood import FLOOD_ERRORS, FloodGate
from .pipeline import MediaGone, Pipeline
from .ratelimit import RateLimiter, chain
from .queue import JobQueue

log = logging.getLogger("tgdl.worker")

MAX_RETRIES = 3          # retries after the first attempt
BACKOFF_BASE = 5.0       # seconds: 5, 10, 20
PROGRESS_INTERVAL = 0.5  # seconds between progress events per download
SPEED_WINDOW = 3.0       # seconds the displayed speed is averaged over

TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError, TimeoutError, asyncio.TimeoutError, TimedOutError, ServerError,
    FileReferenceExpiredError, SizeMismatch,
)
PERMANENT_ERRORS: tuple[type[BaseException], ...] = (MediaGone, PathNotAllowed, TemplateError)


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, PERMANENT_ERRORS):
        return False
    if isinstance(exc, TRANSIENT_ERRORS):
        return True
    # Telegram internal errors (-500, 500, 503...) are worth retrying.
    code = getattr(exc, "code", None)
    return isinstance(exc, RPCError) and isinstance(code, int) and (code >= 500 or code < 0)


def backoff_delay(attempt: int) -> float:
    """Delay before retry number ``attempt`` (1-based)."""
    return BACKOFF_BASE * (2 ** (attempt - 1))


@dataclass
class ActiveDownload:
    job_id: int
    worker_id: int
    chat_id: int
    chat_title: str
    message_id: int
    file_name: str
    total: int
    done: int = 0
    speed: float = 0.0  # bytes/s (smoothed)
    started: float = field(default_factory=time.time)
    state: str = "downloading"  # downloading / flood_wait
    _last_t: float = field(default_factory=time.monotonic, repr=False)
    _last_done: int = field(default=0, repr=False)
    _last_pub: float = field(default=0.0, repr=False)

    def public(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if not k.startswith("_")}


class MessageFetcher:
    """Fetches a fresh message (valid file_reference) for a job."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._dialogs_loaded = False

    async def get(self, chat_id: int, message_id: int) -> Any:
        try:
            return await self.client.get_messages(chat_id, ids=message_id)
        except ValueError:
            # Entity not in the session cache yet: load dialogs once and retry.
            if self._dialogs_loaded:
                raise
            self._dialogs_loaded = True
            await self.client.get_dialogs()
            return await self.client.get_messages(chat_id, ids=message_id)


class WorkerPool:
    def __init__(self, client: Any, repo: Repository, settings: SettingsService,
                 pipeline: Pipeline, queue: JobQueue, gate: FloodGate, bus: EventBus) -> None:
        self.client = client
        self.repo = repo
        self.settings = settings
        self.pipeline = pipeline
        self.queue = queue
        self.gate = gate
        self.bus = bus
        self.fetcher = MessageFetcher(client)
        self.active: dict[int, ActiveDownload] = {}
        self._job_tasks: dict[int, asyncio.Task[None]] = {}
        # total limit shared by all downloads; per-file limiters are made per job
        self.total_limiter = RateLimiter(lambda: settings.get("download_limit_total"))
        self._cancel_requests: set[int] = set()
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._retire: set[int] = set()
        self._next_id = 1
        self._stopping = False
        self.target = int(settings.get("concurrency"))
        settings.on_change(self._on_settings)

    # --------------------------------------------------------- lifecycle
    def start(self) -> None:
        self.resize(self.target)

    async def _on_settings(self, diff: dict[str, Any]) -> None:
        if "concurrency" in diff:
            self.resize(int(diff["concurrency"][1]))
            await self.queue.notify()

    def resize(self, n: int) -> None:
        """Grow immediately; shrink by retiring workers after their current
        file (downloads are never interrupted by a resize)."""
        self.target = n
        alive = [wid for wid in sorted(self._tasks) if wid not in self._retire]
        if len(alive) < n:
            for _ in range(n - len(alive)):
                wid = self._next_id
                self._next_id += 1
                self._tasks[wid] = asyncio.create_task(self._worker(wid), name=f"worker-{wid}")
        elif len(alive) > n:
            # Prefer retiring idle workers.
            busy = {a.worker_id for a in self.active.values()}
            victims = sorted(alive, key=lambda w: (w in busy, -w))[: len(alive) - n]
            self._retire.update(victims)
        log_event(log, logging.INFO, "pool_resize", f"concurrency={n}")
        self.bus.publish("pool", **self.status())

    async def stop(self) -> None:
        """Cancel all workers. Interrupted jobs return to the queue and their
        .part files are removed by the downloader."""
        self._stopping = True
        tasks = list(self._tasks.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def status(self) -> dict[str, Any]:
        return {
            "concurrency": self.target,
            "workers": len(self._tasks) - len(self._retire & set(self._tasks)),
            "active": [a.public() for a in self.active.values()],
            "flood": self.gate.status(),
        }

    def cancel_job(self, job_id: int) -> asyncio.Task[None] | None:
        """Stop a running download because the user removed it. Returns the
        task to await, or None if the job is not running here."""
        task = self._job_tasks.get(job_id)
        if task is None or task.done():
            return None
        self._cancel_requests.add(job_id)
        task.cancel()
        return task

    async def _finish_removal(self, job_id: int) -> None:
        try:
            latest = await self.repo.get_job(job_id)
            if latest is not None:
                await self.pipeline.discard_part(latest)   # removed: never resumed
            await self.repo.set_job_status(job_id, "cancelled", error="removed")
            log_event(log, logging.INFO, "download_removed", "removed by the user while downloading",
                      chat=(latest or {}).get("chat_id"), msg_id=(latest or {}).get("message_id"))
        finally:
            self._cancel_requests.discard(job_id)

    def _resume(self) -> bool:
        return bool(self.settings.get("resume_downloads"))

    # ------------------------------------------------------------ worker
    def _should_stop(self, wid: int) -> bool:
        return self._stopping or wid in self._retire

    async def _worker(self, wid: int) -> None:
        try:
            while not self._should_stop(wid):
                await self.gate.wait()
                job = await self.queue.next_job(lambda: self._should_stop(wid))
                if job is None:
                    break
                # Each job runs in its own task so that one download can be
                # cancelled (removed from the queue) without stopping the worker.
                child = asyncio.create_task(self._run(wid, job), name=f"job-{job['id']}")
                self._job_tasks[job["id"]] = child
                try:
                    await child
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():   # the worker itself is stopping
                        child.cancel()
                        await asyncio.gather(child, return_exceptions=True)
                        raise
                    # otherwise only this job was removed: continue with the next one
                except Exception as exc:  # noqa: BLE001 - a worker must never die
                    log_event(log, logging.ERROR, "worker_error", repr(exc),
                              chat=job.get("chat_id"), msg_id=job.get("message_id"),
                              reason=type(exc).__name__)
                    await asyncio.sleep(1)
                finally:
                    self._job_tasks.pop(job["id"], None)
        finally:
            self._tasks.pop(wid, None)
            self._retire.discard(wid)

    def _progress_cb(self, ad: ActiveDownload) -> Any:
        samples: collections.deque[tuple[float, int]] = collections.deque()

        def cb(done: int, total: int) -> None:
            now = time.monotonic()
            ad.done = done
            if total:
                ad.total = total
            # Speed = bytes over the last SPEED_WINDOW seconds. Throttled
            # downloads arrive in bursts (chunk, pause, chunk), so short
            # instantaneous samples would swing far above the real rate.
            if not samples:
                samples.append((ad._last_t, ad._last_done))
            samples.append((now, done))
            while len(samples) > 2 and now - samples[1][0] >= SPEED_WINDOW:
                samples.popleft()
            t0, d0 = samples[0]
            if now - t0 >= PROGRESS_INTERVAL:
                ad.speed = max(0.0, (done - d0) / (now - t0))
            if now - ad._last_pub >= PROGRESS_INTERVAL or done == ad.total:
                ad._last_pub = now
                self.bus.publish("progress", **ad.public())
        return cb

    async def _run(self, wid: int, job: dict[str, Any]) -> None:
        jid, chat_id, msg_id = job["id"], job["chat_id"], job["message_id"]
        ad = ActiveDownload(job_id=jid, worker_id=wid, chat_id=chat_id,
                            chat_title=job["chat_title"] or str(chat_id), message_id=msg_id,
                            file_name=job["file_name"] or "", total=job["file_size"] or 0)
        self.active[jid] = ad
        self.bus.publish("job_start", **ad.public())
        outcome = "failed"
        try:
            message = await self.fetcher.get(chat_id, msg_id)
            per_file = RateLimiter(lambda: self.settings.get("download_limit_per"))
            path = await self.pipeline.execute(self.client, job, message,
                                               progress=self._progress_cb(ad),
                                               throttle=chain(per_file, self.total_limiter))
            outcome = "done" if path else "skipped"
        except FLOOD_ERRORS as exc:
            outcome = "requeued"
            await self.repo.release_job(jid, keep_part=self._resume())
            self.gate.trigger(getattr(exc, "seconds", 60), chat=chat_id, msg_id=msg_id)
        except asyncio.CancelledError:
            if jid in self._cancel_requests:          # removed by the user
                outcome = "removed"
                await asyncio.shield(self._finish_removal(jid))
            else:                                     # shutdown: back to the queue
                outcome = "requeued"
                await asyncio.shield(self.repo.release_job(jid, keep_part=self._resume()))
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            reason = type(exc).__name__
            attempts = int(job["attempts"])
            if is_transient(exc) and attempts <= MAX_RETRIES:
                outcome = "retry"
                delay = backoff_delay(attempts)
                await self.repo.schedule_retry(
                    jid, datetime.now(timezone.utc) + timedelta(seconds=delay), reason)
                log_event(log, logging.WARNING, "download_retry",
                          f"attempt={attempts} retry_in={delay:.0f}s error={exc!r}",
                          chat=chat_id, msg_id=msg_id, reason=reason)
            else:
                # A failed job never resumes: drop its partial file.
                latest = await self.repo.get_job(jid)
                if latest is not None:
                    await self.pipeline.discard_part(latest)
                await self.repo.set_job_status(jid, "failed", error=reason)
                log_event(log, logging.ERROR, "download_failed", f"attempts={attempts} error={exc!r}",
                          chat=chat_id, msg_id=msg_id, reason=reason)
        finally:
            self.active.pop(jid, None)
            self.bus.publish("job_end", job_id=jid, outcome=outcome, chat_id=chat_id,
                             message_id=msg_id, file_name=ad.file_name)
            if not self._stopping:
                await self.queue.publish_counts()
