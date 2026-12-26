"""Renders one untrusted SVG to a small PNG, in a process that can be killed.

python3 -I svg_child.py < icon.svg > icon.png

Run by icon_render.py by its file path, so it imports only the standard library
and PySide6, never the app_installer package.
"""

from __future__ import annotations

import base64
import os
import re
import resource
import sys
from xml.parsers import expat

SIZE = 64
MAX_MEMORY = 2**30      # address space; Qt alone maps about 350 MiB
MAX_CPU_SECONDS = 2
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_URL = re.compile(r"""url\s*\(\s*['"]?\s*([^'")\s]*)""", re.IGNORECASE)
# Exactly as QtSvg recognises them; anything else it takes for a file name.
_DATA_HEADS = ("data:image/png;base64", "data:image/jpeg;base64", "data:image/jpg;base64")


def _limit() -> None:
    for kind, value in ((resource.RLIMIT_AS, MAX_MEMORY),
                        (resource.RLIMIT_CPU, MAX_CPU_SECONDS),
                        (resource.RLIMIT_CORE, 0)):    # no core dump when a limit hits
        hard = resource.getrlimit(kind)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(kind, (value, value))


def _self_contained(data: bytes) -> bool:
    """False if the SVG names a file or address, or cannot be parsed.

    The XML is parsed, so that entities and other encodings cannot hide a name.
    The desktop will load an installed icon too, so this protects it as well.
    """
    targets: list[str] = []
    text: list[str] = []
    refused: list[str] = []
    in_dtd = False

    def element(tag: str, attributes: dict[str, str]) -> None:
        for name, value in attributes.items():
            # A link (<a href>) is not loaded when the image is drawn.
            if name.rsplit(":", 1)[-1] == "href" and tag.rsplit(":", 1)[-1] != "a":
                targets.append(value)
            targets.extend(_URL.findall(value))

    def instruction(target: str, data: str) -> None:
        if target.lower() == "xml-stylesheet":    # names a style sheet to load
            refused.append(target)

    # After a parameter entity expat may skip the declarations that follow, which
    # QtSvg still reads, so both declaring one and using one are refused.
    def entity(name: str, is_parameter: int, *_: object) -> None:
        if is_parameter:
            refused.append(name)

    def doctype(*_: object) -> None:
        nonlocal in_dtd
        in_dtd = True

    def doctype_end() -> None:
        nonlocal in_dtd
        in_dtd = False

    def other(token: str) -> None:    # a use of an undeclared one arrives only here
        if in_dtd and token.startswith("%"):
            refused.append(token)

    parser = expat.ParserCreate()
    parser.ProcessingInstructionHandler = instruction
    parser.EntityDeclHandler = entity
    parser.StartDoctypeDeclHandler = doctype
    parser.EndDoctypeDeclHandler = doctype_end
    parser.CommentHandler = lambda data: None
    parser.DefaultHandlerExpand = other    # plain DefaultHandler stops entity expansion
    parser.StartElementHandler = element
    parser.CharacterDataHandler = text.append    # style sheets
    try:
        parser.Parse(data, True)
    except (expat.ExpatError, ValueError, LookupError):
        return False
    targets.extend(_URL.findall("".join(text)))
    return not refused and all(_inside(target) for target in targets)


def _inside(target: str) -> bool:
    """Whether a reference stays within the file: "#id", or an embedded bitmap."""
    if not target or target.startswith("#"):
        return True
    head, _, body = target.partition(",")
    # A second comma could make QtSvg decode something other than what is checked.
    if head not in _DATA_HEADS or "," in body:
        return False
    try:
        start = base64.b64decode("".join(body.split())[:16], validate=True)
    except ValueError:
        return False
    # An embedded SVG could name files of its own, whatever its declared type.
    return start.startswith((_PNG, _JPEG))


def main() -> int:
    _limit()
    data = sys.stdin.buffer.read()
    if not _self_contained(data):    # only now, as this can take long and much memory too
        return 1
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt
    from PySide6.QtGui import QGuiApplication, QImage, QPainter
    from PySide6.QtSvg import QSvgRenderer

    app = QGuiApplication(["svg-icon"])    # needed for text in the image
    renderer = QSvgRenderer(QByteArray(data))
    if not renderer.isValid():
        return 1
    box = QSize(SIZE, SIZE)
    size = renderer.defaultSize()
    size = box if size.isEmpty() else size.scaled(box, Qt.AspectRatioMode.KeepAspectRatio)
    image = QImage(size.expandedTo(QSize(1, 1)), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    renderer.render(painter)
    painter.end()
    png = QByteArray()
    buffer = QBuffer(png)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        return 1
    sys.stdout.buffer.write(bytes(png.data()))
    sys.stdout.flush()
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main())
