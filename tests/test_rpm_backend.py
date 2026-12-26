"""Tests for handlers/rpm_backend.py. The files in data/dnf5_*.txt are captured dnf5 5.4.10
output. The history ones are shortened and from a throwaway root, except "browser", which is
written by hand."""

from __future__ import annotations

import dataclasses
import json
import re
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeRunner

from app_installer.handlers import rpm_backend
from app_installer.handlers.base import (
    Cancelled, Context, HistoryUnclear, InstallError, PreviewFailed, RemovalRefused, RpmBuild,
    RpmChange,
)
from app_installer.handlers.rpm_backend import CommandFailed, DnfRpmBackend, parse_preview
from app_installer.system import RunError, RunResult

DATA = Path(__file__).parent / "data"
C_LOCALE = {"LC_ALL": "C"}
PKEXEC = ["/usr/bin/pkexec", "--disable-internal-agent"]
NEVER = ("--nodeps", "--force", "--allmatches", "--allowerasing", "--skip-broken", "--noscripts",
         "protected_packages")

PROOF_1 = "app-installer-owned-0123456789abcdef0123456789abcdef"
PROOF_2 = "app-installer-owned-fedcba9876543210fedcba9876543210"
PROOF_4 = "app-installer-owned-00112233445566778899aabbccddeeff"

DEP = RpmBuild("dep", 0, "1", "1", "noarch", "ab" * 32)
BAD_BUILDS = [
    RpmBuild("*", 0, "1", "1", "noarch", None, 1),
    RpmBuild("-e", 0, "1", "1", "noarch", None, 1),
    RpmBuild("dep", 0, "1 2", "1", "noarch", None, 1),
    RpmBuild("dep", 0, "1", "1/2", "noarch", None, 1),
    RpmBuild("dep", 0, "1", "1", "noarch\n", None, 1),
]

backend = DnfRpmBackend()


class RecordingProgress:
    def __init__(self) -> None:
        self.steps: list[str] = []

    def step(self, text: str, fraction: float | None = None) -> None:
        self.steps.append(text)

    def cancelled(self) -> bool:
        return False

    def privileged(self) -> None:
        raise AssertionError("the handler calls this, not the backend")


@pytest.fixture
def progress() -> RecordingProgress:
    return RecordingProgress()


@pytest.fixture(autouse=True)
def temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture(autouse=True)
def system_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache = tmp_path / "system-cache"
    monkeypatch.setattr(rpm_backend, "SYSTEM_CACHE", cache)
    return cache


@pytest.fixture(autouse=True)
def no_dangerous_options(fake_runner: FakeRunner) -> Iterator[None]:
    yield
    for call in fake_runner.calls:
        assert call.argv[0].startswith("/usr/bin/")
        assert not [arg for arg in call.argv if any(word in arg for word in NEVER)]
        if call.name != "pkexec":
            assert call.env == C_LOCALE


def data(name: str) -> str:
    return (DATA / f"dnf5_{name}.txt").read_text()


def reply(stdout: str = "", stderr: str = "", code: int = 1) -> RunResult:
    return RunResult(code, stdout.encode(), stderr.encode())


def parse(name: str) -> list[RpmChange]:
    return parse_preview(data(name).split("\n"))


def row(action: Any, name: str, evr: str, arch: str = "noarch", repo: str = "@commandline",
        *replaces: tuple[str, str, str]) -> RpmChange:
    return RpmChange(action, name, evr, arch, repo, replaces)


FOO_1 = ("foo", "0:1-1", "noarch")
FOO_2 = ("foo", "0:2-1", "noarch")


# Preview parser

@pytest.mark.parametrize("name, expected", [
    ("install", [row("install", "foo", "0:1-1")]),
    ("upgrade", [row("upgrade", "foo", "0:2-1", "noarch", "@commandline", FOO_1)]),
    ("downgrade", [row("downgrade", "foo", "0:1-1", "noarch", "@commandline", FOO_2)]),
    ("reinstall", [row("reinstall", "foo", "0:1-1", "noarch", "@commandline", FOO_1)]),
    ("obsoletes", [row("install", "obsrepo", "0:2-1", "noarch", "@commandline",
                       ("victim", "0:1-1", "noarch"))]),
    ("other_arch", [row("upgrade", "selfobs", "0:2-1", "i686", "@commandline",
                        ("selfobs", "0:1-1", "x86_64"))]),
    ("two_replace_one", [
        row("upgrade", "bar", "0:2-1", "noarch", "@commandline", ("bar", "0:1-1", "noarch")),
        row("upgrade", "foo", "0:2-1", "noarch", "@commandline", FOO_1),
        row("install", "dep", "0:1-1"),
        row("install", "foo-extra", "0:2-1", "noarch", "@commandline", FOO_1),
        row("install", "foo-libs", "0:2-1", "noarch", "@commandline", FOO_1),
    ]),
    ("kernel", [
        row("remove", "kernel-core", "0:7.3.9-300.fc45", "x86_64", "updates"),
        row("remove-dependent", "kernel", "0:7.3.9-300.fc45", "x86_64", "updates"),
        row("remove-dependent", "kernel-modules", "0:7.3.9-300.fc45", "x86_64", "updates"),
        row("remove-dependent", "kernel-modules-core", "0:7.3.9-300.fc45", "x86_64", "updates"),
        row("remove-dependent", "kernel-modules-extra", "0:7.3.9-300.fc45", "x86_64", "updates"),
        row("install", "kernel-core", "0:99-1", "x86_64"),
    ]),
    ("remove_dependents", [row("remove", "dep", "0:1-1"),
                           row("remove-dependent", "usesdep", "0:1-1")]),
])
def test_captured_previews(name: str, expected: list[RpmChange]) -> None:
    assert parse(name) == expected


