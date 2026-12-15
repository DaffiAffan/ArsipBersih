from __future__ import annotations

import random

from conftest import requires_exiftool

from arsipbersih.dating.store import set_override
from arsipbersih import report as report_mod
from arsipbersih.db import open_db
from arsipbersih.pipeline import run_scan
from arsipbersih.report import build_report, check_hashes, device_rows


def _uid(conn, name):
    return conn.execute(
        "select unit_id from files where rel_path like ?", (f"%/{name}",)
    ).fetchone()[0]


def test_report_counts_date_sources(conn_with, root):
    conn = conn_with([
        dict(name="CAM.jpg", taken="2024-07-10T10:00:00", date_source="exif"),
        dict(name="WA.jpg", taken="2024-06-01T00:00:00", date_source="filename"),
        dict(name="DSC.jpg"),
        dict(name="DSC2.jpg"),
    ])
    set_override(conn, _uid(conn, "DSC.jpg"), "2019-05-01T12:00:00", "month", "manual", None, "owner")
    conn.execute("update units set location='trash' where id=?", (_uid(conn, "DSC2.jpg"),))
    conn.commit()
    r = build_report(conn, root)
    assert r.date_sources == {"exif": 1, "filename": 1, "manual": 1}
    assert r.undated == 0
    assert r.date_proposals == 0


def test_report_lists_event_month_mismatch(conn_with, root):
    conn = conn_with([
        dict(name="A.jpg", path="Arsip/2024/2024-06 Bali", loc="archive",
             taken="2024-06-01T00:00:00", date_source="filename"),
        dict(name="B.jpg", path="Arsip/2024/2024-06 Bali/Hari-2", loc="archive",
             taken="2024-06-02T00:00:00", date_source="filename"),
        dict(name="C.jpg", path="Arsip/2024/2024-06 Bali", loc="archive",
             taken="2024-07-12T10:00:00", date_source="exif"),
        dict(name="D.jpg", path="Arsip/2024/2024-03 Pesta", loc="archive",
             taken="2024-03-01T10:00:00", date_source="exif"),
    ])
    conn.execute("update units set event_key='bali', event_name='Bali'"
                 " where id in (?,?,?)", (_uid(conn, "A.jpg"), _uid(conn, "B.jpg"), _uid(conn, "C.jpg")))
    conn.execute("update units set event_key='pesta', event_name='Pesta' where id=?", (_uid(conn, "D.jpg"),))
    for n in ("A.jpg", "B.jpg"):
        set_override(conn, _uid(conn, n), "2024-07-11T10:00:00", "second", "event", "bali", "owner")
    r = build_report(conn, root)
    assert r.event_month_mismatch == [("Arsip/2024/2024-06 Bali", "2024-06", "2024-07")]


def _dev(rows, label):
    return next(d for d in rows if d.label == label)


def _group(conn, kind, keeper_uid, member_uids):
    conn.execute("insert into groups(id, kind, suggested_keep_unit_id) values('g1', ?, ?)", (kind, keeper_uid))
    for uid in (keeper_uid, *member_uids):
        conn.execute("insert into group_members(group_id, unit_id) values('g1', ?)", (uid,))
    conn.commit()


def test_device_rows_counts_files_per_location(conn_with):
    conn = conn_with([
        dict(name="a1.jpg", loc="archive", path="Arsip/2023/2023-06", src="HP-1"),
        dict(name="a2.jpg", loc="archive", path="Arsip/2023/2023-06", src="HP-1"),
        dict(name="b1.jpg", path="Sumber/HP-2/DCIM", src="HP-2"),
        dict(name="b2.jpg", loc="trash", path="Sumber/HP-2/DCIM", src="HP-2"),
    ])
    rows = device_rows(conn)
    hp1, hp2 = _dev(rows, "HP-1"), _dev(rows, "HP-2")
    assert (hp1.files, hp1.archive) == (2, 2)
    assert (hp2.files, hp2.source, hp2.trash) == (2, 1, 1)


def test_device_rows_counts_duplicates_of_archive(conn_with):
    conn = conn_with([
        dict(name="k.jpg", loc="archive", path="Arsip/2023/2023-06", src="HP-1"),
        dict(name="m.jpg", path="Sumber/HP-2/DCIM", src="HP-2"),
    ])
    _group(conn, "duplikat-persis", _uid(conn, "k.jpg"), [_uid(conn, "m.jpg")])
    rows = device_rows(conn)
    assert _dev(rows, "HP-2").dup_of_archive == 1
    assert _dev(rows, "HP-1").dup_of_archive == 0


