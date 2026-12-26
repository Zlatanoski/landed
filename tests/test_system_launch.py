"""Runner.launch with real small programs, and refresh_menu."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from app_installer import system
from app_installer.system import (
    JOURNALCTL, CommandMissing, LaunchResult, RunError, RunResult, SubprocessRunner,
    refresh_menu,
)
from conftest import FakeRunner

PYTHON = os.path.realpath(sys.executable)


def never() -> bool:
    return False


@pytest.fixture(autouse=True)
def no_journal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Nothing may reach the real journal of the user."""
    monkeypatch.setattr(system, "SYSTEMD_CAT", str(tmp_path / "missing"))


def launch(code: str, cwd: Path, *args: str, watch: float = 10, cancelled=never) -> LaunchResult:
    return SubprocessRunner().launch(
        [PYTHON, "-I", "-c", code, *args], cwd=cwd, watch=watch, cancelled=cancelled)


def wait_for(path: Path, timeout: float = 10) -> str:
    deadline = time.monotonic() + timeout
    while not (path.exists() and path.read_text()):
        assert time.monotonic() < deadline, f"{path} did not appear"
        time.sleep(0.02)
    return path.read_text()


LIVES_ON = """
import os, sys, time
open("pid", "w").write(f"{os.getpid()} {os.getsid(0)}")
while not os.path.exists("go"):
    time.sleep(0.02)
print("still able to write", flush=True)
open("end", "w").write("done")
"""


@pytest.mark.parametrize("how", ["watch", "cancelled"])
def test_a_program_that_keeps_running_is_left_running(tmp_path: Path, how: str) -> None:
    started = time.monotonic()
    if how == "watch":
        result = launch(LIVES_ON, tmp_path, watch=0.5)
        assert time.monotonic() - started >= 0.5
    else:
        result = launch(LIVES_ON, tmp_path, watch=60,
                        cancelled=lambda: (tmp_path / "pid").exists())
        assert time.monotonic() - started < 30
    assert result == LaunchResult(None, "")
    pid, session = wait_for(tmp_path / "pid").split()
    assert pid == session != str(os.getsid(0))    # a session of its own
    os.kill(int(pid), 0)
    (tmp_path / "go").touch()
    assert wait_for(tmp_path / "end") == "done"
    # Collected after its end: no zombie stays behind.
    deadline = time.monotonic() + 10
    while os.path.exists(f"/proc/{pid}"):
        assert time.monotonic() < deadline
        time.sleep(0.02)


@pytest.mark.parametrize("code, expected", [
    ("pass", 0),
    ("raise SystemExit(3)", 3),
    ("import os; os.kill(os.getpid(), 15)", -signal.SIGTERM),
])
def test_the_end_of_a_program_is_reported(tmp_path: Path, code: str, expected: int) -> None:
    started = time.monotonic()
    assert launch(code, tmp_path, watch=60) == LaunchResult(expected, "")
    assert time.monotonic() - started < 30


def test_arguments_and_folder(tmp_path: Path) -> None:
    code = "import os, sys; open('out', 'w').write(repr((os.getcwd(), sys.argv[1:])))"
    launch(code, tmp_path, "$HOME; *", "%U")
    assert (tmp_path / "out").read_text() == repr((str(tmp_path), ["$HOME; *", "%U"]))


def test_what_cannot_be_launched(tmp_path: Path) -> None:
    runner = SubprocessRunner()
    plain = tmp_path / "plain"
    plain.write_text("x")

    def start(program: Any, cwd: Path = tmp_path) -> None:
        runner.launch(program, cwd=cwd, watch=1, cancelled=never)

    with pytest.raises(CommandMissing):
        start([str(tmp_path / "missing-program")])
    for argv, cwd in (([str(plain)], tmp_path), ([str(tmp_path)], tmp_path),
                      ([PYTHON, "-V"], tmp_path / "no-folder"), ([PYTHON, "a\0b"], tmp_path)):
        with pytest.raises(RunError) as error:
            start(argv, cwd)
        assert not isinstance(error.value, CommandMissing) or argv[0] == PYTHON
    with pytest.raises(ValueError):
        start(["python3"])
    with pytest.raises(TypeError):
        start(PYTHON)


# With the journal, through fakes

