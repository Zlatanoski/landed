"""Tests for handlers/appimage_reader.py on built AppImages, with the real
unsquashfs and bwrap."""

from __future__ import annotations

import dataclasses
import os
import shutil
from pathlib import Path

import builders as b
import pytest

from app_installer.handlers import appimage_reader as reader
from app_installer.handlers.base import Context
from app_installer.system import RunError, RunResult, SubprocessRunner

REAL_APPIMAGES = "APP_INSTALLER_REAL_APPIMAGES"

DESKTOP = """[Desktop Entry]
Type=Application
Name=Demo App
Exec=AppRun --flag "two words" %U
Icon=demo
StartupWMClass=DemoWM
MimeType=x-scheme-handler/demo;
"""


class RecordingRunner(SubprocessRunner):
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], float | None]] = []

    def run(self, argv, *, timeout, **kwargs):
        self.calls.append((list(argv), timeout))
        return super().run(argv, timeout=timeout, **kwargs)


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


@pytest.fixture
def ctx(ctx: Context, runner: RecordingRunner) -> Context:
    return dataclasses.replace(ctx, runner=runner)


def build(tmp_path: Path, layout: b.Layout, **kwargs) -> Path:
    return b.make_appimage_from_layout(tmp_path, layout, **kwargs)


def app(*extra: b.Entry, desktop: str = DESKTOP) -> b.Layout:
    return [b.file("demo.desktop", desktop.encode()), *extra]


def cats(runner: RecordingRunner) -> list[str]:
    """The paths inside the image that were read."""
    return [argv[-1] for argv, _ in runner.calls if "-cat" in argv]


# Normal files

def test_reads_metadata_through_root_links(tmp_path: Path, ctx: Context) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES, version="1.2.3")
    before = path.stat()

    meta = reader.read_metadata(path, ctx)

    assert meta is not None
    assert meta.entry.name == "Demo App"
    assert meta.entry.version == "1.2.3"
    assert meta.entry.args == ["--flag", "two words", "%U"]
    assert meta.entry.startup_wm_class == "DemoWM"
    assert meta.entry.mime_types == ["x-scheme-handler/demo"]
    assert (meta.icon_bytes, meta.icon_ext) == (b.PNG_BYTES, "png")
    assert meta.notices == []
    after = path.stat()
    assert (after.st_mode, after.st_mtime_ns, after.st_size) == (
        before.st_mode, before.st_mtime_ns, before.st_size)


@pytest.mark.parametrize("compression", ["gzip", "zstd"])
def test_reads_svg_icon_and_regular_files(tmp_path: Path, ctx: Context,
                                          compression: str) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.SVG_BYTES, root_links=False,
                           compression=compression)

    meta = reader.read_metadata(path, ctx)

    assert meta is not None
    assert (meta.icon_bytes, meta.icon_ext) == (b.SVG_BYTES, "svg")


def test_commands_are_sandboxed_with_limits(tmp_path: Path, ctx: Context,
                                            runner: RecordingRunner) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES)
    link = tmp_path / "-link.AppImage"
    link.symlink_to(path)

    assert reader.read_metadata(link, ctx) is not None

    real = os.path.realpath(path)
    prefix = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/", "/",
              "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", real, real,
              "/usr/bin/unsquashfs"]
    assert len(runner.calls) == 3   # listing, desktop entry, icon
    for argv, timeout in runner.calls:
        assert argv[:len(prefix)] == prefix
        assert argv[argv.index("-o") + 1] == "64"
        assert timeout == (15 if "-cat" in argv else 30)


def test_without_bwrap_reads_unwrapped_and_warns(
        tmp_path: Path, ctx: Context, runner: RecordingRunner,
        monkeypatch: pytest.MonkeyPatch) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES)
    monkeypatch.setattr(reader, "BWRAP", str(tmp_path / "bwrap"))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None
    assert meta.icon_bytes == b.PNG_BYTES
    assert [n.code for n in meta.notices] == ["unsandboxed-read"]
    assert {argv[0] for argv, _ in runner.calls} == {"/usr/bin/unsquashfs"}


def test_first_desktop_file_by_name(tmp_path: Path, ctx: Context) -> None:
    other = DESKTOP.replace("Demo App", "Other")
    path = build(tmp_path, [
        b.file("zzz.desktop", other.encode()),
        b.file("aaa.desktop", DESKTOP.encode()),
        b.file("usr/share/applications/000.desktop", other.encode()),
    ])

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.entry.name == "Demo App"
    assert meta.launcher_name == "aaa.desktop"