def test_preview_with_dependencies() -> None:
    changes = parse("dependencies")
    assert [c.name for c in changes if c.action == "install"] == ["geany"]
    assert {c.action for c in changes} == {"install", "install-dependency", "install-weak"}
    assert {c.repo for c in changes} <= {"fedora", "updates"}


def test_unknown_heading() -> None:
    with pytest.raises(PreviewFailed, match="Skipping packages") as caught:
        parse("skipped")
    assert caught.value.code == "preview-failed"


def test_package_named_replacing_and_unknown_repository() -> None:
    text = data("upgrade").replace(" foo             noarch", " replacing       noarch")
    text = text.replace("0:1-1   @commandline", "0:1-1   <unknown>   ")
    assert parse_preview(text.split("\n")) == [
        row("upgrade", "replacing", "0:2-1", "noarch", "@commandline", FOO_1)]


@pytest.mark.parametrize("name, old, new", [
    ("install", "Installing:\n", "Enabling:\n"),
    ("install", "Installing:\n", ""),
    ("install", "Installing:\n", "  Installing:\n"),
    ("install", " foo ", "foo "),
    ("install", "@commandline", ""),
    ("install", "0:1-1", "1-1"),
    ("install", "0.0   B", "0.0   B more"),
    ("install", "0.0   B", "small   B"),
    ("install", "1 package", "2 packages"),
    ("install", "1 package", "one package"),
    ("install", " Installing:         1 package\n", ""),
    ("install", " Installing:         1 package\n", " Installing:         1 package\n" * 2),
    ("install", "1 package\n", "1 package\n Skipping:           0 packages\n"),
    ("install", "1 package\n", "1 package\nSomething else\n"),
    ("install", "Package ", "Warning: something\nPackage "),
    ("install", "Transaction Summary:", "Summary:"),
    ("install", "Transaction Summary:", "Transaction Summary:\nTransaction Summary:"),
    ("upgrade", " Replacing:          1 package\n", ""),
    ("upgrade", " foo             noarch 0:2-1   @commandline   0.0   B\n", ""),
    ("two_replace_one", "Replacing:          2", "Replacing:          4"),
    ("remove_dependents", "2 packages", "1 package"),
])
def test_changed_layout_is_refused(name: str, old: str, new: str) -> None:
    text = data(name)
    assert old in text
    with pytest.raises(PreviewFailed) as caught:
        parse_preview(text.replace(old, new).split("\n"))
    assert caught.value.code == "preview-failed"


def test_replacing_line_needs_a_row_under_the_same_heading() -> None:
    text = data("two_replace_one").replace(
        " dep             noarch 0:1-1   @commandline   0.0   B\n",
        "   replacing foo noarch 0:1-1   @commandline   0.0   B\n")
    with pytest.raises(PreviewFailed, match="replacing foo"):
        parse_preview(text.split("\n"))


# preview_install

@pytest.mark.parametrize("reinstall, verb", [(False, "install"), (True, "reinstall")])
def test_preview_install_command(ctx: Context, fake_runner: FakeRunner, reinstall: bool,
                                 verb: str) -> None:
    fake_runner.script("dnf5", reply(data(verb), "Operation aborted by the user."))
    changes = backend.preview_install(Path("/tmp/foo.rpm"), reinstall=reinstall, ctx=ctx)
    assert changes == parse(verb)
    [call] = fake_runner.calls
    [cachedir] = [arg for arg in call.argv if arg.startswith("--setopt=cachedir=")]
    assert call.argv == ["/usr/bin/dnf5", verb, "--assumeno", cachedir,
                         "--setopt=cacheonly=metadata", "--setopt=color=never", "/tmp/foo.rpm"]
    assert Path(cachedir.removeprefix("--setopt=cachedir=")).parent.parent == Path(tempfile.gettempdir())
    assert call.timeout == 120


def test_preview_uses_a_link_when_the_extension_is_different(
        ctx: Context, fake_runner: FakeRunner, tmp_path: Path, temporary: Path) -> None:
    source = tmp_path / "Foo.RPM"
    source.write_bytes(b"x")

    def answer(argv: list[str]) -> RunResult:
        link = Path(argv[-1])
        assert link.name == "package.rpm" and link.is_symlink()
        assert link.parent.parent == temporary
        assert link.resolve() == source
        return reply(data("install"))

    fake_runner.script("dnf5", answer, RunError("dnf5 timed out"))
    assert backend.preview_install(source, reinstall=False, ctx=ctx) == parse("install")
    with pytest.raises(PreviewFailed):
        backend.preview_install(source, reinstall=False, ctx=ctx)
    assert list(temporary.iterdir()) == []
    assert source.read_bytes() == b"x"


def test_preview_reads_the_system_cache_but_never_writes_there(
        ctx: Context, fake_runner: FakeRunner, system_cache: Path, temporary: Path) -> None:
    repo = system_cache / "fedora-0123"
    for folder in ("repodata", "solv", "packages", "attrs"):
        (repo / folder).mkdir(parents=True)
    (repo / "metalink.xml").write_text("link")
    (repo / "repodata" / "repomd.xml").write_text("new")
    (repo / "solv" / "fedora.solv").write_text("unsuitable")
    (system_cache / "without-index-4567" / "repodata").mkdir(parents=True)
    (system_cache / "a-file").touch()

    def answer(argv: list[str]) -> RunResult:
        view = Path(argv[3].removeprefix("--setopt=cachedir="))
        assert sorted(p.name for p in view.iterdir()) == ["fedora-0123", "without-index-4567"]
        mine = view / "fedora-0123"
        assert sorted(p.name for p in mine.iterdir()) == ["metalink.xml", "repodata", "solv"]
        assert (mine / "repodata" / "repomd.xml").read_text() == "new"
        index = mine / "solv" / "fedora.solv"
        assert index.read_text() == "unsuitable"
        # What dnf5 does with an index that it cannot use, or that is missing.
        (mine / "solv" / "tmp").write_text("rebuilt")
        (mine / "solv" / "tmp").replace(index)
        (view / "without-index-4567" / "solv" / "x.solv").write_text("built")
        return reply(data("install"))

    fake_runner.script("dnf5", answer)
    before = sorted(system_cache.rglob("*"))
    assert backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    assert sorted(system_cache.rglob("*")) == before
    assert (repo / "solv" / "fedora.solv").read_text() == "unsuitable"
    assert list(temporary.iterdir()) == []


