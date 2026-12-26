"""Scan and extract tar.* and zip archives.

scan reads an archive once and writes nothing. extract trusts nothing from scan:
it repeats every member check, never writes through a symlink and counts what it
writes. Nothing here runs anything from an archive.
"""

from __future__ import annotations

import bz2
import copy
import gzip
import hashlib
import io
import lzma
import os
import shutil
import stat
import sys
import tarfile
import zipfile
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Literal

from app_installer.handlers.base import Cancelled, Context, InstallError, Progress
from app_installer.model import Notice
from app_installer.safety import MAX_MEMBER_PATH_BYTES, check_member_path, link_stays_inside

try:
    from compression import zstd  # Python 3.14 and later
except ImportError:
    zstd = None

MAX_ENTRIES = 300_000
MAX_RATIO = 200
FREE_SPACE_MARGIN = 2**30
HEAD_BYTES = 64
CAPTURE_DEPTH = 3
SMALL_FILE_BYTES = 64 * 1024
_SMALL_FILES_TOTAL = 8 * 2**20      # bounds the memory a crafted archive can take
_EXTENDED_HEADER_BYTES = 2**20      # tar long names and pax data are read into memory
_MAX_CHAINED_HEADERS = 8            # extended headers in front of one member; tarfile
_CHAINED_HEADER_BYTES = 2**21       # recurses on them and holds all of their data
_GLOBAL_HEADER_BYTES = 64 * 1024    # all of them: kept, and applied to every member
_MAX_DIRECTORY_BYTES = 64 * 2**20   # zipfile reads the whole central directory
_MAX_SPARSE_SEGMENTS = 65_536       # tarfile keeps a sparse file's whole map in memory
_MAX_NAME_BYTES = 128 * 2**20       # memory for the paths and link targets scan keeps
_XZ_MEMLIMIT = 2**30 + 64 * 2**20   # a 1 GiB dictionary; xz -9 needs 65 MiB
_ZSTD_WINDOW_LOG_MAX = 30           # 1 GiB
# What liblzma and libzstd say when a header asks for more than that.
_OVER_MEMORY = ("Memory usage limit exceeded", "Frame requires too much memory")
_XZ_MAGIC = b"\xfd7zXZ\x00"
_STREAM_SLACK = 2**30               # tar headers and padding, on top of the file data
_CHUNK = 1024 * 1024
_MAX_LINK_HOPS = 40
_MAX_LINK_WORK = 10_000_000         # path parts joined while following all the links

_ZIP_STARTS = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"PK00")
_ZIP_METHODS = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
if zstd is not None and hasattr(zipfile, "ZIP_ZSTANDARD"):
    _ZIP_METHODS.add(zipfile.ZIP_ZSTANDARD)

EntryType = Literal["file", "dir", "symlink", "hardlink"]


@dataclass(frozen=True)
class MemberInfo:
    path: str                   # normalised: no leading "./", no trailing "/"
    type: EntryType
    size: int                   # files only, otherwise 0
    mode: int                   # permission bits
    target: str | None          # symlink: as stored; hardlink: normalised member path
    # First HEAD_BYTES of a regular file, if it is at CAPTURE_DEPTH or less, is an
    # executable, or is in a zip without a Unix mode for it.
    head: bytes | None


@dataclass
class ScanResult:
    entries: list[MemberInfo]
    total_size: int
    top_level: list[str]
    blockers: list[Notice]
    small_files: dict[str, bytes]


