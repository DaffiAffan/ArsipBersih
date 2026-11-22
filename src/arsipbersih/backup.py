"""Automatic copies of the state database (Fase 1.6): on serve start and before moves."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from .layout import STATE_DIR, long_path

log = logging.getLogger(__name__)
BACKUP_DIR = "backup"


def backup_db(root: Path, *, min_interval_s: int = 600, keep: int = 10,
              now: datetime | None = None) -> Path | None:
    """Copy arsip.db with the SQLite backup API; None when skipped or failed (never raises)."""
    try:
        state = Path(root) / STATE_DIR
        db = state / "arsip.db"
        if not db.is_file():
            return None
        now = now or datetime.now()
        folder = state / BACKUP_DIR
        folder.mkdir(exist_ok=True)
        old = sorted(folder.glob("arsip-*.db"))
        if old:
            newest = datetime.strptime(old[-1].stem, "arsip-%Y%m%d-%H%M%S")
            if (now - newest).total_seconds() < min_interval_s:
                return None
        target = folder / f"arsip-{now:%Y%m%d-%H%M%S}.db"
        src = sqlite3.connect(long_path(db))
        dst = sqlite3.connect(long_path(target))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        for p in sorted(folder.glob("arsip-*.db"))[:-keep]:
            p.unlink()  # our own copies only, never media
        return target
    except Exception as e:  # noqa: BLE001 - a failed backup must never block the work
        log.warning("database backup failed: %s: %s", type(e).__name__, e)
        return None
