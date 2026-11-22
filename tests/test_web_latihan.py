from __future__ import annotations

import threading

from arsipbersih.ai.autotrain import RunOutcome
from arsipbersih.web.autotrain import AutoTrainer
from arsipbersih.web.jobs import JobBusy, JobRunner


def _outcome():
    return RunOutcome("r", "trained-v1", "adopted", 10, 5, 30, 2, 2)


def test_poke_runs_once_and_coalesces(tmp_path):
    calls, gate, started = [], threading.Event(), threading.Event()

    def fake_run(conn, root, settings, *, guard):
        calls.append(1)
        started.set()
        gate.wait(5)
        return _outcome()

    t = AutoTrainer(tmp_path, JobRunner(), run=fake_run, is_due=lambda conn, s: True, retry_s=0.01)
    t.poke()
    assert started.wait(5)
    t.poke(); t.poke(); t.poke()  # while the first run waits: one more check, not three
    gate.set()
    assert t.wait(5)
    assert len(calls) == 2 and t.last.outcome == "adopted"


def test_not_due_does_not_run(tmp_path):
    calls = []
    t = AutoTrainer(tmp_path, JobRunner(), run=lambda *a, **k: calls.append(1),
                    is_due=lambda conn, s: False)
    t.poke()
    assert t.wait(5) and calls == []


def test_autotrainer_defers_adoption_while_job_runs(tmp_path):
    jobs, gate = JobRunner(), threading.Event()
    jobs.start("apply", "Terapkan", lambda r, s: gate.wait(5) and None)
    attempts = []

    def fake_run(conn, root, settings, *, guard):
        attempts.append(1)
        with guard():  # waits while the apply job runs; training is not repeated
            assert not jobs.busy()
            return _outcome()

    t = AutoTrainer(tmp_path, jobs, run=fake_run, is_due=lambda conn, s: True, retry_s=0.05)
    t.poke()
    threading.Timer(0.3, gate.set).start()
    assert t.wait(5)
    assert attempts == [1] and t.last is not None


def test_errors_never_escape(tmp_path):
    def boom(*a, **k):
        raise RuntimeError("x")

    t = AutoTrainer(tmp_path, JobRunner(), run=boom, is_due=lambda conn, s: True)
    t.poke()
    assert t.wait(5) and t.last is None


def test_api_latihan_shape_without_runs(web):
    r = web.get("/api/latihan")
    assert r.status_code == 200
    d = r.json()
    assert d["active"] is None and d["runs"] == [] and d["held"] is None and d["paused"] is False
    assert d["min_per_group"] == 30 and set(d["counts"]) >= {"identitas", "lainnya"}
    assert d["misrouted"] == {"total": 0, "items": []}
    assert web.get("/api/latihan/latest").json() is None


def test_revert_without_model_is_404_and_busy_is_409(web):
    assert web.post("/api/latihan/revert").status_code == 404
    gate = threading.Event()
    web.app_ref.state.jobs.start("apply", "Terapkan", lambda r, s: gate.wait(5) and None)
    try:
        assert web.post("/api/latihan/revert").status_code == 409
    finally:
        gate.set()
        web.app_ref.state.jobs.wait()


def test_decision_endpoint_pokes_autotrainer(web, monkeypatch):
    pokes = []
    monkeypatch.setattr(web.app_ref.state.autotrain, "poke", lambda: pokes.append(1))
    web.post("/api/review/decision", json={"unit_id": "nope", "decision": "keep"})  # 404: no poke
    assert pokes == []
    from arsipbersih.db import new_id, open_db

    conn = open_db(web.app_ref.state.root)
    uid = new_id()
    conn.execute("insert into units(id, location, primary_category) values(?, 'review', 'burem')", (uid,))
    conn.commit(); conn.close()
    assert web.post("/api/review/decision", json={"unit_id": uid, "decision": "keep"}).status_code == 200
    assert pokes == [1]


def test_latihan_page_renders_with_sidebar_entry(web):
    r = web.get("/latihan")
    assert r.status_code == 200 and "Latihan AI" in r.text
    assert 'href="/latihan" aria-current="page"' in r.text
