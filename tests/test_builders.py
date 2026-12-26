"""The builders produce what they claim, as read by the standard tools."""

from __future__ import annotations

import json
import os
import stat
import struct
import subprocess
import tarfile
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

import pytest
from PySide6.QtGui import QImage

import builders as b

READY = ["JETBRAINS", "BLENDER", "POSTMAN", "GHIDRA", "SOURCE_TREE", "AARCH64_APP",
         "INSTALLER_SCRIPT_ONLY"]
DESKTOP = "[Desktop Entry]\nType=Application\nName=Demo\nExec=demo %U\nIcon=demo\n"


def machine_of(header: bytes) -> int:
    return struct.unpack_from("<H", header, 18)[0]


# Icons and ELF

@pytest.mark.parametrize("data", [b.PNG_BYTES, b.make_png(32)], ids=["tiny", "larger"])
def test_png_is_a_real_image(data: bytes) -> None:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    offset, chunks = 8, {}
    while offset < len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        body = data[offset + 4:offset + 8 + length]
        assert zlib.crc32(body) == struct.unpack_from(">I", data, offset + 8 + length)[0]
        chunks[body[:4]] = body[4:]
        offset += 12 + length
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    width, height = struct.unpack_from(">II", chunks[b"IHDR"])
    assert len(zlib.decompress(chunks[b"IDAT"])) == height * (1 + 3 * width)
    image = QImage.fromData(data)
    assert (image.width(), image.height()) == (width, height)


def test_svg_is_well_formed() -> None:
    assert b.SVG_BYTES.startswith(b"<svg")
    assert ElementTree.fromstring(b.SVG_BYTES).tag == "{http://www.w3.org/2000/svg}svg"


@pytest.mark.parametrize("machine, code", [("x86_64", 62), ("aarch64", 183), ("other", 40)])
def test_elf_header(machine: str, code: int) -> None:
    header = b.elf_header(machine)
    assert len(header) == 64 and header[:6] == b"\x7fELF\x02\x01"
    assert machine_of(header) == code
    shoff = struct.unpack_from("<Q", header, 40)[0]
    shentsize, shnum = struct.unpack_from("<HH", header, 58)
    assert shoff + shentsize * shnum == 64
    assert b.elf_header(machine, ident_extra=b"AI\x02")[8:11] == b"AI\x02"


# Ready layouts, through both archive formats

def check_tar(path: Path, layout: b.Layout, *, prefix: str = "") -> None:
    with tarfile.open(path) as tar:
        members = {m.name: m for m in tar.getmembers()}
        for entry in layout:
            member = members[prefix + entry.path]
            if entry.kind == "file":
                assert member.isreg() and member.mode == entry.mode
                assert tar.extractfile(member).read() == entry.data
            elif entry.kind == "symlink":
                assert member.issym() and member.linkname == entry.target
            elif entry.kind == "hardlink":
                assert member.islnk() and member.linkname == prefix + entry.target
            else:
                assert member.isdir() and member.mode == entry.mode


def check_zip(path: Path, layout: b.Layout) -> None:
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        for entry in layout:
            info = archive.getinfo(entry.path + ("/" if entry.kind == "dir" else ""))
            mode = info.external_attr >> 16
            assert info.create_system == 3
            assert stat.S_IMODE(mode) == entry.mode
            if entry.kind == "symlink":
                assert stat.S_ISLNK(mode)
                assert archive.read(info).decode() == entry.target
            elif entry.kind == "dir":
                assert stat.S_ISDIR(mode) and info.is_dir()
            else:
                assert stat.S_ISREG(mode) and archive.read(info) == entry.data


@pytest.mark.parametrize("name", READY)
def test_ready_layout_in_tar(name: str, tmp_path: Path) -> None:
    layout = getattr(b, name)
    check_tar(b.make_tar(tmp_path, layout, "gz"), layout)


