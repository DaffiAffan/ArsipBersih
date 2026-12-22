"""Exact, version and burst duplicate groups with keeper suggestions (spec 8.1)."""

from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

from .config import Settings
from .dates import filename_has_time
from .formats import Kind
from .db import new_id
from .pairing import gopro_clip_id
from .pathrules import has_camera_name, is_chat, is_download, segments_of
from .videoframes import load_video_frames
from .videomatch import EDGE_S, candidate_pairs, pair_relation
from .visual import _load_rgb, hamming, phash_int

BLOCK = 4096
ASPECT_TOLERANCE = 0.02
DETAIL_PX = 768
DETAIL_BLOCK = 32
DETAIL_CACHE = 128  # decoded images kept at once (<= ~1 MB each)
# Names the comparison stored in detail_checks: bump the version when _measure() or
# visual._load_rgb() changes, or old distances would be reused silently.
DETAIL_METHOD = f"zblock-v1-{DETAIL_PX}-{DETAIL_BLOCK}"
DETAIL_FLUSH = 200  # new distances kept in memory before they are committed
HIT_CANDIDATES = 8  # closest discards tried per photo: screenshots of one app have dozens
PROGRESS_EVERY = 100  # pHash-close pairs between progress reports

_PIXEL_BURST_ID = re.compile(r"_BURST(\d{8,})", re.IGNORECASE)
_BURST_MARKER = re.compile(r"_BURST\d{1,7}|_COVER", re.IGNORECASE)


@dataclass
class UnitView:
    unit_id: str
    location: str
    orig_rel_path: str
    filename: str
    rel_path: str
    source_label: str | None
    make: str | None
    model: str | None
    width: int | None
    height: int | None
    size: int | None
    sharpness: float | None
    taken_at: str | None
    phash: str | None
    frame_phashes: list[str] | None
    duration_s: float | None
    kind: str | None
    sha256: str | None
    date_source: str | None = None
    file_count: int = 1  # present files of the unit (RAW+JPG, Live Photo, sidecars)
    unit_bytes: int = 0  # their total size
    has_gps: bool = False
    qt_datetime: str | None = None  # QuickTime recording date (video camera evidence)


@dataclass
class GroupingResult:
    exact: int
    version: int
    burst: int


def load_unit_views(
    conn: sqlite3.Connection, unit_ids: list[str] | None = None, *, trash: bool = False
) -> list[UnitView]:
    """Units with a present primary file outside the trash; with `trash`, those inside it."""
    base = (
        "select u.id as unit_id, u.location, u.taken_at, u.date_source, f.rel_path, f.orig_rel_path, "
        "f.source_label, f.size, f.kind, f.sha256, "
        "m.make, m.model, m.has_gps, m.qt_datetime, m.width, m.height, m.duration_s, m.phash, m.frame_phashes, m.sharpness, "
        "c.n as file_count, c.bytes as unit_bytes "
        "from units u join files f on f.id = u.primary_file_id "
        "left join media_info m on m.file_id = f.id "
        "left join (select unit_id, count(*) as n, coalesce(sum(size), 0) as bytes from files "
        "  where missing = 0 and purged = 0"
        # Our date sidecars never make a unit look more complete (spec 11.6).
        "  and id not in (select file_id from xmp_writes) group by unit_id) c on c.unit_id = u.id "
        f"where u.location {'=' if trash else '!='} 'trash' and f.missing = 0 and f.purged = 0"
    )
    if unit_ids is None:
        rows = conn.execute(base + " order by u.id").fetchall()
    else:
        rows = []
        for i in range(0, len(unit_ids), 500):
            part = unit_ids[i : i + 500]
            marks = ",".join("?" * len(part))
            rows += conn.execute(f"{base} and u.id in ({marks})", part).fetchall()
        rows.sort(key=lambda r: r["unit_id"])
    views = []
    for r in rows:
        frames = json.loads(r["frame_phashes"]) if r["frame_phashes"] else None
        views.append(UnitView(
            unit_id=r["unit_id"], location=r["location"],
            orig_rel_path=r["orig_rel_path"] or r["rel_path"], rel_path=r["rel_path"],
            filename=posixpath.basename(r["rel_path"]),
            source_label=r["source_label"], make=r["make"], model=r["model"],
            width=r["width"], height=r["height"], size=r["size"], sharpness=r["sharpness"],
            taken_at=r["taken_at"], phash=r["phash"], frame_phashes=frames,
            duration_s=r["duration_s"], kind=r["kind"], sha256=r["sha256"],
            date_source=r["date_source"],
            file_count=r["file_count"] or 1, unit_bytes=r["unit_bytes"] or 0,
            has_gps=bool(r["has_gps"]), qt_datetime=r["qt_datetime"],
        ))
    return views