def test_system_cache_cannot_be_read(ctx: Context, system_cache: Path, temporary: Path) -> None:
    system_cache.write_text("not a folder")
    with pytest.raises(PreviewFailed) as caught:
        backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    assert caught.value.code == "preview-failed"
    assert list(temporary.iterdir()) == []


def test_unreadable_folders_in_the_system_cache(
        ctx: Context, fake_runner: FakeRunner, system_cache: Path) -> None:
    (system_cache / "good" / "repodata").mkdir(parents=True)
    (system_cache / "no-index" / "repodata").mkdir(parents=True)
    (system_cache / "no-index" / "solv").mkdir(mode=0)
    (system_cache / "closed").mkdir(mode=0)

    def answer(argv: list[str]) -> RunResult:
        view = Path(argv[3].removeprefix("--setopt=cachedir="))
        assert sorted(p.name for p in (view / "good").iterdir()) == ["repodata", "solv"]
        assert sorted(p.name for p in (view / "no-index").iterdir()) == ["repodata", "solv"]
        assert list((view / "no-index" / "solv").iterdir()) == []
        # Left for dnf5 to complain about, if it uses that repository.
        assert (view / "closed").readlink() == system_cache / "closed"
        return reply(data("install"))

    fake_runner.script("dnf5", answer)
    try:
        assert backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    finally:
        (system_cache / "no-index" / "solv").chmod(0o700)
        (system_cache / "closed").chmod(0o700)


def test_preview_folder_cannot_be_created(ctx: Context, temporary: Path) -> None:
    temporary.rmdir()
    with pytest.raises(PreviewFailed):
        backend.preview_install(Path("/tmp/foo.RPM"), reinstall=False, ctx=ctx)


def test_nothing_to_do(ctx: Context, fake_runner: FakeRunner) -> None:
    fake_runner.script("dnf5", reply(data("nothing"), code=0))
    assert backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx) == []


def test_unresolved_install(ctx: Context, fake_runner: FakeRunner) -> None:
    fake_runner.script("dnf5", reply(stderr=data("unresolved_stderr")))
    with pytest.raises(PreviewFailed) as caught:
        backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    assert caught.value.code == "cannot-resolve"
    assert "nothing provides obsrepo >= 2" in str(caught.value)
    assert not re.search("skip|allowerasing|You can try", str(caught.value))


@pytest.mark.parametrize("result", [
    reply(code=0),
    reply(stderr='Failed to access RPM "/tmp/foo.rpm": No such file or directory'),
    reply("Nothing to do.\nBut wait\n", code=0),
    RunError("dnf5 timed out"),
])
def test_preview_failures(ctx: Context, fake_runner: FakeRunner, result: Any) -> None:
    fake_runner.script("dnf5", result)
    with pytest.raises(PreviewFailed) as caught:
        backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    assert caught.value.code == "preview-failed"
    assert "makecache" not in str(caught.value)


def test_missing_cache_says_what_to_run(ctx: Context, fake_runner: FakeRunner) -> None:
    fake_runner.script("dnf5", reply(
        stderr='Updating and loading repositories:\n'
               'Cache-only enabled but no cache for repository "fedora"\n'))
    with pytest.raises(PreviewFailed, match="Run `sudo dnf makecache` and try again") as caught:
        backend.preview_install(Path("/tmp/foo.rpm"), reinstall=False, ctx=ctx)
    assert caught.value.code == "preview-failed"


# protected

def test_protected(ctx: Context, fake_runner: FakeRunner) -> None:
    fake_runner.script("dnf5", reply(data("main_config"), code=0))
    names = backend.protected(ctx)
    assert {"dnf5", "sudo", "systemd", "plasma-desktop", "shim-x64"} <= names
    assert not [name for name in names if ":" in name or not name]
    [call] = fake_runner.calls
    assert (call.argv, call.timeout) == (["/usr/bin/dnf5", "--dump-main-config"], 30)


@pytest.mark.parametrize("result", [
    reply("[main]\nplugins = 1\n", code=0),
    reply("protected_packages = \nproxy = x\n", code=0),
    reply("protected_packages = glob:/etc/dnf/protected.d/*.conf, ,\n", code=0),
    reply("protected_packages = sudo\n", code=1),
    RunError("not found"),
])
def test_protected_unreadable(ctx: Context, fake_runner: FakeRunner, result: Any) -> None:
    fake_runner.script("dnf5", result)
    with pytest.raises(PreviewFailed) as caught:
        backend.protected(ctx)
    assert caught.value.code == "preview-failed"


# install

STAGED = Path("/home/u/.local/opt/.staging-x/package.rpm")


