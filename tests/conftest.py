"""Test isolation and shared fixtures.

Every test runs with HOME and the XDG variables pointing at a temporary folder.
An audit hook additionally blocks writes to the real home through any path, and
real runs of commands that would change the user's system.
"""

from __future__ import annotations

import getopt
import hashlib
import os
import pwd
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import rpm

from app_installer.config import Config
from app_installer.handlers.base import Context, InstallError
from app_installer.model import (
    CleanupEffect, Plan, Record, RecordedPath, merge_extra, same_installation, shorten_path,
)
from app_installer.paths import Paths
from app_installer.system import LaunchResult, RunError, RunResult

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT = Path(__file__).resolve().parent.parent
_TEMP = os.path.realpath(tempfile.gettempdir())


def _real_homes() -> tuple[str, ...]:
    homes = {os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)}
    env_home = os.environ.get("HOME", "")
    # A HOME inside the temp folder is already a throwaway one (nested pytest).
    if os.path.isabs(env_home) and not _inside(os.path.realpath(env_home), _TEMP):
        homes.add(os.path.realpath(env_home))
    return tuple(homes - {"/"})


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


REAL_HOMES = _real_homes()
# Writes allowed even though these may lie inside the real home.
_WRITABLE = (str(PROJECT), _TEMP)
FORBIDDEN_COMMANDS = frozenset(
    {"pkexec", "sudo", "dnf", "dnf5", "rpm", "gio", "gtk-launch",
     "update-desktop-database", "kbuildsycoca6", "systemd-cat", "journalctl",
     "kdialog", "zenity", "notify-send"}
)
# The FakeRunner never invents a successful reply for these.
NEEDS_REPLY = frozenset({"pkexec", "dnf5", "rpm", "rpmkeys"})
# Short and long options of the commands that only start another command.
_WRAPPERS = {
    "env": ("i0vu:C:a:S:", [
        "ignore-environment", "null", "debug", "unset=", "chdir=", "argv0=", "split-string=",
        "block-signal=?", "default-signal=?", "ignore-signal=?", "list-signal-handling",
        "help", "version"]),
    "pkexec": ("u:", ["user=", "disable-internal-agent", "keep-cwd", "help", "version"]),
}


class IsolationViolation(BaseException):
    """Not an Exception, so that "except Exception" or "except OSError" cannot hide it."""


# Every violation is also recorded, so one swallowed in a worker thread still fails.
violations: list[str] = []


def _violate(message: str) -> None:
    violations.append(message)
    raise IsolationViolation(message)


def _check_write(path: Any, dir_fd: Any = None, *, follow: bool = True) -> None:
    if isinstance(path, int) or path is None:
        return
    text = os.fsdecode(path)
    if not os.path.isabs(text):
        if isinstance(dir_fd, int) and dir_fd >= 0:
            text = os.path.join(os.readlink(f"/proc/self/fd/{dir_fd}"), text)
        else:
            text = os.path.abspath(text)
    if follow:
        real = os.path.realpath(text)
    else:  # removing or renaming a symlink acts on the link itself
        parent, name = os.path.split(text.rstrip("/"))
        real = os.path.join(os.path.realpath(parent), name)
    if any(_inside(real, home) for home in REAL_HOMES):
        if not any(_inside(real, root) for root in _WRITABLE):
            _violate(f"write to the real home: {real}")


def _unwrap(args: list[str], path: str) -> tuple[list[str], str]:
    """The command that env or pkexec starts, and the PATH used to find it."""
    name = os.path.basename(args[0])
    rest = args[1:]
    split = True
    while split:
        split = False
        try:
            options, rest = getopt.getopt(rest, *_WRAPPERS[name])
        except getopt.GetoptError as error:
            _violate(f"cannot tell what {name} starts: {error}")
        for option, value in options:
            if option in ("-i", "--ignore-environment") or (
                    option in ("-u", "--unset") and value == "PATH"):
                path = os.defpath
            elif option in ("-S", "--split-string"):
                rest, split = shlex.split(value) + rest, True
    if name == "pkexec":
        return rest, os.defpath
    while rest and (rest[0] == "-" or "=" in rest[0]):
        if rest[0] == "-":
            path = os.defpath
        elif rest[0].startswith("PATH="):
            path = rest[0].removeprefix("PATH=")
        rest = rest[1:]
    return rest, path


def _commands(args: list[str], path: str = os.defpath) -> Iterator[tuple[str, str]]:
    """The command and every command it starts through env or pkexec, each with its PATH."""
    while args:
        yield args[0], path
        if os.path.basename(args[0]) not in _WRAPPERS:
            return
        args, path = _unwrap(args, path)


