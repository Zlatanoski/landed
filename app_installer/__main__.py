"""Entry point: python3 -m app_installer [FILE]

The app's own launcher runs this file by its path instead (see selfinstall.py).
"""

from __future__ import annotations

import sys

if not __package__:    # run by path: make the package around this file importable
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Only light imports here: nothing else is loaded before the root check.
import argparse
import logging
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from app_installer import __version__
from app_installer.system import (
    CommandMissing, RunError, Runner, SubprocessRunner, ensure_not_root,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

    from app_installer.paths import Paths
    from app_installer.ui.main_window import MainWindow

_NO_PYSIDE = "Landed needs PySide6. Run: sudo dnf install python3-pyside6"
_DIALOG_TIMEOUT = 600    # these wait until the message is closed
_log = logging.getLogger("app_installer")


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         runner: Runner | None = None,
         run_loop: Callable[[QApplication, MainWindow], int] | None = None) -> int:
    """Returns the exit code. env, runner and run_loop are replaced by tests."""
    try:
        ensure_not_root()    # before any file is touched or Qt is started
    except SystemExit as refusal:
        print(refusal, file=sys.stderr)
        return 1
    try:
        args = _parse(argv)
    except SystemExit as stop:    # --help, or a usage error that was already printed
        return int(stop.code or 0)

    logging.basicConfig(format="landed: %(levelname)s: %(message)s")

    from app_installer.paths import Paths

    try:
        paths = Paths.from_env(os.environ if env is None else env)
    except ValueError as error:
        print(f"landed: {error}.", file=sys.stderr)
        return 1
    runner = runner or SubprocessRunner()

    if args.install_launcher or args.remove_launcher:
        return _own_launcher(paths, runner, install=args.install_launcher)
    return _run_window(paths, runner, args.file, run_loop or _event_loop)


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="landed", description="Install AppImages, app archives and RPM packages.")
    what = parser.add_mutually_exclusive_group()
    what.add_argument("file", nargs="?", metavar="FILE", help="a file to install")
    what.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    what.add_argument("--install-launcher", action="store_true",
                      help='add Landed to the menu and to "Open with"')
    what.add_argument("--remove-launcher", action="store_true",
                      help="remove what --install-launcher added")
    return parser.parse_args(argv)


def _own_launcher(paths: Paths, runner: Runner, *, install: bool) -> int:
    from app_installer import selfinstall

    action = selfinstall.install_launcher if install else selfinstall.remove_launcher
    try:
        lines = action(paths, runner)
    except selfinstall.SelfInstallError as error:
        print(f"landed: {_printable(error)}", file=sys.stderr)
        return 1
    for line in lines:
        print(_printable(line))
    return 0


def _printable(text: object) -> str:
    """Paths may hold bytes that are not UTF-8, which stdout would refuse."""
    return str(text).encode("utf-8", "backslashreplace").decode("utf-8")


def create_window(paths: Paths, runner: Runner) -> MainWindow:
    """The window with everything wired in. Needs a QApplication."""
    from app_installer.config import Config
    from app_installer.handlers.appimage import AppImageHandler
    from app_installer.handlers.archive import ArchiveHandler
    from app_installer.handlers.base import Context
    from app_installer.handlers.rpm import system_rpm_handler
    from app_installer.records import FileRecordStore
    from app_installer.ui.installed_page import InstalledPage
    from app_installer.ui.main_window import MainWindow

    rpm = system_rpm_handler()
    ctx = Context(paths=paths, config=Config.load(paths), runner=runner,
                  records=FileRecordStore(paths, runner, rpm.recover))
    window = MainWindow(ctx, [AppImageHandler(), ArchiveHandler(), rpm])
    window.set_installed_widget(InstalledPage(window))
    return window


def _run_window(paths: Paths, runner: Runner, file: str | None,
                run_loop: Callable[[QApplication, MainWindow], int]) -> int:
    # Until _event_loop takes over, Ctrl+C ends the process at once: a
    # KeyboardInterrupt inside PySide can crash or be swallowed. Nothing has
    # been written yet.
    previous_interrupt = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        try:
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError as error:
            if error.name != "PySide6":    # a damaged PySide6, say, must stay visible
                raise
            return _without_pyside(runner)

        from app_installer.selfinstall import OWN_ID

        # Not sys.argv: a file name that is not UTF-8 cannot be handed to Qt.
        app = QApplication.instance() or QApplication(["landed"])
        # KDE Wayland takes the window's icon and grouping from the launcher of this name.
        QGuiApplication.setDesktopFileName(OWN_ID)

        previous_hook = sys.excepthook
        sys.excepthook = _log_uncaught    # PySide reports exceptions in slots through this
        try:
            window = create_window(paths, runner)
            window.show()
            if file is not None:
                window.open_file(_absolute(file))
            return run_loop(app, window)
        finally:
            sys.excepthook = previous_hook
    finally:
        signal.signal(signal.SIGINT, previous_interrupt)


def _without_pyside(runner: Runner) -> int:
    """Say that PySide6 is missing, on the desktop too if there is no terminal."""
    print(_NO_PYSIDE, file=sys.stderr)
    if sys.stderr is not None and sys.stderr.isatty():
        return 1
    for argv in (["/usr/bin/kdialog", "--title", "Landed", "--error", _NO_PYSIDE],
                 ["/usr/bin/zenity", "--error", "--title=Landed", f"--text={_NO_PYSIDE}"],
                 ["/usr/bin/notify-send", "Landed", _NO_PYSIDE]):
        try:
            runner.run(argv, timeout=_DIALOG_TIMEOUT)
        except CommandMissing:
            continue
        except RunError:
            pass
        break
    return 1


def _absolute(file: str) -> Path:
    try:
        return Path(file).absolute()
    except OSError:    # the current folder is gone; the window will say it cannot read it
        return Path(file)


def _log_uncaught(kind: type[BaseException], error: BaseException, trace: object) -> None:
    _log.error("unexpected error", exc_info=(kind, error, trace))


def _event_loop(app: QApplication, window: MainWindow) -> int:
    from PySide6.QtCore import QTimer

    def interrupt(*_: object) -> None:
        # A second Ctrl+C ends the process at once.
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        dialog = app.activeModalWidget()
        if dialog is not None:
            dialog.close()    # answers a question with "no"
        window.close()        # cancels the running job, which rolls back

    previous = signal.signal(signal.SIGINT, interrupt)
    # Python only runs signal handlers when Qt hands control back to it.
    wake = QTimer(window)
    wake.timeout.connect(lambda: None)
    wake.start(200)
    try:
        return app.exec()
    finally:
        wake.stop()
        signal.signal(signal.SIGINT, previous)


if __name__ == "__main__":
    sys.exit(main())
