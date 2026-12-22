"""Sudah di Arsip and Mirip pernah dibuang (D-070)."""
from __future__ import annotations

import pytest
from PIL import Image, ImageDraw

from arsipbersih import rediscard, twins
from arsipbersih.classify import run_classify
from arsipbersih.config import Settings
from arsipbersih.db import new_id, open_db
from arsipbersih.decisions import apply_category, record_bulk_discard
from arsipbersih.grouping import run_grouping
from arsipbersih.web import queries

PH = "05942bfeeaf4ea01"


def _unit(conn, root, rel, *, sha, location, label, category=None, discarded=False, size=(1280, 720), phash=None,
          image=None):
    uid, fid = new_id(), new_id()
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if image is not None:
        image.save(p, quality=90)
    else:
        p.write_bytes(b"x" * 10)
    conn.execute("insert into units(id, primary_file_id, location, primary_category, planned_archive_dir)"
                 " values(?,?,?,?,'Arsip/2024/2024-01')", (uid, fid, location, category))
    _file(conn, uid, rel, sha, p.stat().st_size, label, fid)
    conn.execute("insert into media_info(file_id, width, height, phash, sharpness, luma_mean, luma_std, clipping,"
                 " decode_ok) values(?,?,?,?,80,120,50,0,1)", (fid, *size, phash))
    if discarded:
        conn.execute("insert into decisions values(?, 'discard', '2026-12-20', 1)", (uid,))
    conn.commit()
    return uid


def _file(conn, uid, rel, sha, size, label, fid=None, kind="photo"):
    conn.execute("insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label, sha256,"
                 " hash_status) values(?,?,?,?,?,?,?,?,?,'done')",
                 (fid or new_id(), uid, rel, rel, size, kind, rel.rsplit(".", 1)[-1], label, sha))
    conn.commit()


def _cat(conn, uid):
    return conn.execute("select primary_category from units where id=?", (uid,)).fetchone()[0]


def _scan(conn, root):
    run_grouping(conn, Settings(), root)
    run_classify(conn, Settings())


def _screen(rows):
    img = Image.new("RGB", (1280, 720), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 1280, 60), fill=(170, 20, 30))
    for i, n in enumerate(rows):
        d.rectangle((80, 150 + i * 60, 80 + 40 * n, 180 + i * 60), fill="black")
    return img


# --- Sudah di Arsip ----------------------------------------------------------------------------

@pytest.fixture
def archived(root):
    conn = open_db(root)
    kept = _unit(conn, root, "Arsip/2024/2024-01/a.jpg", sha="h1", location="archive", label="HP-1")
    copy = _unit(conn, root, "_review/kiriman-chat/HP-2/a.jpg", sha="h1", location="review", label="HP-2")
    return conn, kept, copy


def test_exact_copy_of_archive_gets_its_own_category_and_no_group(root, archived):
    conn, kept, copy = archived
    _scan(conn, root)
    assert (_cat(conn, copy), _cat(conn, kept)) == ("sudah-di-arsip", None)
    assert conn.execute("select count(*) from groups").fetchone()[0] == 0


def test_copy_with_a_raw_arsip_lacks_stays_a_duplicate(root, archived):
    conn, _, copy = archived
    _file(conn, copy, "_review/kiriman-chat/HP-2/a.dng", "raw1", 10, "HP-2", kind="raw")
    _scan(conn, root)
    assert conn.execute("select count(*) from group_members where unit_id=?", (copy,)).fetchone()[0] == 1


def test_apply_discards_the_copy_and_leaves_arsip(root, archived):
    conn, kept, copy = archived
    _scan(conn, root)
    assert record_bulk_discard(conn, [copy]) == [copy]
    r = apply_category(conn, root, "sudah-di-arsip")
    assert (r.moved_units, r.skipped_units) == (1, 0)
    assert (root / "Arsip/2024/2024-01/a.jpg").exists()
    assert conn.execute("select location from units where id=?", (kept,)).fetchone()[0] == "archive"


def test_apply_keeps_the_copy_when_the_twin_is_gone(root, archived):
    conn, _, copy = archived
    _scan(conn, root)
    record_bulk_discard(conn, [copy])
    (root / "Arsip/2024/2024-01/a.jpg").unlink()
    r = apply_category(conn, root, "sudah-di-arsip")
    assert (r.moved_units, r.skipped_units) == (0, 1)
    assert "Arsip" in r.errors[0]
    assert (root / "_review/kiriman-chat/HP-2/a.jpg").exists()


def test_bulk_choice_survives_a_rescan(root, archived):
    conn, _, copy = archived
    _scan(conn, root)
    record_bulk_discard(conn, [copy])
    _scan(conn, root)
    assert _cat(conn, copy) == "sudah-di-arsip"
    assert conn.execute("select decision from decisions where unit_id=?", (copy,)).fetchone()[0] == "discard"


# --- Pernah dibuang ----------------------------------------------------------------------------

