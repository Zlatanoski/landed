"""Read the name and icon out of a type 2 AppImage without running it.

The appended SquashFS image is listed with "unsquashfs -lln", symlinks are
resolved here against that listing, and single files are read with "-cat", so
nothing is ever written to disk or executed. The image is untrusted: every name,
size and link target in it is treated as hostile.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app_installer.desktop_entry import MAX_ENTRY_BYTES, ParsedEntry, parse_untrusted
from app_installer.detect import elf_info, sniff
from app_installer.handlers.base import Context
from app_installer.icon_render import OTHER_SUFFIXES, is_icon, usable_icon
from app_installer.model import Notice
from app_installer.system import RunError

UNSQUASHFS = "/usr/bin/unsquashfs"
BWRAP = "/usr/bin/bwrap"
MAX_ICON_BYTES = 5 * 2**20
LIST_TIMEOUT = 30
CAT_TIMEOUT = 15
MAX_LINK_HOPS = 8

_SQUASHFS_MAGIC = b"hsqs"
_BYTES_USED = slice(40, 48)       # in the superblock: how long the image is
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_SVG_STARTS = (b"<svg", b"<?xml")
_MAX_CONVERSIONS = 3      # each may take seconds
_STDERR_ALLOWANCE = 64 * 1024     # the output cap counts warnings too
_ICON_DIRS = tuple(f"usr/share/icons/hicolor/{size}/apps"
                   for size in ("scalable", "512x512", "256x256", "128x128"))

# One line of "unsquashfs -d '' -lln": mode, uid/gid, size (or "major,minor" for
# devices), date, time, and the path, which is empty for the root folder.
_LINE = re.compile(
    rb"([-dlcbps])[-rwxsStT]{9} +\d+/\d+ +(\d+|\d+, *\d+) "
    rb"+\d{4}-\d\d-\d\d \d\d:\d\d (.*)"
)


@dataclass
class AppImageMeta:
    entry: ParsedEntry
    icon_bytes: bytes | None
    icon_ext: Literal["png", "svg"] | None
    notices: list[Notice]
    launcher_name: str = ""        # the file name of the bundled desktop entry


@dataclass(frozen=True)
class _Item:
    kind: str          # "-" file, "d" folder, "l" symlink; other letters are special files
    size: int
    target: str = ""


@dataclass(frozen=True)
class _Image:
    ctx: Context
    path: str          # resolved and absolute, so it can never look like an option
    offset: int
    sandboxed: bool

    def command(self, *options: str) -> list[str]:
        argv = [UNSQUASHFS, "-o", str(self.offset), *options]
        if not self.sandboxed:
            return argv
        # The file is bound again after --tmpfs, which would hide one lying in /tmp.
        return [BWRAP, "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
                "--dev", "/dev", "--tmpfs", "/tmp",
                "--ro-bind", self.path, self.path, *argv]

    def listing(self) -> dict[str, _Item]:
        argv = self.command("-d", "", "-lln", self.path)
        try:
            result = self.ctx.runner.run(argv, timeout=LIST_TIMEOUT)
        except RunError:
            return {}
        # The exit code is not checked: unsquashfs can exit non-zero over a mere
        # warning. A partial listing is harmless, as every read is size checked.
        return _parse_listing(result.stdout)

    def read(self, items: dict[str, _Item], path: str, max_bytes: int) -> bytes | None:
        """The content of a file or of the file a link leads to, within max_bytes."""
        real = _resolve(items, path)
        if real is None:
            return None
        size = items[real].size
        if not 0 < size <= max_bytes:
            return None
        # -no-wildcards: "*", "?", "[" and "\" in a name must be taken literally.
        argv = self.command("-no-wildcards", "-cat", self.path, "/" + real)
        try:
            result = self.ctx.runner.run(argv, timeout=CAT_TIMEOUT,
                                         max_output=size + _STDERR_ALLOWANCE)
        except RunError:
            return None
        # Again not the exit code: exactly the listed number of bytes is what counts.
        return result.stdout if len(result.stdout) == size else None


def read_metadata(path: Path, ctx: Context) -> AppImageMeta | None:
    """The bundled desktop entry and icon, or None if the file cannot be read as
    a type 2 SquashFS AppImage with a desktop entry."""
    if sniff(path) != "appimage2":
        return None
    try:
        source = os.path.realpath(path, strict=True)
        offset = _image_offset(source)
    except OSError:
        return None
    if offset is None:
        return None

    image = _Image(ctx, source, offset, os.access(BWRAP, os.X_OK))
    items = image.listing()
    desktop_files = sorted(p for p in items if "/" not in p and p.endswith(".desktop"))
    if not desktop_files:
        return None
    data = image.read(items, desktop_files[0], MAX_ENTRY_BYTES)
    if data is None:
        return None
    entry = parse_untrusted(data)

    icon_bytes, icon_ext = _find_icon(image, items, entry.icon)
    notices = []
    if not image.sandboxed:
        notices.append(Notice(
            "unsandboxed-read",
            "bwrap is not installed, so the file was read without a sandbox."))
    return AppImageMeta(entry, icon_bytes, icon_ext, notices, desktop_files[0])


def _image_offset(path: str) -> int | None:
    """Where the SquashFS image starts: right after the ELF part."""
    info = elf_info(path)
    if info is None:
        return None
    with open(path, "rb") as file:
        # The header may claim any offset, so compare before seeking to it.
        if info.end_offset > os.fstat(file.fileno()).st_size - len(_SQUASHFS_MAGIC):
            return None
        file.seek(info.end_offset)
        if file.read(len(_SQUASHFS_MAGIC)) != _SQUASHFS_MAGIC:
            return None
    return info.end_offset


def image_state(path: Path) -> Literal["whole", "cut", "unknown", "none"]:
    """Whether the image after the ELF part of a type 2 AppImage is all there.

    "cut": the file ends before the image does. "unknown": a kind that cannot be read here.
    "none": what follows is no image, or the ELF header cannot be read. OSError if the file
    cannot be read.
    """
    info = elf_info(path)
    if info is None:
        return "none"
    with open(path, "rb") as file:
        size = os.fstat(file.fileno()).st_size
        if info.end_offset >= size:
            return "cut"
        file.seek(info.end_offset)
        start = file.read(_BYTES_USED.stop)
    if start.startswith(b"DWARFS"):
        return "unknown"
    if not start.startswith(_SQUASHFS_MAGIC):
        return "none"
    used = int.from_bytes(start[_BYTES_USED], "little")
    if len(start) < _BYTES_USED.stop or info.end_offset + used > size:
        return "cut"
    return "whole"


def _parse_listing(output: bytes) -> dict[str, _Item]:
    """Paths without the leading "/" mapped to what they are.

    Names and link targets are printed raw, so one containing a newline spills
    onto further lines, which may be made to look like entries of their own.
    Anything doubtful is left out: a truncated entry, a path listed twice, and a
    path whose folder is not listed. A forged entry that gets through can only
    make a read fail, because reads use the real image and check the size.
    """
    items: dict[str, _Item] = {}
    doubtful: set[str] = set()
    previous: str | None = None
    for line in output.removesuffix(b"\n").split(b"\n"):
        match = _LINE.fullmatch(line)
        if match is None:
            # The rest of the previous name, so that entry was cut short.
            if previous is not None:
                doubtful.add(previous)
            continue
        previous = None
        kind, size_text, name = match[1].decode(), match[2], match[3]
        size = 0 if b"," in size_text else int(size_text)
        target = b""
        if kind == "l":
            # The size of a link is the length of its target. That tells name and
            # target apart even when either contains " -> ".
            split = len(name) - size - 4
            if split < 0 or name[split:split + 4] != b" -> ":
                continue
            name, target = name[:split], name[split + 4:]
        if not name.startswith(b"/"):
            continue
        # fsdecode keeps non-UTF-8 bytes intact for the way back into argv.
        path = os.fsdecode(name[1:])
        previous = path
        parent = path.rpartition("/")[0]
        if (path in items
                or any(part in ("", ".", "..") for part in path.split("/"))
                or (parent and (parent not in items or items[parent].kind != "d"))):
            doubtful.add(path)
            continue
        items[path] = _Item(kind, size, os.fsdecode(target))
    for path in doubtful:
        items.pop(path, None)
    return items


def _resolve(items: dict[str, _Item], path: str) -> str | None:
    """The regular file that path leads to inside the image, or None.

    Only relative link targets are followed, at most MAX_LINK_HOPS of them.
    """
    done: list[str] = []
    todo = path.split("/")
    hops = 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not done:
                return None
            done.pop()
            continue
        done.append(part)
        item = items.get("/".join(done))
        if item is None:
            return None
        if item.kind == "l":
            hops += 1
            if hops > MAX_LINK_HOPS or item.target.startswith("/"):
                return None
            done.pop()
            todo = item.target.split("/") + todo
        elif todo and item.kind != "d":
            return None
    real = "/".join(done)
    return real if real in items and items[real].kind == "-" else None


def _icon_paths(name: str, suffixes: tuple[str, ...]) -> list[str]:
    """Where an icon of this name may be, best first."""
    return [f"{folder}{name}{suffix}" for folder in ("", *(f"{d}/" for d in _ICON_DIRS))
            for suffix in suffixes if name]


def _find_icon(
    image: _Image, items: dict[str, _Item], icon: str | None,
) -> tuple[bytes | None, Literal["png", "svg"] | None]:
    """The first PNG or SVG; without one, the largest of a few that can be converted.

    A missing, oversized or wrong one is passed over.
    """
    # Icon= may be a path or carry an extension; only the bare name is used.
    file_name = os.path.basename(icon or "")
    name = re.sub(r"\.(png|svg|xpm)$", "", file_name, flags=re.IGNORECASE)
    seen: set[str] = set()
    others: list[bytes] = []

    def load(path: str) -> bytes | None:
        real = _resolve(items, path)
        if real is None or real in seen:    # many links may lead to one file
            return None
        seen.add(real)
        data = image.read(items, path, MAX_ICON_BYTES)
        if data is not None and len(others) < _MAX_CONVERSIONS and is_icon(data):
            others.append(data)
        return data

    for path in [".DirIcon", *_icon_paths(name, (".svg", ".png"))]:
        data = load(path)
        if data is None:
            continue
        if data.startswith(_PNG_MAGIC):
            return data, "png"
        if data.startswith(_SVG_STARTS):
            return data, "svg"

    stem, suffix = os.path.splitext(file_name)
    names = [stem, file_name] if suffix.lower() in OTHER_SUFFIXES else [name]
    for path in (path for name in names
                 for path in _icon_paths(name, (".svg", ".png", *OTHER_SUFFIXES))):
        if len(others) >= _MAX_CONVERSIONS:
            break
        load(path)

    best: tuple[bytes, Literal["png", "svg"]] | None = None
    for data in others:
        found = usable_icon(data, image.ctx.runner)
        if found is not None and found[1] == "svg":
            return found
        if found is not None and (best is None or _png_width(found[0]) > _png_width(best[0])):
            best = found
    return best or (None, None)


def _png_width(data: bytes) -> int:
    return int.from_bytes(data[16:20], "big")
