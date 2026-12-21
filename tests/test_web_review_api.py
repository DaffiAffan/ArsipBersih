from __future__ import annotations

import os
import threading

import pytest

from arsipbersih.db import new_id, open_db


def _add_unit(conn, root, rel, *, location, category=None, seen=0):
    uid, fid = new_id(), new_id()
    p = root / rel
    os.makedirs(p.parent, exist_ok=True)
    p.write_bytes(b"x" * 10)
    conn.execute(
        "insert into units(id, primary_file_id, location, primary_category, planned_archive_dir, seen)"
        " values(?,?,?,?,?,?)",
        (uid, fid, location, category, "Arsip/2024/2024-01", seen),
    )
    conn.execute(
        "insert into files(id, unit_id, rel_path, orig_rel_path, size, kind, ext, source_label)"
        " values(?,?,?,?,?,?,?,?)",
        (fid, uid, rel, rel, 10, "photo", "jpg", "HP"),
    )
    conn.commit()
    return uid


@pytest.fixture
def review_units(root):
    def make(n, category="burem", seen=()):
        conn = open_db(root)
        try:
            return [
                _add_unit(conn, root, f"_review/{category}/HP/IMG_{i}.jpg", location="review",
                          category=category, seen=1 if i in seen else 0)
                for i in range(n)
            ]
        finally:
            conn.close()

    return make


def _db_row(root, uid):
    conn = open_db(root)
    try:
        return conn.execute("select location from units where id=?", (uid,)).fetchone()[0]
    finally:
        conn.close()


def test_grid_apply_never_discards_unseen(web, root, review_units):
    a, b, c = review_units(3, seen={0})
    assert web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"}).status_code == 200
    assert web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"}).status_code == 200
    r = web.get("/api/review/apply/burem").json()
    assert (r["keep"], r["discard"], r["unseen"]) == (1, 1, 1)
    assert r["text"] == "1 dibuang, 1 disimpan · 1 belum diputuskan (tetap di review)"
    assert web.post("/api/review/apply/burem", json={"keep": 1, "discard": 1}).status_code == 202
    state = web.app_ref.state.jobs.wait()
    assert state.status == "done", state.error
    assert _db_row(root, a) == "trash"
    assert _db_row(root, b) == "archive"
    assert _db_row(root, c) == "review"
    assert (root / "_review/burem/HP/IMG_2.jpg").exists()


def test_seen_undecided_counts_as_remaining(web, root, review_units):
    a, b, c = review_units(3)
    assert web.post("/api/review/seen", json={"unit_ids": [a, b]}).status_code == 200
    assert web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"}).status_code == 200
    cats = {c_["category"]: c_ for c_ in web.get("/api/review/categories").json()}
    assert cats["burem"]["done"] == 1
    text = web.get("/api/review/apply/burem").json()["text"]
    assert "1 dibuang" in text and "tetap di review" in text


def test_decision_null_clears(web, root, review_units):
    (u,) = review_units(1)
    web.post("/api/review/decision", json={"unit_id": u, "decision": "discard"})
    conn = open_db(root)
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 1
    assert web.post("/api/review/decision", json={"unit_id": u, "decision": None}).status_code == 200
    assert conn.execute("select count(*) from decisions").fetchone()[0] == 0
    conn.close()
    r = web.post("/api/review/decision", json={"unit_id": "nope", "decision": "keep"})
    assert r.status_code == 404
    assert web.post("/api/review/decision", json={"unit_id": u, "decision": "x"}).status_code == 400


def test_seen_rejects_huge_batches(web, review_units, root):
    assert web.post("/api/review/seen", json={"unit_ids": ["x"] * 1001}).status_code == 400
    (u,) = review_units(1)
    assert web.post("/api/review/seen", json={"unit_ids": [u]}).status_code == 200
    conn = open_db(root)
    assert conn.execute("select seen from units where id=?", (u,)).fetchone()[0] == 1
    conn.close()


def _decisions(root):
    conn = open_db(root)
    try:
        return dict(conn.execute("select unit_id, decision from decisions where applied=0").fetchall())
    finally:
        conn.close()


