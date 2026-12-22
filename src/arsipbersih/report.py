"""Final report and the file-count verification invariant."""

from __future__ import annotations

import os
import random
import sqlite3
from collections.abc import Callable
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .dating.clock import device_warnings
from .dating.infer import event_proposals
from .dating.xmp import count_stale_own
from .hashing import MEDIA_KINDS_SQL, sha256_file
from .formats import IGNORED_NAMES, SKIP_DIRS, Kind, detect_kind
from .layout import ARCHIVE_DIR, REVIEW_DIR, SOURCE_DIR, STATE_DIR, TRASH_DIR, long_path
from .planner import _archived_month

# One list with the hash stage: `--check-hashes` reports "skipped 0" only if both agree (G5).
_MEDIA_KINDS = MEDIA_KINDS_SQL
_DUP = "('duplikat-persis','duplikat-versi')"


NO_LABEL = "(tanpa label)"


@dataclass
class DeviceRow:
    label: str
    files: int = 0
    source: int = 0
    review: int = 0
    archive: int = 0
    trash: int = 0
    dup_of_archive: int = 0  # source/review units that duplicate a unit kept in Arsip from another device
    rediscarded: int = 0  # units in the pernah-dibuang category


@dataclass
class Report:
    total_media: int
    by_location: dict[str, int]
    by_category: dict[str, int]
    bytes_in_trash: int
    bytes_saved_duplicates: int
    non_media_left: int
    undated: int
    cache_bytes: int
    clock_warnings: list[str] = field(default_factory=list)
    date_sources: dict[str, int] = field(default_factory=dict)  # effective source -> units
    date_proposals: int = 0  # events waiting for an owner date decision
    # (event folder, folder month, majority effective month) for archived event folders
    event_month_mismatch: list[tuple[str, str, str]] = field(default_factory=list)
    stale_xmp: int = 0  # archive units with an outdated own .xmp (camera date now, or no date)
    devices: list[DeviceRow] = field(default_factory=list)


@dataclass
class VerifyResult:
    ok: bool
    db_count: int
    disk_count: int
    missing: list[str]
    unexpected: list[str]


def _walk_files(root: Path, top: str, media: bool):
    """Yield rel paths under top whose kind is media (or not), with the inventory's skip rules."""
    stack = [(root / top, top)]
    while stack:
        cur_abs, cur_rel = stack.pop()
        try:
            it = os.scandir(long_path(cur_abs))
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_symlink():
                        continue
                    name = e.name.casefold()
                    if e.is_dir(follow_symlinks=False):
                        if name not in SKIP_DIRS:
                            stack.append((cur_abs / e.name, f"{cur_rel}/{e.name}"))
                    elif e.is_file(follow_symlinks=False):
                        if name in IGNORED_NAMES or name.endswith(".partial"):
                            continue
                        if (detect_kind(cur_abs / e.name) is not Kind.OTHER) == media:
                            yield f"{cur_rel}/{e.name}"
                except OSError:
                    continue


def _dir_bytes(path: Path) -> int:
    total = 0
    for dp, _dn, fn in os.walk(long_path(path)):
        for f in fn:
            try:
                total += os.stat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