# Icons

@pytest.mark.parametrize("location", [
    "demo.svg",
    "demo.png",
    "usr/share/icons/hicolor/scalable/apps/demo.svg",
    "usr/share/icons/hicolor/512x512/apps/demo.png",
    "usr/share/icons/hicolor/256x256/apps/demo.png",
    "usr/share/icons/hicolor/128x128/apps/demo.png",
])
def test_icon_fallbacks(tmp_path: Path, ctx: Context, location: str) -> None:
    data = b.SVG_BYTES if location.endswith("svg") else b.PNG_BYTES
    meta = reader.read_metadata(build(tmp_path, app(b.file(location, data))), ctx)

    assert meta is not None
    assert (meta.icon_bytes, meta.icon_ext) == (data, location[-3:])


def test_icon_fallback_order(tmp_path: Path, ctx: Context) -> None:
    small = b.make_png(16)
    path = build(tmp_path, app(
        b.file("usr/share/icons/hicolor/128x128/apps/demo.png", small),
        b.file("usr/share/icons/hicolor/512x512/apps/demo.png", b.make_png(512)),
        b.file("demo.png", b.PNG_BYTES),
    ))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


@pytest.mark.parametrize("value", ["demo.png", "/usr/share/pixmaps/demo.svg", "../../demo"])
def test_icon_value_is_reduced_to_its_name(tmp_path: Path, ctx: Context, value: str) -> None:
    desktop = DESKTOP.replace("Icon=demo", f"Icon={value}")
    path = build(tmp_path, app(b.file("demo.png", b.PNG_BYTES), desktop=desktop))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


def test_oversized_icon_is_never_read(tmp_path: Path, ctx: Context,
                                      runner: RecordingRunner) -> None:
    big = b.PNG_BYTES + bytes(reader.MAX_ICON_BYTES)
    path = b.make_appimage(tmp_path, DESKTOP, big)

    meta = reader.read_metadata(path, ctx)

    assert meta is not None
    assert meta.entry.name == "Demo App"
    assert (meta.icon_bytes, meta.icon_ext) == (None, None)
    assert cats(runner) == ["/usr/share/applications/app.desktop"]


def test_icon_at_the_cap_is_accepted(tmp_path: Path, ctx: Context) -> None:
    data = b.PNG_BYTES.ljust(reader.MAX_ICON_BYTES, b"\x00")
    meta = reader.read_metadata(b.make_appimage(tmp_path, DESKTOP, data), ctx)

    assert meta is not None and meta.icon_bytes == data


@pytest.mark.parametrize("bad", [
    b"GIF89a not an icon",
    b"",
    b"\x89PNG" + bytes(reader.MAX_ICON_BYTES),
])
def test_unusable_icon_falls_through(tmp_path: Path, ctx: Context, bad: bytes) -> None:
    path = build(tmp_path, app(b.file(".DirIcon", bad), b.file("demo.png", b.PNG_BYTES)))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


def test_oversized_desktop_entry_is_refused(tmp_path: Path, ctx: Context,
                                            runner: RecordingRunner) -> None:
    desktop = DESKTOP + "#" * (64 * 1024)
    assert reader.read_metadata(build(tmp_path, app(desktop=desktop)), ctx) is None
    assert cats(runner) == []


# Links

def test_link_chain_through_linked_folder(tmp_path: Path, ctx: Context) -> None:
    path = build(tmp_path, app(
        b.symlink(".DirIcon", "icons/current"),
        b.symlink("icons", "usr/share/pics"),
        b.symlink("usr/share/pics/current", "../real/./x.png"),
        b.file("usr/share/real/x.png", b.PNG_BYTES),
    ))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


@pytest.mark.parametrize("hops, found", [(8, True), (9, False)])
def test_link_hop_limit(tmp_path: Path, ctx: Context, hops: int, found: bool) -> None:
    links = [b.symlink(".DirIcon" if i == 0 else f"l{i}", f"l{i + 1}") for i in range(hops)]
    path = build(tmp_path, app(*links, b.file(f"l{hops}", b.PNG_BYTES)))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None
    assert meta.icon_bytes == (b.PNG_BYTES if found else None)


