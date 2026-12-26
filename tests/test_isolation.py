"""The isolation rules are enforced, not promised."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import rpm

import conftest
from app_installer.system import CommandMissing, LaunchResult, RunResult
from conftest import PROJECT, REAL_HOMES, FakeRunner, IsolationViolation

PACKAGE = PROJECT / "app_installer"
# Under a folder that does not exist: if the guard were broken, nothing gets written.
PROBE = Path(REAL_HOMES[0]) / ".app-installer-no-such-folder" / "probe"

PROCESS_MODULES = {"subprocess", "multiprocessing", "pty"}
PROCESS_NAMES = {
    "system", "popen", "posix_spawn", "posix_spawnp", "fork", "forkpty",
    "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
    "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
}
QT_PROCESS = {"QProcess", "create_subprocess_exec", "create_subprocess_shell"}


def _is_env_key(node: ast.AST) -> bool:
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and (node.value == "HOME" or node.value.startswith("XDG_")))


def scan(source: str, module: str) -> list[str]:
    """Rule violations in one module; module is its path inside app_installer/."""
    found: list[str] = []
    may_read_home = module == "paths.py"
    may_start = module == "system.py"
    tree = ast.parse(source)
    path_names = {"Path", "PosixPath"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "pathlib":
            path_names |= {a.asname for a in node.names
                           if a.asname and a.name in ("Path", "PosixPath")}

    def flag(node: ast.AST, what: str) -> None:
        found.append(f"{module}:{node.lineno}: {what}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in PROCESS_MODULES and not may_start:
                    flag(node, f"imports {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            names = {a.name for a in node.names}
            if not may_start and (root in PROCESS_MODULES or names & QT_PROCESS
                                  or (root == "os" and names & PROCESS_NAMES)):
                flag(node, f"imports a way to start processes from {node.module}")
            if not may_read_home and root in ("os", "posixpath") and names & {
                    "expanduser", "expandvars", "environ", "getenv"}:
                flag(node, f"imports environment access from {node.module}")
        elif isinstance(node, ast.Attribute):
            base = node.value
            base_name = base.id if isinstance(base, ast.Name) else getattr(base, "attr", None)
            if not may_read_home:
                if node.attr == "home" and base_name in path_names:
                    flag(node, "uses Path.home")
                if node.attr in ("expanduser", "expandvars"):
                    flag(node, f"uses {node.attr}")
            if not may_start and (node.attr in QT_PROCESS
                                  or (base_name == "os" and node.attr in PROCESS_NAMES)):
                flag(node, f"starts processes with {node.attr}")
        elif isinstance(node, ast.Subscript) and not may_read_home:
            if _is_env_key(node.slice):
                base = node.value
                if getattr(base, "attr", getattr(base, "id", None)) == "environ":
                    flag(node, "reads HOME or XDG from the environment")
        elif isinstance(node, ast.Call) and not may_read_home:
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", None))
            owner = getattr(func, "value", None)
            owner_name = getattr(owner, "attr", getattr(owner, "id", None))
            reads = name == "getenv" or (name in ("get", "pop") and owner_name == "environ")
            if reads and node.args and _is_env_key(node.args[0]):
                flag(node, "reads HOME or XDG from the environment")
    return found


def test_source_obeys_the_rules() -> None:
    files = sorted(PACKAGE.rglob("*.py"))
    assert PACKAGE / "system.py" in files and PACKAGE / "handlers" / "base.py" in files
    found = [v for f in files
             for v in scan(f.read_text(encoding="utf-8"), f.relative_to(PACKAGE).as_posix())]
    assert found == []


HELPERS = conftest.FORBIDDEN_COMMANDS | {
    "bwrap", "unsquashfs", "desktop-file-validate", "rpmkeys", "rpm2cpio"}


def bare_helpers(source: str) -> list[str]:
    """Helpers that would be looked up in the PATH, where ~/.local/bin comes first."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value in HELPERS:
                found.append(first.value)
        elif isinstance(node, ast.Attribute) and node.attr == "which":
            found.append("which")
    return found


