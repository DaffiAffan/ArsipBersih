from __future__ import annotations

import os

from arsipbersih import rediscard
from arsipbersih.classify import run_classify
from arsipbersih.config import Settings
from arsipbersih.db import new_id, open_db
from arsipbersih.decisions import apply_category, record, record_bulk_discard
from arsipbersih.grouping import run_grouping


def _unit(conn, root, rel, *, location, sha, label="HP-1", category=None, decision=None, applied=0):
    uid, fid = new_id(), new_id()
    p = root / rel
    os.makedirs(p.parent, exist_ok=True)
    p.write_bytes(b"x" * 10)
    conn.execute("insert into units(id, primary_file_id, location, primary_category, planned_archive_dir)"
                 " values(?,?,?,?, 'Arsip/2024/2024-01')", (uid, fid, location, category))
    conn.execute("insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label,"
                 " sha256, hash_status) values(?,?,?,?,10,'photo','jpg',?,?,'done')",
                 (fid, uid, rel, rel, label, sha))
    if decision:
        conn.execute("insert into decisions(unit_id, decision, decided_at, applied) values(?,?,'2026-11-20',?)",
                     (uid, decision, applied))
    conn.commit()
    return uid


def _cat(conn, uid):
    return conn.execute("select primary_category from units where id=?", (uid,)).fetchone()[0]


def _reason(conn, uid):
    r = conn.execute("select reason from flags where unit_id=? and category='pernah-dibuang'", (uid,)).fetchone()
    return r[0] if r else None


