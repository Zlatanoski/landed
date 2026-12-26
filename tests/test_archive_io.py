"""Scan and extract of tar.* and zip archives."""

from __future__ import annotations

import gzip
import io
import lzma
import hashlib
import os
import random
import stat
import struct
import subprocess
import tarfile
import zipfile
import zlib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import builders
from builders import directory, elf_file, file, hardlink, make_tar, make_zip, symlink

from app_installer.config import Config
from app_installer.handlers import archive_io
from app_installer.handlers.archive_io import ScanResult, extract, read_member, scan
from app_installer.handlers.base import Cancelled, Context, InstallError

FORMATS = ["none", "gz", "xz", "bz2", "zstd", "zip"]
LAYOUTS = {
    "jetbrains": builders.JETBRAINS,
    "blender": builders.BLENDER,
    "postman": builders.POSTMAN,
    "ghidra": builders.GHIDRA,
    "source_tree": builders.SOURCE_TREE,
    "aarch64": builders.AARCH64_APP,
    "installer_script": builders.INSTALLER_SCRIPT_ONLY,
}


class Recorder:
    """A Progress that keeps what it was told and can cancel."""

    def __init__(self, cancel_at: float | None = None, cancel: bool = False) -> None:
        self.fractions: list[float] = []
        self.cancel = cancel
        self.cancel_at = cancel_at

    def step(self, text: str, fraction: float | None = None) -> None:
        self.fractions.append(fraction)
        if self.cancel_at is not None and fraction >= self.cancel_at:
            self.cancel = True

    def cancelled(self) -> bool:
        return self.cancel


def build(folder: Path, layout, form: str) -> Path:
    return make_zip(folder, layout) if form == "zip" else make_tar(folder, layout, form)


def exact_tar(folder: Path, layout) -> Path:
    """A tar with exactly these members: no parents added, listed folders kept."""
    path = folder / "exact.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for entry in layout:
            builders._add_member(tar, entry.path, builders._TAR_TYPES[entry.kind],
                                 data=entry.data, mode=entry.mode, target=entry.target)
    return path


def codes(result: ScanResult) -> set[str]:
    return {notice.code for notice in result.blockers}


def empty_scan() -> ScanResult:
    return ScanResult([], 0, [], [], {})


def snapshot(root: Path, skip: Path) -> dict[str, object]:
    """Everything below root except skip: content, links and modes."""
    seen: dict[str, object] = {}
    for folder, subfolders, files in os.walk(root):
        if Path(folder) == root and skip.name in subfolders:
            subfolders.remove(skip.name)
        for name in subfolders + files:
            path = Path(folder) / name
            info = os.lstat(path)
            content: object = None
            if stat.S_ISLNK(info.st_mode):
                content = os.readlink(path)
            elif stat.S_ISREG(info.st_mode):
                content = (path.read_bytes(), info.st_nlink)
            seen[str(path.relative_to(root))] = (info.st_mode, content)
    return seen


def assert_contained(dest: Path) -> None:
    """Every symlink left in dest resolves inside it."""
    root = os.path.realpath(dest)
    for folder, subfolders, files in os.walk(dest):
        for name in subfolders + files:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                real = os.path.realpath(path)
                assert real == root or real.startswith(root + os.sep), path


@pytest.fixture
def work(tmp_path: Path) -> Path:
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


@pytest.fixture
def dest(work: Path) -> Path:
    folder = work / "dest"
    folder.mkdir()
    return folder


# Hostile archives

# Stripping the bits is extract's job, so scan lets these through.
NOT_BLOCKED = {"setuid_tar", "setuid_zip"}
# What extract does: True if it must fail.
EXTRACT_FAILS = {name: name not in NOT_BLOCKED for name in builders.HOSTILE_ARCHIVES}


@pytest.fixture
def low_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive_io, "MAX_ENTRIES", builders.ENTRY_LIMIT)


@pytest.mark.parametrize("name", sorted(set(builders.HOSTILE_ARCHIVES) - NOT_BLOCKED))
def test_scan_blocks_every_hostile_archive(
        name: str, work: Path, ctx: Context, low_limit: None) -> None:
    path = builders.HOSTILE_ARCHIVES[name](work)
    before = snapshot(work, work / "dest")
    result = scan(path, ctx, Recorder())
    assert result.blockers
    assert snapshot(work, work / "dest") == before
    assert not ctx.paths.opt.exists()


@pytest.mark.parametrize("name,code", [
    ("dotdot_tar", "path-parent"), ("dotdot_zip", "path-parent"),
    ("absolute_path_tar", "path-absolute"), ("absolute_path_zip", "path-absolute"),
    ("symlink_outside_tar", "link-outside"), ("symlink_outside_zip", "link-outside"),
    ("symlink_absolute_tar", "link-outside"), ("symlink_absolute_zip", "link-outside"),
    ("symlink_write_through_tar", "link-outside"),
    ("symlink_write_through_zip", "link-outside"),
    ("hardlink_outside_tar", "link-outside"),
    ("device_tar", "special-file"), ("device_zip", "special-file"),
    ("fifo_tar", "special-file"), ("fifo_zip", "special-file"),
    ("bomb_tar", "compression-ratio"), ("bomb_zip", "compression-ratio"),
    ("too_many_entries_tar", "too-many-entries"),
    ("too_many_entries_zip", "too-many-entries"),
    ("understated_size_zip", "corrupt-archive"),
])
def test_scan_blocker_codes(
        name: str, code: str, work: Path, ctx: Context, low_limit: None) -> None:
    result = scan(builders.HOSTILE_ARCHIVES[name](work), ctx, Recorder())
    assert code in codes(result)


