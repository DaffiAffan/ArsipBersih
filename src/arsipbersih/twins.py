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


def _eligible_rows(conn: sqlite3.Connection, category: str, unit_ids: list[str] | None) -> list:
    sql = ("select u.id, f.sha256, f.hash_status from units u join files f on f.id = u.primary_file_id"
           f" where {_ELIGIBLE}")
    if unit_ids is None:
        return conn.execute(sql, (category,)).fetchall()
    rows: list = []
    for i in range(0, len(unit_ids), _CHUNK):
        part = unit_ids[i : i + _CHUNK]
        rows += conn.execute(f"{sql} and u.id in ({','.join('?' * len(part))})", (category, *part)).fetchall()
    return rows


def eligible_units(conn: sqlite3.Connection, category: str, unit_ids: list[str] | None = None) -> set[str]:
    return {r[0] for r in _eligible_rows(conn, category, unit_ids)}


def archive_units(conn: sqlite3.Connection) -> dict[str, dict[str, list[tuple]]]:
    """Arsip unit id -> {sha256: [(path, size, mtime_ns), ...]} of its present files."""
    out: dict[str, dict[str, list[tuple]]] = defaultdict(lambda: defaultdict(list))
    for uid, sha, rel, size, mtime in conn.execute(
        "select u.id, f.sha256, f.rel_path, f.size, f.mtime_ns from units u join files f on f.unit_id = u.id"
        " where u.location = 'archive' and f.sha256 is not null and f.missing = 0 and f.purged = 0"
        " order by f.rel_path"
    ):
        out[uid][sha].append((rel, size, mtime))
    return out


def _present_files(conn: sqlite3.Connection, unit_ids: list[str]) -> dict[str, list[tuple]]:
    """unit id -> (sha256, path, size, mtime_ns) of all its present files, our date sidecars aside."""
    out: dict[str, list[tuple]] = defaultdict(list)
    for i in range(0, len(unit_ids), _CHUNK):
        part = unit_ids[i : i + _CHUNK]
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"select unit_id, sha256, rel_path, size, mtime_ns from files where unit_id in ({marks})"
            " and missing = 0 and purged = 0 and id not in (select file_id from xmp_writes)", part,
        ):
            out[r[0]].append(tuple(r)[1:])
    return out


def _by_hash(held: dict[str, dict[str, list[tuple]]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for uid, files in held.items():
        for sha in files:
            out[sha].append(uid)
    return out


def archived_copies(conn: sqlite3.Connection, unit_ids: list[str] | None = None) -> dict[str, str]:
    """unit_id -> path of its twin in Arsip. ONE Arsip unit must hold every file of the copy: a copy
    that also brings a RAW, a Live Photo video or a sidecar that unit lacks stays in Duplikat."""
    rows = [(r[0], r[1]) for r in _eligible_rows(conn, ARCHIVED, unit_ids) if r[1] and r[2] == "done"]
    if not rows:
        return {}
    held = archive_units(conn)
    owners = _by_hash(held)
    rows = [(uid, sha) for uid, sha in rows if sha in owners]
    files = _present_files(conn, [uid for uid, _ in rows])
    out: dict[str, str] = {}
    for uid, sha in rows:
        want = {f[0] for f in files[uid]}
        twin = next((a for a in owners[sha] if want <= held[a].keys()), None)
        if twin is not None:
            out[uid] = held[twin][sha][0][0]
    return out


def _unchanged(root: Path, rel: str, size: int | None, mtime_ns: int | None) -> bool:
    """The file is on disk and still the one that was hashed (size and mtime, like inventory)."""
    try:
        st = os.lstat(long_path(Path(root) / rel))
    except (OSError, ValueError):
        return False
    return st.st_size == size and (mtime_ns is None or st.st_mtime_ns == mtime_ns)


def without_twin(conn: sqlite3.Connection, root: Path, unit_ids: list[str]) -> set[str]:
    """The units that are NOT (or no longer) exact copies of one Arsip unit on disk, because either
    side is gone or was changed since it was hashed. Terapkan leaves them alone."""
    if not unit_ids:
        return set()
    held = archive_units(conn)
    owners = _by_hash(held)
    files = _present_files(conn, unit_ids)

    def safe(uid: str) -> bool:
        mine = files[uid]
        if not mine or not all(sha and _unchanged(root, rel, size, mt) for sha, rel, size, mt in mine):
            return False
        return any(
            all(any(_unchanged(root, *f) for f in held[a].get(sha, ())) for sha, *_ in mine)
            for a in owners.get(mine[0][0], ())
        )

    return {uid for uid in unit_ids if not safe(uid)}


def similar_discards(conn: sqlite3.Connection, unit_ids: list[str] | None = None) -> dict[str, tuple[str, str | None]]:
    """unit_id -> (discarded unit it looks like, that unit's device). The pairs come from the last
    grouping run; one whose discarded side left the trash, or is kept elsewhere, no longer counts."""
    from .rediscard import discarded_hashes

    ok = eligible_units(conn, SIMILAR, unit_ids)
    if not ok:
        return {}
    gone = discarded_hashes(conn)
    return {r[0]: (r[1], r[2]) for r in conn.execute(
        "select s.unit_id, s.match_unit_id, f.source_label, f.sha256 from discard_matches s"
        " join units u on u.id = s.match_unit_id and u.location = 'trash'"
        " join files f on f.id = u.primary_file_id and f.purged = 0 and f.missing = 0"
        " join decisions d on d.unit_id = u.id and d.decision = 'discard' and d.applied = 1"
    ) if r[0] in ok and r[3] in gone}
