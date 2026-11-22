"""Background retraining for `serve` (Fase 1.6, D-045): one worker thread, poked after feedback."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..ai import autotrain
from ..config import load_settings
from ..db import open_db
from .jobs import JobBusy, JobRunner

log = logging.getLogger(__name__)


class AutoTrainer:
    """`poke()` never blocks. At most one worker; a poke during a run means "check again after".
    Adoption waits until no job runs (Terapkan, scan, …) and none can start meanwhile."""

    def __init__(self, root: Path | Callable[[], Path], jobs: JobRunner, *,
                 run=autotrain.train_and_decide, is_due=autotrain.due, retry_s: float = 30.0):
        self._root = root if callable(root) else (lambda: Path(root))
        self._jobs, self._run, self._is_due, self._retry_s = jobs, run, is_due, retry_s
        self._lock = threading.Lock()
        self._again = False
        self._thread: threading.Thread | None = None
        self._idle = threading.Event()
        self._idle.set()
        self.last: autotrain.RunOutcome | None = None

    def poke(self) -> None:
        with self._lock:
            self._again = True
            if self._thread is not None:
                return
            self._idle.clear()
            self._thread = threading.Thread(target=self._work, name="autotrain", daemon=True)
            self._thread.start()

    def wait(self, timeout: float) -> bool:
        """True when no worker runs any more (tests)."""
        return self._idle.wait(timeout)

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._again:
                    self._thread = None
                    self._idle.set()
                    return
                self._again = False
            try:
                self._once()
            except Exception:  # noqa: BLE001 - background work never breaks a request
                log.exception("background AI training failed")

    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        while True:
            try:
                with self._jobs.exclusive():
                    yield
                    return
            except JobBusy:
                time.sleep(self._retry_s)

    def _once(self) -> None:
        root = self._root()
        conn = open_db(root)
        try:
            settings = load_settings(conn)
            if self._is_due(conn, settings):
                self.last = self._run(conn, root, settings, guard=self._exclusive)
        finally:
            conn.close()
