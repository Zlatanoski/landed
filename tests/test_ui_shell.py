"""The main window, offscreen, with a fake handler."""

from __future__ import annotations

import base64
import dataclasses
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import FakeRunner
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton, QApplication, QComboBox, QFileDialog, QFormLayout, QLabel, QLineEdit,
    QProxyStyle, QPushButton, QStyle, QWidget,
)

from app_installer.desktop_entry import render
from app_installer.handlers.base import Cancelled, Context, InstallError
from app_installer.handlers.common import apply_overrides, collect_overrides
from app_installer.model import (
    Candidate, DesktopEntry, Notice, Plan, PlannedPath, Record, RecordedPath, plan_to_json,
    shorten_path,
)
from app_installer.system import RunError, SubprocessRunner
from app_installer.ui import confirm_page as confirm_module
from app_installer.ui import main_window as window_module
from app_installer.ui.confirm_page import MAX_ICON_BYTES, read_icon_file, render_icon
from app_installer.ui.main_window import MainWindow

SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>'


class SvgRunner(FakeRunner):
    """The fake runner, except that the SVG renderer really runs."""

    def run(self, argv, **kwargs):
        if argv[0] == sys.executable and argv[-1].endswith("svg_child.py"):
            return SubprocessRunner().run(argv, **kwargs)
        return super().run(argv, **kwargs)


@pytest.fixture
def fake_runner() -> FakeRunner:
    return SvgRunner()


def png_bytes() -> bytes:
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(0xFF0000)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data.data())


def make_plan(ctx: Context, source: Path, *, kind: str = "appimage", **changes) -> Plan:
    paths = ctx.paths
    if kind == "archive":
        program = PlannedPath(paths.opt / "demo", "dir", "program")
    else:
        program = PlannedPath(paths.applications / "demo.AppImage", "file", "program")
    values = dict(
        kind=kind, app_id="demo", name="Demo", original_name="Demo", version="1.0",
        source=source, source_sha256="ab" * 32, source_size=3, source_mtime_ns=1,
        mode="install", existing_version=None,
        paths=[
            program,
            PlannedPath(paths.icons / "demo.png", "file", "icon"),
            PlannedPath(paths.launchers / "demo.desktop", "file", "launcher"),
            PlannedPath(paths.desktop / "demo.desktop", "file", "desktop_copy"),
        ],
        launcher=DesktopEntry(app_id="demo", name="Demo", program=program.path,
                              args=["%U"], icon=paths.icons / "demo.png"),
        icon_bytes=png_bytes(), icon_ext="png", mime_types=["x-scheme-handler/demo"],
        register_mime=True, desktop_copy=True, program=None, candidates=[],
        warnings=[], blockers=[], extra={},
    )
    values.update(changes)
    return Plan(**values)


def make_record(plan: Plan, **extra) -> Record:
    return Record(schema=1, id=plan.app_id, name=plan.name, kind=plan.kind,
                  version=plan.version, state="installed", installed_at="now", source={},
                  paths=[], replaced=[], user_overrides={}, mime_types=[], extra=extra)