@pytest.mark.parametrize("reinstall, signed, proof, verb, options", [
    (False, True, PROOF_1, "install",
     [f"--comment={PROOF_1}", "--setopt=localpkg_gpgcheck=1"]),
    (False, False, None, "install", []),
    (True, False, PROOF_2, "reinstall", [f"--comment={PROOF_2}"]),
    (False, True, None, "install", ["--setopt=localpkg_gpgcheck=1"]),
])
def test_install_command(ctx: Context, fake_runner: FakeRunner, progress: RecordingProgress,
                         reinstall: bool, signed: bool, proof: str | None, verb: str,
                         options: list[str]) -> None:
    fake_runner.script("pkexec dnf5", reply("Running transaction\n\nComplete!\n", code=0))
    backend.install(STAGED, reinstall=reinstall, require_signature=signed, proof=proof,
                    ctx=ctx, progress=progress)
    [call] = fake_runner.calls
    assert call.argv == [
        *PKEXEC, "/usr/bin/dnf5", verb, "-y", "--setopt=cacheonly=metadata",
        "--disable-plugin=expired-pgp-keys", *options, str(STAGED)]
    assert call.timeout is None
    assert call.max_output == 256 * 2**20
    assert progress.steps == ["Running transaction", "Complete!"]


def test_an_upgrade_never_puts_in_an_older_version(
        ctx: Context, fake_runner: FakeRunner, progress: RecordingProgress) -> None:
    fake_runner.script("pkexec dnf5", reply(code=0))
    backend.install(STAGED, reinstall=False, upgrade=True, require_signature=False,
                    proof=None, ctx=ctx, progress=progress)
    [argv] = fake_runner.argvs("pkexec")
    assert argv[2:5] == ["/usr/bin/dnf5", "upgrade", "-y"] and argv[-1] == str(STAGED)


@pytest.mark.parametrize("rpm, proof", [
    (Path("package.rpm"), None),
    (Path("/tmp/package.RPM"), None),
    (STAGED, "app-installer-owned-1"),
    (STAGED, PROOF_1 + "\n"),
])
def test_install_refuses_bad_arguments(ctx: Context, progress: RecordingProgress, rpm: Path,
                                       proof: str | None) -> None:
    with pytest.raises(InstallError):
        backend.install(rpm, reinstall=False, require_signature=False, proof=proof, ctx=ctx,
                        progress=progress)


def privileged_commands(ctx: Context, fake_runner: FakeRunner,
                        progress: RecordingProgress) -> list[Callable[[], None]]:
    fake_runner.script("dnf5", reply(REMOVE_DEP))
    fake_runner.script("rpm", reply(code=0))
    return [
        lambda: backend.install(STAGED, reinstall=False, require_signature=True, proof=PROOF_1,
                                ctx=ctx, progress=progress),
        lambda: backend.remove(DEP, ctx, progress),
    ]


@pytest.mark.parametrize("which", [0, 1])
def test_privileged_exit_codes(ctx: Context, fake_runner: FakeRunner,
                               progress: RecordingProgress, which: int) -> None:
    run = privileged_commands(ctx, fake_runner, progress)[which]
    fake_runner.script("pkexec", reply(code=126))
    with pytest.raises(Cancelled):
        run()
    for code, text in [(127, "rights were not granted"), (1, "exit code 1"), (-9, "code -9")]:
        fake_runner.script("pkexec", reply(stderr="line\n" * 20 + "the last line\n", code=code))
        with pytest.raises(CommandFailed, match=text) as caught:
            run()
        assert caught.value.code == code
        assert str(caught.value).endswith("the last line")
        assert str(caught.value).count("\n") == 10
    fake_runner.script("pkexec", RunError("pkexec produced too much output"))
    with pytest.raises(CommandFailed, match="too much output") as caught:
        run()
    assert caught.value.code is None


def test_a_broken_progress_does_not_stop_the_command(ctx: Context,
                                                     fake_runner: FakeRunner) -> None:
    class Broken(RecordingProgress):
        def step(self, text: str, fraction: float | None = None) -> None:
            raise Cancelled

    fake_runner.script("pkexec", reply("Complete!\n", code=0))
    backend.install(STAGED, reinstall=False, require_signature=False, proof=None, ctx=ctx,
                    progress=Broken())


# Removal

REMOVE_DEP = data("remove_dependents").replace("2 packages", "1 package").replace(
    "Removing dependent packages:\n usesdep noarch 0:1-1   @commandline   0.0   B\n", "")
NEEDED = """error: Failed dependencies:
\tdep >= 1 is needed by (installed) usesdep-1-1.noarch
\t(dep or other) is needed by (installed) a-b-2:3.4-5.fc45.x86_64
\tdep is needed by (installed) usesdep-1-1.noarch
"""
DEP_PREVIEW = ["/usr/bin/dnf5", "remove", "--assumeno", "--no-autoremove",
               "--setopt=color=never", "dep-0:1-1.noarch"]
DEP_TEST = ["/usr/bin/rpm", "-e", "--test", "dep-0:1-1.noarch"]


def test_remove_commands(ctx: Context, fake_runner: FakeRunner,
                         progress: RecordingProgress) -> None:
    fake_runner.script("dnf5", reply(REMOVE_DEP))
    fake_runner.script("rpm", reply(code=0))
    fake_runner.script("pkexec rpm", reply(code=0))
    backend.remove(DEP, ctx, progress)
    assert [(c.argv, c.timeout) for c in fake_runner.calls] == [
        (DEP_PREVIEW, 120), (DEP_TEST, 30),
        ([*PKEXEC, "/usr/bin/rpm", "-e", "dep-0:1-1.noarch"], None)]
    assert fake_runner.calls[-1].max_output == 256 * 2**20


