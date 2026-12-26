"""Starting installed apps from the result page and the list, offscreen, with a fake runner."""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
from pathlib import Path

import pytest

from app_installer.handlers.base import InstallError
from app_installer.handlers.common import InstalledApp
from app_installer.model import DesktopEntry, Record
from app_installer.records import FileRecordStore
from app_installer.system import CommandMissing, LaunchResult, RunError, RunResult
from app_installer.ui.installed_page import InstalledPage
from app_installer.ui.main_window import LAUNCH_WATCH, MainWindow
from app_installer.ui.worker import JobRunner
from test_ui_installed import Dialogs, dialogs, put  # noqa: F401  (a fixture)
from test_ui_shell import (  # noqa: F401  (fixtures)
    FakeHandler, handler, install, make_plan, make_record, put_on_disk, source, to_confirm,
    window,
)

RESULTS = [
    # The reply to launch, the sentence, the program's own lines, whether it failed
    (LaunchResult(None), "Started.", "", False),
    (LaunchResult(0), "Started.", "", False),
    (LaunchResult(3, "<b>no</b> display\nbye\u202e"),
     "It closed right away (code 3).", "<b>no</b> display\nbye\ufffd", True),
    (LaunchResult(-11, ""), "It closed right away (code -11).", "", True),
    (RunError("no permission"), "Could not start: no permission", "", True),
    (CommandMissing("systemd-cat is missing"), "Could not start: systemd-cat is missing", "",
     True),
    (KeyError("secret"), "Could not start: KeyError", "", True),
]


@pytest.fixture
def on_disk(handler, ctx):  # noqa: F811
    """Make the fake install write a real program and launcher; more goes to put_on_disk."""
    options: dict = {}
    handler.on_install = lambda plan, progress: put_on_disk(ctx, plan, **options)
    return options


def installed(qtbot, window: MainWindow, source: Path):  # noqa: F811
    to_confirm(qtbot, window, source)
    install(qtbot, window)
    return window.result_page


def watched(release: threading.Event):
    """A launch that is watched until release is set."""
    def reply(argv) -> LaunchResult:
        assert release.wait(5)
        return LaunchResult(None)
    return reply


def until_cancelled(calls):
    """A launch whose watching ends only when it is cancelled, as in the real runner."""
    def reply(argv) -> LaunchResult:
        deadline = time.monotonic() + 5
        while not calls[-1].cancelled():
            assert time.monotonic() < deadline, "never cancelled"
            time.sleep(0.005)
        return LaunchResult(None)
    return reply


# The result page

@pytest.mark.parametrize("reply, text, output, failed", RESULTS)
def test_every_result_of_a_launch(qtbot, window, ctx, source, on_disk, fake_runner,  # noqa: F811
                                  caplog, reply, text, output, failed) -> None:
    threads = []

    def run(argv):
        threads.append(threading.current_thread())
        if isinstance(reply, BaseException):
            raise reply
        return reply

    fake_runner.script("launch", run)
    page = installed(qtbot, window, source)
    page.launch_button.click()
    qtbot.waitUntil(lambda: page.launch_label.text() == text)
    assert page.launch_label.textFormat() == page.launch_label.textFormat().PlainText
    assert page.launch_output.toPlainText() == output
    assert page.launch_output.isVisible() is bool(output)
    assert page.launch_button.isEnabled()
    [call] = fake_runner.launches
    assert call.argv == [str(ctx.paths.applications / "demo.AppImage")]
    assert call.watch == LAUNCH_WATCH == 4.0 and call.cwd == ctx.paths.home
    assert threads[0] is not threading.main_thread()
    assert fake_runner.argvs("gtk-launch") == []
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == int(failed)


@pytest.mark.parametrize("reply, text", [
    (RunResult(0, b"", b""), "Opened in a terminal."),
    (RunResult(3, b"", b""), "Could not start: gtk-launch exited with code 3."),
    (RunError("gtk-launch timed out"), "Could not start: gtk-launch timed out"),
])
def test_terminal_programs_go_through_gtk_launch(
        qtbot, window, source, on_disk, fake_runner, reply, text) -> None:  # noqa: F811
    on_disk["terminal"] = True
    fake_runner.script("gtk-launch", reply)
    page = installed(qtbot, window, source)
    page.launch_button.click()
    qtbot.waitUntil(lambda: page.launch_label.text() == text)
    assert fake_runner.argvs() == [["/usr/bin/gtk-launch", "demo"]]
    assert fake_runner.calls[0].timeout and fake_runner.launches == []


def test_nothing_starts_when_the_launcher_is_not_ours_any_more(
        qtbot, window, ctx, source, on_disk, fake_runner) -> None:  # noqa: F811
    page = installed(qtbot, window, source)
    launcher = ctx.paths.launchers / "demo.desktop"
    launcher.write_text("[Desktop Entry]\nType=Application\nName=Demo\nExec=/bin/sh\n")
    page.launch_button.click()
    qtbot.waitUntil(lambda: "was changed" in page.launch_label.text())
    assert page.launch_label.text().startswith("Could not start: ")
    assert fake_runner.launches == [] and fake_runner.argvs() == []


