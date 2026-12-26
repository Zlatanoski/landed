"""Tests for detect.py. Every input is built here; nothing is executed."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import os
import random
import struct
import tarfile
import zipfile
import zlib
from compression import zstd
from pathlib import Path

import pytest

from app_installer import detect
from app_installer.detect import ElfInfo, elf_info, is_script, sniff

COMPRESSORS = {
    "none": lambda data: data,
    "gz": gzip.compress,
    "xz": lzma.compress,
    "bz2": bz2.compress,
    "zst": zstd.compress,
}


def elf_header(*, bits: int = 64, big: bool = False, machine: int = 62, shoff: int = 64,
               shentsize: int = 64, shnum: int = 0, magic: bytes = b"") -> bytes:
    order = ">" if big else "<"
    head = bytearray(64 if bits == 64 else 52)
    head[:7] = b"\x7fELF" + bytes([2 if bits == 64 else 1, 2 if big else 1, 1])
    head[8:8 + len(magic)] = magic
    struct.pack_into(order + "HH", head, 16, 2, machine)
    if bits == 64:
        struct.pack_into(order + "Q", head, 40, shoff)
        struct.pack_into(order + "HH", head, 58, shentsize, shnum)
    else:
        struct.pack_into(order + "I", head, 32, shoff)
        struct.pack_into(order + "HH", head, 46, shentsize, shnum)
    return bytes(head)


def tar_bytes(content: bytes = b"hello", format: int = tarfile.GNU_FORMAT) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=format) as tar:
        info = tarfile.TarInfo("app/file")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def zip_bytes(*names: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "content")
    return buffer.getvalue()


RPM = b"\xed\xab\xee\xdb\x03\x00" + bytes(200)

SAMPLES = {
    "appimage2": elf_header(magic=b"AI\x02") + b"hsqs" + bytes(100),
    "appimage1": elf_header(magic=b"AI\x01") + bytes(100),
    "elf": elf_header() + bytes(100),
    "zip": zip_bytes("a.txt"),
    "rpm": RPM,
}
for _name, _compress in COMPRESSORS.items():
    SAMPLES[f"tar-{_name}"] = _compress(tar_bytes())


def write(tmp_path: Path, data: bytes, name: str = "sample") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("name", ["file", "wrong.txt", "wrong.zip", "wrong.tar.gz", "x.rpm"])
@pytest.mark.parametrize("sample", SAMPLES)
def test_every_type_from_content_alone(tmp_path: Path, sample: str, name: str) -> None:
    path = write(tmp_path, SAMPLES[sample], name)
    assert sniff(path) == sample.split("-")[0]


def test_lower_case_appimage_name(tmp_path: Path) -> None:
    path = write(tmp_path, SAMPLES["appimage2"], "Obsidian-1.9.14.appimage")
    assert sniff(path) == "appimage2"
    assert sniff(str(path)) == "appimage2"


def test_symlink_is_followed(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(write(tmp_path, SAMPLES["zip"]))
    assert sniff(link) == "zip"


def test_posix_and_pax_tar(tmp_path: Path) -> None:
    for format in (tarfile.USTAR_FORMAT, tarfile.PAX_FORMAT):
        assert sniff(write(tmp_path, tar_bytes(format=format))) == "tar"


def test_old_tar_without_magic_is_unknown(tmp_path: Path) -> None:
    data = bytearray(tar_bytes())
    data[257:265] = bytes(8)
    assert sniff(write(tmp_path, bytes(data))) == "unknown"


@pytest.mark.parametrize("sample", SAMPLES)
@pytest.mark.parametrize("length", [0, 1, 4, 11, 21])
def test_truncated_and_empty_files_are_unknown(tmp_path: Path, sample: str, length: int) -> None:
    assert sniff(write(tmp_path, SAMPLES[sample][:length])) == "unknown"


@pytest.mark.parametrize("data", [
    elf_header()[:63],
    RPM[:95],
    zip_bytes("a.txt")[:29],
    tar_bytes()[:511],
    gzip.compress(tar_bytes())[:30],
], ids=["elf", "rpm", "zip", "tar", "gzip"])
def test_cut_inside_the_header_is_unknown(tmp_path: Path, data: bytes) -> None:
    assert sniff(write(tmp_path, data)) == "unknown"


@pytest.mark.parametrize("data", [
    b"just some text\n" * 100,
    b"#!/bin/sh\necho hi\n",
    bytes(2048),
    b"\x1f\x8b\x08" + b"\xff" * 1000,
    b"\xfd7zXZ\x00" + b"\xff" * 1000,
    b"BZh9" + b"\xff" * 1000,
    b"\x28\xb5\x2f\xfd" + b"\xff" * 1000,
    b"BZh9" + b"\xff" * 100_000,
    b"\x28\xb5\x2f\xfd" + b"\xff" * 100_000,
], ids=["text", "script", "zeros", "bad-gz", "bad-xz", "bad-bz2", "bad-zst",
        "big-bad-bz2", "big-bad-zst"])
def test_other_content_is_unknown(tmp_path: Path, data: bytes) -> None:
    assert sniff(write(tmp_path, data)) == "unknown"


@pytest.mark.parametrize("compression", ["gz", "xz", "bz2", "zst"])
@pytest.mark.parametrize("payload", [b"plain text " * 500, elf_header() + bytes(4000)],
                         ids=["text", "elf"])
def test_compressed_non_tar_is_unknown(tmp_path: Path, compression: str, payload: bytes) -> None:
    assert sniff(write(tmp_path, COMPRESSORS[compression](payload))) == "unknown"


@pytest.mark.parametrize("compression", COMPRESSORS)
@pytest.mark.parametrize("alphabet", [64, 256], ids=["compressible", "random"])
def test_large_tar_is_recognised_from_its_start(
    tmp_path: Path, compression: str, alphabet: int
) -> None:
    # Poorly compressible content: the first bzip2 or zstd block can exceed 64 KiB.
    content = bytes(random.Random(1).choices(range(alphabet), k=1_100_000))
    data = COMPRESSORS[compression](tar_bytes(content))
    assert len(data) > 64 * 1024
    assert sniff(write(tmp_path, data)) == "tar"


def test_streams_split_before_the_header_ends(tmp_path: Path) -> None:
    tar = tar_bytes()
    for compress in (gzip.compress, zstd.compress):
        assert sniff(write(tmp_path, compress(tar[:100]) + compress(tar[100:]))) == "tar"
    skippable = struct.pack("<II", 0x184D2A50, 4) + b"size"
    assert sniff(write(tmp_path, skippable + zstd.compress(tar))) == "tar"


def test_empty_and_spanned_zip(tmp_path: Path) -> None:
    empty = zip_bytes()
    assert empty.startswith(b"PK\x05\x06")
    assert sniff(write(tmp_path, empty)) == "zip"
    for marker in (b"PK\x07\x08", b"PK00"):
        assert sniff(write(tmp_path, marker + zip_bytes("a"))) == "zip"
        assert sniff(write(tmp_path, marker + bytes(100))) == "unknown"


@pytest.mark.parametrize("compression", ["gz", "xz", "bz2", "zst"])
def test_reads_and_output_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compression: str
) -> None:
    # 32 MiB of zeros behind a tar header, so a few KiB expand enormously.
    data = COMPRESSORS[compression](tar_bytes(bytes(32 * 2**20)))
    path = write(tmp_path, data + os.urandom(200_000))

    read_bytes: list[int] = []
    real_read = os.read

    def counting_read(fd: int, count: int) -> bytes:
        chunk = real_read(fd, count)
        read_bytes.append(len(chunk))
        return chunk

    outputs: list[int] = []
    real_start = detect._decompress_start

    def measuring_start(chunk: bytes, factory: object) -> bytes | None:
        result = real_start(chunk, factory)
        outputs.append(len(result or b""))
        return result

    monkeypatch.setattr(os, "read", counting_read)
    monkeypatch.setattr(detect, "_decompress_start", measuring_start)
    assert sniff(path) == "tar"
    assert sum(read_bytes) == 64 * 1024
    assert outputs == [512]


def test_xz_asking_for_huge_memory_is_unknown(tmp_path: Path) -> None:
    data = bytearray(lzma.compress(tar_bytes()))
    # Block header at offset 12: size, flags, filter id, props size, dictionary, CRC32.
    assert data[14:16] == b"\x21\x01"
    data[16] = 40                       # a 4 GiB dictionary
    end = 12 + (data[12] + 1) * 4 - 4
    data[end:end + 4] = struct.pack("<I", zlib.crc32(data[12:end]))
    with pytest.raises(lzma.LZMAError, match="Memory"):
        lzma.LZMADecompressor(memlimit=256 * 2**20).decompress(bytes(data), 512)
    assert sniff(write(tmp_path, bytes(data))) == "unknown"


def test_unreadable_paths_are_unknown(tmp_path: Path) -> None:
    assert sniff(tmp_path) == "unknown"
    assert sniff(tmp_path / "missing") == "unknown"
    assert sniff(str(tmp_path) + "/nul\0name") == "unknown"
    assert sniff("/dev/zero") == "unknown"
    locked = write(tmp_path, SAMPLES["zip"])
    locked.chmod(0)
    if os.geteuid() != 0:
        assert sniff(locked) == "unknown"
        assert elf_info(locked) is None


def test_fifo_does_not_block(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert sniff(fifo) == "unknown"      # would hang forever if opened for reading
    assert elf_info(fifo) is None


def test_end_offset_of_a_64_byte_header(tmp_path: Path) -> None:
    header = elf_header()
    assert len(header) == 64
    expected = ElfInfo(is_64bit=True, machine="x86_64", end_offset=64)
    assert elf_info(header) == expected
    assert elf_info(bytearray(header)) == expected
    assert elf_info(memoryview(header)) == expected
    assert elf_info(write(tmp_path, header + b"hsqs")) == expected
    assert elf_info(str(tmp_path / "sample")) == expected


@pytest.mark.parametrize("bits", [32, 64])
@pytest.mark.parametrize("big", [False, True], ids=["little", "big"])
@pytest.mark.parametrize("number,machine", [(62, "x86_64"), (183, "aarch64"), (40, "other")])
def test_classes_byte_orders_and_machines(bits: int, big: bool, number: int, machine: str) -> None:
    header = elf_header(bits=bits, big=big, machine=number, shoff=1000, shentsize=40, shnum=7)
    assert elf_info(header) == ElfInfo(bits == 64, machine, 1280)


def test_absurd_header_values_are_returned_as_they_are() -> None:
    header = elf_header(shoff=2**64 - 1, shentsize=0xFFFF, shnum=0xFFFF)
    info = elf_info(header)
    assert info is not None
    assert info.end_offset == 2**64 - 1 + 0xFFFF * 0xFFFF


@pytest.mark.parametrize("data", [
    b"", b"\x7fELF", elf_header()[:63], elf_header(bits=32)[:51], b"not an ELF" * 20,
    b"\x7fELF\x03\x01" + bytes(60), b"\x7fELF\x02\x00" + bytes(60),
], ids=["empty", "magic", "short64", "short32", "text", "class", "order"])
def test_elf_info_rejects(tmp_path: Path, data: bytes) -> None:
    assert elf_info(data) is None
    assert elf_info(write(tmp_path, data)) is None


def test_is_script() -> None:
    assert is_script(b"#!/bin/sh\n")
    assert is_script(b"#!")
    assert not is_script(b"# comment")
    assert not is_script(b" #!/bin/sh")
    assert not is_script(b"")
    assert not is_script(elf_header())
