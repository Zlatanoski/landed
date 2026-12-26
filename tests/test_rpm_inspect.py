"""rpm_inspect: header, blockers, signature state and the rpm database reader.

Files in data/ named rpmkeys_*.txt are real output of rpmkeys 6.1.0 with the path
replaced by @PATH@, except rpmkeys_handwritten_*.txt, which no sample produced.
"""

from __future__ import annotations

import os
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import rpm

from app_installer.handlers import rpm_inspect
from app_installer.handlers.base import Context, InstallError, RpmBuild, RpmDetails
from app_installer.handlers.rpm_inspect import (
    RpmFile, RpmInfo, SystemRpmDatabase, header_blockers, read_header, signature_state,
)
from app_installer.system import RunError, RunResult, SubprocessRunner
from conftest import FakeRunner

DATA = Path(__file__).parent / "data"
SHA = "ab" * 32
real_rpm = pytest.mark.skipif(
    "APP_INSTALLER_REAL_RPM" not in os.environ,
    reason="set APP_INSTALLER_REAL_RPM to an RPM file to run this")


# A minimal RPM file. rpmbuild is not among the tools that tests may run.

_INT16, _INT32, _STRING, _BIN, _ARRAY, _I18N = 3, 4, 6, 7, 8, 9
_TYPES = {
    "EPOCH": _INT32, "SIZE": _INT32, "FILEMODES": _INT16, "FILEFLAGS": _INT32,
    "DIRINDEXES": _INT32, "BASENAMES": _ARRAY, "DIRNAMES": _ARRAY,
    "SUMMARY": _I18N, "TRIGGERNAME": _ARRAY, "TRIGGERSCRIPTS": _ARRAY,
    "FILETRIGGERNAME": _ARRAY, "SOURCEPACKAGE": _INT32,
    "FILEUSERNAME": _ARRAY, "FILEGROUPNAME": _ARRAY,
}


def _header(entries: dict[int, tuple[int, Any]], region: int) -> bytes:
    """A header whose entries all lie inside one immutable region, as rpm requires."""
    index, store = b"", b""
    for tag, (kind, value) in sorted(entries.items()):
        values = value if isinstance(value, list) else [value]
        if kind in (_INT16, _INT32):
            size = 2 if kind == _INT16 else 4
            store += b"\0" * (-len(store) % size)
            data = b"".join(v.to_bytes(size, "big") for v in values)
        else:
            data = b"".join(os.fsencode(v) + b"\0" for v in values)
        index += struct.pack(">iIiI", tag, kind, len(store), len(values))
        store += data
    count = len(entries) + 1
    index = struct.pack(">iIiI", region, _BIN, len(store), 16) + index
    store += struct.pack(">iIiI", region, _BIN, -16 * count, 16)
    return b"\x8e\xad\xe8\x01\0\0\0\0" + struct.pack(">II", count, len(store)) + index + store


def make_rpm(path: Path, *, sha256: str | None = None, **tags: Any) -> Path:
    fields = {"NAME": "demo", "VERSION": "1.0", "RELEASE": "1", "ARCH": "noarch",
              "OS": "linux", "SUMMARY": "A demo", "LICENSE": "MIT", "SIZE": 12,
              "SOURCERPM": "demo-1.0-1.src.rpm", "PAYLOADFORMAT": "cpio"} | tags
    main = _header(
        {getattr(rpm, f"RPMTAG_{name}"): (_TYPES.get(name, _STRING), value)
         for name, value in fields.items() if value is not None}, 63)
    signature = {1000: (_INT32, len(main))}
    if sha256 is not None:
        signature[273] = (_STRING, sha256)
    raw = _header(signature, 62)
    lead = struct.pack(">4sBBHH66sHH16x", b"\xed\xab\xee\xdb", 3, 0, 0, 1, b"demo", 1, 5)
    path.write_bytes(lead + raw + b"\0" * (-len(raw) % 8) + main)
    return path


def _info(tmp_path: Path, **tags: Any) -> RpmInfo:
    return read_header(make_rpm(tmp_path / "x.rpm", **tags))


def _codes(info: RpmInfo) -> list[str]:
    return [notice.code for notice in header_blockers(info)]


# read_header