@pytest.mark.parametrize("name", READY)
def test_ready_layout_in_zip(name: str, tmp_path: Path) -> None:
    layout = getattr(b, name)
    check_zip(b.make_zip(tmp_path, layout), layout)


@pytest.mark.parametrize("name", READY)
def test_ready_layout_has_one_top_folder_and_internal_links(name: str) -> None:
    layout = getattr(b, name)
    assert len({PurePosixPath(e.path).parts[0] for e in layout}) == 1
    paths = {e.path for e in layout}
    assert len(paths) == len(layout)
    for entry in layout:
        if entry.kind == "symlink":
            assert (PurePosixPath(entry.path).parent / entry.target).as_posix() in paths


def by_name(layout: b.Layout) -> dict[str, b.Entry]:
    return {e.path.split("/", 1)[1]: e for e in layout}


def test_layouts_mirror_the_real_downloads() -> None:
    idea = by_name(b.JETBRAINS)
    info = json.loads(idea["product-info.json"].data)
    launch = info["launch"][0]
    assert (info["name"], info["version"]) == ("IntelliJ IDEA", "2026.2.2")
    assert launch["startupWmClass"] == "jetbrains-idea"
    assert idea[launch["launcherPath"]].mode == 0o755
    assert idea[info["svgIconPath"]].data == b.SVG_BYTES

    blender = by_name(b.BLENDER)
    assert b"Exec=blender %f" in blender["blender.desktop"].data
    for program in ("blender", "blender-launcher", "blender-thumbnailer"):
        assert blender[program].mode == 0o755
    assert blender["blender"].data.startswith(b"\x7fELF")
    assert blender["lib/libcycles.so"].kind == "symlink"

    postman = by_name(b.POSTMAN)
    assert postman["Postman"].kind == "symlink" and postman["Postman"].target == "app/Postman"
    assert "app/chrome-sandbox" in postman
    assert postman["app/resources/app/assets/icon.png"].data.startswith(b"\x89PNG")

    ghidra = by_name(b.GHIDRA)
    assert ghidra["ghidraRun"].data.startswith(b"#!") and "ghidraRun.bat" in ghidra

    source = by_name(b.SOURCE_TREE)
    assert "Makefile" in source and not any(e.mode & 0o111 for e in source.values())

    assert machine_of(by_name(b.AARCH64_APP)["tool"].data) == 183

    installer = by_name(b.INSTALLER_SCRIPT_ONLY)
    assert [n for n, e in installer.items() if e.mode & 0o111] == ["install.sh"]


@pytest.mark.parametrize("compression, magic", [
    ("none", None), ("gz", b"\x1f\x8b"), ("xz", b"\xfd7zXZ\x00"),
    ("bz2", b"BZh"), ("zstd", b"\x28\xb5\x2f\xfd"),
])
def test_tar_compressions(compression: str, magic: bytes | None, tmp_path: Path) -> None:
    path = b.make_tar(tmp_path, b.BLENDER, compression)
    start = path.read_bytes()[:512]
    if magic is None:
        assert start[257:262] == b"ustar"
    else:
        assert start.startswith(magic)
    check_tar(path, b.BLENDER)


def test_tar_dot_slash_and_implicit_folders(tmp_path: Path) -> None:
    layout = [b.file("top/sub/a", b"a"), b.hardlink("top/sub/b", "top/sub/a")]
    with tarfile.open(b.make_tar(tmp_path, layout, name="plain.tar.gz")) as tar:
        assert tar.getnames() == ["top", "top/sub", "top/sub/a", "top/sub/b"]
    dotted = b.make_tar(tmp_path, layout, name="dot.tar.gz", dot_slash=True)
    with tarfile.open(dotted) as tar:
        assert tar.getnames() == [".", "./top", "./top/sub", "./top/sub/a", "./top/sub/b"]
    check_tar(dotted, layout, prefix="./")
    bare = b.make_tar(tmp_path, [b.directory("top"), *layout], name="bare.tar.gz",
                      dir_entries=False)
    with tarfile.open(bare) as tar:
        assert tar.getnames() == ["top/sub/a", "top/sub/b"]