class _Refused(Exception):
    """The archive must not be used."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.notice = Notice(code, message)


class _Overflow(_Refused):
    """Too much to go on: unlike other refusals of one member, this ends the scan."""


@dataclass
class _Member:
    """One entry as stored, before any check."""

    name: str
    kind: str                   # an EntryType, or "special"
    size: int
    mode: int
    target: str
    info: Any                   # TarInfo or ZipInfo
    open: Callable[[], IO[bytes]]
    mode_unknown: bool = False  # a zip entry made without a Unix mode


# Reading either format

class _Reporter:
    def __init__(self, progress: Progress | None, text: str | None, size: int) -> None:
        self.progress = progress
        self.text = text
        self.size = size
        self._shown = -1

    def tick(self, done: int) -> None:
        """Raise Cancelled if asked to; report progress by compressed bytes read."""
        if self.progress is None:
            return
        if self.progress.cancelled():
            raise Cancelled()
        if self.text is None:       # only asked to watch for cancellation
            return
        fraction = min(1.0, done / self.size) if self.size else 1.0
        step = int(fraction * 200)
        if step != self._shown:
            self._shown = step
            self.progress.step(self.text, fraction)


class _Watched:
    """The compressed file. One read of the decompressor can go through all of it."""

    def __init__(self, raw: IO[bytes], reporter: _Reporter) -> None:
        self._raw = raw
        self._reporter = reporter

    def read(self, size: int = -1) -> bytes:
        self._reporter.tick(self._raw.tell())
        return self._raw.read(size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


class _Stream:
    """The decompressed tar stream. Every read passes here, also inside large files."""

    def __init__(self, source: IO[bytes], raw: IO[bytes], reporter: _Reporter,
                 limit: int) -> None:
        self.source = source
        self.raw = raw
        self.reporter = reporter
        self.limit = limit
        self.total = 0

    def read(self, size: int = -1) -> bytes:
        self.reporter.tick(self.raw.tell())
        try:
            data = self.source.read(size)
        except Exception as error:
            if any(text in str(error) for text in _OVER_MEMORY):
                raise _Refused("unsupported-compression", "The archive needs too much "
                               "memory to decompress.") from error
            raise
        self.total += len(data)
        if self.total > self.limit:
            raise _Refused("too-large", "The archive unpacks to far more data than it may.")
        return data


class _StrictTarInfo(tarfile.TarInfo):
    """tarfile silently stops at a damaged header and reads any long name whole."""

    @classmethod
    def fromtarfile(cls, tar: tarfile.TarFile) -> tarfile.TarInfo:
        try:
            return super().fromtarfile(tar)
        except tarfile.InvalidHeaderError as error:
            raise tarfile.ReadError(f"damaged header: {error}") from None

    def _proc_member(self, tar: tarfile.TarFile) -> tarfile.TarInfo:
        extended = (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK, tarfile.XHDTYPE,
                    tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE)
        if self.size < 0 or (self.type in extended and self.size > _EXTENDED_HEADER_BYTES):
            raise tarfile.ReadError("a header has an impossible size")
        if self.type not in extended:
            tar.chained_headers = tar.chained_bytes = 0
            return super()._proc_member(tar)
        tar.chained_headers = getattr(tar, "chained_headers", 0) + 1
        tar.chained_bytes = getattr(tar, "chained_bytes", 0) + self.size
        if self.type == tarfile.XGLTYPE:
            tar.global_bytes = getattr(tar, "global_bytes", 0) + self.size
        if (tar.chained_headers > _MAX_CHAINED_HEADERS
                or tar.chained_bytes > _CHAINED_HEADER_BYTES
                or getattr(tar, "global_bytes", 0) > _GLOBAL_HEADER_BYTES):
            raise tarfile.ReadError("there are too many or too large extended headers")
        return super()._proc_member(tar)

    # The next two replace tarfile methods that collect a sparse map of any length.

    def _proc_sparse(self, tar: tarfile.TarFile) -> tarfile.TarInfo:
        """The old GNU sparse format: the map goes on in extra header blocks."""
        structs, extended, original_size = self._sparse_structs
        del self._sparse_structs
        slots = 0
        while extended:
            block = tar.fileobj.read(tarfile.BLOCKSIZE)
            slots += 21
            if len(block) != tarfile.BLOCKSIZE or slots > _MAX_SPARSE_SEGMENTS:
                raise tarfile.ReadError("a sparse map is cut short or too long")
            for position in range(0, 21 * 24, 24):
                try:
                    offset = tarfile.nti(block[position:position + 12])
                    length = tarfile.nti(block[position + 12:position + 24])
                except ValueError:
                    break
                if offset and length:
                    structs.append((offset, length))
            extended = bool(block[504])
        self.sparse = structs
        self.offset_data = tar.fileobj.tell()
        tar.offset = self.offset_data + self._block(self.size)
        self.size = original_size
        return self

    def _proc_gnusparse_10(self, member: tarfile.TarInfo, pax_headers: dict[str, str],
                           tar: tarfile.TarFile) -> None:
        """Pax sparse format 1.0: the map is text at the start of the file's data."""
        buffer = b""

        def number() -> int:
            nonlocal buffer
            while b"\n" not in buffer:
                block = tar.fileobj.read(tarfile.BLOCKSIZE)
                # No number is this long, and += on a long one would be quadratic.
                if not block or len(buffer) > 20:
                    raise tarfile.ReadError("a sparse map is damaged")
                buffer += block
            text, buffer = buffer.split(b"\n", 1)
            return int(text)

        segments = number()
        if not 0 <= segments <= _MAX_SPARSE_SEGMENTS:
            raise tarfile.ReadError("a sparse map is too long")
        numbers = [number() for _ in range(segments * 2)]
        member.offset_data = tar.fileobj.tell()
        member.sparse = list(zip(numbers[::2], numbers[1::2]))


