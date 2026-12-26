"""The installed list on Home: rows, "Open", uninstall, "Show files" and the clean-up banner.

Records are read from disk and their text comes from installed files, so it is
only ever shown as plain text.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QIcon, QPixmap, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QScrollArea, QStyle,
    QVBoxLayout, QWidget,
)

from app_installer.handlers.base import (
    Cancelled, InstallError, Progress, RpmBuild, RpmRemoval, RpmStatus,
)
from app_installer.handlers.common import InstalledApp, recorded_program
from app_installer.handlers.rpm import is_rpm_app_id
from app_installer.icon_render import render_svg
from app_installer.model import CleanupEffect, Record, expand_path
from app_installer.records import Unconfirmed, UnusableJournal
from app_installer.safety import GIO, ChangedFile, TrashFailed, old_desktop_copies
from app_installer.system import RunError, RunResult
from app_installer.ui.confirm_page import (
    clean, clean_lines, plain_label, read_icon_file, render_icon,
)
from app_installer.ui.worker import Outcome

if TYPE_CHECKING:
    from app_installer.ui.main_window import MainWindow

OPEN_TIMEOUT = 30.0
CHECK_AGAIN_AFTER = 5.0     # seconds, when the window becomes active again
_MAX_GHOSTS = 10
_MAX_LINES, _MAX_LINE = 8, 120    # of a program's output in a dialog
_ICON_SIZE = 40
_KINDS = {"appimage": "AppImage", "archive": "Archive", "rpm": "RPM package"}
_GENERIC_ERROR = "Something unexpected went wrong. The details are in the log."
# Decisions that reach the handler in a copy of record.extra and are never stored.
_FORCE = "_force_changed"
_DELETE = "_delete_permanently"
_log = logging.getLogger(__name__)

_IconKey = tuple[str, int, int]    # path, size, modification time


class _Row(QFrame):
    """A row that is always high enough for its wrapped texts."""

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit()

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:    # a text changed
            self._fit()
        return handled

    def _fit(self) -> None:
        frame = 2 * self.frameWidth()
        self.setMinimumHeight(self.layout().heightForWidth(self.width() - frame) + frame)


class AppRow(_Row):
    """One installed app."""

    def __init__(self, record: Record, icon: QLabel, missing: bool,
                 icon_key: _IconKey | None = None, *, can_open: bool = True) -> None:
        super().__init__()
        self.record = record
        self.icon_label = icon
        self.icon_key = icon_key
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.name_label = plain_label(clean(record.name, 200))
        font = self.name_label.font()
        font.setBold(True)
        self.name_label.setFont(font)
        self.details_label = plain_label()
        self._show_details(record.version)
        self.note_label = plain_label()
        self.note_label.hide()
        self.badge = plain_label("Files missing")
        self.badge.setStyleSheet(
            "background: #fff3cd; color: #533f03; border: 1px solid #d39e00; padding: 2px;")
        self.badge.setWordWrap(False)
        self.badge.setVisible(missing)
        self.open_button = QPushButton("Open")
        self.open_button.setVisible(
            record.kind != "rpm" and record.extra.get("command_line") is not True)
        self.open_button.setEnabled(can_open)
        self.files_button = QPushButton("Show files")
        self.files_button.setVisible(record.kind != "rpm")
        self.uninstall_button = QPushButton("Uninstall")
        self.rpm_state = ""             # what the rpm database says, once it is known
        if record.kind == "rpm":
            self.rpm_state = "checking"
            self.uninstall_button.setEnabled(False)

        text = QVBoxLayout()
        text.addWidget(self.name_label)
        text.addWidget(self.details_label)
        text.addWidget(self.note_label)
        layout = QHBoxLayout(self)
        layout.addWidget(icon)
        layout.addLayout(text, 1)
        layout.addWidget(self.badge)
        layout.addWidget(self.open_button)
        layout.addWidget(self.files_button)
        layout.addWidget(self.uninstall_button)

    def _show_details(self, version: str | None) -> None:
        # Without a version, the name of the download says the most.
        first = version or self.record.source.get("filename")
        parts = [clean(first, 100)] if first else []
        self.details_label.setText(" · ".join(
            [*parts, _KINDS[self.record.kind], _date(self.record.installed_at)]))

    def show_app(self, app: InstalledApp) -> None:
        """What is on disk now, for an AppImage or an archive."""
        version = app.version
        if app.changed:
            version = (f"Updated itself to {version}" if version and not app.damaged
                       else "Changed since it was installed")
        self._show_details(version)

    def show_rpm_status(self, status: RpmStatus) -> None:
        self.rpm_state = status.state
        badge = {"gone": "No longer installed",
                 "changed": "Changed outside this app"}.get(status.state, "")
        if status.state == "changed" and status.version:
            badge += f"\nInstalled now: {clean(status.version, 100)}"
        self._show_rpm(badge, "Updated by the system" if status.state == "updated"
                       else status.reason)
        updated = status.state == "updated"
        self._show_details(status.version if updated else self.record.version)
        self.uninstall_button.setText(
            "Remove from list" if status.state in ("gone", "changed") else "Uninstall")
        self.uninstall_button.setEnabled(True)

    def show_unchecked(self, reason: str) -> None:
        """The rpm database or the history cannot be read now."""
        self.rpm_state = "unknown"
        self._show_rpm("Cannot be checked", reason)
        self.uninstall_button.setText("Uninstall")
        self.uninstall_button.setEnabled(False)

    def _show_rpm(self, badge: str, note: str) -> None:
        self.badge.setText(badge)
        self.badge.setVisible(bool(badge))
        self.note_label.setText(clean_lines(note))
        self.note_label.setVisible(bool(note))


class InterruptedRow(_Row):
    """An install that never finished, or a record that cannot be read."""

    def __init__(self, text: str, action: str) -> None:
        super().__init__()
        self.setObjectName("interrupted")
        self.setStyleSheet(
            "QFrame#interrupted { background: #fff3cd; border: 1px solid #d39e00; }"
            "QFrame#interrupted QLabel { color: #533f03; }")
        self.label = plain_label(text)
        self.button = QPushButton(action)
        layout = QHBoxLayout(self)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.button)


class InstalledPage(QWidget):
    """Create it with the window and pass it to window.set_installed_widget()."""

    def __init__(self, window: MainWindow, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._window = window
        self._ctx = window.ctx
        self._closing = False
        self.rows: dict[str, AppRow] = {}
        self.banners: dict[str, InterruptedRow] = {}
        self.unreadable: dict[str, InterruptedRow] = {}
        # SVG icons are rendered one at a time beside the window's other jobs.
        self._renders = window.add_runner()
        self._previews: dict[_IconKey, bytes | None] = {}    # None: cannot be rendered
        self._pending: dict[_IconKey, bytes] = {}            # for the rows shown now

        # What is installed now is read there too. A refresh during a run asks for another.
        self._states = window.add_runner()
        self._states_wanted = False
        self._checked_at = 0.0

        content = QWidget()
        self._list = QVBoxLayout(content)
        self._list.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.empty_label = plain_label("Nothing installed yet. Apps you install appear here.")
        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setWidget(content)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.scroll_area, 1)

        window.records_changed.connect(self.refresh)
        window.close_refused.connect(self._stay_open)
        window.installEventFilter(self)
        self.refresh()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._window:
            # The window may stay up to wait for a job; no dialog must open then.
            if event.type() == QEvent.Type.Close:
                self._closing = True
            elif event.type() == QEvent.Type.Show:
                self._closing = False
            elif (event.type() == QEvent.Type.WindowActivate and self.isVisible()
                  and not self._states.busy
                  and time.monotonic() - self._checked_at >= CHECK_AGAIN_AFTER):
                self._states_wanted = bool(self.rows)
                self._check_states()
        return False

    def _stay_open(self) -> None:
        self._closing = False

    def showEvent(self, event: QShowEvent) -> None:
        # A failed install emits nothing, yet may have left a record behind.
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        for row in [*self.banners.values(), *self.unreadable.values(), *self.rows.values()]:
            self._list.removeWidget(row)
            row.hide()
            row.deleteLater()
        self.rows, self.banners, self.unreadable = {}, {}, {}
        self._pending = {}

        running = self._installing_now()
        for record in self._ctx.records.interrupted():
            if record.id != running:
                banner = InterruptedRow(
                    f"Installing {clean(record.name, 200)} was interrupted.", "Clean up")
                banner.button.clicked.connect(lambda _=False, r=record: self._clean_up(r))
                self.banners[record.id] = banner
                self._list.addWidget(banner)
                banner.show()
        for app_id in self._ctx.records.unreadable():
            row = InterruptedRow(f"The install record of {app_id} cannot be read. "
                                 "The app's files were left alone.", "Remove from list")
            row.button.clicked.connect(lambda _=False, i=app_id: self._remove_unreadable(i))
            self.unreadable[app_id] = row
            self._list.addWidget(row)
            row.show()

        installed = [r for r in self._ctx.records.list() if r.state == "installed"]
        for record in sorted(installed, key=lambda r: (r.name.casefold(), r.id)):
            left = old_desktop_copies(record, self._ctx.paths)
            missing = any(not os.path.lexists(p) for p in self._recorded(record) if p not in left)
            icon, icon_key = self._icon(record)
            row = AppRow(record, icon, missing, icon_key, can_open=self._can_open(record))
            action = self._rpm_action if record.kind == "rpm" else self._uninstall
            row.uninstall_button.clicked.connect(lambda _=False, r=record, a=action: a(r))
            row.open_button.clicked.connect(lambda _=False, r=record: self._open(r))
            row.files_button.clicked.connect(lambda _=False, r=record: self._show_files(r))
            self.rows[record.id] = row
            self._list.addWidget(row)
            row.show()
        self.empty_label.setVisible(
            not installed and not self.banners and not self.unreadable)
        self._render_next()
        self._states_wanted = bool(installed)
        self._check_states()

    def _installing_now(self) -> str | None:
        """The id this window is installing at this moment, which is not interrupted."""
        window = self._window
        plan = window.source_page.plan
        if plan is None or window.stack.currentWidget() is not window.progress_page:
            return None
        return plan.app_id

    def _recorded(self, record: Record) -> list[Path]:
        return [expand_path(p.path, self._ctx.paths.home) for p in record.paths]

    def _can_open(self, record: Record) -> bool:
        """Whether the program and the launcher that "Open" needs are there."""
        found = recorded_program(record, self._ctx)
        if found is None:
            return False
        program = found[0]
        if record.kind == "archive":
            program /= str(record.extra.get("program") or "")
        launcher = self._ctx.paths.launchers / f"{record.id}.desktop"
        return os.path.isfile(program) and os.path.isfile(launcher)

    def _icon(self, record: Record) -> tuple[QLabel, _IconKey | None]:
        """The row's icon; a generic one stands in while an SVG is rendered."""
        png = key = None
        for path in self._recorded(record):
            if path.parent == self._ctx.paths.icons:
                try:
                    info = os.stat(path)
                    key = (str(path), info.st_size, info.st_mtime_ns)
                    if key in self._previews:
                        png = self._previews[key]
                    else:
                        data, ext = read_icon_file(path)
                        if ext == "png":
                            png = data
                        elif ext == "svg":
                            self._pending[key] = data
                except (OSError, ValueError):
                    pass
                break
        label = QLabel()
        label.setFixedSize(_ICON_SIZE, _ICON_SIZE)
        label.setPixmap(self._pixmap(png))
        return label, key

    def _pixmap(self, png: bytes | None) -> QPixmap:
        pixmap = render_icon(png, "png")
        if pixmap is None:
            fallback = self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon)
            pixmap = QIcon.fromTheme("application-x-executable", fallback).pixmap(
                _ICON_SIZE, _ICON_SIZE)
        return pixmap.scaled(_ICON_SIZE, _ICON_SIZE, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)

    def _render_next(self) -> None:
        if self._closing or self._renders.busy or not self._pending:
            return
        key, data = next(iter(self._pending.items()))
        runner = self._ctx.runner
        self._renders.start(lambda progress: render_svg(data, runner),
                            lambda outcome: self._rendered(key, outcome))

    def _rendered(self, key: _IconKey, outcome: Outcome) -> None:
        if outcome.error is not None:
            _log.error("rendering %s failed\n%s", key[0], outcome.traceback)
        self._previews[key] = outcome.result
        self._pending.pop(key, None)
        # The rows may have been rebuilt meanwhile, so they are looked up now.
        for row in self.rows.values():
            if row.icon_key == key:
                row.icon_label.setPixmap(self._pixmap(outcome.result))
        self._render_next()

    # Dialogs

    def _box(self, icon: QMessageBox.Icon, title: str, text: str) -> QMessageBox:
        box = QMessageBox(self._window)
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return box

    def _ask(self, title: str, text: str, action: str) -> bool:
        """A yes/no question whose default is to do nothing."""
        if self._closing:
            return False
        box = self._box(QMessageBox.Icon.Warning, title, text)
        yes = box.addButton(action, QMessageBox.ButtonRole.DestructiveRole)
        no = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        box.exec()
        answer = box.clickedButton() is yes
        box.deleteLater()
        # The window may have been closed while the question was open.
        return answer and not self._closing

    def _tell(self, title: str, text: str,
              icon: QMessageBox.Icon = QMessageBox.Icon.Warning) -> None:
        if self._closing:
            return
        box = self._box(icon, title, text)
        box.addButton(QMessageBox.StandardButton.Ok)
        box.exec()
        box.deleteLater()

    def _listing(self, record: Record, *, existing: bool = False) -> str:
        """What an uninstall removes."""
        left = old_desktop_copies(record, self._ctx.paths)
        lines = []
        for recorded, path in zip(record.paths, self._recorded(record)):
            if path not in left and (not existing or os.path.lexists(path)):
                folder = "/ (folder)" if recorded.type == "dir" else ""
                lines.append(clean(path) + folder)
        return "\n".join(lines)

    # Uninstall

    def _uninstall(self, record: Record) -> None:
        if self._window.handler_for(record.kind) is None:
            self._tell("Cannot uninstall",
                       f"This version cannot uninstall {_KINDS[record.kind]} apps.")
            return
        if record.paths:
            effect = f"These will be moved to the trash:\n{self._listing(record)}"
        else:
            effect = "No files are recorded for this app."
        left = [p for p in old_desktop_copies(record, self._ctx.paths) if os.path.lexists(p)]
        if left:
            effect += ("\n\nThis launcher in an earlier Desktop folder stays. "
                       "You can delete it yourself:\n" + "\n".join(map(clean, left)))
        settings = ("Settings the app keeps elsewhere are kept. "
                    "Anything saved inside its own folder goes with it."
                    if _has_folder(record) else "Your settings for the app are kept.")
        text = f"Uninstall {clean(record.name, 200)}?\n\n{effect}\n\n{settings}"
        if self._ask("Uninstall", text, "Uninstall"):
            self._start(record, {})

    def _start(self, record: Record, decisions: dict[str, bool]) -> None:
        handler = self._window.handler_for(record.kind)
        # Only this session's answers count, never such keys found in a record file.
        extra = {k: v for k, v in record.extra.items() if k not in (_FORCE, _DELETE)}
        copy = dataclasses.replace(record, extra={**extra, **decisions})
        # If another job is running this returns False and the window says so;
        # nothing here depends on the callback then.
        self._window.start_uninstall(
            copy, handler, lambda error: self._uninstalled(record, decisions, error))

    def _uninstalled(self, record: Record, decisions: dict[str, bool],
                     error: BaseException | None) -> None:
        if error is None:
            return    # records_changed has refreshed the list
        self.refresh()    # part of the files may be gone by now
        if self._closing or isinstance(error, Cancelled):
            return
        name = clean(record.name, 200)
        if isinstance(error, ChangedFile):
            changed = "\n".join(clean(p) for p in getattr(error, "paths", [error.path]))
            fate = ("They will be permanently deleted. This cannot be undone."
                    if decisions.get(_DELETE) else "They will be moved to the trash.")
            text = (f"These files of {name} were changed after it was installed:\n{changed}"
                    f"\n\nUninstall anyway? {fate}")
            if self._ask("Changed files", text, "Uninstall anyway"):
                self._start(record, {**decisions, _FORCE: True})
        elif isinstance(error, TrashFailed):
            text = (f"{clean(error)}\n\nDelete {name} permanently instead? "
                    "This cannot be undone. Some of its files may already be in the trash. "
                    "These will be deleted:\n" + self._listing(record, existing=True))
            if _has_folder(record):
                text += "\n\nAnything saved inside the app's own folder is deleted too."
            if self._ask("Cannot move to the trash", text, "Delete permanently"):
                self._start(record, {**decisions, _DELETE: True})
        elif isinstance(error, InstallError):
            self._tell("Uninstall failed", clean(error))
        else:
            _log.error("uninstall of %s failed", record.id, exc_info=error)
            self._tell("Uninstall failed", _GENERIC_ERROR)

    # What is installed now

    def _check_states(self) -> None:
        """Look, on a worker, at what the rows shown now stand for."""
        if self._closing or self._states.busy or not self._states_wanted:
            return
        self._states_wanted = False
        ctx, handler_for = self._ctx, self._window.handler_for
        records = [row.record for row in self.rows.values()]

        def look(record: Record, progress: Progress) -> InstalledApp | RpmStatus | str:
            """An answer, or why there is none."""
            try:
                handler = handler_for(record.kind)
                if handler is None:
                    raise InstallError(f"{_KINDS[record.kind]} apps are not supported.")
                if record.kind == "rpm":
                    return handler.status(record, ctx)
                return handler.installed_app(record, ctx, progress, quick=True)
            except InstallError as error:
                _log.warning("%s cannot be checked: %s", record.id, error)
                return str(error)
            except Exception:    # one bad record must not hide what is known of the others
                _log.exception("checking %s failed", record.id)
                return _GENERIC_ERROR

        def job(progress: Progress) -> dict[str, InstalledApp | RpmStatus | str]:
            found = {}
            for record in records:
                if progress.cancelled():
                    break
                found[record.id] = look(record, progress)
            return found

        def done(outcome: Outcome) -> None:
            self._checked_at = time.monotonic()
            if outcome.error is not None:
                _log.error("checking the installed apps failed\n%s", outcome.traceback)
            if self._states_wanted:    # out of date already
                self._check_states()
                return
            for app_id, found in (outcome.result or {}).items():
                row = self.rows.get(app_id)
                if row is None:
                    continue
                if isinstance(found, RpmStatus):
                    row.show_rpm_status(found)
                elif isinstance(found, InstalledApp):
                    row.show_app(found)
                elif row.record.kind == "rpm":
                    row.show_unchecked(found)

        self._states.start(job, done)

    # RPM packages

    def _rpm_action(self, record: Record) -> None:
        state = self.rows[record.id].rpm_state
        if state in ("ours", "updated"):
            self._uninstall_rpm(record)
        elif state == "gone":
            self._forget_rpm(record, "The package is no longer installed. "
                                     "Only its entry here is removed.")
        elif state == "changed":
            self._forget_changed_rpm(record)

    def _uninstall_rpm(self, record: Record) -> None:
        ctx, handler = self._ctx, self._window.handler_for("rpm")

        def done(outcome: Outcome) -> None:
            self._window.notice_label.clear()
            removal: RpmRemoval | None = outcome.result
            if outcome.error is not None:
                self._rpm_failed(record, "Cannot uninstall", outcome.error)
            elif removal is None:    # no longer installed
                self.refresh()
            elif self._ask("Uninstall", _removal_text(record, removal), "Uninstall"):
                self._window.start_uninstall(record, handler, uninstalled, removal.build)

        def uninstalled(error: BaseException | None) -> None:
            if error is not None:
                self._rpm_failed(record, "Uninstall failed", error)

        self._window.run_job(
            lambda progress: handler.plan_removal(record, ctx, progress), done)

    def _forget_changed_rpm(self, record: Record) -> None:
        ctx, handler = self._ctx, self._window.handler_for("rpm")

        def done(outcome: Outcome) -> None:
            self._window.notice_label.clear()
            if outcome.error is not None:
                self._rpm_failed(record, "Cannot remove from the list", outcome.error)
                return
            self._forget_rpm(record, "Only its entry here is removed. The package stays installed."
                             + _command_text(outcome.result))

        self._window.run_job(lambda progress: handler.removal_command(record, ctx), done)

    def _forget_rpm(self, record: Record, effect: str) -> None:
        ctx, handler = self._ctx, self._window.handler_for("rpm")
        name = clean(record.name, 200)
        if not self._ask("Remove from list", f"Remove {name} from the list?\n\n{effect}",
                         "Remove from list"):
            return

        def done(outcome: Outcome) -> None:
            if outcome.error is not None:
                self._rpm_failed(record, "Cannot remove from the list", outcome.error)
            else:
                self._window.records_changed.emit()

        self._window.run_job(lambda progress: handler.forget(record, ctx), done)

    def _rpm_failed(self, record: Record, title: str, error: BaseException) -> None:
        self.refresh()
        if isinstance(error, Cancelled):
            return
        if isinstance(error, Unconfirmed):    # it may well be uninstalled
            title = "Uninstall needs attention"
        if isinstance(error, InstallError):
            self._tell(title, clean_lines(error))
        else:
            _log.error("%s: %s", title, record.id, exc_info=error)
            self._tell(title, _GENERIC_ERROR)

    # Clean up

    def _clean_up(self, record: Record) -> None:
        records = self._ctx.records
        # An RPM's files are the package manager's; none of them is touched here.
        if record.kind != "rpm":
            try:
                effect = records.cleanup_effect(record)
            except UnusableJournal as error:
                self._forget_record(record.id, clean(record.name, 200), clean_lines(error))
                return
            except InstallError as error:
                self._tell("Clean up failed", clean_lines(error))
                return
            if effect is None:    # another window did it
                self.refresh()
                return
            if not self._ask("Clean up", _cleanup_text(record, effect), "Clean up"):
                return

        def job(progress: Progress) -> list[str]:
            return records.cleanup(record)

        def done(outcome: Outcome) -> None:
            self._window.records_changed.emit()    # even a failure may have removed files
            error = outcome.error
            if isinstance(error, UnusableJournal):
                self._forget_record(record.id, clean(record.name, 200), clean_lines(error),
                                    record)
            elif isinstance(error, InstallError):
                self._tell("Clean up failed", clean_lines(error))
            elif error is not None:
                _log.error("clean up of %s failed\n%s", record.id, outcome.traceback)
                self._tell("Clean up failed", _GENERIC_ERROR)
            else:
                notes = list(outcome.result or [])
                current = records.get(record.id)
                if current is not None and current.state == "installed":
                    warnings = current.extra.get("warnings")
                    if isinstance(warnings, list):
                        notes += warnings
                if notes:
                    self._tell("Clean up", "\n".join(clean(note) for note in notes),
                               QMessageBox.Icon.Information)

        self._window.run_job(job, done)

    def _remove_unreadable(self, app_id: str) -> None:
        self._forget_record(app_id, app_id, (
            "Its install record is damaged, or a newer version of Landed wrote it. "
            "If you have a newer version, use that instead."))

    def _forget_record(self, app_id: str, name: str, reason: str,
                       record: Record | None = None) -> None:
        """The way on when a record or journal is unusable. Nothing is deleted."""
        if not (is_rpm_app_id(app_id) if record is None else record.kind == "rpm"):
            self._set_aside(app_id, (
                f"{reason}\n\nRemove {name} from the list? None of its files are removed, and the "
                "record is kept under another name. You can then install the app again."))
            return
        ctx, handler = self._ctx, self._window.handler_for("rpm")

        # Only for a package that this app surely added: others may have been there all along.
        ours = record is not None and record.extra.get("owned") is True
        if record is None:
            whose = ("If the package is installed, it stays installed. This app cannot tell any "
                     "more whether it added the package, so it will not offer to uninstall it.")
        elif ours:
            whose = ("If the package is installed, it stays installed, and this app can no longer "
                     "uninstall it.")
        else:
            whose = ("The package was not added by this app. If it is installed, it stays "
                     "installed.")

        def look(progress: Progress) -> str | None:
            return handler.removal_command(record, ctx) if ours and handler else None

        def done(outcome: Outcome) -> None:
            self._window.notice_label.clear()
            self._set_aside(app_id, (
                f"{reason}\n\nRemove {name} from the list? {whose} The record is kept under "
                "another name.") + _command_text(outcome.result))

        self._window.run_job(look, done)

    def _set_aside(self, app_id: str, text: str) -> None:
        left = [clean(path) for path in self._ctx.records.left_items(app_id)]
        if left := [path for path in left if path not in text]:
            text += ("\n\nThese may be left from that install. A name with .old- is an earlier "
                     "version, with anything saved in it. Look at them first:\n" + "\n".join(left))
        if not self._ask("Remove from list", text, "Remove from list"):
            return
        try:
            kept = self._ctx.records.set_aside(app_id)
        except InstallError as error:
            self._tell("Cannot remove from the list", clean_lines(error))
        else:
            self._tell("Remove from list", f"The record is now at {clean(kept)}.",
                       QMessageBox.Icon.Information)
        self._window.records_changed.emit()

    # Open and show files

    def _open(self, record: Record) -> None:
        name = clean(record.name, 200)

        def report(text: str, failed: bool, output: str) -> None:
            self._window.launch_notice("")
            if failed:
                self._tell(f"Open {name}",
                           f"{name}: {text}" + (f"\n\n{_last_lines(output)}" if output else ""))
            elif self.isVisible():
                self._window.launch_notice(f"{name}: {text}")

        if self._window.launch(record, report):
            self._window.launch_notice(f"{name}: Starting…")

    def _folder(self, record: Record) -> Path | None:
        """The install folder of an archive, else the folder that holds the program."""
        paths = self._ctx.paths
        recorded = list(zip(record.paths, self._recorded(record)))
        if record.kind == "archive":
            return next((p for r, p in recorded if r.type == "dir"), None)
        left = old_desktop_copies(record, paths)
        files = [p for r, p in recorded if r.type == "file" and p not in left
                 and p.parent not in (paths.icons, paths.launchers, paths.desktop)]
        return files[0].parent if files else None

    def _show_files(self, record: Record) -> None:
        folder = self._folder(record)
        if folder is None or not folder.is_absolute() or not os.path.isdir(folder):
            self._tell("Show files",
                       f"The folder of {clean(record.name, 200)} cannot be found.")
            return
        runner = self._ctx.runner

        def job(progress: Progress) -> RunResult:
            return runner.run([GIO, "open", str(folder)], timeout=OPEN_TIMEOUT)

        def done(outcome: Outcome) -> None:
            if isinstance(outcome.error, RunError):
                reason = clean(outcome.error)
            elif outcome.error is not None:
                _log.error("opening %s failed\n%s", folder, outcome.traceback)
                reason = _GENERIC_ERROR
            elif outcome.result.code != 0:
                reason = f"gio open exited with code {outcome.result.code}."
            else:
                return
            self._tell("Show files", f"Could not open {clean(folder)}.\n{reason}")

        self._window.run_job(job, done)


