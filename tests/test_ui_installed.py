"""The installed list, offscreen, with the real record store and a fake handler."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QEvent, QIODevice, Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMessageBox

from app_installer.handlers.base import Context, InstallError
from app_installer.handlers.common import InstalledApp
from app_installer.model import Record, RecordedPath, record_to_json, shorten_path
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
from app_installer.safety import ChangedFile, TrashFailed
from app_installer.system import RunError, RunResult
from app_installer.ui import installed_page as installed_module
from app_installer.ui.installed_page import InstalledPage
from app_installer.ui.main_window import MainWindow


class FakeHandler:
    kind = "appimage"

    def __init__(self, kind: str = "appimage") -> None:
        self.kind = kind
        self.seen: list[Record] = []
        self.errors: list[BaseException] = []    # raised one per call, then success
        self.gate: threading.Event | None = None
        self.apps: dict[str, InstalledApp | BaseException] = {}    # what is on disk now
        self.threads: list[threading.Thread] = []

    def detect(self, path: Path) -> bool:
        return False

    def uninstall(self, record: Record, ctx: Context, progress) -> None:
        self.seen.append(record)
        if self.gate is not None:
            assert self.gate.wait(5)
        if self.errors:
            raise self.errors.pop(0)
        ctx.records.remove(record.id)

    def installed_app(self, record: Record, ctx: Context, progress, *,
                      quick: bool = False) -> InstalledApp:
        assert quick
        self.threads.append(threading.current_thread())
        found = self.apps.get(record.id, InstalledApp(record.version))
        if isinstance(found, BaseException):
            raise found
        return found


@pytest.fixture
def record_store(paths: Paths) -> FileRecordStore:
    return FileRecordStore(paths)


class Dialogs:
    """Answers every QMessageBox; "yes" presses the action button."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.shown: list[dict] = []
        self.during: Callable[[], None] | None = None

    def exec(self, box: QMessageBox) -> int:
        default = box.defaultButton()
        self.shown.append({
            "title": box.windowTitle(), "text": box.text(), "format": box.textFormat(),
            "default": default.text().replace("&", "") if default else None,
            "buttons": [b.text().replace("&", "") for b in box.buttons()],
        })
        if self.during:
            self.during()
        answer = self.answers.pop(0) if self.answers else "no"
        roles = QMessageBox.ButtonRole
        wanted = (roles.DestructiveRole,) if answer == "yes" else (roles.RejectRole,
                                                                   roles.AcceptRole)
        next(b for b in box.buttons() if box.buttonRole(b) in wanted).click()
        return 0


@pytest.fixture
def dialogs(monkeypatch: pytest.MonkeyPatch) -> Dialogs:
    fake = Dialogs()
    monkeypatch.setattr(QMessageBox, "exec", lambda box: fake.exec(box))
    return fake


def put(ctx: Context, app_id: str = "demo", *, kind: str = "appimage",
        state: str = "installed", name: str = "Demo", files: bool = True,
        journal: bool = True, **changes) -> Record:
    """Write a record to the store, with its files unless files is False."""
    paths = ctx.paths
    if kind == "archive":
        targets = [(paths.opt / app_id, "dir")]
    else:
        targets = [(paths.applications / f"{app_id}.AppImage", "file")]
    targets += [(paths.icons / f"{app_id}.png", "file"),
                (paths.launchers / f"{app_id}.desktop", "file")]
    recorded = []
    for path, type in targets:
        if files:
            path.parent.mkdir(parents=True, exist_ok=True)
            if type == "dir":
                path.mkdir()
            else:
                path.write_bytes(b"data")
        recorded.append(RecordedPath(shorten_path(path, paths.home), type, None))
    values = dict(schema=1, id=app_id, name=name, kind=kind, version="1.2", state=state,
                  installed_at="2026-12-24T12:00:00Z", source={}, paths=recorded,
                  replaced=[], user_overrides={}, mime_types=[], extra={})
    values.update(changes)
    record = Record(**values)
    paths.records.mkdir(parents=True, exist_ok=True)
    (paths.records / f"{app_id}.json").write_text(record_to_json(record))
    if state == "installing" and journal:
        (paths.records / f"{app_id}.journal").write_text(json.dumps(
            {"previous": None, "kept": [], "aside": [], "rolling_back": False}))
    return record