def test_header_fields(tmp_path: Path) -> None:
    info = _info(tmp_path, EPOCH=2, VENDOR="ACME <b>")
    assert info.build == RpmBuild("demo", 2, "1.0", "1", "noarch", None)
    assert info.build.nevra == "demo-2:1.0-1.noarch"
    assert info.build.install_tid is None
    assert (info.vendor, info.summary, info.license, info.size) == (
        "ACME <b>", "A demo", "MIT", 12)
    assert (info.files, info.file_count) == ((), 0)
    assert not info.has_scripts and not info.is_source
    assert _codes(info) == []


def test_missing_optional_fields(tmp_path: Path) -> None:
    info = _info(tmp_path, SUMMARY=None, LICENSE=None, SIZE=None)
    assert info.build.epoch == 0
    assert info.build.header_sha256 is None
    assert (info.vendor, info.summary, info.license, info.size) == (None, None, None, 0)


def test_files_with_folder_and_ghost_flags(tmp_path: Path) -> None:
    info = _info(tmp_path, BASENAMES=["bad\udcff", "demo", "run"], DIRNAMES=["/opt/", "/var/"],
                 DIRINDEXES=[0, 0, 1], FILEMODES=[0o100644, 0o043775, 0o100644],
                 FILEFLAGS=[0, 0, rpm.RPMFILE_GHOST],
                 FILEUSERNAME=["root", "alice", "root"], FILEGROUPNAME=["root", "staff", "root"])
    assert info.files == (
        RpmFile("/opt/bad\udcff", False, False, 0o644, "root", "root"),
        RpmFile("/opt/demo", True, False, 0o3775, "alice", "staff"),
        RpmFile("/var/run", False, True, 0o644, "root", "root"))
    assert info.file_count == 3


def test_an_inconsistent_file_list_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InstallError):
        _info(tmp_path, BASENAMES=["a", "b"], DIRNAMES=["/opt/"], DIRINDEXES=[0],
              FILEMODES=[0o100644] * 2, FILEFLAGS=[0, 0],
              FILEUSERNAME=["root"] * 2, FILEGROUPNAME=["root"] * 2)


@pytest.mark.parametrize("tags", [
    {"PREIN": "true"}, {"POSTINPROG": "/sbin/ldconfig"}, {"POSTUN": "true"},
    {"PRETRANS": "true"}, {"VERIFYSCRIPT": "true"}, {"TRIGGERSCRIPTS": ["true"]},
    {"TRIGGERNAME": ["bash"]}, {"FILETRIGGERNAME": ["/usr/lib"]},
], ids=lambda tags: next(iter(tags)))
def test_scripts_and_triggers_are_noticed(tmp_path: Path, tags: dict[str, Any]) -> None:
    assert _info(tmp_path, **tags).has_scripts


def test_unreadable_files_are_install_errors(tmp_path: Path) -> None:
    text = tmp_path / "text.rpm"
    text.write_text("Not Found")
    cut = make_rpm(tmp_path / "cut.rpm")
    cut.write_bytes(cut.read_bytes()[:200])
    fifo = tmp_path / "fifo.rpm"
    os.mkfifo(fifo)
    for path in (text, cut, fifo, tmp_path, tmp_path / "missing.rpm"):
        with pytest.raises(InstallError):
            read_header(path)


@pytest.mark.parametrize("field", ["NAME", "VERSION", "RELEASE", "ARCH"])
def test_a_header_without_an_identity_is_refused(tmp_path: Path, field: str) -> None:
    with pytest.raises(InstallError):
        _info(tmp_path, **{field: None})


# header_blockers

def test_a_source_package_is_blocked_whatever_its_arch(tmp_path: Path) -> None:
    info = _info(tmp_path, SOURCERPM=None, SOURCEPACKAGE=1)
    assert info.build.arch == "noarch" and info.is_source
    assert _codes(info) == ["source-rpm"]


def test_wrong_arch(tmp_path: Path) -> None:
    assert _codes(_info(tmp_path, ARCH="s390x")) == ["wrong-arch"]


@pytest.mark.parametrize("arch", ["noarch", os.uname().machine])
def test_usable_arch(tmp_path: Path, arch: str) -> None:
    assert _codes(_info(tmp_path, ARCH=arch)) == []


