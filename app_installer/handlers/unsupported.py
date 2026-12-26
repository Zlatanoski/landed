"""What to say about a file that no handler takes.

The file is only read: never run, and no command is suggested for it.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from app_installer.detect import is_script

_READ_LIMIT = 512

_DEB = ("This package is made for Debian and Ubuntu. Look for an RPM, an AppImage or a .tar "
        "download for Linux on the same page.")
_FLATPAK = "This is a Flatpak. Open it in your software center (Discover or GNOME Software)."
_SNAP = "This is a Snap package. Look for an RPM, an AppImage or a Flatpak instead."
_SCRIPT = ("This is an installer script. This app never runs one, because it can change anything. "
           "Look for an RPM, an AppImage or a .tar download.")
_PROGRAM = "This is a single program without an installer. The app cannot add it to the menu."
_WINDOWS = "This file is made for Windows. Look for the Linux download."
_MACOS = "This file is made for macOS. Look for the Linux download."
_ARCHIVE = ("This archive type is not supported. Look for a .tar or .zip download, "
            "or unpack it yourself.")
_UNREADABLE = "This file cannot be read. Check its permissions."
_BROKEN = ("This is not a valid {} file. The download may have failed or stopped early. "
           "Download it again.")
_OTHER = "This file type is not supported."

_STARTS = (
    (b"!<arch>\ndebian", _DEB),
    (b"flatpak\x00\x01\x00\x89\xe5", _FLATPAK),
    (b"hsqs", _SNAP),                               # squashfs, which a snap is
    (b"\x7fELF", _PROGRAM),
    (b"MZ", _WINDOWS),
    (b"x\x01\x73\x0d\x62\x62\x60", _MACOS),         # the usual compressed disk image
    (b"7z\xbc\xaf\x27\x1c", _ARCHIVE),
    (b"Rar!\x1a\x07", _ARCHIVE),
)
_FLATPAK_REF = re.compile(rb"^\[Flatpak Ref\]\s*$", re.MULTILINE)
# An .msi has the container format of the old Office files.
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OFFICE = frozenset({".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot", ".msg", ".vsd"})
_EXTENSIONS = {
    ".deb": _DEB, ".flatpakref": _FLATPAK, ".flatpak": _FLATPAK, ".snap": _SNAP,
    ".run": _SCRIPT, ".sh": _SCRIPT, ".exe": _WINDOWS, ".msi": _WINDOWS, ".dmg": _MACOS,
    ".7z": _ARCHIVE, ".rar": _ARCHIVE,
}
# What the app does install: its content would have said so.
_SUPPORTED = re.compile(
    r"\.(appimage|rpm|zip|tar|tgz|txz|tbz2|tar\.gz|tar\.xz|tar\.bz2|tar\.zst)\Z", re.IGNORECASE)
_NAMES = {"appimage": "AppImage", "rpm": "RPM"}


def explain(path: Path) -> str:
    """One or two sentences for the Blocked page. Call it after every handler has said no."""
    start = _read_start(path)
    extension = path.suffix.lower()
    if is_script(start):
        return _SCRIPT
    for magic, text in _STARTS:
        if start.startswith(magic):
            return text
    if _FLATPAK_REF.search(start):
        return _FLATPAK
    if start.startswith(_OLE):
        return _OTHER if extension in _OFFICE else _WINDOWS
    try:
        regular = path.is_file()
    except (OSError, ValueError):
        regular = False
    if regular and not os.access(path, os.R_OK):
        return _UNREADABLE
    if regular and (match := _SUPPORTED.search(path.name)):
        kind = match[1].lower()
        return _BROKEN.format(_NAMES.get(kind, f".{kind}"))
    return _EXTENSIONS.get(extension, _OTHER)


def _read_start(path: Path) -> bytes:
    """The first bytes of a regular file; none if it cannot be read."""
    try:
        # O_NONBLOCK: if the path became a FIFO meanwhile, opening it must not hang.
        with open(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return b""
            return file.read(_READ_LIMIT)
    except (OSError, ValueError):
        return b""
