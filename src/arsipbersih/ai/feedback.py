"""What the owner's review teaches the AI (Fase 1.6): pins of touched units."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from ..config import load_settings
from .heads import GROUP_TO_CATEGORY, canonical_head_name

AI_CATEGORIES = frozenset(GROUP_TO_CATEGORY.values())


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def pin_units(conn: sqlite3.Connection, unit_ids: list[str], head: str | None = None) -> None:
    """Remember the head active when a unit is first touched. Joins the caller's transaction."""
    if not unit_ids:
        return
    head = head or canonical_head_name(load_settings(conn).ai_head)
    now = _now()
    # select from units: an unknown id (stale tab) is skipped, not a foreign-key error
    conn.executemany(
        "insert or ignore into ai_pins (unit_id, head, created_at) select id, ?, ? from units where id = ?",
        [(head, now, u) for u in dict.fromkeys(unit_ids)],
    )


def pinned_heads(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("select unit_id, head from ai_pins")}


def touched_units(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("select unit_id from ai_pins")}