def test_bulk_discard_records_only_undecided(web, root, review_units):
    a, b, c = review_units(3, category="kiriman-chat")
    assert web.post("/api/review/decision", json={"unit_id": a, "decision": "keep"}).status_code == 200
    r = web.post("/api/review/decisions", json={"unit_ids": [a, b, c], "decision": "discard"})
    assert r.status_code == 200
    assert r.json()["recorded"] == 2 and sorted(r.json()["unit_ids"]) == sorted([b, c])
    assert _decisions(root) == {a: "keep", b: "discard", c: "discard"}


def test_bulk_discard_skips_group_categories(web, root, review_units):
    (grid_unit,) = review_units(1, category="kiriman-chat")
    (group_unit,) = review_units(1, category="duplikat-persis")
    r = web.post("/api/review/decisions", json={"unit_ids": [grid_unit, group_unit], "decision": "discard"})
    assert r.json()["recorded"] == 1
    assert _decisions(root) == {grid_unit: "discard"}


def test_bulk_discard_validation(web, root, review_units):
    (a,) = review_units(1, category="kiriman-chat")
    r = web.post("/api/review/decisions", json={"unit_ids": ["x"] * 501, "decision": "discard"})
    assert r.status_code == 400
    assert "Maksimal 500 item per permintaan" in r.text
    assert web.post("/api/review/decisions", json={"unit_ids": [a], "decision": "keep"}).status_code == 400
    assert web.post("/api/review/decisions", json={"unit_ids": [a]}).status_code in (400, 422)
    assert web.post("/api/review/decisions", json={"unit_ids": [a], "decision": "discard"},
                    headers={"X-ArsipBersih": ""}).status_code == 403
    assert _decisions(root) == {}


def test_apply_conflicts_while_job_running(web, review_units):
    (u,) = review_units(1)
    web.post("/api/review/decision", json={"unit_id": u, "decision": "keep"})
    gate = threading.Event()
    web.app_ref.state.jobs.start("scan", "Scan", lambda report, stop: gate.wait(10))
    try:
        r = web.post("/api/review/apply/burem", json={"keep": 1, "discard": 0})
        assert r.status_code == 409
        assert "Masih ada proses yang berjalan" in r.json()["detail"]
    finally:
        gate.set()
        web.app_ref.state.jobs.wait()


def test_apply_validation(web, review_units):
    body = {"keep": 0, "discard": 0}
    assert web.post("/api/review/apply/nope", json=body).status_code == 400
    assert web.get("/api/review/apply/nope").status_code == 400
    r = web.post("/api/review/apply/burem", json=body)
    assert r.status_code == 400
    assert r.json()["detail"] == "Belum ada keputusan untuk diterapkan"


def test_apply_refuses_changed_counts(web, root, review_units):
    a, b = review_units(2, seen={0, 1})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
    r = web.post("/api/review/apply/burem", json={"keep": 0, "discard": 2})
    assert r.status_code == 409
    assert r.json()["detail"] == "Jumlah berubah sejak kamu konfirmasi. Muat ulang, lalu periksa lagi."
    assert web.get("/api/job").json()["status"] == "idle"
    assert _db_row(root, a) == "review"
    assert _db_row(root, b) == "review"
    assert (root / "_review/burem/HP/IMG_0.jpg").exists()
    assert (root / "_review/burem/HP/IMG_1.jpg").exists()


def test_apply_requires_valid_body(web, review_units):
    (u,) = review_units(1, seen={0})
    assert web.post("/api/review/apply/burem").status_code == 422
    assert web.post("/api/review/apply/burem", json={"keep": 0}).status_code == 422
    assert web.post("/api/review/apply/burem", json={"keep": -1, "discard": 1}).status_code == 422
    assert web.post("/api/review/apply/burem", json={"keep": "0", "discard": 1}).status_code == 422


