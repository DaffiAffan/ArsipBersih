"""Pernah dibuang (Fase 1.6, D-044): copies of media the owner already discarded."""

from __future__ import annotations

import sqlite3

from .config import Settings

CATEGORY = "pernah-dibuang"

_DISCARDED = (
    "select f.sha256, f.source_label from units u join files f on f.id = u.primary_file_id"
    " join decisions d on d.unit_id = u.id and d.decision = 'discard' and d.applied = 1"
    " where u.location = 'trash' and f.sha256 is not null"
)
# A hash the owner ever kept is never "discarded": e.g. duplicate review keeps one copy and
# discards the rest. "Ever": in Arsip now, a Keep (applied or not), or any move into Arsip in the
# journal, also one undone later (an undo must not turn a kept photo into Pernah dibuang).
_KEPT = (
    "select f.sha256 from units u join files f on f.id = u.primary_file_id where f.sha256 is not null"
    " and (u.location = 'archive' or exists"
    " (select 1 from decisions d where d.unit_id = u.id and d.decision = 'keep'))"
    " union select f.sha256 from moves m join files f on f.id = m.file_id"
    " where f.sha256 is not null and substr(m.dst_rel, 1, 5) = 'Arsip'"
    " and m.status in ('done', 'undone')"
    # Rapikan put it in Arsip and the owner discarded it there later: that Buang is the last word.
    " and not exists (select 1 from units t join decisions d on d.unit_id = t.id"
    "  where t.id = m.unit_id and t.location = 'trash' and d.decision = 'discard' and d.applied = 1)"
)


def discarded_hashes(conn: sqlite3.Connection) -> dict[str, str]:
    """sha256 -> source label of a discarded copy (purged files keep their hash)."""
    kept = {r[0] for r in conn.execute(_KEPT)}
    return {sha: label for sha, label in conn.execute(_DISCARDED) if sha not in kept}


def rediscarded_units(conn: sqlite3.Connection) -> dict[str, str]:
    """unit_id -> source label of the discarded copy, for undecided source/review units. A unit
    already in Pernah dibuang stays there with its unapplied decision (e.g. Shift+D), so the
    owner's choice is never wiped by a later refresh or scan."""
    hashes = discarded_hashes(conn)
    if not hashes:
        return {}
    rows = conn.execute(
        "select u.id, f.sha256 from units u join files f on f.id = u.primary_file_id"
        " where u.location in ('source', 'review') and f.hash_status = 'done' and f.sha256 is not null"
        " and f.missing = 0 and f.purged = 0"
        " and (not exists (select 1 from decisions d where d.unit_id = u.id)"
        # (a copy whose twin left Arsip arrives here with its pending decision)
        f"  or (u.primary_category in ('{CATEGORY}', 'sudah-di-arsip', 'mirip-pernah-dibuang') and not exists"
        "   (select 1 from decisions d where d.unit_id = u.id and d.applied = 1)))"
    ).fetchall()
    found = {uid: hashes[sha] for uid, sha in rows if sha in hashes}
    if not found:
        return {}
    # A RAW or Live Photo video that was never discarded keeps its unit out of here: this
    # category can be discarded in one go. (Sidecars do not count.)
    trashed = {r[0] for r in conn.execute(
        "select f.sha256 from files f join units u on u.id = f.unit_id"
        " where u.location = 'trash' and f.sha256 is not null")}
    extra = {r[0] for r in conn.execute(
        "select unit_id, sha256 from files where kind in ('photo', 'raw', 'video')"
        " and missing = 0 and purged = 0 and unit_id is not null"
    ) if r[0] in found and r[1] not in trashed}
    return {uid: label for uid, label in found.items() if uid not in extra}


def refresh(conn: sqlite3.Connection, settings: Settings) -> int:
    """After Terapkan or undo in serve: reclassify ungrouped source/review units whose status may
    have changed. Group members wait for the next scan (grouping leaves them out then)."""
    from .classify import reclassify_units
    from .twins import ARCHIVED, SIMILAR, archive_units

    hashes = {r[0] for r in conn.execute(_DISCARDED)} 
    hashes.update(sha for files in archive_units(conn).values() for sha in files)
    ids = [
        uid for uid, sha, cat in conn.execute(
            "select u.id, f.sha256, u.primary_category from units u join files f on f.id = u.primary_file_id"
            " where u.location in ('source', 'review')"
            " and u.id not in (select unit_id from group_members)"
        )
        if cat in (CATEGORY, ARCHIVED, SIMILAR) or (sha is not None and sha in hashes)
    ]
    if ids:
        reclassify_units(conn, settings, ids)
    return len(ids)
