from __future__ import annotations

import time

import numpy as np
import pytest

from arsipbersih.config import Settings
from arsipbersih.decisions import record
from arsipbersih.grouping import (choose_keeper_exact, choose_keeper_version, find_close_pairs, has_camera_data,
                                  load_unit_views, run_grouping)
from arsipbersih.pathrules import has_camera_name, is_chat, is_trash, segments_of


def unit_location(conn, unit_id):
    return conn.execute("select location from units where id=?", (unit_id,)).fetchone()[0]


def keeper_name(conn, kind):
    return conn.execute(
        "select f.rel_path from groups g join units u on u.id = g.suggested_keep_unit_id "
        "join files f on f.id = u.primary_file_id where g.kind=?",
        (kind,),
    ).fetchone()[0].rsplit("/", 1)[-1]


def member_count(conn, kind):
    return conn.execute(
        "select count(*) from group_members m join groups g on g.id = m.group_id where g.kind=?",
        (kind,),
    ).fetchone()[0]


def test_exact_keeper_prefers_archive_then_camera_original(conn_with):
    conn = conn_with([
        dict(name="IMG-20230812-WA0001.jpg", path="Sumber/HP/WhatsApp/Media/x", sha="aa", loc="source"),
        dict(name="IMG_20230812_143022.jpg", path="Sumber/HP/DCIM/Camera", sha="aa", loc="source", make="samsung"),
        dict(name="IMG_20230812_143022.jpg", path="Arsip/2023/2023-08", sha="aa", loc="archive"),
    ])
    assert unit_location(conn, choose_keeper_exact(load_unit_views(conn))) == "archive"
    run_grouping(conn, Settings())  # exact copies of Arsip have their own category (D-070)
    assert conn.execute("select count(*) from groups").fetchone()[0] == 0


def test_exact_keeper_prefers_raw_jpg_unit_over_archived_bare_copy(conn_with):
    from arsipbersih.db import new_id

    conn = conn_with([
        dict(name="IMG_1.jpg", path="Sumber/HP/DCIM", sha="aa", loc="source"),
        dict(name="IMG_1.jpg", path="Arsip/2023/2023-08", sha="aa", loc="archive"),
    ])
    raw_unit = conn.execute("select unit_id from files where rel_path like 'Sumber/%'").fetchone()[0]
    conn.execute(
        "insert into files(id, unit_id, rel_path, orig_rel_path, size, mtime_ns, kind, ext, source_label)"
        " values(?,?,?,?,?,?,?,?,?)",
        (new_id(), raw_unit, "Sumber/HP/DCIM/IMG_1.dng", "Sumber/HP/DCIM/IMG_1.dng", 20_000_000, 0,
         "raw", "dng", "HP"),
    )
    conn.execute("update units set pair_kind='raw_jpg' where id=?", (raw_unit,))
    run_grouping(conn, Settings())
    g = conn.execute("select suggested_keep_unit_id from groups where kind='duplikat-persis'").fetchone()[0]
    assert g == raw_unit


def test_missing_keeper_copy_does_not_group_with_surviving_twin(conn_with):
    conn = conn_with([
        dict(name="IMG_20230812_143022.jpg", path="Sumber/HP/DCIM/Camera", sha="aa", loc="source"),
        dict(name="IMG_20230812_143022.jpg", path="Arsip/2023/2023-08", sha="aa", loc="archive"),
    ])
    conn.execute("update files set missing=1 where rel_path like 'Arsip/%'")
    assert run_grouping(conn, Settings()).exact == 0
    assert conn.execute("select count(*) from group_members").fetchone()[0] == 0


def test_version_group_keeps_highest_resolution(conn_with):
    conn = conn_with([
        dict(name="IMG_1.jpg", phash="f0f0f0f0f0f0f0f0", w=4000, h=3000, sha="a1"),
        dict(name="IMG-20230812-WA0002.jpg", phash="f0f0f0f0f0f0f0f1", w=1600, h=1200, sha="a2"),
        dict(name="IMG_9.jpg", phash="0f0f0f0f0f0f0f0f", w=4000, h=3000, sha="a3"),
    ])
    r = run_grouping(conn, Settings())
    assert r.version == 1
    assert keeper_name(conn, "duplikat-versi") == "IMG_1.jpg"


def test_gopro_chapters_never_grouped(conn_with):
    conn = conn_with([
        dict(name="GX010123.MP4", kind="video", duration=60.0, frames=["00" * 8] * 3, sha="v1"),
        dict(name="GX020123.MP4", kind="video", duration=60.0, frames=["00" * 8] * 3, sha="v2"),
    ])
    assert run_grouping(conn, Settings()).version == 0