def test_query_param_validation(web):
    assert web.get("/api/review/grid/burem?sort=zzz").status_code == 400
    assert web.get("/api/review/grid/burem?offset=-1").status_code == 400
    assert web.get("/api/review/grid/duplikat-persis").status_code == 400
    assert web.get("/api/review/groups/burem").status_code == 400
    assert web.get("/api/review/groups/duplikat-persis?page=0").status_code == 400
    assert web.get("/api/review/group/nope").status_code == 404
    assert web.get("/api/review/unit/nope").status_code == 404
    assert web.get("/api/review/categories").status_code == 200
    assert web.get("/api/review/grid/burem?sort=date").json()["total"] == 0


def test_accept_page_records_suggestions(web, root):
    conn = open_db(root)
    keeper = _add_unit(conn, root, "Arsip/2024/2024-01/K.jpg", location="archive")
    other = _add_unit(conn, root, "_review/duplikat-persis/HP/O.jpg", location="review")
    gid = new_id()
    conn.execute("insert into groups(id, kind, suggested_keep_unit_id) values(?,?,?)",
                 (gid, "duplikat-persis", keeper))
    conn.executemany("insert into group_members(group_id, unit_id) values(?,?)",
                     [(gid, keeper), (gid, other)])
    conn.commit()
    conn.close()
    assert web.post("/api/review/accept", json={"group_ids": [gid]}).json()["recorded"] == 2
    assert web.get("/api/review/apply/duplikat-persis").json()["text"] == "1 disimpan, 1 dibuang"
    assert web.get(f"/api/review/group/{gid}").status_code == 200


def test_apply_job_rechecks_counts_inside_job(web, root, review_units):
    from arsipbersih.web.routes.review import _apply_job

    a, b = review_units(2, seen={0, 1})
    # Route check would pass with (0, 2); state then changes before the job runs.
    web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
    web.app_ref.state.jobs.start("apply", "Apply Blur", _apply_job(root, "burem", 0, 2))
    state = web.app_ref.state.jobs.wait()
    assert state.status == "failed"
    assert "Jumlah berubah sejak kamu konfirmasi. Muat ulang, lalu periksa lagi." in state.error
    assert _db_row(root, a) == "review"
    assert _db_row(root, b) == "review"
    assert (root / "_review/burem/HP/IMG_0.jpg").exists()
    assert (root / "_review/burem/HP/IMG_1.jpg").exists()


def test_unseen_snapshot_does_not_skip_when_items_become_seen(web, review_units):
    ids = review_units(5)
    order = web.get("/api/review/grid/burem/order?view=unseen").json()
    assert order["total"] == 5 and set(order["unit_ids"]) == set(ids)
    first = order["unit_ids"][:2]
    web.post("/api/review/seen", json={"unit_ids": first})
    rest = web.post("/api/review/grid/burem/items", json={"unit_ids": order["unit_ids"][2:]}).json()
    assert [i["unit_id"] for i in rest["items"]] == order["unit_ids"][2:]
    again = web.get("/api/review/grid/burem/order?view=unseen").json()
    assert again["total"] == 3


def test_keep_view_and_items_skip_units_no_longer_in_category(web, review_units):
    a, b, c = review_units(3)
    web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
    assert web.get("/api/review/grid/burem/order?view=keep").json()["unit_ids"] == [b]
    items = web.post("/api/review/grid/burem/items", json={"unit_ids": [a, "nope", c]}).json()["items"]
    assert [i["unit_id"] for i in items] == [a, c]


def test_grid_items_rejects_oversized_and_bad_view(web, review_units):
    review_units(1)
    assert web.post("/api/review/grid/burem/items", json={"unit_ids": ["x"] * 501}).status_code == 400
    assert web.get("/api/review/grid/burem/order?view=semua").status_code == 400


def test_grid_items_carry_the_primary_file_name(web, review_units):
    a, b = review_units(2)
    items = web.post("/api/review/grid/burem/items", json={"unit_ids": [a, b]}).json()["items"]
    assert [i["name"] for i in items] == ["IMG_0.jpg", "IMG_1.jpg"]
    page = web.get("/api/review/grid/burem").json()["items"]
    assert sorted(i["name"] for i in page) == ["IMG_0.jpg", "IMG_1.jpg"]


