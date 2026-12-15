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
from arsipbersih.config import Settings, load_settings, save_settings, write_setting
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
    from arsipbersih.classify import run_classify

    run_classify(conn, Settings())  # categories as the last scan left them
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


# --- review fixes -----------------------------------------------------------------------------

def _guard_that(action):
    @contextmanager
    def guard():
        action()
        yield
    return guard


def test_revert_during_training_is_not_undone(tmp_path):
    conn = make(tmp_path, LABELLED)

    def owner_pauses():  # e.g. "Kembalikan" finished while the model was training
        c = open_db(tmp_path)
        save_settings(c, replace(load_settings(c), ai_autoadopt_paused=True, blur_threshold=7.0))
        c.close()

    out = run(conn, tmp_path, guard=_guard_that(owner_pauses))
    s = load_settings(conn)
    assert out.outcome == "held" and s.ai_head == "zeroshot" and s.ai_autoadopt_paused


def test_head_changed_during_training_is_not_overwritten(tmp_path):
    conn = make(tmp_path, LABELLED)

    def owner_switches():
        c = open_db(tmp_path)
        save_settings(c, replace(load_settings(c), ai_head="trained-v99"))
        c.close()

    out = run(conn, tmp_path, guard=_guard_that(owner_switches))
    assert out.outcome == "held" and load_settings(conn).ai_head == "trained-v99"


def test_adoption_keeps_other_settings_changed_meanwhile(tmp_path):
    conn = make(tmp_path, LABELLED)

    def owner_tunes():
        c = open_db(tmp_path)
        save_settings(c, replace(load_settings(c), blur_threshold=7.0))
        c.close()

    out = run(conn, tmp_path, guard=_guard_that(owner_tunes))
    s = load_settings(conn)
    assert out.outcome == "adopted" and s.blur_threshold == 7.0


def test_failed_reclassify_leaves_head_unchanged(tmp_path, monkeypatch):
    conn = make(tmp_path, LABELLED)

    def boom(*a, **k):
        raise RuntimeError("disk")

    monkeypatch.setattr(autotrain, "reclassify_units", boom)
    with pytest.raises(RuntimeError):
        run(conn, tmp_path)
    assert load_settings(conn).ai_head == "zeroshot"


def test_training_error_is_recorded_and_not_retried_at_once(tmp_path, monkeypatch):
    conn = make(tmp_path, LABELLED)

    def boom(*a, **k):
        raise ValueError("head file missing")

    monkeypatch.setattr(autotrain, "train_head", boom)
    out = run(conn, tmp_path)
    assert out.outcome == "skipped" and not autotrain.due(conn, Settings())


def test_adopts_with_two_untrained_groups(tmp_path):
    # the owner's real situation: no identitas and no grafis examples yet (backlog A2)
    conn = make(tmp_path, {"keuangan": 60, "kertas": 60, "layar": 60, "lainnya": 60})
    assert run(conn, tmp_path).outcome == "adopted"


def test_would_move_matches_moved(tmp_path):
    conn = make(tmp_path, LABELLED, untouched={"keuangan": 80, "lainnya": 20})
    out = run(conn, tmp_path)
    assert out.outcome == "held"
    assert autotrain.adopt_run(conn, tmp_path, out.run_id) == out.would_move


def test_revert_refuses_when_head_changed_elsewhere(tmp_path):
    conn = make(tmp_path, LABELLED)
    assert run(conn, tmp_path).outcome == "adopted"
    save_settings(conn, replace(load_settings(conn), ai_head="zeroshot"))  # e.g. CLI classify --head
    with pytest.raises(LookupError):
        autotrain.revert(conn, tmp_path)


# --- final review fixes ---------------------------------------------------------------------

def _add_untouched(conn, root, g, n, seed=7):
    from arsipbersih.ai.stage import relabel_all

    rng = np.random.default_rng(seed)
    rows = []
    for k in range(n):
        uid = f"late-{g}-{k:03d}"
        conn.execute("insert into units (id, primary_file_id, location) values (?, ?, 'source')", (uid, "f-" + uid))
        conn.execute("insert into files (id, unit_id, rel_path, kind, missing) values (?, ?, ?, 'photo', 0)",
                     ("f-" + uid, uid, f"Sumber/HP-2/{uid}.jpg"))
        rows.append((uid, _vec(rng, g)))
    conn.commit()
    store.save_embeddings(conn, MODEL_NAME, rows)
    relabel_all(conn, root, load_settings(conn), unit_ids=[u for u, _ in rows])