@pytest.mark.parametrize("preview, erase, message, needed_by", [
    (reply(data("remove_dependents")), None, "needed by: usesdep", ("usesdep",)),
    (reply(REMOVE_DEP), reply(stderr=NEEDED), "needed by: a-b, usesdep", ("a-b", "usesdep")),
    (reply(REMOVE_DEP), reply(stderr="error: package dep-0:1-1.noarch is not installed\n"),
     "is not installed", ()),
    (reply(stderr=data("protected_stderr")), None, "Fedora protects dep", ()),
    (reply(stderr="Failed to resolve the transaction:\nProblem 1: The operation would result in "
                  "removing of running kernel: kernel-core-0:1-1.x86_64\n"),
     None, "Fedora protects dep", ()),
    (reply(stderr="Failed to resolve the transaction:\nProblem: other\n"), None, "other", ()),
    (reply(data("nothing"), code=0), None, "not possible", ()),
    (reply(REMOVE_DEP.replace("0:1-1", "0:2-1")), None, "not possible", ()),
    (reply(REMOVE_DEP.replace("noarch", "x86_64")), None, "not possible", ()),
    (reply(REMOVE_DEP.replace(" dep ", " dip ")), None, "not possible", ()),
    (reply(REMOVE_DEP.replace("Removing:\n", "Removing unused dependencies:\n")), None,
     "not possible", ()),
    (reply(data("install")), None, "not possible", ()),
])
def test_removal_refused(ctx: Context, fake_runner: FakeRunner, progress: RecordingProgress,
                         preview: RunResult, erase: RunResult | None, message: str,
                         needed_by: tuple[str, ...]) -> None:
    fake_runner.script("dnf5", preview)
    if erase is not None:
        fake_runner.script("rpm", erase)
    for run in (lambda: backend.check_remove(DEP, ctx),
                lambda: backend.remove(DEP, ctx, progress)):
        with pytest.raises(RemovalRefused, match=message) as caught:
            run()
        assert caught.value.needed_by == needed_by
    assert fake_runner.argvs("pkexec") == []


@pytest.mark.parametrize("preview, erase", [
    (RunError("dnf5 timed out"), None),
    (reply(data("skipped")), None),
    (reply(REMOVE_DEP), RunError("rpm timed out")),
])
def test_removal_check_that_fails(ctx: Context, fake_runner: FakeRunner,
                                  progress: RecordingProgress, preview: Any, erase: Any) -> None:
    fake_runner.script("dnf5", preview)
    if erase is not None:
        fake_runner.script("rpm", erase)
    with pytest.raises(InstallError):
        backend.remove(DEP, ctx, progress)
    assert fake_runner.argvs("pkexec") == []


@pytest.mark.parametrize("build", BAD_BUILDS)
def test_bad_names_start_nothing(ctx: Context, fake_runner: FakeRunner,
                                 progress: RecordingProgress, build: RpmBuild) -> None:
    with pytest.raises(InstallError, match="invalid"):
        backend.check_remove(build, ctx)
    with pytest.raises(InstallError, match="invalid"):
        backend.remove(build, ctx, progress)
    with pytest.raises(RemovalRefused, match="invalid"):
        backend.trace(build, DEP, PROOF_1, ctx, fresh=False)
    with pytest.raises(RemovalRefused, match="invalid"):
        backend.trace(dataclasses.replace(DEP, install_tid=1), build, PROOF_1, ctx, fresh=False)
    assert fake_runner.calls == []


# trace

class History:
    """The dnf5 history of one package, for the fake runner."""

    def __init__(self, runner: FakeRunner) -> None:
        self.transactions: list[dict[str, Any]] = []
        self.replies: dict[str, Any] = {}       # instead of the normal answer
        runner.script("dnf5", self.answer)

    def answer(self, argv: list[str]) -> RunResult:
        assert argv[:2] == ["/usr/bin/dnf5", "history"]
        assert argv[-1].startswith("--contains-pkgs=") and argv[-2] == "--json"
        if argv[2] in self.replies:
            return self.replies[argv[2]]
        newest_first = sorted(self.transactions, key=lambda t: -t["id"])
        if argv[2:-2] == ["list"]:
            keys = ("id", "start_time", "end_time", "user_id", "status")
            return reply(json.dumps([{k: t.get(k) for k in keys} for t in newest_first]), code=0)
        assert argv[2] == "info"
        first, last = map(int, argv[3].split(".."))
        return reply(json.dumps([t for t in newest_first if first <= t["id"] <= last]), code=0)

    def captured(self, *names: str) -> None:
        for name in names:
            self.transactions += json.loads(data(f"history_{name}"))

    def __getitem__(self, number: int) -> dict[str, Any]:
        [found] = [t for t in self.transactions if t["id"] == number]
        return found

    def add(self, *rows: str, comment: str = "", status: str = "Ok") -> int:
        """A transaction of 10 seconds, every 100 seconds. A row is "Upgrade foo 2"."""
        number = len(self.transactions) + 1
        packages = []
        for row in rows:
            action, name, version = row.rsplit(" ", 2)
            arch = "noarch"
            if ":" in version:
                version, arch = version.split(":")
            packages.append({"nevra": f"{name}-0:{version}-1.{arch}", "action": action,
                             "reason": "User", "repository": "@System"})
        self.transactions.append({
            "id": number, "start_time": number * 100,
            "end_time": 0 if status == "Started" else number * 100 + 10,
            "status": status, "comment": comment, "packages": packages})
        return number

    def update(self, new: str, *old: str, **options: str) -> int:
        return self.add(f"Upgrade foo {new}", *(f"Replaced foo {v}" for v in old), **options)


@pytest.fixture
def history(fake_runner: FakeRunner) -> History:
    return History(fake_runner)


@pytest.fixture
def tagged(history: History) -> History:
    """The app installed foo 1."""
    history.add("Install foo 1", comment=PROOF_1)
    return history


def foo(version: str, tid: int | None = None, *, header: str = "aa", name: str = "foo") -> RpmBuild:
    return RpmBuild(name, 0, version, "1", "noarch", header, tid)