@pytest.mark.parametrize("tags", [
    {"NAME": "a*b"}, {"NAME": "/usr/bin/bash"}, {"NAME": "a b"}, {"NAME": "-demo"},
    {"NAME": "demo\n"}, {"NAME": "dem\udcff"}, {"VERSION": "1*"}, {"RELEASE": "1/2"},
])
def test_bad_name(tmp_path: Path, tags: dict[str, str]) -> None:
    assert _codes(_info(tmp_path, **tags)) == ["bad-name"]


def test_bad_arch_name(tmp_path: Path) -> None:
    assert _codes(_info(tmp_path, ARCH="x86*")) == ["wrong-arch", "bad-name"]


# signature_state

def _state(ctx: Context, runner: FakeRunner, output: str | bytes, code: int,
           path: Path = Path("/tmp/some.rpm")) -> str:
    data = output.encode() if isinstance(output, str) else output
    runner.script("rpmkeys", RunResult(code, data.replace(b"@PATH@", os.fsencode(path)), b""))
    return signature_state(path, ctx)


@pytest.mark.parametrize(("fixture", "code", "expected"), [
    ("trusted", 0, "trusted"),
    ("trusted", 1, "bad"),                      # only OK lines, yet it failed
    ("unknown_key", 1, "unknown-key"),
    ("handwritten_not_trusted", 1, "unknown-key"),
    ("unsigned", 1, "unsigned"),
    ("unsigned", 0, "unsigned"),
    ("signed_bad_payload", 1, "bad"),
    ("unknown_key_bad_payload", 1, "bad"),
    ("truncated", 1, "bad"),
    ("truncated_header", 1, "bad"),
    ("not_an_rpm", 1, "bad"),
    ("old_signed", 1, "no-digest"),
    ("old_unsigned", 1, "no-digest"),
    ("handwritten_new_word", 0, "bad"),
])
def test_signature_states(ctx: Context, fake_runner: FakeRunner,
                          fixture: str, code: int, expected: str) -> None:
    output = (DATA / f"rpmkeys_{fixture}.txt").read_bytes()
    assert _state(ctx, fake_runner, output, code) == expected


SIGNED = "    Header OpenPGP V4 RSA/SHA512 signature, key ID fd533c07c264648f: OK\n"
HEADER = "    Header SHA256 digest: OK\n"
PAYLOAD = "    Payload SHA256 digest: OK\n"


@pytest.mark.parametrize(("lines", "expected"), [
    (SIGNED + HEADER + PAYLOAD, "trusted"),
    (HEADER + PAYLOAD, "unsigned"),
    (SIGNED + HEADER, "no-digest"),
    (SIGNED + PAYLOAD, "no-digest"),
    (SIGNED + "    Header SHA1 digest: OK\n    MD5 digest: OK\n", "no-digest"),
    (SIGNED + HEADER + "    Payload SHA3-256 digest: OK\n", "trusted"),
    (SIGNED + SIGNED.replace(": OK", ": NOKEY") + HEADER + PAYLOAD, "unknown-key"),
    (SIGNED + HEADER + PAYLOAD + "    Something new: OK\n", "bad"),
    (SIGNED + HEADER + PAYLOAD + "    something without a result\n", "bad"),
    (SIGNED + HEADER + PAYLOAD.replace("OK", "NOKEY"), "bad"),
    (SIGNED + HEADER + "    Payload SHA256 digest: BAD (x digest: OK (y))\n", "bad"),
    (SIGNED + HEADER + PAYLOAD + "Header SHA256 digest: OK\n", "bad"),
    ("", "bad"),
])
def test_ordered_rule(ctx: Context, fake_runner: FakeRunner, lines: str, expected: str) -> None:
    assert _state(ctx, fake_runner, "@PATH@:\n" + lines, 0) == expected


def test_a_file_name_cannot_forge_results(ctx: Context, fake_runner: FakeRunner) -> None:
    path = Path("/tmp/x:\n" + SIGNED + HEADER + PAYLOAD + ".rpm")
    assert _state(ctx, fake_runner, "@PATH@:\n", 0, path) == "bad"
    unsigned = (DATA / "rpmkeys_unsigned.txt").read_bytes()
    assert _state(ctx, fake_runner, unsigned, 0, path) == "unsigned"


def test_output_about_another_file_is_bad(ctx: Context, fake_runner: FakeRunner) -> None:
    assert _state(ctx, fake_runner, "/tmp/other.rpm:\n" + SIGNED + HEADER + PAYLOAD, 0) == "bad"