def test_hold_rule_rechecked_after_waiting_for_a_scan(tmp_path):
    conn = make(tmp_path, LABELLED)

    def next_phone_scanned():  # a scan finished while adoption waited for the job lock
        c = open_db(tmp_path)
        _add_untouched(c, tmp_path, "keuangan", 80)
        c.close()

    out = run(conn, tmp_path, guard=_guard_that(next_phone_scanned))
    assert out.outcome == "held" and out.would_move >= 50
    assert load_settings(conn).ai_head == "zeroshot"


def test_adopt_never_reclassifies_touched_units(tmp_path):
    conn = make(tmp_path, LABELLED)
    uid = "l-keuangan-000"  # touched (pinned); a stale category with an unapplied Buang
    conn.execute("update units set primary_category='burem', seen=1 where id=?", (uid,))
    conn.execute("insert into decisions (unit_id, decision, decided_at, applied) values (?, 'discard', 'x', 0)", (uid,))
    conn.commit()
    assert run(conn, tmp_path).outcome == "adopted"
    assert tuple(conn.execute("select primary_category, seen from units where id=?", (uid,)).fetchone()) == ("burem", 1)
    assert conn.execute("select decision from decisions where unit_id=?", (uid,)).fetchone()[0] == "discard"


def test_due_does_not_load_embedding_vectors(tmp_path, monkeypatch):
    conn = make(tmp_path, {"keuangan": 60})

    def boom(*a, **k):
        raise AssertionError("loaded the whole embedding matrix")

    monkeypatch.setattr("arsipbersih.ai.train.load_embeddings", boom)
    assert not autotrain.due(conn, Settings())


def test_adopt_reads_touched_units_inside_write_lock(tmp_path, monkeypatch):
    import sqlite3

    conn = make(tmp_path, LABELLED)
    seen = []
    real = autotrain.touched_units

    def spy(c):
        other = open_db(tmp_path)
        other.execute("pragma busy_timeout = 0")
        try:
            other.execute("insert into settings(key, value) values('probe', '1')")
            other.commit()
            blocked = False
        except sqlite3.OperationalError:
            blocked = True
        finally:
            other.close()
        seen.append((c.in_transaction, blocked))
        return real(c)

    monkeypatch.setattr("arsipbersih.ai.autotrain.touched_units", spy)
    autotrain.adopt(conn, tmp_path, "zeroshot")
    assert seen[-1] == (True, True)


def test_resume_writes_only_pause_flag(tmp_path, monkeypatch):
    conn = make(tmp_path, {"keuangan": 40, "lainnya": 40})
    write_setting(conn, "ai_autoadopt_paused", True)
    conn.commit()
    real = autotrain.load_settings

    def stale_then_adopt(c):
        s = real(c)  # read first, then an adoption lands before resume writes
        write_setting(c, "ai_head", "trained-v9")
        c.commit()
        return s

    monkeypatch.setattr("arsipbersih.ai.autotrain.load_settings", stale_then_adopt)
    autotrain.resume(conn)
    monkeypatch.undo()
    s = load_settings(conn)
    assert s.ai_autoadopt_paused is False
    assert s.ai_head == "trained-v9"


def test_adopt_rolls_back_when_then_raises(tmp_path):
    conn = make(tmp_path, LABELLED, untouched={"keuangan": 10})
    cats = lambda: dict(conn.execute("select id, primary_category from units"))  # noqa: E731
    write_setting(conn, "ai_head", "trained-v9")  # something adopt would overwrite
    conn.commit()
    before = cats()

    def then(c, moved):
        raise RuntimeError("run row failed")

    with pytest.raises(RuntimeError):
        autotrain.adopt(conn, tmp_path, "zeroshot", then)
    assert cats() == before
    assert load_settings(conn).ai_head == "trained-v9"
