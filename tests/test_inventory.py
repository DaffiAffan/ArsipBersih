from __future__ import annotations

import os
from pathlib import Path

import pytest

from arsipbersih.db import open_db
from arsipbersih.formats import Kind, detect_kind
from arsipbersih.inventory import run_inventory


def test_detect_kind_uses_magic_bytes(root, make_image):
    heic_as_jpg = make_image(root / "Sumber/HP/x.jpg", fmt="HEIF")
    upper = make_image(root / "Sumber/HP/A.JPG")
    png_named_jpeg = make_image(root / "Sumber/HP/b.jpeg", fmt="PNG")
    (root / "Sumber/HP/notes.txt").write_text("hi")
    (root / "Sumber/HP/empty.jpg").write_bytes(b"")
    assert detect_kind(heic_as_jpg) is Kind.PHOTO
    assert detect_kind(upper) is Kind.PHOTO
    assert detect_kind(png_named_jpeg) is Kind.PHOTO
    assert detect_kind(root / "Sumber/HP/notes.txt") is Kind.OTHER
    assert detect_kind(root / "Sumber/HP/empty.jpg") is Kind.PHOTO


def test_inventory_labels_skips_and_counts(root, make_image):
    make_image(root / "Sumber/HP-Lama/DCIM/Camera/IMG_1.jpg")
    make_image(root / "Sumber/HP-Lama/.thumbnails/t1.jpg")
    make_image(root / "Sumber/Laptop/Rinjani/IMG_2.jpg")
    (root / "Sumber/HP-Lama/.nomedia").write_bytes(b"")
    (root / "Sumber/HP-Lama/app.apk").write_bytes(b"PK\x03\x04")
    (root / "_review/burem").mkdir(parents=True)
    make_image(root / "_review/burem/old.jpg")
    conn = open_db(root)
    r = run_inventory(conn, root)
    rows = {x["rel_path"]: x["source_label"] for x in conn.execute("select rel_path, source_label from files")}
    assert rows == {"Sumber/HP-Lama/DCIM/Camera/IMG_1.jpg": "HP-Lama", "Sumber/Laptop/Rinjani/IMG_2.jpg": "Laptop"}
    assert (r.added, r.non_media, r.skipped_dirs) == (2, 1, 1)


def test_inventory_reports_a_running_count(root, make_image, monkeypatch):
    monkeypatch.setattr("arsipbersih.inventory.PROGRESS_EVERY", 2)
    for n in range(5):
        make_image(root / f"Sumber/HP/IMG_{n}.jpg")
    seen = []
    run_inventory(open_db(root), root, lambda done, total: seen.append((done, total)))
    assert seen == [(2, 0), (4, 0), (5, 5)]  # G10: no silent inventory on a big first scan


def test_inventory_is_incremental(root, make_image):
    p = make_image(root / "Sumber/HP/IMG_1.jpg")
    conn = open_db(root)
    run_inventory(conn, root)
    r2 = run_inventory(conn, root)
    assert (r2.added, r2.unchanged) == (0, 1)
    p.unlink()
    assert run_inventory(conn, root).missing == 1


def test_inventory_unicode_names(root, make_image):
    make_image(root / "Sumber/HP/Foto Liburan 🏝️ Bali/ÖZİL_çay.jpg")
    conn = open_db(root)
    run_inventory(conn, root)
    assert conn.execute("select count(*) from files").fetchone()[0] == 1


def test_detect_kind_opens_only_ambiguous_files(root, make_image, monkeypatch):
    jpg = make_image(root / "Sumber/HP/a.jpg")
    heic_named_mp4 = make_image(root / "Sumber/HP/b.mp4", fmt="HEIF")
    no_ext = make_image(root / "Sumber/HP/c")
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda f, *a, **k: (opened.append(str(f)), real_open(f, *a, **k))[1])
    assert detect_kind(jpg) is Kind.PHOTO
    assert detect_kind(heic_named_mp4) is Kind.PHOTO  # container extension: still checked by content
    assert detect_kind(no_ext) is Kind.PHOTO
    assert [Path(f).name for f in opened] == ["b.mp4", "c"]  # G10: a .jpg is not opened


def test_gif_with_ts_sync_byte_is_photo(root):
    p = root / "Sumber/HP/a.gif"
    p.parent.mkdir(parents=True)
    data = bytearray(b"GIF89a" + bytes(300))
    data[188] = 0x47
    p.write_bytes(bytes(data))
    assert detect_kind(p) is Kind.PHOTO


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive file system")
def test_case_only_rename_keeps_one_row(root, make_image):
    from arsipbersih.db import new_id

    f = make_image(root / "Sumber/HP/DCIM/IMG_1.JPG")
    conn = open_db(root)
    run_inventory(conn, root)
    file_id = conn.execute("select id from files").fetchone()[0]
    f.rename(f.with_name("img_1.jpg"))
    r = run_inventory(conn, root)
    rows = conn.execute("select id, rel_path, orig_rel_path, missing from files").fetchall()
    assert [tuple(x) for x in rows] == [
        (file_id, "Sumber/HP/DCIM/img_1.jpg", "Sumber/HP/DCIM/img_1.jpg", 0)
    ]
    assert (r.added, r.missing) == (0, 0)

    # A twin row left by an older version is marked missing, not kept as a second file.
    conn.execute(
        "insert into files(id, rel_path, orig_rel_path, size, mtime_ns, kind, ext, source_label,"
        " missing, purged) values(?,?,?,?,?,?,?,?,0,0)",
        (new_id(), "Sumber/HP/DCIM/IMG_1.jpg", "Sumber/HP/DCIM/IMG_1.jpg", 1, 0, "photo", "jpg", "HP"),
    )
    run_inventory(conn, root)
    live = conn.execute("select rel_path from files where missing=0").fetchall()
    assert [x[0] for x in live] == ["Sumber/HP/DCIM/img_1.jpg"]


