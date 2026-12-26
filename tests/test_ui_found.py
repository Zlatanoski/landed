"""The page of found apps, adding one of them, and the offer for its old file, offscreen."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton
from test_appimage_handler import (  # noqa: F401  (a fixture)
    Steps, build, not_running, snapshot, update_itself,
)
from test_end_to_end import MixedRunner, trash  # noqa: F401  (a fixture)

from app_installer.config import Config
from app_installer.found import FoundApp
from app_installer.handlers import common
from app_installer.handlers.appimage import AppImageHandler
from app_installer.handlers.base import Context, InstallError
from app_installer.model import Notice
from app_installer.records import FileRecordStore
from app_installer.system import RunError, RunResult
from app_installer.ui import found_page as page_module
from app_installer.ui import main_window as window_module
from app_installer.ui.main_window import MainWindow
from test_ui_shell import FakeHandler, make_plan

Search = Callable[[Any], list[FoundApp]]


class RpmHandler(FakeHandler):
    kind = "rpm"

    def __init__(self) -> None:
        super().__init__()
        self.supported = False
        self._database = object()


@pytest.fixture
def ctx(paths, fake_runner) -> Context:
    runner: Any = MixedRunner(fake_runner)
    return Context(paths, Config(), runner, FileRecordStore(paths, runner))


@pytest.fixture
def window(qtbot, ctx, not_running):  # noqa: F811
    win = MainWindow(ctx, [AppImageHandler(), RpmHandler()])
    qtbot.addWidget(win)
    win.show()
    yield win
    for runner in win._runners:
        runner.cancel()
    qtbot.waitUntil(lambda: not any(r.busy for r in win._runners), timeout=5000)


@pytest.fixture
def search(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], None]:
    """Replace find_apps by a list, an error or a function of the progress."""
    def use(result: Any) -> None:
        def find(ctx: Context, database: Any, progress: Any,
                 failed: list[str] | None = None) -> list[FoundApp]:
            if isinstance(result, Exception):
                raise result
            return result(progress) if callable(result) else result

        monkeypatch.setattr(page_module, "find_apps", find)

    return use


def on(qtbot, window: MainWindow, page: Any) -> None:
    qtbot.waitUntil(lambda: window.stack.currentWidget() is page, timeout=10_000)


def find(qtbot, window: MainWindow) -> Any:
    """Open the page and wait for its list."""
    window.show_home()
    window.home_page.find_button.click()
    page = window.found_page
    on(qtbot, window, page)
    qtbot.waitUntil(lambda: not page.bar.isVisible(), timeout=10_000)
    body = page._body       # Qt shows new rows a moment later
    qtbot.waitUntil(lambda: not body.count() or body.itemAt(body.count() - 1).widget().isVisible(),
                    timeout=10_000)
    return page


def texts(page: Any) -> str:
    return "\n".join(label.text() for label in page.findChildren(QLabel) if label.isVisible())


def buttons(page: Any) -> list[str]:
    return [b.text() for b in page.findChildren(QPushButton) if b.isVisible()]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# The list

def test_nothing_is_searched_before_the_button(qtbot, window, search) -> None:
    calls: list[int] = []
    search(lambda progress: calls.append(1) or [])
    qtbot.wait(50)
    assert calls == [] and window.home_page.find_button.text() == (
        "Find apps already on this computer…")
    find(qtbot, window)
    assert calls == [1]
    find(qtbot, window)     # nothing is kept
    assert calls == [1, 1]


def test_three_groups_and_what_they_offer(qtbot, window, search, tmp_path) -> None:
    search([FoundApp("appimage", "One", "1.0", tmp_path / "one", "In the Downloads folder"),
            FoundApp("appimage", "Two", None, tmp_path / "two", "Started by x", "It clashes."),
            FoundApp("folder", "Three", "3", tmp_path / "three", "In /opt"),
            FoundApp("rpm", "Four", "4.0", None, "ACME")])
    page = find(qtbot, window)
    text = texts(page)
    for part in ("AppImages", "Unpacked folders", "RPM packages",
                 "This app does not manage it and will not delete it.",
                 "Installed outside this app. Updates and removal go through "
                 "the system's package manager.", "ACME", str(tmp_path / "two")):
        assert part in text
    one, two, three, four = page.rows
    assert one.name_label.text() == "One  1.0" and one.button.text() == "Add to this app"
    assert two.button is None and two.refusal_label.text() == (
        "Cannot be added here: It clashes.")
    assert three.button.text() == "Show folder" and four.button is None
    assert not one.refusal_label.isVisible()
    assert buttons(page) == ["Add to this app", "Show folder", "Back"]
    assert "ninstall" not in "".join(buttons(page))


def test_names_are_plain_text(qtbot, window, search, tmp_path) -> None:
    search([FoundApp("folder", "<b>x</b>\u202e", None, tmp_path / "<i>", "<u>")])
    page = find(qtbot, window)
    [row] = page.rows
    assert row.name_label.text() == "<b>x</b>\ufffd"
    assert all(label.textFormat() == Qt.TextFormat.PlainText
               for label in row.findChildren(QLabel))


def test_empty_groups_and_a_missing_rpm_module(qtbot, window, search) -> None:
    search([])
    page = find(qtbot, window)
    assert texts(page).count("None found.") == 3
    window.handler_for("rpm")._database = None
    text = texts(find(qtbot, window))
    assert text.count("None found.") == 2 and (
        "dnf5, rpm, rpmkeys, pkexec or python3-rpm is missing" in text)


def test_packages_that_could_not_be_checked(qtbot, window, monkeypatch) -> None:
    def find_apps(ctx: Any, database: Any, progress: Any, failed: list[str]) -> list[FoundApp]:
        failed.append("rpm")
        return []

    monkeypatch.setattr(page_module, "find_apps", find_apps)
    text = texts(find(qtbot, window))
    assert "The RPM packages could not be checked. Try again later." in text
    assert text.count("None found.") == 2


def test_a_failed_search_says_so(qtbot, window, search) -> None:
    search(ValueError("boom"))
    page = find(qtbot, window)
    assert "did not work" in page.step_label.text() and page.rows == []


class Slow:
    """A search that lasts until it is released, and that does not notice a cancel."""

    def __init__(self) -> None:
        self.started = 0
        self.release = threading.Event()
        self.cancelled: list[bool] = []

    def __call__(self, progress: Any) -> list[FoundApp]:
        self.started += 1
        number = self.started
        progress.step(f"Step {number}", None)
        self.release.wait(5)
        self.release.clear()
        self.cancelled.append(progress.cancelled())
        return [FoundApp("rpm", f"App {number}", None, None, "ACME")]


def test_cancel(qtbot, window, search) -> None:
    slow = Slow()
    search(slow)
    window.home_page.find_button.click()
    page = window.found_page
    qtbot.waitUntil(lambda: page.step_label.text() == "Step 1")
    assert page.bar.isVisible() and page.cancel_button.isVisible()
    page.cancel_button.click()
    assert page.step_label.text() == "The search was cancelled."
    assert not page.cancel_button.isVisible() and not page.bar.isVisible()
    slow.release.set()
    qtbot.waitUntil(lambda: not page._jobs.busy)
    qtbot.wait(20)
    assert slow.cancelled == [True] and page.rows == []     # the late list is not shown


def test_back_and_open_again_while_the_old_search_runs(qtbot, window, search) -> None:
    slow = Slow()
    search(slow)
    window.home_page.find_button.click()
    page = window.found_page
    qtbot.waitUntil(lambda: slow.started == 1)
    page.back_button.click()
    assert window.stack.currentWidget() is window.home_page
    window.home_page.find_button.click()
    assert slow.started == 1 and page.bar.isVisible()
    slow.release.set()
    qtbot.waitUntil(lambda: slow.started == 2)
    slow.release.set()
    qtbot.waitUntil(lambda: bool(page.rows))
    assert [row.app.name for row in page.rows] == ["App 2"] and slow.cancelled == [True, False]


def test_closing_does_not_start_the_waiting_search(qtbot, window, search, monkeypatch) -> None:
    monkeypatch.setattr(window_module, "CLOSE_WAIT_MS", 10)
    slow = Slow()
    search(slow)
    window.home_page.find_button.click()
    qtbot.waitUntil(lambda: slow.started == 1)
    window.found_page.back_button.click()
    window.home_page.find_button.click()    # waits for the first one
    assert window.close() is False
    slow.release.set()
    qtbot.waitUntil(lambda: not window.isVisible())
    qtbot.wait(20)
    assert slow.started == 1 and not any(runner.busy for runner in window._runners)


def test_a_drop_during_a_search_goes_on(qtbot, window, search, ctx) -> None:
    slow = Slow()
    search(slow)
    made = build(ctx)
    window.home_page.find_button.click()
    qtbot.waitUntil(lambda: slow.started == 1)
    window.open_file(made)
    on(qtbot, window, window.confirm_page)
    slow.release.set()
    qtbot.waitUntil(lambda: slow.cancelled == [True])


@pytest.mark.parametrize("reply, says", [
    (RunResult(0, b"", b""), ""), (RunResult(2, b"", b""), "exited with code 2"),
    (RunError("gio timed out"), "gio timed out")])
def test_show_folder(qtbot, window, search, fake_runner, tmp_path, reply, says) -> None:
    folder = tmp_path / "-tool"
    folder.mkdir()
    search([FoundApp("folder", "Tool", None, folder, "")])
    fake_runner.script("gio", reply)
    page = find(qtbot, window)
    page.rows[0].button.click()
    qtbot.waitUntil(lambda: not window._jobs.busy)
    assert fake_runner.argvs("gio") == [["/usr/bin/gio", "open", str(folder)]]
    assert says in page.step_label.text() and bool(page.step_label.text()) == bool(says)
    assert folder.is_dir()


def test_show_a_folder_that_is_gone(qtbot, window, search, fake_runner, tmp_path) -> None:
    search([FoundApp("folder", "Tool", None, tmp_path / "gone", "")])
    page = find(qtbot, window)
    page.rows[0].button.click()
    assert "cannot be found" in page.step_label.text() and fake_runner.argvs("gio") == []


# Adding a found AppImage, with the real search and handler

@pytest.fixture
def real_search(monkeypatch, tmp_path) -> None:
    """The real find_apps, without the system's own folders and packages."""
    from app_installer import found
    for name in ("SYSTEM_LAUNCHERS", "SYSTEM_OPT"):
        monkeypatch.setattr(found, name, tmp_path / name)
    monkeypatch.setattr(RpmHandler, "_database", None, raising=False)


