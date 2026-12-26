"""Tests for handlers/appimage.py on built AppImages.

unsquashfs, bwrap and desktop-file-validate run for real; everything else goes to
the FakeRunner, whose "gio trash" moves items into a folder.
"""

from __future__ import annotations

import dataclasses
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import builders as b
import pytest

from app_installer.config import Config
from app_installer.handlers import appimage, common
from app_installer.handlers.appimage import AppImageHandler
from app_installer.handlers.base import Cancelled, Context, InstallError
from app_installer.handlers.common import InstalledApp
from app_installer.model import Plan, Record, plan_to_json
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
from app_installer.ui.confirm_page import clean_name
from app_installer.system import RunError, RunResult, SubprocessRunner

DESKTOP = """[Desktop Entry]
Type=Application
Name=Demo App
Name[de]=Vorfuehrung
GenericName=Demonstrator
Comment=Shows things
Exec=AppRun --flag "two words" %U
Icon=demo
Categories=Utility;
StartupWMClass=DemoWM
MimeType=x-scheme-handler/demo;
"""

REAL = {"unsquashfs", "bwrap", "desktop-file-validate"}


class MixedRunner:
    """Real for the read-only tools, fake for everything that changes the system."""

    def __init__(self, fake: Any) -> None:
        self.fake = fake
        self.real = SubprocessRunner()

    def run(self, argv, **kwargs):
        name = os.path.basename(argv[0])
        target = self.real if name in REAL and name not in self.fake._replies else self.fake
        return target.run(argv, **kwargs)


class Steps:
    def __init__(self) -> None:
        self.cancel = False
        self.steps: list[tuple[str, float | None]] = []
        self.on_step: Callable[[str], None] = lambda text: None

    def step(self, text: str, fraction: float | None = None) -> None:
        self.steps.append((text, fraction))
        self.on_step(text)

    def cancelled(self) -> bool:
        return self.cancel


@pytest.fixture
def record_store(paths: Paths) -> FileRecordStore:
    return FileRecordStore(paths)


@pytest.fixture
def ctx(ctx: Context, fake_runner: Any) -> Context:
    return dataclasses.replace(ctx, runner=MixedRunner(fake_runner))


@pytest.fixture(autouse=True)
def trash(tmp_path: Path, fake_runner: Any) -> Path:
    folder = tmp_path / "trash"
    folder.mkdir()

    def move(argv: list[str]) -> None:
        source = Path(argv[-1])
        os.rename(source, folder / f"{len(list(folder.iterdir()))}-{source.name}")

    fake_runner.script("gio", move)
    return folder


@pytest.fixture(autouse=True)
def not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(appimage, "running_from", lambda path: False)


handler = AppImageHandler()


def build(ctx: Context, version: str = "1.0", *, desktop: str = DESKTOP,
          icon: bytes = b.PNG_BYTES, name: str | None = None, **kwargs: Any) -> Path:
    folder = ctx.paths.home / "Downloads"
    folder.mkdir(exist_ok=True)
    return b.make_appimage(folder, desktop, icon, version=version,
                           name=name or f"Demo-{version}.AppImage", **kwargs)


def inspect(ctx: Context, path: Path) -> Plan:
    return handler.inspect(path, ctx, Steps())


def install(ctx: Context, path: Path, progress: Steps | None = None) -> Record:
    return handler.install(inspect(ctx, path), ctx, progress or Steps())


def snapshot(home: Path) -> dict[str, tuple[int, Any]]:
    """Every file and link below home; empty folders may stay after a rollback."""
    found: dict[str, tuple[int, Any]] = {}
    for folder, dirs, files in os.walk(home):
        for name in dirs + files:
            path = Path(folder) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                found[str(path.relative_to(home))] = (mode, os.readlink(path))
            elif stat.S_ISREG(mode):
                found[str(path.relative_to(home))] = (mode, path.read_bytes())
    return found


def fingerprint(path: Path) -> tuple:
    info = path.stat()   # ctime changes on any chmod, rename or link
    return (path.read_bytes(), info.st_mode, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)


def program(ctx: Context) -> Path:
    return ctx.paths.applications / "demo-app.AppImage"


def launcher(ctx: Context) -> Path:
    return ctx.paths.launchers / "demo-app.desktop"


def icon_file(ctx: Context) -> Path:
    return ctx.paths.icons / "demo-app.png"


def installed_files(ctx: Context) -> set[Path]:
    return {program(ctx), icon_file(ctx), launcher(ctx), ctx.paths.desktop / "demo-app.desktop"}


def trashed_contents(trash: Path) -> list[bytes]:
    return [item.read_bytes() for item in trash.iterdir()]


# detect and inspect

def test_detect(ctx: Context, tmp_path: Path) -> None:
    assert handler.detect(build(ctx))
    assert handler.detect(b.make_type1_appimage(tmp_path))
    plain = tmp_path / "x.AppImage"
    plain.write_bytes(b.elf_header())
    assert not handler.detect(plain)
    assert not handler.detect(tmp_path / "missing")


