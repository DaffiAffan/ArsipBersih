"""Background retraining (Fase 1.6, D-045): train, compare on the same holdout, adopt or hold."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import numpy as np

from ..classify import CATEGORY_PRIORITY, reclassify_units
from ..config import Settings, load_settings, save_settings_keys
from ..db import new_id
from ..grouping import load_unit_views
from .feedback import touched_units
from .heads import GROUP_TO_CATEGORY, canonical_head_name, get_head
from .model import MODEL_NAME
from .stage import relabel_all, unit_facts
from .store import effective_feedback, latest_labels, load_embeddings
from .train import _video_units, evaluate_head, example_counts, train_head

log = logging.getLogger(__name__)

MIN_PER_GROUP = 30
MIN_HOLDOUT = 20
HOLD_MOVE_FRACTION = 0.05
HOLD_MOVE_MIN = 50
_CHUNK = 2000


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


def _embedded_ids(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("select unit_id from ai_embeddings where model = ?", (MODEL_NAME,))}


def effective_examples(conn: sqlite3.Connection) -> int:
    """Units with an embedding and effective feedback, videos excluded (what training can use)."""
    embedded, fb, videos = _embedded_ids(conn), effective_feedback(conn), _video_units(conn)
    return sum(1 for u in fb if u in embedded and u not in videos)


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


def _set(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute("insert into settings(key, value) values(?, ?)"
                 " on conflict(key) do update set value = excluded.value", (key, json.dumps(value)))


def adopt(conn: sqlite3.Connection, root: Path, head: str,
          then: Callable[[sqlite3.Connection, int], None] | None = None) -> int:
    """Make ``head`` active. Labels are relabelled first (stored per head: harmless if we stop
    there). Then ONE write transaction, taken before choosing units: the untouched set, the
    reclassify, the switch of ai_head and ``then`` (the run row), so a unit the owner opens
    meanwhile cannot be moved. Only ai_head is written, so settings changed meanwhile stay.
    Pinned units keep their label (ai_flags_for), so only untouched units can move."""
    head = canonical_head_name(head)
    relabel_all(conn, root, load_settings(conn), head)
    if conn.in_transaction:  # commit one the caller left open; BEGIN inside it would raise
        conn.commit()
    conn.execute("begin immediate")
    try:
        # Touched units are never reclassified on a model change (spec 4.2 step 3): not even a
        # non-AI rule may move them here and drop their unapplied decision.
        untouched = set(_untouched_review_ids(conn))
        rows = conn.execute("select id, primary_category from units where location in ('source','review')").fetchall()
        before = {r[0]: r[1] for r in rows if r[0] in untouched}
        settings = replace(load_settings(conn), ai_head=head)
        after = reclassify_units(conn, settings, list(before), commit=False)
        moved = sum(1 for u, cat in after.items() if before.get(u) != cat)
        _set(conn, "ai_head", head)
        if then is not None:
            then(conn, moved)
    except BaseException:
        conn.rollback()
        raise
    conn.commit()
    return moved


def _record(conn, *, version, previous, counts, n_holdout, new, act, outcome, moved, would_move, mark,
            commit: bool = True) -> str:
    run_id = new_id()
    with (conn if commit else nullcontext()):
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


def _would_move(conn: sqlite3.Connection, root: Path, settings: Settings, head_name: str,
                text_emb_fn=None) -> tuple[int, int]:
    """(units that would move into an AI category, untouched units with an embedding), with the
    unit facts relabel_all uses and the category priority run_classify applies."""
    embedded = _embedded_ids(conn)
    ids = [u for u in _untouched_review_ids(conn) if u in embedded]
    views = {v.unit_id: v for v in load_unit_views(conn, ids)} if ids else {}
    ids = [u for u in ids if u in views]
    if not ids:
        return 0, 0
    current = dict(conn.execute("select id, primary_category from units where location in ('source','review')"))
    old = latest_labels(conn, canonical_head_name(settings.ai_head))
    rank = {c: i for i, c in enumerate(CATEGORY_PRIORITY)}
    head = get_head(head_name, root, text_emb_fn=text_emb_fn)
    count = 0
    for start in range(0, len(ids), _CHUNK):
        got, mat = load_embeddings(conn, MODEL_NAME, ids[start:start + _CHUNK])
        for u, (g, _, _) in zip(got, head.predict(mat, [unit_facts(views[u]) for u in got])):
            new_cat = GROUP_TO_CATEGORY.get(g)
            cur = current.get(u)
            if views[u].kind == "video" or new_cat is None or cur == new_cat:
                continue
            old_cat = GROUP_TO_CATEGORY.get(old.get(u, ("lainnya",))[0])
            # it moves when nothing ranks above it, or what ranks above is the old AI flag
            if cur is None or cur == old_cat or rank.get(new_cat, 99) < rank.get(cur, 99):
                count += 1
    return count, len(ids)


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
    try:
        res = train_head(conn, root, min_per_group=MIN_PER_GROUP, text_emb_fn=text_emb_fn,
                         config_path=config_path)
        common = dict(previous=active, counts=res.n_examples, n_holdout=res.n_holdout, mark=mark)
        if not res.version:
            rid = _record(conn, version=None, new=None, act=None, outcome="skipped", moved=0,
                          would_move=0, **common)
            return RunOutcome(rid, None, "skipped", None, None, res.n_holdout, 0, 0)
        new = evaluate_head(conn, root, res.version, res.holdout_ids, text_emb_fn=text_emb_fn)
        act = evaluate_head(conn, root, active, res.holdout_ids, text_emb_fn=text_emb_fn)
    except Exception:  # noqa: BLE001 - recorded with its mark: the next try waits for new examples
        log.exception("background training failed")
        rid = _record(conn, version=None, previous=active, counts={}, n_holdout=0, new=None, act=None,
                      outcome="skipped", moved=0, would_move=0, mark=mark)
        return RunOutcome(rid, None, "skipped", None, None, 0, 0, 0)
    better = (
        res.n_holdout >= MIN_HOLDOUT
        and new.correct > act.correct
        and (new.identitas_recall is None or act.identitas_recall is None
             or new.identitas_recall >= act.identitas_recall)
    )
    rec = dict(version=res.version, new=new, act=act, **common)
    if not better:
        rid = _record(conn, outcome="rejected", moved=0, would_move=0, **rec)
        return RunOutcome(rid, res.version, "rejected", new.correct, act.correct, res.n_holdout, 0, 0)
    with guard():
        # Re-read under the lock: the owner may have pressed Kembalikan or Pakai, changed a
        # setting, or scanned the next phone while this waited; the hold rule sees that too.
        now = load_settings(conn)
        would_move, untouched = _would_move(conn, root, now, res.version, text_emb_fn)
        too_many = would_move >= HOLD_MOVE_MIN and would_move > HOLD_MOVE_FRACTION * untouched
        if too_many or now.ai_autoadopt_paused or canonical_head_name(now.ai_head) != active:
            rid = _record(conn, outcome="held", moved=0, would_move=would_move, **rec)
            return RunOutcome(rid, res.version, "held", new.correct, act.correct, res.n_holdout, 0, would_move)
        box: dict = {}

        def then(c: sqlite3.Connection, moved: int) -> None:
            box["rid"] = _record(c, outcome="adopted", moved=moved, would_move=would_move, commit=False, **rec)

        moved = adopt(conn, root, res.version, then)
    return RunOutcome(box["rid"], res.version, "adopted", new.correct, act.correct, res.n_holdout, moved,
                      would_move)


def adopt_run(conn: sqlite3.Connection, root: Path, run_id: str) -> int:
    """The owner's "Pakai" on a held model."""
    row = conn.execute("select version, outcome from ai_training_runs where id=?", (run_id,)).fetchone()
    if row is None or row[1] != "held":
        raise LookupError(run_id)
    previous = canonical_head_name(load_settings(conn).ai_head)  # what "Kembalikan" goes back to

    def then(c: sqlite3.Connection, moved: int) -> None:
        c.execute("update ai_training_runs set outcome='adopted', moved=?, previous_head=? where id=?",
                  (moved, previous, run_id))

    return adopt(conn, root, row[0], then)


def revert(conn: sqlite3.Connection, root: Path) -> int:
    """Back to the head before the latest adopted model, and pause automatic adoption. Refused
    when the active head is no longer that model (changed elsewhere, e.g. classify --head)."""
    row = conn.execute(
        "select id, version, previous_head from ai_training_runs where outcome='adopted'"
        " order by rowid desc limit 1"
    ).fetchone()
    if row is None or canonical_head_name(load_settings(conn).ai_head) != row[1]:
        raise LookupError("no adopted model to go back from")

    def then(c: sqlite3.Connection, moved: int) -> None:
        _set(c, "ai_autoadopt_paused", True)
        c.execute("update ai_training_runs set outcome='reverted', moved=? where id=?", (moved, row[0]))

    return adopt(conn, root, row[2], then)


def resume(conn: sqlite3.Connection) -> None:
    save_settings_keys(conn, replace(load_settings(conn), ai_autoadopt_paused=False), ["ai_autoadopt_paused"])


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