class Journal(SubprocessRunner):
    """launch() is real; reading the journal is not."""

    def __init__(self, *replies: RunResult | RunError) -> None:
        self.replies = list(replies)
        self.asked: list[list[str]] = []

    def run(self, argv, **kwargs):
        assert 0 < kwargs["timeout"] <= 5
        self.asked.append(argv)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, RunError):
            raise reply
        return reply


@pytest.fixture
def fake_cat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Like systemd-cat: notes the tag, then becomes the program."""
    script = tmp_path / "fake-cat"
    script.write_text(f'#!/bin/sh\necho "$1 $2" >> "{tmp_path}/tags"\nshift 2\nexec "$@"\n')
    script.chmod(0o755)
    monkeypatch.setattr(system, "SYSTEMD_CAT", str(script))
    return tmp_path / "tags"


def fail(runner: SubprocessRunner, cwd: Path, code: str = "raise SystemExit(3)",
         cancelled=never) -> LaunchResult:
    return runner.launch([PYTHON, "-I", "-c", code], cwd=cwd, watch=30, cancelled=cancelled)


def test_the_last_lines_of_a_failure(fake_cat: Path, tmp_path: Path) -> None:
    lines = "\n".join(f"line {n}" for n in range(30)).encode() + b"\n\xff"
    # The first answer comes too early.
    runner = Journal(RunResult(0, b"", b""), RunResult(0, lines, b""))
    result = fail(runner, tmp_path)
    assert result.code == 3
    assert result.output.splitlines() == [f"line {n}" for n in range(11, 30)] + ["\ufffd"]
    dash_t, tag = fake_cat.read_text().split()
    assert dash_t == "-t" and tag.startswith("landed-")
    argv = runner.asked[-1]
    assert argv[0] == JOURNALCTL and "--user" in argv and argv[-2:] == ["-t", tag]

    fail(runner, tmp_path)    # each start has a tag of its own
    assert len(set(fake_cat.read_text().split("\n"))) == 3


def test_a_signal_and_a_success_with_the_journal(fake_cat: Path, tmp_path: Path) -> None:
    runner = Journal(RunResult(0, b"boom\n", b""))
    killed = fail(runner, tmp_path, "import os; os.kill(os.getpid(), 9)")
    assert killed == LaunchResult(-signal.SIGKILL, "boom")
    runner.asked.clear()
    assert fail(runner, tmp_path, "pass") == LaunchResult(0, "")
    assert runner.asked == []


@pytest.mark.parametrize("reply", [RunError("timed out"), CommandMissing("none"),
                                   RunResult(0, b"", b""), RunResult(1, b"", b"no")])
def test_a_journal_that_cannot_be_read(fake_cat: Path, tmp_path: Path, reply) -> None:
    assert fail(Journal(reply), tmp_path) == LaunchResult(3, "")


def test_cancelling_while_the_journal_is_read(fake_cat: Path, tmp_path: Path) -> None:
    runner = Journal(RunResult(0, b"", b""))
    assert fail(runner, tmp_path, cancelled=lambda: bool(runner.asked)) == LaunchResult(3, "")
    assert len(runner.asked) == 1


# The menu

def test_run_tells_a_missing_command_apart() -> None:
    with pytest.raises(CommandMissing):
        SubprocessRunner().run(["/usr/bin/no-such-command-here"], timeout=5)
    with pytest.raises(RunError) as error:
        SubprocessRunner().run(["/etc/passwd"], timeout=5)
    assert not isinstance(error.value, CommandMissing)


def test_refresh_menu(fake_runner: FakeRunner) -> None:
    folder = Path("/h/apps")
    assert refresh_menu(folder, fake_runner) == []
    assert fake_runner.argvs() == [
        ["/usr/bin/update-desktop-database", "/h/apps"], ["/usr/bin/kbuildsycoca6"]]
    assert all(call.timeout == 30 for call in fake_runner.calls)

    fake_runner.script("kbuildsycoca6", CommandMissing("none"))
    assert refresh_menu(folder, fake_runner) == []    # GNOME

    fake_runner.script("update-desktop-database", CommandMissing("no such file"))
    fake_runner.script("kbuildsycoca6", RunResult(2, b"", b""))
    assert refresh_menu(folder, fake_runner) == [
        "The application menu may be out of date (update-desktop-database: no such file).",
        "The application menu may be out of date (kbuildsycoca6: exit code 2)."]
    fake_runner.script("kbuildsycoca6", RunError("timed out"))
    assert "timed out" in refresh_menu(folder, fake_runner)[1]