# ---------------------------------------------------------------- keepers


def _exact_key(u: UnitView) -> tuple:
    segs = segments_of(u.orig_rel_path)
    return (
        is_chat(segs, u.filename) or is_download(segs),
        not (u.make or u.model),
        not has_camera_name(u.filename),
        len(u.orig_rel_path),
        u.orig_rel_path,
        u.unit_id,
    )


def _completeness(u: UnitView) -> tuple[int, int]:
    """Most files, then most bytes: a RAW+JPG or Live Photo unit outranks a bare copy, so
    accepting the suggestion never trashes the RAW or the MOV."""
    return (-u.file_count, -u.unit_bytes)


def choose_keeper_exact(units: list[UnitView]) -> str:
    best = min(_completeness(u) for u in units)
    complete = [u for u in units if _completeness(u) == best]
    pool = [u for u in complete if u.location == "archive"] or complete
    return min(pool, key=_exact_key).unit_id


def _plausible_date(text: str | None) -> bool:
    """False for empty or zero-epoch dates (QuickTime 1904-01-01, Unix 1970-01-01)."""
    return bool(text) and text[:4].isdigit() and int(text[:4]) >= 1971


def has_camera_data(u: UnitView) -> bool:
    """Evidence a video came from a camera: make/model, GPS, a camera file name, or a QuickTime date.

    Chat-named files and files in chat/download folders never count by name or date alone: a
    forwarded video carries the encode/send time, not a recording time.
    """
    if u.make or u.model or u.has_gps:
        return True
    segs = segments_of(u.orig_rel_path)
    if is_chat(segs, u.filename) or is_download(segs):
        return False
    return has_camera_name(u.filename) or _plausible_date(u.qt_datetime)


def _version_key(u: UnitView) -> tuple:
    if u.kind == "video":
        # Same slots as the photo key (web/reasons.py reads them); bytes never make a video
        # "more complete" and size becomes bitrate. Duration is filtered first (choose_keeper_version).
        segs = segments_of(u.orig_rel_path)
        bitrate = (u.size or 0) / u.duration_s if u.duration_s else 0.0
        return (-u.file_count, 0, -((u.width or 0) * (u.height or 0)), -bitrate,
                not has_camera_data(u), is_chat(segs, u.filename) or is_download(segs),
                not has_camera_name(u.filename), u.location != "archive",
                len(u.orig_rel_path), u.orig_rel_path, u.unit_id)
    return (*_completeness(u), -((u.width or 0) * (u.height or 0)), -(u.size or 0),
            not (u.make or u.model), *_exact_key(u))


def _clearly_shorter(d: float, longest: float) -> bool:
    return longest - d > EDGE_S and longest - d > 0.05 * longest


def choose_keeper_version(units: list[UnitView]) -> str:
    if all(u.kind == "video" for u in units):
        most = max(u.file_count for u in units)
        units = [u for u in units if u.file_count == most]
        longest = max(u.duration_s or 0.0 for u in units)
        units = [u for u in units if not _clearly_shorter(u.duration_s or 0.0, longest)]
    return min(units, key=_version_key).unit_id


# ---------------------------------------------------------------- helpers


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra

    def groups(self) -> list[list[str]]:
        out: dict[str, list[str]] = defaultdict(list)
        for x in list(self.parent):
            out[self.find(x)].append(x)
        return [g for g in out.values() if len(g) > 1]


def find_close_pairs(hashes: np.ndarray, max_dist: int) -> list[tuple[int, int]]:
    """All index pairs (i < j) with hamming(hashes[i], hashes[j]) <= max_dist."""
    h = np.ascontiguousarray(hashes, dtype=np.uint64)
    n = len(h)
    pairs: list[tuple[int, int]] = []
    side = min(BLOCK, max(n, 1))
    xor = np.empty((side, side), dtype=np.uint64)
    for i0 in range(0, n, BLOCK):
        rows = h[i0:i0 + BLOCK]
        for j0 in range(i0, n, BLOCK):
            cols = h[j0:j0 + BLOCK]
            buf = xor[:len(rows), :len(cols)]
            np.bitwise_xor(rows[:, None], cols[None, :], out=buf)
            close = np.bitwise_count(buf) <= max_dist
            ii, jj = np.nonzero(close)
            ii = ii + i0
            jj = jj + j0
            keep = jj > ii
            pairs.extend(zip(ii[keep].tolist(), jj[keep].tolist()))
    return pairs


