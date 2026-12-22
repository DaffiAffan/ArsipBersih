from __future__ import annotations

import os
import shutil

import pytest

from arsipbersih.db import new_id, open_db
from arsipbersih.inventory import run_inventory
from arsipbersih.layout import long_path
from arsipbersih.mover import (
    InsufficientSpace,
    check_space,
    execute,
    reconcile,
    remove_empty_dirs,
    undo_all,
    undo_batch,
)
from arsipbersih.decisions import (
    apply_category,
    mark_seen,
    record,
    preview_apply,
    purge_trash,
    trash_totals,
)
from arsipbersih.pairing import build_units
from arsipbersih.planner import FileMove, UnitMove


def _one_unit(conn, root, rel="Sumber/HP/DCIM/IMG_1.jpg", data=b"abc"):
    # long_path: the deep-path test exceeds MAX_PATH on Windows without LongPathsEnabled.
    p = root / rel; os.makedirs(long_path(p.parent), exist_ok=True)
    with open(long_path(p), "wb") as f:
        f.write(data)
    run_inventory(conn, root); build_units(conn)
    uid, fid = conn.execute("select unit_id, id from files where rel_path=?", (rel,)).fetchone()
    return uid, fid


def insert_pending(conn, uid, fid, src, dst, bid=None):
    with conn:
        if bid is None:
            bid = new_id()
            conn.execute(
                "insert into batches (id, kind, label, created_at) values (?, 'rapikan', 't', ?)",
                (bid, "2026-11-15T10:00:00"),
            )
        conn.execute(
            "insert into moves (id, batch_id, unit_id, file_id, src_rel, dst_rel, status, created_at)"
            " values (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (new_id(), bid, uid, fid, src, dst, "2026-11-15T10:00:00"),
        )
    return bid


def test_execute_moves_journals_and_updates(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    r = execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/2023/2023-08/IMG_1.jpg")])], "rapikan", "t")
    assert r.moved_units == 1 and (root / "Arsip/2023/2023-08/IMG_1.jpg").exists()
    assert conn.execute("select rel_path from files where id=?", (fid,)).fetchone()[0] == "Arsip/2023/2023-08/IMG_1.jpg"
    assert conn.execute("select status from moves").fetchone()[0] == "done"


def test_execute_reports_progress_per_unit(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    seen = []
    execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")])],
            "rapikan", "t", progress=lambda done, total: seen.append((done, total)))
    assert seen == [(1, 1)]


def test_never_overwrites(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    (root / "Arsip").mkdir(); (root / "Arsip/IMG_1.jpg").write_bytes(b"other")
    r = execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")])], "rapikan", "t")
    assert r.failed_units == 1 and (root / "Arsip/IMG_1.jpg").read_bytes() == b"other"
    assert (root / "Sumber/HP/DCIM/IMG_1.jpg").exists()


def test_unit_rolls_back_when_second_file_fails(root):
    conn = open_db(root)
    d = root / "Sumber/HP/DCIM"; d.mkdir(parents=True)
    heic_bytes = b"heic-original-bytes"
    (d / "IMG_1.HEIC").write_bytes(heic_bytes); (d / "IMG_1.MOV").write_bytes(b"mov-bytes")
    run_inventory(conn, root); build_units(conn)
    uid, pair_kind = conn.execute("select id, pair_kind from units").fetchone()
    assert pair_kind == "live_photo"
    ids = {rel: fid for fid, rel in conn.execute("select id, rel_path from files")}
    heic_src, mov_src = "Sumber/HP/DCIM/IMG_1.HEIC", "Sumber/HP/DCIM/IMG_1.MOV"
    heic_dst, mov_dst = "Arsip/2023/2023-08/IMG_1.HEIC", "Arsip/2023/2023-08/IMG_1.MOV"
    (root / "Arsip/2023/2023-08").mkdir(parents=True); (root / mov_dst).write_bytes(b"already here")
    r = execute(conn, root, [UnitMove(uid, "archive", [
        FileMove(ids[heic_src], heic_src, heic_dst), FileMove(ids[mov_src], mov_src, mov_dst),
    ])], "rapikan", "t")
    assert r.failed_units == 1 and r.moved_units == 0
    assert (root / heic_src).read_bytes() == heic_bytes and not (root / heic_dst).exists()
    assert (root / mov_dst).read_bytes() == b"already here" and (root / mov_src).exists()
    assert sorted(s for (s,) in conn.execute("select status from moves")) == ["failed", "failed"]
    assert {rel for (rel,) in conn.execute("select rel_path from files")} == {heic_src, mov_src}


def test_moves_long_unicode_path(root):
    deep = "Sumber/HP/" + "/".join(["Foto Liburan 🏝️ Bali panjang sekali"] * 8) + "/IMG_ü.jpg"
    conn = open_db(root); uid, fid = _one_unit(conn, root, rel=deep)
    dst = "Arsip/2023/2023-08 " + "Acara Ä" * 30 + "/IMG_ü.jpg"
    assert execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, deep, dst)])], "rapikan", "t").moved_units == 1