def put_on_disk(ctx: Context, plan: Plan, *, terminal: bool = False, **extra) -> Record:
    """The record of an installed app whose program and launcher really are there."""
    program, launcher = plan.launcher.program, ctx.paths.launchers / "demo.desktop"
    for path, data in ((program, "abc"), (launcher, render(
            dataclasses.replace(plan.launcher, terminal=terminal)))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    main = ctx.paths.opt / "demo" if plan.kind == "archive" else program
    recorded = [RecordedPath(shorten_path(main, ctx.paths.home),
                             "dir" if plan.kind == "archive" else "file", None),
                RecordedPath(shorten_path(launcher, ctx.paths.home), "file", None)]
    return dataclasses.replace(make_record(plan, **extra), paths=recorded)


class FakeHandler:
    kind = "appimage"

    def __init__(self) -> None:
        self.make: Callable[[Path], Plan] | None = None
        self.on_install: Callable | None = None
        self.on_inspect: Callable | None = None
        self.on_uninstall: Callable | None = None
        self.supported = True
        self.inspected: list[Path] = []
        self.installed: list[Plan] = []
        self.threads: list[threading.Thread] = []

    def detect(self, path: Path) -> bool:
        self.threads.append(threading.current_thread())
        return self.supported

    def inspect(self, path, ctx, progress) -> Plan:
        self.inspected.append(path)
        if self.on_inspect:
            self.on_inspect(progress)
        return self.make(path)

    def install(self, plan, ctx, progress) -> Record:
        self.threads.append(threading.current_thread())
        self.installed.append(plan)
        if self.on_install:
            return self.on_install(plan, progress) or make_record(plan)
        return make_record(plan)

    def uninstall(self, record, ctx, progress) -> None:
        self.threads.append(threading.current_thread())
        progress.step("Removing")
        if self.on_uninstall:
            self.on_uninstall()


def wait_until_cancelled(progress) -> None:
    deadline = time.monotonic() + 5
    while not progress.cancelled():
        assert time.monotonic() < deadline, "never cancelled"
        time.sleep(0.005)
    raise Cancelled()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "Demo.AppImage"
    path.write_bytes(b"abc")
    return path


@pytest.fixture
def handler(ctx: Context, source: Path) -> FakeHandler:
    fake = FakeHandler()
    fake.make = lambda path: make_plan(ctx, path)
    return fake


@pytest.fixture
def window(qtbot, ctx: Context, handler: FakeHandler):
    win = MainWindow(ctx, [handler])
    qtbot.addWidget(win)
    win.show()
    yield win
    # No test may leave a thread behind.
    win._jobs.cancel()
    qtbot.waitUntil(lambda: not win._jobs.busy and not win._launches.busy)


def drop(window: MainWindow, urls: list[QUrl]) -> QDropEvent:
    mime = QMimeData()
    mime.setUrls(urls)
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    buttons, modifiers = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    enter = QDragEnterEvent(QPoint(10, 10), actions, mime, buttons, modifiers)
    QApplication.sendEvent(window, enter)
    assert enter.isAccepted()
    event = QDropEvent(QPointF(10, 10), actions, mime, buttons, modifiers)
    event.setDropAction(Qt.DropAction.MoveAction)    # what the file manager proposes
    event.ignore()
    QApplication.sendEvent(window, event)
    return event


def wait_page(qtbot, window: MainWindow, page: QWidget) -> None:
    qtbot.waitUntil(lambda: window.stack.currentWidget() is page)


def to_confirm(qtbot, window: MainWindow, source: Path):
    window.open_file(source)
    wait_page(qtbot, window, window.confirm_page)
    return window.confirm_page


def install(qtbot, window: MainWindow) -> None:
    window.confirm_page.action_button.click()
    wait_page(qtbot, window, window.result_page)


# Drop and file choice

def test_drop_reaches_confirm_as_a_copy(qtbot, window, handler, source) -> None:
    event = drop(window, [QUrl.fromLocalFile(str(source))])
    assert event.isAccepted() and event.dropAction() == Qt.DropAction.CopyAction
    wait_page(qtbot, window, window.confirm_page)
    assert handler.inspected == [source]
    assert handler.threads[0] is not threading.main_thread()


def test_dropped_symlink_is_resolved_once(qtbot, window, handler, source, tmp_path) -> None:
    link = tmp_path / "link"
    link.symlink_to(source)
    drop(window, [QUrl.fromLocalFile(str(link))])
    wait_page(qtbot, window, window.confirm_page)
    assert handler.inspected == [source]
    assert window.confirm_page.source_label.text() == str(source)


@pytest.mark.parametrize("urls, reason", [
    (lambda s, d: [QUrl("https://example.org/a.AppImage")], "on this computer"),
    (lambda s, d: [QUrl.fromLocalFile(str(s))] * 2, "one file"),
    (lambda s, d: [QUrl.fromLocalFile(str(d))], "regular file"),
    (lambda s, d: [QUrl.fromLocalFile(str(d / "missing"))], "regular file"),
], ids=["remote", "two", "folder", "missing"])
def test_bad_drops_are_refused(window, handler, source, tmp_path, urls, reason) -> None:
    event = drop(window, urls(source, tmp_path))
    assert not event.isAccepted()
    assert reason in window.notice_label.text()
    assert "\n" not in window.notice_label.text()
    assert window.stack.currentWidget() is window.home_page
    assert not window._jobs.busy and not handler.inspected


def test_choose_file_button(qtbot, window, handler, source, monkeypatch) -> None:
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(source), ""))
    window.home_page.choose_button.click()
    wait_page(qtbot, window, window.confirm_page)
    assert handler.inspected == [source]


def test_unsupported_file_is_blocked(qtbot, window, handler, source) -> None:
    handler.supported = False
    window.open_file(source)
    wait_page(qtbot, window, window.blocked_page)
    assert "not a valid AppImage" in window.blocked_page.reason_label.text()


def test_an_unsupported_file_is_explained_on_the_worker(
        qtbot, window, handler, tmp_path, monkeypatch) -> None:
    threads, real = [], window_module.explain

    def explain(path: Path) -> str:
        threads.append(threading.current_thread())
        return real(path)

    monkeypatch.setattr(window_module, "explain", explain)
    file = tmp_path / "demo.AppImage"
    file.write_bytes(b"!<arch>\ndebian-binary")
    to_confirm(qtbot, window, file)
    assert threads == []    # a handler takes it
    handler.supported = False
    window.open_file(file)
    wait_page(qtbot, window, window.blocked_page)
    assert "Debian and Ubuntu" in window.blocked_page.reason_label.text()
    assert len(threads) == 1 and threads[0] is not threading.main_thread()


def test_first_matching_handler_wins(qtbot, ctx, source) -> None:
    first, second, third = FakeHandler(), FakeHandler(), FakeHandler()
    first.supported = False
    second.make = third.make = lambda path: make_plan(ctx, path)
    second.kind, third.kind = "archive", "rpm"
    window = MainWindow(ctx, [first, second, third])
    qtbot.addWidget(window)
    to_confirm(qtbot, window, source)
    assert second.inspected and not first.inspected and not third.inspected
    assert window.handler_for("archive") is second and window.handler_for("appimage") is first


# Blocked and inspect failures

def test_blocker_shows_no_action_button(qtbot, window, handler, ctx, source) -> None:
    handler.make = lambda path: make_plan(
        ctx, path, blockers=[Notice("wrong-arch", "Built for <b>arm</b>.")])
    window.open_file(source)
    wait_page(qtbot, window, window.blocked_page)
    assert window.blocked_page.reason_label.text() == "Built for <b>arm</b>."
    assert window.blocked_page.reason_label.textFormat() == Qt.TextFormat.PlainText
    shown = [b.text() for b in window.findChildren(QPushButton) if b.isVisible()]
    assert shown == ["Back"]


def test_inspect_errors(qtbot, window, handler, source) -> None:
    def unreadable(progress):
        raise InstallError("Cannot read it.")

    handler.on_inspect = unreadable
    window.open_file(source)
    wait_page(qtbot, window, window.blocked_page)
    assert window.blocked_page.reason_label.text() == "Cannot read it."

    def crash(progress):
        raise KeyError("boom-detail")

    handler.on_inspect = crash
    window.show_home()
    window.open_file(source)
    wait_page(qtbot, window, window.result_page)
    result = window.result_page
    assert "boom-detail" not in result.message_label.text()
    assert "boom-detail" in result.log_view.toPlainText() and result.log_view.isHidden()