@pytest.mark.parametrize("name", sorted(builders.HOSTILE_ARCHIVES))
def test_extract_alone_stays_inside_dest(
        name: str, work: Path, dest: Path, ctx: Context, low_limit: None) -> None:
    path = builders.HOSTILE_ARCHIVES[name](work)
    before = snapshot(work, dest)
    if EXTRACT_FAILS[name]:
        with pytest.raises(InstallError):
            extract(path, dest, empty_scan(), ctx, Recorder())
    else:
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert snapshot(work, dest) == before
    assert_contained(dest)


@pytest.mark.parametrize("name", ["bomb_tar", "bomb_zip"])
def test_extract_writes_nothing_of_a_bomb(
        name: str, work: Path, dest: Path, ctx: Context) -> None:
    with pytest.raises(InstallError, match="200:1"):
        extract(builders.HOSTILE_ARCHIVES[name](work), dest, empty_scan(), ctx, Recorder())
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("form", ["gz", "zip"])
def test_setuid_setgid_and_sticky_are_stripped(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    layout = [elf_file("suid", mode=0o4755), elf_file("sgid", mode=0o2775),
              elf_file("sticky", mode=0o1777), directory("d", mode=0o3777)]
    path = build(work, layout, form)
    assert not scan(path, ctx, Recorder()).blockers
    extract(path, dest, empty_scan(), ctx, Recorder())
    for name in ("suid", "sgid", "sticky", "d"):
        assert stat.S_IMODE((dest / name).stat().st_mode) == 0o755, name


def test_understated_zip_is_stopped_by_the_byte_counter(
        work: Path, dest: Path, ctx: Context) -> None:
    path = builders.understated_size_zip(work)
    with pytest.raises(InstallError, match="more data than it declares"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    written = [p.stat().st_size for p in dest.iterdir()]
    assert all(size <= builders.UNDERSTATED_DECLARED for size in written)


def test_headers_alone_cannot_show_an_understated_size_deeper_down(
        work: Path, dest: Path, ctx: Context) -> None:
    """scan reads no content this deep, so only extract's counter catches it."""
    path = make_zip(work, [file("a/b/c/big.bin", bytes(100_000))])
    with zipfile.ZipFile(path) as archive:
        local = archive.getinfo("a/b/c/big.bin").header_offset
    data = bytearray(path.read_bytes())
    central = data.rindex(b"PK\x01\x02")
    struct.pack_into("<I", data, local + 22, 10)
    struct.pack_into("<I", data, central + 24, 10)
    path.write_bytes(data)
    assert not scan(path, ctx, Recorder()).blockers
    with pytest.raises(InstallError, match="more data than it declares"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert (dest / "a/b/c/big.bin").stat().st_size <= 10


@pytest.mark.parametrize("form", ["gz", "zip"])
def test_a_chain_of_links_cannot_leave(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    # Each link is fine on its own; b resolves to the parent of the root.
    path = build(work, [symlink("a", "."), symlink("b", "a/..")], form)
    assert codes(scan(path, ctx, Recorder())) == {"link-outside"}
    with pytest.raises(InstallError, match="leads out"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert not os.path.lexists(dest / "b")
    assert_contained(dest)


@pytest.mark.parametrize("form", ["gz", "zip"])
@pytest.mark.parametrize("layout", [
    [directory("real"), symlink("link", "real"), file("link/new", b"x")],
    [file("link/new", b"x"), symlink("link", "real")],
], ids=["link-first", "link-last"])
def test_nothing_is_written_through_even_an_internal_link(
        form: str, layout, work: Path, dest: Path, ctx: Context) -> None:
    if form == "zip":
        path = make_zip(work, layout)
    else:
        path = exact_tar(work, layout)
    assert scan(path, ctx, Recorder()).blockers
    with pytest.raises(InstallError):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert not (dest / "real/new").exists()


@pytest.mark.filterwarnings("ignore:Duplicate name")
@pytest.mark.parametrize("form", ["gz", "zip"])
def test_a_later_entry_replaces_a_link_without_writing_through_it(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    layout = [file("target", b"keep"), symlink("name", "target"), file("name", b"new")]
    path = build(work, layout, form)
    result = scan(path, ctx, Recorder())
    assert not result.blockers
    assert [(e.path, e.type) for e in result.entries] == [("target", "file"), ("name", "file")]
    assert read_member(path, "name", 100) == b"new"
    extract(path, dest, result, ctx, Recorder())
    assert (dest / "target").read_bytes() == b"keep"
    assert not (dest / "name").is_symlink()
    assert (dest / "name").read_bytes() == b"new"


@pytest.mark.parametrize("layout", [
    [file("a", b"x"), file("a/b", b"y")],
    [file("a/b", b"y"), file("a", b"x")],
    [directory("a"), file("a", b"x")],
], ids=["file-then-child", "child-then-file", "dir-then-file"])
def test_file_where_a_folder_is_needed(
        layout, work: Path, dest: Path, ctx: Context) -> None:
    path = exact_tar(work, layout)
    assert codes(scan(path, ctx, Recorder())) == {"path-conflict"}
    with pytest.raises(InstallError, match="folder"):
        extract(path, dest, empty_scan(), ctx, Recorder())


@pytest.mark.parametrize("layout", [
    [file("a", b"x"), symlink("s", "a"), hardlink("h", "s")],
    [directory("d"), hardlink("h", "d")],
    [hardlink("h", "a"), file("a", b"x")],
    [hardlink("h", "missing")],
], ids=["to-symlink", "to-folder", "before-target", "missing"])
def test_hard_links_only_to_earlier_files(
        layout, work: Path, dest: Path, ctx: Context) -> None:
    path = exact_tar(work, layout)
    assert codes(scan(path, ctx, Recorder())) == {"bad-hardlink"}
    with pytest.raises(InstallError, match="hard link"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert not os.path.lexists(dest / "h")


def test_hard_link_to_itself_keeps_the_file(work: Path, dest: Path, ctx: Context) -> None:
    path = make_tar(work, [file("a", b"x"), hardlink("a", "a")], "gz", dir_entries=False)
    result = scan(path, ctx, Recorder())
    assert not result.blockers and [e.type for e in result.entries] == ["file"]
    extract(path, dest, result, ctx, Recorder())
    assert (dest / "a").read_bytes() == b"x"


# Normal layouts

@pytest.mark.parametrize("form", FORMATS)
@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_layouts_extract_as_built(
        name: str, form: str, work: Path, dest: Path, ctx: Context) -> None:
    layout = LAYOUTS[name]
    path = build(work, layout, form)
    result = scan(path, ctx, Recorder())
    assert result.blockers == []
    recorder = Recorder()
    extract(path, dest, result, ctx, recorder)
    for entry in layout:
        out = dest / entry.path
        if entry.kind == "symlink":
            assert os.readlink(out) == entry.target
            assert out.exists()
        else:
            assert out.read_bytes() == entry.data
            assert bool(out.stat().st_mode & 0o111) == bool(entry.mode & 0o111), entry.path
    assert recorder.fractions == sorted(recorder.fractions)
    assert recorder.fractions[-1] == 1.0


@pytest.mark.parametrize("form", ["gz", "zip"])
def test_folders_and_files_stay_usable_by_the_owner(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    layout = [directory("d", mode=0o500), file("d/f", b"x", mode=0o444),
              directory("locked", mode=0o000), file("locked/g", b"y", mode=0o100)]
    path = build(work, layout, form)
    extract(path, dest, empty_scan(), ctx, Recorder())
    for name in ("d", "locked"):
        assert (dest / name).stat().st_mode & 0o700 == 0o700
    for name in ("d/f", "locked/g"):
        assert (dest / name).stat().st_mode & 0o600 == 0o600


def test_hard_links_inside_the_archive(work: Path, dest: Path, ctx: Context) -> None:
    layout = [elf_file("app/real"), hardlink("app/other", "app/real"),
              hardlink("third", "app/other")]
    path = make_tar(work, layout, "xz", dot_slash=True)
    result = scan(path, ctx, Recorder())
    assert not result.blockers
    linked = {e.path: e.target for e in result.entries if e.type == "hardlink"}
    assert linked == {"app/other": "app/real", "third": "app/other"}
    extract(path, dest, result, ctx, Recorder())
    inodes = {(dest / n).stat().st_ino for n in ("app/real", "app/other", "third")}
    assert len(inodes) == 1
    assert (dest / "third").stat().st_mode & 0o100


# What scan reports

@pytest.mark.parametrize("form", ["gz", "zip"])
def test_scan_result(form: str, work: Path, ctx: Context) -> None:
    info = b'{"name": "x"}'
    layout = [
        file("top/product-info.json", info),
        file("top/bin/x.desktop", b"[Desktop Entry]\n"),
        elf_file("top/bin/x"),
        file("top/a/b/deep.desktop", b"deep"),
        file("top/huge.desktop", bytes(range(256)) * 257),
        symlink("top/link", "bin/x"),
        file("other", bytes(range(200))),
    ]
    path = build(work, layout, form)
    result = scan(path, ctx, Recorder())
    assert not result.blockers
    by_path = {e.path: e for e in result.entries}
    assert result.top_level == ["top", "other"]
    assert result.total_size == sum(len(e.data) for e in layout)
    assert result.small_files == {"top/product-info.json": info,
                                  "top/bin/x.desktop": b"[Desktop Entry]\n"}
    assert by_path["other"].head == bytes(range(64))
    assert by_path["top/bin/x"].head == builders.elf_header()
    assert by_path["top/bin/x"].mode == 0o755 and by_path["top/bin/x"].size == 64
    assert by_path["top/a/b/deep.desktop"].head is None     # depth 4
    assert by_path["top"].type == "dir" and by_path["top"].head is None
    link = by_path["top/link"]
    assert (link.type, link.target, link.size, link.head) == ("symlink", "bin/x", 0, None)


def test_scan_normalises_dot_slash_and_skips_the_root(work: Path, ctx: Context) -> None:
    path = make_tar(work, builders.POSTMAN, "gz", dot_slash=True)
    result = scan(path, ctx, Recorder())
    assert result.top_level == ["Postman"]
    assert all(not e.path.startswith(".") and not e.path.endswith("/")
               for e in result.entries)
    assert read_member(path, "Postman/app/Postman", 4) == b"\x7fELF"


@pytest.mark.parametrize("form", ["zstd", "zip"])
def test_read_member(form: str, work: Path, ctx: Context) -> None:
    path = build(work, [file("d/f", b"0123456789"), symlink("d/l", "f")], form)
    assert read_member(path, "d/f", 100) == b"0123456789"
    assert read_member(path, "d/f", 4) == b"0123"
    for name in ("d/l", "d", "missing"):
        with pytest.raises(InstallError):
            read_member(path, name, 100)


# Limits

def test_size_limit(work: Path, dest: Path, ctx: Context) -> None:
    path = make_tar(work, [file("a", os.urandom(600)), file("b", os.urandom(600))], "gz")
    small = replace(ctx, config=Config(max_archive_bytes=1000))
    assert codes(scan(path, small, Recorder())) == {"too-large"}
    with pytest.raises(InstallError, match="size limit"):
        extract(path, dest, empty_scan(), small, Recorder())
    assert [p.name for p in dest.iterdir()] == ["a"]


def test_free_space_is_measured_above_opt(
        work: Path, dest: Path, ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Path] = []

    def usage(folder):
        asked.append(Path(folder))
        return SimpleNamespace(free=2**30 + 10)

    monkeypatch.setattr(archive_io.shutil, "disk_usage", usage)
    path = make_zip(work, [file("a", os.urandom(100))])
    assert not ctx.paths.opt.exists()
    assert codes(scan(path, ctx, Recorder())) == {"no-space"}
    assert asked[0] == ctx.paths.home
    with pytest.raises(InstallError, match="free disk space"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("form", ["gz", "zip"])
def test_entry_limit_is_exact(
        form: str, work: Path, dest: Path, ctx: Context, low_limit: None) -> None:
    path = build(work, [file(f"f{n}") for n in range(builders.ENTRY_LIMIT)], form)
    assert not scan(path, ctx, Recorder()).blockers
    extract(path, dest, empty_scan(), ctx, Recorder())


# Bad archives are blockers, not exceptions

def test_truncated_archives(work: Path, dest: Path, ctx: Context) -> None:
    layout = [file("a", random.Random(1).randbytes(50_000))]
    for form in ("none", "gz", "xz", "bz2", "zstd", "zip"):
        whole = build(work, layout, form).read_bytes()
        for cut in (len(whole) // 2, 20):
            path = work / f"cut-{form}-{cut}"
            path.write_bytes(whole[:cut])
            assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}, (form, cut)


def test_damaged_gzip_checksum(work: Path, ctx: Context) -> None:
    path = make_tar(work, [file("a", b"x")], "gz")
    data = bytearray(path.read_bytes())
    data[-6] ^= 0xFF                # inside the stored CRC
    path.write_bytes(data)
    assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}


def test_damaged_header_in_the_middle(work: Path, ctx: Context) -> None:
    """tarfile alone would stop there and report a shorter, clean archive."""
    path = make_tar(work, [file("a", b"x"), file("b", b"y")], "none", dir_entries=False)
    data = bytearray(path.read_bytes())
    data[1024 + 148:1024 + 156] = b"garbage!"       # the second header's checksum
    path.write_bytes(data)
    assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}


def test_huge_long_name_header_is_refused(work: Path, ctx: Context) -> None:
    path = work / "long.tar.gz"
    with tarfile.open(path, "w:gz", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(tarfile.TarInfo("a/" * (2**20)))
    assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}


@pytest.mark.parametrize("content,code", [
    (b"", "empty-archive"),
    (b"not a tar after all" * 100, "corrupt-archive"),
    (b"\x1f\x8b\x08\x00 rubbish", "corrupt-archive"),
    (gzip.compress(b"plain text, no tar inside" * 100), "corrupt-archive"),
    (bytes(10240), "empty-archive"),
    (b"PK\x05\x06" + bytes(18), "empty-archive"),
    (b"PK\x03\x04 rubbish", "corrupt-archive"),
], ids=["zero-bytes", "text", "bad-gzip", "gzipped-text", "empty-tar", "empty-zip",
        "bad-zip"])
def test_bad_files(content: bytes, code: str, work: Path, dest: Path, ctx: Context) -> None:
    path = work / "bad"
    path.write_bytes(content)
    assert codes(scan(path, ctx, Recorder())) == {code}
    if code == "corrupt-archive":
        with pytest.raises(InstallError):
            extract(path, dest, empty_scan(), ctx, Recorder())


def patch_zip(path: Path, local_offset: int, central_offset: int, value: int) -> None:
    data = bytearray(path.read_bytes())
    struct.pack_into("<H", data, local_offset, value)
    struct.pack_into("<H", data, data.index(b"PK\x01\x02") + central_offset, value)
    path.write_bytes(data)


@pytest.mark.parametrize("offsets,value,code", [
    ((6, 8), 0x1, "encrypted"),
    ((8, 10), 99, "unsupported-compression"),
])
def test_zip_that_cannot_be_read(
        offsets, value: int, code: str, work: Path, dest: Path, ctx: Context) -> None:
    path = make_zip(work, [file("a", b"secret")])
    patch_zip(path, *offsets, value)
    assert codes(scan(path, ctx, Recorder())) == {code}
    with pytest.raises(InstallError):
        extract(path, dest, empty_scan(), ctx, Recorder())
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("name", ["a\nb", "x" * 5000])
def test_unsafe_names(name: str, work: Path, ctx: Context) -> None:
    path = make_tar(work, [file(name, b"x")], "gz", dir_entries=False)
    assert codes(scan(path, ctx, Recorder())) & {"path-control-chars", "path-too-long"}


@pytest.mark.parametrize("make", [
    lambda folder: folder / "missing",
    lambda folder: folder,
    lambda folder: os.mkfifo(folder / "fifo") or folder / "fifo",
], ids=["missing", "folder", "fifo"])
def test_unopenable_source(make, work: Path, ctx: Context) -> None:
    with pytest.raises(InstallError):
        scan(make(work), ctx, Recorder())


def test_extract_wants_an_empty_folder(work: Path, dest: Path, ctx: Context) -> None:
    path = make_tar(work, [file("a", b"x")])
    (dest / "old").write_bytes(b"old")
    with pytest.raises(InstallError, match="empty folder"):
        extract(path, dest, empty_scan(), ctx, Recorder())
    link = work / "to-dest"
    link.symlink_to(work / "nowhere")
    with pytest.raises(InstallError, match="empty folder"):
        extract(path, link, empty_scan(), ctx, Recorder())


# Cancel and progress

@pytest.mark.parametrize("form", ["gz", "zip"])
def test_cancel_before_anything(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    path = build(work, [file("a", b"x")], form)
    with pytest.raises(Cancelled):
        scan(path, ctx, Recorder(cancel=True))
    with pytest.raises(Cancelled):
        extract(path, dest, empty_scan(), ctx, Recorder(cancel=True))
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("form", ["none", "gz"])
@pytest.mark.parametrize("step", ["scan", "extract"])
def test_cancel_inside_a_large_tar_member(
        form: str, step: str, work: Path, dest: Path, ctx: Context) -> None:
    size = 6 * 2**20
    path = build(work, [file("big", random.Random(2).randbytes(size))], form)
    progress = Recorder(cancel_at=0.3)
    with pytest.raises(Cancelled):
        if step == "scan":
            scan(path, ctx, progress)
        else:
            extract(path, dest, empty_scan(), ctx, progress)
    assert progress.fractions[-1] < 0.9
    if step == "extract":
        assert 0 < (dest / "big").stat().st_size < size


def test_cancel_inside_one_read_of_many_empty_gzip_members(work: Path, ctx: Context) -> None:
    source = build(work, [elf_file("app/run")], "gz")
    with open(source, "ab") as out:
        out.write(gzip.compress(b"") * 50_000)

    class Halfway(Recorder):
        """Cancels where only a look below the decompressor can notice it."""

        def step(self, text: str, fraction: float | None = None) -> None:
            super().step(text, fraction)
            if fraction is not None and 0.2 < fraction < 0.8:
                self.stop = True

        def cancelled(self) -> bool:
            return getattr(self, "stop", False)

    with pytest.raises(Cancelled):
        scan(source, ctx, Halfway())


@pytest.mark.parametrize("form", ["none", "gz", "bz2", "xz", "zstd", "zip"])
def test_extract_checks_the_hash_of_the_file_it_read(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    source = build(work, [elf_file("app/run")], form)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    found = scan(source, ctx, Recorder())
    with pytest.raises(InstallError, match="changed since it was checked"):
        extract(source, dest, found, ctx, Recorder(), "0" * 64)
    again = work / "again"
    again.mkdir()
    extract(source, again, found, ctx, Recorder(), digest)
    assert (again / "app" / "run").exists()


def test_cancel_inside_a_large_zip_member(work: Path, dest: Path, ctx: Context) -> None:
    size = 6 * 2**20
    path = make_zip(work, [file("big", random.Random(2).randbytes(size))])

    class CancelOnceWriting(Recorder):
        def cancelled(self) -> bool:
            return (dest / "big").exists() and (dest / "big").stat().st_size > 0

    with pytest.raises(Cancelled):
        extract(path, dest, empty_scan(), ctx, CancelOnceWriting())
    assert (dest / "big").stat().st_size < size


# Sparse files

SPARSE_FORMATS = {
    "gnu": ["--format=gnu"],
    "pax-0.0": ["--format=posix", "--sparse-version=0.0"],
    "pax-0.1": ["--format=posix", "--sparse-version=0.1"],
    "pax-1.0": ["--format=posix", "--sparse-version=1.0"],
}
SEGMENTS = 40       # the old GNU format needs extra header blocks above 4


def sparse_tar(folder: Path, form: str) -> tuple[Path, bytes]:
    """A tar.gz made by GNU tar -S of one deep executable with many holes."""
    source = folder / "source"
    (source / "a/b/c").mkdir(parents=True)
    noise = random.Random(3)
    with (source / "a/b/c/prog").open("wb") as handle:
        for number in range(SEGMENTS):
            handle.seek(number * 32768)
            handle.write(builders.elf_header() if not number else noise.randbytes(4096))
        handle.truncate(SEGMENTS * 32768)
    (source / "a/b/c/prog").chmod(0o755)
    path = folder / "sparse.tar.gz"
    subprocess.run(["/usr/bin/tar", "-C", source, "-S", *SPARSE_FORMATS[form],
                    "-czf", path, "a"], check=True, capture_output=True, timeout=60)
    with tarfile.open(path) as archive:
        assert len(archive.getmember("a/b/c/prog").sparse) > 4, "tar stored no holes"
    return path, (source / "a/b/c/prog").read_bytes()


@pytest.mark.parametrize("form", SPARSE_FORMATS)
def test_sparse_files_from_gnu_tar_work(
        form: str, work: Path, dest: Path, ctx: Context) -> None:
    path, content = sparse_tar(work, form)
    result = scan(path, ctx, Recorder())
    assert result.blockers == []
    assert result.total_size == len(content)
    assert read_member(path, "a/b/c/prog", len(content)) == content
    extract(path, dest, result, ctx, Recorder())
    assert (dest / "a/b/c/prog").read_bytes() == content


@pytest.mark.parametrize("form", ["gnu", "pax-1.0"])
def test_a_long_sparse_map_is_refused(
        form: str, work: Path, dest: Path, ctx: Context,
        monkeypatch: pytest.MonkeyPatch) -> None:
    path, _ = sparse_tar(work, form)
    monkeypatch.setattr(archive_io, "_MAX_SPARSE_SEGMENTS", 10)
    assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}
    with pytest.raises(InstallError, match="sparse map"):
        extract(path, dest, empty_scan(), ctx, Recorder())


def test_a_sparse_map_of_many_thousand_segments_is_refused(work: Path, ctx: Context) -> None:
    count = 70_000
    data = f"{count}\n".encode() + b"0\n0\n" * count
    data += bytes(-len(data) % 512)
    info = tarfile.TarInfo("big")
    info.size = len(data)
    info.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0",
                        "GNU.sparse.realsize": "0"}
    path = work / "map.tar.gz"
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(info, io.BytesIO(data))
    assert codes(scan(path, ctx, Recorder())) == {"corrupt-archive"}


# The memory that names take

@pytest.mark.parametrize("layout", [
    [file(f"d{n}/" + "a/" * 40 + "f") for n in range(5)],          # parent folders
    [file(f"{n:02}" + "x" * 200) for n in range(40)],              # paths
    [symlink(f"l{n:02}", "y" * 200) for n in range(40)],           # link targets
    [file("\U0001f600" + "x" * 200)] * 10,                         # 4 bytes a character
], ids=["folders", "paths", "targets", "wide-repeated"])
@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_the_total_length_of_names_is_limited(
        layout, work: Path, ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    path = make_tar(work, layout, "gz", dir_entries=False)
    assert not scan(path, ctx, Recorder()).blockers
    monkeypatch.setattr(archive_io, "_MAX_NAME_BYTES", 6000)
    result = scan(path, ctx, Recorder())
    assert codes(result) == {"too-many-entries"}
    assert len(result.entries) < len(layout)        # the scan stopped


# Heads

@pytest.mark.parametrize("form", ["gz", "zip"])
def test_heads_of_deep_executables_come_with_a_scan(
        form: str, work: Path, ctx: Context) -> None:
    layout = [elf_file("a/b/c/d/e/prog"), file("a/b/c/d/e/data", b"data"),
              file("a/b/c/d/e/x.desktop", b"deep", 0o755)]
    result = scan(build(work, layout, form), ctx, Recorder())
    heads = {e.path.rpartition("/")[2]: e.head for e in result.entries if e.type == "file"}
    assert heads["prog"] == builders.elf_header()
    assert heads["data"] is None
    assert result.small_files == {}


# Zips made without Unix modes

def dos_zip(folder: Path, members: dict[str, bytes]) -> Path:
    path = folder / "dos.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 0
            info.external_attr = 0x20       # the DOS "archive" flag and no mode
            archive.writestr(info, data)
    return path


def test_zip_without_modes_makes_programs_executable(
        work: Path, dest: Path, ctx: Context) -> None:
    members = {"Game/Game.x86_64": builders.elf_header(), "Game/run.sh": b"#!/bin/sh\n",
               "Game/a/b/c/helper": builders.elf_header(), "Game/data.pak": b"data"}
    path = dos_zip(work, members)
    expected = {name: 0o644 if name.endswith(".pak") else 0o755 for name in members}
    result = scan(path, ctx, Recorder())
    assert result.blockers == []
    assert {e.path: e.mode for e in result.entries} == expected
    extract(path, dest, result, ctx, Recorder())
    assert {n: stat.S_IMODE((dest / n).stat().st_mode) for n in members} == expected


def test_a_stored_mode_without_the_executable_bit_is_kept(
        work: Path, dest: Path, ctx: Context) -> None:
    path = make_zip(work, [elf_file("prog", mode=0o644)])
    result = scan(path, ctx, Recorder())
    assert [e.mode for e in result.entries] == [0o644]
    extract(path, dest, result, ctx, Recorder())
    assert stat.S_IMODE((dest / "prog").stat().st_mode) == 0o644


# The memory that decompressing takes

def plain_tar(folder: Path) -> bytes:
    return make_tar(folder, [file("a", b"content")], "none").read_bytes()


def xz_asking_for(data: bytes, code: int) -> bytes:
    """data as xz, with the dictionary size in its block header replaced.

    code 28 is 64 MiB (what xz -9 writes), 36 is 1 GiB, 37 is 1.5 GiB.
    """
    packed = bytearray(lzma.compress(data, preset=0))
    assert packed[12:16] == b"\x02\x00\x21\x01"   # a 12 byte header with one LZMA2 filter
    packed[16] = code
    struct.pack_into("<I", packed, 20, zlib.crc32(packed[12:20]))
    return bytes(packed)


def scan_bytes(data: bytes, work: Path, ctx: Context) -> ScanResult:
    path = work / "archive.bin"
    path.write_bytes(data)
    return scan(path, ctx, Recorder())


@pytest.mark.parametrize("code,blockers", [
    (28, set()), (36, set()),
    (37, {"unsupported-compression"}), (40, {"unsupported-compression"}),
])
def test_xz_dictionary_limit(
        code: int, blockers: set[str], work: Path, dest: Path, ctx: Context) -> None:
    assert codes(scan_bytes(xz_asking_for(plain_tar(work), code), work, ctx)) == blockers
    if blockers:
        with pytest.raises(InstallError, match="too much memory"):
            extract(work / "archive.bin", dest, empty_scan(), ctx, Recorder())


@pytest.mark.parametrize("padding", [0, 4, 65536])
def test_xz_streams_and_padding(padding: int, work: Path, dest: Path, ctx: Context) -> None:
    tar = plain_tar(work)
    data = (lzma.compress(tar[:700]) + bytes(padding) + lzma.compress(tar[700:])
            + bytes(padding))
    result = scan_bytes(data, work, ctx)
    assert result.blockers == [] and [e.path for e in result.entries] == ["a"]
    extract(work / "archive.bin", dest, result, ctx, Recorder())
    assert (dest / "a").read_bytes() == b"content"


def test_xz_end_of_file(work: Path, ctx: Context) -> None:
    tar = plain_tar(work)
    assert not scan_bytes(lzma.compress(tar) + b"trailing rubbish", work, ctx).blockers
    second = lzma.compress(tar[700:])
    for bad in (second[:20], second[:-4], second[:6] + bytes(20)):
        data = lzma.compress(tar[:700]) + bad
        assert codes(scan_bytes(data, work, ctx)) == {"corrupt-archive"}


def zstd_with_window(data: bytes, log: int) -> bytes:
    """A frame of one raw block whose header asks for a window of 2**log bytes."""
    block = (len(data) << 3 | 1).to_bytes(3, "little")      # last block, raw
    return b"\x28\xb5\x2f\xfd\x00" + bytes([(log - 10) << 3]) + block + data


@pytest.mark.parametrize("log,blockers", [
    (30, set()), (31, {"unsupported-compression"}),
])
def test_zstd_window_limit(log: int, blockers: set[str], work: Path, ctx: Context) -> None:
    assert codes(scan_bytes(zstd_with_window(plain_tar(work), log), work, ctx)) == blockers


# Memory and time a crafted archive could take

def raw_header(kind: bytes, data: bytes, name: str = "x") -> bytes:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = len(data)
    return info.tobuf(tarfile.USTAR_FORMAT) + data + bytes(-len(data) % 512)


def pax_record(key: str, value: str) -> bytes:
    body = f" {key}={value}\n".encode()
    length = len(body) + 1
    while len(str(length)) + len(body) != length:
        length = len(str(length)) + len(body)
    return str(length).encode() + body


def raw_tar(*headers: bytes) -> bytes:
    return gzip.compress(b"".join(headers) + raw_header(tarfile.REGTYPE, b"hi", "file")
                         + bytes(1024))


def big_record(number: int, size: int = 30_000) -> bytes:
    return pax_record(f"key{number}", "v" * size)


@pytest.mark.parametrize("headers", [
    [raw_header(tarfile.XGLTYPE, big_record(n)) for n in range(3)],
    [raw_header(tarfile.XHDTYPE, pax_record("comment", "c"))] * 9,
    [raw_header(tarfile.XHDTYPE, big_record(n, 900_000)) for n in range(3)],
    [raw_header(tarfile.GNUTYPE_LONGNAME, b"name\0")] * 9,
    [raw_header(tarfile.GNUTYPE_LONGLINK, b"name\0")] * 9,
    [raw_header(tarfile.XHDTYPE, pax_record("comment", "c")),
     raw_header(tarfile.GNUTYPE_LONGNAME, b"name\0"),
     raw_header(tarfile.XGLTYPE, pax_record("comment", "c"))] * 3,
], ids=["global", "pax-count", "pax-bytes", "long-name", "long-link", "mixed"])
def test_extended_headers_are_bounded_together(
        headers: list[bytes], work: Path, ctx: Context) -> None:
    assert codes(scan_bytes(raw_tar(*headers), work, ctx)) == {"corrupt-archive"}


def test_global_headers_count_across_members(work: Path, ctx: Context) -> None:
    pairs = [raw_header(tarfile.XGLTYPE, big_record(n))
             + raw_header(tarfile.REGTYPE, b"", f"f{n}") for n in range(3)]
    assert codes(scan_bytes(raw_tar(*pairs), work, ctx)) == {"corrupt-archive"}


@pytest.mark.parametrize("form", [tarfile.GNU_FORMAT, tarfile.PAX_FORMAT])
def test_many_ordinary_extended_headers_are_fine(
        form: int, work: Path, dest: Path, ctx: Context) -> None:
    """Long names and links on every member, and one global header as git archive."""
    path = work / "long.tar.gz"
    long = "d" * 120
    with tarfile.open(path, "w:gz", format=form,
                      pax_headers={"comment": "0" * 40}) as tar:
        for number in range(40):
            builders._add_member(tar, f"{long}/{number}", tarfile.REGTYPE, data=b"x")
            builders._add_member(tar, f"{long}/{long}{number}", tarfile.SYMTYPE,
                                 target=f"../{long}/{number}")
    result = scan(path, ctx, Recorder())
    assert result.blockers == [] and len(result.entries) == 80
    extract(path, dest, result, ctx, Recorder())


@pytest.mark.parametrize("limit, value", [("MAX_ENTRIES", 5), ("_MAX_DIRECTORY_BYTES", 200)])
def test_a_zip_directory_is_bounded_while_it_is_read(
        limit: str, value: int, work: Path, ctx: Context,
        monkeypatch: pytest.MonkeyPatch) -> None:
    path = make_zip(work, [file(f"f{n}") for n in range(50)])
    made = []

    class Counted(zipfile.ZipInfo):
        def __init__(self, *args, **kwargs) -> None:
            made.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(zipfile, "ZipInfo", Counted)
    monkeypatch.setattr(archive_io, limit, value)
    assert codes(scan(path, ctx, Recorder())) == {"too-many-entries"}
    assert len(made) <= 6


def long_link_chains(count: int) -> list:
    """Links with long targets that lead through each other."""
    around = "x/../" * 700
    layout = [directory("x"), file("end")]
    for number in range(count):
        target = "end" if number % 30 == 0 else f"l{number - 1}"
        layout.append(symlink(f"l{number}", around + target))
    return layout


def test_the_work_of_following_links_is_limited(work: Path, ctx: Context) -> None:
    path = make_tar(work, long_link_chains(600), "gz", dir_entries=False)
    assert codes(scan(path, ctx, Recorder())) == {"too-many-entries"}


def test_hard_links_to_deep_files_count_as_work(
        work: Path, ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    deep = "a/" * 50 + "file"
    path = make_tar(work, [file(deep), hardlink("one", deep), hardlink("two", "one")],
                    "gz", dir_entries=False)
    assert scan(path, ctx, Recorder()).blockers == []
    monkeypatch.setattr(archive_io, "_MAX_LINK_WORK", 1000)
    assert codes(scan(path, ctx, Recorder())) == {"too-many-entries"}


def test_thousands_of_ordinary_links_are_fine(work: Path, ctx: Context) -> None:
    package = "app/lib/node_modules/.store/package/node_modules"
    layout = [file(f"{package}/real/index.js")]
    layout += [symlink(f"{package}/dep{n}/index.js", "../real/index.js")
               for n in range(5000)]
    assert scan(make_tar(work, layout, "gz"), ctx, Recorder()).blockers == []


@pytest.mark.parametrize("form", ["gz", "zip"])
def test_read_member_can_be_cancelled(form: str, work: Path) -> None:
    path = build(work, [file("a", b"data")], form)
    progress = Recorder()
    assert read_member(path, "a", 10, progress=progress) == b"data"
    assert progress.fractions == []     # reading a member reports no steps
    with pytest.raises(Cancelled):
        read_member(path, "a", 10, progress=Recorder(cancel=True))
