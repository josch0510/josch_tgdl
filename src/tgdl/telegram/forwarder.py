"""Forwarding rules: watch new messages for keywords / links and forward
matches to another chat, gently (this is a user account, not a bot)."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from telethon import events
from telethon.errors import (
    ChatAdminRequiredError, ChatForwardsRestrictedError, ChatSendMediaForbiddenError,
    ChatWriteForbiddenError, MessageIdInvalidError, PeerFloodError, SlowModeWaitError,
    UserBannedInChannelError,
)

from ..core.categories import classify
from ..core.matching import MatchRule, extract_links, matches
from ..core.media import extract_media
from ..downloader.flood import FLOOD_ERRORS, FloodGate
from ..downloader.worker import MAX_RETRIES, backoff_delay, is_transient
from ..events import EventBus
from ..logging_setup import audit, log_event
from ..settings import SettingsService
from ..storage.forward_repo import ForwardRepository, hour_ago

log = logging.getLogger("tgdl.forward")

ALBUM_DELAY = 3.0          # wait for all album items to arrive
ALBUM_WINDOW = 10
IDLE_POLL = 5.0

# Errors that will not go away by retrying -> failed, with a stable code.
PERMANENT_ERRORS: dict[type[BaseException], str] = {
    ChatForwardsRestrictedError: "forwards_restricted",
    ChatWriteForbiddenError: "write_forbidden",
    ChatAdminRequiredError: "admin_required",
    UserBannedInChannelError: "banned_in_target",
    ChatSendMediaForbiddenError: "media_forbidden",
    MessageIdInvalidError: "message_deleted",
}


def rule_matcher(rule: dict[str, Any]) -> MatchRule:
    return MatchRule(keywords=tuple(rule["keywords"]), keyword_mode=rule["keyword_mode"],
                     require_link=rule["require_link"], link_domains=tuple(rule["link_domains"]),
                     categories=tuple(rule.get("categories") or ()))


class ForwardManager:
    def __init__(self, client: Any, repo: ForwardRepository, settings: SettingsService,
                 gate: FloodGate, bus: EventBus) -> None:
        self.client = client
        self.repo = repo
        self.settings = settings
        self.gate = gate
        self.bus = bus
        self.rules: list[dict[str, Any]] = []
        self.by_source: dict[int, list[dict[str, Any]]] = {}
        self._album_tasks: dict[tuple[int, int, int], asyncio.Task[None]] = {}
        self._recent_outputs: collections.deque[tuple[int, int]] = collections.deque(maxlen=500)
        self._wakeup = asyncio.Event()
        self._sender: asyncio.Task[None] | None = None
        self._attached = False
        self._last_sent = 0.0          # monotonic time of the last forward request
        self.sending: dict[str, Any] | None = None
        # target chat -> deadline: our own outgoing messages there are outputs.
        # Telegram may deliver the NewMessage update for a forward before
        # forward_messages() returns, i.e. before the output ids are known.
        self._sending_to: dict[int, float] = {}

    # ------------------------------------------------------------ rules
    async def load(self) -> None:
        self.rules = await self.repo.list_rules()
        index: dict[int, list[dict[str, Any]]] = {}
        for r in self.rules:
            if r["enabled"]:
                for src in r["sources"]:
                    index.setdefault(int(src["chat_id"]), []).append(r)
        self.by_source = index
        self.bus.publish("forward", rules=len(self.rules))

    @property
    def paused(self) -> str:
        return str(self.settings.get("forward_paused") or "")

    async def pause(self, reason: str) -> None:
        if self.paused != reason:
            await self.settings.update({"forward_paused": reason})
        self.bus.publish("forward", paused=reason)

    def wake(self) -> None:
        self._wakeup.set()

    async def resume(self) -> None:
        await self.settings.update({"forward_paused": ""})
        self._wakeup.set()
        self.bus.publish("forward", paused="")

    # ---------------------------------------------------------- lifecycle
    def attach(self) -> None:
        if not self._attached:
            self.client.add_event_handler(self._on_new_message, events.NewMessage())
            self._attached = True

    def start(self) -> None:
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._sender_loop(), name="forward-sender")

    async def stop(self) -> None:
        if self._attached:
            self.client.remove_event_handler(self._on_new_message)
            self._attached = False
        tasks = [*self._album_tasks.values(), *([self._sender] if self._sender else [])]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._album_tasks.clear()
        self._sender = None

    # ---------------------------------------------------------- matching
    async def _on_new_message(self, event: Any) -> None:
        try:
            await self.handle_message(event.chat_id, event.message)
        except Exception as exc:  # noqa: BLE001 - never break Telethon's update loop
            log_event(log, logging.ERROR, "forward_error", repr(exc), chat=event.chat_id,
                      msg_id=getattr(event.message, "id", None), reason=type(exc).__name__)

    async def _is_output(self, chat_id: int, msg_id: int) -> bool:
        return (chat_id, msg_id) in self._recent_outputs or await self.repo.is_output(chat_id, msg_id)

    async def handle_message(self, chat_id: int, message: Any) -> list[int]:
        """Queue forwards for every enabled rule the message matches.
        Returns the new forward ids (albums are queued after a short delay)."""
        rules = self.by_source.get(chat_id)
        if not rules:
            return []
        if getattr(message, "out", False) and self._sending_to.get(chat_id, 0) > time.monotonic():
            return []                      # the message we are forwarding right now
        if await self._is_output(chat_id, message.id):
            return []
        text = getattr(message, "message", None) or ""
        links = extract_links(text, getattr(message, "entities", None))
        category = self._category(message) if any(r.get("categories") for r in rules) else None
        queued: list[int] = []
        for rule in rules:
            if not matches(rule_matcher(rule), text, links, category):
                continue
            grouped_id = getattr(message, "grouped_id", None)
            if grouped_id:
                key = (chat_id, grouped_id, rule["id"])
                if key not in self._album_tasks:
                    self._album_tasks[key] = asyncio.create_task(
                        self._forward_album(chat_id, grouped_id, rule, message.id, text))
                continue
            fid = await self._enqueue(rule, chat_id, [message.id], text)
            if fid:
                queued.append(fid)
        return queued

    def _category(self, message: Any) -> str | None:
        """File category of the message's media, with the same mapping as
        downloads (Settings > category mapping); None without a file."""
        info = extract_media(message) if getattr(message, "media", None) is not None else None
        if info is None:
            return None
        return classify(info.kind, info.mime_type, info.file_name, self.settings.category_map)

    def _source_title(self, rule: dict[str, Any], chat_id: int) -> str:
        return next((s["title"] for s in rule["sources"] if int(s["chat_id"]) == chat_id), str(chat_id))

    async def _enqueue(self, rule: dict[str, Any], chat_id: int, ids: list[int], text: str) -> int | None:
        fid = await self.repo.enqueue(rule, chat_id, self._source_title(rule, chat_id), ids,
                                      text.strip() or "[media]")
        if fid:
            log_event(log, logging.INFO, "forward_enqueue",
                      f"rule={rule['id']} target={rule['target_chat_id']} messages={len(ids)}",
                      chat=chat_id, msg_id=ids[0])
            self._wakeup.set()
            self.bus.publish("forward", queued=fid)
        return fid

    async def _forward_album(self, chat_id: int, grouped_id: int, rule: dict[str, Any],
                             anchor_id: int, text: str) -> None:
        try:
            await asyncio.sleep(ALBUM_DELAY)
            ids_to_check = list(range(max(1, anchor_id - ALBUM_WINDOW), anchor_id + ALBUM_WINDOW + 1))
            msgs = await self.client.get_messages(chat_id, ids=ids_to_check)
            ids = sorted(m.id for m in msgs if m is not None and getattr(m, "grouped_id", None) == grouped_id)
            await self._enqueue(rule, chat_id, ids or [anchor_id], text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log_event(log, logging.WARNING, "forward_album_failed", repr(exc), chat=chat_id,
                      reason=type(exc).__name__)
        finally:
            self._album_tasks.pop((chat_id, grouped_id, rule["id"]), None)

    # ------------------------------------------------------------ sending
    async def _sleep_or_wakeup(self, seconds: float) -> None:
        self._wakeup.clear()
        try:
            await asyncio.wait_for(self._wakeup.wait(), timeout=max(0.05, seconds))
        except TimeoutError:
            pass

    async def _rate_wait(self) -> float:
        """Seconds to wait before the next forward (0 = go)."""
        interval = float(self.settings.get("forward_min_interval"))
        wait = self._last_sent + interval - time.monotonic()
        if wait > 0:
            return wait
        recent = await self.repo.done_since(hour_ago())
        limit = int(self.settings.get("forward_hourly_limit"))
        if len(recent) >= limit:
            oldest = recent[len(recent) - limit]
            return max(1.0, (oldest + timedelta(hours=1) - datetime.now(timezone.utc)).total_seconds())
        return 0.0

    async def _sender_loop(self) -> None:
        while True:
            if self.paused:
                await self._sleep_or_wakeup(IDLE_POLL)
                continue
            await self.gate.wait()
            wait = await self._rate_wait()
            if wait > 0:
                await self._sleep_or_wakeup(min(wait, 60))
                continue
            item = await self.repo.claim()
            if item is None:
                nxt = await self.repo.next_retry_time()
                delay = IDLE_POLL if nxt is None else (nxt - datetime.now(timezone.utc)).total_seconds()
                await self._sleep_or_wakeup(min(IDLE_POLL, delay))
                continue
            await self.send(item)

    async def send(self, item: dict[str, Any]) -> str:
        """Forward one queued item. Returns the outcome."""
        fid = item["id"]
        self.sending = item
        self._last_sent = time.monotonic()
        self._sending_to[item["target_chat_id"]] = time.monotonic() + 30
        try:
            result = await self.client.forward_messages(
                item["target_chat_id"], item["message_ids"], from_peer=item["source_chat_id"],
                drop_author=True if item["mode"] == "hide_sender" else None)
            msgs = result if isinstance(result, list) else [result]
            outputs = [m.id for m in msgs if m is not None]
            if not outputs:
                await self.repo.mark_failed(fid, "message_deleted")
                return self._log_end(item, "failed", "message_deleted")
            for m in outputs:
                self._recent_outputs.append((item["target_chat_id"], m))
            await self.repo.mark_done(fid, item["target_chat_id"], outputs)
            return self._log_end(item, "done")
        except asyncio.CancelledError:
            await asyncio.shield(self.repo.release(fid))
            raise
        except SlowModeWaitError as exc:          # only this target is slowed down
            await self.repo.retry_later(fid, datetime.now(timezone.utc) + timedelta(seconds=exc.seconds + 1),
                                        "slow_mode")
            return self._log_end(item, "retry", "slow_mode")
        except FLOOD_ERRORS as exc:
            await self.repo.release(fid)
            self.gate.trigger(getattr(exc, "seconds", 60), chat=item["target_chat_id"])
            return self._log_end(item, "retry", "flood_wait")
        except PeerFloodError:
            # Telegram considers this account a spammer: stop everything until
            # the admin resumes it from the web UI.
            await self.repo.release(fid)
            await self.pause("peer_flood")
            audit("forward_paused", "PeerFloodError from Telegram: all forwarding paused",
                  user="system", level=logging.WARNING)
            return self._log_end(item, "paused", "peer_flood")
        except tuple(PERMANENT_ERRORS) as exc:
            code = next(c for t, c in PERMANENT_ERRORS.items() if isinstance(exc, t))
            await self.repo.mark_failed(fid, code)
            return self._log_end(item, "failed", code)
        except Exception as exc:  # noqa: BLE001
            reason = type(exc).__name__
            if is_transient(exc) and item["attempts"] <= MAX_RETRIES:
                delay = backoff_delay(item["attempts"])
                await self.repo.retry_later(fid, datetime.now(timezone.utc) + timedelta(seconds=delay), reason)
                return self._log_end(item, "retry", reason)
            await self.repo.mark_failed(fid, reason)
            return self._log_end(item, "failed", reason)
        finally:
            self.sending = None

    def _log_end(self, item: dict[str, Any], outcome: str, reason: str | None = None) -> str:
        level = logging.INFO if outcome == "done" else logging.WARNING
        log_event(log, level, f"forward_{outcome}",
                  f"forward={item['id']} target={item['target_chat_id']} messages={len(item['message_ids'])}",
                  chat=item["source_chat_id"], msg_id=item["message_ids"][0], reason=reason)
        self.bus.publish("forward", id=item["id"], outcome=outcome)
        return outcome