def _complete_linkage(units: list[UnitView], edges: dict[tuple[str, str], int]) -> list[list[UnitView]]:
    """Split linked units into groups where every pair is itself a close match.

    Plain union-find chains A~B~C into one group even when A and C differ, so one keeper
    would push many distinct photos to the trash. Seeds are taken in keeper order; a unit
    joins a seed's group (closest first) only if it is close to every unit already in it.
    """
    def dist(a: str, b: str) -> int | None:
        return edges.get(_edge(a, b))

    uf = _UnionFind()
    for a, b in edges:
        uf.union(a, b)
    by_id = {u.unit_id: u for u in units}
    out: list[list[UnitView]] = []
    for comp in uf.groups():
        left = sorted((by_id[x] for x in comp), key=_version_key)
        while len(left) > 1:
            seed, rest = left[0], left[1:]
            near = sorted(
                (u for u in rest if dist(seed.unit_id, u.unit_id) is not None),
                key=lambda u: (dist(seed.unit_id, u.unit_id), _version_key(u)),
            )
            group = [seed]
            for u in near:
                if all(dist(g.unit_id, u.unit_id) is not None for g in group[1:]):
                    group.append(u)
            if len(group) > 1:
                out.append(group)
            taken = {u.unit_id for u in group}
            left = [u for u in rest if u.unit_id not in taken]
    return out


def _edge(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)