# --- AI guesses (Fase 1.5) ---------------------------------------------------------------


def _label(root, uid, grp, sub, prob, head="zeroshot"):
    from arsipbersih.ai.store import save_labels

    conn = open_db(root)
    try:
        save_labels(conn, head, "v1", [(uid, grp, sub, prob)])
    finally:
        conn.close()


def _feedback(root):
    conn = open_db(root)
    try:
        return [tuple(r) for r in conn.execute("select unit_id, grp, source from ai_feedback order by rowid")]
    finally:
        conn.close()


def test_ai_group_correction_moves_unit_category(web, root, review_units):
    a, other = review_units(2, category="download-meme")
    conn = open_db(root)
    conn.execute(
        "insert into flags(id, unit_id, category, score, reason) values(?,?,?,?,?)",
        (new_id(), other, "download-meme", None, "berasal dari folder unduhan"),
    )
    conn.commit()
    conn.close()
    _label(root, a, "grafis", None, 0.8)
    r = web.post("/api/review/ai-group", json={"unit_id": a, "grp": "keuangan"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["primary_category"] == "dokumen-keuangan"
    assert body["ai"]["source"] == "koreksi" and body["ai"]["grp"] == "keuangan"
    assert _feedback(root) == [(a, "keuangan", "koreksi")]
    assert web.get("/api/review/grid/download-meme/order").json()["unit_ids"] == [other]
    assert web.get("/api/review/grid/dokumen-keuangan/order").json()["unit_ids"] == [a]
    # no file moved, the other unit untouched
    assert (root / "_review/download-meme/HP/IMG_0.jpg").exists()
    assert _db_row(root, a) == "review"
    conn = open_db(root)
    try:
        assert conn.execute("select primary_category from units where id=?", (other,)).fetchone()[0] == "download-meme"
        assert [tuple(x) for x in conn.execute("select category, reason from flags where unit_id=?", (other,))] == [
            ("download-meme", "berasal dari folder unduhan")]
    finally:
        conn.close()
    # "Foto biasa" removes the AI flag; nothing else flags the unit
    r = web.post("/api/review/ai-group", json={"unit_id": a, "grp": "lainnya"})
    assert r.status_code == 200
    assert r.json()["primary_category"] is None


def test_ai_group_rejects_unknown_group(web, root, review_units):
    (a,) = review_units(1, category="screenshot")
    assert web.post("/api/review/ai-group", json={"unit_id": a, "grp": "kucing"}).status_code == 400
    assert web.post("/api/review/ai-group", json={"unit_id": "nope", "grp": "layar"}).status_code == 404
    assert web.post("/api/review/ai-group", json={"unit_id": a, "grp": "layar"},
                    headers={"X-ArsipBersih": ""}).status_code == 403
    assert _feedback(root) == []
    gate = threading.Event()
    web.app_ref.state.jobs.start("scan", "Scan", lambda report, stop: gate.wait(10))
    try:
        r = web.post("/api/review/ai-group", json={"unit_id": a, "grp": "layar"})
        assert r.status_code == 409
    finally:
        gate.set()
        web.app_ref.state.jobs.wait()
    assert _feedback(root) == []


def test_single_decision_in_ai_category_records_confirmation(web, root, review_units):
    # D-043: a single Keep or Delete confirms the AI label that put the unit there
    doc, doc2, nolabel = review_units(3, category="dokumen-keuangan")
    (blur,) = review_units(1, category="burem")
    _label(root, doc, "keuangan", "struk", 0.9)
    _label(root, doc2, "keuangan", "struk", 0.9)
    for uid, d in ((doc, "keep"), (doc2, "discard"), (nolabel, "keep"), (blur, "keep")):
        assert web.post("/api/review/decision", json={"unit_id": uid, "decision": d}).status_code == 200
    assert sorted(_feedback(root)) == sorted([(doc, "keuangan", "konfirmasi"), (doc2, "keuangan", "konfirmasi")])


def test_grid_order_ai_doubt(web, root, review_units):
    a, b, c, d = review_units(4, category="dokumen-keuangan")
    _label(root, a, "keuangan", "struk", 0.95)  # 0.25 from 0.7
    _label(root, b, "keuangan", "struk", 0.72)  # 0.02 from 0.7
    _label(root, c, "identitas", "KTP", 0.96)  # 0.01 from 0.95
    r = web.get("/api/review/grid/dokumen-keuangan/order?sort=ai_doubt")
    assert r.status_code == 200
    assert r.json()["unit_ids"] == [c, b, a, d]
    assert web.get("/api/review/grid/dokumen-keuangan/order?sort=ragu").status_code == 400


def test_unit_detail_has_ai_guess(web, root, review_units):
    a, b = review_units(2, category="dokumen-keuangan")
    _label(root, a, "keuangan", "struk", 0.91)
    ai = web.get(f"/api/review/unit/{a}").json()["ai"]
    assert ai == {"grp": "keuangan", "sub": "struk", "prob": 0.91, "source": "ai", "label": "Keuangan"}
    assert web.get(f"/api/review/unit/{b}").json()["ai"] is None
    web.post("/api/review/ai-group", json={"unit_id": a, "grp": "kertas"})
    ai = web.get(f"/api/review/unit/{a}").json()["ai"]
    assert ai == {"grp": "kertas", "sub": None, "prob": None, "source": "koreksi", "label": "Kertas & catatan"}


def test_bulk_discard_skips_identity_documents(web, root, review_units):
    (ident,) = review_units(1, category="dokumen-identitas")
    (money,) = review_units(1, category="dokumen-keuangan")
    r = web.post("/api/review/decisions", json={"unit_ids": [ident, money], "decision": "discard"})
    assert r.json()["recorded"] == 1
    assert _decisions(root) == {money: "discard"}


def _unit_state(root, uid):
    conn = open_db(root)
    try:
        seen = conn.execute("select seen from units where id=?", (uid,)).fetchone()[0]
        d = conn.execute("select decision from decisions where unit_id=?", (uid,)).fetchone()
        return seen, d[0] if d else None
    finally:
        conn.close()


def test_ai_group_move_resets_seen_so_apply_does_not_discard(web, root, review_units):
    (a,) = review_units(1, category="download-meme", seen={0})
    r = web.post("/api/review/ai-group", json={"unit_id": a, "grp": "identitas"})
    assert r.json()["primary_category"] == "dokumen-identitas"
    assert _unit_state(root, a) == (0, None)
    p = web.get("/api/review/apply/dokumen-identitas").json()
    assert (p["keep"], p["discard"], p["unseen"]) == (0, 0, 1)


def test_ai_group_move_clears_pending_discard_keeps_keep(web, root, review_units):
    a, b = review_units(2, category="download-meme")
    web.post("/api/review/decisions", json={"unit_ids": [a], "decision": "discard"})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
    web.post("/api/review/ai-group", json={"unit_id": a, "grp": "identitas"})
    web.post("/api/review/ai-group", json={"unit_id": b, "grp": "identitas"})
    assert _unit_state(root, a) == (0, None)
    assert _unit_state(root, b) == (0, "keep")
    p = web.get("/api/review/apply/dokumen-identitas").json()
    assert (p["keep"], p["discard"], p["unseen"]) == (1, 0, 1)


def test_ai_group_same_category_leaves_seen_and_decision(web, root, review_units):
    (a,) = review_units(1, category="dokumen-keuangan", seen={0})
    _label(root, a, "keuangan", "struk", 0.9)
    web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"})
    r = web.post("/api/review/ai-group", json={"unit_id": a, "grp": "keuangan"})
    assert r.json()["primary_category"] == "dokumen-keuangan"
    assert _unit_state(root, a) == (1, "discard")


def test_apply_refuses_when_units_swapped_with_equal_counts(web, root, review_units):
    a, b = review_units(2, seen={0, 1})
    web.post("/api/review/decision", json={"unit_id": a, "decision": "keep"})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "discard"})
    pv = web.get("/api/review/apply/burem").json()
    assert (pv["keep"], pv["discard"]) == (1, 1) and pv["fingerprint"]
    # Another tab swaps the two decisions: same counts, different units.
    web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
    r = web.post("/api/review/apply/burem",
                 json={"keep": 1, "discard": 1, "fingerprint": pv["fingerprint"]})
    assert r.status_code == 409
    assert "Isi yang akan diterapkan berubah sejak dilihat" in r.json()["detail"]
    assert _db_row(root, a) == "review" and _db_row(root, b) == "review"