def test_helpers_are_called_by_their_fixed_path() -> None:
    found = {str(f.relative_to(PACKAGE)): bare
             for f in PACKAGE.rglob("*.py")
             if (bare := bare_helpers(f.read_text(encoding="utf-8")))}
    # Never started: system._LAUNCHERS, the commands that start the user's programs.
    assert found == {"system.py": ["gtk-launch", "gio"]}
    assert bare_helpers('run(["gio", "open"])') and bare_helpers('shutil.which("bwrap")')
    assert bare_helpers('run(["/usr/bin/gio", "gio"])') == []


def plain_removals(text: str) -> list[str]:
    """Commands that would also remove what dnf takes for unused dependencies."""
    return re.findall(r"dnf5?\s+(?:remove|erase|autoremove)\b(?!\s+--no-autoremove\b).{0,40}", text)


def test_no_text_suggests_a_plain_dnf_remove() -> None:
    files = [*PACKAGE.rglob("*.py"), PROJECT / "README.md", PROJECT / "packaging" / "README.md"]
    assert {str(f): found for f in files
            if (found := plain_removals(f.read_text(encoding="utf-8")))} == {}
    assert plain_removals("run sudo dnf remove {name}") and plain_removals("dnf5 remove -y x")
    assert plain_removals("sudo dnf remove --no-autoremove x") == []


@pytest.mark.parametrize("source", [
    "from pathlib import Path\nPath.home()",
    "import pathlib\npathlib.Path.home()",
    "from pathlib import Path as P\nP.home()",
    "import os\nos.path.expanduser('~')",
    "from os.path import expanduser",
    "from pathlib import Path\nPath('~/x').expanduser()",
    "import os\nos.environ['HOME']",
    "from os import environ\nenviron['HOME']",
    "import os\nos.environ.get('XDG_DATA_HOME')",
    "import os\nos.getenv('HOME')",
    "import subprocess",
    "from subprocess import run",
    "import os\nos.system('true')",
    "from os import execv",
    "from PySide6.QtCore import QProcess",
])
def test_scan_catches(source: str) -> None:
    assert scan(source, "handlers/other.py")


def test_scan_exempts_only_the_owning_module() -> None:
    reads_home = "import os\nos.environ['HOME']"
    starts = "import subprocess"
    assert scan(reads_home, "paths.py") == [] and scan(starts, "system.py") == []
    assert scan(reads_home, "system.py") and scan(starts, "paths.py")
    # paths.home is a field, not Path.home.
    assert scan("x = paths.home", "handlers/other.py") == []


