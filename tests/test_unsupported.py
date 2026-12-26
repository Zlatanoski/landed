"""What the Blocked page says about files that no handler takes."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app_installer.handlers.unsupported import explain

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# For each kind of file: words of its text, starts of files, extensions.
ROWS = {
    "deb": ("Debian and Ubuntu. Look for an RPM, an AppImage or a .tar",
            [b"!<arch>\ndebian-binary   1410122664  0     0     100644  4         `\n2.0\n"],
            [".deb"]),
    "flatpak": ("Open it in your software center (Discover or GNOME Software).",
                [b"flatpak\x00\x01\x00\x89\xe5" + bytes(20), b"[Flatpak Ref]\nName=org.demo\n",
                 b"# made by hand\r\n\r\n[Flatpak Ref]\r\nName=org.demo\r\n"],
                [".flatpak", ".flatpakref"]),
    "snap": ("Snap package. Look for an RPM, an AppImage or a Flatpak instead.",
             [b"hsqs" + bytes(100)], [".snap"]),
    "script": ("This app never runs one, because it can change anything.",
               [b"#!/bin/sh\necho hi\n", b"#! /usr/bin/env python3\n"], [".run", ".sh"]),
    "program": ("without an installer. The app cannot add it to the menu.",
                [b"\x7fELF\x02\x01\x01" + bytes(100)], []),
    "windows": ("made for Windows. Look for the Linux download.",
                [b"MZ\x90\x00" + bytes(100), OLE + bytes(100)], [".exe", ".msi"]),
    "macos": ("made for macOS. Look for the Linux download.",
              [b"x\x01\x73\x0d\x62\x62\x60" + bytes(100)], [".dmg"]),
    "archive": ("This archive type is not supported. Look for a .tar or .zip",
                [b"7z\xbc\xaf\x27\x1c" + bytes(100), b"Rar!\x1a\x07\x00" + bytes(100),
                 b"Rar!\x1a\x07\x01\x00" + bytes(100)], [".7z", ".rar"]),
}
CONTENTS = [(row, data) for row, (_, starts, _) in ROWS.items() for data in starts]
EXTENSIONS = [(row, ext) for row, (_, _, extensions) in ROWS.items() for ext in extensions]
OTHER = "This file type is not supported."


def check(path: Path, row: str) -> None:
    text = explain(path)
    assert ROWS[row][0] in text
    assert "sudo" not in text and "\n" not in text


@pytest.mark.parametrize("name", ["demo", "demo.bin", "demo.deb", "demo.exe", "demo.sh",
                                  "demo.7z", "demo.dmg", "demo.snap", "demo.flatpak"])
@pytest.mark.parametrize("row, data", CONTENTS)
def test_the_content_decides_whatever_the_name(tmp_path: Path, name, row, data) -> None:
    path = tmp_path / name
    path.write_bytes(data)
    check(path, row)


@pytest.mark.parametrize("row, extension", EXTENSIONS)
@pytest.mark.parametrize("data", [b"", b"nothing known", bytes(600)])
def test_the_extension_counts_when_the_content_says_nothing(
        tmp_path: Path, row, extension, data) -> None:
    for name in (f"demo{extension}", f"Demo-1.0{extension.upper()}"):
        (tmp_path / name).write_bytes(data)
        check(tmp_path / name, row)


@pytest.mark.parametrize("name, data", [
    ("notes.txt", b"hello"), ("demo", b""), ("lib.a", b"!<arch>\nsymbols"),
    ("letter.doc", OLE + bytes(100)),       # the same container as an .msi
    ("late.txt", b"x" * 600 + b"\n[Flatpak Ref]\n"),
])
def test_anything_else(tmp_path: Path, name, data) -> None:
    (tmp_path / name).write_bytes(data)
    assert explain(tmp_path / name) == OTHER


def test_the_file_is_only_read_and_never_waited_for(tmp_path: Path) -> None:
    script = tmp_path / "setup.sh"
    script.write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\n")
    script.chmod(0o755)
    check(script, "script")
    assert not (tmp_path / "ran").exists()
    os.mkfifo(tmp_path / "pipe")
    for path in (tmp_path / "pipe", tmp_path, tmp_path / "missing"):
        assert explain(path) == OTHER


@pytest.mark.parametrize("name, kind", [
    ("Demo.AppImage", "AppImage"), ("demo.RPM", "RPM"), ("demo.zip", ".zip"),
    ("demo-1.0.tar.gz", ".tar.gz"), ("demo.tar.zst", ".tar.zst"), ("demo.tgz", ".tgz")])
@pytest.mark.parametrize("data", [b"", b"<html>Not found"])
def test_a_broken_download_is_called_that(tmp_path: Path, name, kind, data) -> None:
    (tmp_path / name).write_bytes(data)
    assert explain(tmp_path / name) == (
        f"This is not a valid {kind} file. The download may have failed or stopped early. "
        "Download it again.")


@pytest.mark.parametrize("name", ["demo.tar.lz", "demo.tar.Z", "zip", "demo.zip.txt"])
def test_other_types_are_not_called_broken(tmp_path: Path, name) -> None:
    (tmp_path / name).write_bytes(b"x")
    assert explain(tmp_path / name) == OTHER


@pytest.mark.parametrize("name", ["Demo.AppImage", "demo.deb", "demo"])
def test_a_file_that_may_not_be_read(tmp_path: Path, name) -> None:
    (tmp_path / name).write_bytes(b"x")
    (tmp_path / name).chmod(0)
    assert explain(tmp_path / name) == "This file cannot be read. Check its permissions."
