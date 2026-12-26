"""The only module that starts processes."""

from __future__ import annotations

import os
import secrets
import selectors
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# Fixed paths, here and in every module: ~/.local/bin comes first in the PATH, so a
# downloaded tool could pose as a missing helper.
SYSTEMD_CAT = "/usr/bin/systemd-cat"
JOURNALCTL = "/usr/bin/journalctl"
UPDATE_DESKTOP_DATABASE = "/usr/bin/update-desktop-database"
KBUILDSYCOCA = "/usr/bin/kbuildsycoca6"

_CHUNK = 64 * 1024
# After the command itself has exited, something it started may still hold the
# pipes open. Stop reading after this long instead of waiting for it.
_DRAIN_AFTER_EXIT = 2.0
# These start a long-running application that would inherit our pipes, so their
# output is discarded rather than captured.
_LAUNCHERS = (("gtk-launch",), ("gio", "open"))
_MENU_TIMEOUT = 30
_JOURNAL_TIMEOUT = 5.0
_JOURNAL_LINES = 20
# The last lines may reach the journal only after the program has ended.
_JOURNAL_WAITS = (0.2, 0.3, 0.5)


@dataclass(frozen=True)
class RunResult:
    code: int
    stdout: bytes
    stderr: bytes


class RunError(Exception):
    """The command was not found, timed out or produced too much output."""


class CommandMissing(RunError):
    """The command does not exist."""


@dataclass(frozen=True)
class LaunchResult:
    code: int | None                            # None: still running; negative: ended by a signal
    output: str = ""                            # its last lines, only after a failure


class Runner(Protocol):
    def run(self, argv: Sequence[str], *, timeout: float | None,
            stdin: bytes | None = None, max_output: int = 16 * 2**20,
            on_line: Callable[[str], None] | None = None,
            env: Mapping[str, str] | None = None) -> RunResult: ...
            # env is added to the inherited environment, not a replacement
    def launch(self, argv: Sequence[str], *, cwd: Path, watch: float,
               cancelled: Callable[[], bool]) -> LaunchResult: ...


def ensure_not_root() -> None:
    """Exit with a message if the app was started as root."""
    if os.geteuid() == 0 or os.getuid() == 0:
        raise SystemExit("Landed must not be run as root. Start it as your own user.")


class SubprocessRunner:
    """Runs argument lists (never a shell) with a timeout and an output cap."""

    def run(self, argv: Sequence[str], *, timeout: float | None,
            stdin: bytes | None = None, max_output: int = 16 * 2**20,
            on_line: Callable[[str], None] | None = None,
            env: Mapping[str, str] | None = None) -> RunResult:
        if isinstance(argv, (str, bytes)):
            raise TypeError("argv must be a list of arguments, not a single string")
        args = [os.fspath(a) for a in argv]
        if not args:
            raise ValueError("argv is empty")
        name = os.path.basename(args[0])
        launches_app = any((name, *args[1:])[:len(prefix)] == prefix for prefix in _LAUNCHERS)
        output = subprocess.DEVNULL if launches_app else subprocess.PIPE
        deadline = None if timeout is None else time.monotonic() + timeout

        try:
            # A new session makes the command the leader of its own process
            # group, so everything it starts can be killed with it.
            proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                stdout=output,
                stderr=output,
                env=None if env is None else os.environ | env,
                start_new_session=True,
                shell=False,
            )
        except (OSError, ValueError) as error:
            kind = CommandMissing if isinstance(error, FileNotFoundError) else RunError
            raise kind(f"cannot run {name}: {error}") from error

        try:
            stdout, stderr = _communicate(proc, name, stdin, deadline, max_output, on_line)
            try:
                code = proc.wait(_remaining(deadline))
            except subprocess.TimeoutExpired:
                raise RunError(f"{name} timed out") from None
        except BaseException:
            _kill_group(proc)
            raise
        finally:
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        return RunResult(code, stdout, stderr)

    def launch(self, argv: Sequence[str], *, cwd: Path, watch: float,
               cancelled: Callable[[], bool]) -> LaunchResult:
        """Start the user's program and watch it for a moment. It is never stopped here.

        Its output goes to the user's journal: a pipe would break when the app closes,
        and a file could grow without limit.
        """
        if isinstance(argv, (str, bytes)):
            raise TypeError("argv must be a list of arguments, not a single string")
        args = [os.fspath(a) for a in argv]
        program = args[0]
        name = os.path.basename(program)
        if not os.path.isabs(program):
            raise ValueError("a program is only launched by its absolute path")
        # Checked here, because systemd-cat would only report an exit code.
        if not os.path.exists(program):
            raise CommandMissing(f"cannot run {name}: it does not exist")
        if not os.path.isfile(program) or not os.access(program, os.X_OK):
            raise RunError(f"cannot run {name}: it is not an executable file")
        tag = f"landed-{secrets.token_hex(8)}"
        logged = os.access(SYSTEMD_CAT, os.X_OK)
        if logged:
            args = [SYSTEMD_CAT, "-t", tag, *args]    # replaces itself with the program

        deadline = time.monotonic() + watch
        try:
            proc = subprocess.Popen(
                args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True, shell=False)
        except (OSError, ValueError) as error:
            raise RunError(f"cannot run {name}: {error}") from error
        while proc.poll() is None:
            left = deadline - time.monotonic()
            if left <= 0 or cancelled():
                # Collects the exit code whenever the program ends.
                threading.Thread(target=proc.wait, daemon=True).start()
                return LaunchResult(None)
            try:
                proc.wait(min(0.1, left))
            except subprocess.TimeoutExpired:
                pass
        if proc.returncode == 0 or not logged:
            return LaunchResult(proc.returncode)
        return LaunchResult(proc.returncode, self._journal(tag, cancelled))

    def _journal(self, tag: str, cancelled: Callable[[], bool]) -> str:
        """The last lines logged under tag; empty if there are none or they cannot be read."""
        argv = [JOURNALCTL, "--user", "--quiet", "--no-pager", "--output=cat",
                f"--lines={_JOURNAL_LINES}", "-t", tag]
        deadline = time.monotonic() + _JOURNAL_TIMEOUT
        for wait in _JOURNAL_WAITS:
            if cancelled():
                break
            time.sleep(wait)
            try:
                result = self.run(argv, timeout=max(0.0, deadline - time.monotonic()))
            except RunError:
                break
            lines = result.stdout.decode("utf-8", errors="replace").splitlines()
            if any(line.strip() for line in lines):
                return "\n".join(lines[-_JOURNAL_LINES:])
        return ""


