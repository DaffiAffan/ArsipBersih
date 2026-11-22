"""Background retraining (Fase 1.6, D-045): train, compare on the same holdout, adopt or hold."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import numpy as np

from ..classify import reclassify_units
from ..config import Settings, load_settings, save_settings
from ..db import new_id
from .feedback import touched_units
from .heads import GROUP_TO_CATEGORY, canonical_head_name
from .model import MODEL_NAME
from .stage import relabel_all
from .store import effective_feedback, latest_labels, load_embeddings
from .train import _video_units, evaluate_head, example_counts, predict_groups, train_head

MIN_PER_GROUP = 30
MIN_HOLDOUT = 20
HOLD_MOVE_FRACTION = 0.05
HOLD_MOVE_MIN = 50


@dataclass
class RunOutcome:
    run_id: str
    version: str | None
    outcome: str  # adopted | rejected | skipped | held
    correct_new: int | None
    correct_active: int | None
    n_holdout: int
    moved: int
    would_move: int


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def effective_examples(conn: sqlite3.Connection) -> int:
    """Units with an embedding and effective feedback, videos excluded (what training can use)."""
    ids, _ = load_embeddings(conn, MODEL_NAME)
    fb, videos = effective_feedback(conn), _video_units(conn)
    return sum(1 for u in ids if u in fb and u not in videos)


def _last_mark(conn: sqlite3.Connection) -> int:
    row = conn.execute("select feedback_mark from ai_training_runs order by rowid desc limit 1").fetchone()
    return row[0] if row else 0


def due(conn: sqlite3.Connection, settings: Settings) -> bool:
    if effective_examples(conn) - _last_mark(conn) < settings.ai_retrain_every:
        return False
    return sum(1 for n in example_counts(conn).values() if n >= MIN_PER_GROUP) >= 2


def _untouched_review_ids(conn: sqlite3.Connection) -> list[str]:
    touched = touched_units(conn)
    return [r[0] for r in conn.execute("select id from units where location in ('source','review')")
            if r[0] not in touched]


def adopt(conn: sqlite3.Connection, root: Path, settings: Settings, head: str) -> int:
    """Make ``head`` active: relabel from stored embeddings, then reclassify source/review units.
    Pinned units keep their label (ai_flags_for), so only untouched ones can move."""
    relabel_all(conn, root, settings, head)
    settings = replace(settings, ai_head=canonical_head_name(head))
    save_settings(conn, settings)
    ids = [r[0] for r in conn.execute("select id from units where location in ('source','review')")]
    before = dict(conn.execute("select id, primary_category from units where location in ('source','review')"))
    after = reclassify_units(conn, settings, ids)
    return sum(1 for u, cat in after.items() if before.get(u) != cat)


def _record(conn, *, version, previous, counts, n_holdout, new, act, outcome, moved, would_move, mark) -> str:
    run_id = new_id()
    with conn:
        conn.execute(
            "insert into ai_training_runs (id, created_at, version, previous_head, n_examples, n_holdout,"
            " correct_new, correct_active, identitas_recall_new, identitas_recall_active, outcome, moved,"
            " would_move, feedback_mark) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, _now(), version, previous, json.dumps(counts), n_holdout,
             new.correct if new else None, act.correct if act else None,
             new.identitas_recall if new else None, act.identitas_recall if act else None,
             outcome, moved, would_move, mark),
        )
    return run_id


def train_and_decide(
    conn: sqlite3.Connection,
    root: Path,
    settings: Settings,
    *,
    guard: Callable[[], AbstractContextManager] = nullcontext,
    text_emb_fn: Callable[[list[str]], np.ndarray] | None = None,
    config_path: Path | None = None,
) -> RunOutcome:
    active = canonical_head_name(settings.ai_head)
    mark = effective_examples(conn)
    res = train_head(conn, root, min_per_group=MIN_PER_GROUP, text_emb_fn=text_emb_fn, config_path=config_path)
    common = dict(previous=active, counts=res.n_examples, n_holdout=res.n_holdout, mark=mark)
    if not res.version:
        rid = _record(conn, version=None, new=None, act=None, outcome="skipped", moved=0, would_move=0, **common)
        return RunOutcome(rid, None, "skipped", None, None, res.n_holdout, 0, 0)
    new = evaluate_head(conn, root, res.version, res.holdout_ids, text_emb_fn=text_emb_fn)
    act = evaluate_head(conn, root, active, res.holdout_ids, text_emb_fn=text_emb_fn)
    better = (
        res.n_holdout >= MIN_HOLDOUT
        and new.correct > act.correct
        and (new.identitas_recall is None or act.identitas_recall is None
             or new.identitas_recall >= act.identitas_recall)
    )
    would_move, moved = 0, 0
    if not better:
        outcome = "rejected"
    else:
        untouched = _untouched_review_ids(conn)
        old = latest_labels(conn, active)
        preds = predict_groups(conn, root, res.version, untouched, text_emb_fn=text_emb_fn)
        for u, g in preds.items():
            cat = GROUP_TO_CATEGORY.get(g)
            if cat is not None and cat != GROUP_TO_CATEGORY.get(old.get(u, ("lainnya",))[0]):
                would_move += 1
        too_many = would_move >= HOLD_MOVE_MIN and would_move > HOLD_MOVE_FRACTION * len(untouched)
        if settings.ai_autoadopt_paused or too_many:
            outcome = "held"
        else:
            with guard():
                moved = adopt(conn, root, settings, res.version)
            outcome = "adopted"
    rid = _record(conn, version=res.version, new=new, act=act, outcome=outcome, moved=moved,
                  would_move=would_move, **common)
    return RunOutcome(rid, res.version, outcome, new.correct, act.correct, res.n_holdout, moved, would_move)


def adopt_run(conn: sqlite3.Connection, root: Path, run_id: str) -> int:
    """The owner's "Pakai" on a held model."""
    row = conn.execute("select version, outcome from ai_training_runs where id=?", (run_id,)).fetchone()
    if row is None or row[1] != "held":
        raise LookupError(run_id)
    settings = load_settings(conn)
    previous = canonical_head_name(settings.ai_head)  # what "Kembalikan" goes back to
    moved = adopt(conn, root, settings, row[0])
    with conn:
        conn.execute("update ai_training_runs set outcome='adopted', moved=?, previous_head=? where id=?",
                     (moved, previous, run_id))
    return moved


def revert(conn: sqlite3.Connection, root: Path) -> int:
    """Back to the head before the latest adopted model; pause automatic adoption."""
    row = conn.execute(
        "select id, previous_head from ai_training_runs where outcome='adopted' order by rowid desc limit 1"
    ).fetchone()
    if row is None:
        raise LookupError("no adopted model")
    settings = load_settings(conn)
    moved = adopt(conn, root, settings, row[1])
    save_settings(conn, replace(load_settings(conn), ai_autoadopt_paused=True))
    with conn:
        conn.execute("update ai_training_runs set outcome='reverted', moved=? where id=?", (moved, row[0]))
    return moved


def resume(conn: sqlite3.Connection) -> None:
    save_settings(conn, replace(load_settings(conn), ai_autoadopt_paused=False))


def runs(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute("select * from ai_training_runs order by rowid desc limit ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["n_examples"] = json.loads(d["n_examples"])
        out.append(d)
    return out


def latest_run(conn: sqlite3.Connection) -> dict | None:
    got = runs(conn, 1)
    return got[0] if got else None