@pytest.fixture
def make_page(qtbot, ctx: Context):
    def make(*handlers: FakeHandler) -> tuple[MainWindow, InstalledPage]:
        window = MainWindow(ctx, list(handlers))
        qtbot.addWidget(window)
        page = InstalledPage(window)
        window.set_installed_widget(page)
        window.show()
        return window, page

    return make


def idle(qtbot, window: MainWindow) -> None:
    qtbot.waitUntil(lambda: not window._jobs.busy, timeout=5000)


def png(color: int) -> bytes:
    image = QImage(64, 64, QImage.Format.Format_RGB32)
    image.fill(color)
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data.data())


def row_icon(page: InstalledPage, app_id: str) -> QImage:
    return page.rows[app_id].layout().itemAt(0).widget().pixmap().toImage()


# The list

def test_record_is_listed_with_its_facts(ctx, make_page):
    put(ctx, name="My <b>App</b>\u202e")
    _, page = make_page(FakeHandler())
    row = page.rows["demo"]
    assert row.name_label.text() == "My <b>App</b>\ufffd"
    assert row.name_label.textFormat() == Qt.TextFormat.PlainText
    assert row.details_label.text() == "1.2 · AppImage · 2026-12-24"
    assert row.isVisible() and not row.badge.isVisible()
    assert not page.empty_label.isVisible() and not page.banners


def test_empty_list_shows_a_hint_and_long_lists_scroll(qtbot, ctx, make_page):
    window, page = make_page()
    assert page.empty_label.isVisible() and not page.rows
    for number in range(30):
        put(ctx, f"app{number}", version=None, installed_at="garbage")
    window.records_changed.emit()
    assert len(page.rows) == 30 and not page.empty_label.isVisible()
    assert page.rows["app0"].details_label.text() == "AppImage · garbage"
    qtbot.waitUntil(lambda: page.scroll_area.verticalScrollBar().maximum() > 0)


def test_icon_comes_from_the_recorded_icon_file_else_generic(ctx, make_page):
    for app_id in ("good", "broken", "huge", "gone"):
        put(ctx, app_id)
    icons = ctx.paths.icons
    (icons / "good.png").write_bytes(png(0xFF0000))
    (icons / "huge.png").write_bytes(png(0xFF0000) + bytes(6 * 2**20))
    (icons / "gone.png").unlink()
    _, page = make_page()
    assert row_icon(page, "good").pixelColor(20, 20).name() == "#ff0000"
    generic = row_icon(page, "broken")
    assert not generic.isNull()
    assert generic != row_icon(page, "good")
    assert row_icon(page, "huge") == generic and row_icon(page, "gone") == generic


def test_missing_file_badge(qtbot, ctx, make_page):
    put(ctx, "whole")
    put(ctx, "broken")
    (ctx.paths.launchers / "broken.desktop").unlink()
    # A dangling symlink is still there as far as the badge goes.
    program = ctx.paths.applications / "whole.AppImage"
    program.unlink()
    program.symlink_to("/nonexistent")
    _, page = make_page()
    assert page.rows["broken"].badge.isVisible()
    assert not page.rows["whole"].badge.isVisible()


