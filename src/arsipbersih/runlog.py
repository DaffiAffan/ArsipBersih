"""Per-scan run log: stage timings and peak memory, appended to a JSONL file.

Logging must never break or slow a scan: every write or sampling failure is
caught and reported through `logging`.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psutil

log = logging.getLogger(__name__)

LOG_NAME = "scan-runs.jsonl"
_MB = 2**20


@dataclass
class StageTime:
    name: str
    seconds: float
    items: int | None


@dataclass
class RunRecord:
    run_id: str
    started_at: str
    ended_at: str
    outcome: str
    error: str | None
    total_s: float
    peak_rss_bytes: int | None
    workers: int
    stages: list[StageTime] = field(default_factory=list)


def process_tree_rss() -> int:
    """RSS of this process plus all descendants (workers, ExifTool, ffmpeg)."""
    me = psutil.Process()
    total = 0
    try:
        procs = [me, *me.children(recursive=True)]
    except psutil.Error:
        procs = [me]
    for p in procs:
        try:
            total += p.memory_info().rss
        except (psutil.Error, OSError):
            continue  # child vanished or access denied mid-iteration
    return total


class ScanRun:
    def __init__(
        self,
        root: Path,
        workers: int,
        *,
        sample_s: float | None = 2.0,
        clock: Callable[[], float] = time.monotonic,
        memory: Callable[[], int] | None = process_tree_rss,
    ) -> None:
        self._path = Path(root) / ".arsipbersih" / "logs" / LOG_NAME
        self._workers = workers
        self._sample_s = sample_s
        self._clock = clock
        self._memory = memory
        self._run_id = uuid.uuid4().hex[:12]
        self._started_at = ""
        self._t0 = 0.0
        self._stage: str | None = None
        self._stage_t0 = 0.0
        self._stages: list[StageTime] = []
        self._items: dict[str, int] = {}
        self._peak: int | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._record: RunRecord | None = None

    def _write(self, obj: dict) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001 - logging must never break a scan
            log.warning("could not write scan run log: %s", e)

    def start(self) -> None:
        self._t0 = self._clock()
        self._started_at = datetime.now().isoformat(timespec="seconds")
        self._write({
            "event": "start", "run_id": self._run_id, "started_at": self._started_at,
            "workers": self._workers, "pid": os.getpid(),
        })
        self.sample_now()
        if self._sample_s is not None and self._memory is not None:
            self._thread = threading.Thread(target=self._sampler, name="scan-run-sampler", daemon=True)
            self._thread.start()

    def _sampler(self) -> None:
        while not self._stop.wait(self._sample_s):
            self.sample_now()

    def sample_now(self) -> None:
        if self._memory is None:
            return
        try:
            value = int(self._memory())
        except Exception as e:  # noqa: BLE001
            log.warning("could not sample memory: %s", e)
            return
        with self._lock:
            if self._peak is None or value > self._peak:
                self._peak = value

    def _close_stage(self, now: float) -> None:
        if self._stage is not None:
            self._stages.append(StageTime(self._stage, now - self._stage_t0, self._items.get(self._stage)))
            self._stage = None

    def begin(self, stage: str) -> None:
        now = self._clock()
        with self._lock:
            self._close_stage(now)
            self._stage = stage
            self._stage_t0 = now

    def count(self, stage: str, done: int, total: int) -> None:
        with self._lock:
            if total > self._items.get(stage, 0):
                self._items[stage] = total

    def finish(self, outcome: str, error: str | None = None) -> RunRecord:
        if self._record is not None:
            return self._record
        now = self._clock()
        with self._lock:
            self._close_stage(now)
        self.sample_now()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        with self._lock:
            peak = self._peak
            stages = list(self._stages)
        rec = RunRecord(
            run_id=self._run_id, started_at=self._started_at,
            ended_at=datetime.now().isoformat(timespec="seconds"),
            outcome=outcome, error=error, total_s=now - self._t0,
            peak_rss_bytes=peak, workers=self._workers, stages=stages,
        )
        self._record = rec
        self._write({
            "event": "end", "run_id": rec.run_id, "ended_at": rec.ended_at,
            "outcome": rec.outcome, "error": rec.error, "total_s": round(rec.total_s, 2),
            "peak_rss_mb": round(peak / _MB, 1) if peak is not None else None,
            "stages": [{"name": s.name, "seconds": round(s.seconds, 2), "items": s.items} for s in stages],
        })
        return rec


def _fmt_duration(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m {sec:02d}s"
    if m:
        return f"{m}m {sec:02d}s"
    return f"{sec}s"


def format_run(rec: RunRecord) -> str:
    parts = [f"Scan took {_fmt_duration(rec.total_s)}"]
    if rec.stages:
        slow = max(rec.stages, key=lambda s: s.seconds)
        parts.append(f"slowest stage: {slow.name} ({_fmt_duration(slow.seconds)})")
    if rec.peak_rss_bytes is None:
        parts.append("peak RAM: unknown")
    elif rec.peak_rss_bytes >= 2**30:
        parts.append(f"peak RAM: {rec.peak_rss_bytes / 2**30:.1f} GB")
    else:
        parts.append(f"peak RAM: {rec.peak_rss_bytes / _MB:.0f} MB")
    return "; ".join(parts)
