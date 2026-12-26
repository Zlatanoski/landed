"""The entry point and the app's own launcher."""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import builders as b
import pytest
from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QMessageBox

import app_installer.__main__ as entry
from app_installer import selfinstall
from app_installer.handlers import appimage
from app_installer.handlers.common import make_app_id
from app_installer.paths import Paths
from app_installer.system import CommandMissing, RunError, RunResult, SubprocessRunner
from app_installer.ui.main_window import MainWindow

PROJECT = Path(__file__).resolve().parent.parent
TIMEOUT = 30_000
DESKTOP = """[Desktop Entry]
Type=Application
Name=Demo App
Exec=AppRun %U
Icon=demo
Categories=Utility;
"""


class MixedRunner:
    REAL = {"unsquashfs", "bwrap", "desktop-file-validate"}

    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.real = SubprocessRunner()

    def run(self, argv, **kwargs):
        target = self.real if os.path.basename(argv[0]) in self.REAL else self.fake
        return target.run(argv, **kwargs)


@pytest.fixture(autouse=True)
def no_system_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when the package is installed on the computer that runs the tests."""
    monkeypatch.setattr(selfinstall, "SYSTEM_LAUNCHER", tmp_path / "no-package.desktop")


@pytest.fixture(autouse=True)
def not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(appimage, "running_from", lambda path: False)


@pytest.fixture
def run(qtbot, fake_runner: Any):
    """main() with the event loop replaced by a function that looks at the window."""
    windows: list[MainWindow] = []
    desktop_name = QGuiApplication.desktopFileName()

    def call(argv: list[str], look: Callable[[MainWindow], None] = lambda w: None) -> int:
        def loop(app: QApplication, window: MainWindow) -> int:
            windows.append(window)
            look(window)
            return 0

        return entry.main(argv, runner=MixedRunner(fake_runner), run_loop=loop)

    yield call
    for window in windows:
        window.close()
        window.deleteLater()
    QGuiApplication.setDesktopFileName(desktop_name)


def reaches_confirm(qtbot, source: Path, seen: list[Path]) -> Callable[[MainWindow], None]:
    def look(window: MainWindow) -> None:
        assert window.isVisible()
        qtbot.waitUntil(lambda: window.stack.currentWidget() is window.confirm_page,
                        timeout=TIMEOUT)
        assert window.confirm_page.plan is not None
        assert window.confirm_page.plan.source == source.resolve()
        seen.append(source)

    return look


def appimage_file(folder: Path, name: str) -> Path:
    folder.mkdir(exist_ok=True)
    return b.make_appimage(folder, DESKTOP, b.PNG_BYTES, name=name)


def snapshot(home: Path) -> list[str]:
    return sorted(str(p.relative_to(home)) for p in home.rglob("*"))


# Starting the window

@pytest.mark.parametrize("argument, name", [
    ("path", "Demo App.AppImage"),
    ("relative", "Demo App.AppImage"),
    ("dash", "-rf.AppImage"),
])
def test_a_file_argument_reaches_confirm(qtbot, run, isolated_home: Path, argument: str,
                                         name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = isolated_home / "My Downloads"
    source = appimage_file(folder, "x.AppImage").rename(folder / name)
    monkeypatch.chdir(folder)
    argv = {"path": [str(source)], "relative": [name], "dash": ["--", name]}[argument]
    seen: list[Path] = []

    assert run(argv, reaches_confirm(qtbot, source, seen)) == 0

    assert seen == [source]
    assert QGuiApplication.desktopFileName() == selfinstall.OWN_ID


def test_a_file_name_that_is_not_utf8_installs(qtbot, run, isolated_home: Path,
                                               paths: Paths) -> None:
    folder = isolated_home / "Downloads"
    built = appimage_file(folder, "x.AppImage")
    source = built.rename(folder / os.fsdecode(b"Demo \xff\xfe.AppImage"))

    def look(window: MainWindow) -> None:
        reaches_confirm(qtbot, source, [])(window)
        window.confirm_page.action_button.click()
        qtbot.waitUntil(lambda: window.stack.currentWidget() is window.result_page,
                        timeout=TIMEOUT)
        assert window.result_page.title_label.text() == "Installed Demo App"

    assert run([str(source)], look) == 0
    assert (paths.applications / "demo-app.AppImage").read_bytes() == source.read_bytes()


def test_no_argument_shows_home_with_the_installed_list(run) -> None:
    def look(window: MainWindow) -> None:
        assert window.isVisible()
        assert window.stack.currentWidget() is window.home_page
        assert window.notice_label.text() == ""
        assert window.home_page.installed_widget.empty_label.isVisible()
        assert [handler.kind for handler in window.handlers] == [
            "appimage", "archive", "rpm"]
        assert window.ctx.records.runner is window.ctx.runner    # Clean up can trash

    assert run([], look) == 0


@pytest.mark.parametrize("what", ["missing", "folder", "fifo", "empty"])
def test_a_bad_file_argument_shows_the_window_with_a_notice(run, isolated_home: Path,
                                                            what: str) -> None:
    target = isolated_home / what
    if what == "folder":
        target.mkdir()
    elif what == "fifo":
        os.mkfifo(target)
    looked: list[str] = []

    def look(window: MainWindow) -> None:
        assert window.isVisible()
        assert window.stack.currentWidget() is window.home_page
        looked.append(window.notice_label.text())

    assert run(["" if what == "empty" else str(target)], look) == 0
    assert looked == ["That is not a regular file that can be read."]


@pytest.mark.parametrize("argv", [
    ["a", "b"],
    ["--install-launcher", "a"],
    ["--install-launcher", "--remove-launcher"],
    ["--nonsense"],
])
def test_usage_errors(run, argv: list[str], isolated_home: Path,
                      capsys: pytest.CaptureFixture[str]) -> None:
    opened: list[MainWindow] = []
    assert run(argv, opened.append) == 2
    assert "usage:" in capsys.readouterr().err
    assert opened == [] and snapshot(isolated_home) == []


def test_a_broken_config_does_not_prevent_starting(run, paths: Paths) -> None:
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_bytes(b"{ not json \xff")
    looked: list[bool] = []
    assert run([], lambda window: looked.append(window.ctx.config.desktop_copy_default)) == 0
    assert looked == [True]


def test_an_unusable_home_is_explained(capsys: pytest.CaptureFixture[str]) -> None:
    assert entry.main([], env={"HOME": "relative"}) == 1
    assert "HOME is not set to a usable absolute path" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["--install-launcher"], ["--remove-launcher"]])
def test_root_is_refused(argv: list[str], isolated_home: Path, fake_runner: Any,
                         monkeypatch: pytest.MonkeyPatch,
                         capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert entry.main(argv, runner=fake_runner) == 1
    assert "must not be run as root" in capsys.readouterr().err
    assert snapshot(isolated_home) == [] and fake_runner.calls == []


def test_root_is_refused_before_qt_is_loaded(isolated_home: Path) -> None:
    code = ("import os, sys\n"
            "os.geteuid = lambda: 0\n"
            "from app_installer.__main__ import main\n"
            "status = main([])\n"
            "loaded = [m for m in ('PySide6', 'app_installer.paths') if m in sys.modules]\n"
            "print(status, loaded)\n")
    done = subprocess.run([sys.executable, "-B", "-c", code], cwd=PROJECT,
                          capture_output=True, text=True, timeout=30)
    assert done.stdout == "1 []\n", done.stderr
    assert "must not be run as root" in done.stderr


# PySide6 is missing

def _hide(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    class Finder:
        def find_spec(self, name, path=None, target=None):
            if name == missing:
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)
            return None

    for name in [n for n in sys.modules if n == missing or n.startswith(missing + ".")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Finder(), *sys.meta_path])


@pytest.mark.parametrize("missing, used", [
    (0, "kdialog"), (1, "zenity"), (2, "notify-send"), (3, None)])
def test_a_missing_pyside_is_explained(monkeypatch: pytest.MonkeyPatch, fake_runner: Any,
                                       isolated_home: Path, missing: int, used: str | None,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    _hide(monkeypatch, "PySide6")
    tools = ["kdialog", "zenity", "notify-send"]
    for tool in tools[:missing]:
        fake_runner.script(tool, CommandMissing("none"))
    for tool in tools[missing:]:
        fake_runner.script(tool, RunResult(1, b"", b""))    # closed in some other way

    assert entry.main([], runner=fake_runner) == 1

    text = "Landed needs PySide6. Run: sudo dnf install python3-pyside6"
    assert capsys.readouterr().err.strip() == text
    assert [os.path.basename(c.argv[0]) for c in fake_runner.calls] == tools[:missing + 1]
    assert all(c.argv[0].startswith("/usr/bin/") for c in fake_runner.calls)
    if used:
        assert text in fake_runner.calls[-1].argv[-1]


def test_a_missing_pyside_in_a_terminal(monkeypatch: pytest.MonkeyPatch, fake_runner: Any,
                                        isolated_home: Path,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    _hide(monkeypatch, "PySide6")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert entry.main([], runner=fake_runner) == 1
    assert "python3-pyside6" in capsys.readouterr().err and fake_runner.calls == []


def test_any_other_import_error_stays_visible(monkeypatch: pytest.MonkeyPatch,
                                              fake_runner: Any, isolated_home: Path,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    _hide(monkeypatch, "PySide6.QtWidgets")
    with pytest.raises(ModuleNotFoundError, match="QtWidgets"):
        entry.main([], runner=fake_runner)
    assert "python3-pyside6" not in capsys.readouterr().err and fake_runner.calls == []


def test_an_exception_in_a_slot_is_logged(run, caplog: pytest.LogCaptureFixture) -> None:
    hook = sys.excepthook

    def fail() -> None:
        raise RuntimeError("boom in a slot")

    def look(window: MainWindow) -> None:
        QTimer.singleShot(0, fail)
        QApplication.processEvents()

    with caplog.at_level(logging.ERROR):
        assert run([], look) == 0

    [logged] = [r for r in caplog.records if r.name == "app_installer"]
    assert logged.exc_info is not None and str(logged.exc_info[1]) == "boom in a slot"
    assert sys.excepthook is hook


@pytest.mark.parametrize("question_open", [False, True])
def test_ctrl_c_closes_the_window_and_ends_the_loop(qtbot, fake_runner: Any, paths: Paths,
                                                    question_open: bool) -> None:
    app = QApplication.instance()
    window = entry.create_window(paths, fake_runner)
    qtbot.addWidget(window)
    window.show()
    handler = signal.getsignal(signal.SIGINT)
    gave_up: list[bool] = []
    limit = QTimer(window)
    limit.setSingleShot(True)
    limit.timeout.connect(lambda: (gave_up.append(True), app.exit(3)))
    limit.start(5000)
    answers: list[int] = []
    if question_open:
        box = QMessageBox(QMessageBox.Icon.Warning, "Uninstall", "Sure?",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                          window)
        QTimer.singleShot(0, lambda: answers.append(box.exec()))
    QTimer.singleShot(50, lambda: os.kill(os.getpid(), signal.SIGINT))

    assert entry._event_loop(app, window) == 0
    limit.stop()    # it would end the event loop of a later test

    assert answers == ([QMessageBox.StandardButton.Cancel] if question_open else [])
    assert not gave_up and not window.isVisible()
    assert signal.getsignal(signal.SIGINT) == handler


# The app's own launcher

def exec_argv(text: str, file: str) -> list[str]:
    """Read the Exec line as the Desktop Entry spec says, with %f replaced by file."""
    [line] = [l for l in text.splitlines() if l.startswith("Exec=")]
    escapes = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
    value = re.sub(r"\\(.)", lambda m: escapes[m[1]], line.removeprefix("Exec="))
    argv = []
    for quoted, plain in re.findall(r'"((?:\\.|[^"\\])*)"|([^ "]+)', value):
        word = plain or re.sub(r"\\(.)", r"\1", quoted)
        argv.append(file if word == "%f" else word.replace("%%", "%"))
    return argv


def validate(path: Path) -> None:
    tool = shutil.which("desktop-file-validate")
    if tool is None:
        pytest.skip("desktop-file-validate is not installed")
    done = subprocess.run([tool, str(path)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and done.stdout == "", done.stdout + done.stderr


def test_install_launcher(run, paths: Paths, fake_runner: Any,
                          capsys: pytest.CaptureFixture[str]) -> None:
    opened: list[MainWindow] = []
    assert run(["--install-launcher"], opened.append) == 0

    target = paths.launchers / "io.github.zlatanoski.landed.desktop"
    text = target.read_text()
    lines = text.splitlines()
    assert opened == []
    assert "X-AppInstaller-Self=true" in lines
    assert "Name=Landed" in lines
    assert target.stat().st_mode & 0o777 == 0o644
    assert exec_argv(text, "/x/a b") == [
        "/usr/bin/python3", "-I", str(PROJECT / "app_installer" / "__main__.py"), "/x/a b"]
    validate(target)
    [mimes] = [l for l in lines if l.startswith("MimeType=")]
    listed = mimes.removeprefix("MimeType=").rstrip(";").split(";")
    assert listed == list(selfinstall.MIME_TYPES)
    assert [mime for mime in listed if "rpm" in mime] == ["application/x-rpm"]
    assert fake_runner.argvs() == [
        ["/usr/bin/update-desktop-database", str(paths.launchers)], ["/usr/bin/kbuildsycoca6"]]
    assert str(target) in capsys.readouterr().out
    assert not list(paths.home.rglob("mimeapps.list"))

    assert run(["--install-launcher"]) == 0    # again, over itself
    assert target.read_text() == text
    assert [p.name for p in paths.launchers.iterdir()] == [target.name]


@pytest.mark.parametrize("action", ["--install-launcher", "--remove-launcher"])
@pytest.mark.parametrize("ours", [True, False])
def test_the_launcher_with_the_old_name_goes(run, paths: Paths, fake_runner: Any, action: str,
                                             ours: bool) -> None:
    old = paths.launchers / "local.app-installer.desktop"
    old.parent.mkdir(parents=True)
    old.write_text("[Desktop Entry]\n" + ("X-AppInstaller-Self=true\n" if ours else ""))
    assert run([action]) == 0
    assert old.exists() is not ours
    assert selfinstall.launcher_path(paths).exists() is (action == "--install-launcher")
    refreshed = ours or action == "--install-launcher"
    assert [c.name for c in fake_runner.calls] == (
        ["update-desktop-database", "kbuildsycoca6"] if refreshed else [])


def test_the_rpm_package_leaves_no_launcher_with_the_old_name(
        run, paths: Paths, tmp_path: Path, monkeypatch, fake_runner: Any) -> None:
    system = tmp_path / "system.desktop"
    system.touch()
    monkeypatch.setattr(selfinstall, "SYSTEM_LAUNCHER", system)
    old = paths.launchers / "local.app-installer.desktop"
    old.parent.mkdir(parents=True)
    old.write_text("[Desktop Entry]\nX-AppInstaller-Self=true\n")
    assert run(["--install-launcher"]) == 0
    assert list(paths.launchers.iterdir()) == []
    assert run(["--install-launcher"]) == 1


def test_what_is_on_disk_keeps_the_old_name(paths: Paths) -> None:
    """Changing one of these would lose the apps that people have installed."""
    from app_installer import safety
    from app_installer.handlers import rpm_backend
    assert paths.records == paths.home / ".local/share/app-installer/records"
    assert paths.icons == paths.home / ".local/share/icons/app-installer"
    assert paths.config_file == paths.home / ".config/app-installer/config.json"
    assert safety.MARKER_NAME == ".app-installer.json"
    assert rpm_backend._PROOF.fullmatch("app-installer-owned-" + "0" * 32)


def test_no_own_launcher_beside_the_rpm_package(run, paths: Paths, tmp_path: Path, monkeypatch,
                                                fake_runner: Any,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["--install-launcher"]) == 0    # from before the package was installed
    fake_runner.calls.clear()
    system = tmp_path / "system.desktop"
    system.write_text("[Desktop Entry]\n")
    monkeypatch.setattr(selfinstall, "SYSTEM_LAUNCHER", system)
    assert run(["--install-launcher"]) == 1
    assert "RPM package is installed" in capsys.readouterr().err and fake_runner.calls == []
    assert run(["--remove-launcher"]) == 0     # the way to stop it hiding the package's
    assert not selfinstall.launcher_path(paths).exists()


def test_the_packaged_launcher_matches_the_own_one() -> None:
    packaged = PROJECT / "packaging" / f"{selfinstall.OWN_ID}.desktop"
    validate(packaged)
    changed = ("Exec=", "TryExec=", "Icon=", selfinstall.MARKER)
    def rest(text: str) -> list[str]:
        return [line for line in text.splitlines() if line and not line.startswith(changed)]
    text = packaged.read_text()
    assert rest(text) == rest(selfinstall.launcher_text())
    assert exec_argv(text, "/x/a b") == ["/usr/bin/landed", "/x/a b"]
    assert "Icon=io.github.zlatanoski.landed\n" in text


def test_one_version_everywhere(run, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["--version"]) == 0
    version = capsys.readouterr().out.split()[-1]
    assert f'version = "{version}"\n' in (PROJECT / "pyproject.toml").read_text()
    spec = (PROJECT / "packaging" / "landed.spec").read_text()
    assert re.search(r"^Version: *(.+)$", spec, re.M)[1] == version


def test_mime_types_exist_on_this_system() -> None:
    database = Path("/usr/share/mime")
    if not (database / "types").is_file():
        pytest.skip("no shared MIME database")
    known = set((database / "types").read_text().split())
    known |= {line.split()[0] for line in (database / "aliases").read_text().splitlines()}
    assert set(selfinstall.MIME_TYPES) <= known


def test_no_installed_app_can_take_the_own_id() -> None:
    assert make_app_id(selfinstall.OWN_ID) != selfinstall.OWN_ID
    assert "." in selfinstall.OWN_ID


def test_remove_launcher(run, paths: Paths, fake_runner: Any,
                         capsys: pytest.CaptureFixture[str]) -> None:
    other = paths.launchers / "other.desktop"
    other.parent.mkdir(parents=True)
    other.write_text("[Desktop Entry]\n")
    assert run(["--install-launcher"]) == 0
    fake_runner.calls.clear()

    assert run(["--remove-launcher"]) == 0
    assert [p.name for p in paths.launchers.iterdir()] == ["other.desktop"]
    assert [c.name for c in fake_runner.calls] == ["update-desktop-database", "kbuildsycoca6"]

    fake_runner.calls.clear()
    assert run(["--remove-launcher"]) == 0
    assert "Nothing to remove" in capsys.readouterr().out
    assert fake_runner.calls == []


@pytest.mark.parametrize("kind", ["file", "symlink", "symlink-to-ours", "folder"])
@pytest.mark.parametrize("action", ["--install-launcher", "--remove-launcher"])
def test_a_foreign_item_is_left_alone(run, paths: Paths, fake_runner: Any, kind: str,
                                      action: str,
                                      capsys: pytest.CaptureFixture[str]) -> None:
    target = selfinstall.launcher_path(paths)
    target.parent.mkdir(parents=True)
    elsewhere = paths.home / "elsewhere.desktop"
    content = "[Desktop Entry]\nName=Mine\n"
    if kind == "symlink-to-ours":
        content += "X-AppInstaller-Self=true\n"
    elsewhere.write_text(content)
    if kind == "file":
        target.write_text(content)
    elif kind == "folder":
        target.mkdir()
    else:
        target.symlink_to(elsewhere)
    before = snapshot(paths.home)

    assert run([action]) == 1

    assert "was not written by Landed" in capsys.readouterr().err
    assert snapshot(paths.home) == before
    assert elsewhere.read_text() == content
    assert target.is_symlink() == kind.startswith("symlink")
    assert fake_runner.calls == []


def test_a_failed_refresh_is_reported_but_not_fatal(run, paths: Paths, fake_runner: Any,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    fake_runner.script("update-desktop-database", RunError("cannot run it"))
    fake_runner.script("kbuildsycoca6", RunResult(1, b"", b""))
    assert run(["--install-launcher"]) == 0
    out = capsys.readouterr().out
    assert "cannot run it" in out and "exit code 1" in out
    assert selfinstall.launcher_path(paths).is_file()


@pytest.mark.parametrize("folder", [
    "plain", "with space", "q\"uo'te", "50% done %f", "$HOME `id` \\ ; & #",
])
def test_the_exec_line_runs_from_any_folder(tmp_path: Path, folder: str) -> None:
    project = tmp_path / folder
    shutil.copytree(PROJECT / "app_installer", project / "app_installer",
                    ignore=shutil.ignore_patterns("__pycache__"))
    text = selfinstall.launcher_text(project / "app_installer")
    launcher = tmp_path / "own.desktop"
    launcher.write_text(text)
    validate(launcher)
    # Where Dolphin might start it from, with a module that must not be picked up.
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    for name in ("argparse.py", "logging.py"):
        (downloads / name).write_text("raise SystemExit('planted module was imported')\n")

    argv = exec_argv(text, "--help")
    assert argv[2] == str(project / "app_installer" / "__main__.py")
    done = subprocess.run(argv, cwd=downloads, capture_output=True, text=True, timeout=30)

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("usage: landed")


def test_a_project_path_with_control_characters_is_refused(tmp_path: Path) -> None:
    with pytest.raises(selfinstall.SelfInstallError):
        selfinstall.launcher_text(tmp_path / "bad\nname")


@pytest.mark.parametrize("action", [selfinstall.install_launcher, selfinstall.remove_launcher])
def test_selfinstall_refuses_root_itself(action, paths: Paths, fake_runner: Any,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(SystemExit):
        action(paths, fake_runner)
    assert snapshot(paths.home) == []


def test_ctrl_c_during_startup_ends_the_process_at_once(
        run, monkeypatch: pytest.MonkeyPatch) -> None:
    before = signal.getsignal(signal.SIGINT)
    during: list[Any] = []
    create = entry.create_window

    def creating(*args: Any) -> MainWindow:
        during.append(signal.getsignal(signal.SIGINT))
        return create(*args)

    monkeypatch.setattr(entry, "create_window", creating)

    assert run([]) == 0
    assert during == [signal.SIG_DFL]
    assert signal.getsignal(signal.SIGINT) is before