@pytest.mark.parametrize("links", [
    [b.symlink(".DirIcon", ".DirIcon")],
    [b.symlink(".DirIcon", "a"), b.symlink("a", "b"), b.symlink("b", "a")],
    [b.symlink(".DirIcon", "d/x"), b.symlink("d", "d/d")],
    [b.symlink(".DirIcon", "/real.png")],
    [b.symlink(".DirIcon", "../real.png")],
    [b.symlink(".DirIcon", "missing")],
], ids=["self", "cycle", "growing", "absolute", "above-root", "dangling"])
def test_bad_icon_links_are_refused(tmp_path: Path, ctx: Context, links: b.Layout,
                                    runner: RecordingRunner) -> None:
    path = build(tmp_path, app(*links, b.file("real.png", b.PNG_BYTES)))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.entry.name == "Demo App"
    assert meta.icon_bytes is None
    assert cats(runner) == ["/demo.desktop"]


@pytest.mark.parametrize("target", ["demo.desktop", "/etc/hostname", "/real.desktop"])
def test_bad_desktop_link_returns_none(tmp_path: Path, ctx: Context, target: str) -> None:
    path = build(tmp_path, [b.symlink("demo.desktop", target),
                            b.file("real.desktop.bak", DESKTOP.encode())])

    assert reader.read_metadata(path, ctx) is None


# Hostile names

@pytest.mark.parametrize("name, decoy", [
    ("ic*n", "icon"), ("ic?n", "icon"), ("ic[o]n", "icon"), ("ic\\on", "icon"),
    ("-n", "x"), ("a -> b", "a"), ("sp ace ", "sp"),
])
def test_odd_names_are_read_literally(tmp_path: Path, ctx: Context,
                                      name: str, decoy: str) -> None:
    path = build(tmp_path, app(
        b.symlink(".DirIcon", f"dir/{name}"),
        b.file(f"dir/{name}", b.PNG_BYTES),
        b.file(f"dir/{decoy}", b.make_png(8)),
    ))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


def test_wildcard_desktop_file_name(tmp_path: Path, ctx: Context) -> None:
    path = build(tmp_path, [
        b.file("*.desktop", DESKTOP.encode()),
        b.file("b.desktop", DESKTOP.replace("Demo App", "Other").encode()),
    ])

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.entry.name == "Demo App"


FAKE = "-rw-r--r-- 0/0 5 2026-01-01 00:00 "


@pytest.mark.parametrize("trick", [
    b.symlink("evil", f"x\n{FAKE}/.DirIcon"),
    # A folder name with a newline; the "/" of "0/0" is a real folder level.
    b.file(f"evil\n{FAKE}/.DirIcon", b"xx"),
], ids=["link-target", "file-name"])
def test_newline_cannot_replace_a_real_entry(tmp_path: Path, ctx: Context,
                                             trick: b.Entry) -> None:
    path = build(tmp_path, app(
        b.file(".DirIcon", b.PNG_BYTES), trick, b.file("demo.png", b.make_png(8))))

    meta = reader.read_metadata(path, ctx)

    # .DirIcon is now listed twice, so it is not trusted; the fallback is used.
    assert meta is not None and meta.entry.name == "Demo App"
    assert meta.icon_bytes == b.make_png(8)


def test_newline_cannot_invent_a_usable_entry(tmp_path: Path, ctx: Context) -> None:
    fake = "-rw-r--r-- 0/0 9999 2026-01-01 00:00 /.DirIcon"
    path = build(tmp_path, app(b.symlink("evil", f"x\n{fake}")))

    meta = reader.read_metadata(path, ctx)

    assert meta is not None and meta.entry.name == "Demo App"
    assert meta.icon_bytes is None


def test_parse_listing_leaves_out_doubtful_entries() -> None:
    head = b"-rw-r--r-- 0/0 3 2026-01-01 00:00 "
    folder = b"drwxr-xr-x 0/0 3 2026-01-01 00:00 "
    link = b"lrwxrwxrwx 0/0 6 2026-01-01 00:00 "
    output = b"\n".join([
        folder,
        head + b"/cut",
        b"rest of the name",
        head + b"/twice",
        head + b"/twice",
        head + b"/no/parent",
        folder + b"/d",
        head + b"/d/..",
        head + b"/ok -> not a link",
        link + b"/a -> b -> x -> y",
        link + b"/short -> ab",
        b"crw-r--r-- 0/0 1,  3 2026-01-01 00:00 /dev",
    ]) + b"\n"

    items = reader._parse_listing(output)

    assert sorted(items) == ["a -> b", "d", "dev", "ok -> not a link"]
    assert items["a -> b"].target == "x -> y"