def test_files_gone_since_last_scan_are_warned(root, make_image):
    from arsipbersih.pipeline import _inventory_warnings

    gone = make_image(root / "Sumber/HP/DCIM/IMG_1.jpg")
    make_image(root / "Sumber/HP/DCIM/IMG_2.jpg", seed=1)
    conn = open_db(root)
    run_inventory(conn, root)
    gone.unlink()
    r = run_inventory(conn, root)
    assert r.missing == 1 and r.missing_paths == ["Sumber/HP/DCIM/IMG_1.jpg"]
    warnings = _inventory_warnings(r)
    assert "1 files are gone since the last scan" in warnings
    assert "gone: Sumber/HP/DCIM/IMG_1.jpg" in warnings


def _append_byte(p):
    with open(p, "ab") as f:  # test fixture file, not owner media
        f.write(b"\0")


def test_changed_archive_file_is_reported(root, make_image):
    from arsipbersih.pipeline import _inventory_warnings

    kept = make_image(root / "Arsip/2023/2023-06/IMG_1.jpg")
    make_image(root / "Sumber/HP/IMG_2.jpg", seed=1)
    conn = open_db(root)
    run_inventory(conn, root)
    _append_byte(kept)
    _append_byte(root / "Sumber/HP/IMG_2.jpg")  # a changed source file is normal: no warning
    r = run_inventory(conn, root)
    assert (r.changed_kept, r.changed_kept_paths) == (1, ["Arsip/2023/2023-06/IMG_1.jpg"])
    warnings = _inventory_warnings(r)
    assert "1 files in Arsip/_review changed since the last scan (they should never change)" in warnings
    assert "changed: Arsip/2023/2023-06/IMG_1.jpg" in warnings


def test_changed_archive_file_is_reported_even_if_no_longer_media(root, make_image):
    p = make_image(root / "Arsip/2023/2023-06/IMG_1", fmt="JPEG")  # media by magic bytes only
    conn = open_db(root)
    run_inventory(conn, root)
    assert conn.execute("select kind from files").fetchone()[0] == "photo"
    p.write_text("not an image any more")
    r = run_inventory(conn, root)
    assert (r.changed_kept, r.changed_kept_paths) == (1, ["Arsip/2023/2023-06/IMG_1"])


def test_changed_review_file_is_reported_and_keeps_its_hash(root, make_image):
    p = make_image(root / "Sumber/HP/IMG_1.jpg")
    conn = open_db(root)
    run_inventory(conn, root)
    review = root / "_review/burem/IMG_1.jpg"
    review.parent.mkdir(parents=True)
    os.replace(p, review)  # what a move into _review does: same bytes, same mtime
    conn.execute("update files set rel_path='_review/burem/IMG_1.jpg', sha256='old', hash_status='done'")
    conn.commit()
    assert run_inventory(conn, root).changed_kept == 0
    _append_byte(review)
    r = run_inventory(conn, root)
    assert (r.changed_kept, r.changed_kept_paths) == (1, ["_review/burem/IMG_1.jpg"])
    assert conn.execute("select sha256 from files").fetchone()[0] == "old"  # not re-baselined


def test_changed_primary_file_drops_its_ai_embedding_and_error(root, make_image):
    import numpy as np

    from arsipbersih.ai import store
    from arsipbersih.ai.model import MODEL_NAME

    p1 = make_image(root / "Sumber/HP/IMG_1.jpg", seed=1)
    p2 = make_image(root / "Sumber/HP/IMG_2.jpg", seed=2)
    conn = open_db(root)
    run_inventory(conn, root)
    f1, f2 = (conn.execute("select id from files where rel_path=?", (f"Sumber/HP/{n}",)).fetchone()[0]
              for n in ("IMG_1.jpg", "IMG_2.jpg"))
    for uid, fid in (("u1", f1), ("u2", f2)):
        conn.execute("insert into units (id, primary_file_id, location) values (?, ?, 'source')", (uid, fid))
        conn.execute("update files set unit_id=? where id=?", (uid, fid))
    conn.commit()
    store.save_embeddings(conn, MODEL_NAME, [("u1", np.ones(4, np.float32))])
    store.record_error(conn, "u2", MODEL_NAME, "old error")
    conn.commit()
    assert store.units_missing_embedding(conn, MODEL_NAME) == []

    for p, seed in ((p1, 7), (p2, 8)):
        make_image(p, seed=seed, size=(800, 600))
        os.utime(p, ns=(1_000_000_000, 1_000_000_000))
    assert run_inventory(conn, root).updated == 2
    assert sorted(store.units_missing_embedding(conn, MODEL_NAME)) == ["u1", "u2"]