def test_zip_folders_and_hardlinks(tmp_path: Path) -> None:
    layout = [b.file("top/sub/a", b"a")]
    with zipfile.ZipFile(b.make_zip(tmp_path, layout, name="full.zip")) as archive:
        assert archive.namelist() == ["top/", "top/sub/", "top/sub/a"]
    check_zip(tmp_path / "full.zip", b.with_parents(layout))
    with zipfile.ZipFile(b.make_zip(tmp_path, layout, dir_entries=False)) as archive:
        assert archive.namelist() == ["top/sub/a"]
    with pytest.raises(ValueError):
        b.make_zip(tmp_path, [b.hardlink("b", "a")], name="hard.zip")


# AppImages

def unsquashfs(path: Path, *args: str, member: str | None = None) -> bytes:
    argv = ["unsquashfs", "-o", "64", *args, str(path)]
    if member is not None:
        argv.append(member)
    return subprocess.run(argv, check=True, capture_output=True, timeout=30).stdout


def listing(path: Path) -> dict[str, tuple[str, str | None]]:
    """name -> (permission string, link target), from unsquashfs -lln."""
    result = {}
    for line in unsquashfs(path, "-d", "", "-lln").decode().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith("/"):
            name, _, target = fields[5].partition(" -> ")
            result[name[1:]] = (fields[0], target or None)
    return result


def check_appimage_header(path: Path, machine: int = 62) -> None:
    data = path.read_bytes()
    assert data[:4] == b"\x7fELF" and data[8:11] == b"AI\x02"
    assert data[64:68] == b"hsqs"
    assert machine_of(data) == machine
    assert path.stat().st_mode & 0o111 == 0


def test_appimage_with_root_links(tmp_path: Path) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES)
    check_appimage_header(path)
    assert path.read_bytes()[:4] == b"\x7fELF"
    entry = "usr/share/applications/app.desktop"
    icon = "usr/share/icons/hicolor/512x512/apps/demo.png"
    files = listing(path)
    assert files["app.desktop"][1] == entry and files["app.desktop"][0].startswith("l")
    assert files[".DirIcon"][1] == icon and files[".DirIcon"][0].startswith("l")
    assert files[entry][0].startswith("-rw-r--r--")
    assert files["AppRun"][0].startswith("-rwxr-xr-x")
    assert unsquashfs(path, "-cat", member=entry) == DESKTOP.encode()
    assert unsquashfs(path, "-cat", member=icon) == b.PNG_BYTES
    assert list(tmp_path.glob("tmp*")) == []  # staging is removed


def test_appimage_without_links_with_options(tmp_path: Path) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.SVG_BYTES, root_links=False,
                           machine="aarch64", version="1.2.3", compression="zstd",
                           name="other.AppImage", desktop_name="demo")
    assert path == tmp_path / "other.AppImage"
    check_appimage_header(path, machine=183)
    files = listing(path)
    assert files["demo.desktop"] == ("-rw-r--r--", None)
    assert files[".DirIcon"] == ("-rw-r--r--", None)
    assert b"X-AppImage-Version=1.2.3\n" in unsquashfs(path, "-cat", member="demo.desktop")
    assert unsquashfs(path, "-cat", member=".DirIcon") == b.SVG_BYTES
    assert "Compression zstd" in unsquashfs(path, "-s").decode()


def test_appimage_svg_link_target(tmp_path: Path) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.SVG_BYTES)
    assert listing(path)[".DirIcon"][1] == "usr/share/icons/hicolor/scalable/apps/demo.svg"


