"""Runs one job at a time on a QThread and reports back on the UI thread.

A job is a function that takes a Progress and returns a value. It must not touch
any widget: everything it has to say goes through the Progress or its result.
"""

from __future__ import annotations

import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QObject, QThread, Signal, Slot

from app_installer.handlers.base import Cancelled


@dataclass(frozen=True)
class Outcome:
    """What a job ended with: a result, or the exception it raised."""

    result: Any = None
    error: BaseException | None = None
    traceback: str = ""


Job = Callable[["ThreadProgress"], Any]
OnDone = Callable[[Outcome], None]
OnProgress = Callable[[str, "float | None"], None]


class ThreadProgress:
    """The Progress a job sees. Its methods are safe on any thread."""

    def __init__(self, thread: _JobThread) -> None:
        self._thread = thread

    def step(self, text: str, fraction: float | None = None) -> None:
        self._thread.progressed.emit(text, fraction)

    def cancelled(self) -> bool:
        return self._thread.cancel_event.is_set()

    def privileged(self) -> None:
        thread = self._thread
        # Under one lock with JobRunner.cancel(), so that no request falls in between.
        with thread.lock:
            if thread.cancel_event.is_set():
                raise Cancelled()
            thread.privileged = True
        thread.went_privileged.emit()


class _JobThread(QThread):
    progressed = Signal(str, object)
    went_privileged = Signal()

    def __init__(self, job: Job, parent: QObject) -> None:
        super().__init__(parent)
        self.cancel_event = threading.Event()
        self.lock = threading.Lock()    # guards the choice between the two
        self.privileged = False         # a root command runs: too late to cancel
        self.outcome = Outcome()
        self._job = job

    def run(self) -> None:
        try:
            self.outcome = Outcome(result=self._job(ThreadProgress(self)))
        except BaseException as error:  # anything escaping would leave the UI waiting
            self.outcome = Outcome(error=error, traceback=traceback.format_exc())


class JobRunner(QObject):
    """One job at a time. Callbacks always run on the thread that owns this object."""

    idle = Signal()     # a job has ended and its callback has returned
    went_privileged = Signal()    # the job can no longer be cancelled

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._thread: _JobThread | None = None
        self._on_done: OnDone | None = None
        self._on_progress: OnProgress | None = None

    @property
    def busy(self) -> bool:
        return self._thread is not None

    @property
    def privileged(self) -> bool:
        """Whether the job runs a root command, or is still dealing with its result."""
        return self._thread is not None and self._thread.privileged

    def start(self, job: Job, on_done: OnDone,
              on_progress: OnProgress | None = None) -> bool:
        """Start the job; return False, doing nothing, if one is already running."""
        if self._thread is not None:
            return False
        self._on_done = on_done
        self._on_progress = on_progress
        self._thread = _JobThread(job, self)
        self._thread.progressed.connect(self._progressed)
        self._thread.went_privileged.connect(self.went_privileged)
        self._thread.finished.connect(self._finished)
        self._thread.start()
        return True

    def cancel(self) -> bool:
        """Ask the job to stop; False, doing nothing, if it is too late for that."""
        if self._thread is None:
            return True
        with self._thread.lock:
            if not self._thread.privileged:
                self._thread.cancel_event.set()
            return not self._thread.privileged

    def wait(self, milliseconds: int) -> bool:
        """Block until the job's thread has ended; False if it is still running."""
        return self._thread is None or self._thread.wait(milliseconds)

    @Slot(str, object)
    def _progressed(self, text: str, fraction: float | None) -> None:
        if self._on_progress is not None:
            self._on_progress(text, fraction)

    @Slot()
    def _finished(self) -> None:
        thread, on_done = self._thread, self._on_done
        if thread is None or on_done is None:
            return
        thread.wait()
        # Cleared first, so that the callback may start the next job.
        self._thread = self._on_done = self._on_progress = None
        thread.deleteLater()
        try:
            on_done(thread.outcome)
        finally:
            self.idle.emit()