def test_auto_archived_then_discarded_counts_as_discarded(root):
    conn = open_db(root)
    old = _unit(conn, root, "_sampah/duplikat-versi/HP-1/a.jpg", sha="h1", location="trash", label="HP-1", discarded=True)
    fid = conn.execute("select primary_file_id from units where id=?", (old,)).fetchone()[0]
    conn.execute("insert into batches values('b', 'rapikan', 'r', '2026-12-19')")
    conn.execute("insert into moves(id, batch_id, unit_id, file_id, src_rel, dst_rel, status, created_at) values"
                 "('m','b',?,?,'Sumber/HP-1/a.jpg','Arsip/2024/2024-01/a.jpg','done','2026-12-19')", (old, fid))
    copy = _unit(conn, root, "Sumber/HP-2/a.jpg", sha="h1", location="source", label="HP-2")
    assert copy in rediscard.rediscarded_units(conn)


def test_live_photo_video_never_discarded_stays_out_of_pernah_dibuang(root):
    conn = open_db(root)
    _unit(conn, root, "_sampah/x/HP-1/a.jpg", sha="h1", location="trash", label="HP-1", discarded=True)
    copy = _unit(conn, root, "Sumber/HP-2/a.jpg", sha="h1", location="source", label="HP-2")
    _file(conn, copy, "Sumber/HP-2/a.mov", "mov1", 10, "HP-2", kind="video")
    assert rediscard.rediscarded_units(conn) == {}


# --- Mirip pernah dibuang ----------------------------------------------------------------------

ROWS, OTHER = (8, 3, 6), (2, 11, 4)


def _discarded(conn, root):
    return _unit(conn, root, "_sampah/x/HP-1/a.jpg", sha="t1", location="trash", label="HP-1", discarded=True,
                 phash=PH, image=_screen(ROWS))


def _small(conn, root, sha="n1", label="HP-2", rel="Sumber/HP-2/WhatsApp/a.jpg"):
    return _unit(conn, root, rel, sha=sha, location="source", label=label, size=(640, 360), phash=PH,
                 image=_screen(ROWS).resize((640, 360)))


def test_recompressed_copy_of_a_discard_is_flagged_with_its_match(root):
    conn = open_db(root)
    gone, new = _discarded(conn, root), _small(conn, root)
    _scan(conn, root)
    assert _cat(conn, new) == "mirip-pernah-dibuang"
    m = queries.unit_detail(conn, new)["match"]
    assert (m["unit_id"], m["source_label"], m["media"]["kind"]) == (gone, "HP-1", "photo")


def test_same_layout_with_other_text_is_not_flagged(root):
    conn = open_db(root)
    _discarded(conn, root)
    new = _unit(conn, root, "Sumber/HP-2/b.jpg", sha="n2", location="source", label="HP-2", phash=PH,
                image=_screen(OTHER))
    _scan(conn, root)
    assert _cat(conn, new) != "mirip-pernah-dibuang"


def test_same_device_is_not_flagged(root):
    conn = open_db(root)
    _discarded(conn, root)
    new = _small(conn, root, label="HP-1", rel="Sumber/HP-1/WhatsApp/a.jpg")
    _scan(conn, root)
    assert _cat(conn, new) != "mirip-pernah-dibuang"


def test_also_like_a_photo_in_arsip_stays_in_duplikat(root):
    conn = open_db(root)
    _discarded(conn, root)
    _unit(conn, root, "Arsip/2024/2024-01/a.jpg", sha="k1", location="archive", label="HP-1", phash=PH,
          size=(960, 540), image=_screen(ROWS).resize((960, 540)))
    new = _small(conn, root)
    _scan(conn, root)
    assert _cat(conn, new) == "duplikat-versi"


def test_flag_ends_when_the_discard_leaves_the_trash(root):
    conn = open_db(root)
    gone, new = _discarded(conn, root), _small(conn, root)
    _scan(conn, root)
    conn.execute("update files set purged=1 where unit_id=?", (gone,))
    conn.commit()
    assert twins.similar_discards(conn) == {}
    rediscard.refresh(conn, Settings())
    assert _cat(conn, new) != "mirip-pernah-dibuang"
    assert queries.unit_detail(conn, new)["match"] is None


# --- device filter -----------------------------------------------------------------------------

def test_device_filter(root, web):
    conn = open_db(root)
    a = _unit(conn, root, "_review/burem/HP-1/a.jpg", sha="1", location="review", label="HP-1", category="burem")
    _unit(conn, root, "_review/burem/HP-2/b.jpg", sha="2", location="review", label="HP-2", category="burem")
    conn.close()
    assert web.get("/api/review/grid/burem/devices").json() == {
        "devices": [{"device": "HP-1", "count": 1}, {"device": "HP-2", "count": 1}]}
    assert web.get("/api/review/grid/burem/order?device=HP-1").json()["unit_ids"] == [a]
    assert web.get("/api/review/grid/burem/order?device=").json()["total"] == 2
    assert web.get("/api/review/grid/nope/devices").status_code == 400