def _event_month_mismatch(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """Archived event folders whose month differs from the most common effective month
    of their units (spec 11.4: reported as a rename hint, never moved)."""
    folders: dict[tuple[str, str], Counter] = {}
    for r in conn.execute(
        "select f.rel_path, d.taken_at from units u join unit_dates d on d.unit_id = u.id"
        " join files f on f.id = u.primary_file_id"
        " where u.location = 'archive' and u.event_key is not null and d.taken_at is not null"
    ):
        folder_month = _archived_month(r["rel_path"])
        if folder_month is None:
            continue
        folder = "/".join(r["rel_path"].replace("\\", "/").split("/")[:3])
        folders.setdefault((folder, folder_month), Counter())[r["taken_at"][:7]] += 1
    out = []
    for (folder, folder_month), months in sorted(folders.items()):
        # Most units first; on a tie the earliest month, like the planner's event month.
        majority = min(months, key=lambda m: (-months[m], m))
        if majority != folder_month:
            out.append((folder, folder_month, majority))
    return out


def device_rows(conn: sqlite3.Connection) -> list[DeviceRow]:
    """Per source device: media files by location, duplicates of Arsip, and re-discards."""
    rows: dict[str, DeviceRow] = {}

    def row(label: str | None) -> DeviceRow:
        key = label if label is not None else NO_LABEL
        return rows.setdefault(key, DeviceRow(key))

    for r in conn.execute(
        "select f.source_label lbl, u.location loc, count(*) n from files f"
        " left join units u on u.id = f.unit_id"
        f" where f.purged = 0 and f.missing = 0 and f.kind in {_MEDIA_KINDS} group by 1, 2"
    ):
        d = row(r["lbl"])
        d.files += r["n"]
        if r["loc"] in ("source", "review", "archive", "trash"):
            setattr(d, r["loc"], getattr(d, r["loc"]) + r["n"])
    for r in conn.execute(
        "select pf.source_label lbl, count(distinct u.id) n from group_members gm"
        " join groups g on g.id = gm.group_id"
        " join units u on u.id = gm.unit_id join files pf on pf.id = u.primary_file_id"
        " join units ku on ku.id = g.suggested_keep_unit_id join files kf on kf.id = ku.primary_file_id"
        f" where g.kind in {_DUP} and gm.unit_id != g.suggested_keep_unit_id"
        " and u.location in ('source', 'review') and ku.location = 'archive'"
        " and kf.source_label is not pf.source_label group by 1"
    ):
        row(r["lbl"]).dup_of_archive = r["n"]
    for r in conn.execute(
        "select pf.source_label lbl, count(*) n from units u join files pf on pf.id = u.primary_file_id"
        " where u.primary_category = 'sudah-di-arsip' group by 1"
    ):
        row(r["lbl"]).dup_of_archive += r["n"]
    for r in conn.execute(
        "select pf.source_label lbl, count(*) n from units u join files pf on pf.id = u.primary_file_id"
        " where u.primary_category = 'pernah-dibuang' group by 1"
    ):
        row(r["lbl"]).rediscarded = r["n"]
    return sorted(rows.values(), key=lambda d: d.label)


def build_report(conn: sqlite3.Connection, root: Path) -> Report:
    root = Path(root)
    total = conn.execute(
        f"select count(*) from files where purged=0 and missing=0 and kind in {_MEDIA_KINDS}"
    ).fetchone()[0]
    by_location = {r[0]: r[1] for r in conn.execute("select location, count(*) from units group by location")}
    by_category = {
        r[0]: r[1]
        for r in conn.execute(
            "select primary_category, count(*) from units where primary_category is not null"
            " group by primary_category"
        )
    }
    in_trash = conn.execute(
        "select coalesce(sum(f.size), 0) from files f join units u on u.id = f.unit_id"
        " where u.location = 'trash' and f.purged = 0"
    ).fetchone()[0]
    saved = conn.execute(
        "select coalesce(sum(f.size), 0) from files f join units u on u.id = f.unit_id"
        f" where u.primary_category in {_DUP} and u.location != 'archive' and f.purged = 0"
    ).fetchone()[0]
    date_sources: dict[str, int] = {}
    undated = 0
    rows = conn.execute(
        "select d.source, d.taken_at is null as undated, count(*) n"
        " from units u join unit_dates d on d.unit_id = u.id"
        " where u.location != 'trash' group by 1, 2"
    ).fetchall()
    for r in rows:
        if r["undated"]:
            undated += r["n"]
        else:
            key = r["source"] or "unknown"
            date_sources[key] = date_sources.get(key, 0) + r["n"]
    cache = root / STATE_DIR / "cache"
    return Report(
        total_media=total,
        by_location=by_location,
        by_category=by_category,
        bytes_in_trash=int(in_trash),
        bytes_saved_duplicates=int(saved),
        non_media_left=sum(1 for _ in _walk_files(root, SOURCE_DIR, media=False)),
        undated=undated,
        cache_bytes=_dir_bytes(cache) if cache.is_dir() else 0,
        clock_warnings=device_warnings(conn),
        date_sources=date_sources,
        date_proposals=len(event_proposals(conn)),
        event_month_mismatch=_event_month_mismatch(conn),
        stale_xmp=count_stale_own(conn),
        devices=device_rows(conn),
    )


def verify(conn: sqlite3.Connection, root: Path) -> VerifyResult:
    """Media files on disk must equal the unpurged DB rows (case-insensitive on rel_path).

    Rows a re-scan marked missing still count: they are files the archive lost.
    """
    root = Path(root)
    disk: dict[str, str] = {}
    for top in (SOURCE_DIR, ARCHIVE_DIR, REVIEW_DIR, TRASH_DIR):
        for rel in _walk_files(root, top, media=True):
            disk[rel.casefold()] = rel
    db = {
        r[0].casefold(): r[0]
        for r in conn.execute("select rel_path from files where purged=0 and kind != 'other'")
    }
    missing = sorted(db[k] for k in db.keys() - disk.keys())
    unexpected = sorted(disk[k] for k in disk.keys() - db.keys())
    return VerifyResult(
        ok=not missing and not unexpected,
        db_count=len(db),
        disk_count=len(disk),
        missing=missing,
        unexpected=unexpected,
    )


@dataclass
class HashCheck:
    checked: int
    changed: list[str]
    unreadable: list[str]
    skipped: int

    @property
    def ok(self) -> bool:
        return not self.changed and not self.unreadable


def check_hashes(
    conn: sqlite3.Connection,
    root: Path,
    sample: int | None,
    *,
    rng: random.Random | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> HashCheck:
    """Re-hash media files and compare with the stored sha256 (read-only).

    ArsipBersih's own .xmp sidecars are excluded: they are rewritten on purpose.
    `sample=None` checks every file; a number checks that many chosen at random.
    """
    root = Path(root)
    rows = conn.execute(
        "select id, rel_path, sha256, hash_status from files"
        f" where purged = 0 and missing = 0 and kind in {_MEDIA_KINDS}"
        " and id not in (select file_id from xmp_writes)"
    ).fetchall()
    ready = [r for r in rows if r["hash_status"] == "done" and r["sha256"] is not None]
    skipped = len(rows) - len(ready)
    if sample is not None:
        ready = (rng or random.Random()).sample(ready, min(sample, len(ready)))
    changed: list[str] = []
    unreadable: list[str] = []
    checked = 0
    total = len(ready)
    for i, r in enumerate(ready, 1):
        rel = r["rel_path"]
        digest = None
        try:
            try:
                digest = sha256_file(root / rel)
            except FileNotFoundError:
                # A concurrent move may have renamed the file: look the path up again once.
                now = conn.execute("select rel_path from files where id = ?", (r["id"],)).fetchone()
                if now is None or now["rel_path"] == rel:
                    raise
                rel = now["rel_path"]
                digest = sha256_file(root / rel)
        except OSError as e:
            unreadable.append(f"{rel}: {type(e).__name__}: {e}")
        if digest is not None:
            checked += 1
            if digest != r["sha256"]:
                changed.append(rel)
        if progress is not None:
            progress(i, total)
    return HashCheck(checked, changed, unreadable, skipped)
