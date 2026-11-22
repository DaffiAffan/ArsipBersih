from __future__ import annotations

from dataclasses import replace

import pytest

from arsipbersih.ai import store
from arsipbersih.ai.feedback import pinned_heads
from arsipbersih.classify import run_classify
from arsipbersih.config import Settings, load_settings, save_settings
from arsipbersih.decisions import correct_group, mark_seen, record, record_bulk_discard

GROUP_OF = {"screenshot": "layar", "dokumen-keuangan": "keuangan", "download-meme": "grafis"}


@pytest.fixture
def review_db_ai(conn_with):
    """Review units in an AI category, put there by a zeroshot label."""

    def make(category, n=3, grp=None):
        rows = [dict(name=f"IMG_{i}.jpg", path=f"_review/{category}/HP", loc="review",
                     make="samsung", sharp=80, luma=120, std=50) for i in range(n)]
        conn = conn_with(rows)
        ids = [r[0] for r in conn.execute(
            "select u.id from units u join files f on f.id=u.primary_file_id order by f.rel_path")]
        store.save_labels(conn, "zeroshot", "v1", [(u, grp or GROUP_OF[category], None, 0.9) for u in ids])
        run_classify(conn, Settings())
        assert {r[0] for r in conn.execute("select primary_category from units")} == {category}
        return conn, tuple(ids)

    return make


def _set_head(conn, head):
    save_settings(conn, replace(load_settings(conn), ai_head=head))


def test_mark_seen_record_bulk_and_correction_pin_units(review_db_ai):
    conn, (a, b, c, d) = review_db_ai("screenshot", n=4)
    mark_seen(conn, [a])
    record(conn, b, "discard")
    record_bulk_discard(conn, [c])
    correct_group(conn, load_settings(conn), d, "lainnya")
    pins = pinned_heads(conn)
    assert set(pins) == {a, b, c, d}
    assert set(pins.values()) == {"zeroshot"}


def test_pin_is_kept_on_second_touch(review_db_ai):
    conn, (a,) = review_db_ai("screenshot", n=1)
    mark_seen(conn, [a])
    _set_head(conn, "trained-v1")
    record(conn, a, "keep")
    assert pinned_heads(conn)[a] == "zeroshot"


def test_mark_seen_ignores_unknown_unit_id(review_db_ai):
    conn, (a,) = review_db_ai("screenshot", n=1)
    mark_seen(conn, [a, "missing-id"])
    assert set(pinned_heads(conn)) == {a}
    assert conn.execute("select seen from units where id=?", (a,)).fetchone()[0] == 1


# --- confirmations (Task 2, D-043/D-046) ------------------------------------------------------

from arsipbersih.ai.feedback import backfill  # noqa: E402
from arsipbersih.ai.store import effective_feedback  # noqa: E402
from arsipbersih.decisions import clear, clear_unapplied  # noqa: E402


def _konfirmasi(conn, uid=None):
    sql = "select count(*) from ai_feedback where source='konfirmasi'"
    return conn.execute(sql + (" and unit_id=?" if uid else ""), (uid,) if uid else ()).fetchone()[0]


def test_single_discard_in_ai_category_confirms_label_group(review_db_ai):
    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    record(conn, a, "discard")
    assert effective_feedback(conn)[a] == ("keuangan", "konfirmasi")


def test_bulk_discard_never_confirms(review_db_ai):
    conn, ids = review_db_ai("download-meme", n=3)
    record_bulk_discard(conn, list(ids))
    assert effective_feedback(conn) == {}


def test_rule_only_category_is_not_confirmed(review_db_ai):
    # the folder name makes these screenshots by rule; the AI says "Foto biasa"
    conn, (a,) = review_db_ai("screenshot", n=1, grp="lainnya")
    record(conn, a, "keep")
    assert a not in effective_feedback(conn)


def test_correction_still_wins_over_later_confirmation(review_db_ai):
    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    correct_group(conn, load_settings(conn), a, "kertas")
    record(conn, a, "keep")
    assert effective_feedback(conn)[a] == ("kertas", "koreksi")