def test_stale_result_of_a_cancelled_inspect_is_ignored(qtbot, window, handler, source) -> None:
    release = threading.Event()
    handler.on_inspect = lambda progress: release.wait(5)    # ignores cancel
    window.open_file(source)
    qtbot.waitUntil(lambda: bool(handler.inspected))
    window.inspecting_page.cancel_button.click()
    assert window.stack.currentWidget() is window.home_page

    window.open_file(source)     # the old job is still running
    assert "still running" in window.notice_label.text()
    release.set()
    qtbot.waitUntil(lambda: not window._jobs.busy)
    assert window.stack.currentWidget() is window.home_page
    assert len(handler.inspected) == 1


# Confirm

def test_confirm_shows_the_plan(qtbot, window, ctx, source) -> None:
    page = to_confirm(qtbot, window, source)
    text = page.paths_label.text()
    for planned in make_plan(ctx, source).paths:
        assert str(planned.path) in text
    assert page.exec_label.text() == f"Exec={ctx.paths.applications / 'demo.AppImage'} %U"
    assert page.name_edit.text() == "Demo"
    assert page.version_label.text() == "1.0"
    assert page.type_label.text() == "AppImage"
    assert page.hash_label.text() == "ab" * 6
    assert page.register_check.isChecked() and page.desktop_check.isChecked()
    assert page.mime_label.text() == "x-scheme-handler/demo"
    assert page.action_button.text() == "Install" and page.action_button.isEnabled()
    assert page.program_box.isHidden() and page.warnings_panel.isHidden()
    assert any("does not check whether they are safe" in label.text()
               for label in page.findChildren(QLabel))


def test_untrusted_text_is_shown_as_plain_text(qtbot, window, handler, ctx, source) -> None:
    handler.make = lambda path: make_plan(
        ctx, path, version="<b>v</b>", mime_types=["<b>m</b>"],
        warnings=[Notice("x", "<b>w</b>")])
    page = to_confirm(qtbot, window, source)
    labels = [lb for lb in page.findChildren(QLabel) if "<b>" in lb.text()]
    assert len(labels) == 3
    assert all(lb.textFormat() == Qt.TextFormat.PlainText for lb in labels)


@pytest.mark.parametrize("mode", ["repair", "upgrade", "downgrade"])
def test_action_label_follows_mode(qtbot, window, handler, ctx, source, mode) -> None:
    handler.make = lambda path: make_plan(ctx, path, mode=mode, existing_version="0.9")
    page = to_confirm(qtbot, window, source)
    assert page.action_button.text() == mode.capitalize()
    assert "0.9" in page.version_label.text()


def test_unchecked_initial_state_comes_from_the_plan(qtbot, window, handler, ctx, source) -> None:
    handler.make = lambda path: make_plan(ctx, path, register_mime=False, desktop_copy=False)
    page = to_confirm(qtbot, window, source)
    assert not page.register_check.isChecked() and not page.desktop_check.isChecked()
    assert str(ctx.paths.desktop) not in page.paths_label.text()


def test_without_a_desktop_folder_the_checkbox_is_off(
        qtbot, fake_runner, ctx, handler, source) -> None:
    ctx = dataclasses.replace(ctx, paths=dataclasses.replace(ctx.paths, desktop=None))
    window = MainWindow(ctx, [handler])
    qtbot.addWidget(window)
    window.show()

    def make(path: Path) -> Plan:
        with_folder = dataclasses.replace(ctx.paths, desktop=ctx.paths.home / "Desktop")
        plan = make_plan(dataclasses.replace(ctx, paths=with_folder), path)
        plan.paths.pop()
        return plan

    handler.make = make
    page = to_confirm(qtbot, window, source)
    assert not page.desktop_check.isEnabled() and not page.desktop_check.isChecked()
    assert "No launcher on the Desktop" in page.desktop_check.text()
    install(qtbot, window)
    assert handler.installed[0].desktop_copy is False


def test_replacing_unmanaged_items(qtbot, window, handler, ctx, source) -> None:
    def make(path):
        plan = make_plan(ctx, path, mode="upgrade", existing_version="0.9")
        plan.paths[3].replaces_unmanaged = True
        return plan

    handler.make = make
    page = to_confirm(qtbot, window, source)
    desktop = str(ctx.paths.desktop / "demo.desktop")
    assert page.action_button.text() == "Replace and install"
    assert desktop in page.warnings_label.text() and not page.warnings_panel.isHidden()
    page.desktop_check.setChecked(False)    # nothing gets replaced any more
    assert page.action_button.text() == "Upgrade"
    assert desktop not in page.paths_label.text() and page.warnings_panel.isHidden()


def test_edits_reach_install(qtbot, window, handler, ctx, source) -> None:
    page = to_confirm(qtbot, window, source)
    page.name_edit.setText("  My <App>  ")
    page.register_check.setChecked(False)
    page.desktop_check.setChecked(False)
    install(qtbot, window)
    plan = handler.installed[0]
    assert plan.name == plan.launcher.name == "My <App>"
    assert plan.register_mime is False and plan.desktop_copy is False
    # Only the allowed fields changed.
    untouched = make_plan(ctx, source)
    assert plan.paths == untouched.paths
    assert plan.launcher.program == untouched.launcher.program
    assert plan.launcher.icon == untouched.launcher.icon
    assert handler.threads[-1] is not threading.main_thread()


