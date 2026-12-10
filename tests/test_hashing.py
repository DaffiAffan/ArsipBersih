from __future__ import annotations

import shutil

from arsipbersih.config import Settings
from arsipbersih.db import open_db
from arsipbersih.hashing import run_hashing, sha256_file
from arsipbersih.inventory import run_inventory


def test_every_media_file_and_sidecar_is_hashed(root, make_image):
    a = make_image(root / "Sumber/HP/a.jpg", seed=1)
    (root / "Sumber/HP2").mkdir()
    shutil.copy(a, root / "Sumber/HP2/a_copy.jpg")
    b = make_image(root / "Sumber/HP/b.jpg", seed=2, size=(640, 480))
    aae = root / "Sumber/HP/IMG_1.aae"
    aae.write_text("<plist/>")
    conn = open_db(root); run_inventory(conn, root)
    assert run_hashing(conn, root, Settings()) == 4
    hashes = {r[0] for r in conn.execute("select sha256 from files where sha256 is not null")}
    assert hashes == {sha256_file(a), sha256_file(b), sha256_file(aae)}


def test_hashing_keeps_other_stages_errors(root, make_image):
    """files.error is shared: a file hashed for the first time on a rescan (databases made before
    D-052) must keep the video/metadata error another stage recorded."""
    make_image(root / "Sumber/HP/a.jpg", seed=1)
    (root / "Sumber/HP/broken.jpg").write_bytes(b"not an image")
    conn = open_db(root); run_inventory(conn, root)
    conn.execute("update files set error='video: decode failed' where rel_path='Sumber/HP/a.jpg'")
    conn.execute("update files set error='metadata: unreadable' where rel_path='Sumber/HP/broken.jpg'")
    (root / "Sumber/HP/broken.jpg").unlink()  # its hash fails now
    conn.commit()
    run_hashing(conn, root, Settings())
    rows = dict(conn.execute("select rel_path, error from files").fetchall())
    assert rows["Sumber/HP/a.jpg"] == "video: decode failed"
    assert rows["Sumber/HP/broken.jpg"] == "metadata: unreadable"
    status = conn.execute("select hash_status from files where rel_path='Sumber/HP/broken.jpg'").fetchone()[0]
    assert status == "error"


def test_batches_cap_by_count_and_bytes():
    from arsipbersih.hashing import _batches

    items = [("a", "a", 100), ("b", "b", 100), ("c", "c", 600), ("d", "d", 50)]
    assert [[i[0] for i in b] for b in _batches(items, 200, 500)] == [["a", "b"], ["c"], ["d"]]
    ones = [(str(n), str(n), 1) for n in range(1, 6)]
    assert [[i[0] for i in b] for b in _batches(ones, 2, 500)] == [["1", "2"], ["3", "4"], ["5"]]


def test_stop_takes_effect_between_size_capped_batches(root, make_image, monkeypatch):
    import threading

    from arsipbersih import hashing

    for n in range(3):
        make_image(root / f"Sumber/HP/{n}.jpg", seed=n)
    conn = open_db(root); run_inventory(conn, root)
    monkeypatch.setattr(hashing, "CHUNK_BYTES", 1)  # every file is its own batch
    stop = threading.Event()
    assert run_hashing(conn, root, Settings(), progress=lambda d, t: stop.set(), stop=stop) == 1
    hashed = conn.execute("select count(*) from files where hash_status='done'").fetchone()[0]
    assert hashed == 1


def test_hashing_resumes(root, make_image):
    a = make_image(root / "Sumber/HP/a.jpg"); (root / "Sumber/X").mkdir(); shutil.copy(a, root / "Sumber/X/a.jpg")
    conn = open_db(root); run_inventory(conn, root); run_hashing(conn, root, Settings())
    assert run_hashing(conn, root, Settings()) == 0


def test_new_file_same_size_as_purged_hashed_file_is_hashed(root, make_image):
    a = make_image(root / "Sumber/HP/a.jpg", seed=1)
    conn = open_db(root); run_inventory(conn, root)
    size = a.stat().st_size
    # an earlier copy that was discarded and purged, its hash kept
    conn.execute(
        "insert into files(id, rel_path, size, kind, sha256, hash_status, purged)"
        " values('old', '_sampah/x/a.jpg', ?, 'photo', ?, 'done', 1)", (size, sha256_file(a)))
    conn.commit()
    assert run_hashing(conn, root, Settings()) == 1
    assert conn.execute("select sha256 from files where rel_path='Sumber/HP/a.jpg'").fetchone()[0] == sha256_file(a)
