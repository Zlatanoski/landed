"""Drop, confirm, install, listed, uninstall: the real window, handlers and record store.

Only "gio", the desktop refresh and the start of the installed app are faked. unsquashfs, bwrap and
desktop-file-validate run for real on files built here. "gio trash" moves items
into a folder, so that uninstall can be checked file by file.
"""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import builders as b
import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from app_installer.__main__ import create_window
from app_installer.handlers import appimage, archive
from app_installer.paths import Paths
from app_installer.system import LaunchResult, SubprocessRunner
from app_installer.ui.installed_page import InstalledPage
from app_installer.ui.main_window import MainWindow

REAL = {"unsquashfs", "bwrap", "desktop-file-validate"}
TIMEOUT = 30_000

DESKTOP = """[Desktop Entry]
Type=Application
Name=Demo App
Exec=AppRun %U
Icon=demo
Categories=Utility;
"""


class MixedRunner:
    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.real = SubprocessRunner()

    def run(self, argv, **kwargs):
        # The app's own child process that renders SVG icons is real too.
        real = os.path.basename(argv[0]) in REAL or argv[-1].endswith("svg_child.py")
        target = self.real if real else self.fake
        return target.run(argv, **kwargs)

    def launch(self, argv, **kwargs):
        return self.fake.launch(argv, **kwargs)


@dataclass
class Case:
    app_id: str
    name: str
    build: Callable[[Path, str], Path]    # (folder, version) -> the downloaded file
    paths: Callable[[Paths], set[Path]]


def _appimage(folder: Path, version: str) -> Path:
    return b.make_appimage(folder, DESKTOP, b.PNG_BYTES, version=version,
                           name=f"Demo App-{version}.AppImage")


def _archive(folder: Path, version: str) -> Path:
    old = "blender-5.3.1-linux-x64"
    top = f"blender-{version}-linux-x64"
    layout = [dataclasses.replace(e, path=e.path.replace(old, top)) for e in b.BLENDER]
    layout.append(b.file(f"{top}/version.txt", version.encode()))
    return b.make_tar(folder, layout, "xz", name=f"{top}.tar.xz")


def _shared(paths: Paths, app_id: str, icon: str) -> set[Path]:
    launcher = f"{app_id}.desktop"
    return {paths.icons / icon, paths.launchers / launcher, paths.desktop / launcher}


CASES = [
    Case("demo-app", "Demo App", _appimage,
         lambda p: {p.applications / "demo-app.AppImage"} | _shared(p, "demo-app", "demo-app.png")),
    Case("blender", "Blender", _archive,
         lambda p: {p.opt / "blender"} | _shared(p, "blender", "blender.svg")),
]


@pytest.fixture(params=CASES, ids=["appimage", "archive"])
def case(request: pytest.FixtureRequest) -> Case:
    return request.param


@pytest.fixture(autouse=True)
def not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (appimage, archive):
        monkeypatch.setattr(module, "running_from", lambda path: False)


@pytest.fixture(autouse=True)
def trash(tmp_path: Path, fake_runner: Any) -> Path:
    folder = tmp_path / "trash"
    folder.mkdir()

    def gio(argv: list[str]) -> None:
        assert argv[1] == "trash", argv
        source = Path(argv[-1])
        os.rename(source, folder / f"{len(list(folder.iterdir()))}-{source.name}")

    fake_runner.script("gio", gio)
    return folder


@pytest.fixture
def window(qtbot, paths: Paths, fake_runner: Any):
    window = create_window(paths, MixedRunner(fake_runner))
    qtbot.addWidget(window)
    window.show()
    yield window
    window.close()


@pytest.fixture
def downloads(isolated_home: Path) -> Path:
    folder = isolated_home / "Downloads"
    folder.mkdir()
    return folder


def installed_page(window: MainWindow) -> InstalledPage:
    page = window.home_page.installed_widget
    assert isinstance(page, InstalledPage)
    return page