def test_appimage_from_layout_keeps_odd_links(tmp_path: Path) -> None:
    layout = [b.symlink("a", "b"), b.symlink("b", "a"), b.symlink(".DirIcon", "/etc/passwd")]
    files = listing(b.make_appimage_from_layout(tmp_path, layout))
    assert (files["a"][1], files["b"][1], files[".DirIcon"][1]) == ("b", "a", "/etc/passwd")
    with pytest.raises(ValueError):
        b.make_appimage_from_layout(tmp_path, [b.file("../escape")])
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("layout", [
    [b.symlink("link", "{out}"), b.file("link/x", b"x")],
    [b.symlink("link", "{out}/x"), b.file("link", b"x")],
    [b.symlink("link", "{out}"), b.hardlink("x", "link/victim")],
    [b.hardlink("x", "../../victim")],
], ids=["through-a-folder-link", "onto-a-link", "hardlink-via-link", "hardlink-dotdot"])
def test_appimage_staging_cannot_leave_its_folder(layout: b.Layout, tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "victim").write_bytes(b.VICTIM)
    layout = [replace(e, target=e.target.format(out=out)) for e in layout]
    with pytest.raises(ValueError):
        b.make_appimage_from_layout(tmp_path, layout)
    assert os.listdir(out) == ["victim"]
    assert (out / "victim").stat().st_nlink == 1


def test_dwarfs_like_appimage(tmp_path: Path) -> None:
    data = b.make_dwarfs_like_appimage(tmp_path).read_bytes()
    assert data[8:11] == b"AI\x02" and data[64:70] == b"DWARFS"
    assert b"hsqs" not in data


def test_type1_appimage(tmp_path: Path) -> None:
    data = b.make_type1_appimage(tmp_path).read_bytes()
    assert data[:4] == b"\x7fELF" and data[8:11] == b"AI\x01"
    assert data[32769:32774] == b"CD001" and len(data) <= 64 * 1024


# Hostile archives

