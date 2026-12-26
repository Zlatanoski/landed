"""The app's own launcher, so that Dolphin offers it under "Open with".

It only lists the file types it can open. It never makes itself the default
handler: mimeapps.list is not touched.
"""

from __future__ import annotations

import os
import stat
import tempfile
import unicodedata
from pathlib import Path

from app_installer.desktop_entry import render
from app_installer.model import DesktopEntry
from app_installer.paths import Paths
from app_installer.system import Runner, ensure_not_root, refresh_menu

# make_app_id() only produces [a-z0-9-], so the dot keeps installed apps off this name.
OWN_ID = "io.github.zlatanoski.landed"
_OLD_ID = "local.app-installer"    # before the app was called Landed
# The system interpreter has the system PySide6; a virtual environment in the
# project folder is a development tool that may be deleted or rebuilt.
INTERPRETER = Path("/usr/bin/python3")
MARKER = "X-AppInstaller-Self=true"
MIME_TYPES = (
    "application/vnd.appimage",
    "application/x-iso9660-appimage",
    "application/x-tar",
    "application/x-compressed-tar",
    "application/x-xz-compressed-tar",
    "application/x-bzip-compressed-tar",
    "application/x-bzip2-compressed-tar",
    "application/x-zstd-compressed-tar",
    "application/zip",
    "application/x-rpm",
)
_PACKAGE = Path(__file__).resolve().parent
# Where the RPM package puts the app's launcher and code (see packaging/).
SYSTEM_LAUNCHER = Path("/usr/share/applications") / f"{OWN_ID}.desktop"
_MAX_BYTES = 64 * 1024


class SelfInstallError(Exception):
    """The message is shown to the user."""


def launcher_path(paths: Paths) -> Path:
    return paths.launchers / f"{OWN_ID}.desktop"


def launcher_text(package: Path = _PACKAGE) -> str:
    """The launcher that runs the app found in the folder package."""
    script = str(package / "__main__.py")
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in script):
        raise SelfInstallError(
            f"The app's folder name has characters a launcher cannot hold: {script!r}")
    entry = DesktopEntry(
        app_id=OWN_ID, name="Landed",
        comment="Install AppImages, app archives and RPM packages",
        program=INTERPRETER,
        # The script is run by its path, so the launcher works from any folder
        # without changing it, and a relative file argument keeps its meaning.
        # -I: nothing in that folder (Downloads, say) can be imported.
        args=["-I", script.replace("%", "%%"), "%f"],
        icon=Path("system-software-install"),      # a theme icon name, not a file
        categories=["Utility"], mime_types=list(MIME_TYPES),
    )
    return render(entry) + MARKER + "\n"


def install_launcher(paths: Paths, runner: Runner) -> list[str]:
    """Write or update the launcher; returns what was done, to be printed."""
    ensure_not_root()
    if SYSTEM_LAUNCHER.exists():    # one in the home folder would hide it, and outlive an update
        if done := _remove_old(paths):
            return [*done, *refresh_menu(paths.launchers, runner)]
        raise SelfInstallError(
            "Landed is already in the menu, because its RPM package is installed.")
    target = launcher_path(paths)
    text = launcher_text().encode("utf-8")
    try:
        exists = _check_ours(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(target, text, replace=exists)
    except OSError as error:
        raise SelfInstallError(f"Could not write {target}: {error}") from error
    done = f"{'Updated' if exists else 'Created'} {target}"
    return [done, *_remove_old(paths), *refresh_menu(paths.launchers, runner)]


def remove_launcher(paths: Paths, runner: Runner) -> list[str]:
    ensure_not_root()
    target = launcher_path(paths)
    try:
        done = []
        if _check_ours(target):
            target.unlink()
            done.append(f"Removed {target}")
    except OSError as error:
        raise SelfInstallError(f"Could not remove {target}: {error}") from error
    done += _remove_old(paths)
    if not done:
        return [f"Nothing to remove: {target} does not exist."]
    return [*done, *refresh_menu(paths.launchers, runner)]


def _remove_old(paths: Paths) -> list[str]:
    """Remove the launcher with the old name, if this app wrote it; never fails."""
    old = paths.launchers / f"{_OLD_ID}.desktop"
    try:
        if _check_ours(old):
            old.unlink()
            return [f"Removed {old}"]
    except SelfInstallError:    # someone else's file
        pass
    except OSError as error:
        return [f"Could not remove {old}: {error}"]
    return []


def _check_ours(target: Path) -> bool:
    """False if nothing is there; SelfInstallError if it is not our launcher."""
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_BYTES:
        if MARKER.encode() in target.read_bytes().split(b"\n"):
            return True
    raise SelfInstallError(
        f"{target} exists and was not written by Landed, so it is left alone.")


def _write_atomic(target: Path, data: bytes, *, replace: bool) -> None:
    handle, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp = Path(name)
    try:
        with os.fdopen(handle, "wb") as file:
            os.fchmod(file.fileno(), 0o644)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if replace:
            os.replace(temp, target)
        else:
            os.link(temp, target)      # fails if something appeared meanwhile
    finally:
        temp.unlink(missing_ok=True)
