"""Copies of media the owner is already done with (D-070): files Arsip already holds, and photos
or videos that look like something discarded on another device."""

from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from pathlib import Path

from .layout import long_path

ARCHIVED = "sudah-di-arsip"
SIMILAR = "mirip-pernah-dibuang"
_CHUNK = 500

# Undecided source/review units; one already in the category stays with its unapplied decision
# (like Pernah dibuang), so a refresh or scan never wipes the owner's choice.
_ELIGIBLE = (
    "u.location in ('source', 'review') and f.missing = 0 and f.purged = 0"
    " and (not exists (select 1 from decisions d where d.unit_id = u.id)"
    "  or (u.primary_category = ? and not exists"
    "   (select 1 from decisions d where d.unit_id = u.id and d.applied = 1)))"
)


def eligible_units(conn: sqlite3.Connection, category: str) -> set[str]:
    return {r[0] for r in conn.execute(
        f"select u.id from units u join files f on f.id = u.primary_file_id where {_ELIGIBLE}",
        (category,))}


def archive_paths(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """sha256 -> paths of the files Arsip holds with that content."""
    out: dict[str, list[str]] = defaultdict(list)
    for sha, rel in conn.execute(
        "select f.sha256, f.rel_path from files f join units u on u.id = f.unit_id"
        " where u.location = 'archive' and f.sha256 is not null and f.missing = 0 and f.purged = 0"
        " order by f.rel_path"
    ):
        out[sha].append(rel)
    return dict(out)


def _present_hashes(conn: sqlite3.Connection, unit_ids: list[str]) -> dict[str, list[str | None]]:
    """unit id -> hashes of all its present files, our own date sidecars aside."""
    out: dict[str, list[str | None]] = defaultdict(list)
    for i in range(0, len(unit_ids), _CHUNK):
        part = unit_ids[i : i + _CHUNK]
        marks = ",".join("?" * len(part))
        for uid, sha in conn.execute(
            f"select unit_id, sha256 from files where unit_id in ({marks}) and missing = 0"
            " and purged = 0 and id not in (select file_id from xmp_writes)", part,
        ):
            out[uid].append(sha)
    return out


def archived_copies(conn: sqlite3.Connection) -> dict[str, str]:
    """unit_id -> path of its twin in Arsip. EVERY file of the unit must be in Arsip already: a
    copy that also brings a RAW, a Live Photo video or a sidecar stays in Duplikat."""
    held = archive_paths(conn)
    if not held:
        return {}
    rows = conn.execute(
        "select u.id, f.sha256 from units u join files f on f.id = u.primary_file_id"
        f" where {_ELIGIBLE} and f.hash_status = 'done' and f.sha256 is not null", (ARCHIVED,)
    ).fetchall()
    twin = {uid: held[sha][0] for uid, sha in rows if sha in held}
    hashes = _present_hashes(conn, list(twin))
    return {uid: rel for uid, rel in twin.items() if all(s in held for s in hashes[uid])}


def without_twin(conn: sqlite3.Connection, root: Path, unit_ids: list[str]) -> set[str]:
    """The units whose content is NOT (or no longer) on disk in Arsip. Terapkan leaves them alone."""
    held = archive_paths(conn)
    hashes = _present_hashes(conn, unit_ids)

    def on_disk(sha: str | None) -> bool:
        return any(os.path.lexists(long_path(Path(root) / rel)) for rel in held.get(sha, ()))

    return {uid for uid in unit_ids if not hashes[uid] or not all(map(on_disk, hashes[uid]))}


def similar_discards(conn: sqlite3.Connection) -> dict[str, tuple[str, str | None]]:
    """unit_id -> (discarded unit it looks like, that unit's device). The pairs come from the last
    grouping run; one whose discarded side left the trash since no longer counts."""
    ok = eligible_units(conn, SIMILAR)
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "select s.unit_id, s.match_unit_id, f.source_label from discard_matches s"
        " join units u on u.id = s.match_unit_id and u.location = 'trash'"
        " join files f on f.id = u.primary_file_id and f.purged = 0 and f.missing = 0"
        " join decisions d on d.unit_id = u.id and d.decision = 'discard' and d.applied = 1"
    ) if r[0] in ok}