class _XzReader:
    """What lzma.LZMAFile does, with a bound on the memory a header can ask for."""

    def __init__(self, raw: IO[bytes]) -> None:
        self.raw = raw
        self.decompressor = self._new()
        self.done = False

    @staticmethod
    def _new() -> lzma.LZMADecompressor:
        return lzma.LZMADecompressor(lzma.FORMAT_XZ, memlimit=_XZ_MEMLIMIT)

    def read(self, size: int) -> bytes:
        while not self.done:
            if self.decompressor.eof:
                # Another stream may follow, after padding of zero bytes.
                data = self.decompressor.unused_data.lstrip(b"\0")
                while len(data) < len(_XZ_MAGIC):
                    more = self.raw.read(io.DEFAULT_BUFFER_SIZE)
                    if not more:
                        break
                    data = (data + more).lstrip(b"\0")
                if not data.startswith(_XZ_MAGIC):
                    self.done = True    # anything else at the end is ignored
                    break
                self.decompressor = self._new()
            elif self.decompressor.needs_input:
                data = self.raw.read(io.DEFAULT_BUFFER_SIZE)
                if not data:
                    raise EOFError("the compressed data ends too early")
            else:
                data = b""
            output = self.decompressor.decompress(data, size)
            if output:
                return output
        return b""


def _decompressor(raw: IO[bytes], start: bytes) -> IO[bytes]:
    if start.startswith(b"\x1f\x8b"):
        return gzip.GzipFile(fileobj=raw, mode="rb")
    if start.startswith(_XZ_MAGIC):
        return _XzReader(raw)
    if start.startswith(b"BZh"):
        return bz2.BZ2File(raw)
    # A plain zstd frame, or a skippable frame (0x184D2A5?) as pzstd writes first.
    if start.startswith(b"\x28\xb5\x2f\xfd") or (
            start[1:4] == b"\x2a\x4d\x18" and start[0] & 0xF0 == 0x50):
        if zstd is None:
            raise _Refused("unsupported-compression", "This Python cannot read zstd archives.")
        return zstd.ZstdFile(
            raw, options={zstd.DecompressionParameter.window_log_max: _ZSTD_WINDOW_LOG_MAX})
    return raw


class _TarArchive:
    def __init__(self, raw: IO[bytes], start: bytes, reporter: _Reporter,
                 limit: int) -> None:
        self.raw = raw
        self.stream = _Stream(_decompressor(_Watched(raw, reporter), start), raw, reporter,
                              limit)
        self.tar = tarfile.open(fileobj=self.stream, mode="r|", tarinfo=_StrictTarInfo,
                                errorlevel=2, stream=True)

    def position(self) -> int:
        """Compressed bytes read so far."""
        return self.raw.tell()

    def members(self) -> Iterator[_Member]:
        for info in self.tar:
            if info.isreg():
                kind = "file"
            elif info.isdir():
                kind = "dir"
            elif info.issym():
                kind = "symlink"
            elif info.islnk():
                kind = "hardlink"
            else:
                kind = "special"
            if info.size < 0:
                raise tarfile.ReadError("a member has a negative size")
            yield _Member(info.name, kind, info.size if kind == "file" else 0, info.mode,
                          info.linkname, info,
                          lambda info=info: self.tar.extractfile(info))

    def finish(self) -> None:
        # The compressed stream's own end and checksum come after the last member.
        while self.stream.read(_CHUNK):
            pass