def test_reconcile_pending_after_completed_rename(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    insert_pending(conn, uid, fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")
    (root / "Arsip").mkdir(); os.rename(root / "Sumber/HP/DCIM/IMG_1.jpg", root / "Arsip/IMG_1.jpg")
    assert reconcile(conn, root) == 1
    assert conn.execute("select rel_path from files where id=?", (fid,)).fetchone()[0] == "Arsip/IMG_1.jpg"


def test_reconcile_half_copied_cross_drive(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    insert_pending(conn, uid, fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")
    (root / "Arsip").mkdir(); (root / "Arsip/IMG_1.jpg.partial").write_bytes(b"ab")
    reconcile(conn, root)
    assert (root / "Sumber/HP/DCIM/IMG_1.jpg").exists() and not (root / "Arsip/IMG_1.jpg.partial").exists()
    assert conn.execute("select status from moves").fetchone()[0] == "failed"


def test_reconcile_does_not_adopt_partial_when_source_dir_offline(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    insert_pending(conn, uid, fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")
    # A full-size .partial, and the source's directory unreachable (drive unplugged).
    (root / "Arsip").mkdir(); os.rename(root / "Sumber/HP/DCIM/IMG_1.jpg", root / "Arsip/IMG_1.jpg.partial")
    (root / "Sumber/HP/DCIM").rmdir(); (root / "Sumber/HP").rmdir()
    errors = []
    assert reconcile(conn, root, errors) == 0
    assert (root / "Arsip/IMG_1.jpg.partial").exists() and not (root / "Arsip/IMG_1.jpg").exists()
    assert conn.execute("select status from moves").fetchone()[0] == "pending"
    assert any("endpoint offline" in e for e in errors)


def test_reconcile_rejoins_unit_split_by_crash(root):
    conn = open_db(root)
    d = root / "Sumber/HP/DCIM"; d.mkdir(parents=True)
    (d / "IMG_1.HEIC").write_bytes(b"heic-bytes"); (d / "IMG_1.MOV").write_bytes(b"mov-bytes")
    run_inventory(conn, root); build_units(conn)
    uid = conn.execute("select id from units").fetchone()[0]
    ids = {rel: fid for fid, rel in conn.execute("select id, rel_path from files")}
    heic, mov = "Sumber/HP/DCIM/IMG_1.HEIC", "Sumber/HP/DCIM/IMG_1.MOV"
    # Hard crash mid-unit: both rows pending, the HEIC already renamed, the MOV not yet.
    bid = insert_pending(conn, uid, ids[heic], heic, "Arsip/2023/IMG_1.HEIC")
    insert_pending(conn, uid, ids[mov], mov, "Arsip/2023/IMG_1.MOV", bid=bid)
    (root / "Arsip/2023").mkdir(parents=True); os.rename(root / heic, root / "Arsip/2023/IMG_1.HEIC")
    reconcile(conn, root)
    assert (root / heic).read_bytes() == b"heic-bytes" and (root / mov).read_bytes() == b"mov-bytes"
    assert not (root / "Arsip/2023/IMG_1.HEIC").exists()
    assert [s for (s,) in conn.execute("select status from moves")] == ["failed", "failed"]
    assert {rel for (rel,) in conn.execute("select rel_path from files")} == {heic, mov}
    assert conn.execute("select location from units").fetchone()[0] == "source"


def test_rapikan_settles_pending_row_before_planning(root):
    import json

    from arsipbersih.pipeline import SCAN_DONE_KEY, rapikan

    conn = open_db(root); uid, fid = _one_unit(conn, root)
    with conn:
        conn.execute("insert into settings(key, value) values(?, ?)", (SCAN_DONE_KEY, json.dumps("x")))
    insert_pending(conn, uid, fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")
    (root / "Arsip").mkdir(); os.rename(root / "Sumber/HP/DCIM/IMG_1.jpg", root / "Arsip/IMG_1.jpg")
    r = rapikan(root)
    assert (r.moved_units, r.failed_units) == (0, 0)
    assert conn.execute("select status from moves").fetchone()[0] == "done"
    assert conn.execute("select rel_path from files where id=?", (fid,)).fetchone()[0] == "Arsip/IMG_1.jpg"
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "archive"


def test_undo_batch_restores_and_remove_empty_dirs(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    r = execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")])], "rapikan", "t")
    assert remove_empty_dirs(root / "Sumber") == 2      # DCIM, HP
    undo_batch(conn, root, r.batch_id)
    assert (root / "Sumber/HP/DCIM/IMG_1.jpg").exists()
    assert undo_batch(conn, root, r.batch_id).batch_id == ""     # nothing left: no empty batch
    assert conn.execute("select count(*) from batches").fetchone()[0] == 2


def test_cross_device_copy_verifies_hash(root, monkeypatch):
    monkeypatch.setattr("arsipbersih.mover._same_device", lambda a, b: False)
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")])], "rapikan", "t")
    assert not (root / "Sumber/HP/DCIM/IMG_1.jpg").exists() and (root / "Arsip/IMG_1.jpg").read_bytes() == b"abc"


def test_check_space_raises(root, monkeypatch):
    monkeypatch.setattr("arsipbersih.mover._same_device", lambda a, b: False)
    monkeypatch.setattr("shutil.disk_usage", lambda p: shutil._ntuple_diskusage(10, 10, 10))
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    with pytest.raises(InsufficientSpace):
        check_space(root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", "Arsip/IMG_1.jpg")])])


def _review_units(root, category, n):
    ids = []
    conn = open_db(root)
    for i in range(n):
        uid, fid = new_id(), new_id()
        rel = f"_review/{category}/HP/IMG_{i}.jpg"
        p = root / rel
        os.makedirs(p.parent, exist_ok=True)
        p.write_bytes(b"x" * 10)
        conn.execute(
            "insert into units(id, primary_file_id, location, primary_category, planned_archive_dir)"
            " values(?,?,?,?,?)", (uid, fid, "review", category, "Arsip/2024/2024-01"))
        conn.execute(
            "insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label)"
            " values(?,?,?,?,?,?,?,?)", (fid, uid, rel, rel, 10, "photo", "jpg", "HP"))
        ids.append(uid)
    conn.commit()
    return conn, tuple(ids)


def test_undo_apply_returns_grid_units_unseen_and_undecided(root):
    conn, ids = _review_units(root, "burem", n=3)
    mark_seen(conn, list(ids))
    for u in ids:
        record(conn, u, "discard")
    res = apply_category(conn, root, "burem")
    undo_batch(conn, root, res.batch_id)
    p = preview_apply(conn, "burem")
    assert (p.keep, p.discard, p.unseen) == (0, 0, 3)
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 0


def test_undo_all_skips_purged_files(root):
    conn, ids = _review_units(root, "burem", n=2)
    mark_seen(conn, list(ids))
    for u in ids:
        record(conn, u, "discard")
    apply_category(conn, root, "burem")
    purge_trash(conn, root, *trash_totals(conn))
    res = undo_all(conn, root)
    assert res.batch_id == "" and res.failed_units == 0 and res.errors == []


def _partly_purged(root):
    conn, (uid,) = _review_units(root, "burem", n=1)
    mark_seen(conn, [uid])
    record(conn, uid, "discard")
    res = apply_category(conn, root, "burem")
    fid = conn.execute("select id from files where unit_id=?", (uid,)).fetchone()[0]
    cur = conn.execute("select rel_path from files where id=?", (fid,)).fetchone()[0]
    rel2 = cur.rsplit("/", 1)[0] + "/IMG_0.xmp"
    (root / rel2).write_bytes(b"y")
    f2 = new_id()
    conn.execute(
        "insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label)"
        " values(?,?,?,?,?,?,?,?)", (f2, uid, rel2, rel2, 1, "sidecar", "xmp", "HP"))
    conn.execute(
        "insert into moves(id, batch_id, unit_id, file_id, src_rel, dst_rel, status, created_at)"
        " values(?,?,?,?,?,?,'done','2026-11-15T10:00:00')",
        (new_id(), res.batch_id, uid, f2, "_review/burem/HP/IMG_0.xmp", rel2))
    conn.execute("update files set purged=1 where id=?", (fid,))
    conn.commit()
    return conn, uid, res, rel2


def test_undo_partly_purged_unit_is_not_restored(root):
    conn, uid, res, rel2 = _partly_purged(root)
    r = undo_batch(conn, root, res.batch_id)
    assert r.batch_id == "" and any("partly purged" in e for e in r.errors)
    assert (root / rel2).exists()
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "trash"


def test_undo_all_reports_partly_purged_unit(root):
    conn, uid, res, rel2 = _partly_purged(root)
    r = undo_all(conn, root)
    assert r.batch_id == "" and any("partly purged, not restored" in e for e in r.errors)
    assert (root / rel2).exists()


def test_undo_interrupted_still_resets_restored_units(root, monkeypatch):
    from arsipbersih import mover
    conn, ids = _review_units(root, "burem", n=2)
    mark_seen(conn, list(ids))
    for u in ids:
        record(conn, u, "discard")
    res = apply_category(conn, root, "burem")
    real, calls = mover._move_file, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(src, dst)

    monkeypatch.setattr(mover, "_move_file", flaky)
    with pytest.raises(KeyboardInterrupt):
        undo_batch(conn, root, res.batch_id)
    restored = conn.execute(
        "select id, seen from units where location='review'").fetchall()
    assert len(restored) == 1 and restored[0][1] == 0
    assert conn.execute("select count(*) from decisions where unit_id=?", (restored[0][0],)).fetchone()[0] == 0


def test_undo_to_archive_keeps_decision(root):
    conn, (uid,) = _review_units(root, "burem", n=1)
    rel = "Arsip/2024/2024-01/IMG_0.jpg"
    fid = conn.execute("select id from files where unit_id=?", (uid,)).fetchone()[0]
    os.makedirs(root / "Arsip/2024/2024-01"); os.makedirs(root / "_sampah")
    shutil.move(root / "_review/burem/HP/IMG_0.jpg", root / rel)
    conn.execute("update files set rel_path=? where id=?", (rel, fid))
    conn.execute("update units set location='archive' where id=?", (uid,))
    conn.execute("insert into decisions(unit_id, decision, applied) values(?, 'discard', 1)", (uid,))
    conn.commit()
    r = execute(conn, root, [UnitMove(uid, "trash", [FileMove(fid, rel, "_sampah/IMG_0.jpg")])], "apply", "t")
    undo_batch(conn, root, r.batch_id)
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "archive"
    assert conn.execute("select count(*) from decisions where unit_id=?", (uid,)).fetchone()[0] == 1


def test_undo_removes_folders_it_left_empty(root):
    conn = open_db(root); uid, fid = _one_unit(conn, root)
    dst = "Arsip/2023/2023-08 Bali/IMG_1.jpg"
    r = execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, "Sumber/HP/DCIM/IMG_1.jpg", dst)])], "rapikan", "t")
    (root / "_review/burem").mkdir(parents=True)
    undo_batch(conn, root, r.batch_id)
    assert (root / "Sumber/HP/DCIM/IMG_1.jpg").exists()
    assert (root / "Arsip").is_dir() and not any((root / "Arsip").iterdir())
    assert (root / "_review").is_dir() and not any((root / "_review").iterdir())


# --- our date sidecars (.xmp) on undo (spec 11.1) ------------------------------------------

_WA = "Sumber/HP/WhatsApp/IMG-20230601-WA0001.jpg"
_WA_ARSIP = "Arsip/2023/2023-06/IMG-20230601-WA0001.jpg"
_OUR_XMP = _WA_ARSIP + ".xmp"
_XMP_TRASH = "_sampah/_xmp-arsipbersih/" + _OUR_XMP


def _archived_with_our_xmp(root):
    """A WA unit moved to Arsip by a rapikan batch, then given our date sidecar."""
    from arsipbersih.config import Settings
    from arsipbersih.dating.xmp import write_dates

    conn = open_db(root); uid, fid = _one_unit(conn, root, _WA)
    conn.execute("update units set taken_at='2023-06-01T00:00:00', date_source='filename' where id=?", (uid,))
    conn.commit()
    r = execute(conn, root, [UnitMove(uid, "archive", [FileMove(fid, _WA, _WA_ARSIP)])], "rapikan", "t")
    assert write_dates(conn, root, Settings(), [uid]).written == 1
    xid = conn.execute("select file_id from xmp_writes").fetchone()[0]
    return conn, uid, fid, xid, r.batch_id


def test_undo_sends_our_xmp_to_sampah_not_source(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    res = undo_batch(conn, root, bid)
    assert res.moved_units == 1 and res.failed_units == 0 and res.errors == []
    assert (root / _WA).is_file() and not (root / _WA_ARSIP).exists()
    assert (root / _XMP_TRASH).is_file() and not (root / _OUR_XMP).exists()
    assert not (root / (_WA + ".xmp")).exists()
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_XMP_TRASH, None)
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "source"
    # Journaled in the undo batch itself.
    row = conn.execute(
        "select m.src_rel, m.dst_rel, m.status from moves m join batches b on b.id=m.batch_id"
        " where b.kind='undo' and m.file_id=?", (xid,)).fetchone()
    assert tuple(row) == (_OUR_XMP, _XMP_TRASH, "done")


def test_undo_xmp_name_clash_in_sampah_gets_a_number(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    (root / _XMP_TRASH).parent.mkdir(parents=True)
    (root / _XMP_TRASH).write_bytes(b"older")
    undo_batch(conn, root, bid)
    assert (root / _XMP_TRASH).read_bytes() == b"older"
    new_rel = conn.execute("select rel_path from files where id=?", (xid,)).fetchone()[0]
    assert new_rel == _XMP_TRASH[: -len(".xmp")] + "__2.xmp" and (root / new_rel).is_file()


def test_undo_skips_missing_our_xmp_quietly(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    os.remove(root / _OUR_XMP)
    res = undo_batch(conn, root, bid)
    assert res.moved_units == 1 and res.errors == []
    assert (root / _WA).is_file()
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_OUR_XMP, uid)


def test_undo_never_touches_owner_xmp(root):
    conn = open_db(root)
    (root / "Sumber/HP/DCIM").mkdir(parents=True)
    (root / "Sumber/HP/DCIM/IMG_2.xmp").write_bytes(b"owner")
    uid, fid = _one_unit(conn, root, "Sumber/HP/DCIM/IMG_2.jpg")
    sid = conn.execute("select id, unit_id from files where rel_path='Sumber/HP/DCIM/IMG_2.xmp'").fetchone()
    assert sid[1] == uid
    um = UnitMove(uid, "archive", [
        FileMove(fid, "Sumber/HP/DCIM/IMG_2.jpg", "Arsip/2023/2023-06/IMG_2.jpg"),
        FileMove(sid[0], "Sumber/HP/DCIM/IMG_2.xmp", "Arsip/2023/2023-06/IMG_2.xmp"),
    ])
    r = execute(conn, root, [um], "rapikan", "t")
    undo_batch(conn, root, r.batch_id)
    assert (root / "Sumber/HP/DCIM/IMG_2.xmp").read_bytes() == b"owner"
    assert (root / "Sumber/HP/DCIM/IMG_2.jpg").is_file()
    assert not (root / "_sampah").exists()
    assert conn.execute("select unit_id from files where id=?", (sid[0],)).fetchone()[0] == uid


def test_undo_apply_keep_sends_our_xmp_to_sampah(root):
    from arsipbersih.decisions import record

    conn, (uid,) = _review_units(root, "burem", n=1)
    conn.execute("update units set taken_at='2024-01-05T00:00:00', date_source='filename' where id=?", (uid,))
    conn.execute("insert into flags(id, unit_id, category) values(?,?,?)", (new_id(), uid, "burem"))
    conn.commit()
    mark_seen(conn, [uid]); record(conn, uid, "keep")
    res = apply_category(conn, root, "burem")
    xmp_rel = "Arsip/2024/2024-01/IMG_0.jpg.xmp"
    assert (root / xmp_rel).is_file()
    undo_batch(conn, root, res.batch_id)
    assert (root / "_review/burem/HP/IMG_0.jpg").is_file()
    assert (root / "_sampah/_xmp-arsipbersih" / xmp_rel).is_file()
    assert not (root / "_review/burem/HP/IMG_0.jpg.xmp").exists()
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "review"


def test_verify_ok_after_undo_with_xmp(root):
    from arsipbersih.report import verify

    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    assert verify(conn, root).ok
    undo_batch(conn, root, bid)
    v = verify(conn, root)
    assert v.ok, (v.missing, v.unexpected)


def test_rescan_after_undo_has_no_orphan_unit(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    undo_batch(conn, root, bid)
    units_before = conn.execute("select count(*) from units").fetchone()[0]
    run_inventory(conn, root); build_units(conn)
    assert conn.execute("select count(*) from units").fetchone()[0] == units_before
    assert tuple(conn.execute("select unit_id, missing from files where id=?", (xid,)).fetchone()) == (None, 0)
    assert conn.execute("select count(*) from files where unit_id=?", (uid,)).fetchone()[0] == 1


def test_reconcile_settles_crashed_undo_with_xmp(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    undo_bid = new_id()
    with conn:
        conn.execute("insert into batches (id, kind, label, created_at) values (?, 'undo', 't', ?)",
                     (undo_bid, "2026-11-17T10:00:00"))
    insert_pending(conn, uid, fid, _WA_ARSIP, _WA, undo_bid)
    insert_pending(conn, uid, xid, _OUR_XMP, _XMP_TRASH, undo_bid)
    os.rename(root / _WA_ARSIP, root / _WA)
    (root / _XMP_TRASH).parent.mkdir(parents=True)
    os.rename(root / _OUR_XMP, root / _XMP_TRASH)
    assert reconcile(conn, root) == 2
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "source"
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_XMP_TRASH, None)


def test_reconcile_rejoins_split_undo_puts_our_xmp_back(root):
    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    undo_bid = new_id()
    with conn:
        conn.execute("insert into batches (id, kind, label, created_at) values (?, 'undo', 't', ?)",
                     (undo_bid, "2026-11-17T10:00:00"))
    insert_pending(conn, uid, fid, _WA_ARSIP, _WA, undo_bid)
    insert_pending(conn, uid, xid, _OUR_XMP, _XMP_TRASH, undo_bid)
    # Crash: the xmp reached _sampah, the media never left Arsip.
    (root / _XMP_TRASH).parent.mkdir(parents=True)
    os.rename(root / _OUR_XMP, root / _XMP_TRASH)
    reconcile(conn, root)
    assert (root / _OUR_XMP).is_file() and (root / _WA_ARSIP).is_file()
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_OUR_XMP, uid)
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "archive"


def test_undo_all_chained_batches_send_our_xmp_to_sampah_once(root):
    from arsipbersih.config import Settings
    from arsipbersih.dating.xmp import write_dates
    from arsipbersih.report import verify

    conn, uid, fid, xid, bid_a = _archived_with_our_xmp(root)
    # A second unit with our xmp, in its own batch A2.
    wa2 = "Sumber/HP/WhatsApp/IMG-20230602-WA0002.jpg"
    wa2_arsip = "Arsip/2023/2023-06/IMG-20230602-WA0002.jpg"
    uid2, fid2 = _one_unit(conn, root, wa2)
    conn.execute("update units set taken_at='2023-06-02T00:00:00', date_source='filename' where id=?", (uid2,))
    conn.commit()
    execute(conn, root, [UnitMove(uid2, "archive", [FileMove(fid2, wa2, wa2_arsip)])], "rapikan", "t")
    assert write_dates(conn, root, Settings(), [uid2]).written == 1
    # Batch B moves the first unit, with our xmp, to another month.
    moved = "Arsip/2023/2023-08/IMG-20230601-WA0001.jpg"
    execute(conn, root, [UnitMove(uid, "archive", [
        FileMove(fid, _WA_ARSIP, moved), FileMove(xid, _OUR_XMP, moved + ".xmp"),
    ])], "rapikan", "t")

    res = undo_all(conn, root)

    assert res.failed_units == 0 and res.errors == [], res.errors
    assert (root / _WA).is_file() and (root / wa2).is_file()
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_XMP_TRASH, None)
    assert (root / _XMP_TRASH).is_file()
    assert (root / "_sampah/_xmp-arsipbersih" / (wa2_arsip + ".xmp")).is_file()
    assert not (root / "Arsip").exists() or not any(p.is_file() for p in (root / "Arsip").rglob("*"))
    assert conn.execute("select count(*) from units where location='source' and id in (?,?)", (uid, uid2)).fetchone()[0] == 2
    v = verify(conn, root)
    assert v.ok, (v.missing, v.unexpected)


def test_undo_fails_whole_unit_when_our_xmp_cannot_move(root, monkeypatch):
    import arsipbersih.mover as mover_mod

    conn, uid, fid, xid, bid = _archived_with_our_xmp(root)
    real = mover_mod._move_file

    def locked_xmp(src, dst):
        if str(src).endswith(".xmp"):
            raise PermissionError(f"locked: {src}")
        return real(src, dst)

    monkeypatch.setattr(mover_mod, "_move_file", locked_xmp)
    res = undo_batch(conn, root, bid)
    assert res.failed_units == 1 and res.moved_units == 0 and res.errors
    assert (root / _WA_ARSIP).is_file() and not (root / _WA).exists()
    assert (root / _OUR_XMP).is_file()
    statuses = {r[0] for r in conn.execute(
        "select m.status from moves m join batches b on b.id=m.batch_id where b.kind='undo'")}
    assert statuses == {"failed"}
    assert tuple(conn.execute("select rel_path, unit_id from files where id=?", (xid,)).fetchone()) == (_OUR_XMP, uid)
    assert conn.execute("select location from units where id=?", (uid,)).fetchone()[0] == "archive"
    assert conn.execute("select status from moves where batch_id=?", (bid,)).fetchone()[0] == "done"


def test_check_space_checks_each_folder_pair_once(root, monkeypatch):
    # Rencana on 25k units: one drive check per folder pair, not per file.
    calls = []
    monkeypatch.setattr("arsipbersih.mover._same_device", lambda a, b: calls.append((a, b)) or True)
    moves = [
        UnitMove(f"u{i}", "archive", [FileMove(f"f{i}", f"Sumber/HP/DCIM/IMG_{i}.jpg", f"Arsip/2020/2020-01/IMG_{i}.jpg")])
        for i in range(50)
    ]
    check_space(root, moves)
    assert len(calls) == 1
