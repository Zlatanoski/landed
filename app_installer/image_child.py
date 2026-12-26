"""Converts one untrusted image to a PNG, in a process that can be killed.

python3 -I image_child.py FORMAT < icon > icon.png

Run by icon_render.py by its file path, so it imports only the standard library
and PySide6, never the app_installer package.
"""

from __future__ import annotations

import os
import resource
import sys

MAX_SIDE = 512          # larger images are scaled down to this
MAX_SOURCE_SIDE = 4096
MAX_IMAGES = 64         # looked at in one file
MAX_MEMORY = 2**30      # address space; Qt alone maps about 350 MiB
MAX_CPU_SECONDS = 2
# These hold the same icon in several sizes; elsewhere further images are frames or pages.
_MANY_SIZES = ("ico", "icns")


def _limit() -> None:
    for kind, value in ((resource.RLIMIT_AS, MAX_MEMORY),
                        (resource.RLIMIT_CPU, MAX_CPU_SECONDS),
                        (resource.RLIMIT_CORE, 0)):    # no core dump when a limit hits
        hard = resource.getrlimit(kind)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(kind, (value, value))


def main() -> int:
    _limit()
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
    from PySide6.QtGui import QGuiApplication, QImage, QImageReader

    app = QGuiApplication(["image-icon"])
    kind = sys.argv[1]
    source = QBuffer()
    source.setData(QByteArray(sys.stdin.buffer.read()))
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    # The format is fixed so the bytes cannot pick some other decoder.
    reader = QImageReader(source, QByteArray(kind.encode()))
    reader.setAutoTransform(True)

    def colours(image: QImage) -> int:
        """How many there are among at most 128x128 evenly spread pixels."""
        if max(image.width(), image.height()) > 128:
            image = image.scaled(128, 128, mode=Qt.TransformationMode.FastTransformation)
        image = image.convertToFormat(QImage.Format.Format_ARGB32)
        return len(set(memoryview(image.constBits()).cast("I")))

    best = QImage()
    count = min(reader.imageCount(), MAX_IMAGES) if kind in _MANY_SIZES else 1
    for index in range(max(count, 1)):
        if index and not reader.jumpToImage(index):
            continue
        size = reader.size()
        if size.isValid() and max(size.width(), size.height()) > MAX_SOURCE_SIDE:
            continue
        image = reader.read()
        if image.isNull():
            continue
        # Of two equal sizes the one with more colours is the better icon. Qt does not
        # tell their original colour depths apart, so the colours are counted.
        if (image.width() > best.width()
                or image.width() == best.width() and colours(image) > colours(best)):
            best = image
    if best.isNull():
        return 1
    if max(best.width(), best.height()) > MAX_SIDE:
        best = best.scaled(MAX_SIDE, MAX_SIDE, Qt.AspectRatioMode.KeepAspectRatio,
                           Qt.TransformationMode.SmoothTransformation)
    clean = best.convertToFormat(QImage.Format.Format_ARGB32)
    for key in clean.textKeys():    # comments and other metadata are not kept
        clean.setText(key, "")
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not clean.save(buffer, "PNG"):
        return 1
    sys.stdout.buffer.write(bytes(data.data()))
    sys.stdout.flush()
    del app
    return 0


if __name__ == "__main__":
    sys.exit(main())