@pytest.fixture
def trace(ctx: Context) -> Callable[..., str]:
    """The answer for foo: "ours", "updated", or the name of the exception."""
    def run(version: str, number: int, *, recorded: RpmBuild = foo("1"), proof: Any = PROOF_1,
            fresh: bool = True, seen: Any = (), offset: int = 5, header: str = "aa") -> str:
        build = foo(version, number * 100 + offset, header=header)
        try:
            return backend.trace(build, recorded, proof, ctx, fresh=fresh, seen_tids=seen)
        except (RemovalRefused, HistoryUnclear) as error:
            assert str(error).endswith(".") and "\n" not in str(error)    # one sentence, to show
            return type(error).__name__
    return run


REFUSED, UNCLEAR = "RemovalRefused", "HistoryUnclear"


def test_a_long_history(ctx: Context, fake_runner: FakeRunner, history: History) -> None:
    """An install and 15 updates, one of them (40) interrupted."""
    history.captured("browser")
    history[10]["comment"] = PROOF_1
    recorded = RpmBuild("browser", 0, "1.0", "1", "x86_64", "aa")
    now = RpmBuild("browser", 0, "16.0", "1", "x86_64", "bb", 1709000000)
    assert backend.trace(now, recorded, PROOF_1, ctx, fresh=True) == "updated"
    assert [(c.argv, c.timeout, c.env) for c in fake_runner.calls] == [
        (["/usr/bin/dnf5", "history", "list", "--json",
          "--contains-pkgs=browser"], 30, C_LOCALE),
        (["/usr/bin/dnf5", "history", "info", "10..55", "--json",
          "--contains-pkgs=browser"], 30, C_LOCALE)]
    during_update = history[40]["start_time"] + 1000
    assert backend.trace(
        now, recorded, PROOF_1, ctx, fresh=True, seen_tids=[during_update]) == "updated"
    history.transactions.remove(history[40])
    with pytest.raises(RemovalRefused):
        backend.trace(now, recorded, PROOF_1, ctx, fresh=True)


def test_interrupted_update_that_left_two_builds(ctx: Context, history: History) -> None:
    """Captured in a throwaway root, where dnf5 was killed."""
    history.captured("interrupted")
    proof = history[2]["comment"]
    first, last = foo("1", name="slow"), foo("3", history[4]["start_time"], name="slow")
    assert backend.trace(last, first, proof, ctx, fresh=True) == "updated"
    history[3]["status"] = "Ok"
    with pytest.raises(RemovalRefused):
        backend.trace(last, first, proof, ctx, fresh=True)


def test_captured_upgrade_by_the_app(ctx: Context, history: History) -> None:
    history.captured("info_1", "info_2")
    build = foo("2", history[2]["start_time"])
    assert backend.trace(build, build, PROOF_2, ctx, fresh=False) == "ours"


def test_captured_upgrade_of_an_untagged_install(ctx: Context, history: History) -> None:
    history.captured("info_3", "info_4")
    build = foo("2", history[4]["start_time"], name="bar")
    with pytest.raises(RemovalRefused):
        backend.trace(build, build, PROOF_4, ctx, fresh=False)
    history[3]["comment"] = PROOF_1
    assert backend.trace(build, build, PROOF_4, ctx, fresh=False) == "ours"


@pytest.mark.parametrize("fresh", [True, False])
def test_the_apps_own_install(trace, tagged: History, fresh: bool) -> None:
    assert trace("1", 1, fresh=fresh) == "ours"


@pytest.mark.parametrize("action", ["Upgrade", "Downgrade", "Reinstall"])
def test_updates_are_followed(trace, tagged: History, action: str) -> None:
    tagged.add(f"{action} foo 2", "Replaced foo 1")
    assert trace("2", 2) == "updated"
    tagged.add("Downgrade foo 1", "Replaced foo 2")
    assert trace("1", 3) == "updated"
    assert trace("1", 3, header="bb") == REFUSED       # the recorded version, another build
    assert trace("2", 2) == REFUSED                    # not what the chain ends with


def test_a_fresh_install_replaced_nothing(trace, tagged: History) -> None:
    """foo 1 was removed with rpm and put back by another program during the prompt.

    Neither is in the dnf5 history, so walking back would find the app's old install.
    """
    for action in ("Upgrade", "Downgrade", "Reinstall"):
        number = tagged.add(f"{action} foo 1", "Replaced foo 1", comment=PROOF_2)
        assert trace("1", number, proof=PROOF_2, fresh=False) == "ours"
        assert trace("1", number, proof=PROOF_2, fresh=True) == REFUSED
        tagged.transactions.pop()


def test_an_upgrade_by_the_app_after_updates(trace, tagged: History) -> None:
    tagged.update("2", "1")
    tagged.update("3", "2", comment=PROOF_2)
    third = foo("3")
    assert trace("3", 3, recorded=third, proof=PROOF_2, fresh=False) == "ours"
    tagged.update("4", "3")
    assert trace("4", 4, recorded=third, proof=PROOF_2, fresh=False) == "updated"
    tagged[1]["comment"] = ""                          # not installed by the app
    assert trace("4", 4, recorded=third, proof=PROOF_2, fresh=False) == REFUSED


def test_walking_back_ends_at_the_newest_install(trace, tagged: History) -> None:
    tagged.add("Remove foo 1")
    tagged.add("Install foo 1")
    number = tagged.update("2", "1", comment=PROOF_2)
    arguments = dict(recorded=foo("2"), proof=PROOF_2, fresh=False)
    assert trace("2", number, **arguments) == REFUSED
    tagged[3]["comment"] = PROOF_4
    assert trace("2", number, **arguments) == "ours"
    for transaction in (tagged[1], tagged[3]):
        tagged.transactions.remove(transaction)
    assert trace("2", number, **arguments) == REFUSED