def _has_folder(record: Record) -> bool:
    return any(recorded.type == "dir" for recorded in record.paths)


def _command_text(command: str | None) -> str:
    """How to remove a package that stays installed, if that is certain."""
    if command is None:
        return ""
    return (f"\n\nTo remove the package, run in a terminal:\n{command}\n"
            "Continue only if exactly one package is listed.")


def _cleanup_text(record: Record, effect: CleanupEffect) -> str:
    """The question before an interrupted AppImage or archive install is cleaned up."""
    name = clean(record.name, 200)
    if effect.finish:
        parts = [f"Clean up {name}?", "Everything was already in place, so the app is kept."]
    else:
        parts = [f"Clean up {name}?", "What was installed is removed." + (
            " The version that was there before is put back." if effect.restores else "")]
    if effect.trash:
        parts.append("These will be moved to the trash, with anything saved inside them:\n"
                     + "\n".join(map(clean, effect.trash)))
    return "\n\n".join(parts)


def _last_lines(output: str) -> str:
    """What fits into a dialog; the reason usually comes last. The log has the rest."""
    return "\n".join(line if len(line) <= _MAX_LINE else line[:_MAX_LINE] + "…"
                     for line in output.split("\n")[-_MAX_LINES:])


def _date(installed_at: str) -> str:
    try:
        return datetime.fromisoformat(installed_at).astimezone().strftime("%Y-%m-%d")
    except (ValueError, OverflowError, OSError):
        return clean(installed_at, 40)