def test_name_rules(qtbot, window, source) -> None:
    page = to_confirm(qtbot, window, source)
    page.name_edit.setText("   ")
    assert not page.action_button.isEnabled()
    page.name_edit.setText("A\tB\x07C")
    assert page.plan.name == "ABC" and page.action_button.isEnabled()
    page.name_edit.setText("x" * 500)
    assert page.plan.name == "x" * 200


def test_archive_needs_a_program(qtbot, window, handler, ctx, source) -> None:
    handler.kind = "archive"
    handler.make = lambda path: make_plan(
        ctx, path, kind="archive", candidates=[Candidate("bin/a", 5), Candidate("bin/b", 5)])
    page = to_confirm(qtbot, window, source)
    assert not page.program_box.isHidden()
    assert not page.action_button.isEnabled()
    assert "Choose a program" in page.exec_label.text()
    page.action_button.click()
    assert window.stack.currentWidget() is page

    page.program_box.setCurrentIndex(2)
    assert page.plan.program == "bin/b" and page.action_button.isEnabled()
    assert page.exec_label.text() == f"Exec={ctx.paths.opt / 'demo' / 'bin/b'} %U"
    assert page.plan.launcher.program == ctx.paths.opt / "demo"    # display only
    page.program_box.setCurrentIndex(0)
    assert page.plan.program is None and not page.action_button.isEnabled()
    page.program_box.setCurrentIndex(1)
    install(qtbot, window)
    assert handler.installed[0].program == "bin/a"


def test_preselected_program(qtbot, window, handler, ctx, source) -> None:
    handler.make = lambda path: make_plan(
        ctx, path, kind="archive", program="b",
        candidates=[Candidate("a", 9), Candidate("b", 1)])
    page = to_confirm(qtbot, window, source)
    assert page.program_box.currentData() == "b" and page.program_box.count() == 2
    assert page.plan.program == "b"


def test_change_icon(qtbot, window, handler, ctx, source, tmp_path, monkeypatch) -> None:
    handler.make = lambda path: make_plan(ctx, path, icon_bytes=None, icon_ext=None)
    page = to_confirm(qtbot, window, source)
    icons = str(ctx.paths.icons)
    assert icons not in page.paths_label.text()

    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    page.set_icon_file(bad)
    assert page.icon_error.text() and "\n" not in page.icon_error.text()
    assert page.plan.icon_bytes is None

    good = tmp_path / "good.svg"
    good.write_bytes(SVG)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(good), ""))
    page.change_button.click()
    qtbot.waitUntil(lambda: page.ready)    # an SVG is checked on a worker first
    assert page.plan.icon_bytes == SVG and page.plan.icon_ext == "svg"
    assert str(ctx.paths.icons / "demo.svg") in page.paths_label.text()
    assert not page.icon_error.text()
    assert page.plan.launcher.icon == ctx.paths.icons / "demo.png"    # not ours to change


def test_icon_file_checks(tmp_path: Path) -> None:
    png = png_bytes()
    file = tmp_path / "f"
    file.write_bytes(png)
    assert read_icon_file(file) == (png, "png")
    file.write_bytes(png + b"\0" * (MAX_ICON_BYTES - len(png)))
    assert read_icon_file(file)[1] == "png"
    file.write_bytes(png + b"\0" * (MAX_ICON_BYTES - len(png) + 1))
    with pytest.raises(ValueError, match="5 MiB"):
        read_icon_file(file)
    for wrong in (tmp_path, tmp_path / "none"):
        with pytest.raises(ValueError, match="regular file"):
            read_icon_file(wrong)


def test_broken_icons_do_not_crash(qtbot, window, handler, ctx, source) -> None:
    for data, ext in [(b"\x89PNG\r\n\x1a\ngarbage", "png"), (b"<svg", "svg")]:
        assert render_icon(data, ext) is None
    assert render_icon(png_bytes(), "png") is not None
    assert render_icon(SVG, "svg") is None    # never decoded in this process
    assert render_icon(SVG, "png") is None    # no decoder is guessed from the content
    handler.make = lambda path: make_plan(ctx, path, icon_bytes=b"junk")
    page = to_confirm(qtbot, window, source)
    assert not page.icon_label.pixmap().isNull()


def test_unrenderable_exec_disables_install(qtbot, window, handler, ctx, source) -> None:
    handler.make = lambda path: make_plan(
        ctx, path, kind="archive", program="a\nb", candidates=[Candidate("a\nb", 1)])
    page = to_confirm(qtbot, window, source)
    assert "cannot be written" in page.exec_label.text()
    assert not page.action_button.isEnabled()


# Install, result, launch

def test_success_shows_warnings_and_emits(qtbot, window, handler, source) -> None:
    handler.on_install = lambda plan, progress: make_record(plan, warnings=["KDE <i>cache</i>"])
    changed = []
    window.records_changed.connect(lambda: changed.append(True))
    to_confirm(qtbot, window, source)
    install(qtbot, window)
    result = window.result_page
    assert result.title_label.text() == "Installed Demo"
    assert result.details_label.text() == "KDE <i>cache</i>"
    assert not result.launch_button.isHidden() and changed == [True]