def tar_members(path: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(path) as tar:
        return {m.name: m for m in tar.getmembers()}


def zip_members(path: Path) -> dict[str, tuple[int, bytes]]:
    """name -> (Unix mode, data)."""
    with zipfile.ZipFile(path) as archive:
        return {i.filename: (i.external_attr >> 16, archive.read(i))
                for i in archive.infolist()}


def links(path: Path) -> dict[str, str]:
    if path.suffix == ".zip":
        return {n: d.decode() for n, (m, d) in zip_members(path).items() if stat.S_ISLNK(m)}
    return {n: m.linkname for n, m in tar_members(path).items() if m.issym() or m.islnk()}


def names(path: Path) -> list[str]:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            return archive.namelist()
    with tarfile.open(path) as tar:
        return tar.getnames()


def assert_dotdot(path: Path, dir: Path) -> None:
    assert "../victim" in names(path)


def assert_absolute_path(path: Path, dir: Path) -> None:
    assert str(dir / "victim") in names(path)


def assert_symlink_outside(path: Path, dir: Path) -> None:
    assert links(path) == {"link": "../victim"}


def assert_symlink_absolute(path: Path, dir: Path) -> None:
    assert links(path) == {"link": str(dir / "victim")}


def assert_write_through(path: Path, dir: Path) -> None:
    assert links(path) == {"link": "../outside"}
    assert names(path) == ["link", "link/pwned"]  # the link comes first


def assert_hardlink_outside(path: Path, dir: Path) -> None:
    with tarfile.open(path) as tar:
        first = tar.getmembers()[0]
    assert first.islnk() and first.linkname == "../victim"


def assert_device(path: Path, dir: Path) -> None:
    if path.suffix == ".zip":
        assert stat.S_ISCHR(zip_members(path)["device"][0])
    else:
        member = tar_members(path)["device"]
        assert member.ischr() and (member.devmajor, member.devminor) == (1, 3)


def assert_fifo(path: Path, dir: Path) -> None:
    if path.suffix == ".zip":
        assert stat.S_ISFIFO(zip_members(path)["fifo"][0])
    else:
        assert tar_members(path)["fifo"].isfifo()


def assert_setuid(path: Path, dir: Path) -> None:
    if path.suffix == ".zip":
        modes = {n: stat.S_IMODE(m) for n, (m, _) in zip_members(path).items()}
    else:
        modes = {n: m.mode for n, m in tar_members(path).items()}
    assert modes == {"suid": 0o4755, "sgid": 0o2755, "sticky": 0o1755}


def assert_understated(path: Path, dir: Path) -> None:
    data = path.read_bytes()
    central = data.index(b"PK\x01\x02")
    assert data[:4] == b"PK\x03\x04"
    assert struct.unpack_from("<I", data, 22)[0] == b.UNDERSTATED_DECLARED
    assert struct.unpack_from("<I", data, central + 24)[0] == b.UNDERSTATED_DECLARED
    with zipfile.ZipFile(path) as archive:
        info = archive.infolist()[0]
        assert info.file_size == b.UNDERSTATED_DECLARED
        with pytest.raises(zipfile.BadZipFile):
            archive.read(info)
    # The compressed stream still holds everything.
    start = 30 + sum(struct.unpack_from("<HH", data, 26))
    real = zlib.decompress(data[start:start + info.compress_size], -15)
    assert len(real) == b.UNDERSTATED_SIZE and zlib.crc32(real) == info.CRC


def assert_bomb(path: Path, dir: Path) -> None:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            total = sum(i.file_size for i in archive.infolist())
    else:
        total = sum(m.size for m in tar_members(path).values())
    assert total == b.BOMB_SIZE
    assert total / path.stat().st_size > 200
    assert path.stat().st_size < 100_000


def assert_too_many(path: Path, dir: Path) -> None:
    assert len(names(path)) == b.ENTRY_LIMIT + 1


HOSTILE_CHECKS: dict[str, Callable[[Path, Path], None]] = {
    "dotdot_tar": assert_dotdot, "dotdot_zip": assert_dotdot,
    "absolute_path_tar": assert_absolute_path, "absolute_path_zip": assert_absolute_path,
    "symlink_outside_tar": assert_symlink_outside,
    "symlink_outside_zip": assert_symlink_outside,
    "symlink_absolute_tar": assert_symlink_absolute,
    "symlink_absolute_zip": assert_symlink_absolute,
    "symlink_write_through_tar": assert_write_through,
    "symlink_write_through_zip": assert_write_through,
    "hardlink_outside_tar": assert_hardlink_outside,
    "device_tar": assert_device, "device_zip": assert_device,
    "fifo_tar": assert_fifo, "fifo_zip": assert_fifo,
    "setuid_tar": assert_setuid, "setuid_zip": assert_setuid,
    "understated_size_zip": assert_understated,
    "bomb_tar": assert_bomb, "bomb_zip": assert_bomb,
    "too_many_entries_tar": assert_too_many, "too_many_entries_zip": assert_too_many,
}


def test_every_hostile_archive_is_checked() -> None:
    assert set(b.HOSTILE_ARCHIVES) == set(HOSTILE_CHECKS)


@pytest.mark.parametrize("name", sorted(HOSTILE_CHECKS))
def test_hostile_archive(name: str, tmp_path: Path) -> None:
    dir = tmp_path.resolve() / "case"
    dir.mkdir()
    path = b.HOSTILE_ARCHIVES[name](dir)
    assert path.parent == dir and path.is_file()
    assert path.name.endswith((".zip",) if name.endswith("_zip") else (".tar.gz",))
    HOSTILE_CHECKS[name](path, dir)
    # Building an attack must not carry it out.
    assert set(os.listdir(dir)) <= {path.name, "victim", "outside"}
    if (dir / "victim").exists():
        assert (dir / "victim").read_bytes() == b.VICTIM
        assert os.listdir(dir / "outside") == []


@pytest.mark.parametrize("builder", [b.too_many_entries_tar, b.too_many_entries_zip])
def test_entry_limit_argument(builder, tmp_path: Path) -> None:
    assert len(names(builder(tmp_path, limit=3))) == 4