def test_copy_of_discarded_unit_lands_in_pernah_dibuang(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/burem/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    copy = _unit(conn, root, "Sumber/HP-2/a.jpg", location="source", sha="h1", label="HP-2")
    run_classify(conn, Settings())
    assert _cat(conn, copy) == "pernah-dibuang"
    assert _reason(conn, copy) == "pernah dibuang · asal: HP-1"


def test_purged_discard_still_counts(root):
    conn = open_db(root)
    old = _unit(conn, root, "_sampah/burem/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    conn.execute("update files set purged=1 where unit_id=?", (old,))
    conn.commit()
    copy = _unit(conn, root, "Sumber/HP-2/a.jpg", location="source", sha="h1", label="HP-2")
    assert copy in rediscard.rediscarded_units(conn)


def test_kept_hash_never_rediscarded(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/x/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    _unit(conn, root, "Arsip/2024/2024-01/a.jpg", location="archive", sha="h1")
    _unit(conn, root, "_sampah/x/HP-1/b.jpg", location="trash", sha="h2", decision="discard", applied=1)
    _unit(conn, root, "_review/burem/HP-1/b.jpg", location="review", sha="h2", decision="keep")
    c1 = _unit(conn, root, "Sumber/HP-2/a.jpg", location="source", sha="h1")
    c2 = _unit(conn, root, "Sumber/HP-2/b.jpg", location="source", sha="h2")
    found = rediscard.rediscarded_units(conn)
    assert c1 not in found and c2 not in found


def test_unit_with_pending_decision_not_moved(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/x/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    pending = _unit(conn, root, "_review/burem/HP-2/a.jpg", location="review", sha="h1", decision="discard")
    assert pending not in rediscard.rediscarded_units(conn)


def test_rediscarded_units_left_out_of_groups(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/x/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    _unit(conn, root, "Sumber/HP-2/a.jpg", location="source", sha="h1")
    _unit(conn, root, "Sumber/HP-3/a.jpg", location="source", sha="h1")
    run_grouping(conn, Settings())
    assert conn.execute("select count(*) from groups").fetchone()[0] == 0


def test_apply_discard_refreshes_grid_copy(root):
    conn = open_db(root)
    first = _unit(conn, root, "_review/burem/HP-1/a.jpg", location="review", sha="h1", category="burem")
    copy = _unit(conn, root, "_review/burem/HP-2/a.jpg", location="review", sha="h1", category="burem")
    record(conn, first, "discard")
    apply_category(conn, root, "burem")
    assert _cat(conn, copy) == "pernah-dibuang"


def test_bulk_discard_allowed_in_pernah_dibuang(root):
    conn = open_db(root)
    u = _unit(conn, root, "_review/pernah-dibuang/HP-2/a.jpg", location="review", sha="h9",
              category="pernah-dibuang")
    assert record_bulk_discard(conn, [u]) == [u]


def test_undo_restore_clears_pernah_dibuang(root):
    from arsipbersih.mover import undo_batch

    conn = open_db(root)
    first = _unit(conn, root, "_review/burem/HP-1/a.jpg", location="review", sha="h1", category="burem")
    copy = _unit(conn, root, "_review/burem/HP-2/a.jpg", location="review", sha="h1", category="burem")
    record(conn, first, "discard")
    res = apply_category(conn, root, "burem")
    assert _cat(conn, copy) == "pernah-dibuang"
    undo_batch(conn, root, res.batch_id)
    rediscard.refresh(conn, Settings())
    assert _cat(conn, copy) != "pernah-dibuang"


# --- review fixes -----------------------------------------------------------------------------

def test_decision_in_pernah_dibuang_survives_refresh_and_scan(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/burem/HP-1/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    copy = _unit(conn, root, "_review/pernah-dibuang/HP-2/a.jpg", location="review", sha="h1")
    other = _unit(conn, root, "_review/burem/HP-2/z.jpg", location="review", sha="zz", category="burem")
    run_classify(conn, Settings())
    assert _cat(conn, copy) == "pernah-dibuang"
    record_bulk_discard(conn, [copy])
    record(conn, other, "keep")
    apply_category(conn, root, "burem")  # refresh runs here
    run_classify(conn, Settings())       # and a later scan
    assert _cat(conn, copy) == "pernah-dibuang"
    assert conn.execute("select decision from decisions where unit_id=?", (copy,)).fetchone()[0] == "discard"


def test_hash_once_archived_stays_kept_after_undo(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/x/HP-2/a.jpg", location="trash", sha="h1", decision="discard", applied=1)
    k = _unit(conn, root, "Sumber/HP-1/a.jpg", location="source", sha="h1")
    fid = conn.execute("select primary_file_id from units where id=?", (k,)).fetchone()[0]
    batch = new_id()
    conn.execute("insert into batches (id, kind, label, created_at) values (?, 'rapikan', 'r', '2026-11-20')", (batch,))
    conn.execute("insert into moves (id, batch_id, unit_id, file_id, src_rel, dst_rel, status, created_at)"
                 " values (?, ?, ?, ?, 'Sumber/HP-1/a.jpg', 'Arsip/2024/2024-01/a.jpg', 'undone', '2026-11-20')",
                 (new_id(), batch, k, fid))
    conn.commit()  # K was tidied into Arsip, then the batch was undone
    assert k not in rediscard.rediscarded_units(conn)


def test_identical_sidecar_of_discarded_photo_is_not_rediscarded(root):
    """A shared .aae hash (every sidecar is hashed since D-052) must not mark another photo."""
    conn = open_db(root)
    gone = _unit(conn, root, "_sampah/burem/HP-1/a.jpg", location="trash", sha="pa",
                 decision="discard", applied=1)
    other = _unit(conn, root, "Sumber/HP-2/b.jpg", location="source", sha="pb", label="HP-2")
    for uid, rel in ((gone, "_sampah/burem/HP-1/a.aae"), (other, "Sumber/HP-2/b.aae")):
        conn.execute(
            "insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label,"
            " sha256, hash_status) values(?,?,?,?,9,'sidecar','aae','HP',?,'done')",
            (new_id(), uid, rel, rel, "same-sidecar"),
        )
    conn.commit()
    assert rediscard.rediscarded_units(conn) == {}
    run_classify(conn, Settings())
    assert _cat(conn, other) != "pernah-dibuang"