def test_cancel_slow_install_ends_on_failure_page(qtbot, window, handler, ctx, source) -> None:
    def slow(plan, progress):
        progress.step("Copying", 0.5)
        wait_until_cancelled(progress)

    handler.on_install = slow
    changed = []
    window.records_changed.connect(lambda: changed.append(True))
    page = to_confirm(qtbot, window, source)
    svg = source.with_name("new.svg")
    svg.write_bytes(SVG)
    page.set_icon_file(svg)    # the report must follow the icon really written
    qtbot.waitUntil(lambda: page.ready)
    window.confirm_page.action_button.click()
    assert window.stack.currentWidget() is window.progress_page
    qtbot.waitUntil(lambda: window.progress_page.bar.value() == 500)
    assert window.progress_page.step_label.text() == "Copying"

    event = drop(window, [QUrl.fromLocalFile(str(source))])
    assert not event.isAccepted() and "still running" in window.notice_label.text()
    assert window.start_uninstall(None, handler, lambda error: None) is False

    window.progress_page.cancel_button.click()
    wait_page(qtbot, window, window.result_page)
    result = window.result_page
    assert result.title_label.text() == "Cancelled"
    assert "What was rolled back" in result.details_label.text()
    program = ctx.paths.applications / "demo.AppImage"
    assert f"{program}: nothing left behind" in result.details_label.text()
    assert f"{ctx.paths.icons / 'demo.svg'}: nothing left" in result.details_label.text()
    assert result.launch_button.isHidden() and not changed and len(handler.inspected) == 1


@pytest.mark.parametrize("error, shown", [
    (InstallError("The source file changed."), "The source file changed."),
    (OSError("secret-detail"), "unexpected"),
])
def test_install_failures(qtbot, window, handler, ctx, source, error, shown) -> None:
    launcher = ctx.paths.launchers / "demo.desktop"

    def fail(plan, progress):
        launcher.parent.mkdir(parents=True)
        launcher.write_text("left over")
        raise error

    handler.on_install = fail
    to_confirm(qtbot, window, source)
    install(qtbot, window)
    result = window.result_page
    assert shown in result.message_label.text()
    assert f"{launcher}: WARNING: still there" in result.details_label.text()
    if isinstance(error, OSError):
        assert "secret-detail" not in result.message_label.text()
        assert "secret-detail" in result.log_view.toPlainText()
        assert result.log_view.isHidden()
        result.log_button.click()
        assert not result.log_view.isHidden()


# Uninstall API and widget slot

def test_start_uninstall(qtbot, window, handler, ctx, source) -> None:
    record = make_record(make_plan(ctx, source))
    changed, results = [], []
    window.records_changed.connect(lambda: changed.append(True))
    assert window.start_uninstall(record, handler, results.append)
    qtbot.waitUntil(lambda: results == [None])
    assert changed == [True] and handler.threads[-1] is not threading.main_thread()

    failure = InstallError("no")

    def fail():
        raise failure

    handler.on_uninstall = fail
    assert window.start_uninstall(record, handler, results.append)
    qtbot.waitUntil(lambda: len(results) == 2)
    assert results[1] is failure and changed == [True]


def test_installed_widget_slot(window) -> None:
    widget = QLabel("list")
    window.set_installed_widget(widget)
    assert widget.isVisible() and widget.parent() is window.home_page


# Long and short texts on the result page

LONG = "\n".join(f"  - problem {n}: " + "nothing provides libsomething " * 5 for n in range(30))


@pytest.mark.parametrize("message, details", [(LONG, ""), ("", LONG), (LONG, LONG)])
def test_long_results_can_be_read_to_the_end(qtbot, window, message, details) -> None:
    page = window.result_page
    page.show_result("Install failed", message, details, "a log")
    window._show(page)
    bar = page.texts.verticalScrollBar()
    qtbot.waitUntil(lambda: bar.maximum() > 0)
    for label in (page.message_label, page.details_label):
        assert label.height() >= label.heightForWidth(label.width())
    # The rest of the page stays in view.
    inside = page.rect()
    page.log_button.click()
    qtbot.wait(20)
    for widget in (page.title_label, page.log_button, page.log_view, page.done_button):
        assert inside.contains(widget.geometry())
    assert page.log_view.height() >= 100 and page.texts.height() >= 100
    bar.setValue(bar.maximum())
    page.show_result("Install failed", LONG)
    qtbot.wait(20)
    assert bar.value() == 0    # the next result starts at its top


def test_short_results_keep_the_log_button_below_the_text(qtbot, window) -> None:
    page = window.result_page
    # First a long one: its height must not stick.
    for message in (LONG, "It broke."):
        page.show_result("Install failed", message, "One warning.", "a log")
        window._show(page)
        qtbot.wait(20)
    assert page.texts.verticalScrollBar().maximum() == 0
    assert page.texts.height() < 80
    bottom = page.texts.geometry().bottom()
    assert bottom < page.launch_label.y() < page.log_button.y() < bottom + 60
    page.log_button.click()
    qtbot.wait(20)
    assert page.log_view.height() > 300


# Closing

def test_close_during_a_job_cancels_and_waits(qtbot, window, handler, source) -> None:
    seen = []

    def slow(plan, progress):
        try:
            wait_until_cancelled(progress)
        finally:
            time.sleep(0.05)    # the rollback
            seen.append("done")

    handler.on_install = slow
    to_confirm(qtbot, window, source)
    window.confirm_page.action_button.click()
    assert window.close() is True
    assert seen == ["done"]


def test_close_does_not_block_on_a_job_that_will_not_stop(
        qtbot, window, handler, source, monkeypatch) -> None:
    monkeypatch.setattr(window_module, "CLOSE_WAIT_MS", 50)
    release = threading.Event()
    handler.on_install = lambda plan, progress: release.wait(10) and None
    to_confirm(qtbot, window, source)
    window.confirm_page.action_button.click()
    started = time.monotonic()
    assert window.close() is False
    assert time.monotonic() - started < 5
    assert window.isVisible() and "closing" in window.notice_label.text()
    release.set()
    qtbot.waitUntil(lambda: not window.isVisible())


# SVG icons are only ever rendered by the child process