class _DetailCheck:
    """Second look at pHash-close photos.

    pHash only sees the overall layout, so screenshots of one app (quiz pages, transfer
    receipts) with different text look like versions of each other. A real version
    (resized, recompressed) stays close in every 32-px block; different text does not.
    """

    def __init__(self, root: Path, max_diff: float, conn: sqlite3.Connection | None = None):
        self.root = Path(root)
        self.max_diff = max_diff
        self._cache: OrderedDict[str, Image.Image | None] = OrderedDict()
        # Distances from earlier scans, by sorted sha256 pair (G10: decoding is ~99% of grouping).
        self._known: dict[tuple[str, str], float] = {}
        self.new: list[tuple[str, str, str, float]] = []
        self._conn = conn
        if conn is not None:
            with conn:  # drop distances of an old method or of content no file has any more
                conn.execute(
                    "delete from detail_checks where method <> ?"
                    " or sha_a not in (select sha256 from files where sha256 is not null)"
                    " or sha_b not in (select sha256 from files where sha256 is not null)",
                    (DETAIL_METHOD,))
            self._known = {(r[0], r[1]): r[2] for r in conn.execute(
                "select sha_a, sha_b, distance from detail_checks where method=?", (DETAIL_METHOD,))}

    def save(self) -> None:
        """Commit the distances computed so far: also every DETAIL_FLUSH, so an interrupted
        first grouping (Ctrl+C) keeps what it already decoded. The rows are a cache only."""
        if self._conn is None or not self.new:
            return
        with self._conn:
            self._conn.executemany(
                "insert or ignore into detail_checks(sha_a, sha_b, method, distance)"
                " values(?,?,?,?)", self.new)
        self.new = []

    def _gray(self, u: UnitView) -> Image.Image | None:
        if u.unit_id in self._cache:
            self._cache.move_to_end(u.unit_id)
            return self._cache[u.unit_id]
        try:
            kind = Kind(u.kind) if u.kind else Kind.PHOTO
            img = _load_rgb(self.root / u.rel_path, kind, DETAIL_PX).convert("L")
            img.thumbnail((DETAIL_PX, DETAIL_PX), Image.Resampling.LANCZOS)
        except Exception:  # noqa: BLE001 - unreadable now: cannot confirm a version
            img = None
        self._cache[u.unit_id] = img
        if len(self._cache) > DETAIL_CACHE:
            self._cache.popitem(last=False)
        return img

    def distance(self, a: UnitView, b: UnitView) -> float | None:
        key = tuple(sorted((a.sha256, b.sha256))) if a.sha256 and b.sha256 else None
        if key in self._known:
            return self._known[key]
        d = self._measure(a, b)
        if key is not None and d is not None:  # unreadable now may read later: not stored
            self._known[key] = d
            self.new.append((key[0], key[1], DETAIL_METHOD, d))
            if len(self.new) >= DETAIL_FLUSH:
                self.save()
        return d

    def _measure(self, a: UnitView, b: UnitView) -> float | None:
        ia, ib = self._gray(a), self._gray(b)
        if ia is None or ib is None:
            return None
        bl = DETAIL_BLOCK
        w = max(bl, min(ia.width, ib.width) // bl * bl)
        h = max(bl, min(ia.height, ib.height) // bl * bl)
        arrs = []
        for im in (ia, ib):
            x = np.asarray(im.resize((w, h), Image.Resampling.LANCZOS), dtype=np.float32)
            arrs.append((x - x.mean()) / (x.std() + 1e-6))
        d = np.abs(arrs[0] - arrs[1]).reshape(h // bl, bl, w // bl, bl).mean(axis=(1, 3))
        return float(d.max())

    def close(self, a: UnitView, b: UnitView) -> bool:
        d = self.distance(a, b)
        return d is not None and d <= self.max_diff  # unverifiable: never suggest a discard


def _aspect(u: UnitView) -> float | None:
    if not u.width or not u.height:
        return None
    return max(u.width, u.height) / min(u.width, u.height)


# ---------------------------------------------------------------- groups


def _exact_groups(views: list[UnitView]) -> list[tuple[list[UnitView], str]]:
    by_sha: dict[str, list[UnitView]] = defaultdict(list)
    for u in views:
        if u.sha256:
            by_sha[u.sha256].append(u)
    return [(m, choose_keeper_exact(m)) for m in by_sha.values() if len(m) > 1]


def _same_photo(a: UnitView, b: UnitView, detail: _DetailCheck | None) -> bool:
    """Whether two pHash-close photos are versions of one photo (same bytes: not a version)."""
    if abs(_aspect(a) - _aspect(b)) > ASPECT_TOLERANCE:
        return False
    if a.sha256 and a.sha256 == b.sha256:
        return False
    # Controller ruling: separate shots, same camera -> burst, not version.
    if (a.source_label == b.source_label and (a.width, a.height) == (b.width, b.height)
            and a.taken_at and b.taken_at and a.taken_at != b.taken_at):
        return False
    # Same layout, different content (e.g. two transfer receipts) fails the detail check.
    return detail is None or detail.close(a, b)


def _photo_version_groups(
    photos: list[UnitView], max_dist: int, detail: _DetailCheck | None = None, progress=None
) -> list[list[UnitView]]:
    """`progress(done, total)` over the pHash-close pairs, every PROGRESS_EVERY pairs."""
    cand = [u for u in photos if u.phash and _aspect(u) is not None]
    if len(cand) < 2:
        return []
    hashes = np.array([phash_int(u.phash) for u in cand], dtype=np.uint64)
    edges: dict[tuple[str, str], int] = {}
    pairs = find_close_pairs(hashes, max_dist)
    for n, (i, j) in enumerate(pairs, 1):
        if progress is not None and (n % PROGRESS_EVERY == 0 or n == len(pairs)):
            progress(n, len(pairs))
        a, b = cand[i], cand[j]
        if not _same_photo(a, b, detail):
            continue
        edges[_edge(a.unit_id, b.unit_id)] = hamming(int(hashes[i]), int(hashes[j]))
    return _complete_linkage(cand, edges)


def _video_version_groups(
    conn: sqlite3.Connection, videos: list[UnitView], max_dist: int
) -> tuple[list[list[UnitView]], list[tuple[str, str, float]]]:
    """Duplicate groups and (clip unit, parent unit, offset s) relations (videomatch)."""
    by_id = {u.unit_id: u for u in videos if u.duration_s}
    primary = {r[0]: r[1] for r in conn.execute("select id, primary_file_id from units")}
    loaded = load_video_frames(conn, [primary[uid] for uid in by_id])
    frames = {uid: loaded[primary[uid]] for uid in by_id if primary[uid] in loaded}
    edges: dict[tuple[str, str], int] = {}
    clips: list[tuple[str, str, float]] = []
    for x, y in candidate_pairs(frames):
        a, b = by_id[x], by_id[y]
        if a.sha256 and a.sha256 == b.sha256:
            continue
        ca = gopro_clip_id(posixpath.splitext(a.filename)[0])
        cb = gopro_clip_id(posixpath.splitext(b.filename)[0])
        if ca is not None and ca == cb:
            continue
        rel, m = pair_relation(frames[x], frames[y], a.duration_s, b.duration_s, max_dist)
        if rel == "duplicate":
            edges[_edge(x, y)] = round((1 - m.matched_fraction) * 100)
        elif rel == "clip":
            short, long = (a, b) if a.duration_s <= b.duration_s else (b, a)
            clips.append((short.unit_id, long.unit_id, round(max(0.0, m.offset_s), 1)))
    return _complete_linkage([by_id[uid] for uid in frames], edges), clips


def _hits(conn: sqlite3.Connection, settings: Settings, units: list[UnitView], others: list[UnitView],
          detail: _DetailCheck, progress=None, *, allowed=None) -> dict[str, str]:
    """{unit id: closest of `others` that is another version of the same photo or video}.

    With `allowed(unit, other)` (looking for discards): the rules of Duplikat beda versi, the
    HIT_CANDIDATES closest only; a miss is safe. Without it (looking for anything alive): no cap,
    and the same bytes or a separate shot of the same scene count too, so doubt means "alive"."""
    alive = allowed is None

    def same(a: UnitView, b: UnitView) -> bool:
        if not alive:
            return _same_photo(a, b, detail)
        if a.sha256 and a.sha256 == b.sha256:
            return True
        return abs(_aspect(a) - _aspect(b)) <= ASPECT_TOLERANCE and detail.close(a, b)

    out: dict[str, str] = {}
    left = [u for u in units if u.kind == "photo" and u.phash and _aspect(u) is not None]
    right = [u for u in others if u.kind == "photo" and u.phash and _aspect(u) is not None]
    if left and right:
        hashes = np.array([phash_int(u.phash) for u in right], dtype=np.uint64)
        near: list[tuple[UnitView, list[UnitView]]] = []
        for u in left:
            dist = np.bitwise_count(hashes ^ np.uint64(phash_int(u.phash)))
            close = np.nonzero(dist <= settings.phash_version_max)[0]
            cand = [right[j] for j in close[np.argsort(dist[close], kind="stable")] if alive or allowed(u, right[j])]
            cand = cand if alive else cand[:HIT_CANDIDATES]
            if cand:
                near.append((u, cand))
        for n, (u, cand) in enumerate(near, 1):
            if progress is not None and (n % PROGRESS_EVERY == 0 or n == len(near)):
                progress(n, len(near))
            best = next((o for o in cand if same(u, o)), None)
            if best is not None:
                out[u.unit_id] = best.unit_id

    vids = {u.unit_id: u for u in units if u.kind == "video" and u.duration_s}
    refs = {u.unit_id: u for u in others if u.kind == "video" and u.duration_s}
    if vids and refs:
        primary = {r[0]: r[1] for r in conn.execute("select id, primary_file_id from units")}
        loaded = load_video_frames(conn, [primary[uid] for uid in (*vids, *refs)])
        frames = {uid: loaded[primary[uid]] for uid in (*vids, *refs) if primary[uid] in loaded}
        closest: dict[str, float] = {}
        for x, y in candidate_pairs(frames):
            if (x in vids) == (y in vids):
                continue
            a, b = (x, y) if x in vids else (y, x)
            u, o = vids[a], refs[b]
            if u.sha256 and u.sha256 == o.sha256:
                if alive:
                    out[a], closest[a] = b, 2.0
                continue
            chapter = gopro_clip_id(posixpath.splitext(u.filename)[0])
            if chapter is not None and chapter == gopro_clip_id(posixpath.splitext(o.filename)[0]):
                continue  # chapters of one GoPro recording
            if not alive and not allowed(u, o):
                continue
            rel, m = pair_relation(frames[a], frames[b], u.duration_s, o.duration_s,
                                   settings.video_frame_phash_max)
            if rel == "duplicate" and m.matched_fraction > closest.get(a, -1.0):
                out[a], closest[a] = b, m.matched_fraction
    return out


def _similar_to_discarded(conn: sqlite3.Connection, settings: Settings, views: list[UnitView],
                          detail: _DetailCheck, progress=None) -> dict[str, str]:
    """{unit id: discarded unit} for undecided units that look like something discarded on ANOTHER
    device (D-070). One that also looks like a photo in Arsip, or like one still being decided,
    stays in Duplikat: there the owner picks the best version."""
    from .rediscard import discarded_hashes
    from .twins import SIMILAR, eligible_units

    # Only content the owner really gave up: a trashed copy of a kept photo is no reference.
    gone = discarded_hashes(conn)
    trash = [u for u in load_unit_views(conn, trash=True) if u.sha256 in gone]
    if not trash:
        return {}
    devices: dict[str, set[str | None]] = defaultdict(set)
    for sha, label in conn.execute(
        "select f.sha256, f.source_label from files f join units u on u.primary_file_id = f.id"
        " where u.location = 'trash' and f.sha256 is not null"
    ):
        devices[sha].add(label)

    def allowed(u: UnitView, o: UnitView) -> bool:
        if u.source_label in devices[o.sha256]:
            return False  # its own device discarded this content: versions there were seen together
        # Same camera and size, another moment: separate shots, also when a copy moved devices.
        return not (u.make and (u.make, u.model, u.width, u.height) == (o.make, o.model, o.width, o.height)
                    and u.taken_at and o.taken_at and u.taken_at != o.taken_at)

    ok = eligible_units(conn, SIMILAR)
    most = max(t.file_count for t in trash)  # never a unit with more files than what was discarded
    cand = [u for u in views if u.unit_id in ok and u.file_count <= most]
    hits = _hits(conn, settings, cand, trash, detail, progress, allowed=allowed)
    files = {u.unit_id: u.file_count for u in (*trash, *cand)}
    hits = {uid: t for uid, t in hits.items() if files[uid] <= files[t]}
    if hits:
        alive = [u for u in views if u.unit_id not in hits]
        for uid in _hits(conn, settings, [u for u in cand if u.unit_id in hits], alive, detail):
            del hits[uid]
    return hits


def _burst_id(filename: str) -> str | None:
    """Shared id of burst frames within a folder, or None when the name has no burst marker."""
    stem = posixpath.splitext(filename)[0]
    m = _PIXEL_BURST_ID.search(stem)
    if m:
        return m.group(1)
    if _BURST_MARKER.search(stem):
        return _BURST_MARKER.sub("", stem).casefold()
    return None


def _time_known(u: UnitView) -> bool:
    """A date-only filename (WhatsApp) stores 00:00:00; such units have no capture time."""
    return u.date_source != "filename" or filename_has_time(u.filename)


def _burst_groups(photos: list[UnitView], settings: Settings) -> list[list[UnitView]]:
    uf = _UnionFind()
    by_id = {u.unit_id: u for u in photos}

    timed = []
    for u in photos:
        if u.taken_at and u.phash and _time_known(u):
            try:
                timed.append((u.source_label or "", datetime.fromisoformat(u.taken_at), u))
            except ValueError:
                continue
    timed.sort(key=lambda t: (t[0], t[1]))
    for (la, ta, a), (lb, tb, b) in zip(timed, timed[1:]):
        if la != lb:
            continue
        if (tb - ta).total_seconds() <= settings.burst_window_s and \
                hamming(phash_int(a.phash), phash_int(b.phash)) <= settings.phash_burst_max:
            uf.union(a.unit_id, b.unit_id)

    by_burst: dict[tuple[str, str], list[str]] = defaultdict(list)
    for u in photos:
        ident = _burst_id(u.filename)
        if ident:
            by_burst[(posixpath.dirname(u.orig_rel_path), ident)].append(u.unit_id)
    for ids in by_burst.values():
        for other in ids[1:]:
            uf.union(ids[0], other)

    return [[by_id[x] for x in g] for g in uf.groups()]


def _group_signatures(conn: sqlite3.Connection) -> dict[str, set[tuple]]:
    """Per unit: {(kind, keeper id, frozenset of member ids)} over the groups it belongs to."""
    members: dict[str, list[str]] = defaultdict(list)
    for r in conn.execute("select group_id, unit_id from group_members"):
        members[r["group_id"]].append(r["unit_id"])
    sigs: dict[str, set[tuple]] = defaultdict(set)
    for g in conn.execute("select id, kind, suggested_keep_unit_id from groups"):
        ids = members.get(g["id"], [])
        sig = (g["kind"], g["suggested_keep_unit_id"], frozenset(ids))
        for uid in ids:
            sigs[uid].add(sig)
    return sigs


def run_grouping(
    conn: sqlite3.Connection, settings: Settings, root: Path | None = None, progress=None
) -> GroupingResult:
    """Rebuild all groups. With `root`, pHash-close photos also pass a pixel-detail check.
    Copies of discarded media and exact copies of Arsip join no group: they have their own
    categories (Pernah dibuang, Mirip pernah dibuang, Sudah di Arsip)."""
    from .rediscard import rediscarded_units
    from .twins import archived_copies

    again = rediscarded_units(conn).keys() | archived_copies(conn).keys()
    views = [u for u in load_unit_views(conn) if u.unit_id not in again]
    detail = _DetailCheck(root, settings.version_detail_max, conn) if root is not None else None
    similar = _similar_to_discarded(conn, settings, views, detail, progress) if detail is not None else {}
    views = [u for u in views if u.unit_id not in similar]
    planned: list[tuple[str, list[UnitView], str]] = []  # (kind, members, keeper id)

    exact = _exact_groups(views)
    excluded: set[str] = set()
    for members, keeper in exact:
        planned.append(("duplikat-persis", members, keeper))
        excluded.update(u.unit_id for u in members if u.unit_id != keeper)

    pool = [u for u in views if u.unit_id not in excluded]
    photos = [u for u in pool if u.kind == "photo"]
    videos = [u for u in pool if u.kind == "video"]

    version = _photo_version_groups(photos, settings.phash_version_max, detail, progress)
    video_groups, clips = _video_version_groups(conn, videos, settings.video_frame_phash_max)
    version += video_groups
    for members in version:
        keeper = choose_keeper_version(members)
        planned.append(("duplikat-versi", members, keeper))
        excluded.update(u.unit_id for u in members if u.unit_id != keeper)

    # A clip of a non-keeper copy points at that group's keeper, the copy that stays.
    keeper_of = {u.unit_id: k for kind, members, k in planned if kind == "duplikat-versi"
                 for u in members}
    remapped = {(c, keeper_of.get(p, p)): off for c, p, off in clips}
    clips = [(c, p, off) for (c, p), off in remapped.items() if c != p]

    burst_pool = [u for u in photos if u.unit_id not in excluded]
    burst = _burst_groups(burst_pool, settings)
    for members in burst:
        keeper = max(members, key=lambda u: (u.sharpness if u.sharpness is not None else -1.0,
                                             -len(u.orig_rel_path), u.unit_id))
        planned.append(("mirip-beruntun", members, keeper.unit_id))

    if detail is not None:
        detail.save()
    with conn:
        before = _group_signatures(conn)
        conn.execute("delete from group_members")
        conn.execute("delete from groups")
        for kind, members, keeper in planned:
            gid = new_id()
            conn.execute(
                "insert into groups(id, kind, suggested_keep_unit_id) values(?,?,?)",
                (gid, kind, keeper),
            )
            conn.executemany(
                "insert into group_members(group_id, unit_id) values(?,?)",
                [(gid, u.unit_id) for u in members],
            )
        conn.execute("delete from video_clips")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("delete from discard_matches")
        conn.executemany(
            "insert into discard_matches(unit_id, match_unit_id, created_at) values(?,?,?)",
            [(uid, t, now) for uid, t in similar.items()])
        conn.executemany(
            "insert into video_clips(id, clip_unit_id, parent_unit_id, offset_s, created_at)"
            " values(?,?,?,?,?)",
            [(new_id(), c, p, off, now) for c, p, off in clips],
        )
        # A re-scan can change keepers or membership; an unapplied keep/discard decided against
        # the old group must not follow a unit that is now the keeper (or left its group).
        after = _group_signatures(conn)
        stale = [(u,) for u, sig in before.items() if after.get(u) != sig]
        conn.executemany("delete from decisions where unit_id=? and applied=0", stale)
        # A Buang given outside any group must not count in the group the unit just joined, also
        # when the scan is paused before classification (which clears it on a category change).
        joined = [(u,) for u in after if u not in before]
        conn.executemany(
            "delete from decisions where unit_id=? and applied=0 and decision='discard'", joined)
    return GroupingResult(exact=len(exact), version=len(version), burst=len(burst))
