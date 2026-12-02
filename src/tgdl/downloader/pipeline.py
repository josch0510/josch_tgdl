"""Decide whether a message should be downloaded, and execute one job."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..core.categories import classify
from ..core.filters import ChatRules, filter_reason
from ..core.media import MediaInfo, extract_media
from ..core.priority import job_priority
from ..core.paths import PathContext, PathNotAllowed, render_path, resolve_allowed
from ..logging_setup import log_event
from ..settings import SettingsService
from ..storage.db import parse_iso
from ..storage.repo import DuplicateDownload, NewJob, Repository
from .download import ProgressCallback, SizeMismatch, download_to_file

log = logging.getLogger("tgdl.downloader")


class MediaGone(Exception):
    """The message or its media no longer exists."""


class Pipeline:
    def __init__(self, cfg: AppConfig, repo: Repository, settings: SettingsService) -> None:
        self.cfg = cfg
        self.repo = repo
        self.settings = settings

    async def consider(self, *, chat_id: int, chat_title: str, message: Any, source: str,
                       monitor: dict[str, Any] | None) -> tuple[int | None, str | None]:
        """Filter + dedup + enqueue. Returns (job_id, None) or (None, reason)."""
        info = extract_media(message)
        if info is None:
            return None, "no_media"
        rules = self.settings.rules_for(monitor)
        reason = filter_reason(info, rules, outgoing=bool(getattr(message, "out", False)))
        if reason:
            return None, reason
        date: datetime = getattr(message, "date", None) or datetime.now(timezone.utc)
        job_id, reason = await self.repo.enqueue(NewJob(
            chat_id=chat_id, chat_title=chat_title, message_id=message.id,
            grouped_id=getattr(message, "grouped_id", None), media_unique_id=info.unique_id,
            media_kind=info.kind, file_name=info.file_name, file_size=info.file_size,
            message_date=date, source=source,
            priority=job_priority((monitor or {}).get("priority"), source),
        ))
        level = logging.INFO if job_id else logging.DEBUG
        log_event(log, level, "enqueue" if job_id else "skip", f"file={info.file_name}",
                  chat=chat_id, msg_id=message.id, reason=reason)
        return job_id, reason

    def target_for(self, job: dict[str, Any], info: MediaInfo, rules: ChatRules) -> tuple[str, Path]:
        category = classify(info.kind, info.mime_type, info.file_name, self.settings.category_map)
        message_date = parse_iso(job["message_date"])
        ctx = PathContext(
            base_dir=rules.download_dir,
            chat_name=job["chat_title"] or str(job["chat_id"]),
            chat_id=job["chat_id"],
            category=category,
            msg_id=job["message_id"],
            filename=info.local_name(message_date, self.settings.tz),
            message_date=message_date,
            tz=self.settings.tz,
            grouped_id=job["grouped_id"],
            prefix_template=rules.prefix,
        )
        path = render_path(self.settings.get("path_template"), ctx)
        # Final guard: the rendered file path must stay inside an allowed root.
        return category, resolve_allowed(path, self.cfg.allowed_base_dirs)

    def existing_part(self, job: dict[str, Any]) -> Path | None:
        """The job's recorded .part file, if it is a real .part inside the
        temp directory or an allowed root (the DB value is never trusted
        blindly)."""
        raw = job.get("part_path")
        if not raw or not str(raw).endswith(".part"):
            return None
        try:
            p = resolve_allowed(raw, self.cfg.part_roots)
        except PathNotAllowed:
            return None
        return p if p.is_file() else None

    async def discard_part(self, job: dict[str, Any]) -> None:
        part = self.existing_part(job)
        if part is not None:
            part.unlink(missing_ok=True)
        if job.get("part_path"):
            await self.repo.set_part_path(job["id"], None)

    async def execute(self, client: Any, job: dict[str, Any], message: Any, *,
                      progress: ProgressCallback | None = None,
                      throttle: Any = None) -> Path | None:
        """Download one job that the caller already marked ``running``.

        ``message`` must be freshly fetched (valid file_reference). Returns the
        saved path, or None if skipped."""
        info = extract_media(message) if message is not None else None
        if info is None:
            raise MediaGone()
        dup = await self.repo.find_duplicate(job["chat_id"], job["message_id"], info.unique_id,
                                             include_queue=False)
        if dup:
            await self.discard_part(job)
            await self.repo.set_job_status(job["id"], "skipped", error=dup)
            log_event(log, logging.INFO, "skip", chat=job["chat_id"], msg_id=job["message_id"], reason=dup)
            return None

        rules = self.settings.rules_for(await self.repo.get_monitor(job["chat_id"]))
        category, target = self.target_for(job, info, rules)
        expected = info.file_size if info.kind != "photo" else None

        resume_enabled = bool(self.settings.get("resume_downloads"))
        resume_from = self.existing_part(job)
        if resume_from is not None and not (
                resume_enabled and expected and getattr(message, "document", None) is not None
                and info.unique_id == job["media_unique_id"]):
            # resume off, photo, unknown size, or the message now has other media
            await self.discard_part(job)
            resume_from = None

        log_event(log, logging.INFO, "download_start", f"file={info.file_name} size={info.file_size}",
                  chat=job["chat_id"], msg_id=job["message_id"])

        async def remember_part(part: Path) -> None:
            await self.repo.set_part_path(job["id"], str(part))

        def keep_part(exc: BaseException) -> bool:
            # Keep progress for interruptions; a size mismatch means the data is bad.
            return bool(self.settings.get("resume_downloads")) and not isinstance(exc, SizeMismatch)

        def on_resume(offset: int) -> None:
            log_event(log, logging.INFO, "download_resume", f"offset={offset} size={expected}",
                      chat=job["chat_id"], msg_id=job["message_id"])

        # unfinished data lives in the temp directory, never next to the downloads
        part = self.cfg.temp_dir / f"job-{job['id']}.part"
        final, size = await download_to_file(client, message, target, expected_size=expected, part=part,
                                             progress=progress, on_part=remember_part,
                                             resume_from=resume_from, keep_part=keep_part,
                                             on_resume=on_resume, throttle=throttle)
        try:
            await self.repo.record_download(job, category=category, file_name=final.name,
                                            file_size=size, saved_path=str(final))
        except DuplicateDownload:
            final.unlink(missing_ok=True)
            await self.repo.set_job_status(job["id"], "skipped", error="duplicate_race")
            log_event(log, logging.INFO, "skip", chat=job["chat_id"], msg_id=job["message_id"],
                      reason="duplicate_race")
            return None
        log_event(log, logging.INFO, "download_done", f"size={size} path={final}",
                  chat=job["chat_id"], msg_id=job["message_id"])
        return final
