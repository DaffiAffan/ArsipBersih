from __future__ import annotations

from arsipbersih.dating.store import set_override
from arsipbersih.report import build_report, device_rows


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
