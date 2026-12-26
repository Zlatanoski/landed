"""The page "Find apps already on this computer": a list to look at, filled when opened.

Names and paths come from files that nobody checked, so they are only ever shown
as plain text. Nothing here uninstalls, moves or deletes anything.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget,
)

from app_installer.found import FoundApp, find_apps
from app_installer.handlers.base import Cancelled, Progress
from app_installer.safety import GIO
from app_installer.system import RunError, RunResult
from app_installer.ui.confirm_page import clean, plain_label, scrolling
from app_installer.ui.worker import Outcome

if TYPE_CHECKING:
    from app_installer.ui.main_window import MainWindow

OPEN_TIMEOUT = 30.0
_NO_DATABASE = ("RPM packages cannot be listed: dnf5, rpm, rpmkeys, pkexec or python3-rpm "
                "is missing.")
_RPM_FAILED = "The RPM packages could not be checked. Try again later."
_GROUPS = {
    "appimage": ("AppImages", "Adding one makes a copy that this app manages."),
    "folder": ("Unpacked folders", "This app does not manage it and will not delete it."),
    "rpm": ("RPM packages", "Installed outside this app. Updates and removal go through "
                            "the system's package manager."),
}
_log = logging.getLogger(__name__)


class FoundRow(QFrame):
    """One found app."""

    def __init__(self, app: FoundApp) -> None:
        super().__init__()
        self.app = app
        self.setFrameShape(QFrame.Shape.StyledPanel)
        title = clean(app.name, 200)
        if app.version:
            title += f"  {clean(app.version, 100)}"
        self.name_label = _bold(title)
        self.detail_label = plain_label(
            "\n".join(clean(line) for line in (app.path, app.detail) if line))
        self.refusal_label = plain_label(
            f"Cannot be added here: {clean(app.refusal)}" if app.refusal else "")
        self.refusal_label.setVisible(bool(app.refusal))
        texts = QVBoxLayout()
        for label in (self.name_label, self.detail_label, self.refusal_label):
            texts.addWidget(label)
        layout = QHBoxLayout(self)
        layout.addLayout(texts, 1)
        self.button: QPushButton | None = None
        if app.path is not None and not app.refusal:
            self.button = QPushButton(
                "Add to this app" if app.kind == "appimage" else "Show folder")
            layout.addWidget(self.button)


class FoundPage(QWidget):
    back_requested = Signal()
    add_requested = Signal(object)      # the Path of an AppImage

    def __init__(self, window: MainWindow) -> None:
        super().__init__()
        self._window = window
        self._jobs = window.add_runner()    # a search must not block the next drop
        self._search = 0            # results of older searches are ignored
        self._waiting = False       # to start as soon as the cancelled search has ended
        self.rows: list[FoundRow] = []

        title = _bold("Apps already on this computer")
        self.step_label = plain_label()
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self._body = QVBoxLayout()
        content = QWidget()
        outer = QVBoxLayout(content)
        outer.addLayout(self._body)
        outer.addStretch()
        self.cancel_button = QPushButton("Cancel")
        self.back_button = QPushButton("Back")
        buttons = QHBoxLayout()
        buttons.addWidget(self.cancel_button)
        buttons.addStretch()
        buttons.addWidget(self.back_button)
        layout = QVBoxLayout(self)
        layout.addWidget(title)
        layout.addWidget(self.bar)
        layout.addWidget(self.step_label)
        layout.addWidget(scrolling(content), 1)
        layout.addLayout(buttons)

        self.cancel_button.clicked.connect(self._cancel)
        self.back_button.clicked.connect(self._back)
        self._jobs.idle.connect(self._idle)

    def search(self) -> None:
        """Look for apps from the beginning; nothing is kept from an earlier search."""
        self._search += 1
        self._clear()
        self._set_busy(True)
        self.step_label.clear()
        # A cancelled search may still be waiting for a command.
        self._waiting = self._jobs.busy
        if self._waiting:
            self._jobs.cancel()
            return
        number, ctx = self._search, self._window.ctx
        failed: list[str] = []
        database = getattr(self._window.handler_for("rpm"), "_database", None)

        def step(text: str, fraction: float | None) -> None:
            if number == self._search:
                self.step_label.setText(clean(text))

        def done(outcome: Outcome) -> None:
            if number != self._search:
                return
            self._set_busy(False)
            self.step_label.clear()
            if isinstance(outcome.error, Cancelled):
                self.step_label.setText("The search was cancelled.")
            elif outcome.error is not None:
                _log.error("looking for apps failed\n%s", outcome.traceback)
                self.step_label.setText(
                    "The search did not work. The details are in the log.")
            else:
                self._fill(outcome.result, has_database=database is not None,
                           rpm_failed="rpm" in failed)

        self._jobs.start(lambda progress: find_apps(ctx, database, progress, failed), done, step)

    def stop(self) -> None:
        """Give up a running search; its result is not shown."""
        self._search += 1
        self._waiting = False
        self._jobs.cancel()

    def _idle(self) -> None:
        if self._waiting:
            self.search()

    def _cancel(self) -> None:
        self.stop()
        self._set_busy(False)
        self.step_label.setText("The search was cancelled.")

    def _back(self) -> None:
        self.stop()
        self.back_requested.emit()

    def _set_busy(self, busy: bool) -> None:
        self.bar.setVisible(busy)
        self.cancel_button.setVisible(busy)

    def _clear(self) -> None:
        self.rows = []
        while (item := self._body.takeAt(0)) is not None:
            item.widget().hide()
            item.widget().deleteLater()

    def _fill(self, apps: list[FoundApp], *, has_database: bool,
              rpm_failed: bool = False) -> None:
        for kind, (title, note) in _GROUPS.items():
            found = [app for app in apps if app.kind == kind]
            if kind == "rpm" and not has_database:
                note = _NO_DATABASE
            elif kind == "rpm" and rpm_failed:
                note = _RPM_FAILED
            elif not found:
                note = "None found."
            self._body.addWidget(_bold(title))
            self._body.addWidget(plain_label(note))
            for app in found:
                row = FoundRow(app)
                if row.button is not None:
                    row.button.clicked.connect(lambda _=False, app=app: self._act(app))
                self.rows.append(row)
                self._body.addWidget(row)

    def _act(self, app: FoundApp) -> None:
        if app.path is None:
            return
        if app.kind == "appimage":
            self.add_requested.emit(app.path)
        else:
            self._show_folder(app.path)

    def _show_folder(self, folder: Path) -> None:
        if not os.path.isdir(folder):
            self.step_label.setText(f"{clean(folder)} cannot be found.")
            return
        runner = self._window.ctx.runner

        def job(progress: Progress) -> RunResult:
            return runner.run([GIO, "open", str(folder)], timeout=OPEN_TIMEOUT)

        def done(outcome: Outcome) -> None:
            if isinstance(outcome.error, RunError):
                reason = clean(outcome.error)
            elif outcome.error is not None:
                _log.error("opening %s failed\n%s", folder, outcome.traceback)
                reason = "The details are in the log."
            elif outcome.result.code != 0:
                reason = f"gio open exited with code {outcome.result.code}."
            else:
                self.step_label.clear()
                return
            self.step_label.setText(f"Could not open {clean(folder)}. {reason}")

        self._window.run_job(job, done)


def _bold(text: str) -> QLabel:
    label = plain_label(text)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    return label
