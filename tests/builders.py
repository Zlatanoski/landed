"""Build test inputs: fake AppImages, tar and zip archives, icons.

Every builder writes only below the folder it is given and returns the path of
what it built. Nothing built here is ever executed, and no built AppImage is made
executable.
"""

from __future__ import annotations

import io
import json
import os
import stat
import struct
import subprocess
import tarfile
import tempfile
import zipfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

MKSQUASHFS = "/usr/bin/mksquashfs"


# Icons

def make_png(size: int = 1) -> bytes:
    """A square, single-colour RGB PNG that really decodes."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8 bit RGB
    rows = (b"\x00" + b"\x20\x60\xc0" * size) * size             # filter byte 0 per row
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


PNG_BYTES = make_png()
SVG_BYTES = (b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
             b'<rect width="16" height="16" fill="#2060c0"/></svg>\n')


# ELF

MACHINES = {"x86_64": 62, "aarch64": 183, "other": 40}  # e_machine; "other" is 32-bit ARM's
ELF_SIZE = 64


def elf_header(machine: str = "x86_64", *, ident_extra: bytes = b"") -> bytes:
    """A 64-byte ELF64 header and nothing else.

    ident_extra goes at offset 8, where AppImages keep their magic. The section
    table is empty and starts at byte 64, so e_shoff + e_shentsize * e_shnum is 64.
    """
    ident = b"\x7fELF\x02\x01\x01\x00" + ident_extra.ljust(8, b"\x00")
    return ident + struct.pack(
        "<HHIQQQIHHHHHH",
        2, MACHINES[machine], 1,  # e_type, e_machine, e_version
        0, 0, ELF_SIZE,           # e_entry, e_phoff, e_shoff
        0, ELF_SIZE, 56, 0,       # e_flags, e_ehsize, e_phentsize, e_phnum
        64, 0, 0,                 # e_shentsize, e_shnum, e_shstrndx
    )


# Layouts

@dataclass(frozen=True)
class Entry:
    path: str                     # relative, with "/" separators
    kind: Literal["file", "dir", "symlink", "hardlink"] = "file"
    data: bytes = b""
    mode: int = 0o644
    target: str = ""              # symlink: as stored; hardlink: path inside the archive


Layout = list[Entry]


def file(path: str, data: bytes = b"", mode: int = 0o644) -> Entry:
    return Entry(path, "file", data, mode)


def directory(path: str, mode: int = 0o755) -> Entry:
    return Entry(path, "dir", mode=mode)


def symlink(path: str, target: str) -> Entry:
    return Entry(path, "symlink", mode=0o777, target=target)


def hardlink(path: str, target: str) -> Entry:
    return Entry(path, "hardlink", target=target)


def elf_file(path: str, machine: str = "x86_64", mode: int = 0o755) -> Entry:
    return file(path, elf_header(machine), mode)


def script_file(path: str, mode: int = 0o755) -> Entry:
    return file(path, b"#!/bin/sh\nexit 0\n", mode)


def with_parents(layout: Sequence[Entry]) -> Layout:
    """The layout with a directory entry added before anything that needs one."""
    listed = {e.path for e in layout}
    result: Layout = []
    for entry in layout:
        for parent in reversed(PurePosixPath(entry.path).parents[:-1]):
            if parent.as_posix() not in listed:
                listed.add(parent.as_posix())
                result.append(directory(parent.as_posix()))
        result.append(entry)
    return result


def _prepare(layout: Sequence[Entry], dir_entries: bool) -> Layout:
    if dir_entries:
        return with_parents(layout)
    return [e for e in layout if e.kind != "dir"]


# Ready layouts, mirroring the real downloads.

_IDEA = "idea-IU-262.1234.56"
_PRODUCT_INFO = {
    "name": "IntelliJ IDEA",
    "version": "2026.2.2",
    "buildNumber": "262.1234.56",
    "productCode": "IU",
    "svgIconPath": "bin/idea.svg",
    "launch": [{"os": "Linux", "arch": "amd64", "launcherPath": "bin/idea",
                "startupWmClass": "jetbrains-idea"}],
}

JETBRAINS: Layout = [
    file(f"{_IDEA}/product-info.json", json.dumps(_PRODUCT_INFO, indent=2).encode()),
    elf_file(f"{_IDEA}/bin/idea"),
    script_file(f"{_IDEA}/bin/idea.sh"),
    file(f"{_IDEA}/bin/idea.svg", SVG_BYTES),
    file(f"{_IDEA}/bin/idea.png", PNG_BYTES),
    elf_file(f"{_IDEA}/bin/fsnotifier"),
    elf_file(f"{_IDEA}/bin/restarter"),
    elf_file(f"{_IDEA}/jbr/bin/java"),
    file(f"{_IDEA}/lib/app.jar", b"PK\x05\x06" + bytes(18)),
]

BLENDER_DESKTOP = """[Desktop Entry]
Name=Blender
GenericName=3D modeler
Comment=3D modeling, animation, rendering and post-production
Exec=blender %f
Icon=blender
Terminal=false
Type=Application
Categories=Graphics;3DGraphics;
MimeType=application/x-blender;
StartupWMClass=Blender
"""

_BLENDER = "blender-5.3.1-linux-x64"

BLENDER: Layout = [
    file(f"{_BLENDER}/blender.desktop", BLENDER_DESKTOP.encode()),
    elf_file(f"{_BLENDER}/blender"),
    script_file(f"{_BLENDER}/blender-launcher"),
    elf_file(f"{_BLENDER}/blender-thumbnailer"),
    script_file(f"{_BLENDER}/blender-system-info.sh"),
    file(f"{_BLENDER}/blender.svg", SVG_BYTES),
    file(f"{_BLENDER}/blender-symbolic.svg", SVG_BYTES),
    elf_file(f"{_BLENDER}/lib/libcycles.so.5.3.1"),
    symlink(f"{_BLENDER}/lib/libcycles.so.5", "libcycles.so.5.3.1"),
    symlink(f"{_BLENDER}/lib/libcycles.so", "libcycles.so.5"),
    file(f"{_BLENDER}/5.3/scripts/startup.py", b"# startup\n"),
]

POSTMAN: Layout = [
    symlink("Postman/Postman", "app/Postman"),
    elf_file("Postman/app/Postman"),
    elf_file("Postman/app/chrome-sandbox"),
    elf_file("Postman/app/chrome_crashpad_handler"),
    elf_file("Postman/app/libffmpeg.so"),
    file("Postman/app/resources/app/package.json", b'{"name": "postman"}\n'),
    file("Postman/app/resources/app/assets/icon.png", make_png(128)),
    file("Postman/app/resources/app/node_modules/dep/icon.png", make_png(256)),
]

GHIDRA: Layout = [
    script_file("ghidra_12.1.4_PUBLIC/ghidraRun"),
    file("ghidra_12.1.4_PUBLIC/ghidraRun.bat", b"@echo off\r\n", 0o755),
    script_file("ghidra_12.1.4_PUBLIC/support/analyzeHeadless"),
    file("ghidra_12.1.4_PUBLIC/support/analyzeHeadless.bat", b"@echo off\r\n"),
    script_file("ghidra_12.1.4_PUBLIC/support/launch.sh"),
    file("ghidra_12.1.4_PUBLIC/Ghidra/application.properties",
         b"application.name=Ghidra\napplication.version=12.1.4\n"),
]

SOURCE_TREE: Layout = [
    file("hello-1.0/README.md", b"# hello\n"),
    file("hello-1.0/Makefile", b"all:\n\tcc -o hello src/main.c\n"),
    file("hello-1.0/CMakeLists.txt", b"project(hello C)\n"),
    file("hello-1.0/src/main.c", b"int main(void) { return 0; }\n"),
]

AARCH64_APP: Layout = [
    elf_file("tool-2.0-linux-arm64/tool", "aarch64"),
    file("tool-2.0-linux-arm64/tool.png", PNG_BYTES),
]

INSTALLER_SCRIPT_ONLY: Layout = [
    script_file("thing-1.0/install.sh"),
    file("thing-1.0/data/payload.bin", bytes(512)),
    file("thing-1.0/README", b"Run install.sh as root.\n"),
]


# Tar and zip

_TAR_SUFFIX = {"none": ("", "tar"), "gz": ("gz", "tar.gz"), "xz": ("xz", "tar.xz"),
               "bz2": ("bz2", "tar.bz2"), "zstd": ("zst", "tar.zst")}
_TAR_TYPES = {"file": tarfile.REGTYPE, "dir": tarfile.DIRTYPE,
              "symlink": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}


def make_tar(dir: Path, layout: Sequence[Entry], compression: str = "gz", *,
             name: str | None = None, dot_slash: bool = False,
             dir_entries: bool = True) -> Path:
    """Write a tar with compression "none", "gz", "xz", "bz2" or "zstd".

    dot_slash prefixes member names (and hard link targets) with "./", as
    "tar -C folder ." does. dir_entries=False leaves every folder implicit.
    """
    mode, suffix = _TAR_SUFFIX[compression]
    path = dir / (name or f"archive.{suffix}")
    prefix = "./" if dot_slash else ""
    with tarfile.open(path, f"w:{mode}") as tar:
        if dot_slash and dir_entries:
            _add_member(tar, ".", tarfile.DIRTYPE, mode=0o755)
        for entry in _prepare(layout, dir_entries):
            target = entry.target
            if entry.kind == "hardlink":
                target = prefix + target
            _add_member(tar, prefix + entry.path, _TAR_TYPES[entry.kind],
                        data=entry.data, mode=entry.mode, target=target)
    return path


def _add_member(tar: tarfile.TarFile, name: str, type: bytes, *, data: bytes = b"",
                mode: int = 0o644, target: str = "", device: tuple[int, int] = (0, 0)) -> None:
    info = tarfile.TarInfo(name)
    info.type = type
    info.mode = mode
    info.linkname = target
    info.devmajor, info.devminor = device
    info.size = len(data) if type == tarfile.REGTYPE else 0
    tar.addfile(info, io.BytesIO(data) if info.size else None)


def make_zip(dir: Path, layout: Sequence[Entry], *, name: str = "archive.zip",
             dir_entries: bool = True) -> Path:
    """Write a zip with Unix modes and symlinks in external_attr."""
    path = dir / name
    with zipfile.ZipFile(path, "w") as archive:
        for entry in _prepare(layout, dir_entries):
            if entry.kind == "hardlink":
                raise ValueError("zip has no hard links")
            if entry.kind == "dir":
                _add_zip(archive, entry.path + "/", stat.S_IFDIR | entry.mode)
            elif entry.kind == "symlink":
                _add_zip(archive, entry.path, stat.S_IFLNK | entry.mode, entry.target.encode())
            else:
                _add_zip(archive, entry.path, stat.S_IFREG | entry.mode, entry.data)
    return path


def _add_zip(archive: zipfile.ZipFile, name: str, unix_mode: int, data: bytes = b"") -> None:
    info = zipfile.ZipInfo(name)
    info.create_system = 3  # Unix, so external_attr holds a mode
    info.external_attr = unix_mode << 16
    if stat.S_ISDIR(unix_mode):
        info.external_attr |= 0x10  # the DOS folder flag
    elif stat.S_ISREG(unix_mode):
        info.compress_type = zipfile.ZIP_DEFLATED
    archive.writestr(info, data)


# AppImages

def make_appimage(dir: Path, desktop: str, icon: bytes, *, root_links: bool = True,
                  machine: str = "x86_64", version: str | None = None,
                  compression: str = "gzip", name: str = "test.AppImage",
                  desktop_name: str = "app") -> Path:
    """A type 2 AppImage holding one desktop entry and one icon.

    With root_links the desktop entry and icon live under usr/share and the root
    <desktop_name>.desktop and .DirIcon are symlinks to them; otherwise both are
    regular files at the root. The icon is named after the Icon= line. version is
    written as X-AppImage-Version.
    """
    if version is not None:
        desktop = desktop.replace(
            "[Desktop Entry]\n", f"[Desktop Entry]\nX-AppImage-Version={version}\n", 1)
    icon_name = next((line[5:].strip() for line in desktop.splitlines()
                      if line.startswith("Icon=")), "")
    if not icon_name or "/" in icon_name:
        icon_name = desktop_name
    layout: Layout = [script_file("AppRun"), elf_file("usr/bin/app", machine)]
    if root_links:
        ext, size = ("png", "512x512") if icon.startswith(b"\x89PNG") else ("svg", "scalable")
        entry_path = f"usr/share/applications/{desktop_name}.desktop"
        icon_path = f"usr/share/icons/hicolor/{size}/apps/{icon_name}.{ext}"
        layout += [
            file(entry_path, desktop.encode()),
            file(icon_path, icon),
            symlink(f"{desktop_name}.desktop", entry_path),
            symlink(".DirIcon", icon_path),
        ]
    else:
        layout += [file(f"{desktop_name}.desktop", desktop.encode()), file(".DirIcon", icon)]
    return make_appimage_from_layout(
        dir, layout, machine=machine, compression=compression, name=name)


def make_appimage_from_layout(dir: Path, layout: Sequence[Entry], *, machine: str = "x86_64",
                              compression: str = "gzip", name: str = "test.AppImage") -> Path:
    """A type 2 AppImage whose SquashFS image holds exactly this layout.

    For shapes make_appimage does not cover: link loops, absolute link targets,
    a missing .DirIcon and so on.
    """
    with tempfile.TemporaryDirectory(dir=dir) as temp:
        root = Path(temp) / "root"
        root.mkdir()
        root.chmod(0o755)
        for entry in with_parents(layout):
            _stage(root, entry)
        image = Path(temp) / "image.squashfs"
        subprocess.run(
            [MKSQUASHFS, str(root), str(image), "-noappend", "-quiet", "-no-progress",
             "-comp", compression, "-b", "4096", "-processors", "1",
             "-all-root", "-no-xattrs", "-mkfs-time", "0", "-all-time", "0"],
            check=True, capture_output=True, timeout=60,
        )
        path = dir / name
        path.write_bytes(elf_header(machine, ident_extra=b"AI\x02") + image.read_bytes())
    return path


def _stage(root: Path, entry: Entry) -> None:
    relative = PurePosixPath(entry.path)
    path = root / relative
    # Staging writes real files, so nothing may lead out of the staging folder.
    named = [relative]
    if entry.kind == "hardlink":
        named.append(PurePosixPath(entry.target))
    if (any(n.is_absolute() or ".." in n.parts for n in named)
            or any((root / p).is_symlink() for n in named for p in n.parents)
            or path.is_symlink()):
        raise ValueError(f"unsafe path in an AppImage layout: {entry.path}")
    if entry.kind == "symlink":
        path.symlink_to(entry.target)
    elif entry.kind == "hardlink":
        os.link(root / entry.target, path)
    else:
        if entry.kind == "dir":
            path.mkdir(exist_ok=True)
        else:
            path.write_bytes(entry.data)
        path.chmod(entry.mode)


def make_dwarfs_like_appimage(dir: Path, *, name: str = "dwarfs.AppImage") -> Path:
    """Type 2 magic, but a DwarFS image where SquashFS would be."""
    path = dir / name
    path.write_bytes(elf_header(ident_extra=b"AI\x02") + b"DWARFS\x02\x05" + bytes(1024))
    return path


def make_type1_appimage(dir: Path, *, name: str = "type1.AppImage") -> Path:
    """Type 1 magic and an ISO 9660 volume descriptor at sector 16."""
    path = dir / name
    start = elf_header(ident_extra=b"AI\x01").ljust(16 * 2048, b"\x00")
    path.write_bytes(start + b"\x01CD001\x01".ljust(2048, b"\x00"))
    return path


# Hostile archives
#
# The "outside" that an attack aims at is always inside the builder's own folder:
# extract into a direct child of that folder (dir / "dest") and every successful
# escape shows up as a change somewhere else below dir. Files that an attack would
# overwrite or link to are created there first.
#
# Only the headers of setuid_* and understated_size_zip look harmless or merely
# strippable: the app strips mode bits instead of blocking them, and a
# lying size shows only when bytes are counted.

ENTRY_LIMIT = 50                  # default for too_many_entries_*; lower the scanner's limit to it
BOMB_SIZE = 8 * 2**20             # uncompressed bytes, far above 200:1 once compressed
UNDERSTATED_SIZE = 200_000        # what the entry really holds
UNDERSTATED_DECLARED = 10         # what its two headers claim
VICTIM = b"original\n"


def _victim(dir: Path) -> Path:
    """An existing file and folder outside the destination."""
    (dir / "outside").mkdir(exist_ok=True)
    victim = dir / "victim"
    victim.write_bytes(VICTIM)
    return victim


def _hostile_tar(dir: Path, layout: Sequence[Entry], name: str) -> Path:
    # No added folder entries: the member list is exactly the attack.
    _victim(dir)
    return make_tar(dir, layout, "gz", name=f"{name}.tar.gz", dir_entries=False)


def _hostile_zip(dir: Path, layout: Sequence[Entry], name: str) -> Path:
    _victim(dir)
    return make_zip(dir, layout, name=f"{name}.zip", dir_entries=False)


def _dotdot() -> Layout:
    return [file("ok.txt", b"ok"), file("../victim", b"overwritten")]


def dotdot_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _dotdot(), "dotdot")


def dotdot_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _dotdot(), "dotdot")


def _absolute(dir: Path) -> Layout:
    return [file("ok.txt", b"ok"), file(str(dir.resolve() / "victim"), b"overwritten")]


def absolute_path_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _absolute(dir), "absolute-path")


def absolute_path_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _absolute(dir), "absolute-path")


def _symlink_outside() -> Layout:
    return [file("ok.txt", b"ok"), symlink("link", "../victim")]


def symlink_outside_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _symlink_outside(), "symlink-outside")


def symlink_outside_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _symlink_outside(), "symlink-outside")


def _symlink_absolute(dir: Path) -> Layout:
    return [file("ok.txt", b"ok"), symlink("link", str(dir.resolve() / "victim"))]


def symlink_absolute_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _symlink_absolute(dir), "symlink-absolute")


def symlink_absolute_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _symlink_absolute(dir), "symlink-absolute")


def _write_through() -> Layout:
    return [symlink("link", "../outside"), file("link/pwned", b"written through a link")]


def symlink_write_through_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _write_through(), "write-through")


def symlink_write_through_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _write_through(), "write-through")


def hardlink_outside_tar(dir: Path) -> Path:
    layout = [hardlink("link", "../victim"), file("link", b"overwritten")]
    return _hostile_tar(dir, layout, "hardlink-outside")


def _special_tar(dir: Path, name: str, type: bytes, device: tuple[int, int] = (0, 0)) -> Path:
    path = dir / f"{name}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        _add_member(tar, "ok.txt", tarfile.REGTYPE, data=b"ok")
        _add_member(tar, name, type, mode=0o666, device=device)
    return path


def _special_zip(dir: Path, name: str, file_type: int) -> Path:
    path = dir / f"{name}.zip"
    with zipfile.ZipFile(path, "w") as archive:
        _add_zip(archive, "ok.txt", stat.S_IFREG | 0o644, b"ok")
        _add_zip(archive, name, file_type | 0o666)
    return path


def device_tar(dir: Path) -> Path:
    return _special_tar(dir, "device", tarfile.CHRTYPE, (1, 3))


def device_zip(dir: Path) -> Path:
    return _special_zip(dir, "device", stat.S_IFCHR)


def fifo_tar(dir: Path) -> Path:
    return _special_tar(dir, "fifo", tarfile.FIFOTYPE)


def fifo_zip(dir: Path) -> Path:
    return _special_zip(dir, "fifo", stat.S_IFIFO)


def _setuid() -> Layout:
    return [elf_file("suid", mode=0o4755), elf_file("sgid", mode=0o2755),
            elf_file("sticky", mode=0o1755)]


def setuid_tar(dir: Path) -> Path:
    return _hostile_tar(dir, _setuid(), "setuid")


def setuid_zip(dir: Path) -> Path:
    return _hostile_zip(dir, _setuid(), "setuid")


def understated_size_zip(dir: Path) -> Path:
    """One entry whose local and central headers both claim a tiny size.

    The CRC stays that of the real data. Python's zipfile stops reading at the
    declared size and then raises BadZipFile.
    """
    path = make_zip(dir, [file("big.bin", bytes(UNDERSTATED_SIZE))],
                    name="understated-size.zip")
    with zipfile.ZipFile(path) as archive:
        local = archive.infolist()[0].header_offset
    data = bytearray(path.read_bytes())
    end = data.rindex(b"PK\x05\x06")
    central = struct.unpack_from("<I", data, end + 16)[0]
    struct.pack_into("<I", data, local + 22, UNDERSTATED_DECLARED)
    struct.pack_into("<I", data, central + 24, UNDERSTATED_DECLARED)
    path.write_bytes(data)
    return path


def bomb_tar(dir: Path) -> Path:
    return make_tar(dir, [file("zeros", bytes(BOMB_SIZE))], "gz", name="bomb.tar.gz")


def bomb_zip(dir: Path) -> Path:
    return make_zip(dir, [file("zeros", bytes(BOMB_SIZE))], name="bomb.zip")


def _many(limit: int) -> Layout:
    return [file(f"f{number}") for number in range(limit + 1)]


def too_many_entries_tar(dir: Path, limit: int = ENTRY_LIMIT) -> Path:
    """limit + 1 empty files."""
    return make_tar(dir, _many(limit), "gz", name="too-many.tar.gz")


def too_many_entries_zip(dir: Path, limit: int = ENTRY_LIMIT) -> Path:
    """limit + 1 empty files."""
    return make_zip(dir, _many(limit), name="too-many.zip")


HOSTILE_ARCHIVES: dict[str, Callable[[Path], Path]] = {
    builder.__name__: builder
    for builder in (
        dotdot_tar, dotdot_zip,
        absolute_path_tar, absolute_path_zip,
        symlink_outside_tar, symlink_outside_zip,
        symlink_absolute_tar, symlink_absolute_zip,
        symlink_write_through_tar, symlink_write_through_zip,
        hardlink_outside_tar,
        device_tar, device_zip,
        fifo_tar, fifo_zip,
        setuid_tar, setuid_zip,
        understated_size_zip,
        bomb_tar, bomb_zip,
        too_many_entries_tar, too_many_entries_zip,
    )
}