def svg_plan(ctx, data=SVG):
    return lambda path: make_plan(ctx, path, icon_bytes=data, icon_ext="svg")


def test_vendor_svg_is_rendered_on_the_worker(qtbot, window, handler, ctx, source,
                                              monkeypatch) -> None:
    threads = []
    real = window_module.render_svg

    def render(data, runner):
        threads.append(threading.current_thread())
        return real(data, runner)

    monkeypatch.setattr(window_module, "render_svg", render)
    handler.make = svg_plan(ctx)
    page = to_confirm(qtbot, window, source)
    assert threads and threads[0] is not threading.main_thread()
    assert page.plan.icon_bytes == SVG and page.plan.icon_ext == "svg"
    assert page.icon_label.pixmap().toImage().pixelColor(30, 30).name() == "#000000"
    assert page.warnings_panel.isHidden() and page.ready


def test_vendor_svg_that_cannot_be_rendered_is_not_installed(
        qtbot, window, handler, ctx, source, tmp_path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    bad = SVG.replace(b"<rect", f'<image href="{fifo}"/><rect'.encode())
    handler.make = svg_plan(ctx, bad)
    page = to_confirm(qtbot, window, source)
    assert page.plan.icon_bytes is None and page.plan.icon_ext is None
    assert "will not be installed" in page.warnings_label.text()
    assert str(ctx.paths.icons) not in page.paths_label.text()
    install(qtbot, window)
    assert handler.installed[0].icon_bytes is None


def test_inspection_can_be_cancelled_while_the_icon_is_rendered(
        qtbot, window, handler, ctx, source, monkeypatch) -> None:
    release = threading.Event()
    started = threading.Event()

    def render(data, runner):
        started.set()
        release.wait(5)

    monkeypatch.setattr(window_module, "render_svg", render)
    handler.make = svg_plan(ctx)
    window.open_file(source)
    qtbot.waitUntil(started.is_set)
    window.inspecting_page.cancel_button.click()
    release.set()
    qtbot.waitUntil(lambda: not window._jobs.busy)
    assert window.stack.currentWidget() is window.home_page


@pytest.mark.parametrize("usable", [True, False])
def test_install_waits_for_a_chosen_svg(qtbot, window, ctx, source, tmp_path, monkeypatch,
                                        usable) -> None:
    release = threading.Event()
    preview = png_bytes() if usable else None
    monkeypatch.setattr(confirm_module, "render_svg",
                        lambda data, runner: release.wait(5) and preview)
    page = to_confirm(qtbot, window, source)
    chosen = tmp_path / "chosen.svg"
    chosen.write_bytes(SVG)
    page.set_icon_file(chosen)
    assert not page.ready and not page.change_button.isEnabled()
    page.name_edit.setText("Other")    # an edit must not enable the button again
    assert not page.ready and page.plan.icon_ext == "png"
    release.set()
    qtbot.waitUntil(lambda: page.ready)
    assert page.change_button.isEnabled()
    if usable:
        assert page.plan.icon_bytes == SVG and not page.icon_error.text()
    else:
        assert page.plan.icon_ext == "png" and "cannot be rendered" in page.icon_error.text()


def test_a_late_icon_check_does_not_touch_the_next_plan(
        qtbot, window, source, tmp_path, monkeypatch) -> None:
    release = threading.Event()
    monkeypatch.setattr(confirm_module, "render_svg",
                        lambda data, runner: release.wait(5) and png_bytes())
    page = to_confirm(qtbot, window, source)
    chosen = tmp_path / "chosen.svg"
    chosen.write_bytes(SVG)
    page.set_icon_file(chosen)
    window.show_home()
    page = to_confirm(qtbot, window, source)
    assert page.ready and not page.change_button.isEnabled()
    release.set()
    qtbot.waitUntil(lambda: page.change_button.isEnabled())
    assert page.plan.icon_ext == "png"


def test_double_click_on_install_does_not_cancel(qtbot, window, handler, source) -> None:
    release = threading.Event()
    cancelled = []

    def slow(plan, progress):
        release.wait(5)
        cancelled.append(progress.cancelled())

    handler.on_install = slow
    page = to_confirm(qtbot, window, source)
    button = page.action_button
    spot = button.mapTo(window, button.rect().center())
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=spot)
    assert window.stack.currentWidget() is window.progress_page
    qtbot.wait(20)    # let the new page be laid out
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=spot)
    assert window.progress_page.cancel_button.isEnabled()
    release.set()
    wait_page(qtbot, window, window.result_page)
    assert cancelled == [False]


@pytest.mark.parametrize("stage", ["inspect", "install", "launch"])
def test_unexpected_errors_are_logged(qtbot, window, handler, ctx, source, fake_runner,
                                      caplog, stage) -> None:
    def crash(*args):
        raise KeyError("boom-detail")

    if stage == "inspect":
        handler.on_inspect = crash
        window.open_file(source)
        wait_page(qtbot, window, window.result_page)
    else:
        if stage == "install":
            handler.on_install = crash
        else:
            handler.on_install = lambda plan, progress: put_on_disk(ctx, plan)
            fake_runner.script("launch", RunError("boom-detail"))
        to_confirm(qtbot, window, source)
        install(qtbot, window)
        if stage == "launch":
            window.result_page.launch_button.click()
            qtbot.waitUntil(lambda: "boom" in window.result_page.launch_label.text())
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "boom-detail" in errors[0]


# Where the pointer and the keyboard are when a page changes by itself

def spot_of(window: MainWindow, button: QWidget) -> QPoint:
    return button.mapTo(window, button.rect().center())


