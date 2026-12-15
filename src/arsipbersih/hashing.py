"""SHA-256 of every media file and sidecar at scan time (D-052).

Used for exact-duplicate detection and as the baseline for `report --check-hashes`, which
proves a file's bytes never changed after it was scanned.
"""
from __future__ import annotations

import hashlib
import signal
import sqlite3
import threading
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from arsipbersih.config import Settings
from arsipbersih.layout import long_path

CHUNK_FILES = 200
# Every byte is read now (D-052): a 200-file batch holding a few large videos could keep a
# pause (Ctrl+C) and the progress bar waiting for minutes on an external hard disk (G4).
CHUNK_BYTES = 512 * 2**20
# Sidecars too: the owner's own .xmp/.aae must be checkable. They are never a unit's primary
# file, so exact-duplicate groups (built from primary files) do not change.
MEDIA_KINDS_SQL = "('photo','raw','video','gopro_aux','sidecar')"


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(long_path(Path(path)), "rb") as f:
        while block := f.read(chunk):
            h.update(block)
    return h.hexdigest()


def _ignore_sigint() -> None:
    """Pool initializer: Ctrl+C pauses the scan through its stop event, not by killing workers."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _hash_worker(abs_path: str) -> tuple[str | None, str | None]:
    try:
        return sha256_file(Path(abs_path)), None
    except Exception as e:  # noqa: BLE001 - any read error is recorded, not raised
        return None, f"{type(e).__name__}: {e}"


def _pending(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    rows = conn.execute(
        "select id, rel_path, size from files where missing=0 and purged=0"
        f" and kind in {MEDIA_KINDS_SQL} and hash_status is null order by id"
    ).fetchall()
    return [(r[0], r[1], r[2] or 0) for r in rows]


def _batches(
    pending: list[tuple[str, str, int]], max_files: int, max_bytes: int
) -> Iterator[list[tuple[str, str, int]]]:
    """Consecutive batches of at most `max_files` files and `max_bytes` bytes; a file larger
    than `max_bytes` on its own is a batch by itself."""
    batch: list[tuple[str, str, int]] = []
    size = 0
    for item in pending:
        if batch and (len(batch) >= max_files or size + item[2] > max_bytes):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += item[2]
    if batch:
        yield batch


def run_hashing(
    conn: sqlite3.Connection,
    root: Path,
    settings: Settings,
    progress=None,
    stop: threading.Event | None = None,
) -> int:
    pending = _pending(conn)
    total = len(pending)
    done = 0
    ok = 0
    if not total:
        return 0
    root = Path(root)
    with ProcessPoolExecutor(max_workers=settings.workers, initializer=_ignore_sigint) as pool:
        for chunk in _batches(pending, CHUNK_FILES, CHUNK_BYTES):
            if stop is not None and stop.is_set():
                break
            paths = [str(root / rel) for _, rel, _ in chunk]
            results = list(pool.map(_hash_worker, paths))
            # files.error is shared with the metadata/visual/video stages: never clear it here
            # (inventory clears it when a file changes), and never overwrite another stage's error.
            with conn:
                for (fid, _, _), (digest, err) in zip(chunk, results):
                    if err is None:
                        conn.execute(
                            "update files set sha256=?, hash_status='done' where id=?",
                            (digest, fid),
                        )
                        ok += 1
                    else:
                        conn.execute(
                            "update files set hash_status='error', error=coalesce(error, ?) where id=?",
                            (err, fid),
                        )
            done += len(chunk)
            if progress is not None:
                progress(done, total)
    return ok
