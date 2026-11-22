"""Latihan AI: training progress, history, held model, revert/resume (Fase 1.6)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Request

from ...ai import autotrain
from ...ai.heads import GROUPS, canonical_head_name, trained_head_dir
from ...ai.store import effective_feedback
from ...ai.train import example_counts
from ...config import load_settings
from ..deps import get_conn, get_root, render
from ..jobs import JobBusy
from ..messages import UserError, explain

router = APIRouter()
MISROUTED_LIMIT = 24


def _misrouted(conn: sqlite3.Connection) -> dict:
    """Photos the owner corrected to "Foto biasa" and then discarded: junk that keeps landing there."""
    ids = [u for u, (g, src) in effective_feedback(conn).items() if g == "lainnya" and src == "koreksi"]
    if not ids:
        return {"total": 0, "items": []}
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        "select d.unit_id, case when f.purged = 0 and f.missing = 0 then f.id end"
        " from decisions d join units u on u.id = d.unit_id left join files f on f.id = u.primary_file_id"
        f" where d.decision = 'discard' and d.unit_id in ({marks}) order by d.decided_at desc",
        ids,
    ).fetchall()
    return {"total": len(rows), "items": [{"unit_id": r[0], "file_id": r[1]} for r in rows[:MISROUTED_LIMIT]]}


def _metrics(root: Path, head: str) -> dict:
    meta = trained_head_dir(root) / f"{head}.json"
    if not meta.is_file():
        return {}
    return json.loads(meta.read_text(encoding="utf-8")).get("holdout_metrics", {})


@router.get("/latihan")
def page(request: Request):
    return render(request, "latihan.html", active="latihan", title="Latihan AI")


@router.get("/api/latihan")
def state(conn: sqlite3.Connection = Depends(get_conn), root: Path = Depends(get_root)):
    settings = load_settings(conn)
    head = canonical_head_name(settings.ai_head)
    history = autotrain.runs(conn)
    active = None
    run = next((r for r in history if r["version"] == head and r["outcome"] == "adopted"), None)
    if run is not None:
        active = {"head": head, "created_at": run["created_at"], "correct": run["correct_new"],
                  "total": run["n_holdout"], "baseline_correct": run["correct_active"],
                  "baseline_head": run["previous_head"]}
    latest = history[0] if history else None
    since = autotrain.effective_examples(conn) - (latest["feedback_mark"] if latest else 0)
    return {
        "active": active,
        "paused": settings.ai_autoadopt_paused,
        "counts": example_counts(conn),
        "groups": list(GROUPS),
        "min_per_group": autotrain.MIN_PER_GROUP,
        "next_in": max(0, settings.ai_retrain_every - since),
        "runs": history,
        "held": latest if latest and latest["outcome"] == "held" else None,
        "misrouted": _misrouted(conn),
        "metrics": _metrics(root, head) if active else {},
    }


@router.get("/api/latihan/latest")
def latest(conn: sqlite3.Connection = Depends(get_conn)):
    return autotrain.latest_run(conn)


def _exclusive(request: Request, fn):
    try:
        with request.app.state.jobs.exclusive():
            return fn()
    except JobBusy as exc:
        raise UserError(explain(exc), 409) from exc
    except LookupError as exc:
        raise UserError("Tidak ada model yang bisa dipakai atau dikembalikan", 404) from exc


@router.post("/api/latihan/revert")
def revert(request: Request, conn: sqlite3.Connection = Depends(get_conn), root: Path = Depends(get_root)):
    return {"moved": _exclusive(request, lambda: autotrain.revert(conn, root))}


@router.post("/api/latihan/adopt/{run_id}")
def adopt(run_id: str, request: Request, conn: sqlite3.Connection = Depends(get_conn),
          root: Path = Depends(get_root)):
    return {"moved": _exclusive(request, lambda: autotrain.adopt_run(conn, root, run_id))}


@router.post("/api/latihan/resume")
def resume(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    autotrain.resume(conn)
    request.app.state.autotrain.poke()
    return {"ok": True}