def _check_command(executable: Any, argv: Any, env: Any = None) -> None:
    first = argv[0] if executable is None else executable
    args = [os.fsdecode(a) for a in (first, *argv[1:])]
    for command, path in _commands(args, os.pathsep.join(os.get_exec_path(env))):
        name = os.path.basename(command)
        if name not in FORBIDDEN_COMMANDS:
            continue
        found = command if "/" in command else shutil.which(command, path=path)
        # A fake script built by a test in the temp folder is fine.
        if found is None or not _inside(os.path.realpath(found), _TEMP):
            _violate(f"real run of {name}")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _audit(event: str, args: tuple) -> None:
    if event == "open":
        path, mode, flags = args
        if (isinstance(mode, str) and set(mode) & set("wax+")) or (
            isinstance(flags, int) and flags & _WRITE_FLAGS
        ):
            _check_write(path)
    elif event == "os.mkdir":
        _check_write(args[0], args[2], follow=False)
    elif event in ("os.remove", "os.rmdir"):
        _check_write(args[0], args[1], follow=False)
    elif event == "shutil.rmtree":
        _check_write(args[0], args[1] if len(args) > 1 else None, follow=False)
    elif event == "os.rename":
        _check_write(args[0], args[2], follow=False)
        _check_write(args[1], args[3], follow=False)
    elif event == "os.symlink":
        _check_write(args[1], args[2], follow=False)
    elif event == "os.link":
        _check_write(args[0], args[2], follow=False)
        _check_write(args[1], args[3], follow=False)
    elif event in ("os.chmod", "os.chown"):
        _check_write(args[0], args[-1])
    elif event == "os.utime":
        _check_write(args[0], args[3])
    elif event in ("os.truncate", "os.setxattr", "os.removexattr"):
        _check_write(args[0])
    elif event == "subprocess.Popen":
        _check_command(args[0], args[1], args[3])


sys.addaudithook(_audit)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "real_rpmdb: this opt-in test may read the computer's own rpm database")


# Fixtures

@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    home.mkdir()
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / ".local" / "state"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    # Never exists, so no test depends on the apps installed on this machine.
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "system-data"))

    def guarded_home(cls: type[Path]) -> Path:
        current = Path(os.path.expanduser("~"))
        if os.path.realpath(current) in REAL_HOMES:
            _violate("Path.home() would return the real home")
        return cls(current)

    monkeypatch.setattr(Path, "home", classmethod(guarded_home))
    before = len(violations)
    yield home
    new = violations[before:]
    if new:
        pytest.fail("isolation violated: " + "; ".join(new))


_RPMDB_READS = ("dbMatch", "dbIndex", "dbCookie", "openDB", "check")
_RPMDB_WRITES = ("run", "initDB", "rebuildDB")


