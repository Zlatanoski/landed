"""Icons are untrusted: only PNG is ever decoded in the app's own process.

QtSvg can spend minutes on a tiny file and opens the files an SVG names, so it
runs in a child process (svg_child.py) with time and memory limits, which first
refuses SVGs that refer to anything outside themselves. That check parses the XML,
which a small file can make just as costly, so it is not done here. The other image
formats are turned into PNG, also in a child process (image_child.py). No Qt is
imported here.
"""

from __future__ import annotations

import sys
import zlib
from pathlib import Path
from typing import Literal

from app_installer.system import RunError, Runner

MAX_ICON_BYTES = 5 * 2**20
RENDER_TIMEOUT = 3.0
_MAX_OUTPUT = 2**20
_MAX_IMAGE_OUTPUT = 2 * 2**20      # a PNG of 512x512 pixels, however noisy
_CHILD = Path(__file__).resolve().parent / "svg_child.py"
_IMAGE_CHILD = _CHILD.with_name("image_child.py")
# Icon files other than .svg and .png, the likeliest good icon first.
OTHER_SUFFIXES = (".svgz", ".icns", ".ico", ".webp", ".avif", ".tiff", ".tif", ".xpm",
                  ".bmp", ".gif", ".jpeg", ".jpg")
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_GZIP = b"\x1f\x8b"
_IMAGE_STARTS = (
    (b"\0\0\1\0", "ico"), (b"icns", "icns"), (b"GIF87a", "gif"), (b"GIF89a", "gif"),
    (_JPEG, "jpeg"), (b"BM", "bmp"), (b"II*\0", "tiff"), (b"MM\0*", "tiff"),
)


def render_svg(data: bytes, runner: Runner) -> bytes | None:
    """The SVG as a PNG of display size, or None if it cannot be rendered safely."""
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    try:
        result = runner.run([sys.executable, "-I", str(_CHILD)], timeout=RENDER_TIMEOUT,
                            stdin=data, max_output=_MAX_OUTPUT)
    except (RunError, OSError):
        return None
    if result.code != 0 or not result.stdout.startswith(_PNG):
        return None
    return result.stdout


def is_svg(data: bytes) -> bool:
    return data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith((b"<svg", b"<?xml"))


def is_icon(data: bytes) -> bool:
    """Whether usable_icon knows the format; the content may still be broken."""
    return data.startswith((_PNG, _GZIP)) or is_svg(data) or _image_format(data) is not None


def usable_icon(data: bytes, runner: Runner) -> tuple[bytes, Literal["png", "svg"]] | None:
    """The icon as a PNG or SVG, the only kinds that are installed.

    PNG and SVG come back as they are, unchecked. Anything else is recognised by
    its content, whatever its name, and converted; None if that is not possible.
    """
    if not data or len(data) > MAX_ICON_BYTES:
        return None
    if data.startswith(_GZIP):
        unpacked = _unpack(data)
        return (unpacked, "svg") if unpacked is not None and is_svg(unpacked) else None
    if data.startswith(_PNG):
        return data, "png"
    if is_svg(data):
        return data, "svg"
    kind = _image_format(data)
    if kind is None:
        return None
    try:
        result = runner.run([sys.executable, "-I", str(_IMAGE_CHILD), kind],
                            timeout=RENDER_TIMEOUT, stdin=data, max_output=_MAX_IMAGE_OUTPUT)
    except (RunError, OSError):
        return None
    if result.code != 0 or not result.stdout.startswith(_PNG):
        return None
    return result.stdout, "png"


def _unpack(data: bytes) -> bytes | None:
    """A gzip file's content (.svgz), unless it is broken or too large."""
    unpacker = zlib.decompressobj(wbits=31)
    try:
        content = unpacker.decompress(data, MAX_ICON_BYTES + 1)
    except zlib.error:
        return None
    return content if unpacker.eof and len(content) <= MAX_ICON_BYTES else None


def _image_format(data: bytes) -> str | None:
    """Qt's name for the format. Only these are decoded: Qt has plugins for many
    more, some of which start other programs."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "avif"
    if data.lstrip().startswith(b"/* XPM"):
        return "xpm"
    return next((kind for start, kind in _IMAGE_STARTS if data.startswith(start)), None)