@pytest.mark.parametrize("rows", [
    ["Remove foo 1"],
    ["Install foo 2"],
    ["Install foo 2", "Replaced foo 1"],
    ["Upgrade foo 2"],
    ["Replaced foo 1"],                                # replaced by another name
    ["Upgrade foo 2", "Replaced foo 1.5"],             # put there by plain rpm
    ["Upgrade foo 2:x86_64", "Replaced foo 1"],
    ["Upgrade foo 2", "Replaced foo 1:x86_64"],
    ["Upgrade foo 2", "Replaced foo 1", "Replaced foo 1.5"],
    ["Upgrade foo 2", "Replaced foo 1", "Replaced foo 1"],
    ["Upgrade foo 2", "Upgrade foo 2:i686", "Replaced foo 1"],
    ["Upgrade foo 2", "Replaced foo 1", "Remove foo 1"],
    ["Upgrade foo 2", "Replaced foo 1", "Something New foo 2"],
    ["Upgrade foo 2", "Replaced foo 1", "Reason Change foo 2"],
])
@pytest.mark.parametrize("last", [True, False])
def test_broken_chain(trace, tagged: History, rows: list[str], last: bool) -> None:
    number = tagged.add(*rows)
    if not last:
        number = tagged.update("3", "2")
    assert trace("2" if last else "3", number) == REFUSED


def test_install_of_another_architecture(trace, history: History) -> None:
    history.add("Install foo 1:x86_64", comment=PROOF_1)
    number = history.add("Upgrade foo 2", "Replaced foo 1:x86_64", comment=PROOF_2)
    assert trace("2", number, recorded=foo("2"), proof=PROOF_2, fresh=False) == REFUSED


def test_reason_change_is_skipped(trace, tagged: History) -> None:
    tagged.add("Reason Change foo 1")
    assert trace("1", 1) == "ours"
    tagged.update("2", "1")
    tagged.add("Reason Change foo 2", status="Started")
    assert trace("2", 3) == "updated"
    tagged.add("Reason Change foo 2", "Remove foo 2")
    assert trace("2", 3) == REFUSED


@pytest.mark.parametrize("status, before, after", [
    ("Started", "Unfinished", "Unfinished"), ("Error", "ours", "updated")])
def test_interrupted_update(trace, tagged: History, status: str, before: str,
                            after: str) -> None:
    """One that failed has ended: what is installed now says which build it left."""
    number = tagged.update("2", "1", status=status)
    assert trace("1", 1) == before
    assert trace("2", number) == after
    assert trace("2", 1) == trace("1", number) == trace("3", number) == REFUSED
    for old in (["1"], ["2"], ["1", "2"]):             # whatever was left
        last = tagged.update("3", *old)
        assert trace("3", last) == "updated"
        tagged.transactions.pop()
    for old in (["1.5"], ["1", "1.5"], []):
        last = tagged.update("3", *old)
        assert trace("3", last) == REFUSED
        tagged.transactions.pop()
    tagged.update("3", "2")
    last = tagged.update("4", "3", "2")                # settled by 3, so no longer possible
    assert trace("4", last) == REFUSED


def test_a_failed_update_must_not_hide_another_build(trace, tagged: History) -> None:
    tagged.update("2", "1", status="Error")
    assert trace("2", 2, seen=[100, 205]) == "updated"
    assert trace("2", 2, seen=[150]) == REFUSED
    tagged.update("3", "2")
    assert trace("3", 3, seen=[205]) == "updated"
    assert trace("3", 3, seen=[250]) == REFUSED        # it had ended by then


def test_failed_updates_in_a_row(trace, tagged: History) -> None:
    tagged.update("2", "1", status="Error")
    tagged.update("2", "1", status="Error")
    assert trace("1", 1) == "ours"
    assert trace("2", 2) == trace("2", 3) == "updated"
    tagged.update("3", "2", "1")
    assert trace("1", 1) == trace("2", 2) == REFUSED   # 3 succeeded
    tagged.update("4", "3", status="Error")
    assert trace("3", 4) == "updated" and trace("2", 2) == REFUSED


def test_two_interrupted_updates(trace, tagged: History) -> None:
    tagged.update("2", "1", status="Started")
    tagged.update("3", "2", status="Started")          # so only 2 was there
    assert trace("4", tagged.update("4", "3", "2")) == "updated"
    tagged.transactions.pop()
    assert trace("4", tagged.update("4", "3", "1")) == REFUSED


def test_status_of_the_apps_own_transaction_does_not_count(trace, tagged: History) -> None:
    tagged[1]["status"] = "Error"
    assert trace("1", 1) == "ours"
    tagged.update("2", "1")
    assert trace("2", 2) == "updated"


def test_a_failed_upgrade_by_the_app(trace, tagged: History) -> None:
    number = tagged.update("2", "1", comment=PROOF_2, status="Error")
    assert trace("1", 1) == "ours"                     # by the old record, which was restored
    assert trace("2", number, recorded=foo("2"), proof=PROOF_2, fresh=False) == "ours"


@pytest.mark.parametrize("status", ["Started", "Error"])
def test_own_install_that_did_not_end_well(trace, history: History, status: str) -> None:
    history.add("Install foo 1", comment=PROOF_1, status=status)
    assert trace("1", 1) == "ours"
    history.update("2", "1")
    assert trace("2", 2) == "updated"


def test_own_upgrade_killed_with_both_builds_installed(trace, tagged: History) -> None:
    number = tagged.update("2", "1", comment=PROOF_2, status="Started")
    own = dict(recorded=foo("2"), proof=PROOF_2, fresh=False)
    assert trace("2", number, **own) == "ours"
    assert trace("1", 1, **own) == "Unfinished"
    assert trace("3", tagged.update("3", "2", "1"), **own) == "updated"