def drop(window: MainWindow, path: Path) -> None:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    actions = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction
    buttons, keys = Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    enter = QDragEnterEvent(QPoint(5, 5), actions, mime, buttons, keys)
    QApplication.sendEvent(window, enter)
    assert enter.isAccepted()
    event = QDropEvent(QPointF(5, 5), actions, mime, buttons, keys)
    QApplication.sendEvent(window, event)
    assert event.isAccepted() and event.dropAction() == Qt.DropAction.CopyAction


def wait_for(qtbot, window: MainWindow, page: Any) -> None:
    qtbot.waitUntil(lambda: window.stack.currentWidget() is page, timeout=TIMEOUT)


def click(qtbot, button: QPushButton) -> None:
    assert button.isVisible() and button.isEnabled(), button.text()
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


def confirm_and_finish(qtbot, window: MainWindow) -> None:
    click(qtbot, window.confirm_page.action_button)
    wait_for(qtbot, window, window.result_page)
    result = window.result_page
    assert result.title_label.text().startswith("Installed "), (
        result.message_label.text(), result.log_view.toPlainText())
    assert result.details_label.text() == ""    # no warnings
    click(qtbot, result.done_button)
    assert window.stack.currentWidget() is window.home_page


def install(qtbot, window: MainWindow, source: Path, action: str = "Install",
            name: str | None = None) -> None:
    drop(window, source)
    wait_for(qtbot, window, window.confirm_page)
    assert window.confirm_page.action_button.text() == action
    if name is not None:
        window.confirm_page.name_edit.setText(name)
    confirm_and_finish(qtbot, window)


def answer_yes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    asked: list[str] = []

    def exec_(box: QMessageBox) -> int:
        asked.append(box.text())
        next(button for button in box.buttons()
             if box.buttonRole(button) == QMessageBox.ButtonRole.DestructiveRole).click()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", exec_)
    return asked