def test_burst_chain_keeps_sharpest(conn_with):
    conn = conn_with([
        dict(name="IMG_A.jpg", src="HP", taken="2023-08-12T05:41:03", phash="ff00ff00ff00ff00", sharp=94, sha="b1"),
        dict(name="IMG_B.jpg", src="HP", taken="2023-08-12T05:41:05", phash="ff00ff00ff00ff0f", sharp=48, sha="b2"),
        dict(name="IMG_C.jpg", src="HP", taken="2023-08-12T05:41:30", phash="ff00ff00ff00ff00", sharp=90, sha="b3"),
    ])
    assert run_grouping(conn, Settings()).burst == 1
    assert keeper_name(conn, "mirip-beruntun") == "IMG_A.jpg"
    assert member_count(conn, "mirip-beruntun") == 2


def test_same_camera_sequential_shots_are_burst_not_version(conn_with):
    conn = conn_with([
        dict(name="IMG_A.jpg", src="HP", taken="2023-08-12T05:41:03", phash="ff00ff00ff00ff00", sha="s1"),
        dict(name="IMG_B.jpg", src="HP", taken="2023-08-12T05:41:06", phash="ff00ff00ff00ff03", sha="s2"),
    ])
    r = run_grouping(conn, Settings())
    assert (r.version, r.burst) == (0, 1)
    assert member_count(conn, "mirip-beruntun") == 2


def test_burst_ids_chain_within_folder(conn_with):
    d = "Sumber/HP/DCIM/Camera"
    conn = conn_with([
        dict(name="00001IMG_00001_BURST20230812073015123.jpg", path=d, sha="p1"),
        dict(name="00002IMG_00002_BURST20230812073015123.jpg", path=d, sha="p2"),
        dict(name="00003IMG_00003_BURST20230812073015123_COVER.jpg", path=d, sha="p3"),
        dict(name="IMG_20230812_143022_BURST001.jpg", path=d, sha="q1"),
        dict(name="IMG_20230812_143022_BURST002.jpg", path=d, sha="q2"),
    ])
    assert run_grouping(conn, Settings()).burst == 2
    sizes = conn.execute(
        "select count(*) from group_members m join groups g on g.id = m.group_id "
        "where g.kind='mirip-beruntun' group by g.id order by 1"
    ).fetchall()
    assert [r[0] for r in sizes] == [2, 3]


def test_pathrules():
    assert has_camera_name("DJI_0001.MP4")
    assert is_chat(["WhatsApp", "Media", "WhatsApp Images"], "IMG_1.jpg")
    assert is_chat([], "VID-20230812-WA0007.mp4")
    assert is_trash(["DCIM"], ".trashed-1690000000-IMG_1.jpg")
    assert segments_of("Sumber/HP-Lama/Rinjani/Hari-1/IMG.jpg") == ["Rinjani", "Hari-1"]


@pytest.mark.slow
def test_version_search_scales():
    hashes = np.random.default_rng(0).integers(0, 2**64, size=80_000, dtype=np.uint64)
    start = time.perf_counter()
    find_close_pairs(hashes, 6)
    assert time.perf_counter() - start < 300


def test_stale_decisions_cleared_when_keeper_changes(conn_with):
    conn = conn_with([
        dict(name="IMG_A.jpg", path="Sumber/HP/DCIM", sha="s1", make="Canon"),
        dict(name="IMG-20230101-WA0001.jpg", path="Sumber/HP/WhatsApp", sha="s1"),
    ])
    s = Settings()
    run_grouping(conn, s)
    keeper = conn.execute("select suggested_keep_unit_id from groups").fetchone()[0]
    other = conn.execute(
        "select unit_id from group_members where unit_id != ?", (keeper,)
    ).fetchone()[0]
    record(conn, keeper, "keep")
    record(conn, other, "discard")
    run_grouping(conn, s)  # nothing changed
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 2
    conn.execute("update units set location='archive' where id=?", (other,))
    conn.commit()
    run_grouping(conn, s)  # archive wins: keeper flips to `other`
    assert conn.execute("select suggested_keep_unit_id from groups").fetchone()[0] == other
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 0