class Renderer:
    """Stands in for render_svg: red PNGs, held back until the gate opens."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.calls: list[bytes] = []
        self.threads: list[threading.Thread] = []

    def __call__(self, data: bytes, runner) -> bytes | None:
        self.calls.append(data)
        self.threads.append(threading.current_thread())
        assert self.gate.wait(5)
        return None if b"bad" in data else png(0xFF0000)


@pytest.fixture
def renderer(monkeypatch: pytest.MonkeyPatch):
    fake = Renderer()
    monkeypatch.setattr(installed_module, "render_svg", fake)
    yield fake
    fake.gate.set()


def put_svg(ctx: Context, app_id: str, data: bytes) -> Path:
    icon = ctx.paths.icons / f"{app_id}.svg"
    icon.parent.mkdir(parents=True, exist_ok=True)
    icon.write_bytes(data)
    paths = [RecordedPath(shorten_path(icon, ctx.paths.home), "file", None)]
    put(ctx, app_id, files=False, paths=paths)
    return icon


def red(page: InstalledPage, app_id: str) -> bool:
    return row_icon(page, app_id).pixelColor(20, 20).name() == "#ff0000"


def test_svg_icons_are_rendered_beside_other_jobs(qtbot, ctx, make_page, renderer):
    put_svg(ctx, "one", b"<svg>1</svg>")
    put_svg(ctx, "two", b"<svg>bad</svg>")
    window, page = make_page()
    generic = row_icon(page, "one")
    assert not generic.isNull() and not red(page, "one")
    done = []
    assert window.run_job(lambda progress: 1, done.append)    # not "busy"
    qtbot.waitUntil(lambda: bool(done))
    assert not window.notice_label.text()

    window.records_changed.emit()    # the rows are rebuilt while one is rendering
    renderer.gate.set()
    qtbot.waitUntil(lambda: red(page, "one") and len(renderer.calls) == 2)
    qtbot.waitUntil(lambda: not page._renders.busy)
    assert row_icon(page, "two") == generic
    assert threading.main_thread() not in renderer.threads

    page.refresh()    # both outcomes are remembered
    assert red(page, "one") and len(renderer.calls) == 2 and not page._renders.busy


def test_a_changed_svg_icon_is_rendered_again(qtbot, ctx, make_page, renderer):
    renderer.gate.set()
    icon = put_svg(ctx, "one", b"<svg>1</svg>")
    _, page = make_page()
    qtbot.waitUntil(lambda: red(page, "one"))
    os.utime(icon, ns=(1, 1))
    page.refresh()
    qtbot.waitUntil(lambda: len(renderer.calls) == 2 and not page._renders.busy)


def test_closing_while_an_icon_is_rendered(qtbot, ctx, make_page, renderer, monkeypatch):
    monkeypatch.setattr("app_installer.ui.main_window.CLOSE_WAIT_MS", 10)
    put_svg(ctx, "one", b"<svg>1</svg>")
    put_svg(ctx, "two", b"<svg>2</svg>")
    window, page = make_page()
    assert window.close() is False    # the thread must not be destroyed
    renderer.gate.set()
    qtbot.waitUntil(lambda: not window.isVisible())
    assert len(renderer.calls) == 1 and not page._renders.busy


# Uninstall

def test_uninstall_asks_first_and_cancel_does_nothing(ctx, make_page, dialogs):
    put(ctx, name="<i>Demo</i>")
    handler = FakeHandler()
    _, page = make_page(handler)
    page.rows["demo"].uninstall_button.click()
    (question,) = dialogs.shown
    assert question["format"] == Qt.TextFormat.PlainText
    assert question["default"] == "Cancel"
    text = question["text"]
    assert "<i>Demo</i>" in text
    for path in (ctx.paths.applications / "demo.AppImage", ctx.paths.icons / "demo.png",
                 ctx.paths.launchers / "demo.desktop"):
        assert str(path) in text
    assert "trash" in text and "settings for the app are kept" in text
    assert handler.seen == [] and "demo" in page.rows


@pytest.mark.parametrize("exists", [True, False])
@pytest.mark.parametrize("desktop", ["Bureau", None])
def test_a_copy_in_an_earlier_desktop_folder(ctx, make_page, dialogs, fake_runner, qtbot,
                                             exists, desktop):
    home = ctx.paths.home
    object.__setattr__(ctx.paths, "desktop", home / desktop if desktop else None)
    record = put(ctx)
    old = home / "Schreibtisch" / "demo.desktop"
    if exists:
        old.parent.mkdir()
        old.write_text("x")
    record.paths.append(RecordedPath("~/Schreibtisch/demo.desktop", "file", None))
    (ctx.paths.records / "demo.json").write_text(record_to_json(record))
    window, page = make_page(FakeHandler())
    row = page.rows["demo"]
    assert not row.badge.isVisible()

    row.uninstall_button.click()
    text = dialogs.shown[0]["text"]
    removed, _, kept = text.partition("earlier Desktop folder stays")
    assert str(ctx.paths.launchers / "demo.desktop") in removed and str(old) not in removed
    assert (str(old) in kept) is exists

    row.files_button.click()
    idle(qtbot, window)
    assert fake_runner.argvs()[-1][-1] == str(ctx.paths.applications)


def test_uninstall_removes_the_row(qtbot, ctx, make_page, dialogs):
    put(ctx, extra={"_force_changed": True, "_delete_permanently": True, "keep": 1})
    handler = FakeHandler()
    window, page = make_page(handler)
    dialogs.answers = ["yes"]
    page.rows["demo"].uninstall_button.click()
    idle(qtbot, window)
    assert not page.rows and page.empty_label.isVisible()
    assert len(dialogs.shown) == 1
    # Transient keys from a record file must not skip any question.
    assert handler.seen[0].extra == {"keep": 1}


def test_changed_files_then_trash_failure_each_ask_and_combine(qtbot, ctx, make_page, dialogs):
    record = put(ctx)
    program = ctx.paths.applications / "demo.AppImage"
    icon = ctx.paths.icons / "demo.png"
    changed = ChangedFile(program)
    changed.paths = [program, icon]
    handler = FakeHandler()
    handler.errors = [changed, TrashFailed(program, "no trash here")]
    window, page = make_page(handler)
    dialogs.answers = ["yes", "yes", "yes"]
    stored = (ctx.paths.records / "demo.json").read_text()
    seen_on_disk = []
    dialogs.during = lambda: seen_on_disk.append((ctx.paths.records / "demo.json").read_text())

    page.rows["demo"].uninstall_button.click()
    qtbot.waitUntil(lambda: not page.rows, timeout=5000)
    idle(qtbot, window)

    assert [r.extra for r in handler.seen] == [
        {}, {"_force_changed": True},
        {"_force_changed": True, "_delete_permanently": True}]
    assert record.extra == {} and seen_on_disk == [stored] * 3
    second, third = dialogs.shown[1], dialogs.shown[2]
    assert str(program) in second["text"] and str(icon) in second["text"]
    assert "cannot be undone" in third["text"] and "no trash here" in third["text"]
    assert {q["default"] for q in dialogs.shown} == {"Cancel"}
    assert {q["format"] for q in dialogs.shown} == {Qt.TextFormat.PlainText}


def test_files_saved_in_an_archive_app_are_mentioned(qtbot, ctx, make_page, dialogs):
    put(ctx, kind="archive")
    handler = FakeHandler("archive")
    handler.errors = [TrashFailed(ctx.paths.opt / "demo", "no trash here")]
    window, page = make_page(handler)
    dialogs.answers = ["yes"]
    page.rows["demo"].uninstall_button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2, timeout=5000)
    first, second = (question["text"] for question in dialogs.shown)
    assert "Your settings for the app are kept" not in first
    assert "Anything saved inside its own folder goes with it." in first
    assert "Anything saved inside the app's own folder is deleted too." in second


@pytest.mark.parametrize("error", ["changed", "trash"])
def test_declining_the_second_question_keeps_the_app(qtbot, ctx, make_page, dialogs, error):
    put(ctx)
    program = ctx.paths.applications / "demo.AppImage"
    handler = FakeHandler()
    handler.errors = [ChangedFile(program) if error == "changed" else TrashFailed(program)]
    window, page = make_page(handler)
    dialogs.answers = ["yes", "no"]
    page.rows["demo"].uninstall_button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2, timeout=5000)
    idle(qtbot, window)
    assert str(program) in dialogs.shown[1]["text"]
    assert len(handler.seen) == 1 and "demo" in page.rows


@pytest.mark.parametrize("error, expected", [
    (InstallError("marker <b>missing</b>"), "marker <b>missing</b>"),
    (ValueError("secret internals"), "Something unexpected went wrong"),
])
def test_uninstall_failure_is_shown(qtbot, ctx, make_page, dialogs, error, expected):
    put(ctx)
    handler = FakeHandler()
    handler.errors = [error]
    window, page = make_page(handler)
    dialogs.answers = ["yes"]
    page.rows["demo"].uninstall_button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2, timeout=5000)
    assert expected in dialogs.shown[1]["text"]
    assert "secret" not in dialogs.shown[1]["text"]
    assert dialogs.shown[1]["format"] == Qt.TextFormat.PlainText
    assert "demo" in page.rows


def test_no_handler_for_the_kind_is_said(ctx, make_page, dialogs):
    put(ctx, kind="archive")
    handler = FakeHandler("appimage")
    _, page = make_page(handler)
    page.rows["demo"].uninstall_button.click()
    (message,) = dialogs.shown
    assert "cannot uninstall Archive" in message["text"]
    assert handler.seen == []


def test_busy_window_refuses_the_uninstall(qtbot, ctx, make_page, dialogs):
    put(ctx, "one")
    put(ctx, "two")
    handler = FakeHandler()
    handler.gate = threading.Event()
    window, page = make_page(handler)
    dialogs.answers = ["yes", "yes"]
    page.rows["one"].uninstall_button.click()
    page.rows["two"].uninstall_button.click()
    assert "still running" in window.notice_label.text()
    handler.gate.set()
    idle(qtbot, window)
    assert [r.id for r in handler.seen] == ["one"]
    assert list(page.rows) == ["two"]


def test_no_dialog_while_the_window_is_closing(qtbot, ctx, make_page, dialogs, monkeypatch):
    monkeypatch.setattr("app_installer.ui.main_window.CLOSE_WAIT_MS", 10)
    put(ctx)
    handler = FakeHandler()
    handler.gate = threading.Event()
    handler.errors = [TrashFailed(ctx.paths.applications / "demo.AppImage")]
    window, page = make_page(handler)
    dialogs.answers = ["yes"]
    page.rows["demo"].uninstall_button.click()
    window.close()
    assert window.isVisible()    # waiting for the job
    handler.gate.set()
    qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
    assert len(dialogs.shown) == 1


# Show files

@pytest.mark.parametrize("kind", ["appimage", "archive"])
def test_show_files_opens_the_folder_on_the_worker(qtbot, ctx, make_page, fake_runner,
                                                   dialogs, kind):
    put(ctx, kind=kind)
    threads = []
    fake_runner.script("gio", lambda argv: threads.append(threading.current_thread()))
    window, page = make_page(FakeHandler())
    page.rows["demo"].files_button.click()
    idle(qtbot, window)
    folder = ctx.paths.applications if kind == "appimage" else ctx.paths.opt / "demo"
    assert fake_runner.argvs() == [["/usr/bin/gio", "open", str(folder)]]
    assert threads[0] is not threading.main_thread()
    assert dialogs.shown == []


@pytest.mark.parametrize("reply", [RunError("cannot run gio"), RunResult(2, b"", b"")])
def test_show_files_reports_a_failure(qtbot, ctx, make_page, fake_runner, dialogs, reply):
    put(ctx)
    fake_runner.script("gio", reply)
    window, page = make_page()
    page.rows["demo"].files_button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 1, timeout=5000)
    assert "Could not open" in dialogs.shown[0]["text"]


def test_show_files_with_a_missing_folder(ctx, make_page, fake_runner, dialogs):
    put(ctx, kind="archive", files=False)
    _, page = make_page()
    page.rows["demo"].files_button.click()
    assert "cannot be found" in dialogs.shown[0]["text"]
    assert fake_runner.calls == []


# Interrupted installs

def test_banner_and_clean_up(qtbot, ctx, make_page, dialogs, fake_runner):
    put(ctx, "one", state="installing", name="<b>One</b>")
    put(ctx, "two", state="installing")
    window, page = make_page()
    assert sorted(page.banners) == ["one", "two"] and not page.rows
    banner = page.banners["one"]
    assert banner.isVisible() and banner.label.textFormat() == Qt.TextFormat.PlainText
    assert "<b>One</b>" in banner.label.text()
    program = ctx.paths.applications / "one.AppImage"
    banner.button.click()    # declined
    (question,) = dialogs.shown
    assert question["default"] == "Cancel" and question["title"] == "Clean up"
    assert "trash" in question["text"] and str(program) in question["text"]
    assert program.exists() and "one" in page.banners
    fake_runner.script("gio", lambda argv: os.unlink(argv[-1]))
    ctx.records.runner = fake_runner
    dialogs.answers = ["yes"]
    with qtbot.waitSignal(window.records_changed, timeout=5000):
        banner.button.click()
    idle(qtbot, window)
    assert fake_runner.argvs("gio")[-1][-1] == str(program)
    assert sorted(page.banners) == ["two"]
    assert not program.exists() and ctx.records.get("one") is None
    assert (ctx.paths.applications / "two.AppImage").exists()
    assert len(dialogs.shown) == 2


def test_clean_up_says_where_an_item_was_left(qtbot, ctx, make_page, dialogs):
    put(ctx, state="installing", kind="archive")
    window, page = make_page()
    dialogs.answers = ["yes"]    # and the store has no trash
    page.banners["demo"].button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2, timeout=5000)
    [kept] = ctx.paths.opt.glob("demo.kept-*")
    assert str(kept) in dialogs.shown[1]["text"]
    assert not page.banners


def test_an_unusable_journal_offers_to_remove_the_entry(qtbot, ctx, make_page, dialogs):
    put(ctx, state="installing", journal=False)
    window, page = make_page()
    page.banners["demo"].button.click()    # declined
    assert dialogs.shown[0]["title"] == "Remove from list"
    assert "nothing was changed" in dialogs.shown[0]["text"]
    assert "demo" in page.banners
    dialogs.answers = ["yes"]
    page.banners["demo"].button.click()
    [kept] = ctx.paths.records.iterdir()
    assert str(kept) in dialogs.shown[2]["text"]
    assert not page.banners and page.empty_label.isVisible()
    assert (ctx.paths.applications / "demo.AppImage").exists()


def test_an_unreadable_record_is_listed(qtbot, ctx, make_page, dialogs):
    put(ctx)
    file = ctx.paths.records / "demo.json"
    file.write_text("{")
    window, page = make_page()
    assert not page.rows and not page.empty_label.isVisible()
    row = page.unreadable["demo"]
    assert "cannot be read" in row.label.text() and row.isVisible()
    row.button.click()    # declined
    assert dialogs.shown[0]["default"] == "Cancel" and file.read_text() == "{"
    dialogs.answers = ["yes"]
    row.button.click()
    [kept] = ctx.paths.records.iterdir()
    assert kept.read_text() == "{" and str(kept) in dialogs.shown[2]["text"]
    assert not page.unreadable and page.empty_label.isVisible()


def test_an_unreadable_record_names_the_earlier_version(ctx, make_page, dialogs):
    put(ctx, kind="archive")
    old = ctx.paths.opt / "demo.old-0000000a"
    (ctx.paths.opt / "demo").rename(old)
    (ctx.paths.records / "demo.json").write_text("{")
    _, page = make_page()
    page.unreadable["demo"].button.click()
    text = dialogs.shown[0]["text"]
    assert text.endswith(str(old)) and "earlier version" in text


def test_the_list_is_not_called_empty_beside_an_interrupted_install(ctx, make_page):
    put(ctx, state="installing")
    _, page = make_page()
    assert page.banners and not page.empty_label.isVisible()


@pytest.mark.parametrize("width, points", [(400, 9), (720, 20)])
def test_a_long_name_is_shown_in_full(qtbot, ctx, make_page, width, points):
    name = "A Very Long Application Name For Professional Video Editing Suite"
    put(ctx, name=name)
    put(ctx, "other", name=name, state="installing")
    window, page = make_page(FakeHandler())
    font = page.font()
    font.setPointSize(points)
    page.setFont(font)
    window.resize(width, 640)

    def shown_in_full() -> None:
        row = page.rows["demo"]
        labels = [row.name_label, row.details_label, page.banners["other"].label]
        assert all(label.height() >= label.heightForWidth(label.width()) for label in labels)

    qtbot.waitUntil(shown_in_full, timeout=2000)
    # A text that gets longer later needs the room, too.
    qtbot.waitUntil(lambda: not page._states.busy)    # it shows a text, too
    row = page.rows["demo"]
    qtbot.wait(50)
    short = row.height()
    row.show_app(InstalledApp("1.2.3 " * 15))
    qtbot.waitUntil(lambda: row.height() > short, timeout=2000)
    qtbot.waitUntil(shown_in_full, timeout=2000)
    row.show_app(InstalledApp(None))
    qtbot.waitUntil(lambda: row.height() <= short, timeout=2000)
    window.resize(width + 600, 640)
    row.show_app(InstalledApp("1"))
    qtbot.waitUntil(lambda: row.height() < short, timeout=2000)
    window.resize(width, 640)
    qtbot.waitUntil(lambda: row.width() < width, timeout=2000)
    qtbot.waitUntil(shown_in_full, timeout=2000)


def test_clean_up_that_fails_is_shown(qtbot, ctx, make_page, dialogs, monkeypatch):
    put(ctx, state="installing")

    def fail(record: Record) -> None:
        raise InstallError("Could not clean up everything: x")

    monkeypatch.setattr(ctx.records, "cleanup", fail)
    window, page = make_page()
    dialogs.answers = ["yes"]
    with qtbot.waitSignal(window.records_changed, timeout=5000):
        page.banners["demo"].button.click()
    qtbot.waitUntil(lambda: len(dialogs.shown) == 2, timeout=5000)
    assert "Could not clean up everything" in dialogs.shown[1]["text"]
    assert "demo" in page.banners


@pytest.mark.parametrize("state", ["installed", "installing"])
def test_clean_up_shows_the_warnings_of_the_finished_install(
        qtbot, ctx, make_page, dialogs, monkeypatch, state):
    put(ctx, state="installing")

    def finish(record: Record) -> None:
        put(ctx, state=state, extra={"warnings": ["Left <b>/x.old</b> in place."]})

    monkeypatch.setattr(ctx.records, "cleanup", finish)
    window, page = make_page()
    dialogs.answers = ["yes"]
    with qtbot.waitSignal(window.records_changed, timeout=5000):
        page.banners["demo"].button.click()
    idle(qtbot, window)
    if state == "installing":
        assert len(dialogs.shown) == 1    # the question
    else:
        (_, message) = dialogs.shown
        assert message["title"] == "Clean up"
        assert message["text"] == "Left <b>/x.old</b> in place."
        assert message["format"] == Qt.TextFormat.PlainText


def test_the_install_running_now_is_not_flagged(ctx, make_page):
    window, page = make_page()
    put(ctx, "running", state="installing")
    put(ctx, "old", state="installing")

    class Plan:
        app_id = "running"

    window.confirm_page.plan = Plan()
    window.stack.setCurrentWidget(window.progress_page)
    page.refresh()
    assert list(page.banners) == ["old"]
    # Back on Home the install is over, so a record left behind is flagged.
    window.show_home()
    assert sorted(page.banners) == ["old", "running"]


# What is installed now

def details(qtbot, page: InstalledPage, app_id: str = "demo") -> str:
    qtbot.waitUntil(lambda: not page._states.busy)
    return page.rows[app_id].details_label.text()


@pytest.mark.parametrize("version, app, shown", [
    ("1.2", InstalledApp("1.2"), "1.2"),
    ("1.0", InstalledApp("3.0", changed=True), "Updated itself to 3.0"),
    ("1.0", InstalledApp(None, changed=True), "Changed since it was installed"),
    ("1.0", InstalledApp("1.0", changed=True, damaged=True), "Changed since it was installed"),
    (None, InstalledApp(None), "Demo <b>x</b>\ufffd.AppImage"),
    ("1.0", InstallError("no"), "1.0"),
    ("1.0", KeyError("x"), "1.0"),
])
def test_version_of_what_is_on_disk(qtbot, ctx, make_page, version, app, shown) -> None:
    put(ctx, version=version, source={"filename": "Demo <b>x</b>\u202e.AppImage"})
    handler = FakeHandler()
    handler.apps["demo"] = app
    _, page = make_page(handler)
    assert details(qtbot, page) == f"{shown} · AppImage · 2026-12-24"
    assert page.rows["demo"].details_label.textFormat() == Qt.TextFormat.PlainText
    assert handler.threads and threading.main_thread() not in handler.threads


def test_one_app_that_cannot_be_checked_hides_nothing_else(qtbot, ctx, make_page) -> None:
    for app_id in ("a", "b"):
        put(ctx, app_id)
    handler = FakeHandler()
    handler.apps = {"a": KeyError("x"), "b": InstalledApp("9", changed=True)}
    _, page = make_page(handler)
    assert details(qtbot, page, "b").startswith("Updated itself to 9 ")
    assert details(qtbot, page, "a").startswith("1.2 ")


def test_checked_again_when_the_window_becomes_active(
        qtbot, ctx, make_page, monkeypatch) -> None:
    put(ctx)
    handler = FakeHandler()
    window, page = make_page(handler)
    details(qtbot, page)
    count, row = len(handler.threads), page.rows["demo"]
    handler.apps["demo"] = InstalledApp("2.0", changed=True)

    def activate() -> str:
        QApplication.sendEvent(window, QEvent(QEvent.Type.WindowActivate))
        return details(qtbot, page)

    assert activate().startswith("1.2 ") and len(handler.threads) == count    # too soon
    page._checked_at -= installed_module.CHECK_AGAIN_AFTER
    assert activate().startswith("Updated itself to 2.0 ")
    assert len(handler.threads) == count + 1 and page.rows["demo"] is row
    assert installed_module.CHECK_AGAIN_AFTER == 5.0
    page._checked_at -= installed_module.CHECK_AGAIN_AFTER
    window.stack.setCurrentWidget(window.blocked_page)    # the list is not on the screen
    activate()
    assert len(handler.threads) == count + 1