def test_environment_points_at_the_temporary_home(isolated_home: Path) -> None:
    for name in ("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        assert Path(os.environ[name]).is_relative_to(isolated_home)
    assert Path.home() == isolated_home


@pytest.fixture
def expected_violations():
    """Let a test provoke the guard without failing at teardown."""
    before = len(conftest.violations)
    yield conftest.violations
    del conftest.violations[before:]


def test_path_home_raises_for_the_real_home(
        monkeypatch: pytest.MonkeyPatch, expected_violations: list[str]) -> None:
    monkeypatch.setenv("HOME", REAL_HOMES[0])
    with pytest.raises(IsolationViolation):
        Path.home()


@pytest.mark.parametrize("write", [
    lambda: PROBE.write_text("x"),
    lambda: open(PROBE, "a"),
    lambda: os.open(PROBE, os.O_WRONLY | os.O_CREAT),
    lambda: PROBE.mkdir(),
    lambda: PROBE.unlink(),
    lambda: PROBE.rename("elsewhere"),
    lambda: os.replace(__file__ + ".absent", PROBE),
    lambda: os.symlink("target", PROBE),
    lambda: PROBE.chmod(0o755),
    lambda: shutil.rmtree(PROBE),
], ids=["write_text", "append", "os.open", "mkdir", "unlink", "rename", "replace",
        "symlink", "chmod", "rmtree"])
def test_write_to_the_real_home_is_blocked(write, expected_violations: list[str]) -> None:
    before = len(expected_violations)
    with pytest.raises(IsolationViolation):
        write()
    assert len(expected_violations) > before


def test_write_through_a_symlink_into_the_real_home_is_blocked(
        tmp_path: Path, expected_violations: list[str]) -> None:
    link = tmp_path / "link"
    link.symlink_to(PROBE.parent)
    with pytest.raises(IsolationViolation):
        (link / "probe").write_text("x")


def test_reading_and_writing_elsewhere_still_work(tmp_path: Path) -> None:
    (tmp_path / "f").write_text("x")
    assert (tmp_path / "f").read_text() == "x"
    assert (PROJECT / "pyproject.toml").read_text()


@pytest.mark.parametrize("command", sorted(conftest.FORBIDDEN_COMMANDS))
def test_forbidden_commands_cannot_be_run(
        command: str, expected_violations: list[str]) -> None:
    # An argument that does nothing harmful should the guard ever break.
    with pytest.raises(IsolationViolation):
        subprocess.run([command, "--version"], capture_output=True)


@pytest.mark.parametrize("argv", [
    ["/usr/bin/env", "LC_ALL=C", "dnf5", "--version"],
    ["env", "-i", "-u", "X", "--chdir=/", "A=b", "/usr/bin/rpm", "--version"],
    ["env", "-", "rpm", "--version"],
    ["env", "--", "rpm", "--version"],
    ["env", "-S", "LC_ALL=C dnf5 --version"],
    ["env", "--block-signal", "env", "sudo", "--version"],
    ["env", "--no-such-option", "true"],
    ["pkexec", "/usr/bin/rpm", "--version"],
    ["env", "pkexec", "--version"],
], ids=" ".join)
def test_forbidden_commands_are_found_behind_a_wrapper(
        argv: list[str], expected_violations: list[str]) -> None:
    with pytest.raises(IsolationViolation):
        subprocess.run(argv, capture_output=True)


def _script(folder: Path, name: str) -> Path:
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\necho fake\n")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("command", [
    ["--user", "root", "/usr/bin/rpm"], ["--disable-internal-agent", "rpm"],
    ["/usr/bin/env", "LC_ALL=C", "rpm"],
])
def test_a_fake_pkexec_cannot_start_a_real_rpm(
        tmp_path: Path, command: list[str], expected_violations: list[str]) -> None:
    pkexec = _script(tmp_path / "bin", "pkexec")
    with pytest.raises(IsolationViolation, match="real run of rpm"):
        subprocess.run([pkexec, *command, "--version"], capture_output=True)


def test_the_path_of_the_child_decides_which_command_runs(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected_violations: list[str]) -> None:
    folder = _script(tmp_path / "bin", "rpm").parent
    system_path = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{folder}:{system_path}")
    for argv in (["rpm"], ["env", "LC_ALL=C", "rpm"]):
        assert subprocess.run(argv, capture_output=True).stdout == b"fake\n"
    for argv, env in ((["rpm"], {"PATH": system_path}), (["env", "-i", "rpm"], None),
                      (["env", "-u", "PATH", "rpm"], None),
                      (["env", f"PATH={system_path}", "rpm"], None)):
        with pytest.raises(IsolationViolation):
            subprocess.run([*argv, "--version"], env=env, capture_output=True)


def test_harmless_commands_behind_env_still_run() -> None:
    done = subprocess.run(["env", "A=rpm", "printenv", "A"], capture_output=True)
    assert done.stdout == b"rpm\n"


