from __future__ import annotations

from datetime import datetime, timedelta

from arsipbersih.backup import backup_db
from arsipbersih.db import open_db


def _backups(root):
    return sorted((root / ".arsipbersih" / "backup").glob("arsip-*.db"))


def test_backup_creates_copy_and_respects_interval(tmp_path):
    open_db(tmp_path).close()
    t = datetime(2026, 11, 22, 10, 0, 0)
    first = backup_db(tmp_path, now=t)
    assert first is not None and first.name == "arsip-20261122-100000.db" and first.stat().st_size > 0
    assert backup_db(tmp_path, now=t + timedelta(minutes=5)) is None
    assert backup_db(tmp_path, now=t + timedelta(minutes=11)) is not None
    assert len(_backups(tmp_path)) == 2


def test_backup_prunes_to_keep(tmp_path):
    open_db(tmp_path).close()
    t = datetime(2026, 11, 22, 10, 0, 0)
    for i in range(4):
        backup_db(tmp_path, now=t + timedelta(hours=i), keep=2)
    assert [p.name for p in _backups(tmp_path)] == ["arsip-20261122-120000.db", "arsip-20261122-130000.db"]


def test_backup_failure_returns_none(tmp_path):
    # no database at all: nothing to back up, no exception
    assert backup_db(tmp_path / "nope") is None