def test_drop_install_list_uninstall(qtbot, window: MainWindow, case: Case, paths: Paths,
                                     downloads: Path, trash: Path, fake_runner: Any,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    source = case.build(downloads, "5.3.1")
    original = source.read_bytes()
    mode = source.stat().st_mode

    install(qtbot, window, source)

    wanted = case.paths(paths)
    for path in wanted:
        assert path.exists(), path
    record = window.ctx.records.get(case.app_id)
    assert record is not None and record.state == "installed"
    assert {path.name for path in wanted} == {Path(p.path).name for p in record.paths}
    row = installed_page(window).rows[case.app_id]
    assert row.isVisible() and row.name_label.text() == case.name
    assert not row.badge.isVisible()

    asked = answer_yes(monkeypatch)
    click(qtbot, row.uninstall_button)
    qtbot.waitUntil(lambda: case.app_id not in installed_page(window).rows, timeout=TIMEOUT)

    assert len(asked) == 1 and case.name in asked[0]
    for path in wanted:
        assert not os.path.lexists(path), path
    trashed = sorted(p.name.split("-", 1)[1] for p in trash.iterdir())
    assert trashed == sorted(path.name for path in wanted)
    assert window.ctx.records.get(case.app_id) is None
    assert list(paths.records.iterdir()) == []
    assert installed_page(window).empty_label.isVisible()
    assert source.read_bytes() == original and source.stat().st_mode == mode
    assert not any(argv[0] == "/usr/bin/gtk-launch" for argv in fake_runner.argvs())
    assert fake_runner.launches == []


def test_launch_after_install(qtbot, window: MainWindow, case: Case, downloads: Path,
                              paths: Paths, fake_runner: Any) -> None:
    fake_runner.script("launch", LaunchResult(None))
    drop(window, case.build(downloads, "1.0"))
    wait_for(qtbot, window, window.confirm_page)
    click(qtbot, window.confirm_page.action_button)
    wait_for(qtbot, window, window.result_page)
    click(qtbot, window.result_page.launch_button)
    qtbot.waitUntil(lambda: window.result_page.launch_label.text() == "Started.",
                    timeout=TIMEOUT)
    program = {"demo-app": paths.applications / "demo-app.AppImage",
               "blender": paths.opt / "blender" / "blender"}[case.app_id]
    click(qtbot, window.result_page.done_button)
    row = installed_page(window).rows[case.app_id]
    click(qtbot, row.open_button)
    qtbot.waitUntil(lambda: window.notice_label.text() == f"{case.name}: Started.",
                    timeout=TIMEOUT)
    assert [call.argv for call in fake_runner.launches] == [[str(program)]] * 2
    assert fake_runner.argvs("gtk-launch") == []


def test_upgrade_keeps_the_edited_name(qtbot, window: MainWindow, case: Case, paths: Paths,
                                       downloads: Path, trash: Path) -> None:
    install(qtbot, window, case.build(downloads, "5.3.1"), name="My Own Name")
    newer = case.build(downloads, "5.4.0")

    drop(window, newer)
    wait_for(qtbot, window, window.confirm_page)
    assert window.confirm_page.action_button.text() == "Upgrade"
    assert window.confirm_page.name_edit.text() == "My Own Name"
    confirm_and_finish(qtbot, window)

    launcher = paths.launchers / f"{case.app_id}.desktop"
    assert "Name=My Own Name\n" in launcher.read_text()
    record = window.ctx.records.get(case.app_id)
    assert record is not None
    assert record.name == "My Own Name"
    assert record.source["filename"] == newer.name
    assert installed_page(window).rows[case.app_id].name_label.text() == "My Own Name"
    assert any(trash.iterdir())    # the old version
    assert not list(paths.home.rglob("*.old-*"))


def test_the_same_file_again_offers_repair(qtbot, window: MainWindow, case: Case,
                                           paths: Paths, downloads: Path) -> None:
    source = case.build(downloads, "5.3.1")
    install(qtbot, window, source)
    launcher = paths.launchers / f"{case.app_id}.desktop"
    launcher.unlink()
    installed_page(window).refresh()
    assert installed_page(window).rows[case.app_id].badge.isVisible()

    install(qtbot, window, source, action="Repair")

    assert launcher.is_file()
    assert not installed_page(window).rows[case.app_id].badge.isVisible()


def test_a_blocked_file_has_no_install_button(qtbot, window: MainWindow, paths: Paths,
                                              downloads: Path) -> None:
    drop(window, b.make_tar(downloads, b.SOURCE_TREE, name="hello-1.0.tar.gz"))
    wait_for(qtbot, window, window.blocked_page)

    assert window.blocked_page.reason_label.text()
    visible = [button.text() for button in window.findChildren(QPushButton)
               if button.isVisible()]
    assert visible == ["Back"]
    assert not paths.records.exists() or not list(paths.records.iterdir())
    click(qtbot, window.blocked_page.back_button)
    assert window.stack.currentWidget() is window.home_page


@pytest.mark.parametrize("put_in", [False, True])
def test_an_older_file_and_a_program_that_updated_itself(
        qtbot, window: MainWindow, paths: Paths, downloads: Path, trash: Path,
        put_in: bool) -> None:
    source = _appimage(downloads, "1.0")
    install(qtbot, window, source)
    program = paths.applications / "demo-app.AppImage"
    # The list compares the size only, so the new version has another one.
    program.write_bytes(_appimage(downloads, "3.0").read_bytes() + bytes(4096))
    updated = program.read_bytes()

    drop(window, source)
    wait_for(qtbot, window, window.confirm_page)
    page = window.confirm_page
    assert page.keep_radio.isChecked() and page.action_button.text() == "Repair"
    assert page.keep_radio.text() == "Keep the installed program (3.0)"
    if put_in:
        page.replace_radio.click()
        assert page.action_button.text() == "Downgrade"
        assert page.replaces_label.text() == "Demo App 3.0"
    confirm_and_finish(qtbot, window)

    assert program.read_bytes() == (source.read_bytes() if put_in else updated)
    record = window.ctx.records.get("demo-app")
    assert record is not None and record.version == ("1.0" if put_in else "3.0")
    assert any(".AppImage" in item.name for item in trash.iterdir()) is put_in
    row = installed_page(window).rows["demo-app"]
    qtbot.waitUntil(lambda: ("Updated itself to 3.0" in row.details_label.text()) is not put_in,
                    timeout=TIMEOUT)