# Files that cannot be read

def test_dwarfs_like_and_type1_return_none(tmp_path: Path, ctx: Context,
                                           runner: RecordingRunner) -> None:
    assert reader.read_metadata(b.make_dwarfs_like_appimage(tmp_path), ctx) is None
    assert reader.read_metadata(b.make_type1_appimage(tmp_path), ctx) is None
    assert runner.calls == []


def test_other_unreadable_inputs_return_none(tmp_path: Path, ctx: Context) -> None:
    header = b.elf_header(ident_extra=b"AI\x02")
    broken = tmp_path / "broken"
    broken.write_bytes(header + b"hsqs" + bytes(200))
    short = tmp_path / "short"
    short.write_bytes(header)
    absurd = tmp_path / "absurd"
    # e_shoff = 2**63 puts the claimed end of the ELF part far beyond the file.
    absurd.write_bytes(header[:40] + (2**63).to_bytes(8, "little") + header[48:])
    for path in (broken, short, absurd, tmp_path / "missing", tmp_path):
        assert reader.read_metadata(path, ctx) is None, path


def test_no_desktop_file_returns_none(tmp_path: Path, ctx: Context) -> None:
    assert reader.read_metadata(build(tmp_path, [b.file(".DirIcon", b.PNG_BYTES)]), ctx) is None


@pytest.mark.parametrize("failure", [
    RunError("timed out"), RunResult(1, b"", b"error"), RunResult(0, b"", b""),
])
def test_failed_listing_returns_none(tmp_path: Path, ctx: Context, fake_runner,
                                     failure: object) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES)
    fake_runner.script("bwrap", failure)

    assert reader.read_metadata(path, dataclasses.replace(ctx, runner=fake_runner)) is None


def test_read_is_judged_by_its_length(tmp_path: Path, ctx: Context, fake_runner) -> None:
    path = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES)
    data = DESKTOP.encode()
    listing = (b"drwxr-xr-x 0/0 3 2026-01-01 00:00 \n"
               b"-rw-r--r-- 0/0 %d 2026-01-01 00:00 /a.desktop\n" % len(data))
    fake = dataclasses.replace(ctx, runner=fake_runner)

    # A non-zero exit with the full content is a mere warning.
    fake_runner.script("bwrap", RunResult(1, listing, b"warning"), RunResult(1, data, b""))
    meta = reader.read_metadata(path, fake)
    assert meta is not None and meta.entry.name == "Demo App"

    # A short read is refused even with a zero exit code.
    fake_runner.script("bwrap", RunResult(0, listing, b""), RunResult(0, data[:-1], b""))
    assert reader.read_metadata(path, fake) is None


# Opt-in: real files, read only

@pytest.mark.skipif(not os.environ.get(REAL_APPIMAGES),
                    reason=f"set {REAL_APPIMAGES} to {os.pathsep!r}-separated file paths")
def test_real_appimages(ctx: Context) -> None:
    for text in filter(None, os.environ[REAL_APPIMAGES].split(os.pathsep)):
        path = Path(text)
        before = path.stat()

        meta = reader.read_metadata(path, ctx)

        assert meta is not None, path
        entry = meta.entry
        print(f"\n{path}\n  offset: {reader._image_offset(str(path))}"
              f"\n  name: {entry.name!r}  version: {entry.version!r}"
              f"\n  args: {entry.args}  wm class: {entry.startup_wm_class!r}"
              f"\n  icon name: {entry.icon!r}  mime types: {entry.mime_types}"
              f"\n  icon: {meta.icon_ext}, {len(meta.icon_bytes or b'')} bytes"
              + (f", {int.from_bytes(meta.icon_bytes[16:20])}x"
                 f"{int.from_bytes(meta.icon_bytes[20:24])}" if meta.icon_ext == "png" else "")
              + f"\n  notices: {[n.code for n in meta.notices]}")
        assert entry.name and meta.icon_bytes, path
        after = path.stat()
        assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)


@pytest.mark.parametrize("location", [
    ".DirIcon", "demo.xpm", "demo.ico", "usr/share/icons/hicolor/256x256/apps/demo.webp",
])
def test_other_icon_formats_are_converted(tmp_path: Path, ctx: Context, location: str) -> None:
    xpm = b'/* XPM */\nstatic char *x[] = {\n"2 1 1 1",\n"a c red",\n"aa"};\n'
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.encode()), b.file(location, xpm)])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_ext == "png"
    assert meta.icon_bytes is not None and meta.icon_bytes.startswith(b"\x89PNG")