def test_apply_proceeds_when_fingerprint_matches(web, root, review_units):
    a, b = review_units(2, seen={0, 1})
    web.post("/api/review/decision", json={"unit_id": a, "decision": "keep"})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "discard"})
    pv = web.get("/api/review/apply/burem").json()
    r = web.post("/api/review/apply/burem",
                 json={"keep": 1, "discard": 1, "fingerprint": pv["fingerprint"]})
    assert r.status_code == 202
    assert web.app_ref.state.jobs.wait().status == "done"
    assert _db_row(root, a) == "archive" and _db_row(root, b) == "trash"


def test_apply_category_rejects_changed_lists_before_moving(web, root, review_units):
    from arsipbersih.decisions import ApplyContentChanged, apply_category, preview_apply

    a, b = review_units(2, seen={0, 1})
    web.post("/api/review/decision", json={"unit_id": a, "decision": "keep"})
    conn = open_db(root)
    try:
        fp = preview_apply(conn, "burem").fingerprint
        # Decision changes after the route check, before apply_category builds its lists.
        web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"})
        web.post("/api/review/decision", json={"unit_id": b, "decision": "keep"})
        with pytest.raises(ApplyContentChanged):
            apply_category(conn, root, "burem", fp)
    finally:
        conn.close()
    assert _db_row(root, a) == "review" and _db_row(root, b) == "review"
    assert (root / "_review/burem/HP/IMG_0.jpg").exists()


