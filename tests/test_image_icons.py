"""Icons that are neither PNG nor SVG are converted in a child process, or refused."""

from __future__ import annotations

import gzip
import os
import struct
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QColor, QImage, QImageWriter

from app_installer.icon_render import (
    MAX_ICON_BYTES, OTHER_SUFFIXES, RENDER_TIMEOUT, is_icon, usable_icon,
)
from app_installer.system import RunError, RunResult, SubprocessRunner

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"/>'
GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\x00\x00\x00\x00\x00,"
       b"\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def encoded(kind: str, width: int, height: int, color: str = "#ff0000") -> bytes:
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QImageWriter(buffer, QByteArray(kind.encode()))
    assert writer.write(image), writer.errorString()
    return bytes(data.data())


def ico(*pngs: tuple[int, bytes]) -> bytes:
    offset = 6 + 16 * len(pngs)
    head, body = struct.pack("<HHH", 0, 1, len(pngs)), b""
    for side, png in pngs:
        head += struct.pack("<BBBBHHII", side % 256, side % 256, 0, 0, 1, 32, len(png),
                            offset + len(body))
        body += png
    return head + body


def convert(data: bytes) -> QImage | None:
    result = usable_icon(data, SubprocessRunner())
    if result is None:
        return None
    assert result[1] == "png" and result[0].startswith(PNG_MAGIC)
    return QImage.fromData(result[0], "PNG")


@pytest.mark.parametrize("kind", ["ico", "icns", "webp", "tiff", "xpm", "bmp", "jpeg"])
def test_formats_are_converted(kind: str) -> None:
    data = encoded(kind, 64, 64)
    assert is_icon(data)
    image = convert(data)
    assert image is not None and (image.width(), image.height()) == (64, 64)
    color = image.pixelColor(30, 30)
    assert color.red() > 240 and color.green() < 15 and color.blue() < 15


def test_gif() -> None:
    image = convert(GIF)
    assert image is not None and image.pixelColor(0, 0).name() == "#ff0000"


def test_the_largest_image_of_an_ico_is_used() -> None:
    sizes = [(16, "#0000ff"), (256, "#ff0000"), (48, "#00ff00")]
    image = convert(ico(*((side, encoded("png", side, side, color)) for side, color in sizes)))
    assert image is not None and image.width() == 256
    assert image.pixelColor(9, 9).name() == "#ff0000"


def test_a_broken_image_in_an_ico_does_not_hide_the_others() -> None:
    image = convert(ico((256, PNG_MAGIC + b"junk"), (32, encoded("png", 32, 32))))
    assert image is not None and image.width() == 32


def test_large_images_are_scaled_down_and_keep_their_shape() -> None:
    image = convert(encoded("jpeg", 2000, 1000))
    assert image is not None and (image.width(), image.height()) == (512, 256)


def test_transparency_is_kept() -> None:
    image = convert(encoded("webp", 20, 20, "#00ffffff"))
    assert image is not None and image.pixelColor(5, 5).alpha() == 0


def test_png_and_svg_are_passed_on(fake_runner) -> None:
    png = PNG_MAGIC + b"rest"
    assert usable_icon(png, fake_runner) == (png, "png")
    assert usable_icon(SVG, fake_runner) == (SVG, "svg")
    assert usable_icon(gzip.compress(SVG), fake_runner) == (SVG, "svg")
    assert fake_runner.calls == []


def test_how_the_child_is_started(fake_runner) -> None:
    fake_runner.script(Path(sys.executable).name, RunResult(0, PNG_MAGIC, b""))
    assert usable_icon(GIF, fake_runner) == (PNG_MAGIC, "png")
    (call,) = fake_runner.calls
    program, isolated, script, kind = call.argv
    assert (program, isolated, kind) == (sys.executable, "-I", "gif")
    assert os.path.isabs(script) and Path(script).is_file()
    assert call.stdin == GIF and call.timeout == RENDER_TIMEOUT
    assert call.max_output <= 2 * 2**20


