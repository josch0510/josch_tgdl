"""Download priority: per-chat level + job source -> queue order (lower first).

high live 0, high backfill 10, normal 100/110, low 200/210: every job of a
high-priority chat (backfill included) goes before normal ones, and within a
level live messages go before backfill.
"""

from __future__ import annotations

LEVELS: tuple[str, ...] = ("high", "normal", "low")
DEFAULT_LEVEL = "normal"
_BASE = {"high": 0, "normal": 100, "low": 200}
BACKFILL_OFFSET = 10


def level_of(value: object) -> str:
    return value if value in _BASE else DEFAULT_LEVEL  # type: ignore[return-value]


def job_priority(level: object, source: str) -> int:
    return _BASE[level_of(level)] + (BACKFILL_OFFSET if source == "backfill" else 0)


def priority_sql(chat_col: str = "jobs.chat_id", source_col: str = "jobs.source") -> str:
    """The same computation in SQL, from the chat's current monitor setting."""
    return (f"(CASE COALESCE((SELECT m.priority FROM monitors m WHERE m.chat_id = {chat_col}), "
            f"'{DEFAULT_LEVEL}') WHEN 'high' THEN {_BASE['high']} WHEN 'low' THEN {_BASE['low']} "
            f"ELSE {_BASE['normal']} END + CASE WHEN {source_col} = 'backfill' "
            f"THEN {BACKFILL_OFFSET} ELSE 0 END)")