def test_inspect_builds_the_plan_and_writes_nothing(ctx: Context) -> None:
    path = build(ctx)
    before, source = snapshot(ctx.paths.home), fingerprint(path)
    folders = sorted(str(p) for p in ctx.paths.home.rglob("*"))

    plan = inspect(ctx, path)

    assert snapshot(ctx.paths.home) == before
    assert sorted(str(p) for p in ctx.paths.home.rglob("*")) == folders
    assert fingerprint(path) == source
    assert (plan.kind, plan.app_id, plan.name, plan.original_name) == (
        "appimage", "demo-app", "Demo App", "Demo App")
    assert (plan.version, plan.mode, plan.existing_version) == ("1.0", "install", None)
    assert plan.source == path and plan.source_size == path.stat().st_size
    assert plan.source_mtime_ns == path.stat().st_mtime_ns
    assert len(plan.source_sha256) == 64
    assert [(p.role, p.path) for p in plan.paths] == [
        ("program", program(ctx)), ("icon", icon_file(ctx)), ("launcher", launcher(ctx)),
        ("desktop_copy", ctx.paths.desktop / "demo-app.desktop")]
    assert not any(p.replaces_unmanaged for p in plan.paths)
    entry = plan.launcher
    assert entry is not None
    assert entry.args == ["--flag", "two words", "%U"]
    assert (entry.generic_name, entry.comment, entry.categories, entry.startup_wm_class) == (
        "Demonstrator", "Shows things", ["Utility"], "DemoWM")
    assert entry.translations == {"Name[de]": "Vorfuehrung"}
    assert plan.mime_types == entry.mime_types == ["x-scheme-handler/demo"]
    assert (plan.icon_bytes, plan.icon_ext) == (b.PNG_BYTES, "png")
    assert plan.register_mime and plan.desktop_copy
    assert plan.warnings == [] and plan.blockers == []


def test_desktop_copy_default_comes_from_the_config(ctx: Context) -> None:
    ctx = dataclasses.replace(ctx, config=Config(desktop_copy_default=False))
    plan = inspect(ctx, build(ctx))
    assert plan.desktop_copy is False


def test_wrong_architecture_blocks(ctx: Context) -> None:
    plan = inspect(ctx, build(ctx, machine="aarch64"))
    assert [n.code for n in plan.blockers] == ["wrong-arch"]
    before = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="x86_64"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == before


@pytest.mark.parametrize("flag, warned", [
    ("--no-sandbox", True), ("--no-sandbox=1", True), ("--no-sandboxing", False)])
def test_no_sandbox_is_kept_and_warned(ctx: Context, flag: str, warned: bool) -> None:
    plan = inspect(ctx, build(ctx, desktop=DESKTOP.replace("--flag", flag)))
    assert flag in plan.launcher.args
    assert ("no-sandbox-flag" in [n.code for n in plan.warnings]) is warned


def test_running_app_is_warned(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Path] = []
    monkeypatch.setattr(appimage, "running_from", lambda p: asked.append(p) or True)
    plan = inspect(ctx, build(ctx))
    assert [n.code for n in plan.warnings] == ["app-running"]
    assert asked == [program(ctx)]


@pytest.mark.parametrize("make", [b.make_dwarfs_like_appimage, b.make_type1_appimage])
def test_manual_mode_installs_with_a_typed_name(ctx: Context, make: Any) -> None:
    folder = ctx.paths.home / "Downloads"
    folder.mkdir()
    path = make(folder, name="My_Tool-2.5.1-x86_64.AppImage")

    plan = inspect(ctx, path)

    assert (plan.app_id, plan.name, plan.version) == (
        "my-tool", "My_Tool-2.5.1-x86_64", "2.5.1")
    assert plan.icon_bytes is None and plan.blockers == []
    assert [n.code for n in plan.warnings] == ["metadata-unreadable"]
    assert [p.role for p in plan.paths] == ["program", "launcher", "desktop_copy"]
    plan.name = plan.launcher.name = "Typed Name"
    record = handler.install(plan, ctx, Steps())
    assert record.name == "Typed Name" and record.user_overrides["name"] == "Typed Name"
    text = (ctx.paths.launchers / "my-tool.desktop").read_text()
    assert "Name=Typed Name\n" in text
    assert "Icon=application-x-executable\n" in text
    assert (ctx.paths.applications / "my-tool.AppImage").read_bytes() == path.read_bytes()


def test_entry_without_a_name_uses_the_file_name(ctx: Context) -> None:
    plan = inspect(ctx, build(ctx, desktop=DESKTOP.replace("Name=Demo App\n", ""),
                              name="Other.AppImage"))
    assert (plan.name, plan.app_id) == ("Other", "other")
    assert "metadata-unreadable" not in [n.code for n in plan.warnings]


def test_long_name_is_not_taken_for_an_edit(ctx: Context) -> None:
    plan = inspect(ctx, build(ctx, desktop=DESKTOP.replace("Demo App", "x" * 300)))
    assert plan.name == plan.original_name == "x" * 200