def test_undecodable_file_name(ctx: Context, fake_runner: FakeRunner) -> None:
    output = "@PATH@:\n" + SIGNED + HEADER + PAYLOAD
    assert _state(ctx, fake_runner, output, 0, Path("/tmp/\udcff.rpm")) == "trusted"


def test_rpmkeys_that_cannot_run_is_bad(ctx: Context, fake_runner: FakeRunner) -> None:
    fake_runner.script("rpmkeys", RunError("rpmkeys timed out"))
    assert signature_state(Path("/tmp/some.rpm"), ctx) == "bad"


def test_rpmkeys_command(ctx: Context, fake_runner: FakeRunner, tmp_path: Path,
                         monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    fake_runner.script("rpmkeys", RunResult(1, b"", b""))
    signature_state(Path("--import.rpm"), ctx)
    (call,) = fake_runner.calls
    assert call.argv == ["/usr/bin/rpmkeys", "-Kv", f"{tmp_path}/--import.rpm"]
    assert (call.timeout, call.env) == (30, {"LC_ALL": "C"})


# SystemRpmDatabase

class _Header(dict):
    def __missing__(self, key: int) -> None:
        return None


def _entry(name: str, version: str = "1", arch: str | None = "x86_64",
           epoch: int | None = None, tid: int = 100) -> _Header:
    return _Header({
        rpm.RPMTAG_NAME: name, rpm.RPMTAG_VERSION: version, rpm.RPMTAG_RELEASE: "1",
        rpm.RPMTAG_ARCH: arch, rpm.RPMTAG_EPOCH: epoch, rpm.RPMTAG_SHA256HEADER: SHA,
        rpm.RPMTAG_INSTALLTID: tid,
    })


Answer = Callable[..., list[_Header]]


@pytest.fixture
def rpmdb(monkeypatch: pytest.MonkeyPatch) -> Callable[[Answer], list[tuple]]:
    """Replace the rpm library's lookup; returns the list of queries."""
    def install(answer: Answer) -> list[tuple]:
        queries: list[tuple] = []

        class Fake:
            def dbMatch(self, *query: Any) -> list[_Header]:
                queries.append(query)
                return answer(*query)

        monkeypatch.setattr(rpm_inspect.rpm, "TransactionSet", Fake)
        return queries
    return install


def test_builds(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    queries = rpmdb(lambda *q: [_entry("demo", "1", tid=5), _entry("demo", "2", "i686", 3),
                                _entry("demo-libs")])
    builds = SystemRpmDatabase().builds("demo")
    assert builds == [RpmBuild("demo", 0, "1", "1", "x86_64", SHA),
                      RpmBuild("demo", 3, "2", "1", "i686", SHA)]
    assert [b.install_tid for b in builds] == [5, 100]
    assert queries == [("name", b"demo")]


def test_a_pattern_matches_nothing(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    rpmdb(lambda *q: [_entry("demo")])
    assert SystemRpmDatabase().builds("dem*") == []


def test_snapshot_leaves_out_keys(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    rpmdb(lambda *q: [_entry("demo"), _entry("gpg-pubkey", arch=None)])
    assert SystemRpmDatabase().snapshot() == {RpmBuild("demo", 0, "1", "1", "x86_64", SHA)}


def test_owners(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    queries = rpmdb(lambda *q: [_entry("b"), _entry("a"), _entry("a", arch="i686")])
    assert SystemRpmDatabase().owners("/opt/\udcff") == ["a", "b"]
    assert queries == [("basenames", b"/opt/\xff")]


def test_files_of_every_installed_build(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    old = _with_files(_entry("demo", "1"), ("old", 0), ("both", 0))
    new = _with_files(_entry("demo", "2"), ("both", 0), ("ghost", rpm.RPMFILE_GHOST),
                      (b"bad\xff", 0))
    other = _with_files(_entry("demo-libs"), ("lib", 0))
    queries = rpmdb(lambda *q: [old, new, _with_files(_entry("demo", "3")), other])
    assert SystemRpmDatabase().files("demo") == {
        "/opt/old", "/opt/both", "/opt/ghost", "/opt/bad\udcff"}
    assert queries == [("name", b"demo")]


def test_nothing_found(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    rpmdb(lambda *q: [] if q else [_entry("bash")])
    assert SystemRpmDatabase().builds("demo") == []
    assert SystemRpmDatabase().owners("/opt/demo") == []
    assert SystemRpmDatabase().files("demo") == frozenset()


def _with_files(entry: _Header, *files: tuple[str | bytes, int]) -> rpm.hdr:
    """A header that rpm.files() can read, with files in /opt, as (name, flags)."""
    header = rpm.hdr()
    values = entry | {
        rpm.RPMTAG_VENDOR: "ACME", rpm.RPMTAG_DIRNAMES: ["/opt/"],
        rpm.RPMTAG_BASENAMES: [name for name, _ in files],
        rpm.RPMTAG_DIRINDEXES: [0] * len(files),
        rpm.RPMTAG_FILEFLAGS: [flags for _, flags in files],
        rpm.RPMTAG_FILEMODES: [0o100644] * len(files),
        rpm.RPMTAG_FILEUSERNAME: ["root"] * len(files),
        rpm.RPMTAG_FILEGROUPNAME: ["root"] * len(files)}
    for tag, value in values.items():
        if value not in (None, []):
            header[tag] = value
    return header


def test_details(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    ghost = rpm.RPMFILE_GHOST
    old = _with_files(_entry("demo", "1", tid=5), ("old", ghost))
    new = _with_files(_entry("demo", "2", tid=6), ("file", 0), ("ours", ghost), ("shared", ghost),
                      ("both", ghost))
    owners = {b"/opt/ours": [new], b"/opt/shared": [new, _entry("other")],
              b"/opt/both": [new, old], b"/opt/old": [old]}
    rpmdb(lambda index, key: [old, new, _entry("demo-libs")] if index == "name" else owners[key])
    database = SystemRpmDatabase()
    first, second = database.builds("demo")
    assert database.details(second) == RpmDetails("ACME", ("/opt/ours",))
    assert database.details(first) == RpmDetails("ACME", ("/opt/old",))
    for other in (RpmBuild("demo", 0, "3", "1", "x86_64", SHA, 6),
                  RpmBuild("demo", 0, "2", "1", "x86_64", SHA, 7)):
        with pytest.raises(InstallError, match="no longer installed"):
            database.details(other)


def test_details_without_files(rpmdb: Callable[[Answer], list[tuple]]) -> None:
    rpmdb(lambda *q: [_with_files(_entry("demo"))])
    database = SystemRpmDatabase()
    [build] = database.builds("demo")
    assert database.details(build).ghosts == ()


def _broken(*query: Any) -> list[_Header]:
    raise rpm.error("rpmdb open failed")


@pytest.mark.parametrize("answer", [_broken, lambda *q: []], ids=["unreadable", "empty"])
def test_an_unusable_database_is_never_reported_as_no_package(
        rpmdb: Callable[[Answer], list[tuple]], answer: Answer) -> None:
    rpmdb(answer)
    database = SystemRpmDatabase()
    for read in (lambda: database.builds("demo"), database.snapshot,
                 lambda: database.owners("/opt/demo"), lambda: database.files("demo"),
                 lambda: database.details(RpmBuild("demo", 0, "1", "1", "x86_64", SHA))):
        with pytest.raises(InstallError):
            read()


# Opt-in: a real file, the real rpmkeys and the real database, all read-only

@real_rpm
def test_real_file(ctx: Context) -> None:
    path = Path(os.environ["APP_INSTALLER_REAL_RPM"])
    info = read_header(path)
    assert info.build.nevra and info.file_count == len(info.files)
    real = Context(ctx.paths, ctx.config, SubprocessRunner(), ctx.records)
    assert signature_state(path, real) in {"trusted", "unknown-key", "unsigned", "no-digest"}


@real_rpm
@pytest.mark.real_rpmdb
def test_real_database() -> None:
    database = SystemRpmDatabase()
    (build,) = database.builds("rpm")
    assert build.header_sha256 and build.install_tid
    assert build in database.snapshot()
    assert all(b.name != "gpg-pubkey" for b in database.snapshot())
    assert database.builds("rp*") == [] and database.builds("rpm-") == []
    assert database.owners("/usr/bin/rpm") == ["rpm"]
    assert database.details(build).vendor
    assert "/usr/bin/rpm" in database.files("rpm")
    assert database.owners("/usr/bin/no-such-program") == []
