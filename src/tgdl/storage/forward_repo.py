"""Data access for forwarding rules and forward history."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .db import Database, iso, parse_iso
from .repo import _like

FORWARD_MODES: tuple[str, ...] = ("forward", "hide_sender")


@dataclass
class RuleData:
    name: str
    sources: list[dict[str, Any]]           # [{chat_id, title, chat_type}]
    target_chat_id: int
    target_title: str
    target_type: str
    keywords: list[str] = field(default_factory=list)
    keyword_mode: str = "any"
    require_link: bool = False
    link_domains: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    mode: str = "forward"
    enabled: bool = True


def _rule(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["enabled"] = bool(d["enabled"])
    d["require_link"] = bool(d["require_link"])
    for k in ("sources", "keywords", "link_domains", "categories"):
        d[k] = json.loads(d[k] or "[]")
    return d


def _forward(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["message_ids"] = json.loads(d["message_ids"])
    d["output_ids"] = json.loads(d["output_ids"]) if d["output_ids"] else []
    return d


class ForwardRepository:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---------------------------------------------------------------- rules
    async def list_rules(self) -> list[dict[str, Any]]:
        rows = await self.db.fetchall("SELECT * FROM forward_rules ORDER BY name COLLATE NOCASE, id")
        return [r for r in map(_rule, rows) if r is not None]

    async def get_rule(self, rule_id: int) -> dict[str, Any] | None:
        return _rule(await self.db.fetchone("SELECT * FROM forward_rules WHERE id = ?", (rule_id,)))

    def _values(self, r: RuleData) -> tuple[Any, ...]:
        return (r.name, 1 if r.enabled else 0, json.dumps(r.sources, ensure_ascii=False),
                json.dumps(r.keywords, ensure_ascii=False), r.keyword_mode, 1 if r.require_link else 0,
                json.dumps(r.link_domains), r.target_chat_id, r.target_title, r.target_type, r.mode,
                json.dumps(r.categories))

    async def create_rule(self, r: RuleData) -> int:
        now = iso()
        return await self.db.execute(
            "INSERT INTO forward_rules(name, enabled, sources, keywords, keyword_mode, require_link, "
            "link_domains, target_chat_id, target_title, target_type, mode, categories, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (*self._values(r), now, now))

    async def update_rule(self, rule_id: int, r: RuleData) -> None:
        await self.db.execute(
            "UPDATE forward_rules SET name=?, enabled=?, sources=?, keywords=?, keyword_mode=?, "
            "require_link=?, link_domains=?, target_chat_id=?, target_title=?, target_type=?, mode=?, "
            "categories=?, updated_at=? WHERE id=?", (*self._values(r), iso(), rule_id))

    async def set_rule_enabled(self, rule_id: int, enabled: bool) -> None:
        await self.db.execute("UPDATE forward_rules SET enabled=?, updated_at=? WHERE id=?",
                              (1 if enabled else 0, iso(), rule_id))

    async def delete_rule(self, rule_id: int) -> None:
        # history rows keep the rule name; pending forwards of the rule are dropped
        async with self.db.transaction() as conn:
            await conn.execute("DELETE FROM forwards WHERE rule_id = ? AND status = 'pending'", (rule_id,))
            await conn.execute("UPDATE forwards SET rule_id = NULL WHERE rule_id = ?", (rule_id,))
            await conn.execute("DELETE FROM forward_rules WHERE id = ?", (rule_id,))

    # -------------------------------------------------------------- queue
    async def enqueue(self, rule: dict[str, Any], source_chat_id: int, source_title: str,
                      message_ids: list[int], preview: str) -> int | None:
        """Queue a forward unless one of the messages was already forwarded
        (or queued) to the same target. Returns the forward id or None."""
        ids = sorted(set(message_ids))
        now = iso()
        async with self.db.transaction() as conn:
            marks = ",".join("?" * len(ids))
            taken = await conn.execute_fetchall(
                f"SELECT 1 FROM forward_keys WHERE source_chat_id = ? AND target_chat_id = ? "
                f"AND message_id IN ({marks}) LIMIT 1", (source_chat_id, rule["target_chat_id"], *ids))
            if taken:
                return None
            cur = await conn.execute(
                "INSERT INTO forwards(rule_id, rule_name, source_chat_id, source_title, message_ids, "
                "target_chat_id, target_title, mode, preview, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?, 'pending', ?, ?)",
                (rule["id"], rule["name"], source_chat_id, source_title, json.dumps(ids),
                 rule["target_chat_id"], rule["target_title"], rule["mode"], preview[:300], now, now))
            fid = cur.lastrowid
            await conn.executemany(
                "INSERT INTO forward_keys(source_chat_id, message_id, target_chat_id, forward_id) "
                "VALUES (?,?,?,?)", [(source_chat_id, m, rule["target_chat_id"], fid) for m in ids])
        return fid

    async def claim(self) -> dict[str, Any] | None:
        now = iso()
        row = await self.db.execute_returning(
            "UPDATE forwards SET status = 'running', attempts = attempts + 1, updated_at = ? "
            "WHERE id = (SELECT id FROM forwards WHERE status = 'pending' "
            "AND (not_before IS NULL OR not_before <= ?) ORDER BY id LIMIT 1) RETURNING *", (now, now))
        return _forward(row) if row else None

    async def next_retry_time(self) -> datetime | None:
        row = await self.db.fetchone(
            "SELECT MIN(not_before) AS t FROM forwards WHERE status = 'pending' AND not_before > ?", (iso(),))
        return parse_iso(row["t"]) if row and row["t"] else None

    async def mark_done(self, forward_id: int, target_chat_id: int, output_ids: list[int]) -> None:
        async with self.db.transaction() as conn:
            await conn.execute(
                "UPDATE forwards SET status='done', error=NULL, output_ids=?, updated_at=? WHERE id=?",
                (json.dumps(output_ids), iso(), forward_id))
            await conn.executemany(
                "INSERT OR IGNORE INTO forward_outputs(chat_id, message_id) VALUES (?, ?)",
                [(target_chat_id, m) for m in output_ids])

    async def mark_failed(self, forward_id: int, error: str) -> None:
        await self.db.execute("UPDATE forwards SET status='failed', error=?, updated_at=? WHERE id=?",
                              (error, iso(), forward_id))

    async def retry_later(self, forward_id: int, not_before: datetime, error: str) -> None:
        await self.db.execute(
            "UPDATE forwards SET status='pending', not_before=?, error=?, updated_at=? WHERE id=?",
            (iso(not_before), error, iso(), forward_id))

    async def release(self, forward_id: int) -> None:
        """Back to the queue without counting the attempt (pause, shutdown)."""
        await self.db.execute(
            "UPDATE forwards SET status='pending', attempts=MAX(attempts-1, 0), updated_at=? "
            "WHERE id=? AND status='running'", (iso(), forward_id))

    async def reset_running(self) -> None:
        await self.db.execute(
            "UPDATE forwards SET status='pending', attempts=MAX(attempts-1, 0) WHERE status='running'")

    async def retry_failed(self, forward_id: int) -> bool:
        row = await self.db.execute_returning(
            "UPDATE forwards SET status='pending', attempts=0, not_before=NULL, error=NULL, updated_at=? "
            "WHERE id=? AND status='failed' RETURNING id", (iso(), forward_id))
        return row is not None

    async def is_output(self, chat_id: int, message_id: int) -> bool:
        return await self.db.fetchone(
            "SELECT 1 FROM forward_outputs WHERE chat_id=? AND message_id=?", (chat_id, message_id)) is not None

    async def done_since(self, since: datetime) -> list[datetime]:
        rows = await self.db.fetchall(
            "SELECT updated_at FROM forwards WHERE status='done' AND updated_at >= ? ORDER BY updated_at",
            (iso(since),))
        return [parse_iso(r[0]) for r in rows]

    async def counts(self) -> dict[str, int]:
        rows = await self.db.fetchall("SELECT status, COUNT(*) AS n FROM forwards GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    async def search(self, *, status: str = "", rule_id: int | None = None, query: str = "",
                     limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if rule_id is not None:
            clauses.append("rule_id = ?")
            params.append(rule_id)
        if query:
            clauses.append("(preview LIKE ? ESCAPE '\\' OR source_title LIKE ? ESCAPE '\\' "
                           "OR target_title LIKE ? ESCAPE '\\')")
            params += [_like(query)] * 3
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = await self.db.fetchone(f"SELECT COUNT(*) AS n FROM forwards{where}", tuple(params))
        rows = await self.db.fetchall(
            f"SELECT * FROM forwards{where} ORDER BY id DESC LIMIT ? OFFSET ?", (*params, limit, offset))
        return [_forward(r) for r in rows], (total["n"] if total else 0)


def hour_ago() -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=1)
