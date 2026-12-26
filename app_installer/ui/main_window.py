"""The main window: Home, Inspecting, Confirm, Blocked, Progress, Result and Found."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QCloseEvent, QDragEnterEvent, QDragMoveEvent, QDropEvent
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QPlainTextEdit, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from app_installer.found import add_refusal
from app_installer.handlers.base import (
    Cancelled, Context, Handler, InstallError, Progress, RpmBuild,
)
from app_installer.handlers.common import launch_command
from app_installer.handlers.unsupported import explain
from app_installer.icon_render import render_svg
from app_installer.model import Kind, Notice, Plan, Record
from app_installer.records import Unconfirmed
from app_installer.safety import check_original, trash_original
from app_installer.system import RunError
from app_installer.ui.confirm_page import (
    BlockedPage, ConfirmPage, clean, clean_lines, decode_png, plain_label,
)
from app_installer.ui.found_page import FoundPage
from app_installer.ui.rpm_confirm import RpmConfirmPage
from app_installer.ui.worker import Job, JobRunner, OnDone, Outcome

GTK_LAUNCH = "/usr/bin/gtk-launch"
LAUNCH_TIMEOUT = 30.0         # of gtk-launch, which only starts a terminal
LAUNCH_WATCH = 4.0            # how long a started program is watched
CLOSE_WAIT_MS = 5000
_BUSY = "Another job is still running. Try again when it has finished."
_PRIVILEGED = "The package manager is working. To cancel, dismiss the password prompt."
_STILL_STARTING = "An app is still starting. Try again in a moment."
_TRY_AGAIN = "Try again: open the file once more."
_GENERIC_ERROR = "Something unexpected went wrong. The details are in the log."
_BAD_ICON = ("The app's icon (SVG) cannot be rendered safely, so it will not be installed. "
             "You can choose another one with Change…")
_BAD_PNG = ("The app's icon is damaged or too large, so it will not be installed. "
            "You can choose another one with Change…")
_BAD_CHOSEN_ICON = ("The icon you chose for this app earlier could not be used. "
                    "You can choose it again with Change…")
_log = logging.getLogger(__name__)

# What came of a launch: one sentence, whether it failed, and the program's last lines.
LaunchReport = Callable[[str, bool, str], None]


def _buttons(*widgets: QWidget) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addStretch()
    for widget in widgets:
        row.addWidget(widget)
    return row


def _left_button(button: QPushButton) -> QHBoxLayout:
    """For Cancel while a job runs. The pages before and after have their buttons
    on the right, so a click meant for one of them cannot land on the other."""
    row = QHBoxLayout()
    row.addWidget(button)
    row.addStretch()
    return row


def _narrow(label: QLabel) -> QLabel:
    """A long word in the label, such as a file name, must not widen the window."""
    policy = label.sizePolicy()
    policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
    label.setSizePolicy(policy)
    return label


def _title(text: str = "") -> QLabel:
    label = _narrow(plain_label(text))
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 1.3)
    font.setBold(True)
    label.setFont(font)
    return label


class HomePage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        area = QFrame()
        area.setFrameShape(QFrame.Shape.StyledPanel)
        area.setMinimumHeight(160)
        hint = plain_label("Drop an AppImage, archive or RPM here")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.choose_button = QPushButton("Choose file…")
        inner = QVBoxLayout(area)
        inner.addStretch()
        inner.addWidget(hint)
        inner.addWidget(self.choose_button, 0, Qt.AlignmentFlag.AlignCenter)
        inner.addStretch()

        self.find_button = QPushButton("Find apps already on this computer…")
        self.installed_widget: QWidget = QWidget()    # placeholder until the installed list
        self._layout = QVBoxLayout(self)
        self._layout.addWidget(area)
        self._layout.addWidget(self.find_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._layout.addWidget(self.installed_widget, 1)

    def set_installed_widget(self, widget: QWidget) -> None:
        old = self.installed_widget
        self._layout.replaceWidget(old, widget)
        self._layout.setStretchFactor(widget, 1)
        old.hide()
        old.deleteLater()
        self.installed_widget = widget
        widget.show()


class InspectingPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.file_label = _title()
        self.step_label = plain_label()
        spinner = QProgressBar()
        spinner.setRange(0, 0)
        self.cancel_button = QPushButton("Cancel")
        layout = QVBoxLayout(self)
        layout.addStretch()
        layout.addWidget(self.file_label)
        layout.addWidget(spinner)
        layout.addWidget(self.step_label)
        layout.addStretch()
        layout.addLayout(_left_button(self.cancel_button))


class ProgressPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.title_label = _title()
        self.step_label = plain_label()
        self.bar = QProgressBar()
        self.cancel_button = QPushButton("Cancel")
        layout = QVBoxLayout(self)
        layout.addStretch()
        layout.addWidget(self.title_label)
        layout.addWidget(self.bar)
        layout.addWidget(self.step_label)
        layout.addStretch()
        layout.addLayout(_left_button(self.cancel_button))

    def start(self, title: str) -> None:
        self.title_label.setText(title)
        self.step_label.clear()
        self.bar.setRange(0, 0)
        self.cancel_button.setEnabled(True)

    def show_privileged(self) -> None:
        self.cancel_button.setEnabled(False)
        self.step_label.setText(_PRIVILEGED)
        self.bar.setRange(0, 0)

    def show_step(self, text: str, fraction: float | None) -> None:
        # Otherwise "Cancelling…", or how to cancel at the prompt, stays visible.
        if self.cancel_button.isEnabled():
            self.step_label.setText(clean(text))
        if fraction is None:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 1000)
            self.bar.setValue(round(max(0.0, min(1.0, fraction)) * 1000))


class _ScrollingTexts(QScrollArea):
    """Labels below each other: as tall as their text, or scrolling if that does not fit."""

    def __init__(self, *labels: QLabel) -> None:
        super().__init__()
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        for label in labels:
            layout.addWidget(label)
        layout.addStretch()
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidget(content)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self.widget().layout().totalHeightForWidth(width)

    def sizeHint(self) -> QSize:
        return self.widget().sizeHint()


class ResultPage(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.title_label = _title()
        self.message_label = plain_label()
        self.details_label = plain_label()      # warnings, or what was rolled back
        self.texts = _ScrollingTexts(self.message_label, self.details_label)
        self.launch_label = plain_label()
        self.launch_output = QPlainTextEdit()    # the last lines of a program that failed
        self.launch_output.setReadOnly(True)
        self.launch_output.setAcceptDrops(False)
        self.launch_output.setFixedHeight(110)
        self.log_button = QPushButton("Show log")
        self.log_button.setCheckable(True)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setAcceptDrops(False)
        self.log_view.setMinimumHeight(120)    # also below a long text
        self.log_button.toggled.connect(self.log_view.setVisible)
        self.old_file_label = _narrow(plain_label())  # about the file that was added, see _ask_about_old
        self.old_file_check = QCheckBox("Move the old file to the trash")
        self.launch_button = QPushButton("Launch")
        self.done_button = QPushButton("Done")

        layout = QVBoxLayout(self)
        layout.addWidget(self.title_label)
        layout.addWidget(self.texts)
        layout.addWidget(self.launch_label)
        layout.addWidget(self.launch_output)
        layout.addWidget(self.old_file_label)
        layout.addWidget(self.old_file_check)
        layout.addWidget(self.log_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.log_view, 1)
        layout.addStretch()
        layout.addLayout(_buttons(self.launch_button, self.done_button))
        self.show_old_file("")

    def show_result(self, title: str, message: str = "", details: str = "",
                    log: str = "", *, can_launch: bool = False, launch_text: str = "") -> None:
        self.title_label.setText(title)
        self.message_label.setText(message)
        self.details_label.setText(details)
        self.texts.updateGeometry()    # a scroll area does not pass this on itself
        self.texts.verticalScrollBar().setValue(0)
        self.show_launch(launch_text)
        self.show_old_file("")
        self.log_view.setPlainText(log)
        self.log_button.setChecked(False)
        self.log_view.setVisible(False)
        self.log_button.setVisible(bool(log))
        self.launch_button.setVisible(can_launch)
        self.launch_button.setEnabled(can_launch)

    def show_old_file(self, text: str, *, offer: bool = False) -> None:
        self.old_file_label.setText(text)
        self.old_file_label.setVisible(bool(text))
        self.old_file_check.setChecked(False)
        self.old_file_check.setVisible(offer)
        self.old_file_check.setEnabled(offer)

    def show_launch(self, text: str, output: str = "") -> None:
        self.launch_label.setText(text)
        self.launch_output.setPlainText(output)
        self.launch_output.setVisible(bool(output))


class MainWindow(QMainWindow):
    """The application window.

    API for the rest of the app (all to be used on the UI thread):

    * set_installed_widget(widget): put the installed list into Home.
    * open_file(path): inspect a file; used by drops, "Choose file…" and a
      command-line file argument. With found=True it comes from the Found page:
      then it may be refused, and its removal is offered after the install.
    * handler_for(kind): the handler for a record's kind, or None.
    * start_uninstall(record, handler, on_done, confirmed): run handler.uninstall
      on the worker. on_done(error) receives None on success, else the exception.
      Returns False, without calling on_done, if a job is already running.
      confirmed is the build that the user agreed to remove, for an RPM only.
    * launch(record, report): start an installed app and watch it for a moment.
      Returns False, only saying so, while another start is being watched.
    * run_job(job, on_done): the same for any other slow work, such as cleaning
      up. job(progress) runs on the worker and must not touch widgets;
      on_done(outcome) gets a worker.Outcome. Emit records_changed yourself if
      the job changed the records.
    * add_runner(): a further worker for background work that must not make
      run_job report "busy". Closing the window waits for it too.
    * records_changed: emitted after every successful install or uninstall.
    * close_refused: the window was asked to close while a root command runs. It
      stays open, also afterwards.
    """

    records_changed = Signal()
    close_refused = Signal()

    def __init__(self, ctx: Context, handlers: list[Handler],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.handlers = list(handlers)
        self._runners: list[JobRunner] = []    # closing waits for all of them
        self._jobs = self.add_runner()
        self._launches = self.add_runner()    # launching must not block the next drop
        self._inspection = 0                # results of older inspections are ignored
        self._handler: Handler | None = None
        self._shown: Record | None = None    # what the result page can launch
        self._found: Path | None = None      # the file came from the Found page
        self._old_file: tuple[Path, str] | None = None    # offered for the trash, with its hash
        self._log: list[str] = []
        self._closing = False

        self.home_page = HomePage()
        self.inspecting_page = InspectingPage()
        self.confirm_page = ConfirmPage(ctx.paths, runner=ctx.runner,
                                        jobs=self.add_runner())
        self.rpm_confirm_page = RpmConfirmPage()
        # Where the last install was started from.
        self.source_page: ConfirmPage | RpmConfirmPage = self.confirm_page
        self.blocked_page = BlockedPage()
        self.progress_page = ProgressPage()
        self.result_page = ResultPage()
        self.found_page = FoundPage(self)
        self.stack = QStackedWidget()
        for page in (self.home_page, self.inspecting_page, self.confirm_page,
                     self.rpm_confirm_page, self.blocked_page, self.progress_page,
                     self.result_page, self.found_page):
            page.setFocusPolicy(Qt.FocusPolicy.TabFocus)    # see _show
            self.stack.addWidget(page)
        self.notice_label = _narrow(plain_label())

        central = QWidget()
        layout = QVBoxLayout(central)
        layout.addWidget(self.stack, 1)
        layout.addWidget(self.notice_label)
        self.setCentralWidget(central)
        self.setWindowTitle("Landed")
        self.setAcceptDrops(True)
        self.resize(720, 640)

        self.home_page.choose_button.clicked.connect(self._choose_file)
        self.inspecting_page.cancel_button.clicked.connect(self._cancel_inspect)
        self.confirm_page.cancel_requested.connect(self.show_home)
        self.confirm_page.install_requested.connect(lambda: self._install(self.confirm_page))
        self.rpm_confirm_page.cancel_requested.connect(self.show_home)
        self.rpm_confirm_page.install_requested.connect(
            lambda: self._install(self.rpm_confirm_page))
        self._jobs.went_privileged.connect(self._privileged)
        self.blocked_page.back_requested.connect(self.show_home)
        self.progress_page.cancel_button.clicked.connect(self._cancel_install)
        self.result_page.done_button.clicked.connect(self._done)
        self.home_page.find_button.clicked.connect(self._find)
        self.found_page.back_requested.connect(self.show_home)
        self.found_page.add_requested.connect(lambda path: self.open_file(path, found=True))
        self.result_page.launch_button.clicked.connect(self._launch)

    # Public API

    def add_runner(self) -> JobRunner:
        runner = JobRunner(self)
        runner.idle.connect(self._close_if_waiting)
        self._runners.append(runner)
        return runner

    def set_installed_widget(self, widget: QWidget) -> None:
        self.home_page.set_installed_widget(widget)

    def handler_for(self, kind: Kind) -> Handler | None:
        return next((h for h in self.handlers if h.kind == kind), None)

    def show_home(self) -> None:
        self._found = self._old_file = None
        self._show(self.home_page)

    def open_file(self, path: Path, *, found: bool = False) -> None:
        if self._jobs.busy or self._closing:
            self._notice(_BUSY)
            return
        try:
            path = Path(path).resolve()    # symlinks are followed once, here
            regular = path.is_file()
        except (OSError, ValueError, RuntimeError):
            regular = False
        if not regular:
            self._notice("That is not a regular file that can be read.")
            return

        self.found_page.stop()
        self._found = path if found else None
        self._old_file = None
        self._inspection += 1
        number = self._inspection
        self._shown = None    # a late answer to "Launch" must not show on the next result
        ctx, handlers = self.ctx, self.handlers

        def inspect(progress: Progress) -> tuple[Handler, Plan, bytes | None, str] | str:
            for handler in handlers:
                if progress.cancelled():
                    raise Cancelled()
                if handler.detect(path):
                    plan = handler.inspect(path, ctx, progress)
                    if found and not plan.blockers:
                        # The app id is only certain now.
                        refusal = ("This is no longer an AppImage." if plan.kind != "appimage"
                                   else add_refusal(path, plan.app_id, ctx))
                        if refusal:
                            return refusal
                    previous = ctx.records.get(plan.app_id)
                    return (handler, plan, _check_icon(plan, ctx, progress),
                            "" if previous is None else previous.name)
            return explain(path)

        def step(text: str, fraction: float | None) -> None:
            if number == self._inspection:
                self.inspecting_page.step_label.setText(clean(text))

        self.inspecting_page.file_label.setText(clean(path.name))
        self.inspecting_page.step_label.clear()
        self._show(self.inspecting_page)
        self._jobs.start(inspect, lambda outcome: self._inspected(number, path, outcome), step)

    def run_job(self, job: Job, on_done: OnDone) -> bool:
        if self._jobs.busy or self._closing:
            self._notice(_BUSY)
            return False

        def step(text: str, fraction: float | None) -> None:
            if not self._jobs.privileged:    # what _privileged() says stays visible
                self._notice(text)

        return self._jobs.start(job, on_done, step)

    def start_uninstall(self, record: Record, handler: Handler,
                        on_done: Callable[[BaseException | None], None],
                        confirmed: RpmBuild | None = None) -> bool:
        ctx = self.ctx
        options = {} if confirmed is None else {"confirmed": confirmed}

        def uninstall(progress: Progress) -> None:
            handler.uninstall(record, ctx, progress, **options)

        def done(outcome: Outcome) -> None:
            self._notice("")
            if outcome.error is None:
                self.records_changed.emit()
            on_done(outcome.error)

        return self.run_job(uninstall, done)

    # Drag and drop, and choosing a file

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        self._accept_drag(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        self._accept_drag(event)

    def _accept_drag(self, event: QDragMoveEvent | QDragEnterEvent) -> None:
        # Any URL drag is accepted so that a refusal can be explained on drop.
        if event.mimeData().hasUrls():
            # Never acceptProposedAction: a proposed move would delete the source.
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        reason = ""
        if self._jobs.busy:
            reason = _BUSY
        elif len(urls) != 1:
            reason = "Drop one file at a time."
        elif not urls[0].isLocalFile():
            reason = "Only files on this computer can be opened."
        elif not os.path.isfile(urls[0].toLocalFile()):
            reason = "Only a regular file can be dropped."
        if reason:
            self._notice(reason)
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.open_file(Path(urls[0].toLocalFile()))

    def _choose_file(self) -> None:
        chosen, _ = QFileDialog.getOpenFileName(self, "Choose a file to install")
        if chosen:
            self.open_file(Path(chosen))

    # Inspect

    def _cancel_inspect(self) -> None:
        self._inspection += 1
        self._jobs.cancel()
        self.show_home()

    def _inspected(self, number: int, path: Path, outcome: Outcome) -> None:
        if number != self._inspection:
            return
        error = outcome.error
        if isinstance(error, Cancelled):
            self.show_home()
            self._notice("Cancelled.")
        elif isinstance(error, InstallError):
            self._block(path, [str(error)])
        elif error is not None:
            _log.error("inspecting %s failed\n%s", path, outcome.traceback)
            self.result_page.show_result("Could not inspect the file", _GENERIC_ERROR,
                                         log=outcome.traceback)
            self._show(self.result_page)
        elif isinstance(outcome.result, str):
            self._block(path, [outcome.result])
        else:
            self._handler, plan, preview, installed_name = outcome.result
            if plan.blockers:
                reasons = [b.message for b in plan.blockers]
                if any(b.code == "preview-failed" for b in plan.blockers):
                    reasons.append(_TRY_AGAIN)
                self._block(plan.source, reasons)
            elif plan.kind == "rpm":
                self.rpm_confirm_page.load(plan)
                self._show(self.rpm_confirm_page)
            else:
                self.confirm_page.load(plan, preview, installed_name)
                self._show(self.confirm_page)

    def _block(self, source: Path, reasons: list[str]) -> None:
        self.blocked_page.load(source, reasons)
        self._show(self.blocked_page)

    # Install

    def _install(self, page: ConfirmPage | RpmConfirmPage) -> None:
        plan, handler, ctx = page.plan, self._handler, self.ctx
        if plan is None or handler is None or not page.ready or self._jobs.busy:
            return
        if self._closing:    # the window would close before the result can be read
            return
        # Noted now, to report afterwards what the rollback left behind.
        shown = page.effective_paths() if isinstance(page, ConfirmPage) else []
        touched = [p.path for p in shown] + (plan.old_launchers if plan.trash_old_launchers else [])
        existed = {path: os.path.lexists(path) for path in touched}
        self.source_page = page
        self._log = []
        self.progress_page.start(f"Installing {clean(plan.name)}")
        self._show(self.progress_page)
        found, kept = self._found is not None, plan.keep_installed is True
        old_file: list[str] = []    # why the added file stays, "" if it may go

        def install(progress: Progress) -> Record:
            record = handler.install(plan, ctx, progress)
            if found and not kept:
                progress.step("Checking the old file")
                old_file.append(_why_it_stays(plan, ctx))
            return record

        def done(outcome: Outcome) -> None:
            self._installed(plan, existed, outcome)
            if outcome.error is None and old_file:
                self._ask_about_old(plan, old_file[0])
            elif outcome.error is None and found:
                self.result_page.show_old_file(
                    "The installed program was kept, so this file was not copied. "
                    f"It stays where it is: {clean(plan.source)}")

        self._jobs.start(install, done, self._install_step)

    def _install_step(self, text: str, fraction: float | None) -> None:
        text = text.expandtabs(4)
        self._log.append(clean(text))
        del self._log[:-500]
        self.progress_page.show_step(text, fraction)

    def _privileged(self) -> None:
        """A root command is about to run: neither Cancel nor closing can stop it."""
        if self.stack.currentWidget() is self.progress_page:
            self.progress_page.show_privileged()
        else:
            self._notice(_PRIVILEGED)

    def _cancel_install(self) -> None:
        if not self._jobs.cancel():
            self._privileged()
            return
        self.progress_page.cancel_button.setEnabled(False)
        self.progress_page.step_label.setText("Cancelling…")

    def _installed(self, plan: Plan, existed: dict[Path, bool], outcome: Outcome) -> None:
        if plan.kind == "rpm":
            self._rpm_installed(plan, outcome)
            return
        error = outcome.error
        if error is None:
            record: Record = outcome.result
            self._shown = record
            warnings = record.extra.get("warnings", [])
            tool = record.extra.get("command_line") is True
            self.result_page.show_result(
                f"Installed {clean(plan.name)}",
                details="\n".join(clean(w) for w in warnings),
                log="\n".join(self._log),
                can_launch=not tool,
                launch_text=self._tool_text(record) if tool else "")
            self._show(self.result_page)
            self.records_changed.emit()
            return

        log = list(self._log)
        if isinstance(error, Cancelled):
            title, message = "Cancelled", "The install was cancelled."
        elif isinstance(error, InstallError):
            title, message = "Install failed", clean(error)
        else:
            title, message = "Install failed", _GENERIC_ERROR
            _log.error("installing %s failed\n%s", plan.source, outcome.traceback)
            log.append(outcome.traceback)
        self.result_page.show_result(title, message, _rollback_report(existed),
                                     "\n".join(log))
        self._show(self.result_page)

    def _ask_about_old(self, plan: Plan, refusal: str) -> None:
        """Below the result of adding a found AppImage."""
        if refusal:
            self.result_page.show_old_file(
                f"The old file stays where it is: {clean(refusal)}.")
            return
        self._old_file = plan.source, plan.source_sha256
        self.result_page.show_old_file(
            f"The app now has its own copy. The old file is {clean(plan.source)}", offer=True)

    def _done(self) -> None:
        page, ctx = self.result_page, self.ctx
        if self._old_file is None or not page.old_file_check.isChecked():
            self.show_home()
            return
        file, sha256 = self._old_file

        def done(outcome: Outcome) -> None:
            page.done_button.setEnabled(True)
            self._notice("")
            if outcome.error is None:
                self.show_home()
                self._notice(f"Moved to the trash: {file}")
                return
            known = isinstance(outcome.error, InstallError)
            if not known:
                _log.error("moving %s to the trash failed\n%s", file, outcome.traceback)
            self._old_file = None
            reason = clean(outcome.error) + "." if known else _GENERIC_ERROR
            page.show_old_file(f"The old file was not moved to the trash: {reason}")

        if self.run_job(lambda progress: trash_original(file, sha256, ctx), done):
            page.old_file_check.setEnabled(False)
            page.done_button.setEnabled(False)

    # Apps already on this computer

    def _find(self) -> None:
        self._show(self.found_page)
        self.found_page.search()

    def _rpm_installed(self, plan: Plan, outcome: Outcome) -> None:
        error, details, log = outcome.error, "", list(self._log)
        if error is None:
            record: Record = outcome.result
            title = f"Installed {clean(plan.name)}"
            message = clean_lines(record.extra.get("_message", ""))
            details = "\n".join(clean_lines(w) for w in record.extra.get("warnings", []))
        elif isinstance(error, Cancelled):
            title = "Cancelled"
            message = clean_lines(error) or "The install was cancelled."
        elif isinstance(error, InstallError):
            # Unconfirmed: the package is, or may be, installed all the same.
            title = ("Install needs attention" if isinstance(error, Unconfirmed)
                     else "Install failed")
            message = clean_lines(error)
        else:
            title, message = "Install failed", _GENERIC_ERROR
            _log.error("installing %s failed\n%s", plan.source, outcome.traceback)
            log.append(outcome.traceback)
        self.result_page.show_result(title, message, details, "\n".join(log))
        self._show(self.result_page)
        if error is None:
            self.records_changed.emit()

    # Launch

    def launch(self, record: Record, report: LaunchReport) -> bool:
        if self._launches.busy:
            self.launch_notice(_STILL_STARTING)
            return False
        ctx = self.ctx

        def start(progress: Progress) -> tuple[str, bool, str]:
            command = launch_command(record, ctx)
            if command.terminal:
                # Only the desktop knows which terminal to use.
                code = ctx.runner.run([GTK_LAUNCH, record.id], timeout=LAUNCH_TIMEOUT).code
                if code != 0:
                    return f"Could not start: gtk-launch exited with code {code}.", True, ""
                return "Opened in a terminal.", False, ""
            result = ctx.runner.launch(command.argv, cwd=ctx.paths.home, watch=LAUNCH_WATCH,
                                       cancelled=progress.cancelled)
            if result.code:
                return f"It closed right away (code {result.code}).", True, result.output
            return "Started.", False, ""    # it runs, or has handed over and ended

        def done(outcome: Outcome) -> None:
            if self.notice_label.text() == _STILL_STARTING:
                self.notice_label.clear()
            if outcome.error is None:
                text, failed, output = outcome.result
            else:
                known = isinstance(outcome.error, (RunError, InstallError))
                reason = clean(outcome.error if known else type(outcome.error).__name__)
                text, failed, output = f"Could not start: {reason}", True, ""
            if failed:
                _log.error("launching %s: %s\n%s", record.id, text, outcome.traceback)
            report(text, failed, clean_lines(output))

        # Closing the window ends only the watching, never the program.
        return self._launches.start(start, done)

    def launch_notice(self, text: str) -> None:
        """Show text about a launch, unless something more important is said there."""
        if not self._jobs.privileged and not self._closing:
            self._notice(text)

    def _launch(self) -> None:
        record = self._shown
        if record is None:
            return

        def report(text: str, failed: bool, output: str) -> None:
            if record is self._shown:
                self.result_page.show_launch(text, output)
                self.result_page.launch_button.setEnabled(True)

        if self.launch(record, report):
            self.result_page.launch_button.setEnabled(False)
            self.result_page.show_launch("Starting…")

    def _tool_text(self, record: Record) -> str:
        program = self.ctx.paths.opt / record.id / str(record.extra.get("program"))
        return ("This looks like a command-line tool. To use it, run it in a terminal:\n"
                + clean(program))

    # Window

    def closeEvent(self, event: QCloseEvent) -> None:
        # Asked first: from then on the job can no longer start a root command.
        if not self._jobs.cancel():
            self._privileged()
            event.ignore()
            self.close_refused.emit()
            return
        self._inspection += 1
        self.found_page.stop()    # or it would start the search that waits for the old one
        for runner in self._runners:
            runner.cancel()
        if all(runner.wait(CLOSE_WAIT_MS) for runner in self._runners):
            event.accept()
            return
        # Destroying a running thread would crash, so stay open and close later.
        self._closing = True
        self._notice("Waiting for the current step to finish, then closing…")
        event.ignore()

    def _close_if_waiting(self) -> None:
        if self._closing and not any(runner.busy for runner in self._runners):
            self._closing = False
            self.close()

    def _show(self, page: QWidget) -> None:
        self.notice_label.clear()
        self.stack.setCurrentWidget(page)
        # Not on a button: a second press of Space would press it unseen.
        page.setFocus()

    def _notice(self, text: str) -> None:
        self.notice_label.setText(clean(text))


def _why_it_stays(plan: Plan, ctx: Context) -> str:
    """Why the file that was just added may not go to the trash, or ""."""
    try:
        check_original(plan.source, plan.source_sha256 or "", ctx)
    except InstallError as error:
        return str(error)
    except Exception as error:      # the install itself has worked
        _log.exception("checking %s failed", plan.source)
        return f"it could not be checked ({type(error).__name__})"
    return ""


def _check_icon(plan: Plan, ctx: Context, progress: Progress) -> bytes | None:
    """Check the icon (on the worker) and return the PNG to show for an SVG.

    One that cannot be shown is taken out of the plan, so that it is not
    installed for the desktop to choke on either. An icon the user chose earlier
    gets a second try and then gives way to the app's own.
    """
    # Set only when the user's stored icon has taken the place of the app's own.
    vendor = plan.extra.pop("_vendor_icon", None)
    if plan.icon_bytes is None or plan.blockers:
        return None
    progress.step("Checking the icon")
    preview = _render(plan, ctx, progress)
    if preview is None and vendor is not None:
        preview = _render(plan, ctx, progress)    # it may have been a busy moment
        if preview is None:
            # The record stores no override for the app's own icon.
            plan.icon_bytes, plan.icon_ext = vendor
            plan.warnings.append(Notice("bad-chosen-icon", _BAD_CHOSEN_ICON))
            if plan.icon_bytes is None:
                return None
            preview = _render(plan, ctx, progress)
    if preview is None:
        message = _BAD_ICON if plan.icon_ext == "svg" else _BAD_PNG
        plan.icon_bytes = plan.icon_ext = None
        plan.warnings.append(Notice("bad-icon", message))
    return preview if plan.icon_ext == "svg" else None


def _render(plan: Plan, ctx: Context, progress: Progress) -> bytes | None:
    """The icon as a PNG that can be shown, or None."""
    data = plan.icon_bytes or b""
    if plan.icon_ext == "svg":
        preview = render_svg(data, ctx.runner)
    else:
        preview = None if decode_png(data) is None else data
    if progress.cancelled():
        raise Cancelled()
    return preview


def _rollback_report(existed: dict[Path, bool]) -> str:
    """What is on disk now, compared with before the install started."""
    lines = ["What was rolled back:"]
    for path, was_there in existed.items():
        there = os.path.lexists(path)
        if was_there and there:
            state = "what was there before is in place"
        elif was_there:
            state = "WARNING: was there before and is missing now"
        elif there:
            state = "WARNING: still there, please check it"
        else:
            state = "nothing left behind"
        lines.append(f"{clean(path)}: {state}")
    return "\n".join(lines)
