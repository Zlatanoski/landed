"""Read RPM files and the rpm database without root.

Nothing here changes the system. The package is untrusted: its header, its file
names and the name of the file itself are treated as hostile.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import rpm

from app_installer.handlers.base import (
    Context, InstallError, RpmBuild, RpmDetails, check_names,
)
from app_installer.model import Notice
from app_installer.system import RunError

RPMKEYS = "/usr/bin/rpmkeys"
RPMKEYS_TIMEOUT = 30

SignatureState = Literal["trusted", "unknown-key", "unsigned", "no-digest", "bad"]

# A script given only as a program, such as "%post -p /sbin/ldconfig", has no body.
_SCRIPT_TAGS = tuple(
    tag
    for name in ("PREIN", "POSTIN", "PREUN", "POSTUN", "PRETRANS", "POSTTRANS",
                 "PREUNTRANS", "POSTUNTRANS", "VERIFYSCRIPT")
    for tag in (getattr(rpm, f"RPMTAG_{name}"), getattr(rpm, f"RPMTAG_{name}PROG"))
) + (
    rpm.RPMTAG_TRIGGERNAME, rpm.RPMTAG_TRIGGERSCRIPTS, rpm.RPMTAG_TRIGGERSCRIPTPROG,
    rpm.RPMTAG_FILETRIGGERNAME, rpm.RPMTAG_FILETRIGGERSCRIPTS,
    rpm.RPMTAG_FILETRIGGERSCRIPTPROG,
    rpm.RPMTAG_TRANSFILETRIGGERNAME, rpm.RPMTAG_TRANSFILETRIGGERSCRIPTS,
    rpm.RPMTAG_TRANSFILETRIGGERSCRIPTPROG,
)

# One result of "rpmkeys -Kv": "    <label>[, key ...]: <word>[ (<message>)]".
_RESULT = re.compile(
    r"\s+(?P<label>[^:]*\b(?P<kind>signature|digest))"
    r"(?:, key (?:ID|fingerprint):? [0-9A-Fa-f]+)?"
    r": (?P<word>[A-Z]+)(?: \(.*\))?"
)
_WORDS = {
    "digest": frozenset({"OK", "BAD", "NOTFOUND"}),
    "signature": frozenset({"OK", "BAD", "NOTFOUND", "NOKEY", "NOTTRUSTED"}),
}
_STRONG_DIGEST = re.compile(
    r"(Header|Payload) SHA(?:256|384|512|3-256|3-384|3-512)(?: ALT)? digest")


@dataclass(frozen=True)
class RpmFile:
    path: str                                   # undecodable bytes are surrogate-escaped
    is_dir: bool
    is_ghost: bool
    mode: int = 0o755                           # permission bits only
    user: str = "root"
    group: str = "root"


@dataclass(frozen=True)
class RpmInfo:
    build: RpmBuild
    vendor: str | None
    summary: str | None
    license: str | None
    size: int                                   # installed size in bytes
    files: tuple[RpmFile, ...]
    has_scripts: bool                           # any scriptlet or trigger
    is_source: bool

    @property
    def file_count(self) -> int:
        return len(self.files)


def read_header(path: Path) -> RpmInfo:
    """Read the header of an RPM file; InstallError if that is not possible.

    Signatures are not checked here. That is the job of signature_state().
    """
    try:
        # O_NONBLOCK: opening a FIFO must not hang.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError) as error:
        raise InstallError(f"The package cannot be read: {error}") from error
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InstallError("The package cannot be read: it is not a regular file.")
        ts = rpm.TransactionSet()
        # Without this, rpm loads the trusted keys from its database.
        ts.setVSFlags(rpm._RPMVSF_NOSIGNATURES)
        return _info(ts.hdrFromFdno(fd))
    except (rpm.error, OSError, ValueError, TypeError, KeyError) as error:
        raise InstallError("This is not a readable RPM package.") from error
    finally:
        os.close(fd)


def _info(header: Any) -> RpmInfo:
    build = _build(header)
    if not (build.name and build.version and build.release and build.arch):
        raise ValueError("incomplete header")
    return RpmInfo(
        build=build,
        vendor=header[rpm.RPMTAG_VENDOR],
        summary=header[rpm.RPMTAG_SUMMARY],
        license=header[rpm.RPMTAG_LICENSE],
        size=header[rpm.RPMTAG_LONGSIZE] or 0,
        files=_files(header),
        has_scripts=any(tag in header for tag in _SCRIPT_TAGS),
        is_source=bool(header.isSource()),
    )


def _files(header: Any) -> tuple[RpmFile, ...]:
    files = tuple(
        RpmFile(item.name, stat.S_ISDIR(item.mode), bool(item.fflags & rpm.RPMFILE_GHOST),
                stat.S_IMODE(item.mode), item.user, item.group)
        for item in rpm.files(header)
    )
    # A file left out here would also be left out of the check for overwritten files.
    if len(files) != len(header[rpm.RPMTAG_BASENAMES] or ()):
        raise ValueError("inconsistent file list")
    return files


def _build(header: Any, *, installed: bool = False) -> RpmBuild:
    return RpmBuild(
        name=header[rpm.RPMTAG_NAME] or "",
        epoch=header[rpm.RPMTAG_EPOCH] or 0,
        version=header[rpm.RPMTAG_VERSION] or "",
        release=header[rpm.RPMTAG_RELEASE] or "",
        arch=header[rpm.RPMTAG_ARCH] or "",     # gpg-pubkey entries have none
        header_sha256=header[rpm.RPMTAG_SHA256HEADER] or None,
        install_tid=header[rpm.RPMTAG_INSTALLTID] if installed else None,
    )


def header_blockers(info: RpmInfo) -> list[Notice]:
    blockers = []
    if info.is_source:
        blockers.append(Notice(
            "source-rpm", "This package contains source code, not an installable program."))
    if not rpm.archscore(info.build.arch):
        blockers.append(Notice(
            "wrong-arch",
            f"This package is for another type of computer ({info.build.arch})."))
    try:
        check_names(info.build)
    except InstallError as error:
        blockers.append(Notice("bad-name", str(error)))
    return blockers


def signature_state(path: Path, ctx: Context) -> SignatureState:
    """What rpmkeys says about the signatures and digests; "bad" whenever in doubt."""
    target = os.path.abspath(path)              # absolute, so never taken for an option
    try:
        result = ctx.runner.run([RPMKEYS, "-Kv", target], timeout=RPMKEYS_TIMEOUT,
                                env={"LC_ALL": "C"})
    except RunError:
        return "bad"
    # rpmkeys prints the path first. It may contain line breaks and text that looks
    # like a result, so only what follows the whole path is parsed.
    heading = os.fsencode(target) + b":\n"
    if not result.stdout.startswith(heading):
        return "bad"
    text = result.stdout.removeprefix(heading).decode("utf-8", errors="replace")
    return _judge(text, result.code)


def _judge(text: str, code: int) -> SignatureState:
    """An ordered rule: the first match decides."""
    signatures: list[str] = []
    strong: set[str] = set()                    # "Header", "Payload"
    lines = [line for line in text.split("\n") if line.strip()]
    if not lines:
        return "bad"
    for line in lines:
        match = _RESULT.fullmatch(line)
        if match is None:
            return "bad"
        word, kind = match["word"], match["kind"]
        if word == "BAD" or word not in _WORDS[kind]:
            return "bad"
        if kind == "signature":
            signatures.append(word)
        elif word == "OK" and (digest := _STRONG_DIGEST.fullmatch(match["label"])):
            strong.add(digest[1])
    if strong != {"Header", "Payload"}:
        return "no-digest"
    if "NOKEY" in signatures or "NOTTRUSTED" in signatures:
        return "unknown-key"
    if "OK" in signatures:
        return "trusted" if code == 0 else "bad"
    return "unsigned"                           # only NOTFOUND, or no signature lines


class SystemRpmDatabase:
    """The computer's rpm database, read-only.

    Every call opens it again, so it sees what dnf5 changed in the meantime.
    """

    def builds(self, name: str) -> list[RpmBuild]:
        # The lookup is exact already; comparing again keeps it so.
        return [b for b in _installed("name", name) if b.name == name]

    def snapshot(self) -> frozenset[RpmBuild]:
        return frozenset(b for b in _installed() if b.name != "gpg-pubkey")

    def details(self, build: RpmBuild) -> RpmDetails:
        """What the header of an installed build says; InstallError if it is not installed."""
        found = _matching(lambda header: (header[rpm.RPMTAG_VENDOR], _files(header))
                          if _same(_build(header, installed=True), build) else None,
                          "name", build.name)
        details = [item for item in found if item is not None]
        if len(details) != 1:
            raise InstallError(f"{build.nevra} is no longer installed.")
        [(vendor, files)] = details
        # rpm leaves a file alone when another package owns it too.
        ghosts = tuple(item.path for item in files if item.is_ghost
                       and all(_same(owner, build)
                               for owner in _installed("basenames", item.path)))
        return RpmDetails(vendor, ghosts)

    def owners(self, path: str) -> list[str]:
        return sorted({b.name for b in _installed("basenames", path)})

    def files(self, name: str) -> frozenset[str]:
        """Every path that installed builds of this name own, as they spell it."""
        found = _matching(lambda header: header[rpm.RPMTAG_FILENAMES] or ()
                          if header[rpm.RPMTAG_NAME] == name else (), "name", name)
        return frozenset(path for paths in found for path in paths)


def _same(one: RpmBuild, other: RpmBuild) -> bool:
    """Also the same installation, which comparing two builds leaves out."""
    return one == other and one.install_tid == other.install_tid


def _installed(index: str | None = None, key: str = "") -> list[RpmBuild]:
    return _matching(lambda header: _build(header, installed=True), index, key)


def _matching(read: Callable[[Any], Any], index: str | None = None, key: str = "") -> list[Any]:
    """What "read" makes of the matching packages.

    A database that cannot be read must never look like "none".
    """
    try:
        ts = rpm.TransactionSet()
        # Bytes, because rpm refuses text with surrogate escapes.
        query = () if index is None else (index, os.fsencode(key))
        found = [read(header) for header in ts.dbMatch(*query)]
        # rpm creates a missing database and reports it as empty.
        if not found and next(iter(ts.dbMatch()), None) is None:
            raise InstallError("The rpm database is empty or missing.")
    except (rpm.error, OSError, ValueError, TypeError, KeyError) as error:
        raise InstallError("The rpm database cannot be read.") from error
    return found
