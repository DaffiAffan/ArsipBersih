"""What the owner's review teaches the AI (Fase 1.6): pins, confirmations, backfill."""

from __future__ import annotations

import sqlite3
from datetime import datetime

from ..config import load_settings
from ..db import new_id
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


def unit_label(conn: sqlite3.Connection, unit_id: str, active_head: str | None = None):
    """(grp, sub, prob) the unit was classified by: its pinned head's label, else the active head's."""
    active = canonical_head_name(active_head or load_settings(conn).ai_head)
    row = conn.execute(
        "select l.grp, l.sub, l.prob from ai_labels l join ai_pins p on p.unit_id = l.unit_id"
        " and p.head = l.head where l.unit_id = ?", (unit_id,)
    ).fetchone() or conn.execute(
        "select grp, sub, prob from ai_labels where unit_id = ? and head = ?", (unit_id, active)
    ).fetchone()
    return (row[0], row[1], row[2]) if row else None


def confirm_decision(conn: sqlite3.Connection, unit_id: str) -> str | None:
    """A single Keep/Delete in an AI category confirms the group that put the unit there (D-043).

    Joins the caller's transaction. One konfirmasi row per unit; an owner correction wins.
    """
    row = conn.execute("select primary_category from units where id=?", (unit_id,)).fetchone()
    cat = row[0] if row else None
    if cat not in AI_CATEGORIES or conn.execute(
        "select 1 from ai_feedback where unit_id=? and source='koreksi'", (unit_id,)
    ).fetchone():
        return None
    label = unit_label(conn, unit_id)
    if label is None or GROUP_TO_CATEGORY.get(label[0]) != cat:
        return None
    conn.execute("delete from ai_feedback where unit_id=? and source='konfirmasi'", (unit_id,))
    conn.execute(
        "insert into ai_feedback (id, unit_id, grp, source, created_at) values (?, ?, ?, 'konfirmasi', ?)",
        (new_id(), unit_id, label[0], _now()),
    )
    return label[0]


def withdraw(conn: sqlite3.Connection, unit_ids: list[str]) -> int:
    """Drop the confirmations of units whose decision was cleared before Terapkan."""
    n = 0
    for u in dict.fromkeys(unit_ids):
        n += conn.execute(
            "delete from ai_feedback where unit_id=? and source='konfirmasi' and not exists"
            " (select 1 from decisions d where d.unit_id=? and d.applied=1)", (u, u)
        ).rowcount
    return n


BACKFILL_KEY = "fase16_backfill_done"


def backfill(conn: sqlite3.Connection) -> None:
    """Once per collection: pin units touched before Fase 1.6, collapse duplicate confirmations,
    and turn earlier single decisions in AI categories into confirmations. A discard sharing its
    exact decided_at with another discard in the same category came from a bulk Delete (D-046)."""
    if conn.execute("select 1 from settings where key=?", (BACKFILL_KEY,)).fetchone():
        return
    with conn:
        touched = [r[0] for r in conn.execute(
            "select id from units where seen=1 union select unit_id from decisions"
            " union select unit_id from ai_feedback")]
        pin_units(conn, touched)
        conn.execute(
            "delete from ai_feedback where source='konfirmasi' and rowid not in"
            " (select max(rowid) from ai_feedback where source='konfirmasi' group by unit_id)")
        cats = sorted(AI_CATEGORIES)
        marks = ",".join("?" * len(cats))
        rows = conn.execute(
            "with bulk as (select d.decided_at, u.primary_category from decisions d"
            " join units u on u.id=d.unit_id where d.decision='discard'"
            " group by d.decided_at, u.primary_category having count(*) > 1)"
            " select d.unit_id from decisions d join units u on u.id=d.unit_id"
            f" where u.primary_category in ({marks}) and not (d.decision='discard' and exists"
            " (select 1 from bulk b where b.decided_at=d.decided_at"
            " and b.primary_category=u.primary_category))", cats
        ).fetchall()
        for (uid,) in rows:
            confirm_decision(conn, uid)
        conn.execute("insert into settings(key, value) values(?, 'true')", (BACKFILL_KEY,))