@pytest.fixture(autouse=True)
def guarded_rpmdb(request: pytest.FixtureRequest, isolated_home: Path,
                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests away from the real rpm database; the marker allows reading only."""
    def blocked(name: str) -> Callable[..., Any]:
        return lambda *args, **kwargs: _violate(f"use of the real rpm database: {name}")

    may_read = request.node.get_closest_marker("real_rpmdb") is not None
    for name in _RPMDB_WRITES if may_read else _RPMDB_READS + _RPMDB_WRITES:
        monkeypatch.setattr(rpm.TransactionSet, name, blocked(name))
    # rpm.ts is the C base class, which cannot be patched itself.
    monkeypatch.setattr(rpm, "ts", rpm.TransactionSet)


@pytest.fixture
def paths(isolated_home: Path) -> Paths:
    return Paths.from_env(os.environ)


@dataclass
class Call:
    argv: list[str]
    timeout: float | None
    stdin: bytes | None
    max_output: int
    on_line: Callable[[str], None] | None
    env: dict[str, str] | None = None

    @property
    def name(self) -> str:
        return os.path.basename(self.argv[0])


@dataclass
class Launch:
    argv: list[str]
    cwd: Path
    watch: float
    cancelled: Callable[[], bool]


# A scripted reply: a result, an exception to raise, or a function of argv that
# does the side effect and returns a result (None means success).
Reply = (RunResult | LaunchResult | BaseException
         | Callable[[list[str]], "RunResult | LaunchResult | None"])


class FakeRunner:
    """A Runner that records every call and never starts a process.

    Unscripted commands succeed with no output, except those in NEEDS_REPLY, which
    fail the test. Replies are used in order and the last one repeats. A command run
    through pkexec looks for a reply to "pkexec <command>" (such as "pkexec rpm")
    first, then to "pkexec", and never uses the reply of the plain command.

    launch() uses the replies to "launch", each a LaunchResult or something that gives
    one, and fails the test without any. Its calls are in launches, not in calls.
    """

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.launches: list[Launch] = []
        self._replies: dict[str, list[Reply]] = {}

    def script(self, name: str, *replies: Reply) -> None:
        self._replies[name] = list(replies)

    def argvs(self, name: str | None = None) -> list[list[str]]:
        return [c.argv for c in self.calls if name is None or c.name == name]

    def run(self, argv: Sequence[str], *, timeout: float | None,
            stdin: bytes | None = None, max_output: int = 16 * 2**20,
            on_line: Callable[[str], None] | None = None,
            env: Mapping[str, str] | None = None) -> RunResult:
        assert not isinstance(argv, str), "argv must be a list, not a shell string"
        call = Call([os.fspath(a) for a in argv], timeout, stdin, max_output, on_line,
                    None if env is None else dict(env))
        self.calls.append(call)
        names = [os.path.basename(command) for command, _ in _commands(call.argv)]
        started = [n for n in names if n != "env"] or names
        keys = (" ".join(started), started[0], call.name)
        replies = next((self._replies[k] for k in keys if k in self._replies), None)
        if not replies and NEEDS_REPLY.intersection(names):
            _violate(f"no scripted reply for {shlex.join(call.argv)}")
        reply: Any = None
        if replies:
            reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if callable(reply) and not isinstance(reply, BaseException):
            reply = reply(call.argv)
        if isinstance(reply, BaseException):
            raise reply
        result = reply if reply is not None else RunResult(0, b"", b"")
        if len(result.stdout) + len(result.stderr) > max_output:
            raise RunError(f"{call.name} produced more than {max_output} bytes of output")
        if on_line is not None:
            for data in (result.stdout, result.stderr):
                for line in data.decode("utf-8", errors="replace").splitlines():
                    on_line(line)
        return result

    def launch(self, argv: Sequence[str], *, cwd: Path, watch: float,
               cancelled: Callable[[], bool]) -> LaunchResult:
        assert not isinstance(argv, str), "argv must be a list, not a shell string"
        call = Launch([os.fspath(a) for a in argv], cwd, watch, cancelled)
        self.launches.append(call)
        replies = self._replies.get("launch")
        reply: Any = None
        if replies:
            reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if callable(reply) and not isinstance(reply, BaseException):
            reply = reply(call.argv)
        if isinstance(reply, BaseException):
            raise reply
        if not isinstance(reply, LaunchResult):
            _violate(f"no scripted reply for the launch of {shlex.join(call.argv)}")
        return reply


@pytest.fixture
def fake_runner() -> FakeRunner:
    return FakeRunner()


class _MemoryJournal:
    def __init__(self, record: Record, home: Path) -> None:
        self.record = record
        self.home = home
        self.made: list[tuple[Path, str]] = []
        self.aside: list[tuple[Path, Path]] = []

    def created(self, path: Path, type: str, *, marker: bool = False) -> None:
        self.made.append((path, type))
        self.record.paths.append(
            RecordedPath(shorten_path(path, self.home), type, None, marker)
        )

    def moved_aside(self, original: Path, aside: Path) -> None:
        self.aside.append((original, aside))

    def replaced(self, original_path: Path) -> None:
        self.record.replaced.append(shorten_path(original_path, self.home))

    def rollback(self) -> None:
        for path, type in reversed(self.made):
            if type == "dir" and path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        for original, aside in reversed(self.aside):
            if os.path.lexists(aside):
                aside.rename(original)


class MemoryRecordStore:
    """In-memory stand-in for records.FileRecordStore."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.records: dict[str, Record] = {}
        self._journals: dict[str, _MemoryJournal] = {}

    def list(self) -> list[Record]:
        return [self.records[key] for key in sorted(self.records)]

    def get(self, app_id: str) -> Record | None:
        return self.records.get(app_id)

    def remove(self, app_id: str) -> None:
        self.records.pop(app_id, None)

    @contextmanager
    def begin(self, plan: Plan) -> Iterator[_MemoryJournal]:
        previous = self.records.get(plan.app_id)
        record = Record(
            schema=1, id=plan.app_id, name=plan.name, kind=plan.kind,
            version=plan.version, state="installing",
            installed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            source={"filename": plan.source.name, "sha256": plan.source_sha256,
                    "size": plan.source_size},
            paths=[], replaced=[],
            user_overrides={"name": None, "icon": None, "extra_args": None},
            mime_types=list(plan.mime_types) if plan.register_mime else [],
            extra=dict(plan.extra),
        )
        journal = _MemoryJournal(record, self.home)
        self.records[plan.app_id] = record
        self._journals[plan.app_id] = journal
        try:
            yield journal
        except BaseException:
            journal.rollback()
            if previous is None:
                del self.records[plan.app_id]
            else:
                self.records[plan.app_id] = previous
            raise
        for (path, type), recorded in zip(journal.made, record.paths):
            if type == "file" and path.is_file():
                recorded.sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        record.state = "installed"

    def note(self, record: Record, seen: Mapping[str, Any]) -> None:
        current = self.records.get(record.id)
        if (current is not None and current.state == "installed"
                and same_installation(current, record)):
            current.extra = merge_extra(current.extra, seen)

    def interrupted(self) -> list[Record]:
        return [r for r in self.list() if r.state == "installing"]

    def cleanup_effect(self, record: Record) -> CleanupEffect:
        return CleanupEffect(False, False, [])

    def cleanup(self, record: Record) -> list[str]:
        journal = self._journals.get(record.id)
        if journal is not None:
            journal.rollback()
        self.remove(record.id)
        return []

    def unreadable(self) -> list[str]:
        return []

    def set_aside(self, app_id: str) -> Path:
        raise InstallError("There is no such record.")


@pytest.fixture
def record_store(paths: Paths) -> Any:
    """Override this fixture to give ctx a different record store."""
    return MemoryRecordStore(paths.home)


@pytest.fixture
def ctx(paths: Paths, fake_runner: FakeRunner, record_store: Any) -> Context:
    return Context(paths=paths, config=Config(), runner=fake_runner, records=record_store)
