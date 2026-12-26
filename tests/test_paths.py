"""Paths, Config, the runner and the shared fixtures."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest

from app_installer.config import Config
from app_installer.handlers.base import Cancelled, Context
from app_installer.paths import Paths, system_data_dirs
from app_installer.system import RunError, RunResult, SubprocessRunner, ensure_not_root
from conftest import FakeRunner, MemoryRecordStore


# Paths

def test_default_locations() -> None:
    paths = Paths.from_env({"HOME": "/h"})
    assert dataclasses.astuple(paths) == tuple(map(Path, (
        "/h", "/h/Applications", "/h/.local/opt", "/h/.local/share/applications",
        "/h/.local/share/icons/app-installer", "/h/Desktop", "/h/Downloads", "/h/.config",
        "/h/.local/share/app-installer/records", "/h/.config/app-installer/config.json",
    )))
    assert [f.name for f in dataclasses.fields(Paths)] == [
        "home", "applications", "opt", "launchers", "icons", "desktop", "downloads",
        "config_home", "records", "config_file"]
    assert paths.allowed_roots() == (
        paths.applications, paths.opt, paths.launchers, paths.icons, paths.desktop)


def test_xdg_variables_are_honoured() -> None:
    paths = Paths.from_env(
        {"HOME": "/h", "XDG_DATA_HOME": "/d", "XDG_CONFIG_HOME": "/c"})
    assert paths.launchers == Path("/d/applications")
    assert paths.icons == Path("/d/icons/app-installer")
    assert paths.records == Path("/d/app-installer/records")
    assert paths.config_file == Path("/c/app-installer/config.json")
    assert paths.config_home == Path("/c")
    assert paths.opt == Path("/h/.local/opt")


@pytest.mark.parametrize("value", ["", "relative/dir"])
def test_unusable_xdg_values_are_ignored(value: str) -> None:
    paths = Paths.from_env(
        {"HOME": "/h", "XDG_DATA_HOME": value, "XDG_CONFIG_HOME": value})
    assert paths == Paths.from_env({"HOME": "/h"})


@pytest.mark.parametrize("env", [{}, {"HOME": ""}, {"HOME": "rel"}, {"HOME": "/"}])
def test_unusable_home_is_refused(env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        Paths.from_env(env)


def test_staging_under_a_name_that_was_chosen_first(paths: Paths) -> None:
    name = paths.staging_name()
    assert name.parent == paths.opt and name.name.startswith(".staging-")
    assert not os.path.lexists(name) and paths.staging_name() != name
    assert paths.new_staging(name) == name
    assert stat.S_IMODE(name.stat().st_mode) == 0o700 and name.is_dir()
    with pytest.raises(FileExistsError):
        paths.new_staging(name)


def test_new_staging(paths: Paths) -> None:
    paths.opt.mkdir(parents=True)
    previous = os.umask(0o277)
    try:
        first = paths.new_staging()
    finally:
        os.umask(previous)
    second = paths.new_staging()
    assert first != second
    for staging in (first, second):
        assert staging.parent == paths.opt and staging.name.startswith(".staging-")
        assert stat.S_IMODE(staging.stat().st_mode) == 0o700 and staging.is_dir()


# The Desktop and Downloads folders

def _user_dirs(home: Path, text: str | bytes) -> Paths:
    config = home / ".config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "user-dirs.dirs").write_bytes(text.encode() if isinstance(text, str) else text)
    return Paths.from_env({"HOME": str(home)})


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "me"
    folder.mkdir()
    return folder


@pytest.mark.parametrize("line, expected", [
    ('XDG_DESKTOP_DIR="$HOME/Schreibtisch"', "Schreibtisch"),
    ('  XDG_DESKTOP_DIR = "$HOME/Mein Tisch/"  # comment', "Mein Tisch"),
    ('XDG_DESKTOP_DIR="$HOME/a\\"b\\\\c\\$d"', 'a"b\\c$d'),
    ('XDG_DESKTOP_DIR="$HOME/One"\nXDG_DESKTOP_DIR="$HOME/Two"', "Two"),
    ('XDG_DESKTOP_DIR="@/Absolute"', "Absolute"),
    ('# XDG_DESKTOP_DIR="$HOME/Other"', "Desktop"),
    ('XDG_MUSIC_DIR="$HOME/Other"', "Desktop"),
    ("", "Desktop"),
    # Never expanded by a shell.
    ('XDG_DESKTOP_DIR="$HOME/$(id)`id`$USER"', "$(id)`id`$USER"),
])
def test_the_desktop_folder_is_read(home: Path, line: str, expected: str) -> None:
    paths = _user_dirs(home, line.replace("@", str(home)))
    assert paths.desktop == home / expected
    assert paths.allowed_roots()[-1] == paths.desktop


@pytest.mark.parametrize("value", [
    '"$HOME/"', '"$HOME"', '"@"', '"@/"', '"$HOME/."',      # switched off
    '"/srv/desktop"', '"@/.."', '"$HOME/../other"', '"/"',   # outside home
    '"Desktop"', '"$HOMEx/Desktop"', '"\\$HOME/Desktop"', '"$OTHER/x"', '"~/Desktop"', '""',
    "$HOME/Desktop", '"$HOME/Desktop', '"$HOME/a\0b"',
    '"$HOME/Applications"', '"$HOME/Applications/x"', '"$HOME/.local"', '"$HOME/.local/opt"',
    '"$HOME/.local/share/applications"', '"$HOME/.local/share/app-installer"',
    '"$HOME/.local/share/icons"', '"$HOME/.config/app-installer/x"',
])
def test_an_unusable_desktop_folder_is_none(home: Path, value: str) -> None:
    paths = _user_dirs(home, f"XDG_DESKTOP_DIR={value.replace('@', str(home))}\n")
    assert paths.desktop is None
    assert paths.allowed_roots() == (
        paths.applications, paths.opt, paths.launchers, paths.icons)


@pytest.mark.parametrize("target, allowed", [
    ("disk/desk", True), ("me", False), ("", False), ("me/Applications", False),
    ("me/.local", False), ("disk/apps/inner", False), ("disk", False),
])
@pytest.mark.parametrize("setting", ["", 'XDG_DESKTOP_DIR="$HOME/Desktop"'])
def test_a_desktop_folder_that_is_a_link(home: Path, target: str, allowed: bool,
                                         setting: str) -> None:
    disk = home.parent / "disk"
    (disk / "apps").mkdir(parents=True)
    (disk / "desk").mkdir()
    (home / ".local").mkdir()
    (home / ".local" / "opt").symlink_to(disk / "apps")
    (home / "Desktop").symlink_to(home.parent / target if target else home.parent)
    assert _user_dirs(home, setting).desktop == (home / "Desktop" if allowed else None)


@pytest.mark.parametrize("make", [
    lambda file: file.mkdir(), os.mkfifo, lambda file: file.symlink_to("missing"),
    lambda file: file.write_text('XDG_DESKTOP_DIR="$HOME/x"\n' + "#" * 70_000),
])
def test_an_unreadable_user_dirs_file_gives_the_defaults(home: Path, make) -> None:
    (home / ".config").mkdir()
    make(home / ".config" / "user-dirs.dirs")
    paths = Paths.from_env({"HOME": str(home)})
    assert (paths.desktop, paths.downloads) == (home / "Desktop", home / "Downloads")


def test_a_name_that_is_not_utf8(home: Path) -> None:
    paths = _user_dirs(home, b'XDG_DESKTOP_DIR="$HOME/B\xfcro"')
    assert os.fsencode(paths.desktop) == os.fsencode(home) + b"/B\xfcro"


@pytest.mark.parametrize("value, expected", [
    ('"$HOME/Téléchargements"', "Téléchargements"), ('"/mnt/big/dl"', "/mnt/big/dl"),
    ('"$HOME/"', None), ('"/"', None), ('"@"', None), ("nonsense", None),
])
def test_the_downloads_folder(home: Path, value: str, expected: str | None) -> None:
    paths = _user_dirs(home, f"XDG_DOWNLOAD_DIR={value.replace('@', str(home.parent))}")
    assert paths.downloads == (None if expected is None else home / expected)
    assert paths.downloads not in paths.allowed_roots()
    assert paths.desktop == home / "Desktop"


# Config

def _write_config(paths: Paths, text: str | bytes) -> None:
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_bytes(text.encode() if isinstance(text, str) else text)


def test_missing_config_gives_defaults(paths: Paths) -> None:
    assert Config.load(paths) == Config(10 * 2**30, True)


def test_config_is_read(paths: Paths) -> None:
    _write_config(paths, json.dumps(
        {"max_archive_bytes": 5, "desktop_copy_default": False, "other": 1}))
    assert Config.load(paths) == Config(5, False)


@pytest.mark.parametrize("text", [
    "{", "[1]", "null", b"\xff\xfe", "[" * 60000, " " * 70000 + "{}",
    '{"max_archive_bytes": "1", "desktop_copy_default": 0}',
    '{"max_archive_bytes": true, "desktop_copy_default": "no"}',
    '{"max_archive_bytes": -1}', '{"max_archive_bytes": 1.5}',
])
def test_invalid_config_gives_defaults(paths: Paths, text: str | bytes) -> None:
    _write_config(paths, text)
    assert Config.load(paths) == Config()


def test_config_that_is_not_a_file_gives_defaults(paths: Paths) -> None:
    paths.config_file.mkdir(parents=True)
    assert Config.load(paths) == Config()


# Root check

@pytest.mark.parametrize("uid,euid", [(0, 0), (1000, 0), (0, 1000)])
def test_root_is_refused(monkeypatch: pytest.MonkeyPatch, uid: int, euid: int) -> None:
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "geteuid", lambda: euid)
    with pytest.raises(SystemExit, match="root"):
        ensure_not_root()


def test_normal_user_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    ensure_not_root()


# SubprocessRunner (runs only the Python interpreter and fake scripts)

def _py(code: str, *args: str) -> list[str]:
    return [sys.executable, "-c", code, *args]


def _run(code: str, **kwargs) -> RunResult:
    kwargs.setdefault("timeout", 20)
    return SubprocessRunner().run(_py(code), **kwargs)


def _gone(pid: int) -> bool:
    for _ in range(200):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):  # the latter if it ends mid-read
            return True
        if state == "Z":
            return True
        time.sleep(0.01)
    return False


def test_result_has_code_and_both_streams() -> None:
    result = _run("import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)")
    assert result == RunResult(3, b"out\n", b"err\n")


def test_arguments_are_not_interpreted_by_a_shell() -> None:
    hostile = "$(echo x); `id` | * \"'"
    argv = _py("import sys; sys.stdout.write(sys.argv[1])", hostile)
    assert SubprocessRunner().run(argv, timeout=20).stdout == hostile.encode()


def test_a_string_is_not_accepted_as_argv() -> None:
    with pytest.raises(TypeError):
        SubprocessRunner().run("echo hi", timeout=5)


@pytest.mark.parametrize("argv", [["/nonexistent/program"], ["no-such-program-xyz"],
                                  ["bad\0name"]])
def test_command_that_cannot_start(argv: list[str]) -> None:
    with pytest.raises(RunError):
        SubprocessRunner().run(argv, timeout=5)


def test_large_stdin_and_output_on_both_streams_do_not_deadlock() -> None:
    data = os.urandom(3 * 2**20)
    result = _run(
        "import sys; sys.stderr.buffer.write(b'e' * 2**20); "
        "sys.stdout.buffer.write(sys.stdin.buffer.read())", stdin=data)
    assert result.stdout == data and len(result.stderr) == 2**20


def test_stdin_the_command_never_reads() -> None:
    assert _run("pass", stdin=b"x" * 2**22).code == 0


def test_empty_stdin_and_no_stdin_give_end_of_file() -> None:
    code = "import sys; print(len(sys.stdin.read()))"
    assert _run(code, stdin=b"").stdout == b"0\n"
    assert _run(code).stdout == b"0\n"


def test_on_line_receives_lines_as_they_arrive(tmp_path: Path) -> None:
    flag = tmp_path / "seen"
    lines: list[str] = []

    def on_line(line: str) -> None:
        lines.append(line)
        flag.touch()

    # The command only finishes once the first line has been delivered.
    result = _run(
        "import os, sys, time\n"
        "print('first', flush=True)\n"
        f"while not os.path.exists({str(flag)!r}): time.sleep(0.01)\n"
        "sys.stdout.buffer.write(b'caf\\xc3\\xa9\\r\\n\\xff\\nlast')\n",
        on_line=on_line)
    assert lines == ["first", "café", "\ufffd", "last"]
    assert result.stdout.endswith(b"last")


def test_on_line_covers_stderr() -> None:
    lines: list[str] = []
    _run("import sys; sys.stderr.write('oops\\n')", on_line=lines.append)
    assert lines == ["oops"]


@pytest.mark.parametrize("code", [
    "import time; time.sleep(60)",
    "import sys\nwhile True: sys.stdout.write('x')",               # no newlines
    "import os, time; os.close(1); os.close(2); time.sleep(60)",   # pipes closed early
], ids=["silent", "busy", "closed-pipes"])
def test_timeout(code: str) -> None:
    started = time.monotonic()
    with pytest.raises(RunError, match="timed out|more than"):
        _run(code, timeout=0.5, max_output=2**40, on_line=lambda line: None)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_output_cap_without_newlines(stream: str) -> None:
    started = time.monotonic()
    with pytest.raises(RunError, match="more than 100000 bytes"):
        _run(f"import sys\nwhile True: sys.{stream}.write('x' * 1000)",
             max_output=100_000, on_line=lambda line: None)
    assert time.monotonic() - started < 10


def test_output_cap_counts_both_streams_together() -> None:
    code = "import sys; sys.stdout.write('a' * 60); sys.stderr.write('b' * 60)"
    assert _run(code, max_output=120).code == 0
    with pytest.raises(RunError):
        _run(code, max_output=119)


_SPAWN = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
)


@pytest.mark.parametrize("ending,kwargs", [
    ("time.sleep(60)", {"timeout": 2}),
    ("\nwhile True: sys.stdout.write('x' * 1000)", {"timeout": 20, "max_output": 10_000}),
], ids=["timeout", "overflow"])
def test_whole_process_group_is_killed(tmp_path: Path, ending: str, kwargs: dict) -> None:
    pid_file = tmp_path / "pid"
    with pytest.raises(RunError):
        SubprocessRunner().run(_py(_SPAWN + ending, str(pid_file)), **kwargs)
    assert _gone(int(pid_file.read_text()))


@pytest.mark.parametrize("timeout", [None, 30])
def test_returns_when_a_leftover_child_holds_the_pipes(
        tmp_path: Path, timeout: float | None) -> None:
    pid_file = tmp_path / "pid"
    started = time.monotonic()
    result = SubprocessRunner().run(
        _py(_SPAWN + "print('done')", str(pid_file)), timeout=timeout)
    pid = int(pid_file.read_text())
    try:
        assert result == RunResult(0, b"done\n", b"")
        assert time.monotonic() - started < 10
        os.kill(pid, 0)  # raises if it is gone; a successful command's children are left alone
    finally:
        os.kill(pid, signal.SIGKILL)


def test_launched_application_does_not_hold_the_runner(tmp_path: Path) -> None:
    fake = tmp_path / "gtk-launch"
    fake.write_text(f"#!{sys.executable}\nprint('app chatter')\nraise SystemExit(4)\n")
    fake.chmod(0o755)
    result = SubprocessRunner().run([str(fake), "app"], timeout=20)
    assert result == RunResult(4, b"", b"")


def test_exception_from_on_line_kills_the_command(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"

    def stop(line: str) -> None:
        raise Cancelled

    code = ("import os, sys, time\nopen(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "print('x', flush=True)\ntime.sleep(60)")
    with pytest.raises(Cancelled):
        SubprocessRunner().run(_py(code, str(pid_file)), timeout=30, on_line=stop)
    assert _gone(int(pid_file.read_text()))


def test_timeout_none_is_allowed() -> None:
    assert _run("print(1)", timeout=None).stdout == b"1\n"


# Fixtures that other tickets build on

def test_ctx_is_wired(ctx: Context, fake_runner: FakeRunner, paths: Paths,
                      isolated_home: Path) -> None:
    assert ctx.paths == paths and paths.home == isolated_home
    assert ctx.runner is fake_runner and ctx.config == Config()
    assert isinstance(ctx.records, MemoryRecordStore) and ctx.records.list() == []


def test_fake_runner(fake_runner: FakeRunner, tmp_path: Path) -> None:
    moved = tmp_path / "item"
    moved.write_text("x")

    def trash(argv: list[str]) -> None:
        Path(argv[-1]).rename(tmp_path / "trashed")

    fake_runner.script("gio", trash)
    fake_runner.script("rpmkeys", RunResult(1, b"a\nb", b""), RunError("boom"))
    assert fake_runner.run(["/usr/bin/gio", "trash", str(moved)], timeout=30).code == 0
    assert not moved.exists() and (tmp_path / "trashed").exists()

    lines: list[str] = []
    assert fake_runner.run(["rpmkeys"], timeout=1, on_line=lines.append).code == 1
    assert lines == ["a", "b"]
    for _ in range(2):  # the last reply repeats
        with pytest.raises(RunError):
            fake_runner.run(["rpmkeys"], timeout=1)
    assert fake_runner.run(["other"], timeout=None) == RunResult(0, b"", b"")
    assert fake_runner.argvs("gio") == [["/usr/bin/gio", "trash", str(moved)]]
    assert [c.timeout for c in fake_runner.calls] == [30, 1, 1, 1, None]


@pytest.mark.parametrize("value,expected", [
    (None, ["/usr/local/share", "/usr/share"]),
    ("", ["/usr/local/share", "/usr/share"]),
    ("relative::/a:/b", ["/a", "/b"]),
    ("/h/.local/share:/a", ["/a"]),    # the user's own folder
])
def test_system_data_dirs(value: str | None, expected: list[str]) -> None:
    paths = Paths.from_env({"HOME": "/h"})
    env = {} if value is None else {"XDG_DATA_DIRS": value}
    assert system_data_dirs(paths, env) == tuple(map(Path, expected))
