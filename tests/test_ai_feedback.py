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
