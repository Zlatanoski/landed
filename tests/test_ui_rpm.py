"""The RPM screens, offscreen: the real handler and store with a fake package manager."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QPushButton

from app_installer.handlers.base import (
    Cancelled, Context, InstallError, PreviewFailed, RemovalRefused,
)
from app_installer.handlers.rpm import RpmHandler, UnsupportedRpmHandler, rpm_app_id
from app_installer.handlers.rpm_backend import CommandFailed
from app_installer.model import record_to_json
from app_installer.records import FileRecordStore
from app_installer.ui import main_window as window_module
from app_installer.ui.installed_page import AppRow, InstalledPage
from app_installer.ui.main_window import MainWindow
from app_installer.ui.worker import JobRunner
from test_rpm_handler import World, build, row
from test_ui_installed import Dialogs, dialogs  # noqa: F401  (a fixture)

APP_ID = rpm_app_id("demo", "x86_64")
PROMPT = "To cancel, dismiss the password prompt."


@pytest.fixture
def world(paths) -> World:
    made = World()
    made.paths = paths
    return made


@pytest.fixture
def handler(world: World) -> RpmHandler:
    return RpmHandler(world.header, world.signature_of, world, world)


@pytest.fixture
def record_store(paths, fake_runner, handler) -> FileRecordStore:
    return FileRecordStore(paths, fake_runner, handler.recover)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "demo.rpm"
    path.write_bytes(b"\xed\xab\xee\xdb" + b"payload" * 100)
    return path


@pytest.fixture
def window(qtbot, ctx: Context, handler) -> Iterator[MainWindow]:
    win = MainWindow(ctx, [handler])
    qtbot.addWidget(win)
    win.set_installed_widget(InstalledPage(win))
    win.show()
    yield win
    qtbot.waitUntil(lambda: not any(r.busy for r in win._runners))


@pytest.fixture
def drive(qtbot, window: MainWindow, source: Path) -> Any:
    return Driver(qtbot, window, source)


class Driver:
    def __init__(self, qtbot, window: MainWindow, source: Path) -> None:
        self.qtbot, self.window, self.source = qtbot, window, source

    @property
    def page(self) -> InstalledPage:
        return self.window.home_page.installed_widget

    def on(self, page) -> None:
        self.qtbot.waitUntil(lambda: self.window.stack.currentWidget() is page, timeout=5000)

    def open(self, page=None):
        self.window.open_file(self.source)
        page = page or self.window.rpm_confirm_page
        self.on(page)
        return page

    def install(self):
        page = self.open()
        page.trust_check.setChecked(True)
        page.action_button.click()
        self.on(self.window.result_page)
        return self.window.result_page

    def row(self) -> AppRow:
        """The row on Home, once the rpm database has been asked."""
        self.window.show_home()
        self.settle()
        return self.page.rows[APP_ID]

    def settle(self) -> None:
        self.qtbot.waitUntil(
            lambda: not self.window._jobs.busy and not self.page._states.busy, timeout=5000)


# Confirm

def test_facts_and_changes(drive, world) -> None:
    world.add(build(version="1.0"))
    world.info = {"has_scripts": True, "size": 5_000_000}
    world.extra_rows = [
        row("upgrade", build("lib", "2.0"), "updates", build("lib", "1.0")),
        row("install-dependency", build("libnew", "1.0"), "fedora")]
    page = drive.open()
    assert page.version_label.text() == "1.0-1 (installed) → 2.0-1"
    assert page.vendor_label.text() == "ACME" and "root" in page.scripts_label.text()
    assert page.action_button.text() == "Upgrade"
    lines = page.changes_label.text().split("\n")
    assert lines == [
        "This package:", "    upgrade demo.x86_64 1.0-1 → 2.0-1",
        "Updated:", "    upgrade lib.x86_64 1.0-1 → 2.0-1 (from updates)",
        "Newly installed:", "    install libnew.x86_64 1.0-1 (from fedora)",
        "These stay installed if you uninstall this package later."]
    assert "will not list it" in page.warnings_label.text()


@pytest.mark.parametrize("state, words", [
    ("trusted", "this computer trusts"), ("unknown-key", "does not know"),
    ("unsigned", "Not signed")])
def test_the_tick_gates_the_button(drive, world, state, words) -> None:
    world.signature = state
    page = drive.open()
    assert words in page.signature_label.text() and page.signature_label.styleSheet()
    trusted = state == "trusted"
    assert page.trust_check.isVisible() is (not trusted)
    assert page.ready is trusted
    if not trusted:
        page.trust_check.setChecked(True)
        assert page.ready
        page.trust_check.setChecked(False)
        assert not page.ready
        page.install_requested.emit()    # a stray request does nothing
        assert not drive.window._jobs.busy
        page.trust_check.setChecked(True)
        drive.window.show_home()
        assert not drive.open().ready    # the tick is not remembered


def test_warnings_are_in_view_above_long_lists(drive, world) -> None:
    world.signature = "unsigned"
    world.info = {"has_scripts": True}
    world.extra_rows = [row("install-dependency", build(f"lib{n}", "1.0"), "fedora")
                        for n in range(40)]
    page = drive.open()
    area = page.scroll_area
    for _ in range(2):    # the second file is loaded while the first is scrolled down
        top = page.warnings_panel.mapTo(area.viewport(), QPoint(0, 0)).y()
        assert page.warnings_panel.isVisible() and page.warnings_label.text()
        assert 0 <= top and top + page.warnings_panel.height() <= area.viewport().height()
        bar = area.verticalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        page.load(page.plan)
        drive.qtbot.wait(10)


def test_hostile_text_is_plain(drive, world) -> None:
    world.info = {"vendor": "<b>x</b>\nSigned: yes\u202e", "summary": "a\u2028b\udcff"}
    world.signature = "unsigned"
    page = drive.open()
    assert page.vendor_label.text() == "<b>x</b>\ufffdSigned: yes\ufffd"
    for label in (page.vendor_label, page.summary_label, page.warnings_label,
                  page.changes_label, page.signature_label):
        assert label.textFormat() == label.textFormat().PlainText
        assert "\u202e" not in label.text()


def test_blocked(drive, world) -> None:
    world.extra_rows = [row("remove", build("victim"))]
    page = drive.open(drive.window.blocked_page)
    assert "victim.x86_64" in page.reason_label.text()
    assert "Try again" not in page.reason_label.text()
    assert [b.text() for b in page.findChildren(QPushButton)] == ["Back"]


@pytest.mark.parametrize("code", ["cannot-resolve", "preview-failed"])
def test_failed_preview_keeps_its_lines(drive, world, code) -> None:
    def refuse(_: int) -> None:
        raise PreviewFailed(code, "Problem 1:\n  - nothing provides lib\u202ex")
    world.on_preview = refuse
    text = drive.open(drive.window.blocked_page).reason_label.text()
    assert text.startswith("Problem 1:\n  - nothing provides lib\ufffdx")
    assert ("Try again" in text) is (code == "preview-failed")


def test_unsupported(qtbot, ctx, source) -> None:
    window = MainWindow(ctx, [UnsupportedRpmHandler()])
    qtbot.addWidget(window)
    Driver(qtbot, window, source).open(window.blocked_page)
    assert "python3-rpm" in window.blocked_page.reason_label.text()


# Result

def test_result_has_no_launch_and_no_rollback(drive) -> None:
    page = drive.install()
    assert page.title_label.text() == "Installed demo"
    assert not page.launch_button.isVisible()
    assert page.message_label.text() == page.details_label.text() == ""


def test_result_of_an_update_that_is_not_ours(drive, world) -> None:
    world.add(build(version="1.0"))
    page = drive.install()
    assert "already on your system" in page.message_label.text()
    drive.window.show_home()
    assert drive.page.rows == {}


def test_warnings_keep_their_lines(drive, world) -> None:
    def action(world: World) -> None:
        world.do_install()
        raise CommandFailed("one\ntwo", 1)
    world.on_install = action
    assert drive.install().details_label.text().endswith("one\ntwo")


@pytest.mark.parametrize("error, title, text", [
    (Cancelled("The password prompt was dismissed."), "Cancelled", "dismissed"),
    (CommandFailed("one\ntwo", 1), "Install failed", "one\ntwo")])
def test_failure(drive, world, error, title, text) -> None:
    def action(world: World) -> None:
        raise error
    world.on_install = action
    page = drive.install()
    assert page.title_label.text() == title and text in page.message_label.text()
    assert "rolled back" not in page.details_label.text()
    assert not page.launch_button.isVisible()


def test_unsaved_record_says_installed(drive, ctx, monkeypatch) -> None:
    real = ctx.records._write_record

    def write(record) -> None:
        if record.state == "installed":
            raise InstallError("disk full")
        real(record)
    monkeypatch.setattr(ctx.records, "_write_record", write)
    page = drive.install()
    assert page.title_label.text() == "Install needs attention"
    assert "demo was installed" in page.message_label.text()
    monkeypatch.undo()
    drive.window.show_home()
    drive.page.banners[APP_ID].button.click()
    drive.settle()
    assert drive.row().rpm_state == "ours"


# The privileged phase

class Gate:
    """Holds the package manager until the test lets it go."""

    def __init__(self, action=World.do_install) -> None:
        self.running, self.release, self.action = threading.Event(), threading.Event(), action

    def __call__(self, world: World, *args) -> None:
        self.running.set()
        assert self.release.wait(10)
        self.action(world, *args)


def test_cancel_and_close_do_nothing_while_privileged(qtbot, drive, world, ctx) -> None:
    gate = world.on_install = Gate()
    window = drive.window
    drive.open().action_button.click()
    qtbot.waitUntil(gate.running.is_set)
    progress = window.progress_page
    qtbot.waitUntil(lambda: PROMPT in progress.step_label.text())
    assert not progress.cancel_button.isEnabled()
    window._cancel_install()    # a click that was already on its way
    assert window.close() is False and window.close() is False
    assert PROMPT in progress.step_label.text()
    assert not window._closing and not window._jobs._thread.cancel_event.is_set()
    gate.release.set()
    drive.on(window.result_page)
    assert window.result_page.title_label.text() == "Installed demo"
    qtbot.wait(50)
    assert window.isVisible()    # it does not close by itself afterwards
    assert ctx.records.get(APP_ID).state == "installed"


def test_cancel_before_the_prompt(qtbot, drive, world, ctx) -> None:
    window, running, release = drive.window, threading.Event(), threading.Event()

    def wait(count: int) -> None:
        if count == 2:    # the check just before the prompt
            running.set()
            assert release.wait(10)
    world.on_preview = wait
    drive.open().action_button.click()
    qtbot.waitUntil(running.is_set)
    window.progress_page.cancel_button.click()
    release.set()
    drive.on(window.result_page)
    assert window.result_page.title_label.text() == "Cancelled"
    assert "install" not in world.calls and ctx.records.get(APP_ID) is None


def test_close_before_the_prompt_starts_no_root_command(qtbot, drive, world,
                                                        monkeypatch) -> None:
    monkeypatch.setattr(window_module, "CLOSE_WAIT_MS", 20)
    running, release = threading.Event(), threading.Event()

    def wait(count: int) -> None:
        if count == 2:
            running.set()
            assert release.wait(10)
    world.on_preview = wait
    drive.open().action_button.click()
    qtbot.waitUntil(running.is_set)
    assert drive.window.close() is False
    release.set()
    qtbot.waitUntil(lambda: not drive.window.isVisible())
    assert "install" not in world.calls


def test_nothing_starts_while_the_window_waits_to_close(qtbot, drive, world, ctx,
                                                        monkeypatch) -> None:
    monkeypatch.setattr(window_module, "CLOSE_WAIT_MS", 20)
    window, release = drive.window, threading.Event()
    page = drive.open()
    drive.settle()
    assert drive.page._states.start(lambda progress: release.wait(10), lambda outcome: None)
    try:
        assert window.close() is False and window._closing
        assert page.ready
        page.action_button.click()
        assert not window._jobs.busy and window.stack.currentWidget() is page
        window.open_file(drive.source)
        assert not window._jobs.busy and window.stack.currentWidget() is page
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window.isVisible())
    assert "install" not in world.calls and ctx.records.get(APP_ID) is None


def test_worker_decides_once(qtbot) -> None:
    runner, at, go, outcomes = JobRunner(), threading.Event(), threading.Event(), []

    def job(progress) -> bool:
        at.set()
        go.wait(5)
        progress.privileged()
        return progress.cancelled()

    runner.start(job, outcomes.append)
    at.wait(5)
    assert runner.cancel() is True and not runner.privileged
    go.set()
    qtbot.waitUntil(lambda: len(outcomes) == 1)
    assert isinstance(outcomes[0].error, Cancelled)

    hold = threading.Event()

    def privileged(progress) -> bool:
        progress.privileged()
        hold.wait(5)
        return progress.cancelled()

    with qtbot.waitSignal(runner.went_privileged):
        runner.start(privileged, outcomes.append)
    assert runner.privileged and runner.cancel() is False
    hold.set()
    qtbot.waitUntil(lambda: len(outcomes) == 2)
    assert outcomes[1].result is False    # the request was ignored, not kept
    assert not runner.privileged and runner.cancel() is True


# The installed list

def test_row_of_our_package(drive) -> None:
    drive.install()
    shown = drive.row()
    assert shown.rpm_state == "ours" and shown.uninstall_button.text() == "Uninstall"
    assert shown.uninstall_button.isEnabled() and not shown.badge.isVisible()
    assert not shown.files_button.isVisible()


def test_state_is_read_on_a_worker(drive, world, monkeypatch) -> None:
    drive.install()
    threads, real = [], world.builds

    def builds(name: str):
        threads.append(threading.current_thread())
        return real(name)
    monkeypatch.setattr(world, "builds", builds)
    drive.row()
    assert threads and threading.main_thread() not in threads


def test_uninstall(drive, world, ctx, dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    dialogs.answers = ["yes"]
    drive.row().uninstall_button.click()
    drive.qtbot.waitUntil(lambda: ctx.records.get(APP_ID) is None and not drive.window._jobs.busy)
    [question] = dialogs.shown
    assert "demo 2.0-1" in question["text"] and "stay installed" in question["text"]
    assert question["default"] == "Cancel"
    assert world.installed == [] and drive.page.rows == {}


def test_uninstall_declined(drive, world, dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    drive.row().uninstall_button.click()
    drive.settle()
    assert len(dialogs.shown) == 1 and "remove" not in world.calls


def test_no_question_once_the_window_has_closed(drive, world,
                                                dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    drive.row().uninstall_button.click()
    # The check has ended, but the window has not heard of it yet.
    assert drive.window._jobs.wait(5000)
    assert drive.window.close() is True
    drive.settle()
    assert dialogs.shown == [] and "remove" not in world.calls


def test_refusal_is_shown_instead_of_the_question(drive, world,
                                                  dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    world.refusal = RemovalRefused("demo is needed by:\ntool", ("tool",))
    drive.row().uninstall_button.click()
    drive.settle()
    [told] = dialogs.shown
    assert told["title"] == "Cannot uninstall" and told["text"].endswith("needed by:\ntool")
    assert told["buttons"] == ["OK"] and "remove" not in world.calls


def test_gone_meanwhile_refreshes(drive, world, dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    shown = drive.row()
    world.drop("demo")
    shown.uninstall_button.click()
    drive.settle()
    assert dialogs.shown == [] and drive.row().rpm_state == "gone"


@pytest.mark.parametrize("state", ["gone", "changed"])
def test_remove_from_list(drive, world, ctx, state, dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    world.drop("demo")
    if state == "changed":
        world.add(build(version="9"))
    shown = drive.row()
    assert shown.uninstall_button.text() == "Remove from list" and shown.badge.isVisible()
    assert shown.badge.text() == {
        "gone": "No longer installed",
        "changed": "Changed outside this app\nInstalled now: 9-1"}[state]
    world.calls.clear()
    dialogs.answers = ["yes"]
    shown.uninstall_button.click()
    drive.settle()
    assert ctx.records.get(APP_ID) is None and drive.page.rows == {}
    assert set(world.calls) <= {"trace", "check_remove"}
    text = dialogs.shown[0]["text"]
    assert ("stays installed" in text) is (state == "changed")
    assert ("sudo dnf remove --no-autoremove demo-0:9-1.x86_64\n"
            "Continue only if exactly one package is listed." in text) is (state == "changed")


@pytest.mark.parametrize("problem", ["two builds", "refused", "error"])
def test_remove_from_list_without_a_command(drive, world, ctx, problem,
                                            dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    world.drop("demo")
    world.add(build(version="9"))
    if problem == "two builds":
        world.add(build(version="8"))
    world.refusal = {"refused": RemovalRefused("needed", ("tool",)),
                     "error": InstallError("no")}.get(problem)
    dialogs.answers = ["yes"]
    drive.row().uninstall_button.click()
    drive.settle()
    [question] = dialogs.shown
    assert "stays installed" in question["text"]
    assert "dnf" not in question["text"] and "exactly one" not in question["text"]
    assert ctx.records.get(APP_ID) is None


COMMAND = "sudo dnf remove --no-autoremove demo-0:2.0-1.x86_64\n"


@pytest.mark.parametrize("problem", [None, "two builds", "gone"])
def test_unreadable_record_of_a_package(drive, world, ctx, problem,
                                        dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    if problem == "two builds":
        world.add(build(version="8"))
    elif problem == "gone":
        world.drop("demo")
    (ctx.paths.records / f"{APP_ID}.json").write_text("{")
    drive.window.show_home()
    drive.settle()
    before = list(world.installed)
    dialogs.answers = ["yes"]
    drive.page.unreadable[APP_ID].button.click()
    drive.settle()
    text = dialogs.shown[0]["text"]
    assert "it stays installed" in text and "cannot tell any more whether it added" in text
    assert "install the app again" not in text and "dnf" not in text
    assert ctx.records.unreadable() == [] and world.installed == before


@pytest.mark.parametrize("owned", [True, False])
def test_clean_up_of_a_package_with_a_damaged_journal(drive, world, ctx, owned,
                                                      dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    file = ctx.paths.records / f"{APP_ID}.json"
    record = dataclasses.replace(ctx.records.get(APP_ID), state="installing", version="3.0")
    record.extra.update(version="3.0", header_sha256="other",    # an update that never ran
                        owned=owned)
    file.write_text(record_to_json(record))
    (ctx.paths.records / f"{APP_ID}.journal").write_text("{")
    drive.window.show_home()
    drive.settle()
    for answer in ("no", "yes"):
        dialogs.answers, dialogs.shown = [answer], []
        drive.page.banners[APP_ID].button.click()
        drive.settle()
        question = dialogs.shown[0]
        assert question["title"] == "Remove from list"
        assert (COMMAND in question["text"]) is ("dnf" in question["text"]) is owned
        assert ("not added by this app" in question["text"]) is not owned
        assert "stays installed" in question["text"].replace("\n", " ")
        assert file.exists() is (answer == "no")
    assert ctx.records.list() == [] and len(world.installed) == 1


def test_removal_command_is_looked_up_on_a_worker(drive, world, monkeypatch,
                                                  dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    world.drop("demo")
    world.add(build(version="9"))
    threads = []
    monkeypatch.setattr(world, "check_remove",
                        lambda *args: threads.append(threading.current_thread()))
    drive.row().uninstall_button.click()
    drive.settle()
    assert len(threads) == 1 and threads[0] is not threading.main_thread()
    assert drive.window.notice_label.text() == ""


def test_unreadable_database(drive, world, ctx) -> None:
    drive.install()
    world.unreadable = True
    shown = drive.row()
    assert shown.badge.text() == "Cannot be checked"
    assert not shown.uninstall_button.isEnabled()
    assert ctx.records.get(APP_ID) is not None


def test_close_is_refused_during_an_uninstall(qtbot, drive, world, ctx,
                                              dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()

    def broken(world: World, item) -> None:
        raise CommandFailed("rpm said no", 1)
    gate = world.on_remove = Gate(broken)
    dialogs.answers = ["yes"]
    drive.row().uninstall_button.click()
    qtbot.waitUntil(gate.running.is_set)
    qtbot.waitUntil(lambda: PROMPT in drive.window.notice_label.text())
    assert drive.window.close() is False
    gate.release.set()
    # The refused close must not have silenced the dialogs.
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2)
    assert dialogs.shown[1]["title"] == "Uninstall failed"
    assert dialogs.shown[1]["text"] == "rpm said no"
    assert drive.window.isVisible() and ctx.records.get(APP_ID) is not None


# Updated by the system

@pytest.fixture
def updated(drive, world) -> AppRow:
    """The row of an app that a system update has changed since."""
    drive.install()
    world.update(build(version="4.0"))
    return drive.row()


def test_row_of_an_updated_package(updated) -> None:
    assert updated.rpm_state == "updated" and updated.uninstall_button.text() == "Uninstall"
    assert updated.uninstall_button.isEnabled() and not updated.badge.isVisible()
    assert updated.details_label.text().startswith("4.0-1 · RPM package · ")
    assert updated.note_label.text() == "Updated by the system" and updated.note_label.isVisible()
    assert not updated.open_button.isVisible() and not updated.files_button.isVisible()


def test_uninstall_of_an_updated_package(drive, world, ctx, updated,
                                         dialogs: Dialogs) -> None:  # noqa: F811
    dialogs.answers = ["yes"]
    updated.uninstall_button.click()
    drive.qtbot.waitUntil(lambda: ctx.records.get(APP_ID) is None and not drive.window._jobs.busy)
    [question] = dialogs.shown
    assert "this one package: demo 4.0-1\n" in question["text"]
    assert ("You installed 2.0-1 with this app; system updates have changed it since."
            in question["text"])
    assert question["format"] == question["format"].PlainText
    assert world.installed == []


def test_dialog_of_our_own_build_says_nothing_of_updates(
        drive, dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    drive.row().uninstall_button.click()
    drive.settle()
    text = dialogs.shown[0]["text"]
    assert "Your settings for the app are kept." in text and "stay installed" in text
    assert "system updates" not in text and "will be deleted too" not in text


def test_ghost_files_replace_the_promise_about_settings(
        drive, world, tmp_path, dialogs: Dialogs) -> None:  # noqa: F811
    files = [tmp_path / f"ghost{number:02}" for number in range(12)]
    for file in files:
        file.write_text("x")
    drive.install()
    world.ghosts = tuple(map(str, files))
    drive.row().uninstall_button.click()
    drive.settle()
    text = dialogs.shown[0]["text"]
    assert "These files will be deleted too, even if you or another program made them:" in text
    assert str(files[9]) in text and str(files[10]) not in text and "and 2 more" in text
    assert "are kept" not in text


def test_unchecked_ghosts_and_a_new_vendor(drive, world, monkeypatch,
                                           dialogs: Dialogs) -> None:  # noqa: F811
    drive.install()
    world.update(build(version="4.0"))
    world.vendor = "<b>Evil</b>"
    shown = drive.row()
    plan = RpmHandler.plan_removal
    monkeypatch.setattr(RpmHandler, "plan_removal", lambda *args: dataclasses.replace(
        plan(*args), unchecked=3))
    shown.uninstall_button.click()
    drive.settle()
    text = dialogs.shown[0]["text"]
    assert "3 paths" in text and "cannot be checked" in text
    assert "<b>Evil</b>" in text and "are kept" not in text


def test_a_build_that_changed_after_the_dialog_stays(
        drive, world, ctx, updated, dialogs: Dialogs) -> None:  # noqa: F811
    def another_update() -> None:
        if len(dialogs.shown) == 1:
            world.update(build(version="5.0"))
    dialogs.during, dialogs.answers = another_update, ["yes"]
    updated.uninstall_button.click()
    drive.qtbot.waitUntil(lambda: len(dialogs.shown) == 2)
    drive.settle()
    assert dialogs.shown[1]["title"] == "Uninstall failed" and dialogs.shown[1]["text"]
    assert "remove" not in world.calls and ctx.records.get(APP_ID) is not None
    assert drive.page.rows[APP_ID].details_label.text().startswith("5.0-1 ")


def test_history_that_cannot_be_read(drive, world, ctx, updated) -> None:
    def check_again() -> None:    # as when the window becomes active again
        drive.page._states_wanted = True
        drive.page._check_states()
        drive.settle()

    world.unclear, shown = True, updated
    check_again()
    assert shown.badge.text() == "Cannot be checked"
    assert shown.note_label.text() == "An update is still running."
    assert not shown.uninstall_button.isEnabled()
    world.unclear = False
    check_again()
    assert shown.rpm_state == "updated" and shown.uninstall_button.isEnabled()
    assert not shown.badge.isVisible()


def test_changed_row_says_why(drive, world) -> None:
    drive.install()
    world.drop("demo")
    world.add(build(version="9"))
    shown = drive.row()
    assert shown.note_label.isVisible() and shown.note_label.text()
    assert shown.note_label.textFormat() == shown.note_label.textFormat().PlainText


def test_tabs_in_messages_become_spaces():
    from app_installer.ui.confirm_page import clean, clean_lines
    assert clean_lines("error:\n\tdemo is needed") == "error:\n    demo is needed"
    assert clean("a\tb") == "a\ufffdb"        # in a name or path it stays visible