def test_a_second_click_while_watching_does_nothing(
        qtbot, window, source, on_disk, fake_runner) -> None:  # noqa: F811
    release = threading.Event()
    fake_runner.script("launch", watched(release))
    page = installed(qtbot, window, source)
    page.launch_button.click()
    assert page.launch_label.text() == "Starting…"
    page.launch_button.click()
    window._launch()    # a click that was already on its way
    release.set()
    qtbot.waitUntil(lambda: page.launch_label.text() == "Started.")
    assert len(fake_runner.launches) == 1


@pytest.mark.parametrize("fails", [False, True])
def test_a_late_answer_does_not_show_on_the_next_result(
        qtbot, window, handler, source, on_disk, fake_runner, fails) -> None:  # noqa: F811
    release = threading.Event()
    fake_runner.script("launch", watched(release))
    installed(qtbot, window, source).launch_button.click()
    if fails:
        def fail(plan, progress):
            raise InstallError("no")
        handler.on_install = fail
    page = installed(qtbot, window, source)
    assert page.launch_label.text() == "" and page.launch_button.isEnabled() is not fails
    release.set()
    qtbot.waitUntil(lambda: not window._launches.busy)
    assert page.launch_label.text() == ""


def test_closing_ends_the_watching_and_starts_nothing(
        qtbot, window, source, on_disk, fake_runner) -> None:  # noqa: F811
    """The runner is told to stop looking; no command that would end the program runs."""
    fake_runner.script("launch", until_cancelled(fake_runner.launches))
    page = installed(qtbot, window, source)
    page.launch_button.click()
    qtbot.waitUntil(lambda: bool(fake_runner.launches))
    assert not fake_runner.launches[0].cancelled()
    assert window.close() is True
    assert fake_runner.launches[0].cancelled()
    qtbot.waitUntil(lambda: not window._launches.busy)
    assert fake_runner.argvs() == [] and len(fake_runner.launches) == 1


def test_command_line_tool_gets_its_path_instead_of_a_button(
        qtbot, window, handler, ctx, source, on_disk) -> None:  # noqa: F811
    handler.make = lambda path: make_plan(ctx, path, kind="archive", program="bin/<b>tool")
    handler.on_install = lambda plan, progress: make_record(
        plan, command_line=True, program="bin/<b>tool")
    page = installed(qtbot, window, source)
    assert not page.launch_button.isVisible()
    assert page.launch_label.text().endswith(str(ctx.paths.opt / "demo" / "bin/<b>tool"))
    handler.make = lambda path: make_plan(ctx, path)
    handler.on_install = None
    page = installed(qtbot, window, source)    # the next app is not one
    assert page.launch_button.isVisible() and page.launch_label.text() == ""


# The installed list

class ListHandler(FakeHandler):
    def installed_app(self, record, ctx, progress, *, quick=False) -> InstalledApp:
        return InstalledApp(record.version)


@pytest.fixture
def listed(qtbot, paths, fake_runner, ctx):  # noqa: F811
    """A window with an installed app, "demo", that can be opened."""
    ctx = dataclasses.replace(ctx, records=FileRecordStore(paths, fake_runner))
    windows = []

    def make(terminal: bool = False, **changes) -> tuple[MainWindow, InstalledPage]:
        plan = make_plan(ctx, Path("/x/Demo.AppImage"), **changes)
        record = put_on_disk(ctx, plan, terminal=terminal)
        save(ctx, record)
        window = MainWindow(ctx, [ListHandler()])
        windows.append(window)
        qtbot.addWidget(window)
        page = InstalledPage(window)
        window.set_installed_widget(page)
        window.show()
        return window, page

    yield make
    for window in windows:
        window.close()
        qtbot.waitUntil(lambda: not any(r.busy for r in window._runners))


def save(ctx, record: Record) -> None:
    put(ctx, record.id, files=False, name=record.name, kind=record.kind,
        version=record.version, paths=record.paths, extra=record.extra)


@pytest.mark.parametrize("reply, text, output, failed", RESULTS)
def test_open_from_the_list(qtbot, listed, fake_runner, dialogs: Dialogs,  # noqa: F811
                            reply, text, output, failed) -> None:
    fake_runner.script("launch", reply)
    window, page = listed()
    page.rows["demo"].open_button.click()
    assert window.notice_label.text() == "Demo: Starting…"
    qtbot.waitUntil(lambda: not window._launches.busy)
    if failed:
        [told] = dialogs.shown
        assert told["text"] == f"Demo: {text}" + (f"\n\n{output}" if output else "")
        assert told["format"] == told["format"].PlainText and told["buttons"] == ["OK"]
        assert window.notice_label.text() == ""
    else:
        assert window.notice_label.text() == f"Demo: {text}" and dialogs.shown == []