def _video_unit(root, name, category=None):
    conn = open_db(root)
    try:
        uid = _add_unit(conn, root, f"_review/{category or 'x'}/HP/{name}", location="review", category=category)
        conn.execute("update files set kind='video', ext='mp4' where unit_id=?", (uid,))
        conn.commit()
        return uid
    finally:
        conn.close()


def test_unit_detail_has_clip_relations(web, root):
    parent, clip = _video_unit(root, "VID_full.mp4"), _video_unit(root, "VID_cut.mp4")
    conn = open_db(root)
    conn.execute(
        "insert into video_clips(id, clip_unit_id, parent_unit_id, offset_s, created_at) values(?,?,?,?,?)",
        (new_id(), clip, parent, 45.0, "2024-01-01T00:00:00"),
    )
    conn.commit()
    conn.close()
    c = web.get(f"/api/review/unit/{clip}").json()["clips"]
    assert c["parent"] == {"unit_id": parent, "name": "VID_full.mp4", "offset_s": 45.0} and c["children"] == []
    p = web.get(f"/api/review/unit/{parent}").json()["clips"]
    assert p["parent"] is None and [x["unit_id"] for x in p["children"]] == [clip]


def test_video_ai_group_rejects_document_groups(web, root):
    v = _video_unit(root, "VID_a.mp4")
    assert web.post("/api/review/ai-group", json={"unit_id": v, "grp": "keuangan"}).status_code == 400
    assert web.post("/api/review/ai-group", json={"unit_id": v, "grp": "grafis"}).status_code == 200


def test_video_correction_to_lainnya_removes_flag(web, root):
    v = _video_unit(root, "VID_b.mp4", category="download-meme")
    _label(root, v, "grafis", None, 0.8)
    r = web.post("/api/review/ai-group", json={"unit_id": v, "grp": "lainnya"})
    assert r.status_code == 200 and r.json()["primary_category"] is None
    assert r.json()["ai"]["label"] == "Video biasa"  # toast and "Dikoreksi: ..." text
    assert web.get(f"/api/review/unit/{v}").json()["ai"]["label"] == "Video biasa"