def add(qtbot, window: MainWindow) -> Any:
    """Press "Add to this app" on the only row."""
    window.handler_for("rpm")._database = None
    page = find(qtbot, window)
    [row] = [row for row in page.rows if row.app.kind == "appimage"]
    row.button.click()
    return row.app


def install(qtbot, window: MainWindow) -> Any:
    on(qtbot, window, window.confirm_page)
    window.confirm_page.action_button.click()
    on(qtbot, window, window.result_page)
    return window.result_page


def test_add_and_move_the_old_file(qtbot, window, ctx, real_search, trash) -> None:  # noqa: F811
    made = build(ctx)
    sha256 = digest(made)
    add(qtbot, window)
    page = install(qtbot, window)
    assert str(made) in page.old_file_label.text()
    check = page.old_file_check
    assert check.isVisible() and not check.isChecked()
    assert check.text() == "Move the old file to the trash" and made.exists()
    check.setChecked(True)
    page.done_button.click()
    on(qtbot, window, window.home_page)
    assert not made.exists()
    assert [digest(item) for item in trash.iterdir()] == [sha256]
    assert digest(ctx.paths.applications / "demo-app.AppImage") == sha256


def test_without_the_tick_the_old_file_stays(
        qtbot, window, ctx, real_search, trash) -> None:  # noqa: F811
    made = build(ctx)
    add(qtbot, window)
    install(qtbot, window).done_button.click()
    on(qtbot, window, window.home_page)
    assert made.exists() and list(trash.iterdir()) == []