def test_inspect_fails_if_the_file_changes_while_hashing(
        ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    path = build(ctx)
    real = appimage.sha256_file

    def hash_then_grow(target: Path, progress: Any = None) -> str:
        digest = real(target, progress)
        with open(target, "ab") as handle:
            handle.write(b"more")
        return digest

    monkeypatch.setattr(appimage, "sha256_file", hash_then_grow)
    with pytest.raises(InstallError, match="changed"):
        inspect(ctx, path)


def test_inspect_of_an_unreadable_file_and_cancel(ctx: Context) -> None:
    with pytest.raises(InstallError):
        inspect(ctx, ctx.paths.home / "missing.AppImage")
    progress = Steps()
    progress.cancel = True
    with pytest.raises(Cancelled):
        handler.inspect(build(ctx), ctx, progress)


def test_interrupted_install_blocks(ctx: Context) -> None:
    path = build(ctx)
    interrupted = ctx.records.begin(inspect(ctx, path))
    interrupted.__enter__()     # never left, as after a crash
    plan = inspect(ctx, path)
    assert [n.code for n in plan.blockers] == ["interrupted-install"]
    with pytest.raises(InstallError):
        handler.install(plan, ctx, Steps())


# install

def test_fresh_install(ctx: Context, fake_runner: Any, trash: Path) -> None:
    path = build(ctx)
    source = fingerprint(path)
    before = set(snapshot(ctx.paths.home))
    plan = inspect(ctx, path)
    progress = Steps()

    record = handler.install(plan, ctx, progress)

    new = {ctx.paths.home / name for name in set(snapshot(ctx.paths.home)) - before}
    assert new == installed_files(ctx) | {ctx.paths.records / "demo-app.json"}
    assert {p.path for p in plan.paths} == installed_files(ctx)
    assert (record.state, record.version, record.name) == ("installed", "1.0", "Demo App")
    assert sorted(r.path for r in record.paths) == sorted(
        "~/" + str(p.relative_to(ctx.paths.home)) for p in installed_files(ctx))
    by_path = {r.path: r.sha256 for r in record.paths}
    assert by_path["~/Applications/demo-app.AppImage"] == plan.source_sha256
    assert program(ctx).read_bytes() == path.read_bytes()
    assert stat.S_IMODE(program(ctx).stat().st_mode) == 0o755
    assert program(ctx).stat().st_nlink == 1
    assert icon_file(ctx).read_bytes() == b.PNG_BYTES
    text = launcher(ctx).read_text()
    assert f'Exec={program(ctx)} --flag "two words" %U\n' in text
    assert "MimeType=x-scheme-handler/demo;\n" in text
    assert ("Copying the program", 1.0) in progress.steps
    assert fingerprint(path) == source
    assert not fake_runner.argvs("gio")


def test_upgrade_keeps_the_launcher_path_and_trashes_the_old_file(
        ctx: Context, trash: Path) -> None:
    old = build(ctx, "1.0")
    install(ctx, old)
    text = launcher(ctx).read_text()
    new = build(ctx, "2.0")

    plan = inspect(ctx, new)
    assert (plan.mode, plan.existing_version) == ("upgrade", "1.0")
    assert not any(p.replaces_unmanaged for p in plan.paths)
    record = handler.install(plan, ctx, Steps())

    assert record.version == "2.0"
    assert program(ctx).read_bytes() == new.read_bytes()
    assert launcher(ctx).read_text() == text
    assert old.read_bytes() in trashed_contents(trash)
    assert not list(ctx.paths.applications.glob(".*"))


def test_downgrade_is_warned_with_both_versions(ctx: Context) -> None:
    install(ctx, build(ctx, "2.0"))
    plan = inspect(ctx, build(ctx, "1.0"))
    assert plan.mode == "downgrade"
    warning, = plan.warnings
    assert warning.code == "downgrade"
    assert "2.0" in warning.message and "1.0" in warning.message


def test_overrides_are_reapplied_on_upgrade(ctx: Context) -> None:
    plan = inspect(ctx, build(ctx, "1.0"))
    plan.name = plan.launcher.name = "Mine"
    plan.icon_bytes, plan.icon_ext = b.SVG_BYTES, "svg"
    handler.install(plan, ctx, Steps())

    plan = inspect(ctx, build(ctx, "2.0"))

    assert (plan.app_id, plan.name, plan.original_name) == ("demo-app", "Mine", "Demo App")
    assert (plan.icon_bytes, plan.icon_ext) == (b.SVG_BYTES, "svg")
    assert ctx.paths.icons / "demo-app.svg" in [p.path for p in plan.paths]
    assert handler.install(plan, ctx, Steps()).user_overrides["name"] == "Mine"


def test_replacing_unmanaged_items(ctx: Context, trash: Path) -> None:
    program(ctx).parent.mkdir(parents=True)
    program(ctx).write_bytes(b"installed by hand")

    plan = inspect(ctx, build(ctx))
    assert [p.path for p in plan.paths if p.replaces_unmanaged] == [program(ctx)]
    # The confirm screen words this warning from the flag; a second one would repeat it.
    assert plan.warnings == []
    record = handler.install(plan, ctx, Steps())

    assert trashed_contents(trash) == [b"installed by hand"]
    assert record.replaced == ["~/Applications/demo-app.AppImage"]


def test_unmanaged_source_at_the_target(ctx: Context, trash: Path) -> None:
    program(ctx).parent.mkdir(parents=True)
    build(ctx).rename(program(ctx))
    content = program(ctx).read_bytes()
    plan = inspect(ctx, program(ctx))
    assert [n.code for n in plan.warnings] == ["source-replaced"]
    handler.install(plan, ctx, Steps())
    assert program(ctx).read_bytes() == content
    assert stat.S_IMODE(program(ctx).stat().st_mode) == 0o755
    assert trashed_contents(trash) == [content]


def test_only_the_file_itself_is_called_replaced(ctx: Context) -> None:
    program(ctx).parent.mkdir(parents=True)
    source = build(ctx)
    program(ctx).write_bytes(source.read_bytes())  # an unmanaged copy, not the source
    assert "source-replaced" not in [n.code for n in inspect(ctx, source).warnings]
    program(ctx).unlink()
    program(ctx).symlink_to(source)  # the link is replaced, the file stays
    assert "source-replaced" not in [n.code for n in inspect(ctx, source).warnings]


def test_something_appearing_after_recheck_is_not_overwritten(
        ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = inspect(ctx, build(ctx))
    progress = Steps()
    progress.on_step = lambda text: (
        program(ctx).write_bytes(b"someone else") if text == "Copying the program" else None)
    with pytest.raises(InstallError):
        handler.install(plan, ctx, progress)
    assert program(ctx).read_bytes() == b"someone else"
    assert not list(ctx.paths.applications.glob(".*"))
    assert ctx.records.get("demo-app") is None


def test_changed_source_is_refused(ctx: Context) -> None:
    path = build(ctx)
    plan = inspect(ctx, path)
    os.utime(path, ns=(1, 1))
    before = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="changed"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == before


def test_source_growing_during_the_copy_is_refused(
        ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    path = build(ctx)
    plan = inspect(ctx, path)
    real = os.open

    def grow_then_open(target: Any, *args: Any, **kwargs: Any) -> int:
        if target == plan.source:     # the copy opening it, after recheck
            with path.open("ab") as handle:
                handle.write(b"x" * 100)
        return real(target, *args, **kwargs)

    monkeypatch.setattr(os, "open", grow_then_open)
    with pytest.raises(InstallError, match="while it was being copied"):
        handler.install(plan, ctx, Steps())
    assert not program(ctx).exists()
    assert not list(ctx.paths.applications.glob(".*"))


def test_stale_part_file_is_replaced(ctx: Context) -> None:
    part = ctx.paths.applications / ".demo-app.AppImage.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"left by a crash")
    path = build(ctx)
    install(ctx, path)
    assert not part.exists()
    assert program(ctx).read_bytes() == path.read_bytes()


@pytest.mark.parametrize("kind", ["symlink", "folder"])
def test_part_that_is_not_a_file_is_left_alone(ctx: Context, kind: str) -> None:
    part = ctx.paths.applications / ".demo-app.AppImage.part"
    part.parent.mkdir(parents=True)
    victim = ctx.paths.home / "victim"
    victim.write_bytes(b"keep")
    if kind == "symlink":
        part.symlink_to(victim)
    else:
        part.mkdir()
    plan = inspect(ctx, build(ctx))
    before = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="in the way"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == before
    assert os.path.lexists(part)


# repair

def test_repair_keeps_an_intact_program(ctx: Context, trash: Path) -> None:
    path = build(ctx)
    install(ctx, path)
    kept = fingerprint(program(ctx))
    launcher(ctx).write_text("broken")
    plan = inspect(ctx, path)
    assert plan.mode == "repair"
    progress = Steps()

    record = handler.install(plan, ctx, progress)

    assert fingerprint(program(ctx)) == kept
    assert "Copying the program" not in [text for text, _ in progress.steps]
    assert launcher(ctx).read_text().startswith("[Desktop Entry]")
    assert len(record.paths) == 4


def damage(ctx: Context, how: str) -> None:
    if how == "missing":
        program(ctx).unlink()
    elif how == "changed":
        program(ctx).write_bytes(b"tampered")
    elif how == "not executable":
        program(ctx).chmod(0o644)
    else:
        other = ctx.paths.home / "other"
        program(ctx).rename(other)
        program(ctx).symlink_to(other)


@pytest.mark.parametrize("how", ["missing", "changed", "not executable", "symlink"])
def test_repair_copies_a_damaged_program_again(ctx: Context, how: str) -> None:
    path = build(ctx)
    install(ctx, path)
    damage(ctx, how)

    record = install(ctx, path)

    assert not program(ctx).is_symlink()
    assert program(ctx).read_bytes() == path.read_bytes()
    assert stat.S_IMODE(program(ctx).stat().st_mode) == 0o755
    assert len(record.paths) == 4


# Failures

def fail_copy(patch: pytest.MonkeyPatch, ctx: Context, error: BaseException) -> None:
    real = os.write

    def write(fd: int, data: Any) -> int:
        if os.readlink(f"/proc/self/fd/{fd}").endswith(".part"):
            real(fd, data[:10])     # a partial file is left to clean up
            raise error
        return real(fd, data)

    patch.setattr(os, "write", write)


def fail_hash(patch: pytest.MonkeyPatch, ctx: Context, error: BaseException) -> None:
    real = appimage.sha256_file

    def digest(path: Path, progress: Any = None) -> str:
        if path.name.endswith(".part"):
            raise error
        return real(path, progress)

    patch.setattr(appimage, "sha256_file", digest)


def fail_rename(patch: pytest.MonkeyPatch, ctx: Context, error: BaseException) -> None:
    def link(*args: Any, **kwargs: Any) -> None:
        raise error

    patch.setattr(os, "link", link)


def fail_open(target: Path, patch: pytest.MonkeyPatch, error: BaseException) -> None:
    real = os.open

    def opened(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == target and flags & os.O_CREAT:
            raise error
        return real(path, flags, *args, **kwargs)

    patch.setattr(os, "open", opened)


def fail_icon(patch: pytest.MonkeyPatch, ctx: Context, error: BaseException) -> None:
    fail_open(icon_file(ctx), patch, error)


def fail_launcher(patch: pytest.MonkeyPatch, ctx: Context, error: BaseException) -> None:
    fail_open(launcher(ctx), patch, error)


COPY_STEPS = [fail_copy, fail_hash, fail_rename]
ALL_STEPS = [*COPY_STEPS, fail_icon, fail_launcher]
CASES = (
    [(scenario, step) for scenario in ("fresh", "upgrade", "repair-changed",
                                       "repair-missing") for step in ALL_STEPS]
    + [("repair-intact", step) for step in (fail_icon, fail_launcher)]
)


def prepare(ctx: Context, scenario: str) -> Plan:
    path = build(ctx)
    if scenario != "fresh":
        install(ctx, path)
    if scenario == "upgrade":
        path = build(ctx, "2.0")
    elif scenario.startswith("repair-") and scenario != "repair-intact":
        damage(ctx, scenario.removeprefix("repair-"))
    return inspect(ctx, path)


@pytest.mark.parametrize("error", [OSError("injected"), KeyboardInterrupt(), Cancelled()],
                         ids=["oserror", "interrupt", "cancelled"])
@pytest.mark.parametrize("scenario, step", CASES, ids=lambda v: getattr(v, "__name__", v))
def test_failure_leaves_the_home_as_before(
        ctx: Context, fake_runner: Any, trash: Path, scenario: str, step: Any,
        error: BaseException) -> None:
    plan = prepare(ctx, scenario)
    before, source = snapshot(ctx.paths.home), fingerprint(plan.source)
    # An OSError from any step must reach the user as an InstallError.
    expected = InstallError if isinstance(error, OSError) else type(error)

    with pytest.MonkeyPatch.context() as patch:
        step(patch, ctx, error)
        with pytest.raises(expected):
            handler.install(plan, ctx, Steps())

    assert snapshot(ctx.paths.home) == before
    assert fingerprint(plan.source) == source
    assert not list(trash.iterdir())


@pytest.mark.parametrize("scenario", ["fresh", "upgrade", "repair-changed"])
def test_wrong_hash_of_the_written_copy(
        ctx: Context, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
    plan = prepare(ctx, scenario)
    before = snapshot(ctx.paths.home)
    real = os.write

    def corrupt(fd: int, data: Any) -> int:
        if os.readlink(f"/proc/self/fd/{fd}").endswith(".part"):
            return real(fd, bytes(len(data)))
        return real(fd, data)

    monkeypatch.setattr(os, "write", corrupt)
    with pytest.raises(InstallError, match="does not match"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == before


@pytest.mark.parametrize("scenario", ["fresh", "upgrade", "repair-changed"])
@pytest.mark.parametrize("when", ["copy", "before trash"])
def test_cancel_restores_everything(
        ctx: Context, fake_runner: Any, trash: Path, scenario: str, when: str) -> None:
    plan = prepare(ctx, scenario)
    before = snapshot(ctx.paths.home)
    progress = Steps()
    if when == "copy":
        progress.on_step = lambda text: setattr(
            progress, "cancel", text == "Copying the program" or progress.cancel)
    else:
        fake_runner.script("kbuildsycoca6", lambda argv: setattr(progress, "cancel", True))

    with pytest.raises(Cancelled):
        handler.install(plan, ctx, progress)

    assert snapshot(ctx.paths.home) == before
    assert not list(trash.iterdir())


def test_invalid_launcher_rolls_back_an_upgrade(ctx: Context, fake_runner: Any) -> None:
    plan = prepare(ctx, "upgrade")
    before = snapshot(ctx.paths.home)
    fake_runner.script("desktop-file-validate", RunResult(1, b"error: bad", b""))
    with pytest.raises(InstallError, match="not valid"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == before


# uninstall

def test_uninstall_trashes_exactly_the_recorded_paths(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    path = build(ctx)
    record = install(ctx, path)
    bystander = ctx.paths.applications / "other.AppImage"
    bystander.write_bytes(b"not ours")

    handler.uninstall(record, ctx, Steps())

    assert {Path(argv[-1]) for argv in fake_runner.argvs("gio")} == installed_files(ctx)
    assert len(fake_runner.argvs("gio")) == 4
    assert not any(p.exists() for p in installed_files(ctx))
    assert bystander.exists() and path.exists()
    assert ctx.records.get("demo-app") is None


# Ids made by an earlier rule

def test_an_app_with_an_older_id_is_upgraded_under_it(
        ctx: Context, monkeypatch: pytest.MonkeyPatch, trash: Path) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(appimage, "make_app_id", lambda name: "demo-app-v1")
        old = install(ctx, build(ctx))
    assert old.id == "demo-app-v1"
    first = (ctx.paths.applications / "demo-app-v1.AppImage").read_bytes()

    plan = inspect(ctx, build(ctx, "2.0"))
    assert (plan.app_id, plan.mode, plan.existing_version) == ("demo-app-v1", "upgrade", "1.0")
    assert plan.launcher.app_id == "demo-app-v1"
    assert all(p.path.name.startswith("demo-app-v1.") for p in plan.paths)
    assert not any(p.replaces_unmanaged for p in plan.paths)
    notice, = plan.warnings
    assert notice.code == "matched-by-name" and "Demo App 1.0" in notice.message
    record = handler.install(plan, ctx, Steps())
    assert [r.id for r in ctx.records.list()] == ["demo-app-v1"] == [record.id]
    assert record.version == "2.0" and first in trashed_contents(trash)
    assert not program(ctx).exists()


def test_two_apps_with_older_ids_block(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    for version, app_id in (("1.0", "demo-app-v1"), ("2.0", "demo-app-v2")):
        with monkeypatch.context() as patch:
            patch.setattr(appimage, "make_app_id", lambda name, app_id=app_id: app_id)
            install(ctx, build(ctx, version))
    before = snapshot(ctx.paths.home)
    source = build(ctx, "3.0")
    plan = inspect(ctx, source)
    assert [n.code for n in plan.blockers] == ["several-installed"]
    assert "Demo App 1.0" in plan.blockers[0].message
    assert "Demo App 2.0" in plan.blockers[0].message
    with pytest.raises(InstallError):
        handler.install(plan, ctx, Steps())
    source.unlink()
    assert snapshot(ctx.paths.home) == before


def test_an_app_that_appears_after_inspect_stops_the_install(
        ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = inspect(ctx, build(ctx, "2.0"))
    with monkeypatch.context() as patch:
        patch.setattr(appimage, "make_app_id", lambda name: "demo-app-v1")
        install(ctx, build(ctx, "1.0"))
    with pytest.raises(InstallError, match="installed changed"):
        handler.install(plan, ctx, Steps())
    assert not program(ctx).exists()


def test_a_beta_is_installed_next_to_the_normal_app(ctx: Context) -> None:
    install(ctx, build(ctx, "1.1"))
    kept = program(ctx).read_bytes()
    beta = DESKTOP.replace("Name=Demo App\n", "Name=Demo App 1.2-beta3\n")
    plan = inspect(ctx, build(ctx, "1.2-beta3", desktop=beta))
    assert (plan.app_id, plan.mode, plan.version) == ("demo-app-beta", "install", "1.2-beta3")
    handler.install(plan, ctx, Steps())
    assert {r.id for r in ctx.records.list()} == {"demo-app", "demo-app-beta"}
    assert program(ctx).read_bytes() == kept


# Apps that updated themselves

def update_itself(ctx: Context, version: str | None, padding: int = 0) -> bytes:
    """Replace the installed program, as an app's own updater does."""
    made = b.make_appimage(ctx.paths.home / "Downloads", DESKTOP, b.PNG_BYTES, version=version,
                           name="update")
    data = made.read_bytes() + bytes(padding)
    made.unlink()
    program(ctx).write_bytes(data)
    return data


def warned(plan: Plan) -> list[str]:
    return [notice.code for notice in plan.warnings]


def recorded_hash(record: Record) -> str | None:
    return next(p.sha256 for p in record.paths if p.path.endswith(".AppImage"))


def test_installed_app(ctx: Context) -> None:
    record = install(ctx, build(ctx))
    for quick in (True, False):
        assert handler.installed_app(record, ctx, Steps(), quick=quick) == InstalledApp("1.0")
    update_itself(ctx, "3.0", padding=9000)
    for quick in (True, False):
        assert handler.installed_app(record, ctx, Steps(), quick=quick) == InstalledApp(
            "3.0", changed=True)
    program(ctx).write_bytes(b"cut")
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp("1.0", True, True)
    program(ctx).unlink()
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp("1.0")


def test_quick_does_not_hash(ctx: Context, monkeypatch: pytest.MonkeyPatch) -> None:
    record = install(ctx, build(ctx))

    def fail(*args: Any) -> str:
        raise AssertionError("hashed")

    monkeypatch.setattr(common, "sha256_file", fail)
    assert handler.installed_app(record, ctx, Steps(), quick=True) == InstalledApp("1.0")


@pytest.mark.parametrize("make", [b.make_dwarfs_like_appimage, b.make_type1_appimage])
def test_an_unreadable_kind_is_not_called_damaged(ctx: Context, tmp_path: Path,
                                                  make: Any) -> None:
    record = install(ctx, build(ctx))
    program(ctx).write_bytes(make(tmp_path).read_bytes())
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp(None, changed=True)


def test_an_older_file_keeps_the_self_updated_program(ctx: Context, trash: Path) -> None:
    source = build(ctx)
    first = install(ctx, source)
    update_itself(ctx, "3.0")
    before = fingerprint(program(ctx))

    plan = inspect(ctx, source)
    assert (plan.mode, plan.existing_version, plan.version) == ("downgrade", "3.0", "1.0")
    assert plan.keep_installed is True
    assert warned(plan) == ["program-changed"]
    assert "3.0" in plan.warnings[0].message and "1.0" in plan.warnings[0].message
    plan.name = plan.launcher.name = "Renamed"
    record = handler.install(plan, ctx, Steps())

    assert fingerprint(program(ctx)) == before
    assert recorded_hash(record) == recorded_hash(first)
    assert record.version == "3.0" and record.source == first.source
    assert "Name=Renamed\n" in launcher(ctx).read_text()
    assert before[0] not in trashed_contents(trash)
    # The file still counts as changed by the app, and asks again.
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp("3.0", changed=True)
    assert inspect(ctx, source).keep_installed is True


def test_the_other_choice_puts_the_older_file_in(ctx: Context, trash: Path) -> None:
    source = build(ctx)
    install(ctx, source)
    updated = update_itself(ctx, "3.0")
    plan = inspect(ctx, source)
    plan.keep_installed = False
    record = handler.install(plan, ctx, Steps())
    assert program(ctx).read_bytes() == source.read_bytes()
    assert updated in trashed_contents(trash)
    assert record.version == "1.0" and recorded_hash(record) == plan.source_sha256
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp("1.0")


def test_a_newer_file_is_a_plain_upgrade(ctx: Context, trash: Path) -> None:
    install(ctx, build(ctx))
    updated = update_itself(ctx, "3.0")
    source = build(ctx, "4.0")
    plan = inspect(ctx, source)
    assert (plan.mode, plan.existing_version, plan.keep_installed) == ("upgrade", "3.0", None)
    assert plan.warnings == []
    record = handler.install(plan, ctx, Steps())
    assert record.version == "4.0" and program(ctx).read_bytes() == source.read_bytes()
    assert updated in trashed_contents(trash)


@pytest.mark.parametrize("dropped", ["1.0", "2.0", "4.0"])
def test_without_a_version_the_program_is_kept(ctx: Context, dropped: str) -> None:
    install(ctx, build(ctx))
    updated = update_itself(ctx, None)
    plan = inspect(ctx, build(ctx, dropped))
    assert (plan.existing_version, plan.keep_installed) == (None, True)
    assert "unknown version" in plan.warnings[0].message
    record = handler.install(plan, ctx, Steps())
    assert record.version is None and program(ctx).read_bytes() == updated


@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_a_damaged_program_is_replaced(ctx: Context, version: str) -> None:
    install(ctx, build(ctx))
    whole = program(ctx).read_bytes()
    program(ctx).write_bytes(whole[:500])       # the rest of the image is missing
    source = build(ctx, version)
    plan = inspect(ctx, source)
    assert plan.keep_installed is None and warned(plan) == ["program-damaged"]
    assert plan.mode == ("repair" if version == "1.0" else "upgrade")
    handler.install(plan, ctx, Steps())
    assert program(ctx).read_bytes() == source.read_bytes()


def test_the_file_the_app_updated_itself_to(ctx: Context) -> None:
    """Our own copy goes in, so that the record knows the file again."""
    install(ctx, build(ctx))
    source = build(ctx, "3.0")
    program(ctx).write_bytes(source.read_bytes())
    plan = inspect(ctx, source)
    assert (plan.mode, plan.keep_installed) == ("repair", None)
    record = handler.install(plan, ctx, Steps())
    assert recorded_hash(record) == plan.source_sha256
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp("3.0")


@pytest.mark.parametrize("keep", [True, False])
@pytest.mark.parametrize("before, after", [(None, "3.0"), ("3.0", "3.1"), ("3.0", None)])
def test_a_program_that_changes_after_inspect_stops_the_install(
        ctx: Context, before: str | None, after: str | None, keep: bool) -> None:
    source = build(ctx)
    install(ctx, source)
    if before is not None:
        update_itself(ctx, before)
    plan = inspect(ctx, source)
    if plan.keep_installed is not None:
        plan.keep_installed = keep
    if after is None:
        program(ctx).unlink()
    else:
        update_itself(ctx, after)
    home = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="installed changed"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == home


@pytest.mark.parametrize("keep", [True, False])
def test_the_hash_is_compared_again_even_if_the_version_stays(ctx: Context, keep: bool) -> None:
    source = build(ctx)
    install(ctx, source)
    update_itself(ctx, "3.0")
    plan = inspect(ctx, source)
    plan.keep_installed = keep
    update_itself(ctx, "3.0", padding=4096)
    home = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="installed changed"):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == home


def test_keeping_is_refused_when_there_is_nothing_to_ask(ctx: Context) -> None:
    source = build(ctx)
    install(ctx, source)
    plan = inspect(ctx, build(ctx, "2.0"))
    plan.keep_installed = True
    with pytest.raises(InstallError):
        handler.install(plan, ctx, Steps())


def test_a_failed_install_that_keeps_the_program_changes_nothing(
        ctx: Context, fake_runner: Any) -> None:
    source = build(ctx)
    install(ctx, source)
    update_itself(ctx, "3.0")
    plan = inspect(ctx, source)
    home = snapshot(ctx.paths.home)
    fake_runner.script("desktop-file-validate", RunResult(1, b"error: bad", b""))
    with pytest.raises(InstallError):
        handler.install(plan, ctx, Steps())
    assert snapshot(ctx.paths.home) == home


def test_the_record_does_not_get_the_private_keys(ctx: Context) -> None:
    assert not [key for key in install(ctx, build(ctx)).extra if key.startswith("_")]


# Files that are not whole, and tools that fail

@pytest.mark.parametrize("size", [b.ELF_SIZE, b.ELF_SIZE + 20, b.ELF_SIZE + 200])
def test_a_download_that_stopped_early_is_blocked(ctx: Context, size: int) -> None:
    source = build(ctx)
    assert inspect(ctx, source).blockers == []
    source.write_bytes(source.read_bytes()[:size])
    blocker, = inspect(ctx, source).blockers
    assert blocker.code == "incomplete" and "not complete" in blocker.message


@pytest.mark.parametrize("make", [b.make_dwarfs_like_appimage, b.make_type1_appimage])
def test_other_kinds_are_not_called_incomplete(ctx: Context, tmp_path: Path, make: Any) -> None:
    assert inspect(ctx, make(tmp_path)).blockers == []


@pytest.mark.parametrize("reply", [RunResult(1, b"", b"no"), RunError("bwrap timed out")],
                         ids=["exit", "error"])
def test_a_tool_that_fails_does_not_make_the_program_damaged(
        ctx: Context, fake_runner: Any, reply: Any) -> None:
    record = install(ctx, build(ctx))
    update_itself(ctx, "3.0")
    source = build(ctx, name="Demo-App-1.0.AppImage")

    fake_runner.script("bwrap", reply)
    assert handler.installed_app(record, ctx, Steps()) == InstalledApp(None, changed=True)
    plan = inspect(ctx, source)
    assert plan.app_id == "demo-app" and plan.keep_installed is True
    assert "program-damaged" not in warned(plan)


def test_an_inspected_plan_can_be_written_as_json(ctx: Context) -> None:
    plan_to_json(inspect(ctx, build(ctx)))


# Names that differ only in what an id leaves out

@pytest.mark.parametrize("old, new, renamed, warns", [
    ("QQ\u97f3\u4e50", "QQ", False, True), ("QQ", "QQ\u97f3\u4e50", False, True),
    ("Notepad", "Notepad++", False, True), ("QQ\u97f3\u4e50", "QQ\u97f3\u4e50", False, False),
    ("Demo App", "demo app", False, False), ("QQ\u97f3\u4e50", "QQ", True, False),
])
def test_a_name_with_other_letters_is_warned_about(
        ctx: Context, old: str, new: str, renamed: bool, warns: bool) -> None:
    def named(name: str) -> str:
        return DESKTOP.replace("Name=Demo App", f"Name={name}")

    first = inspect(ctx, build(ctx, desktop=named(old)))
    if renamed:
        first.name = first.launcher.name = "Mine"
    handler.install(first, ctx, Steps())
    plan = inspect(ctx, build(ctx, "2.0", desktop=named(new)))
    assert plan.app_id == first.app_id and plan.mode == "upgrade"
    assert ("matched-by-name" in warned(plan)) is warns
    if warns:
        message = next(n.message for n in plan.warnings if n.code == "matched-by-name")
        assert old in message and "replaces it" in message


@pytest.mark.parametrize("name", ["De\u202emo", ""])
def test_invisible_characters_in_a_name_are_not_an_edit(ctx: Context, name: str) -> None:
    entry = f"[Desktop Entry]\nType=Application\nName={name}\nExec=demo\n"
    plan = inspect(ctx, build(ctx, desktop=entry, name="De\u200bmo.AppImage"))
    assert plan.name == plan.original_name == clean_name(plan.name) == "Demo"