def test_date_only_filename_times_do_not_form_bursts(conn_with):
    conn = conn_with([
        dict(name=f"IMG-20230114-WA00{i:02d}.jpg", path="Sumber/HP/WhatsApp/Media/Images", src="HP",
             taken="2023-01-14T00:00:00", date_source="filename", phash="ff00ff00ff00ff00",
             w=1280, h=720, sha=f"w{i}")
        for i in range(3)
    ] + [
        dict(name="IMG_20230812_143022.jpg", src="HP", taken="2023-08-12T14:30:22",
             date_source="filename", phash="00ff00ff00ff00ff", sha="t1"),
        dict(name="IMG_20230812_143024.jpg", src="HP", taken="2023-08-12T14:30:24",
             date_source="filename", phash="00ff00ff00ff00ff", sha="t2"),
    ])
    assert run_grouping(conn, Settings()).burst == 1
    names = {r[0].rsplit("/", 1)[-1] for r in conn.execute(
        "select f.rel_path from group_members m join groups g on g.id = m.group_id "
        "join units u on u.id = m.unit_id join files f on f.id = u.primary_file_id "
        "where g.kind='mirip-beruntun'")}
    assert names == {"IMG_20230812_143022.jpg", "IMG_20230812_143024.jpg"}


def test_version_groups_do_not_chain(conn_with):
    # A~B and B~C are within 6 bits, but A and C are 12 bits apart.
    conn = conn_with([
        dict(name="IMG_A.jpg", phash="0000000000000000", w=4000, h=3000, sha="c1"),
        dict(name="IMG-20230114-WA0001.jpg", phash="000000000000003f", w=1600, h=1200, sha="c2"),
        dict(name="IMG-20230114-WA0002.jpg", phash="0000000000000fff", w=1600, h=1200, sha="c3"),
        # Three mutually close copies stay one group.
        dict(name="IMG_D.jpg", phash="ffffffffffff0000", w=4000, h=3000, sha="d1"),
        dict(name="IMG-20230114-WA0003.jpg", phash="ffffffffffff0003", w=1600, h=1200, sha="d2"),
        dict(name="IMG-20230114-WA0004.jpg", phash="ffffffffffff000c", w=1600, h=1200, sha="d3"),
    ])
    assert run_grouping(conn, Settings()).version == 2
    sizes = conn.execute(
        "select count(*) from group_members m join groups g on g.id = m.group_id "
        "where g.kind='duplikat-versi' group by g.id order by 1"
    ).fetchall()
    assert [r[0] for r in sizes] == [2, 3]
    keepers = {r[0].rsplit("/", 1)[-1] for r in conn.execute(
        "select f.rel_path from groups g join units u on u.id = g.suggested_keep_unit_id "
        "join files f on f.id = u.primary_file_id where g.kind='duplikat-versi'")}
    assert keepers == {"IMG_A.jpg", "IMG_D.jpg"}