def test_open_in_a_terminal(qtbot, listed, fake_runner) -> None:
    window, page = listed(terminal=True)
    page.rows["demo"].open_button.click()
    qtbot.waitUntil(lambda: window.notice_label.text() == "Demo: Opened in a terminal.")
    assert fake_runner.argvs("gtk-launch") == [["/usr/bin/gtk-launch", "demo"]]
    assert fake_runner.launches == []


def test_open_twice_starts_one(qtbot, listed, fake_runner) -> None:
    release = threading.Event()
    fake_runner.script("launch", watched(release))
    window, page = listed()
    page.rows["demo"].open_button.click()
    page.rows["demo"].open_button.click()
    release.set()
    qtbot.waitUntil(lambda: window.notice_label.text() == "Demo: Started.")
    assert len(fake_runner.launches) == 1


def test_open_while_another_app_starts_says_so(qtbot, listed, fake_runner) -> None:
    release = threading.Event()
    fake_runner.script("launch", watched(release))
    window, page = listed()
    page.rows["demo"].open_button.click()
    page.rows["demo"].open_button.click()
    assert window.notice_label.text() == "An app is still starting. Try again in a moment."
    release.set()
    qtbot.waitUntil(lambda: window.notice_label.text() == "Demo: Started.")


def test_a_long_output_is_shortened_in_the_dialog(
        qtbot, listed, fake_runner, dialogs: Dialogs) -> None:  # noqa: F811
    lines = [f"line {n} " + "x" * 500 for n in range(100)]
    fake_runner.script("launch", LaunchResult(3, "\n".join(lines)))
    window, page = listed()
    page.rows["demo"].open_button.click()
    qtbot.waitUntil(lambda: bool(dialogs.shown))
    first, _, *shown = dialogs.shown[0]["text"].split("\n")
    assert first == "Demo: It closed right away (code 3)."
    assert shown == [line[:120] + "\u2026" for line in lines[-8:]]


@pytest.mark.parametrize("why", ["privileged", "closing"])
def test_a_launch_does_not_hide_a_more_important_notice(
        qtbot, listed, fake_runner, monkeypatch, why) -> None:
    release = threading.Event()
    fake_runner.script("launch", watched(release))
    window, page = listed()
    page.rows["demo"].open_button.click()
    with monkeypatch.context() as patch:
        if why == "privileged":
            patch.setattr(JobRunner, "privileged", property(lambda self: True))
        else:
            patch.setattr(window, "_closing", True)
            patch.setattr(window, "close", lambda: True)
        window._notice("Important")
        page.rows["demo"].open_button.click()
        assert window.notice_label.text() == "Important"
        release.set()
        qtbot.waitUntil(lambda: not window._launches.busy)
        assert window.notice_label.text() == "Important"


def test_long_names_do_not_widen_the_window(qtbot, listed) -> None:
    window, _ = listed()
    before = window.minimumSizeHint().width()
    window.notice_label.setText("x" * 1000)
    window.result_page.title_label.setText("x" * 1000)
    window.result_page.old_file_label.setText("x" * 1000)
    window.result_page.old_file_label.setVisible(True)
    window.progress_page.title_label.setText("x" * 1000)
    window.inspecting_page.file_label.setText("x" * 1000)
    qtbot.wait(20)
    assert window.minimumSizeHint().width() == before


def test_closing_while_an_app_from_the_list_is_watched(
        qtbot, listed, fake_runner, dialogs: Dialogs) -> None:  # noqa: F811
    fake_runner.script("launch", until_cancelled(fake_runner.launches))
    window, page = listed()
    page.rows["demo"].open_button.click()
    qtbot.waitUntil(lambda: bool(fake_runner.launches))
    assert window.close() is True
    assert fake_runner.argvs() == [] and dialogs.shown == []


@pytest.mark.parametrize("gone", ["program", "launcher", None])
@pytest.mark.parametrize("kind", ["appimage", "archive"])
def test_open_needs_the_program_and_the_launcher(listed, ctx, kind, gone) -> None:
    folder = ctx.paths.opt / "demo"
    if kind == "appimage":
        window, page = listed()
    else:
        window, page = listed(kind=kind, launcher=DesktopEntry(
            app_id="demo", name="Demo", program=folder / "bin" / "demo", args=[], icon=None))
        record = page.rows["demo"].record
        record.extra["program"] = "bin/demo"
        save(ctx, record)
        window.records_changed.emit()
    assert page.rows["demo"].open_button.isEnabled()
    program = folder / "bin/demo" if kind == "archive" else (
        ctx.paths.applications / "demo.AppImage")
    if gone is not None:
        (program if gone == "program" else ctx.paths.launchers / "demo.desktop").unlink()
    window.records_changed.emit()
    button = page.rows["demo"].open_button
    assert button.isVisible() and button.isEnabled() is (gone is None)


def test_no_open_for_command_line_tools(listed, ctx) -> None:
    window, page = listed()
    record = page.rows["demo"].record
    record.extra["command_line"] = True
    save(ctx, record)
    window.records_changed.emit()
    row = page.rows["demo"]
    assert not row.open_button.isVisible() and row.files_button.isVisible()
