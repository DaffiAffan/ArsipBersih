from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace

import numpy as np
import pytest
from test_ai_train import DIM, fake_text, prompts, use_test_prompts  # noqa: F401 - fixtures

from arsipbersih.ai import autotrain, heads, store
from arsipbersih.ai.feedback import pin_units
from arsipbersih.ai.heads import GROUPS
from arsipbersih.ai.model import MODEL_NAME
from arsipbersih.config import Settings, load_settings, save_settings
from arsipbersih.db import open_db


@pytest.fixture(autouse=True)
def fake_relabel(monkeypatch):
    real = heads.get_head
    monkeypatch.setattr("arsipbersih.ai.stage.get_head",
                        lambda name, root=None: real(name, root, text_emb_fn=fake_text))


def _vec(rng, g):
    v = np.zeros(DIM, np.float32)
    v[6:] = rng.normal(0, 0.15, DIM - 6)
    v[6 + GROUPS.index(g)] += 1.0
    return v / np.linalg.norm(v)


def make(root, labelled: dict[str, int], untouched: dict[str, int] | None = None, seed=0):
    """Labelled units (owner feedback, pinned like a real touch) + untouched review units."""
    conn = open_db(root)
    rng = np.random.default_rng(seed)
    rows, fb, plain = [], [], []
    for kind, counts in (("l", labelled), ("u", untouched or {})):
        for g, n in counts.items():
            for k in range(n):
                uid = f"{kind}-{g}-{k:03d}"
                fid = "f-" + uid
                conn.execute("insert into units (id, primary_file_id, location) values (?, ?, 'review')", (uid, fid))
                conn.execute("insert into files (id, unit_id, rel_path, kind, missing) values (?, ?, ?, 'photo', 0)",
                             (fid, uid, f"_review/x/{uid}.jpg"))
                rows.append((uid, _vec(rng, g)))
                (fb if kind == "l" else plain).append((uid, g))
    conn.commit()
    store.save_embeddings(conn, MODEL_NAME, rows)
    with conn:
        pin_units(conn, [u for u, _ in fb])
    for uid, g in fb:
        store.add_feedback(conn, uid, g, "koreksi")
    from arsipbersih.ai.stage import relabel_all

    relabel_all(conn, root, Settings())  # zeroshot labels for the active head
    return conn


# grafis too: with two untrained groups the uniform synthetic zero-shot share pushes every
# trained probability under group_min (backlog A2), so nothing could ever win.
LABELLED = {"keuangan": 60, "kertas": 60, "layar": 60, "grafis": 60, "lainnya": 60}


def run(conn, root, **kw):
    return autotrain.train_and_decide(conn, root, load_settings(conn), text_emb_fn=fake_text,
                                      config_path=heads.DEFAULT_PROMPTS, **kw)


def test_not_due_below_threshold_or_one_group(tmp_path):
    conn = make(tmp_path, {"keuangan": 60})
    assert not autotrain.due(conn, Settings())  # one group only
    conn2 = make(tmp_path / "b", LABELLED)
    assert autotrain.due(conn2, Settings())
    run(conn2, tmp_path / "b")
    assert not autotrain.due(conn2, Settings())  # nothing new since the run


def test_better_model_is_adopted(tmp_path):
    conn = make(tmp_path, LABELLED)
    out = run(conn, tmp_path)
    assert out.outcome == "adopted" and out.correct_new > out.correct_active
    assert load_settings(conn).ai_head == out.version
    assert autotrain.latest_run(conn)["outcome"] == "adopted"


def test_small_holdout_is_rejected_and_head_unchanged(tmp_path, monkeypatch):
    conn = make(tmp_path, LABELLED)  # a clearly better model...
    monkeypatch.setattr(autotrain, "MIN_HOLDOUT", 10_000)  # ...judged on too few test photos
    out = run(conn, tmp_path)
    assert out.outcome == "rejected" and out.correct_new > out.correct_active
    assert load_settings(conn).ai_head == "zeroshot"


def test_large_move_is_held_until_adopt_run(tmp_path):
    conn = make(tmp_path, LABELLED, untouched={"keuangan": 80, "lainnya": 20})
    out = run(conn, tmp_path)
    assert out.outcome == "held" and out.would_move >= 50
    assert load_settings(conn).ai_head == "zeroshot"
    autotrain.adopt_run(conn, tmp_path, out.run_id)
    assert load_settings(conn).ai_head == out.version
    cats = dict(conn.execute("select id, primary_category from units where id like 'u-keuangan-%'"))
    assert sum(c == "dokumen-keuangan" for c in cats.values()) >= 70


def test_revert_restores_previous_head_and_pauses(tmp_path):
    conn = make(tmp_path, LABELLED)
    first = run(conn, tmp_path)
    autotrain.revert(conn, tmp_path)
    s = load_settings(conn)
    assert s.ai_head == "zeroshot" and s.ai_autoadopt_paused
    assert autotrain.latest_run(conn)["outcome"] == "reverted" and first.outcome == "adopted"
    assert run(conn, tmp_path).outcome in ("held", "rejected")
    autotrain.resume(conn)
    assert not load_settings(conn).ai_autoadopt_paused


def test_pinned_units_never_move_on_adopt(tmp_path):
    conn = make(tmp_path, LABELLED, untouched={"keuangan": 10})
    with conn:
        pin_units(conn, ["u-keuangan-000"])
    before = conn.execute("select primary_category from units where id='u-keuangan-000'").fetchone()[0]
    out = run(conn, tmp_path)
    assert out.outcome == "adopted"
    assert conn.execute("select primary_category from units where id='u-keuangan-000'").fetchone()[0] == before
    assert conn.execute("select primary_category from units where id='u-keuangan-001'").fetchone()[0] == "dokumen-keuangan"


def test_guard_wraps_adoption_only(tmp_path):
    entered = []

    @contextmanager
    def guard():
        entered.append(1)
        yield

    conn = make(tmp_path, {"keuangan": 40, "lainnya": 40})
    run(conn, tmp_path, guard=guard)  # rejected: no adoption, no guard
    assert entered == []
    conn2 = make(tmp_path / "b", LABELLED)
    run(conn2, tmp_path / "b", guard=guard)
    assert entered == [1]


def test_paused_holds_a_better_model(tmp_path):
    conn = make(tmp_path, LABELLED)
    save_settings(conn, replace(load_settings(conn), ai_autoadopt_paused=True))
    assert run(conn, tmp_path).outcome == "held"



@pytest.mark.parametrize("new,active", [
    ((40, 50, None), (40, 50, None)),   # not more correct
    ((45, 50, 0.5), (40, 50, 1.0)),     # more correct, but finds fewer ID cards
])
def test_not_better_is_rejected(tmp_path, monkeypatch, new, active):
    from arsipbersih.ai.train import HeadScore

    conn = make(tmp_path, LABELLED)
    monkeypatch.setattr(autotrain, "evaluate_head", lambda conn, root, head, ids, **kw:
                        HeadScore(*(active if head == "zeroshot" else new)))
    assert run(conn, tmp_path).outcome == "rejected"
    assert load_settings(conn).ai_head == "zeroshot"