def controls_at(window: MainWindow, spot: QPoint) -> list[QWidget]:
    """The enabled, visible controls of the current page that a click at spot would use."""
    page = window.stack.currentWidget()
    return [w for w in page.findChildren(QWidget)
            if isinstance(w, (QAbstractButton, QComboBox, QLineEdit))
            and w.isVisible() and w.isEnabled()
            and w.rect().contains(w.mapFrom(window, spot))]


def held_inspection(qtbot, window: MainWindow, handler: FakeHandler, source: Path):
    release = threading.Event()
    handler.on_inspect = lambda progress: release.wait(5)
    window.open_file(source)
    qtbot.wait(20)
    return release, spot_of(window, window.inspecting_page.cancel_button)


def test_a_late_click_on_cancel_does_not_install(qtbot, window, handler, source) -> None:
    release, spot = held_inspection(qtbot, window, handler, source)
    release.set()
    wait_page(qtbot, window, window.confirm_page)
    qtbot.wait(20)
    qtbot.mouseClick(window.windowHandle(), Qt.MouseButton.LeftButton, pos=spot)
    qtbot.wait(20)
    assert window.stack.currentWidget() is window.confirm_page
    assert handler.installed == []


@pytest.mark.parametrize("size", [(720, 640), (500, 400)])
@pytest.mark.parametrize("outcome", ["confirm", "blocked", "error"])
def test_nothing_appears_under_the_inspecting_cancel(
        qtbot, window, handler, ctx, source, size, outcome) -> None:
    window.resize(*size)
    release = threading.Event()

    def inspect(progress) -> None:
        release.wait(5)
        if outcome == "error":
            raise KeyError("boom")

    handler.on_inspect = inspect
    if outcome == "blocked":
        handler.make = lambda path: make_plan(ctx, path,
                                              blockers=[Notice("no", "No. " * 200)])
    window.open_file(source)
    qtbot.wait(20)
    spot = spot_of(window, window.inspecting_page.cancel_button)
    release.set()
    page = {"confirm": window.confirm_page, "blocked": window.blocked_page,
            "error": window.result_page}[outcome]
    wait_page(qtbot, window, page)
    qtbot.wait(20)
    assert controls_at(window, spot) == []


@pytest.mark.parametrize("size", [(720, 640), (500, 400)])
@pytest.mark.parametrize("fails", [False, True])
def test_nothing_appears_under_the_progress_cancel(
        qtbot, window, handler, source, size, fails) -> None:
    window.resize(*size)
    release = threading.Event()

    def slow(plan, progress):
        release.wait(5)
        if fails:
            progress.step("line " * 50)
            raise InstallError("it broke " * 200)

    handler.on_install = slow
    to_confirm(qtbot, window, source)
    window.confirm_page.action_button.click()
    qtbot.wait(20)
    spot = spot_of(window, window.progress_page.cancel_button)
    release.set()
    wait_page(qtbot, window, window.result_page)
    qtbot.wait(20)
    assert controls_at(window, spot) == []


def press_space(window: MainWindow) -> None:
    target = QApplication.focusWidget() or window.focusWidget()
    assert target is not None
    QTest.keyClick(target, Qt.Key.Key_Space)


def test_space_twice_on_install_does_not_cancel(qtbot, window, handler, source) -> None:
    release = threading.Event()
    cancelled = []

    def slow(plan, progress):
        release.wait(5)
        cancelled.append(progress.cancelled())

    handler.on_install = slow
    page = to_confirm(qtbot, window, source)
    page.action_button.setFocus()
    press_space(window)
    assert window.stack.currentWidget() is window.progress_page
    press_space(window)
    assert window.progress_page.cancel_button.isEnabled()
    release.set()
    wait_page(qtbot, window, window.result_page)
    assert cancelled == [False]


def test_no_button_has_the_focus_after_a_page_changes_by_itself(
        qtbot, window, handler, source) -> None:
    release, _ = held_inspection(qtbot, window, handler, source)
    window.inspecting_page.cancel_button.setFocus()
    release.set()
    wait_page(qtbot, window, window.confirm_page)
    assert window.focusWidget() is window.confirm_page
    done = threading.Event()
    handler.on_install = lambda plan, progress: done.wait(5) and None
    window.confirm_page.action_button.click()
    window.progress_page.cancel_button.setFocus()
    done.set()
    wait_page(qtbot, window, window.result_page)
    assert window.focusWidget() is window.result_page


# Icons: warnings, and the icon the user chose at an earlier install

def test_the_icon_warning_goes_once_another_icon_is_chosen(
        qtbot, window, handler, ctx, source, tmp_path) -> None:
    handler.make = lambda path: make_plan(
        ctx, path, icon_bytes=None, icon_ext=None,
        warnings=[Notice("bad-icon", "no usable icon"), Notice("other", "keep me")])
    page = to_confirm(qtbot, window, source)
    assert "no usable icon" in page.warnings_label.text()
    chosen = tmp_path / "chosen.png"
    chosen.write_bytes(png_bytes())
    page.set_icon_file(chosen)
    assert page.warnings_label.text() == "keep me"