def test_no_offer_when_the_installed_program_was_kept(
        qtbot, window, ctx, real_search, trash) -> None:  # noqa: F811
    """The app updated itself: the added file was not copied, so it is the only one."""
    handler = window.handler_for("appimage")
    first = build(ctx)
    handler.install(handler.inspect(first, ctx, Steps()), ctx, Steps())
    first.unlink()
    update_itself(ctx, "3.0")
    made = build(ctx, "2.0")
    window.open_file(made, found=True)
    page = install(qtbot, window)
    assert digest(ctx.paths.applications / "demo-app.AppImage") != digest(made)
    assert page.old_file_label.text() == (
        "The installed program was kept, so this file was not copied. "
        f"It stays where it is: {made}")
    assert not page.old_file_check.isVisible()
    page.done_button.click()
    assert made.exists() and digest(made) not in [digest(item) for item in trash.iterdir()]


def test_a_normal_drop_has_no_offer(qtbot, window, ctx, real_search) -> None:
    made = build(ctx)
    add(qtbot, window)                          # remembered only for this one
    on(qtbot, window, window.confirm_page)
    window.confirm_page.cancel_button.click()
    window.open_file(made)
    page = install(qtbot, window)
    assert not page.old_file_check.isVisible() and not page.old_file_label.isVisible()