@pytest.mark.parametrize("use", [
    lambda: rpm.TransactionSet().dbMatch("name", "bash"),
    lambda: rpm.TransactionSet().dbMatch(),
    lambda: rpm.ts().dbMatch(),
    lambda: rpm.TransactionSet().openDB(),
    lambda: rpm.TransactionSet().run(None, None),
], ids=["dbMatch-name", "dbMatch-all", "ts", "openDB", "run"])
def test_the_real_rpm_database_is_blocked(use, expected_violations: list[str]) -> None:
    before = len(expected_violations)
    with pytest.raises(IsolationViolation):
        use()
    assert len(expected_violations) > before


@pytest.mark.real_rpmdb
def test_the_marker_allows_reading_but_not_writing(expected_violations: list[str]) -> None:
    # Only looks at the methods; the database itself is not opened.
    core = rpm.TransactionSet.__mro__[1]
    assert rpm.TransactionSet.dbMatch is core.dbMatch
    with pytest.raises(IsolationViolation):
        rpm.TransactionSet().run(None, None)


@pytest.mark.parametrize("argv", [
    ["pkexec", "/usr/bin/rpm", "-e", "x"], ["/usr/bin/dnf5"], ["rpm"], ["rpmkeys"],
    ["/usr/bin/env", "LC_ALL=C", "dnf5"],
], ids=" ".join)
def test_the_fake_runner_needs_a_reply_for_package_commands(
        fake_runner: FakeRunner, argv: list[str], expected_violations: list[str]) -> None:
    before = len(expected_violations)
    with pytest.raises(IsolationViolation, match="no scripted reply"):
        fake_runner.run(argv, timeout=1)
    assert len(expected_violations) > before


def test_the_fake_runner_launches_only_with_a_reply(
        fake_runner: FakeRunner, expected_violations: list[str], tmp_path: Path) -> None:
    def start() -> LaunchResult:
        return fake_runner.launch(["/x/demo"], cwd=tmp_path, watch=4, cancelled=lambda: False)

    with pytest.raises(IsolationViolation, match="no scripted reply"):
        start()
    fake_runner.script("launch", LaunchResult(1, "boom"), CommandMissing("gone"))
    assert start() == LaunchResult(1, "boom")
    with pytest.raises(CommandMissing):
        start()
    assert [c.argv for c in fake_runner.launches] == [["/x/demo"]] * 3
    assert fake_runner.calls == []


def test_the_fake_runner_scripts_pkexec_by_command(
        fake_runner: FakeRunner, expected_violations: list[str]) -> None:
    def code(*argv: str) -> int:
        return fake_runner.run(argv, timeout=1).code

    fake_runner.script("rpm", RunResult(1, b"", b""))
    fake_runner.script("pkexec rpm", RunResult(2, b"", b""))
    assert code("/usr/bin/rpm", "-e", "--test", "x") == 1
    assert code("pkexec", "--disable-internal-agent", "/usr/bin/rpm", "-e", "x") == 2
    with pytest.raises(IsolationViolation):
        code("pkexec", "/usr/bin/dnf5", "install")
    fake_runner.script("pkexec", RunResult(126, b"", b""))
    assert code("pkexec", "/usr/bin/dnf5", "install") == 126
    assert code("pkexec", "/usr/bin/rpm", "-e", "x") == 2


@pytest.mark.parametrize("body", [
    "Path(PROBE).write_text('x')",
    # Swallowed by the code under test: the fixture must still fail the test.
    "try:\n        Path(PROBE).write_text('x')\n    except BaseException:\n        pass",
], ids=["raised", "swallowed"])
def test_a_real_home_write_fails_the_suite(tmp_path: Path, body: str) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_probe.py").write_text(
        f"from pathlib import Path\nPROBE = {str(PROBE)!r}\n"
        f"def test_probe():\n    {body}\n"
    )
    env = dict(os.environ, PYTHONPATH=f"{PROJECT}:{PROJECT / 'tests'}",
               PYTHONDONTWRITEBYTECODE="1")
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider",
         "--rootdir", str(suite), "-c", "/dev/null", str(suite)],
        env=env, capture_output=True, text=True, timeout=120, cwd=suite,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    assert "write to the real home" in done.stdout