def test_categories_carry_group_and_short_label(web, review_units):
    review_units(1, category="burem")
    review_units(1, category="dokumen-keuangan")
    review_units(1, category="duplikat-persis")
    cats = web.get("/api/review/categories").json()
    fin = next(c for c in cats if c["category"] == "dokumen-keuangan")
    assert (fin["group"], fin["group_title"], fin["short_label"]) == ("dokumen", "Dokumen", "Keuangan")
    from arsipbersih.web.labels import CATEGORY_GROUPS

    order = [c for _, _, cs in CATEGORY_GROUPS for c in cs]
    got = [c["category"] for c in cats]
    assert got == sorted(got, key=order.index)


def test_grid_order_views_follow_four_states(web, root, review_units):
    a, b, c, d = review_units(4, seen={1})
    web.post("/api/review/decision", json={"unit_id": c, "decision": "keep"})
    web.post("/api/review/decision", json={"unit_id": d, "decision": "discard"})
    for view, want in (("unseen", a), ("seen", b), ("keep", c), ("discard", d)):
        r = web.get(f"/api/review/grid/burem/order?view={view}").json()
        assert r["unit_ids"] == [want], view
    assert web.get("/api/review/grid/burem/order?view=bogus").status_code == 400


def test_bulk_discard_returns_ids_and_clear_restores_only_those(web, root, review_units):
    a, b, c = review_units(3, category="kiriman-chat")
    web.post("/api/review/decision", json={"unit_id": a, "decision": "keep"})
    web.post("/api/review/decision", json={"unit_id": b, "decision": "discard"})
    r = web.post("/api/review/decisions", json={"unit_ids": [a, b, c], "decision": "discard"}).json()
    assert r["unit_ids"] == [c] and r["recorded"] == 1
    r = web.post("/api/review/decisions/clear", json={"unit_ids": [c]}).json()
    assert r == {"cleared": 1}
    conn = open_db(root)
    try:
        assert dict(conn.execute("select unit_id, decision from decisions").fetchall()) == {a: "keep", b: "discard"}
        conn.execute("update decisions set applied=1 where unit_id=?", (a,))
        conn.commit()
    finally:
        conn.close()
    assert web.post("/api/review/decisions/clear", json={"unit_ids": [a]}).json() == {"cleared": 0}


def test_grid_order_rejects_bad_filters(web, review_units):
    review_units(1)
    base = "/api/review/grid/burem/order?"
    for q in ("kind=x", "sort=x", "from=2023-13", "from=2023-07&to=2023-06", "undated=1&from=2023-01"):
        assert web.get(base + q).status_code == 400, q
    assert web.get(base + "kind=video&from=2023-01&to=2023-12").status_code == 200
    assert web.get(base + "undated=1").json()["total"] == 1
    assert web.get(base + "from=2023-01").json()["total"] == 0


def test_grid_order_accepts_old_date_sort(web, review_units):
    review_units(2)
    r = web.get("/api/review/grid/burem/order?sort=date")
    assert r.status_code == 200 and r.json()["total"] == 2
    assert web.get("/api/review/grid/burem/order?sort=newest").status_code == 200
    assert web.get("/api/review/grid/burem/order?sort=oldest").status_code == 200


def test_grid_years_endpoint(web, review_units):
    review_units(2)
    r = web.get("/api/review/grid/burem/years")
    assert r.status_code == 200
    assert r.json() == {"years": [], "undated": 2}
    assert web.get("/api/review/grid/nope/years").status_code == 400


def test_decision_refuses_applied_units(web, root, review_units):
    (a,) = review_units(1)

    assert web.post("/api/review/decision", json={"unit_id": a, "decision": "discard"}).status_code == 200
    conn = open_db(root)
    try:
        with conn:
            conn.execute("update decisions set applied=1 where unit_id=?", (a,))
    finally:
        conn.close()
    for d in (None, "keep"):
        r = web.post("/api/review/decision", json={"unit_id": a, "decision": d})
        assert r.status_code == 409, d
    conn = open_db(root)
    try:
        row = conn.execute("select decision, applied from decisions where unit_id=?", (a,)).fetchone()
    finally:
        conn.close()
    assert tuple(row) == ("discard", 1)