def test_the_offer_ends_with_the_result_page(qtbot, window, ctx, real_search) -> None:
    made = build(ctx)
    add(qtbot, window)
    install(qtbot, window).done_button.click()
    window.open_file(made)
    page = install(qtbot, window)
    assert not page.old_file_check.isVisible() and not page.old_file_label.isVisible()


def test_what_still_refers_to_the_old_file_is_named(qtbot, window, ctx, real_search) -> None:
    made = build(ctx)
    unit = ctx.paths.config_home / "systemd/user/demo.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"[Service]\nExecStart=%h/Downloads/{made.name}\n")
    add(qtbot, window)
    page = install(qtbot, window)
    assert not page.old_file_check.isVisible()
    assert "stays where it is" in page.old_file_label.text()
    assert str(unit) in page.old_file_label.text()


@pytest.mark.parametrize("change", ["launcher", "running", "hash", "home", "gone"])
def test_a_condition_that_fails_after_the_page_was_shown(
        qtbot, window, ctx, real_search, monkeypatch, trash, change) -> None:  # noqa: F811
    made = build(ctx)
    add(qtbot, window)
    page = install(qtbot, window)
    page.old_file_check.setChecked(True)
    if change == "launcher":
        (ctx.paths.launchers / "late.desktop").write_text(
            f"[Desktop Entry]\nHidden=true\nExec={made}\n")
    elif change == "running":
        monkeypatch.setattr(common, "running_from", lambda path: True)
    elif change == "hash":
        made.write_bytes(b"new")
    elif change == "home":
        Path(f"{made}.home").mkdir()
    else:
        made.unlink()
    before = snapshot(ctx.paths.downloads)
    page.done_button.click()
    qtbot.waitUntil(lambda: "was not moved" in page.old_file_label.text(), timeout=5000)
    assert window.stack.currentWidget() is page and not page.old_file_check.isVisible()
    assert snapshot(ctx.paths.downloads) == before and list(trash.iterdir()) == []
    page.done_button.click()        # now it only closes the page
    assert window.stack.currentWidget() is window.home_page