def refresh_menu(launchers: Path, runner: Runner) -> list[str]:
    """Tell the desktop about new or removed launchers. Best effort; returns what went wrong."""
    problems: list[str] = []
    for argv in ([UPDATE_DESKTOP_DATABASE, str(launchers)], [KBUILDSYCOCA]):
        try:
            code = runner.run(argv, timeout=_MENU_TIMEOUT).code
            reason = f"exit code {code}" if code != 0 else ""
        except RunError as error:
            if argv[0] == KBUILDSYCOCA and isinstance(error, CommandMissing):
                continue    # GNOME does not have it, or need it
            reason = str(error)
        if reason:
            problems.append("The application menu may be out of date "
                            f"({os.path.basename(argv[0])}: {reason}).")
    return problems


def _remaining(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def _communicate(
    proc: subprocess.Popen,
    name: str,
    stdin: bytes | None,
    deadline: float | None,
    max_output: int,
    on_line: Callable[[str], None] | None,
) -> tuple[bytes, bytes]:
    """Feed stdin and drain stdout and stderr together, so neither side can block."""
    captured = {"stdout": bytearray(), "stderr": bytearray()}
    partial = {"stdout": bytearray(), "stderr": bytearray()}
    pending = memoryview(stdin or b"")
    total = 0
    exited_at: float | None = None

    with selectors.DefaultSelector() as selector:
        for stream in captured:
            pipe = getattr(proc, stream)
            if pipe is not None:
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, stream)
        if proc.stdin is not None:
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE, "stdin")
            else:
                proc.stdin.close()

        while selector.get_map():
            # Checked on every pass: a command that never stops writing must still time out.
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                raise RunError(f"{name} timed out")
            if exited_at is None and proc.poll() is not None:
                exited_at = now
            if exited_at is not None and now - exited_at >= _DRAIN_AFTER_EXIT:
                break
            wait = 0.1 if deadline is None else min(0.1, deadline - now)

            for key, _ in selector.select(wait):
                if key.data == "stdin":
                    try:
                        pending = pending[os.write(key.fd, pending[:_CHUNK]):]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                    continue

                try:
                    chunk = os.read(key.fd, _CHUNK)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                total += len(chunk)
                if total > max_output:
                    raise RunError(f"{name} produced more than {max_output} bytes of output")
                captured[key.data] += chunk
                if on_line is not None:
                    _emit_lines(partial[key.data], chunk, on_line)

    if on_line is not None:
        for rest in partial.values():
            if rest:
                on_line(_decode_line(rest))
    return bytes(captured["stdout"]), bytes(captured["stderr"])


def _emit_lines(buffer: bytearray, chunk: bytes, on_line: Callable[[str], None]) -> None:
    buffer += chunk
    # Only split when a newline arrived, so one huge line is not rescanned per chunk.
    if b"\n" not in chunk:
        return
    *lines, rest = bytes(buffer).split(b"\n")
    buffer[:] = rest
    for line in lines:
        on_line(_decode_line(line))


def _decode_line(line: bytes | bytearray) -> str:
    return bytes(line).removesuffix(b"\r").decode("utf-8", errors="replace")