@pytest.mark.parametrize("reply", [
    RunResult(1, PNG_MAGIC, b""), RunResult(-9, b"", b""), RunResult(0, b"GIF89a", b""),
    RunError("timed out"),
])
def test_any_failure_of_the_child_is_none(fake_runner, reply) -> None:
    fake_runner.script(Path(sys.executable).name, reply)
    assert usable_icon(GIF, fake_runner) is None


@pytest.mark.parametrize("data", [
    b"", b"text", b"%PDF-1.7", b"%!PS-Adobe-3.0 EPSF-3.0", b"8BPS\0\1", b"MZ",
    b"\0\0\2\0\1\0", b"RIFF\0\0\0\0WAVE", GIF + b"\0" * MAX_ICON_BYTES,
    gzip.compress(GIF), gzip.compress(gzip.compress(SVG)), gzip.compress(SVG)[:-9],
    b"\x1f\x8bjunk", gzip.compress(SVG + b" " * MAX_ICON_BYTES),
], ids=["empty", "text", "pdf", "eps", "psd", "exe", "cursor", "wav", "too-large",
        "zipped-gif", "zipped-twice", "cut-off-svgz", "broken-svgz", "svgz-bomb"])
def test_other_content_never_reaches_a_decoder(fake_runner, data: bytes) -> None:
    assert usable_icon(data, fake_runner) is None
    assert fake_runner.calls == []


def _huge_bmp() -> bytes:
    return (b"BM" + struct.pack("<IHHI", 54, 0, 0, 54)
            + struct.pack("<IiiHHIIiiII", 40, 60000, 60000, 1, 32, 0, 0, 0, 0, 0, 0))


@pytest.mark.parametrize("data", [
    _huge_bmp(),
    b"GIF89a\xff\xff\xff\xff\x80\0\0" + GIF[13:],
    encoded("webp", 40, 40)[:30],
    encoded("icns", 64, 64)[:40],
    struct.pack("<HHH", 0, 1, 65535) + b"\0" * 100,
    b"/* XPM */\nstatic char *x[] = {\n\"60000 60000 2 1\",\n\"a c red\",\n\"b c blue\"};",
], ids=["bmp-60000px", "gif-65535px", "cut-off-webp", "cut-off-icns", "ico-65535-images",
        "xpm-60000px"])
def test_broken_and_huge_images_are_refused_quickly(data: bytes) -> None:
    started = time.monotonic()
    assert convert(data) is None
    assert time.monotonic() - started < RENDER_TIMEOUT + 2


def test_suffixes_are_lower_case_and_leave_out_png_and_svg() -> None:
    assert all(s == s.lower() and s.startswith(".") for s in OTHER_SUFFIXES)
    assert not {".png", ".svg"} & set(OTHER_SUFFIXES)


def _dib(side: int, bits: int, colors: list[int]) -> bytes:
    """An ICO image; its pixels run through colors (indexes when bits is 4)."""
    head = struct.pack("<IiiHHIIiiII", 40, side, side * 2, 1, bits, 0, 0, 0, 0, 0, 0)
    pixels = [colors[i % len(colors)] for i in range(side * side)]
    if bits == 32:
        body = struct.pack(f"<{side * side}I", *pixels)
    else:
        body = struct.pack("<16I", *(i * 0x110000 for i in range(16)))
        body += bytes(a << 4 | c for a, c in zip(pixels[::2], pixels[1::2]))
    return head + body + bytes(side * side // 8)


@pytest.mark.parametrize("low_first", [True, False])
def test_of_equal_sizes_the_one_with_more_colours_is_used(low_first: bool) -> None:
    low = _dib(32, 4, [0, 15])
    high = _dib(32, 32, [0xFF000000 | i for i in range(1, 200)])    # shades of blue
    images = [(32, low), (32, high)] if low_first else [(32, high), (32, low)]
    image = convert(ico(*images))
    assert image is not None
    assert {image.pixelColor(x, 9).red() for x in range(32)} == {0}