@pytest.mark.parametrize("vendor, fails, used", [
    ("png", 1, "chosen"), ("png", 2, "vendor"), ("svg", 2, "vendor"),
    ("svg", 3, None), (None, 2, None),
])
def test_a_stored_icon_that_cannot_be_rendered(
        qtbot, window, handler, ctx, source, monkeypatch, vendor, fails, used) -> None:
    chosen = SVG.replace(b"<rect", b"<circle")
    own = {"png": (png_bytes(), "png"), "svg": (SVG, "svg"), None: (None, None)}[vendor]
    calls = []

    def render(data, runner):
        calls.append(data)
        return None if len(calls) <= fails else png_bytes()

    def plan_with_override(path):
        plan = make_plan(ctx, path, icon_bytes=own[0], icon_ext=own[1])
        previous = make_record(plan)
        previous.user_overrides = {
            "icon": {"ext": "svg", "data": base64.b64encode(chosen).decode()}}
        apply_overrides(plan, previous)
        return plan

    monkeypatch.setattr(window_module, "render_svg", render)
    handler.make = plan_with_override
    page = to_confirm(qtbot, window, source)
    plan = page.plan

    expected = {"chosen": (chosen, "svg"), "vendor": own, None: (None, None)}[used]
    assert (plan.icon_bytes, plan.icon_ext) == expected
    assert calls[:2] == [chosen, chosen]
    assert ("you chose" in page.warnings_label.text()) == (used != "chosen")
    stored = collect_overrides(plan)["icon"]
    assert (stored is not None) == (used == "chosen")
    plan_to_json(plan)    # no bytes are left in plan.extra


# The launcher follows the chosen program

def test_exec_line_and_file_types_follow_the_program(
        qtbot, window, handler, ctx, source) -> None:
    folder = ctx.paths.opt / "demo"
    handler.make = lambda path: make_plan(
        ctx, path, kind="archive", program="demo",
        candidates=[Candidate("demo", "guess"), Candidate("other", "also")],
        launcher=DesktopEntry(app_id="demo", name="Demo", program=folder / "demo",
                              args=["--no-sandbox"], mime_types=["text/x-demo"], icon=None),
        mime_types=["text/x-demo"], extra={"_launcher_program": "demo"})
    page = to_confirm(qtbot, window, source)
    assert "--no-sandbox" in page.exec_label.text() and page.register_check.isEnabled()

    page.program_box.setCurrentIndex(1)
    assert str(folder / "other") in page.exec_label.text()
    assert "--no-sandbox" not in page.exec_label.text()
    assert not page.register_check.isEnabled() and page.mime_label.isHidden()

    page.program_box.setCurrentIndex(0)
    assert "--no-sandbox" in page.exec_label.text() and page.register_check.isEnabled()
    assert page.mime_label.text() == "text/x-demo" and not page.mime_label.isHidden()
    assert page.plan.mime_types == ["text/x-demo"]
    assert page.plan.launcher.args == ["--no-sandbox"]


def test_warnings_follow_the_program_and_the_desktop_box(
        qtbot, window, handler, ctx, source) -> None:
    folder = ctx.paths.opt / "demo"
    handler.make = lambda path: make_plan(
        ctx, path, kind="archive", program="demo", desktop_copy=True,
        candidates=[Candidate("demo", "guess"), Candidate("other", "also")],
        launcher=DesktopEntry(app_id="demo", name="Demo", program=folder / "demo",
                              args=["--no-sandbox"], icon=None),
        warnings=[Notice("no-sandbox-flag", "NO SANDBOX")],
        extra={"_launcher_program": "demo", "_has_desktop_copy": True})
    page = to_confirm(qtbot, window, source)
    assert page.warnings_label.text() == "NO SANDBOX"

    page.program_box.setCurrentIndex(1)
    assert page.warnings_label.text() == ""
    page.desktop_check.setChecked(False)
    assert "Desktop goes to the trash" in page.warnings_label.text()
    page.desktop_check.setChecked(True)
    page.program_box.setCurrentIndex(0)
    assert page.warnings_label.text() == "NO SANDBOX"


class _NarrowForms(QProxyStyle):
    """Breeze, KDE's style, keeps form fields at their size hint."""

    def styleHint(self, hint, option=None, widget=None, data=None):
        if hint == QStyle.StyleHint.SH_FormLayoutFieldGrowthPolicy:
            return QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint.value
        return super().styleHint(hint, option, widget, data)


def test_form_fields_use_the_width_of_the_window(qtbot, qapp, ctx, tmp_path) -> None:
    before = qapp.style().name()
    qapp.setStyle(_NarrowForms("fusion"))
    try:
        page = confirm_module.ConfirmPage(ctx.paths)
        qtbot.addWidget(page)
        page.resize(720, 640)
        source = Path("/home/someone/Downloads/tool-3-8-7-vendor-x64-linux.zip")
        page.load(make_plan(ctx, source, kind="archive", program="tool.sh",
                            candidates=[Candidate("tool.sh", "script")]))
        page.show()
        qtbot.waitExposed(page)
        label, box = page.source_label, page.program_box
        assert label.width() > 400 and box.width() > 400
        assert label.height() >= label.heightForWidth(label.width())
    finally:
        qapp.setStyle(before)


def test_a_chosen_image_of_another_format_is_converted(
        qtbot, qapp, ctx, tmp_path, source) -> None:
    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(0x00FF00)
    good, broken = tmp_path / "good.ico", tmp_path / "broken.ico"
    assert image.save(str(good), "ICO")
    broken.write_bytes(good.read_bytes()[:30])
    page = confirm_module.ConfirmPage(ctx.paths, runner=SubprocessRunner())
    qtbot.addWidget(page)
    page.load(make_plan(ctx, source, icon_bytes=None, icon_ext=None))

    page.set_icon_file(broken)
    assert not page.ready
    qtbot.waitUntil(lambda: page.ready)
    assert "not an image" in page.icon_error.text() and page.plan.icon_bytes is None

    page.set_icon_file(good)
    qtbot.waitUntil(lambda: page.ready)
    assert not page.icon_error.text() and page.plan.icon_ext == "png"
    assert QImage.fromData(page.plan.icon_bytes, "PNG").pixelColor(5, 5).name() == "#00ff00"
    assert str(ctx.paths.icons / "demo.png") in page.paths_label.text()