class _ZipEntries(list):
    def append(self, info: zipfile.ZipInfo) -> None:
        if len(self) >= MAX_ENTRIES:
            raise _too_many()
        super().append(info)


class _BoundedZipFile(zipfile.ZipFile):
    """ZipFile holds the whole list of entries, however long, before we see it."""

    def _RealGetContents(self) -> None:
        end = zipfile._EndRecData(self.fp)
        if end and end[zipfile._ECD_SIZE] > _MAX_DIRECTORY_BYTES:
            raise _Refused("too-many-entries", "The archive's list of files is too large.")
        self.filelist = _ZipEntries()
        super()._RealGetContents()


class _ZipArchive:
    def __init__(self, raw: IO[bytes], reporter: _Reporter) -> None:
        self.zip = _BoundedZipFile(raw)
        self.reporter = reporter
        self.done = 0

    def position(self) -> int:
        return self.done

    def members(self) -> Iterator[_Member]:
        for info in self.zip.infolist():
            self.reporter.tick(self.done)
            yield self._member(info)
            self.done += info.compress_size

    def _member(self, info: zipfile.ZipInfo) -> _Member:
        if info.flag_bits & 0x1:
            raise _Refused("encrypted", "The archive is protected with a password.")
        if info.compress_type not in _ZIP_METHODS:
            raise _Refused("unsupported-compression",
                           "The archive uses a compression method that cannot be read.")
        unix_mode = info.external_attr >> 16
        file_type = stat.S_IFMT(unix_mode)
        target = ""
        if file_type == stat.S_IFLNK:
            kind = "symlink"
            with self.zip.open(info) as handle:
                target = os.fsdecode(handle.read(MAX_MEMBER_PATH_BYTES + 1))
        elif file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
            kind = "special"
        elif info.is_dir() or file_type == stat.S_IFDIR:
            kind = "dir"
        else:
            kind = "file"
        mode = stat.S_IMODE(unix_mode) or (0o755 if kind == "dir" else 0o644)
        # orig_filename keeps what zipfile cuts off at a NUL byte.
        name = info.orig_filename if "\0" in info.orig_filename else info.filename
        return _Member(name, kind, info.file_size if kind == "file" else 0, mode, target,
                       info, lambda: self.zip.open(info), mode_unknown=unix_mode == 0)

    def finish(self) -> None:
        pass


_Archive = _TarArchive | _ZipArchive