def test_another_architecture_in_the_middle(trace, tagged: History) -> None:
    tagged.add("Upgrade foo 2:x86_64", "Replaced foo 1")
    assert trace("3", tagged.add("Upgrade foo 3", "Replaced foo 2:x86_64")) == REFUSED


def test_a_build_that_the_history_does_not_end_with(trace, tagged: History) -> None:
    number = tagged.update("2", "1")
    assert trace("3", number) == trace("1", number) == REFUSED


def test_install_tid_must_lie_in_the_last_transaction(trace, tagged: History) -> None:
    for number, version, state in ((1, "1", "ours"), (2, "2", "updated")):
        if number == 2:
            tagged.update("2", "1")
        assert trace(version, number, offset=0) == trace(version, number, offset=10) == state
        assert trace(version, number, offset=-1) == trace(version, number, offset=11) == REFUSED


def test_seen_builds_must_lie_in_the_chain(trace, tagged: History) -> None:
    tagged.update("2", "1", status="Started")
    tagged.add("Reason Change foo 2")
    tagged.update("3", "2")
    assert trace("3", 4, seen=[100, 110, 200, 299, 400, 410]) == "updated"
    for tid in (99, 111, 199, 301, 399, 411, 0, -1):
        assert trace("3", 4, seen=[100, tid]) == REFUSED
    for wrong in (["100"], [None], [True], "100", 100, None, {"100": 1}):
        assert trace("3", 4, seen=wrong) == REFUSED


@pytest.mark.parametrize("proof", ["", "app-installer-owned-1", PROOF_1.upper(), PROOF_1 + "\n",
                                   None])
def test_malformed_proof(trace, fake_runner: FakeRunner, tagged: History, proof: Any) -> None:
    assert trace("1", 1, proof=proof) == REFUSED
    assert fake_runner.calls == []


def test_the_proof_must_be_in_exactly_one_transaction(trace, tagged: History) -> None:
    assert trace("1", 1, proof=PROOF_2) == REFUSED
    tagged.update("2", "1", comment=PROOF_1)
    assert trace("1", 1) == trace("2", 2) == trace("2", 2, recorded=foo("2")) == REFUSED
    tagged[2]["comment"] = f"{PROOF_1} "
    assert trace("2", 2) == "updated"


def test_the_tagged_transaction_must_add_the_recorded_build(trace, tagged: History) -> None:
    assert trace("1", 1, recorded=foo("3")) == REFUSED
    assert trace("1", 1, recorded=foo("1", name="bar")) == REFUSED
    tagged[1]["packages"][0]["action"] = "Remove"
    assert trace("1", 1) == REFUSED


def test_names_that_only_start_alike(trace, tagged: History) -> None:
    tagged.add("Remove foo-libs 1", "Install foo2 1", "Upgrade foo-1 2")
    assert trace("1", 1) == "ours"
    tagged[1]["packages"][0]["nevra"] = "foo-libs-0:1-1.noarch"
    assert trace("1", 1) == REFUSED


def test_build_without_install_tid(ctx: Context, fake_runner: FakeRunner) -> None:
    with pytest.raises(RemovalRefused):
        backend.trace(foo("1"), foo("1"), PROOF_1, ctx, fresh=False)
    assert fake_runner.calls == []


def test_no_history(trace, history: History) -> None:
    assert trace("1", 1) == REFUSED


@pytest.mark.parametrize("key", ["id", "start_time", "end_time", "status", "comment", "packages"])
@pytest.mark.parametrize("value", ["missing", None, -1, 1.5, [7]])
def test_values_that_are_not_understood(trace, tagged: History, key: str, value: Any) -> None:
    if value == "missing":
        del tagged[1][key]
    else:
        tagged[1][key] = value
    tagged.replies["list"] = reply('[{"id": 1}]', code=0)
    tagged.replies["info"] = reply(json.dumps(tagged.transactions), code=0)
    assert trace("1", 1) == UNCLEAR


@pytest.mark.parametrize("package", [
    {"action": "Install"}, {"nevra": "foo-0:1-1.noarch"},
    {"action": 1, "nevra": "foo-0:1-1.noarch"},
    {"action": "Install", "nevra": 1}, {"action": "Install", "nevra": "foo-1"}])
def test_packages_that_are_not_understood(trace, tagged: History, package: Any) -> None:
    tagged[1]["packages"].append(package)
    assert trace("1", 1) == UNCLEAR


@pytest.mark.parametrize("listed, shown", [
    ([1, 2], [1]), ([1], [1, 2]), ([1, 1], [1]), ([1], [1, 1]), ([1, 1], [1, 1]), ([1], [2]),
    ([1], [])])
def test_the_two_commands_must_agree(trace, tagged: History, listed: list[int],
                                     shown: list[int]) -> None:
    tagged.replies["list"] = reply(json.dumps([{"id": n} for n in listed]), code=0)
    tagged.replies["info"] = reply(json.dumps([{**tagged[1], "id": n} for n in shown]), code=0)
    assert trace("1", 1) == UNCLEAR


@pytest.mark.parametrize("command", ["list", "info"])
@pytest.mark.parametrize("output, code", [
    ("", 0), ("{}", 0), ("[1]", 0), ('[{"id": "1"}]', 0), ("[" * 100000, 0), ("[{", 0),
    ("[]", 1),
])
def test_unreadable_history(trace, tagged: History, command: str, output: str, code: int) -> None:
    tagged.replies[command] = reply(output, code=code)
    assert trace("1", 1) == UNCLEAR


def test_history_command_fails(trace, fake_runner: FakeRunner) -> None:
    fake_runner.script("dnf5", RunError("dnf5 timed out"))
    assert trace("1", 1) == UNCLEAR