def _build_version(build: RpmBuild) -> str:
    return (f"{build.epoch}:" if build.epoch else "") + f"{build.version}-{build.release}"


def _removal_text(record: Record, removal: RpmRemoval) -> str:
    """The question before a package is removed."""
    name = clean(record.name, 200)
    parts = [f"Uninstall {name}?",
             "The package manager will remove this one package: "
             f"{clean(removal.build.name, 200)} {clean(_build_version(removal.build), 200)}\n"
             "Its files do not go to the trash. "
             "Packages that were installed along with it stay installed."]
    if removal.updated:
        parts.append(f"You installed {clean(record.version, 200)} with this app; "
                     "system updates have changed it since.")
    parts += [clean(note) for note in removal.notes]
    if removal.ghosts:
        shown = [clean(path) for path in removal.ghosts[:_MAX_GHOSTS]]
        if len(removal.ghosts) > _MAX_GHOSTS:
            shown.append(f"and {len(removal.ghosts) - _MAX_GHOSTS} more")
        parts.append("These files will be deleted too, even if you or another program made "
                     "them:\n" + "\n".join(shown))
    if removal.unchecked:
        parts.append(f"{removal.unchecked} paths of the package cannot be checked without "
                     "administrator rights. Files there will be deleted too.")
    if not removal.ghosts and not removal.unchecked:
        parts.append("Your settings for the app are kept.")
    return "\n\n".join(parts)