@contextmanager
def _open_file(path: Path) -> Iterator[tuple[IO[bytes], int]]:
    try:
        # O_NONBLOCK: a FIFO must be rejected, not waited for.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        raw = os.fdopen(fd, "rb")
    except OSError as error:
        raise InstallError(f"cannot open {path}: {error.strerror or error}") from error
    with raw:
        info = os.fstat(raw.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise InstallError(f"{path} is not a regular file")
        yield raw, info.st_size


def _open_archive(raw: IO[bytes], size: int, reporter: _Reporter,
                  stream_limit: int) -> _Archive:
    if size == 0:
        raise _Refused("empty-archive", "The archive is empty.")
    start = raw.read(8)
    raw.seek(0)
    if start.startswith(_ZIP_STARTS):
        return _ZipArchive(raw, reporter)
    return _TarArchive(raw, start, reporter, stream_limit)


# Checks shared by scan and extract

def _too_many() -> _Refused:
    return _Refused("too-many-entries", f"The archive has more than {MAX_ENTRIES:,} entries.")


def _normalise(name: str) -> str:
    return "/".join(part for part in name.split("/") if part not in ("", "."))


def _check(member: _Member) -> tuple[str, str | None]:
    """The member's normalised path ("" for the root folder) and link target."""
    notice = check_member_path(member.name)
    if notice is not None:
        raise _Refused(notice.code, notice.message)
    path = _normalise(member.name)
    if member.kind == "special":
        raise _Refused("special-file",
                       f"The archive contains a device, pipe or other special file: {path}")
    if not path:
        if member.kind != "dir":
            raise _Refused("path-empty", "The archive contains an entry without a name.")
        return "", None
    if member.kind == "symlink":
        too_long = len(os.fsencode(member.target)) > MAX_MEMBER_PATH_BYTES
        if too_long or not link_stays_inside(path, member.target):
            raise _link_outside(path)
        return path, member.target
    if member.kind == "hardlink":
        bad = (check_member_path(member.target) is not None
               or not link_stays_inside(path, member.target, hard=True))
        if bad:
            raise _link_outside(path)
        return path, _normalise(member.target)
    return path, None


def _link_outside(path: str) -> _Refused:
    return _Refused("link-outside",
                    f"The archive contains a link that leads out of it: {path}")


def _is_program(head: bytes) -> bool:
    return head.startswith((b"\x7fELF", b"#!"))


def _conflict(path: str) -> _Refused:
    return _Refused("path-conflict",
                    f"The archive uses {path} both as a folder and as something else.")


def _bad_hardlink(path: str) -> _Refused:
    return _Refused("bad-hardlink",
                    f"The archive contains a hard link to something that is not a file: {path}")


def _free_space(folder: Path) -> int:
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return shutil.disk_usage(folder).free


def _size_limits(ctx: Context, archive_size: int) -> list[tuple[int, str, str]]:
    """What the unpacked files may add up to, with the blocker for each limit."""
    return [
        (ctx.config.max_archive_bytes, "too-large",
         "The archive unpacks to more than the size limit."),
        (max(0, _free_space(ctx.paths.opt) - FREE_SPACE_MARGIN), "no-space",
         "There is not enough free disk space to unpack the archive."),
        (MAX_RATIO * archive_size, "compression-ratio",
         f"The archive is compressed more than {MAX_RATIO}:1, like a decompression bomb."),
    ]


def _check_size(total: int, limits: list[tuple[int, str, str]]) -> None:
    for limit, code, message in limits:
        if total > limit:
            raise _Refused(code, message)


def _stream_limit(ctx: Context, archive_size: int) -> int:
    largest = min(ctx.config.max_archive_bytes, MAX_RATIO * archive_size)
    return largest + _STREAM_SLACK


def _read_failure(error: Exception) -> Notice:
    """The blocker for whatever a damaged archive made a library raise."""
    detail = str(error) or type(error).__name__
    return Notice("corrupt-archive", f"The archive is damaged and cannot be read: {detail}")


# Scan

class _Scan:
    def __init__(self) -> None:
        self.entries: dict[str, MemberInfo] = {}
        self.folders: set[str] = set()          # every folder that some entry is inside
        self.blockers: dict[str, Notice] = {}   # one per code is enough to show
        self.small_files: dict[str, bytes] = {}
        self.small_total = 0
        self.total_size = 0
        self.count = 0
        self.name_bytes = 0
        self.link_work = 0

    def _keep(self, text: str) -> None:
        """Count the memory of a path or link target that is about to be kept."""
        self.name_bytes += sys.getsizeof(text)
        if self.name_bytes > _MAX_NAME_BYTES:
            raise _Overflow("too-many-entries",
                            "The archive has too many long file names.")

    def block(self, notice: Notice) -> None:
        self.blockers.setdefault(notice.code, notice)

    def add(self, member: _Member, limits: list[tuple[int, str, str]]) -> None:
        """Record one member. A _Refused from here ends the scan."""
        self.count += 1
        if self.count > MAX_ENTRIES:
            raise _too_many()
        self.total_size += member.size
        _check_size(self.total_size, limits)
        try:
            path, target = _check(member)
            if not path:
                return
            self._keep(path)
            if target is not None:
                self._keep(target)
            self._check_place(path, member.kind, target)
        except _Overflow:
            raise
        except _Refused as refused:
            self.block(refused.notice)
            return
        if len(self.folders) > MAX_ENTRIES:
            raise _too_many()
        if member.kind == "hardlink" and target == path:
            return  # tar writes this when the same file is added twice

        head = None
        self.small_files.pop(path, None)
        mode = member.mode
        # Every executable's head is taken now: reading it later means going through
        # the whole tar, or the whole list of a zip, once again.
        if member.kind == "file" and (
                path.count("/") < CAPTURE_DEPTH or member.mode_unknown or mode & 0o111):
            head = self._capture(member, path)
            if member.mode_unknown and _is_program(head):
                mode = 0o755
        self.entries[path] = MemberInfo(path, member.kind, member.size,
                                        mode & 0o777, target, head)

    def _check_place(self, path: str, kind: str, target: str | None) -> None:
        parent = path.rpartition("/")[0]
        new: list[str] = []
        while parent and parent not in self.folders:
            above = self.entries.get(parent)
            if above is not None and above.type != "dir":
                if above.type == "symlink":
                    raise _Refused("path-through-link",
                                   f"The archive writes through a link: {path}")
                raise _conflict(parent)
            self._keep(parent)
            new.append(parent)
            parent = parent.rpartition("/")[0]
        old = self.entries.get(path)
        if kind != "dir" and path in self.folders:
            raise _conflict(path)
        if old is not None and (old.type == "dir") != (kind == "dir"):
            raise _conflict(path)
        if kind == "hardlink":
            linked = self.entries.get(target)
            if linked is None or linked.type not in ("file", "hardlink"):
                raise _bad_hardlink(path)
        self.folders.update(new)

    def _capture(self, member: _Member, path: str) -> bytes:
        name = path.rpartition("/")[2]
        wanted = (name == "product-info.json" or name.endswith(".desktop"))
        wanted = (wanted and path.count("/") < CAPTURE_DEPTH
                  and member.size <= SMALL_FILE_BYTES
                  and self.small_total + member.size <= _SMALL_FILES_TOTAL)
        with member.open() as handle:
            data = handle.read(member.size if wanted else HEAD_BYTES)
        if wanted:
            self.small_files[path] = data
            self.small_total += len(data)
        return data[:HEAD_BYTES]

    def check_link_chains(self, reporter: _Reporter) -> None:
        """A chain such as a -> ".", b -> "a/.." leaves although each link looks fine."""
        links = {p: e.target for p, e in self.entries.items() if e.type == "symlink"}
        for path in links:
            reporter.tick(reporter.size)
            if _chain_leaves(path, links, self._spend):
                self.block(_link_outside(path).notice)
                return
        # A hard link leads through the paths of its targets.
        hard = {p: e.target for p, e in self.entries.items() if e.type == "hardlink"}
        for target in hard.values():
            reporter.tick(reporter.size)
            for _ in range(_MAX_LINK_HOPS):
                if target is None:
                    break
                self._spend(_walk_cost(target.count("/") + 1))
                target = hard.get(target)

    def _spend(self, work: int) -> None:
        """Bound the time that following links takes, here and in later steps."""
        self.link_work += work
        if self.link_work > _MAX_LINK_WORK:
            raise _Refused("too-many-entries",
                           "The archive has too many long chains of links.")

    def result(self) -> ScanResult:
        if not self.entries and not self.blockers:
            self.block(Notice("empty-archive", "The archive is empty."))
        top_level = list(dict.fromkeys(p.partition("/")[0] for p in self.entries))
        return ScanResult(list(self.entries.values()), self.total_size, top_level,
                          list(self.blockers.values()), self.small_files)


def _walk_cost(parts: int) -> int:
    """Walking a path joins one part, then two, and so on."""
    return parts * (parts + 1) // 2


def _chain_leaves(path: str, links: dict[str, str],
                  spend: Callable[[int], None]) -> bool:
    """Follow a link through other links; True if it leaves the root or never ends."""
    stack = path.split("/")[:-1]
    spend(_walk_cost(len(stack)))   # later steps walk the link's own path too
    todo = deque(links[path].split("/"))
    hops = 0
    while todo:
        part = todo.popleft()
        spend(1)
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                return True
            stack.pop()
            continue
        stack.append(part)
        spend(len(stack))
        target = links.get("/".join(stack))
        if target is not None:
            hops += 1
            if hops > _MAX_LINK_HOPS or target.startswith("/"):
                return True
            stack.pop()
            todo.extendleft(reversed(target.split("/")))
    return False


def scan(path: Path, ctx: Context, progress: Progress) -> ScanResult:
    """List an archive in one pass and collect the reasons not to install it.

    Raises only Cancelled, or InstallError when the file cannot be opened.
    """
    found = _Scan()
    with _open_file(path) as (raw, size):
        reporter = _Reporter(progress, "Reading archive", size)
        try:
            limits = _size_limits(ctx, size)
            archive = _open_archive(raw, size, reporter, _stream_limit(ctx, size))
            for member in archive.members():
                found.add(member, limits)
            archive.finish()
            found.check_link_chains(reporter)
            reporter.tick(size)
        except Cancelled:
            raise
        except _Refused as refused:
            found.block(refused.notice)
        except Exception as error:  # the libraries raise many types for bad input
            found.block(_read_failure(error))
    return found.result()


def read_member(path: Path, name: str, max_bytes: int,
                progress: Progress | None = None) -> bytes:
    """At most the first max_bytes of the regular file name. Follows no links.

    Raises Cancelled, or InstallError.
    """
    data: bytes | None = None
    with _open_file(path) as (raw, size):
        try:
            reporter = _Reporter(progress, None, size)
            archive = _open_archive(raw, size, reporter, sys.maxsize)
            # A later entry replaces an earlier one, so look at all of them.
            for member in archive.members():
                if _normalise(member.name) != name:
                    continue
                data = None
                if member.kind == "file":
                    with member.open() as handle:
                        data = handle.read(max_bytes)
        except Cancelled:
            raise
        except Exception as error:
            raise InstallError(f"cannot read {name} from the archive: {error}") from error
    if data is None:
        raise InstallError(f"the archive has no regular file {name}")
    return data


# Extract

class _Extraction:
    def __init__(self, dest: Path, limits: list[tuple[int, str, str]],
                 reporter: _Reporter) -> None:
        self.dest = dest
        self.limits = limits
        self.reporter = reporter
        self.links: list[Path] = []
        self.written = 0
        self.count = 0
        self.made = 0

    def add(self, archive: _Archive, member: _Member) -> None:
        self.reporter.tick(archive.position())
        self.count += 1
        if self.count > MAX_ENTRIES:
            raise _too_many()
        path, target = _check(member)
        if not path:
            return
        _check_size(self.written + member.size, self.limits)

        *folders, name = path.split("/")
        parent = self._folder(folders)
        out = parent / name
        try:
            old = os.lstat(out)
        except FileNotFoundError:
            old = None

        if member.kind == "dir":
            if old is None:
                self._make_folder(out)
            elif not stat.S_ISDIR(old.st_mode):
                raise _conflict(path)
            os.chmod(out, (member.mode & 0o755) | 0o700)
            return
        if old is not None and stat.S_ISDIR(old.st_mode):
            raise _conflict(path)

        linked = None
        if member.kind == "hardlink":
            linked = self._existing_file(target)
            if linked is None:
                raise _bad_hardlink(path)
            if linked == out:
                return
        if old is not None:
            out.unlink()  # removes a link itself: nothing is ever written through one

        if isinstance(archive, _TarArchive):
            # The second layer of checks; it raises for anything it would not extract.
            if member.kind != "file":
                tarfile.data_filter(member.info, str(self.dest))
        if member.kind == "symlink":
            os.symlink(target, out)
            self.links.append(out)
        elif member.kind == "hardlink":
            os.link(linked, out, follow_symlinks=False)
        elif isinstance(archive, _TarArchive):
            # tarfile writes exactly member.size bytes or fails.
            archive.tar.extract(member.info, self.dest, filter="data")
            self.written += member.size
        else:
            self._write_zip(archive, member, out)

    def _folder(self, parts: list[str]) -> Path:
        """The folder dest/parts, made if needed, with no symlink on the way."""
        current = self.dest
        for part in parts:
            current /= part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                self._make_folder(current)
                continue
            if stat.S_ISLNK(info.st_mode):
                raise _Refused("path-through-link",
                               f"The archive writes through a link: {'/'.join(parts)}")
            if not stat.S_ISDIR(info.st_mode):
                raise _conflict("/".join(parts))
        return current

    def _make_folder(self, folder: Path) -> None:
        self.made += 1
        if self.made > MAX_ENTRIES:
            raise _too_many()
        os.mkdir(folder)
        os.chmod(folder, 0o755)  # independent of the umask

    def _existing_file(self, path: str) -> Path | None:
        current = self.dest
        *folders, name = path.split("/")
        for part in folders:
            current /= part
            if not _is_real(current, stat.S_ISDIR):
                return None
        current /= name
        return current if _is_real(current, stat.S_ISREG) else None

    def _write_zip(self, archive: _ZipArchive, member: _Member, out: Path) -> None:
        declared = member.info.file_size
        # zipfile cuts its output at the declared size. Lift that, so that what
        # really comes out of the decompressor is what gets counted.
        unbounded = copy.copy(member.info)
        unbounded.file_size = sys.maxsize
        mode = member.mode & 0o755
        if not mode & 0o100:
            mode &= ~0o111
        size = 0
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with archive.zip.open(unbounded) as source, \
                os.fdopen(os.open(out, flags, 0o600), "wb") as target:
            while True:
                self.reporter.tick(archive.position())
                chunk = source.read(_CHUNK)
                if not chunk:
                    break
                if not size and member.mode_unknown and _is_program(chunk):
                    mode = 0o755
                size += len(chunk)
                if size > declared:
                    raise _Refused("size-mismatch", "The archive is damaged: a file holds "
                                   f"more data than it declares: {out.name}")
                _check_size(self.written + size, self.limits)
                target.write(chunk)
            os.fchmod(target.fileno(), mode | 0o600)
        if size != declared:
            raise _Refused("size-mismatch", "The archive is damaged: a file holds less "
                           f"data than it declares: {out.name}")
        self.written += size

    def check_links(self) -> None:
        """Resolve every link for real; remove the ones that leave dest and fail."""
        root = os.path.realpath(self.dest)
        escaped: list[Path] = []
        for link in self.links:
            if not os.path.islink(link):
                continue  # replaced by a later entry
            try:
                real = os.path.realpath(link, strict=os.path.ALLOW_MISSING)
            except NotADirectoryError:
                continue  # goes through a file, so it leads nowhere
            except OSError:
                escaped.append(link)
                continue
            if real != root and not real.startswith(root + os.sep):
                escaped.append(link)
        for link in escaped:
            link.unlink()
        if escaped:
            raise _link_outside(str(escaped[0].relative_to(self.dest)))


def _is_real(path: Path, kind: Callable[[int], bool]) -> bool:
    try:
        return kind(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _hash(raw: IO[bytes], reporter: _Reporter) -> str:
    raw.seek(0)
    digest = hashlib.sha256()
    while chunk := raw.read(_CHUNK):
        reporter.tick(reporter.size)
        digest.update(chunk)
    return digest.hexdigest()


def extract(path: Path, dest: Path, scan_result: ScanResult, ctx: Context,
            progress: Progress, sha256: str | None = None) -> None:
    """Unpack into dest, an existing empty folder. The caller removes it on failure.

    scan_result is not trusted: every member is checked again. If sha256 is given, the
    file that was unpacked must have it. Raises Cancelled or InstallError.
    """
    if not _is_real(dest, stat.S_ISDIR) or any(dest.iterdir()):
        raise InstallError(f"{dest} is not an empty folder")
    with _open_file(path) as (raw, size):
        reporter = _Reporter(progress, "Unpacking", size)
        try:
            extraction = _Extraction(dest, _size_limits(ctx, size), reporter)
            archive = _open_archive(raw, size, reporter, _stream_limit(ctx, size))
            for member in archive.members():
                extraction.add(archive, member)
            archive.finish()
            extraction.check_links()
            reporter.tick(size)
            # Hashed through the open file: the path may lead to another one by now.
            if sha256 is not None and _hash(raw, reporter) != sha256:
                raise InstallError(f"{path} changed since it was checked. Open it again.")
        except (Cancelled, InstallError):
            raise
        except _Refused as refused:
            raise InstallError(refused.notice.message) from refused
        except OSError as error:
            raise InstallError(f"could not unpack the archive: {error}") from error
        except Exception as error:
            raise InstallError(_read_failure(error).message) from error