def test_clear_withdraws_unapplied_confirmation(review_db_ai):
    conn, (a, b) = review_db_ai("dokumen-keuangan", n=2)
    record(conn, a, "keep")
    record(conn, b, "discard")
    clear(conn, a)
    clear_unapplied(conn, [b])
    assert effective_feedback(conn) == {}


def test_keep_discard_keep_leaves_one_row(review_db_ai):
    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    for d in ("keep", "discard", "keep"):
        record(conn, a, d)
    assert _konfirmasi(conn, a) == 1


def test_confirmation_uses_pinned_label_after_head_change(review_db_ai):
    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    mark_seen(conn, [a])
    store.save_labels(conn, "trained-v1", "v1", [(a, "lainnya", None, 0.9)])
    _set_head(conn, "trained-v1")
    record(conn, a, "discard")
    assert effective_feedback(conn)[a] == ("keuangan", "konfirmasi")


def test_backfill_skips_old_bulk_and_is_idempotent(review_db_ai):
    conn, (a, b, c) = review_db_ai("dokumen-keuangan", n=3)
    conn.executemany(
        "insert into decisions (unit_id, decision, decided_at, applied) values (?, 'discard', ?, 0)",
        [(a, "2026-11-19T10:00:00"), (b, "2026-11-19T10:00:00"), (c, "2026-11-19T10:05:00")],
    )
    store.add_feedback(conn, c, "keuangan", "konfirmasi")
    store.add_feedback(conn, c, "keuangan", "konfirmasi")
    conn.execute("delete from settings where key='fase16_backfill_done'")  # as on an older collection
    conn.commit()
    backfill(conn)
    backfill(conn)
    assert set(effective_feedback(conn)) == {c} and _konfirmasi(conn) == 1
    assert set(pinned_heads(conn)) == {a, b, c}


def test_ai_guess_shows_pinned_label(review_db_ai):
    from arsipbersih.web.queries import ai_guess

    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    mark_seen(conn, [a])
    store.save_labels(conn, "trained-v1", "v1", [(a, "lainnya", None, 0.9)])
    _set_head(conn, "trained-v1")
    assert ai_guess(conn, a)["grp"] == "keuangan"


def test_upgrade_from_v5_runs_backfill(tmp_path):
    from arsipbersih.db import open_db

    conn = open_db(tmp_path)
    conn.execute("insert into units(id, location, seen) values('u1', 'review', 1)")
    conn.execute("delete from settings where key='fase16_backfill_done'")
    conn.execute("pragma user_version=5")
    conn.commit()
    conn.close()
    conn = open_db(tmp_path)  # what classify/train-head/serve/scan all do first
    assert set(pinned_heads(conn)) == {"u1"}


def test_clear_after_apply_keeps_confirmation(review_db_ai):
    conn, (a,) = review_db_ai("dokumen-keuangan", n=1)
    record(conn, a, "keep")
    conn.execute("update decisions set applied=1 where unit_id=?", (a,))
    conn.commit()
    clear(conn, a)
    assert effective_feedback(conn)[a] == ("keuangan", "konfirmasi")


def test_failed_backfill_is_retried_on_next_open(tmp_path, monkeypatch):
    from arsipbersih.ai import feedback
    from arsipbersih.db import open_db

    conn = open_db(tmp_path)
    conn.execute("insert into units(id, location, seen) values('u1', 'review', 1)")
    conn.execute("delete from settings where key='fase16_backfill_done'")
    conn.execute("pragma user_version=5")
    conn.commit(); conn.close()
    real = feedback.backfill
    monkeypatch.setattr(feedback, "backfill", lambda c: (_ for _ in ()).throw(RuntimeError("locked")))
    try:
        open_db(tmp_path).close()
    except RuntimeError:
        pass
    monkeypatch.setattr(feedback, "backfill", real)
    conn = open_db(tmp_path)
    assert set(pinned_heads(conn)) == {"u1"}