def _xpm(side: int) -> bytes:
    rows = ",\n".join(['"' + "a" * side + '"'] * side)
    return f'/* XPM */\nstatic char *x[] = {{\n"{side} {side} 1 1",\n"a c red",\n{rows}}};\n'.encode()


@pytest.mark.parametrize("small", [".DirIcon", "demo.svg", "demo.xpm"])
def test_a_png_wins_over_what_needs_converting(tmp_path: Path, ctx: Context, small: str) -> None:
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.encode()), b.file(small, _xpm(16)),
        b.file("usr/share/icons/hicolor/128x128/apps/demo.png", b.PNG_BYTES)])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


def test_the_largest_converted_icon_is_used(tmp_path: Path, ctx: Context) -> None:
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.encode()), b.file(".DirIcon", _xpm(16)),
        b.file("demo.xpm", _xpm(64))])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes is not None
    assert int.from_bytes(meta.icon_bytes[16:20], "big") == 64


def test_an_icon_name_may_end_like_an_image(tmp_path: Path, ctx: Context) -> None:
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.replace("Icon=demo", "Icon=foo.ico").encode()),
        b.file("foo.ico.png", b.PNG_BYTES)])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


@pytest.mark.parametrize("linked", [True, False])
def test_conversions_are_limited(tmp_path: Path, ctx: Context, monkeypatch, linked: bool) -> None:
    tries: list[bytes] = []
    monkeypatch.setattr(reader, "usable_icon", lambda data, runner: tries.append(data))
    paths = [".DirIcon", *reader._icon_paths("demo", (".svg", ".png", *reader.OTHER_SUFFIXES))]
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.encode()), b.file("b", _xpm(16)),
        *(b.symlink(p, "../" * p.count("/") + "b") if linked else b.file(p, _xpm(16))
          for p in paths)])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes is None
    assert len(tries) == (1 if linked else 3)


@pytest.mark.parametrize("icon, small, content", [
    ("foo.gif", "foo.png", b.make_png(16)),
    ("foo", ".DirIcon", b"\n<?xml version='1.0'?><svg/>"),
])
def test_what_was_found_before_other_formats_still_wins(
        tmp_path: Path, ctx: Context, icon: str, small: str, content: bytes) -> None:
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.replace("Icon=demo", f"Icon={icon}").encode()),
        b.file(small, content), b.file(f"{icon}.png", b.PNG_BYTES)])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes == b.PNG_BYTES


def test_junk_and_small_icons_do_not_hide_a_good_one(tmp_path: Path, ctx: Context) -> None:
    path = b.make_appimage_from_layout(tmp_path, [
        b.file("app.desktop", DESKTOP.encode()), b.file(".DirIcon", b"\xff\xd8\xffbroken"),
        b.file("demo.png", _xpm(16)), b.file("demo.svgz", b"junk"), b.file("demo.icns", b"junk2"),
        b.file("demo.ico", b"junk3"), b.file("demo.webp", _xpm(64))])
    meta = reader.read_metadata(path, ctx)
    assert meta is not None and meta.icon_bytes is not None
    assert int.from_bytes(meta.icon_bytes[16:20], "big") == 64


# Whether the image is all there

def test_the_state_of_the_image(tmp_path: Path) -> None:
    whole = b.make_appimage(tmp_path, DESKTOP, b.PNG_BYTES).read_bytes()
    start = b.ELF_SIZE
    used = int.from_bytes(whole[start + 40:start + 48], "little")
    far = b.elf_header(ident_extra=b"AI\x02")
    far = far[:40] + (10**6).to_bytes(8, "little") + far[48:]     # its sections are missing
    file = tmp_path / "file"
    for data, state in [
            (whole, "whole"), (whole + b"signature", "whole"), (whole[:start + used], "whole"),
            (whole[:start + used - 1], "cut"), (whole[:start + 47], "cut"),
            (whole[:start + 10], "cut"), (whole[:start], "cut"), (far + whole[start:], "cut"),
            (whole[:start] + b"DWARFS" + bytes(99), "unknown"),
            (whole[:start] + bytes(99), "none"), (whole[:20], "none")]:
        file.write_bytes(data)
        assert reader.image_state(file) == state, (len(data), state)