def test_device_rows_ignores_keeper_of_same_device(conn_with):
    conn = conn_with([
        dict(name="k.jpg", loc="archive", path="Arsip/2023/2023-06", src="HP-2"),
        dict(name="m.jpg", path="Sumber/HP-2/DCIM", src="HP-2"),
    ])
    _group(conn, "duplikat-persis", _uid(conn, "k.jpg"), [_uid(conn, "m.jpg")])
    assert _dev(device_rows(conn), "HP-2").dup_of_archive == 0


def test_device_rows_counts_rediscarded(conn_with):
    conn = conn_with([
        dict(name="r.jpg", path="Sumber/HP-2/DCIM", src="HP-2", category="pernah-dibuang"),
        dict(name="n.jpg", path="Sumber/HP-2/DCIM", src="HP-2"),
    ])
    assert _dev(device_rows(conn), "HP-2").rediscarded == 1


def _scanned(root):
    run_scan(root)
    return open_db(root)


def _candidates(conn):
    return conn.execute(
        "select id, rel_path from files where purged=0 and missing=0 and sha256 is not null"
        " and kind in ('photo','raw','video','gopro_aux','sidecar') order by rel_path"
    ).fetchall()


def _corrupt(root, rel):
    with open(root / rel, "ab") as f:
        f.write(b"x")


@requires_exiftool
def test_check_hashes_all_ok(root, mini_collection):
    conn = _scanned(root)
    res = check_hashes(conn, root, None)
    assert res.ok and res.checked == len(_candidates(conn)) and res.checked > 0
    assert res.skipped == 0  # every media file and sidecar is hashed at scan (D-052)


@requires_exiftool
def test_check_hashes_detects_changed_file(root, mini_collection):
    conn = _scanned(root)
    rel = _candidates(conn)[0]["rel_path"]
    _corrupt(root, rel)
    res = check_hashes(conn, root, None)
    assert res.changed == [rel] and not res.ok


@requires_exiftool
def test_check_hashes_sample_size(root, mini_collection):
    conn = _scanned(root)
    res = check_hashes(conn, root, 2, rng=random.Random(1))
    assert res.checked == 2


@requires_exiftool
def test_check_hashes_skips_unhashed(root, mini_collection):
    conn = _scanned(root)
    base = check_hashes(conn, root, None)
    target = _candidates(conn)[0]
    conn.execute("update files set hash_status = NULL, sha256 = NULL where id = ?", (target["id"],))
    conn.commit()
    _corrupt(root, target["rel_path"])
    res = check_hashes(conn, root, None)
    assert res.skipped == base.skipped + 1 and res.checked == base.checked - 1
    assert target["rel_path"] not in res.changed


@requires_exiftool
def test_check_hashes_ignores_missing_and_purged(root, mini_collection):
    conn = _scanned(root)
    base = check_hashes(conn, root, None)
    a, b = _candidates(conn)[:2]
    (root / a["rel_path"]).unlink()
    conn.execute("update files set missing = 1 where id = ?", (a["id"],))
    conn.execute("update files set purged = 1 where id = ?", (b["id"],))
    conn.commit()
    res = check_hashes(conn, root, None)
    assert res.checked == base.checked - 2 and res.unreadable == []


@requires_exiftool
def test_check_hashes_skips_own_xmp(root, mini_collection):
    conn = _scanned(root)
    target = _candidates(conn)[0]
    conn.execute(
        "insert into xmp_writes(id, file_id, xmp_rel_path) values('x1', ?, ?)",
        (target["id"], target["rel_path"]),
    )
    conn.commit()
    _corrupt(root, target["rel_path"])
    res = check_hashes(conn, root, None)
    assert target["rel_path"] not in res.changed and res.ok


@requires_exiftool
def test_check_hashes_retries_moved_file(root, mini_collection, monkeypatch):
    conn = _scanned(root)
    target = _candidates(conn)[0]
    old_rel = target["rel_path"]
    new_rel = old_rel.rsplit("/", 1)[0] + "/moved_" + old_rel.rsplit("/", 1)[1]
    real = report_mod.sha256_file
    state = {"moved": False}

    def flaky(path):
        if not state["moved"] and str(path).replace("\\", "/").endswith(old_rel):
            state["moved"] = True
            (root / old_rel).rename(root / new_rel)
            conn.execute("update files set rel_path = ? where id = ?", (new_rel, target["id"]))
            conn.commit()
            raise FileNotFoundError(old_rel)
        return real(path)

    monkeypatch.setattr(report_mod, "sha256_file", flaky)
    res = check_hashes(conn, root, None)
    assert state["moved"] and res.ok
    assert res.checked == len(_candidates(conn))


def test_report_and_hashing_share_media_kinds():
    """`--check-hashes` can only report "skipped 0" if report and the hash stage agree (G5)."""
    from arsipbersih import hashing, report

    assert report._MEDIA_KINDS is hashing.MEDIA_KINDS_SQL
