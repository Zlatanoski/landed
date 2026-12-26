"""File type detection from content, and the ELF header facts the handlers need.

Nothing here runs a file or trusts its name. At most 64 KiB is read from disk,
and no more than one tar header is ever decompressed.
"""

from __future__ import annotations

import bz2
import lzma
import os
import stat
import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

try:
    from compression import zstd  # Python 3.14 and later
except ImportError:
    zstd = None

FileType = Literal["appimage2", "appimage1", "elf", "tar", "zip", "rpm", "unknown"]
Machine = Literal["x86_64", "aarch64", "other"]

_READ_LIMIT = 64 * 1024
_TAR_BLOCK = 512
_XZ_MEMORY_LIMIT = 256 * 2**20     # "xz -9" needs 65 MiB; a hostile header can ask for GiBs
_MAX_STREAMS = 16

_ELF_MAGIC = b"\x7fELF"
_RPM_MAGIC = b"\xed\xab\xee\xdb"
_RPM_LEAD_SIZE = 96
_ZIP_ENTRY = b"PK\x03\x04"
_ZIP_ENTRY_SIZE = 30
_ZIP_END = b"PK\x05\x06"           # first bytes of an empty archive
_ZIP_END_SIZE = 22
_ZIP_SPAN_MARKERS = (b"PK\x07\x08", b"PK00")   # may precede the first entry
_MACHINES: dict[int, Machine] = {62: "x86_64", 183: "aarch64"}


@dataclass(frozen=True)
class ElfInfo:
    is_64bit: bool
    machine: Machine
    end_offset: int        # e_shoff + e_shentsize * e_shnum


def sniff(path: str | os.PathLike[str]) -> FileType:
    """Name the type of a file from its content.

    Anything unreadable, truncated or not a regular file is "unknown"; this never
    raises for a bad file and never blocks on a FIFO.
    """
    read = _read_start(path, _READ_LIMIT)
    if read is None:
        return "unknown"
    data, size = read

    # The AppImage magic sits inside a normal ELF header, so look for it first.
    if data.startswith(_ELF_MAGIC):
        if _parse_elf(data) is None:
            return "unknown"
        return {b"AI\x02": "appimage2", b"AI\x01": "appimage1"}.get(data[8:11], "elf")
    if data.startswith(_RPM_MAGIC):
        return "rpm" if len(data) >= _RPM_LEAD_SIZE else "unknown"
    if _is_zip(data):
        return "zip"
    if _is_tar_header(data):
        return "tar"
    return "tar" if _is_compressed_tar(data, size > len(data)) else "unknown"


def elf_info(data_or_path: bytes | bytearray | memoryview | str | os.PathLike[str]) -> ElfInfo | None:
    """Read the ELF header from bytes or from a file.

    Returns None if the input is unreadable, not ELF, shorter than its header, or
    has an unknown class or byte order. Otherwise the values are what the header
    says, however absurd: compare end_offset with the file size before using it.
    """
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        return _parse_elf(bytes(data_or_path[:64]))
    read = _read_start(data_or_path, 64)
    return None if read is None else _parse_elf(read[0])


def is_script(first_bytes: bytes) -> bool:
    return first_bytes.startswith(b"#!")


def _read_start(path: str | os.PathLike[str], limit: int) -> tuple[bytes, int] | None:
    """The first bytes and the size of a regular file, or None."""
    try:
        # Checked before opening so that devices are never opened at all.
        if not stat.S_ISREG(os.stat(path).st_mode):
            return None
        # O_NONBLOCK: if the path became a FIFO since, opening must not hang.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return None
            data = bytearray()
            while len(data) < limit:
                chunk = os.read(fd, limit - len(data))
                if not chunk:
                    break
                data += chunk
        finally:
            os.close(fd)
    except (OSError, ValueError):       # ValueError: NUL in the path
        return None
    return bytes(data), info.st_size


def _parse_elf(data: bytes) -> ElfInfo | None:
    if len(data) < 16 or not data.startswith(_ELF_MAGIC):
        return None
    elf_class, byte_order = data[4], data[5]
    if elf_class not in (1, 2) or byte_order not in (1, 2):
        return None
    is_64bit = elf_class == 2
    if len(data) < (64 if is_64bit else 52):
        return None
    order = "<" if byte_order == 1 else ">"
    (machine,) = struct.unpack_from(order + "H", data, 18)
    if is_64bit:
        (shoff,) = struct.unpack_from(order + "Q", data, 40)
        shentsize, shnum = struct.unpack_from(order + "HH", data, 58)
    else:
        (shoff,) = struct.unpack_from(order + "I", data, 32)
        shentsize, shnum = struct.unpack_from(order + "HH", data, 46)
    return ElfInfo(is_64bit, _MACHINES.get(machine, "other"), shoff + shentsize * shnum)


def _is_zip(data: bytes) -> bool:
    if data[:4] in _ZIP_SPAN_MARKERS:
        data = data[4:]
    elif data.startswith(_ZIP_END):
        return len(data) >= _ZIP_END_SIZE
    return data.startswith(_ZIP_ENTRY) and len(data) >= _ZIP_ENTRY_SIZE


def _is_tar_header(data: bytes) -> bool:
    # Covers both the POSIX and the GNU magic. Old tar without it is not recognised.
    return len(data) >= _TAR_BLOCK and data[257:262] == b"ustar"


def _is_compressed_tar(data: bytes, more_in_file: bool) -> bool:
    factory: Callable[[], Any]
    errors: tuple[type[Exception], ...]
    # bzip2 and zstd give no output until a whole block has been read.
    whole_blocks = False
    if data.startswith(b"\x1f\x8b\x08"):
        factory, errors = lambda: zlib.decompressobj(wbits=31), (zlib.error,)
    elif data.startswith(b"\xfd7zXZ\x00"):
        factory = lambda: lzma.LZMADecompressor(lzma.FORMAT_XZ, memlimit=_XZ_MEMORY_LIMIT)
        errors = (lzma.LZMAError,)
    elif data.startswith(b"BZh"):
        factory, errors = bz2.BZ2Decompressor, (OSError, ValueError)
        whole_blocks = True
    elif zstd is not None and (
        data.startswith(b"\x28\xb5\x2f\xfd")
        # A skippable frame, which pzstd writes before the data.
        or (data[1:4] == b"\x2a\x4d\x18" and data[0] & 0xF0 == 0x50)
    ):
        factory, errors = zstd.ZstdDecompressor, (zstd.ZstdError,)
        whole_blocks = True
    else:
        return False

    try:
        start = _decompress_start(data, factory)
    except (*errors, EOFError, MemoryError):
        return False
    if start is None:
        # The first block is longer than what we may read (up to about 900 KB
        # for bzip2), so its content cannot be checked. Assume a tar: the archive
        # scan reads the whole file and blocks it if it is something else.
        return whole_blocks and more_in_file
    return _is_tar_header(start)


def _decompress_start(data: bytes, factory: Callable[[], Any]) -> bytes | None:
    """Up to one tar block of output, or None if the input ran out before any."""
    output = b""
    for _ in range(_MAX_STREAMS):
        stream = factory()
        output += stream.decompress(data, _TAR_BLOCK - len(output))
        if not stream.eof:
            return output or None
        data = stream.unused_data
        if len(output) >= _TAR_BLOCK or not data:
            break
    return output
