from __future__ import annotations

import json
import threading

import pytest
from conftest import requires_exiftool

from arsipbersih import pipeline
from arsipbersih.calibrate import suggest_blur_threshold
from arsipbersih.db import open_db
from arsipbersih.pipeline import STAGES, rapikan, run_scan
from arsipbersih.report import build_report, verify


@requires_exiftool
def test_full_scan_rapikan_verify(root, mini_collection):
    s = run_scan(root)
    assert not s.stopped and s.categories["rusak"] == 1 and s.categories["duplikat-persis"] == 1
    seen = []
    r = rapikan(root, progress=seen.append)
    assert r.failed_units == 0
    moves = [p for p in seen if p.stage == "move"]
    assert moves[-1].done == moves[-1].total == r.moved_units  # G13: the job shows units done / total
    assert seen[-1].stage == "xmp"
    conn = open_db(root)
    assert verify(conn, root).ok
    assert (root / "Arsip/2023/2023-08 Rinjani").is_dir()
    assert any((root / "Arsip/Tanpa-Tanggal").rglob("DSC_*"))


@requires_exiftool
def test_second_scan_after_rapikan_is_stable(root, mini_collection):
    run_scan(root)
    rapikan(root)
    conn = open_db(root)
    before = build_report(conn, root)
    s2 = run_scan(root)
    # Moving into Arsip/_review keeps size and mtime: no false "changed" warning (G7).
    assert s2.inventory.changed_kept == 0
    assert not any("changed since the last scan" in w for w in s2.warnings)
    r2 = rapikan(root)
    assert r2.moved_units == 0
    after = build_report(open_db(root), root)
    assert (after.total_media, after.by_location) == (before.total_media, before.by_location)
    (root / "Sumber/x.jpg.partial").write_bytes(b"\xff\xd8\xff")  # mover temp files are not inventoried
    assert run_scan(root).inventory.added == 0


def test_verify_reports_file_deleted_before_rescan(root, mini_collection):
    run_scan(root)
    gone = "Sumber/HP-A/DCIM/Camera/DSC_0042.jpg"
    (root / gone).unlink()
    run_scan(root)
    v = verify(open_db(root), root)
    assert v.ok is False and v.missing == [gone]


def test_stop_then_resume(root, mini_collection):
    stop = threading.Event()

    def cb(p):
        if p.stage == "visual":
            stop.set()

    assert run_scan(root, progress=cb, stop=stop).stopped
    assert not run_scan(root).stopped


def test_scan_survives_corrupt_files(root, mini_collection):
    (root / "Sumber/HP-A/DCIM/zero.mp4").write_bytes(b"")
    s = run_scan(root)
    assert not s.stopped and s.categories.get("rusak", 0) >= 2


def test_suggest_blur_threshold(conn_with):
    conn = conn_with([dict(name=f"IMG_{i}.jpg", make="x", sharp=float(i)) for i in range(1, 101)])
    assert 4.0 <= suggest_blur_threshold(conn, sample=100) <= 7.0


def test_summarize_rapikan_matches_plan(root, conn_with):
    from arsipbersih.pipeline import summarize_rapikan
    from arsipbersih.planner import compute_plans

    conn_with([
        dict(name="IMG_1.jpg", path="Sumber/HP/DCIM", taken="2023-06-01T10:00:00"),
        dict(name="IMG_2.jpg", path="Sumber/HP/DCIM", taken="2023-06-02T10:00:00", category="burem"),
    ])
    conn = open_db(root)
    for n in ("IMG_1.jpg", "IMG_2.jpg"):
        (root / "Sumber/HP/DCIM").mkdir(parents=True, exist_ok=True)
        (root / "Sumber/HP/DCIM" / n).write_bytes(b"x" * 1_000_000)
    compute_plans(conn)
    s = summarize_rapikan(conn, root)
    assert s.archive_units == 1
    assert s.review == {"burem": (1, 1_000_000)}
    assert s.skipped == [] and s.space_ok and not s.scan_done
    conn.close()


def test_stage_order_puts_video_and_ai_after_visual():
    from arsipbersih.pipeline import STAGES

    assert STAGES == ("inventory", "pairing", "hash", "metadata", "visual", "video", "ai",
                      "grouping", "classify", "events", "dates", "plan")


def _last_end(root):
    path = root / ".arsipbersih" / "logs" / "scan-runs.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [x for x in lines if x["event"] == "end"][-1]


@requires_exiftool
def test_scan_writes_run_log(root, mini_collection):
    s = run_scan(root)
    assert s.run.outcome == "completed"
    end = _last_end(root)
    assert [st["name"] for st in end["stages"]] == list(STAGES)
    assert next(st for st in end["stages"] if st["name"] == "hash")["items"] > 0
    assert end["peak_rss_mb"] > 0


def test_paused_scan_logs_paused(root, mini_collection):
    stop = threading.Event()
    stop.set()
    s = run_scan(root, stop=stop)
    assert s.run.outcome == "paused"
    assert _last_end(root)["outcome"] == "paused"


@requires_exiftool
def test_scan_error_logs_error_and_reraises(root, mini_collection, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(pipeline, "run_grouping", boom)
    with pytest.raises(RuntimeError, match="boom"):
        run_scan(root)
    end = _last_end(root)
    assert end["outcome"] == "error" and "boom" in end["error"]


@requires_exiftool
def test_scan_keyboard_interrupt_logs_interrupted(root, mini_collection, monkeypatch):
    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "run_grouping", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_scan(root)
    assert _last_end(root)["outcome"] == "interrupted"