def test_without_a_trash_the_page_says_so(
        qtbot, window, ctx, real_search, fake_runner) -> None:
    made = build(ctx)
    fake_runner.script("gio", RunResult(1, b"", b"Trash is not supported"))
    add(qtbot, window)
    page = install(qtbot, window)
    page.old_file_check.setChecked(True)
    page.done_button.click()
    qtbot.waitUntil(lambda: "was not moved" in page.old_file_label.text(), timeout=5000)
    assert made.exists()


def test_a_check_that_breaks_does_not_fail_the_install(
        qtbot, window, ctx, real_search, monkeypatch) -> None:
    build(ctx)

    def broken(*_: Any) -> None:
        raise ValueError("boom")

    monkeypatch.setattr(window_module, "check_original", broken)
    add(qtbot, window)
    page = install(qtbot, window)
    assert "could not be checked" in page.old_file_label.text()
    assert not page.old_file_check.isVisible()
    assert (ctx.paths.applications / "demo-app.AppImage").exists()


@pytest.mark.parametrize("reason", ["home", "config", "system"])
def test_the_finished_plan_can_still_refuse(
        qtbot, window, ctx, real_search, tmp_path, reason) -> None:
    """The reasons are true only after the list was made."""
    made = build(ctx)
    window.handler_for("rpm")._database = None
    page = find(qtbot, window)
    [row] = page.rows
    assert row.button is not None
    if reason == "system":
        clash = tmp_path / "system-data/applications/demo-app.desktop"
        clash.parent.mkdir(parents=True)
        clash.touch()
    else:
        clash = Path(f"{made}.{reason}")
        clash.mkdir()
    row.button.click()
    on(qtbot, window, window.blocked_page)
    assert str(clash) in texts(window.blocked_page)
    window.open_file(made)      # dropping the file still works, with a warning
    on(qtbot, window, window.confirm_page)


def test_a_file_that_is_no_longer_an_appimage(qtbot, window, search, ctx, tmp_path) -> None:
    made = build(ctx)
    other = FakeHandler()
    other.make = lambda path: make_plan(ctx, path, kind="archive", blockers=[])
    window.handlers = [other]
    window.open_file(made, found=True)
    on(qtbot, window, window.blocked_page)
    assert "no longer an AppImage" in texts(window.blocked_page)
    other.make = lambda path: make_plan(ctx, path, blockers=[Notice("no", "The real reason.")])
    window.open_file(made, found=True)
    qtbot.waitUntil(lambda: "The real reason." in texts(window.blocked_page))


def test_a_failed_install_makes_no_offer(qtbot, window, ctx, real_search, monkeypatch) -> None:
    build(ctx)

    def fail(*_: Any) -> None:
        raise InstallError("no room")

    add(qtbot, window)
    on(qtbot, window, window.confirm_page)
    monkeypatch.setattr(window.handler_for("appimage"), "install", fail)
    page = install(qtbot, window)
    assert not page.old_file_check.isVisible() and not page.old_file_label.isVisible()


# Old launchers of the same app, on every drop

def test_a_drop_shows_an_old_launcher_and_the_tick_trashes_it(
        qtbot, window, ctx, trash) -> None:  # noqa: F811
    made = build(ctx)
    program = ctx.paths.home / "tools" / "demo"
    program.parent.mkdir()
    program.write_bytes(b"old program")
    old = ctx.paths.launchers / "handmade.desktop"
    old.parent.mkdir(parents=True)
    old.write_text(f"[Desktop Entry]\nType=Application\nName=Demo App\nExec={program}\n")
    window.open_file(made)
    page = window.confirm_page
    on(qtbot, window, page)
    assert page.old_panel.isVisible() and not page.old_check.isChecked()
    assert page.old_label.text() == f"This looks like the same app:\n{old}"
    page.old_check.click()
    install(qtbot, window)
    assert not old.exists() and program.read_bytes() == b"old program"
    assert any("handmade.desktop" in item.name for item in trash.iterdir())