def _screen(path, text, size=(1280, 720)):
    """A same-layout 'app screenshot' whose only difference is the text in one panel."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, size[0], 60), fill=(170, 20, 30))
    d.rectangle((40, 100, 900, 600), outline="gray", width=3)
    for i, line in enumerate(text):
        d.rectangle((80, 150 + i * 60, 80 + 40 * len(line), 180 + i * 60), fill="black")
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, quality=90)
    return img


def test_detail_check_splits_same_layout_screens(root, conn_with):
    base = root / "Sumber/HP/WhatsApp"
    a = _screen(base / "IMG-20230114-WA0001.jpg", ["abcdefgh", "abc", "abcdef"])
    _screen(base / "IMG-20230114-WA0002.jpg", ["ab", "abcdefghijk", "abcd"])
    a.resize((640, 360)).save(base / "IMG-20230114-WA0003.jpg", quality=60)  # a real version
    conn = conn_with([
        dict(name=f"IMG-20230114-WA000{i}.jpg", path="Sumber/HP/WhatsApp", phash="05942bfeeaf4ea01",
             w=w, h=h, sha=f"s{i}")
        for i, (w, h) in ((1, (1280, 720)), (2, (1280, 720)), (3, (640, 360)))
    ])
    assert run_grouping(conn, Settings()).version == 1  # pHash alone: one group of 3
    assert member_count(conn, "duplikat-versi") == 3
    assert run_grouping(conn, Settings(), root).version == 1
    names = {r[0].rsplit("/", 1)[-1] for r in conn.execute(
        "select f.rel_path from group_members m join units u on u.id = m.unit_id "
        "join files f on f.id = u.primary_file_id")}
    assert names == {"IMG-20230114-WA0001.jpg", "IMG-20230114-WA0003.jpg"}


def test_detail_check_reuses_stored_distances_on_rescan(root, conn_with):
    base = root / "Sumber/HP/WhatsApp"
    a = _screen(base / "IMG-20230114-WA0001.jpg", ["abcdefgh", "abc", "abcdef"])
    _screen(base / "IMG-20230114-WA0002.jpg", ["ab", "abcdefghijk", "abcd"])
    a.resize((640, 360)).save(base / "IMG-20230114-WA0003.jpg", quality=60)
    conn = conn_with([
        dict(name=f"IMG-20230114-WA000{i}.jpg", path="Sumber/HP/WhatsApp", phash="05942bfeeaf4ea01",
             w=w, h=h, sha=f"s{i}")
        for i, (w, h) in ((1, (1280, 720)), (2, (1280, 720)), (3, (640, 360)))
    ])
    seen = []
    assert run_grouping(conn, Settings(), root, lambda d, t: seen.append((d, t))).version == 1
    assert seen[-1] == (3, 3)  # G10: grouping reports pHash-close pairs done / total
    assert conn.execute("select count(*) from detail_checks").fetchone()[0] == 3
    with conn:  # content no file has any more, and a distance from an older comparison
        conn.execute("insert into detail_checks values('gone-a', 'gone-b', 'zblock-v1-768-32', 0.0)")
        conn.execute("insert into detail_checks values('s1', 's3', 'old-method', 0.5)")
    for f in base.iterdir():
        f.unlink()  # a rescan must not need the pixels again
    assert run_grouping(conn, Settings(), root).version == 1
    assert member_count(conn, "duplikat-versi") == 2
    assert conn.execute("select count(*) from detail_checks").fetchone()[0] == 3  # stale rows dropped


def test_detail_check_refuses_unreadable_files(root, conn_with):
    conn = conn_with([
        dict(name="IMG_1.jpg", phash="f0f0f0f0f0f0f0f0", w=4000, h=3000, sha="u1"),
        dict(name="IMG_2.jpg", phash="f0f0f0f0f0f0f0f0", w=4000, h=3000, sha="u2"),
    ])
    assert run_grouping(conn, Settings(), root).version == 0  # no files on disk to confirm


def test_load_unit_views_filters_by_ids(conn_with):
    from arsipbersih.grouping import load_unit_views

    conn = conn_with([dict(name="a.jpg", sha="aa"), dict(name="b.jpg", sha="bb")])
    ids = [r[0] for r in conn.execute("select id from units order by id")]
    assert [v.unit_id for v in load_unit_views(conn, [ids[0]])] == [ids[0]]
    assert load_unit_views(conn, []) == []
    assert {v.unit_id for v in load_unit_views(conn)} == set(ids)


def test_video_keeper_uses_shared_camera_data_rule(conn_with):
    conn = conn_with([dict(name="clip.mp4", kind="video", w=1280, h=720, duration=30.0),
                      dict(name="VID-20230812-WA0001.mp4", kind="video", w=1280, h=720, duration=30.0)])
    conn.execute("update media_info set has_gps=1 where file_id=(select id from files where rel_path like '%/clip.mp4')")
    units = load_unit_views(conn)
    gps = next(u for u in units if u.filename == "clip.mp4")
    assert choose_keeper_version(units) == gps.unit_id
    conn.execute("update media_info set has_gps=0, qt_datetime='2023-08-12'")
    assert not has_camera_data(next(u for u in load_unit_views(conn) if u.filename.startswith("VID-")))


def _add_sidecar(conn, unit_id, rel, sha):
    from arsipbersih.db import new_id

    conn.execute(
        "insert into files(id, unit_id, rel_path, orig_rel_path, size, mtime_ns, kind, ext,"
        " source_label, sha256, hash_status) values(?,?,?,?,9,0,'sidecar','aae','HP',?,'done')",
        (new_id(), unit_id, rel, rel, sha),
    )
    conn.commit()


def test_identical_sidecars_do_not_group_different_photos(conn_with):
    """Every sidecar is hashed since D-052; only primary files may form exact groups."""
    conn = conn_with([
        dict(name="IMG_1.jpg", path="Sumber/HP/DCIM", sha="p1"),
        dict(name="IMG_2.jpg", path="Sumber/HP/DCIM", sha="p2"),
    ])
    for uid, rel in conn.execute(
        "select u.id, f.rel_path from units u join files f on f.id = u.primary_file_id"
    ).fetchall():
        _add_sidecar(conn, uid, rel.rsplit(".", 1)[0] + ".aae", "same-sidecar")
    run_grouping(conn, Settings())
    assert member_count(conn, "duplikat-persis") == 0
