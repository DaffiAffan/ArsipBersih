import itertools
import json

from arsipbersih.runlog import LOG_NAME, RunRecord, ScanRun, StageTime, format_run, process_tree_rss

MB = 2**20


def _log_lines(root):
    path = root / ".arsipbersih" / "logs" / LOG_NAME
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _clock(*values):
    it = iter(values)
    return lambda: next(it)


def test_run_writes_start_and_end_lines(tmp_path):
    # clock calls: start, begin(inventory), begin(hash), finish
    run = ScanRun(tmp_path, 2, sample_s=None, clock=_clock(0.0, 1.0, 4.0, 10.0), memory=lambda: MB)
    run.start()
    run.begin("inventory")
    run.count("inventory", 5, 10)
    run.begin("hash")
    rec = run.finish("completed")
    lines = _log_lines(tmp_path)
    assert len(lines) == 2
    start, end = lines
    assert start["event"] == "start" and end["event"] == "end"
    assert start["run_id"] == end["run_id"]
    assert end["stages"] == [
        {"name": "inventory", "seconds": 3.0, "items": 10},
        {"name": "hash", "seconds": 6.0, "items": None},
    ]
    assert end["outcome"] == "completed"
    assert rec.total_s == 10.0


def test_peak_is_max_sample(tmp_path):
    values = iter([100 * MB, 300 * MB, 200 * MB])
    run = ScanRun(tmp_path, 1, sample_s=None, clock=itertools.count().__next__, memory=lambda: next(values))
    run.start()
    run.sample_now()
    rec = run.finish("completed")
    assert rec.peak_rss_bytes == 300 * MB
    assert _log_lines(tmp_path)[-1]["peak_rss_mb"] == 300.0


def test_finish_twice_returns_same_record(tmp_path):
    run = ScanRun(tmp_path, 1, sample_s=None, clock=itertools.count().__next__, memory=lambda: MB)
    run.start()
    first = run.finish("completed")
    second = run.finish("error", "late")
    assert first is second
    assert len(_log_lines(tmp_path)) == 2


def test_unwritable_log_dir_does_not_raise(tmp_path):
    (tmp_path / ".arsipbersih").mkdir()
    (tmp_path / ".arsipbersih" / "logs").write_text("not a directory")
    run = ScanRun(tmp_path, 1, sample_s=None, clock=itertools.count().__next__, memory=lambda: MB)
    run.start()
    rec = run.finish("completed")
    assert rec.outcome == "completed"


def test_process_tree_rss_positive():
    assert process_tree_rss() > 0


def _rec(total, stages, peak):
    return RunRecord("r", "a", "b", "completed", None, total, peak, 1, stages)


def test_format_run():
    rec = _rec(3723, [StageTime("hash", 100, 1), StageTime("visual", 2400, 1)], int(1.5 * 2**30))
    assert format_run(rec) == "Scan took 1h 02m 03s; slowest stage: visual (40m 00s); peak RAM: 1.5 GB"
    assert format_run(_rec(3723, rec.stages, None)).endswith("peak RAM: unknown")
    assert format_run(_rec(725, rec.stages, None)).startswith("Scan took 12m 05s;")


def test_sampler_thread_stops_after_finish(tmp_path):
    import threading

    run = ScanRun(tmp_path, 1, sample_s=0.01, memory=lambda: MB)
    run.start()
    names = [t for t in threading.enumerate() if t.name == "scan-run-sampler"]
    assert names
    run.finish("completed")
    assert not any(t.is_alive() for t in names)
