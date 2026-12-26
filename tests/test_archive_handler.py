"""The archive handler, from inspect to uninstall, against the real record store."""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import stat
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from app_installer import records
from app_installer.config import Config
from app_installer.desktop_entry import exec_line
from app_installer.handlers import archive, archive_guess, common
from app_installer.handlers.appimage import AppImageHandler
from app_installer.handlers.archive import ArchiveHandler
from app_installer.handlers.base import Cancelled, Context, InstallError
from app_installer.model import Plan, Record, plan_to_json
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
from app_installer.safety import SafetyError
from app_installer.system import RunResult
from app_installer.ui.confirm_page import ConfirmPage
from builders import (
    AARCH64_APP, BLENDER, GHIDRA, HOSTILE_ARCHIVES, INSTALLER_SCRIPT_ONLY, JETBRAINS,
    PNG_BYTES, POSTMAN, SOURCE_TREE, Layout, directory, elf_file, file, make_appimage,
    make_png, make_tar, make_zip, script_file, symlink,
)

HANDLER = ArchiveHandler()

# name of the layout: (layout, app id, program, icon)
REAL = {
    "jetbrains": (JETBRAINS, "intellij-idea", "bin/idea", "bin/idea.svg"),
    "blender": (BLENDER, "blender", "blender", "blender.svg"),
    "postman": (POSTMAN, "postman", "Postman", "app/resources/app/assets/icon.png"),
    "ghidra": (GHIDRA, "ghidra", "ghidraRun", None),
}


class Steps:
    """A Progress that cancels once a given step is reported."""

    def __init__(self, cancel_at: str | None = None) -> None:
        self.cancel_at = cancel_at
        self.cancel = False
        self.seen: list[str] = []

    def step(self, text: str, fraction: float | None = None) -> None:
        self.seen.append(text)
        if text == self.cancel_at:
            self.cancel = True

    def cancelled(self) -> bool:
        return self.cancel


@pytest.fixture
def record_store(paths: Paths) -> FileRecordStore:
    return FileRecordStore(paths)


@pytest.fixture(autouse=True)
def trash(tmp_path: Path, fake_runner: Any) -> Path:
    """A fake "gio trash" that really moves the item."""
    folder = tmp_path / "trash"
    folder.mkdir()

    def move(argv: list[str]) -> None:
        source = Path(argv[-1])
        os.rename(source, folder / f"{len(list(folder.iterdir()))}-{source.name}")

    fake_runner.script("gio", move)
    return folder


@pytest.fixture(autouse=True)
def no_staging_survives(paths: Paths, tmp_path: Path) -> Iterator[None]:
    yield
    assert list(paths.opt.glob(".staging-*")) == []
    # Let pytest remove the read-only folders some tests make.
    for folder, _dirs, _files in os.walk(tmp_path):
        os.chmod(folder, 0o755)


@pytest.fixture
def downloads(tmp_path: Path) -> Path:
    folder = tmp_path / "downloads"
    folder.mkdir()
    return folder


def snapshot(home: Path) -> dict[str, tuple[int, Any]]:
    """Every folder, file and link below home, with modes and contents."""
    found: dict[str, tuple[int, Any]] = {}
    for folder, dirs, files in os.walk(home):
        for name in dirs + files:
            path = Path(folder) / name
            mode = path.lstat().st_mode
            content = None
            if stat.S_ISLNK(mode):
                content = os.readlink(path)
            elif stat.S_ISREG(mode):
                content = path.read_bytes()
            found[str(path.relative_to(home))] = (mode, content)
    return found


def make_folders(paths: Paths) -> None:
    """The app's folders, so that a rollback can be compared exactly."""
    for folder in (*paths.allowed_roots(), paths.records):
        folder.mkdir(parents=True, exist_ok=True)


def inspect(path: Path, ctx: Context) -> Plan:
    return HANDLER.inspect(path, ctx, Steps())


def install(plan: Plan, ctx: Context, progress: Steps | None = None) -> Record:
    return HANDLER.install(plan, ctx, progress or Steps())


def codes(notices: list[Any]) -> set[str]:
    return {notice.code for notice in notices}


def app(downloads: Path, version: str = "1.0", extra: Layout | None = None,
        name: str | None = None) -> Path:
    """A small wrapped app "demo" with one program and an icon."""
    top = f"demo-{version}"
    layout = [
        file(f"{top}/demo", b"#!/bin/sh\n# " + version.encode() + b"\n", 0o755),
        file(f"{top}/icon.png", PNG_BYTES),
        file(f"{top}/data/readme", version.encode()),
        *(extra or []),
    ]
    return make_tar(downloads, layout, name=name or f"demo-{version}.tar.gz")


def readonly(folder: Path) -> None:
    os.chmod(folder, 0o500)


# Detection

@pytest.mark.parametrize("compression", ["none", "gz", "xz", "bz2", "zstd"])
def test_detects_tar(downloads: Path, compression: str) -> None:
    built = make_tar(downloads, GHIDRA, compression, name="no-extension")
    assert HANDLER.detect(built)


def test_detects_zip_and_nothing_else(downloads: Path) -> None:
    assert HANDLER.detect(make_zip(downloads, GHIDRA, name="thing"))
    other = downloads / "other.tar.gz"
    other.write_bytes(b"just text\n")
    assert not HANDLER.detect(other)


# Real layouts

@pytest.mark.parametrize("make", [make_tar, make_zip], ids=["tar", "zip"])
@pytest.mark.parametrize("layout_name", list(REAL))
def test_real_layouts(ctx: Context, paths: Paths, downloads: Path, make: Any,
                      layout_name: str) -> None:
    layout, app_id, program, icon = REAL[layout_name]
    source = make(downloads, layout)
    before = snapshot(paths.home)

    plan = inspect(source, ctx)
    assert snapshot(paths.home) == before  # inspect writes nothing
    assert plan.blockers == []
    assert (plan.app_id, plan.program, plan.mode) == (app_id, program, "install")
    target = paths.opt / app_id
    assert plan.paths[0].path == target and plan.paths[0].type == "dir"
    assert plan.launcher.program == target / program

    record = install(plan, ctx)
    assert record.state == "installed"
    launcher = (paths.launchers / f"{app_id}.desktop").read_text()
    assert f"Exec={target / program}" in launcher
    assert (target / program).is_file()
    assert os.access(target / program, os.X_OK)
    assert record.extra["program"] == program
    assert record.extra["icon"] == icon
    if icon is not None:
        installed = paths.icons / f"{app_id}{Path(icon).suffix}"
        assert installed.read_bytes() == (target / icon).read_bytes()
    assert json.loads((target / ".app-installer.json").read_text()) == {"id": app_id}
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    folder = [p for p in record.paths if p.type == "dir"]
    assert [(p.path, p.marker) for p in folder] == [(f"~/.local/opt/{app_id}", True)]
    assert not any(".staging" in p.path for p in record.paths)


def test_postman_link_survives_flattening(ctx: Context, paths: Paths, downloads: Path) -> None:
    install(inspect(make_tar(downloads, POSTMAN), ctx), ctx)
    assert os.readlink(paths.opt / "postman" / "Postman") == "app/Postman"


def test_archive_without_a_single_top_folder_is_wrapped(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    layout = [elf_file("demo"), file("data/readme", b"x")]
    plan = inspect(make_tar(downloads, layout, name="demo.tar.gz"), ctx)
    install(plan, ctx)
    target = paths.opt / "demo"
    assert (target / "demo").is_file() and (target / "data" / "readme").is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o755  # staging itself was private


def test_zip_without_unix_modes(ctx: Context, paths: Paths, downloads: Path) -> None:
    source = downloads / "idea.zip"
    with zipfile.ZipFile(source, "w") as built:
        for entry in JETBRAINS:
            info = zipfile.ZipInfo(entry.path)
            built.writestr(info, entry.data)
            info.external_attr = 0
    plan = inspect(source, ctx)
    assert plan.program == "bin/idea"
    install(plan, ctx)
    target = paths.opt / "intellij-idea"
    assert stat.S_IMODE((target / "bin" / "idea").stat().st_mode) == 0o755
    assert (target / "bin" / "idea.sh").stat().st_mode & 0o111  # a script: "#!"
    assert not (target / "bin" / "idea.svg").stat().st_mode & 0o111  # not a program


# Blockers and the program choice

@pytest.mark.parametrize("layout, code", [
    (SOURCE_TREE, "source-code"),
    (AARCH64_APP, "wrong-arch"),
    (INSTALLER_SCRIPT_ONLY, "installer-only"),
    ([file("docs/readme.txt", b"hello")], "no-program"),
])
def test_blocked_layouts(ctx: Context, paths: Paths, downloads: Path,
                         layout: Layout, code: str) -> None:
    plan = inspect(make_tar(downloads, layout), ctx)
    assert codes(plan.blockers) == {code}
    before = snapshot(paths.home)
    with pytest.raises(InstallError):
        install(plan, ctx)
    assert snapshot(paths.home) == before


# These are accepted with their special bits stripped, not refused.
_STRIPPED = {"setuid_tar", "setuid_zip"}


@pytest.mark.parametrize("name", sorted(set(HOSTILE_ARCHIVES) - _STRIPPED))
def test_hostile_archives_are_blocked(ctx: Context, paths: Paths, downloads: Path,
                                      monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    if name.startswith("too_many"):
        monkeypatch.setattr(archive.archive_io, "MAX_ENTRIES", 50)
    source = HOSTILE_ARCHIVES[name](downloads)
    outside = snapshot(downloads)
    before = snapshot(paths.home)
    plan = inspect(source, ctx)
    assert plan.blockers
    assert "no-program" not in codes(plan.blockers)
    plan.blockers = []
    plan.program = plan.program or "ok.txt"
    with pytest.raises(InstallError):
        install(plan, ctx)
    assert snapshot(paths.home) == before
    assert snapshot(downloads) == outside


def test_unreadable_file_raises(ctx: Context, downloads: Path) -> None:
    with pytest.raises(InstallError):
        inspect(downloads / "missing.tar.gz", ctx)


def test_inspect_can_be_cancelled(ctx: Context, downloads: Path) -> None:
    with pytest.raises(Cancelled):
        HANDLER.inspect(app(downloads), ctx, Steps("Looking for the program"))


def _tie(downloads: Path) -> Path:
    layout = [script_file("kit-1.0/alpha"), script_file("kit-1.0/beta")]
    return make_tar(downloads, layout, name="kit-1.0.tar.gz")


def test_tie_is_left_to_the_user(ctx: Context, paths: Paths, downloads: Path,
                                 qtbot: Any) -> None:
    plan = inspect(_tie(downloads), ctx)
    assert plan.blockers == [] and plan.program is None
    assert plan.launcher.program == paths.opt / "kit"
    with pytest.raises(InstallError, match="No program"):
        install(plan, ctx)

    page = ConfirmPage(paths)
    qtbot.addWidget(page)
    page.load(plan)
    assert not page.ready
    page.program_box.setCurrentIndex(2)
    assert plan.program == "beta" and page.ready
    record = install(plan, ctx)
    assert record.extra["program"] == "beta"
    launcher = (paths.launchers / "kit.desktop").read_text()
    assert f"Exec={paths.opt / 'kit' / 'beta'}" in launcher
    assert exec_line(plan.launcher).startswith("Exec=")


@pytest.mark.parametrize("program", [
    "../x", "/bin/sh", "data", "missing", "data/../demo", "./demo", ".app-installer.json", "",
])
def test_program_must_be_a_file_of_the_archive(ctx: Context, paths: Paths, downloads: Path,
                                               program: str) -> None:
    plan = inspect(app(downloads), ctx)
    plan.program = program
    before = snapshot(paths.home)
    with pytest.raises(InstallError):
        install(plan, ctx)
    assert snapshot(paths.home) == before


def test_changed_source_is_refused(ctx: Context, paths: Paths, downloads: Path) -> None:
    source = app(downloads)
    plan = inspect(source, ctx)
    with source.open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(InstallError, match="changed"):
        install(plan, ctx)
    assert not (paths.opt / "demo").exists()


# Links

@pytest.mark.parametrize("links", [
    [symlink("demo-1.0/l", "..")],
    [symlink("demo-1.0/a", "../demo-1.0/demo")],
    [symlink("demo-1.0/dot", "."), symlink("demo-1.0/b", "dot/..")],
    [symlink("demo-1.0/data/up", "../..")],
], ids=["parent", "out-and-back", "chain", "nested"])
def test_links_leaving_the_flattened_folder(ctx: Context, paths: Paths, downloads: Path,
                                            links: Layout) -> None:
    source = app(downloads, extra=links)
    plan = inspect(source, ctx)
    assert codes(plan.blockers) == {"link-outside"}

    plan.blockers = []  # the check in staging must catch it on its own
    make_folders(paths)
    before = snapshot(paths.home)
    with pytest.raises(InstallError, match="leads out"):
        install(plan, ctx)
    assert snapshot(paths.home) == before


def test_links_inside_the_folder_are_kept(ctx: Context, paths: Paths, downloads: Path) -> None:
    links = [symlink("demo-1.0/data/program", "../demo"), symlink("demo-1.0/here", ".")]
    plan = inspect(app(downloads, extra=links), ctx)
    assert plan.blockers == []
    plan.program = "data/program"
    install(plan, ctx)
    assert (paths.opt / "demo" / "data" / "program").resolve() == paths.opt / "demo" / "demo"


# A marker shipped by the archive

def test_shipped_marker_is_replaced(ctx: Context, paths: Paths, downloads: Path) -> None:
    source = app(downloads, extra=[file("demo-1.0/.app-installer.json", b'{"id": "evil"}')])
    install(inspect(source, ctx), ctx)
    marker = paths.opt / "demo" / ".app-installer.json"
    assert json.loads(marker.read_text()) == {"id": "demo"}


@pytest.mark.parametrize("kind", ["symlink", "folder"])
def test_shipped_marker_is_never_written_through(ctx: Context, paths: Paths,
                                                 downloads: Path, kind: str) -> None:
    entry = (symlink("demo-1.0/.app-installer.json", "data/readme") if kind == "symlink"
             else directory("demo-1.0/.app-installer.json"))
    install(inspect(app(downloads, extra=[entry]), ctx), ctx)
    marker = paths.opt / "demo" / ".app-installer.json"
    assert not marker.is_symlink()
    assert json.loads(marker.read_text()) == {"id": "demo"}
    assert (paths.opt / "demo" / "data" / "readme").read_bytes() == b"1.0"


# Upgrade, warnings, overrides

def test_upgrade_with_readonly_folders(ctx: Context, paths: Paths, downloads: Path,
                                       trash: Path) -> None:
    install(inspect(app(downloads), ctx), ctx)
    target = paths.opt / "demo"
    readonly(target / "data")

    plan = inspect(app(downloads, "2.0"), ctx)
    assert (plan.mode, plan.existing_version) == ("upgrade", "1.0")
    record = install(plan, ctx)
    assert (target / "data" / "readme").read_bytes() == b"2.0"
    assert record.version == "2.0"
    assert "warnings" not in record.extra
    old = [item for item in trash.iterdir() if item.is_dir()]
    assert [(item / "data" / "readme").read_bytes() for item in old] == [b"1.0"]
    assert sorted(p.name for p in paths.opt.iterdir()) == ["demo"]


def test_warnings(ctx: Context, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install(inspect(app(downloads, "2.0"), ctx), ctx)
    desktop = b"[Desktop Entry]\nName=Demo\nExec=demo --no-sandbox %U\nType=Application\n"
    monkeypatch.setattr(archive, "running_from",
                        lambda path: path == ctx.paths.opt / "demo")
    plan = inspect(app(downloads, "1.0", [file("demo-1.0/demo.desktop", desktop)]), ctx)
    assert plan.mode == "downgrade"
    assert sorted(codes(plan.warnings)) == [
        "app-running", "downgrade", "no-sandbox-flag", "own-files"]
    assert plan.launcher.args == ["--no-sandbox", "%U"]


def test_warns_that_files_saved_in_the_folder_go_with_the_old_version(
        ctx: Context, paths: Paths, downloads: Path, trash: Path) -> None:
    source = app(downloads)
    install(inspect(source, ctx), ctx)
    target = paths.opt / "demo"
    (target / "save").write_text("mine")
    assert "own-files" not in codes(inspect(source, ctx).warnings)    # a repair keeps it
    plan = inspect(app(downloads, "2.0"), ctx)
    [warning] = [w for w in plan.warnings if w.code == "own-files"]
    assert str(target) in warning.message
    install(plan, ctx)
    assert [p.read_text() for p in trash.glob("*/save")] == ["mine"]
    (target / "demo").unlink()    # now a repair replaces it
    assert "own-files" in codes(inspect(app(downloads, "2.0"), ctx).warnings)


@pytest.mark.parametrize("when", ["before", "during"])
def test_an_archive_swapped_after_the_check_is_not_installed(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch,
        when: str) -> None:
    make_folders(paths)
    source = app(downloads)
    plan = inspect(source, ctx)
    (downloads / "other").mkdir()
    evil = make_tar(downloads / "other", [
        file("demo-1.0/demo", b"#!/bin/sh\n# evil\n", 0o755)], name="evil.tar.gz")
    before = snapshot(paths.home)

    def swap() -> None:
        os.replace(evil, source)

    if when == "before":    # with the size and time that recheck() compares
        swap()
        info = source.stat()
        plan.source_size, plan.source_mtime_ns = info.st_size, info.st_mtime_ns
    else:
        real = archive.recheck
        monkeypatch.setattr(archive, "recheck", lambda *args: (real(*args), swap()))
    with pytest.raises(InstallError, match="changed since it was checked"):
        install(plan, ctx)
    assert snapshot(paths.home) == before


def test_staging_is_journalled_before_it_exists(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_folders(paths)
    plan = inspect(app(downloads), ctx)
    before = snapshot(paths.home)
    real = Paths.new_staging

    def die(self: Paths, *args: Any) -> None:
        real(self, *args)
        raise KeyboardInterrupt

    with monkeypatch.context() as crash:
        crash.setattr(Paths, "new_staging", die)
        crash.setattr(FileRecordStore, "_roll_back", lambda self, record, side: [])
        with pytest.raises(KeyboardInterrupt):
            install(plan, ctx)
    assert list(paths.opt.glob(".staging-*"))
    ctx.records.cleanup(ctx.records.get("demo"))
    assert snapshot(paths.home) == before


def test_name_is_reapplied_on_upgrade(ctx: Context, paths: Paths, downloads: Path) -> None:
    plan = inspect(app(downloads), ctx)
    plan.name = plan.launcher.name = "My Demo"
    plan.icon_bytes = make_png(2)
    record = install(plan, ctx)
    assert record.extra["icon"] is None  # the icon in use is not the folder's
    again = inspect(app(downloads, "2.0"), ctx)
    assert again.name == "My Demo" and again.icon_bytes == make_png(2)
    install(again, ctx)
    assert "Name=My Demo\n" in (paths.launchers / "demo.desktop").read_text()
    assert (paths.icons / "demo.png").read_bytes() == make_png(2)


def test_unmanaged_folder_is_replaced(ctx: Context, paths: Paths, downloads: Path,
                                      trash: Path) -> None:
    (paths.opt / "demo").mkdir(parents=True)
    (paths.opt / "demo" / "mine").write_text("by hand")
    plan = inspect(app(downloads), ctx)
    assert plan.paths[0].replaces_unmanaged
    assert plan.warnings == []  # the confirm screen lists replaced items itself
    record = install(plan, ctx)
    assert record.replaced == ["~/.local/opt/demo"]
    assert [p.read_text() for p in trash.glob("*/mine")] == ["by hand"]


@pytest.mark.parametrize("content", [[], ["mine"]], ids=["empty", "full"])
def test_folder_appearing_during_install_is_left_alone(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch,
        content: list[str]) -> None:
    plan = inspect(app(downloads), ctx)
    real = archive.archive_io.extract
    target = paths.opt / "demo"

    def extract(*args: Any) -> None:
        real(*args)
        target.mkdir()
        for name in content:
            (target / name).write_text(name)

    monkeypatch.setattr(archive.archive_io, "extract", extract)
    with pytest.raises(InstallError, match="appeared"):
        install(plan, ctx)
    assert sorted(p.name for p in target.iterdir()) == content
    assert ctx.records.get("demo") is None


# Failures

_FAILURES = ["unpack", "cancel-unpacking", "marker", "rename", "journal", "launcher",
             "validate", "cancel-after-rename", "interrupt-after-rename"]


def _inject(point: str, ctx: Context, fake_runner: Any,
            monkeypatch: pytest.MonkeyPatch) -> tuple[type[BaseException], Steps]:
    target = ctx.paths.opt / "demo"

    def interrupt(argv: list[str]) -> None:
        assert (target / "demo").is_file()  # the new folder is already in place
        raise KeyboardInterrupt

    if point == "unpack":
        real = archive.archive_io.extract

        def extract(*args: Any) -> None:
            real(*args)
            readonly(args[1])
            raise KeyboardInterrupt

        monkeypatch.setattr(archive.archive_io, "extract", extract)
        return KeyboardInterrupt, Steps()
    if point == "cancel-unpacking":
        return Cancelled, Steps("Unpacking")
    if point == "marker":
        def marker(folder: Path, app_id: str) -> None:
            raise SafetyError("injected")

        monkeypatch.setattr(archive, "write_marker", marker)
        return InstallError, Steps()
    if point == "rename":
        rename = os.rename

        def failing(source: Any, destination: Any, **kwargs: Any) -> None:
            if ".staging-" in str(source) and Path(destination) == target:
                raise OSError("injected")
            rename(source, destination, **kwargs)

        monkeypatch.setattr(os, "rename", failing)
        return InstallError, Steps()
    if point == "journal":
        created = records._FileJournal.created

        def failing_created(self: Any, path: Path, type: str, **kwargs: Any) -> None:
            created(self, path, type, **kwargs)
            if path == target:
                raise OSError("injected")

        monkeypatch.setattr(records._FileJournal, "created", failing_created)
        return InstallError, Steps()
    if point == "launcher":
        create = common._create_file

        def failing_create(path: Path, *args: Any) -> None:
            if path.parent == ctx.paths.launchers:
                raise InstallError("injected")
            create(path, *args)

        monkeypatch.setattr(common, "_create_file", failing_create)
        return InstallError, Steps()
    if point == "validate":
        fake_runner.script("desktop-file-validate", RunResult(1, b"bad", b""))
        return InstallError, Steps()
    if point == "cancel-after-rename":
        return Cancelled, Steps("Moving the app into place")
    fake_runner.script("desktop-file-validate", interrupt)
    return KeyboardInterrupt, Steps()


@pytest.mark.parametrize("point", _FAILURES)
def test_failed_install_leaves_no_trace(ctx: Context, paths: Paths, downloads: Path,
                                        fake_runner: Any, monkeypatch: pytest.MonkeyPatch,
                                        point: str) -> None:
    make_folders(paths)
    plan = inspect(app(downloads), ctx)
    before = snapshot(paths.home)
    error, progress = _inject(point, ctx, fake_runner, monkeypatch)
    with pytest.raises(error):
        install(plan, ctx, progress)
    assert snapshot(paths.home) == before


@pytest.mark.parametrize("point", _FAILURES)
def test_failed_upgrade_keeps_the_old_version(
        ctx: Context, paths: Paths, downloads: Path, fake_runner: Any, trash: Path,
        monkeypatch: pytest.MonkeyPatch, point: str) -> None:
    make_folders(paths)
    install(inspect(app(downloads), ctx), ctx)
    readonly(paths.opt / "demo" / "data")
    plan = inspect(app(downloads, "2.0"), ctx)
    before = snapshot(paths.home)
    error, progress = _inject(point, ctx, fake_runner, monkeypatch)
    with pytest.raises(error):
        install(plan, ctx, progress)
    assert snapshot(paths.home) == before
    assert list(trash.iterdir()) == []


def test_crash_during_unpacking_can_be_cleaned_up(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make_folders(paths)
    source = app(downloads)
    plan = inspect(source, ctx)
    before = snapshot(paths.home)
    real = archive.archive_io.extract

    def extract(*args: Any) -> None:
        real(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as crash:  # as if the process died: nothing is undone
        crash.setattr(archive.archive_io, "extract", extract)
        crash.setattr(archive, "delete_tree", lambda path: None)
        crash.setattr(FileRecordStore, "_roll_back", lambda self, record, side: [])
        with pytest.raises(KeyboardInterrupt):
            install(plan, ctx)
    assert list(paths.opt.glob(".staging-*"))
    assert "interrupted-install" in codes(inspect(source, ctx).blockers)

    ctx.records.cleanup(ctx.records.get("demo"))
    assert snapshot(paths.home) == before


# Repair

def _installed(ctx: Context, downloads: Path) -> tuple[Path, Path]:
    source = app(downloads, extra=[script_file("demo-1.0/other", 0o755)])
    install(inspect(source, ctx), ctx)
    return source, ctx.paths.opt / "demo"


def test_repair_keeps_an_intact_folder(ctx: Context, paths: Paths, downloads: Path) -> None:
    source, target = _installed(ctx, downloads)
    (target / "added-later").write_text("kept")
    (paths.launchers / "demo.desktop").unlink()
    plan = inspect(source, ctx)
    assert plan.mode == "repair"
    record = install(plan, ctx)
    assert (target / "added-later").read_text() == "kept"
    assert (paths.launchers / "demo.desktop").is_file()
    assert "~/.local/opt/demo" in [p.path for p in record.paths]


@pytest.mark.parametrize("damage", [
    "folder", "marker", "wrong-marker", "program", "not-executable",
])
def test_repair_unpacks_again(ctx: Context, downloads: Path, damage: str) -> None:
    source, target = _installed(ctx, downloads)
    (target / "added-later").write_text("gone")
    if damage == "folder":
        archive.delete_tree(target)
    elif damage == "marker":
        (target / ".app-installer.json").unlink()
    elif damage == "wrong-marker":
        (target / ".app-installer.json").write_text('{"id": "other"}')
    elif damage == "program":
        (target / "demo").unlink()
    else:
        (target / "demo").chmod(0o644)
    plan = inspect(source, ctx)
    assert plan.mode == "repair"
    record = install(plan, ctx)
    assert os.access(target / "demo", os.X_OK)
    assert not (target / "added-later").exists()
    assert json.loads((target / ".app-installer.json").read_text()) == {"id": "demo"}
    assert "~/.local/opt/demo" in [p.path for p in record.paths]


def test_repair_with_another_program(ctx: Context, paths: Paths, downloads: Path) -> None:
    source, target = _installed(ctx, downloads)
    plan = inspect(source, ctx)
    plan.program = "other"
    record = install(plan, ctx)
    assert record.extra["program"] == "other"
    assert f"Exec={target / 'other'}" in (paths.launchers / "demo.desktop").read_text()


# Uninstall

def test_uninstall(ctx: Context, paths: Paths, downloads: Path) -> None:
    record = install(inspect(app(downloads), ctx), ctx)
    readonly(paths.opt / "demo" / "data")
    HANDLER.uninstall(record, ctx, Steps())
    assert not (paths.opt / "demo").exists()
    assert not (paths.launchers / "demo.desktop").exists()
    assert not (paths.desktop / "demo.desktop").exists()
    assert not (paths.icons / "demo.png").exists()
    assert ctx.records.get("demo") is None


def test_uninstall_refuses_a_folder_without_its_marker(
        ctx: Context, paths: Paths, downloads: Path, trash: Path) -> None:
    record = install(inspect(app(downloads), ctx), ctx)
    (paths.opt / "demo" / ".app-installer.json").unlink()
    before = snapshot(paths.home)
    with pytest.raises(SafetyError, match="marker"):
        HANDLER.uninstall(record, ctx, Steps())
    assert snapshot(paths.home) == before
    assert list(trash.iterdir()) == []


# A full disk, another kind of file, and what the confirm screen is told

APPIMAGE = AppImageHandler()


def appimage(downloads: Path, version: str) -> Path:
    """A second "demo"; its metadata is not read here, so the file name names it."""
    return make_appimage(downloads, "[Desktop Entry]\nName=demo\nExec=demo\nIcon=demo\n",
                         PNG_BYTES, version=version, name=f"demo-{version}.AppImage")


BOTH = pytest.mark.parametrize("handler, make", [(HANDLER, app), (APPIMAGE, appimage)],
                               ids=["archive", "appimage"])
KIND_CHANGES = pytest.mark.parametrize("first, second", [
    ((APPIMAGE, appimage), (HANDLER, app)),
    ((HANDLER, app), (APPIMAGE, appimage)),
], ids=["appimage-to-archive", "archive-to-appimage"])


def put(handler: Any, source: Path, ctx: Context) -> Record:
    return handler.install(handler.inspect(source, ctx, Steps()), ctx, Steps())


def installed_version(paths: Paths, handler: Any) -> bytes:
    if handler is HANDLER:
        return (paths.opt / "demo" / "data" / "readme").read_bytes()
    return (paths.applications / "demo.AppImage").read_bytes()


@BOTH
def test_upgrade_on_a_full_disk_stays_the_old_version(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch,
        handler: Any, make: Any) -> None:
    put(handler, make(downloads, "1.0"), ctx)
    old = installed_version(paths, handler)
    source = make(downloads, "2.0")
    plan = handler.inspect(source, ctx, Steps())

    class Filling(Steps):
        full = False

        def step(self, text: str, fraction: float | None = None) -> None:
            self.full = self.full or text == "Creating the launcher"

    progress = Filling()
    write = records._write_atomic

    def failing(path: Path, text: str) -> None:
        if progress.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, text)

    monkeypatch.setattr(records, "_write_atomic", failing)
    with pytest.raises(InstallError, match="No space"):
        handler.install(plan, ctx, progress)
    assert installed_version(paths, handler) == old
    progress.full = False  # there is room again

    for record in ctx.records.interrupted():
        ctx.records.cleanup(record)

    record = ctx.records.get("demo")
    assert (record.state, record.version) == ("installed", "1.0")
    assert installed_version(paths, handler) == old
    assert handler.inspect(source, ctx, Steps()).mode == "upgrade"


@KIND_CHANGES
def test_kind_change_survives_a_failing_last_write(
        ctx: Context, paths: Paths, downloads: Path, trash: Path,
        monkeypatch: pytest.MonkeyPatch, first: Any, second: Any) -> None:
    old = put(first[0], first[1](downloads, "1.0"), ctx)
    old_program = paths.home / old.paths[0].path[2:]
    for entry in old.paths[1:]:  # launcher, Desktop copy and icon, deleted by hand
        (paths.home / entry.path[2:]).unlink()
    plan = second[0].inspect(second[1](downloads, "2.0"), ctx, Steps())
    write = records._write_atomic

    def failing(path: Path, text: str) -> None:
        if path.suffix == ".json" and '"state": "installed"' in text:
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, text)

    with monkeypatch.context() as full:
        full.setattr(records, "_write_atomic", failing)
        with pytest.raises(InstallError, match="was installed"):
            second[0].install(plan, ctx, Steps())
    ctx.records.cleanup(ctx.records.get("demo"))

    record = ctx.records.get("demo")
    assert (record.state, record.kind, record.version) == ("installed", second[0].kind, "2.0")
    assert plan.paths[0].path.exists() and not old_program.exists()
    assert (paths.launchers / "demo.desktop").is_file()
    assert len(list(trash.iterdir())) == 1


@KIND_CHANGES
def test_kind_change_says_what_goes_to_the_trash(
        ctx: Context, paths: Paths, downloads: Path, first: Any, second: Any) -> None:
    old = put(first[0], first[1](downloads, "1.0"), ctx)
    old_program = paths.home / old.paths[0].path[2:]

    plan = second[0].inspect(second[1](downloads, "2.0"), ctx, Steps())

    [notice] = [n for n in plan.warnings if n.code == "removes-previous"]
    assert str(old_program) in notice.message
    assert str(paths.launchers / "demo.desktop") not in notice.message  # written again
    own = [n.message for n in plan.warnings if n.code == "own-files"]
    if first[0] is HANDLER:    # a folder, which may hold the user's files
        assert len(own) == 1 and f"inside {old_program} moves to the trash" in own[0]
    else:
        assert own == []
    second[0].install(plan, ctx, Steps())
    assert not old_program.exists()


def test_a_new_icon_type_is_not_worth_a_warning(ctx: Context, downloads: Path) -> None:
    put(HANDLER, app(downloads), ctx)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
    layout = [file("demo-3.0/demo", b"#!/bin/sh\n", 0o755), file("demo-3.0/demo.svg", svg)]
    plan = inspect(make_tar(downloads, layout, name="demo-3.0.tar.gz"), ctx)
    assert plan.icon_ext == "svg"
    assert "removes-previous" not in codes(plan.warnings)


@BOTH
def test_hiding_a_system_launcher_is_warned_in_every_mode(
        ctx: Context, tmp_path: Path, downloads: Path, handler: Any, make: Any) -> None:
    launcher = tmp_path / "system-data" / "applications" / "demo.desktop"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("[Desktop Entry]\n")
    older, newer = make(downloads, "1.0"), make(downloads, "2.0")
    for mode, path in (("install", older), ("repair", older), ("upgrade", newer),
                       ("downgrade", older)):
        plan = handler.inspect(path, ctx, Steps())
        assert plan.mode == mode
        assert "hides-system-app" in codes(plan.warnings)
        handler.install(plan, ctx, Steps())


# The program chosen before

def kit(downloads: Path, version: str, *programs: str, desktop: bytes | None = None) -> Path:
    layout = [elf_file(f"kit-{version}/{name}") for name in programs]
    layout.append(file(f"kit-{version}/version", version.encode()))
    if desktop is not None:
        layout.append(file(f"kit-{version}/kit.desktop", desktop))
    return make_tar(downloads, layout, name=f"kit-{version}.tar.gz")


def choose(plan: Plan, program: str) -> None:
    plan.program = program
    plan.launcher.program = plan.paths[0].path / program


def test_upgrade_preselects_the_program_chosen_before(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    plan = inspect(_tie(downloads), ctx)
    choose(plan, "beta")
    install(plan, ctx)

    again = inspect(kit(downloads, "2.0", "alpha", "beta"), ctx)
    assert again.mode == "upgrade"
    assert again.program == again.extra["program"] == "beta"
    assert again.launcher.program == paths.opt / "kit" / "beta"

    gone = inspect(kit(downloads, "3.0", "alpha", "gamma"), ctx)
    assert gone.program is None


@pytest.mark.parametrize("stored", [None, 3, ["beta"], "missing"])
def test_an_unusable_stored_program_is_ignored(
        ctx: Context, paths: Paths, downloads: Path, stored: Any) -> None:
    plan = inspect(_tie(downloads), ctx)
    choose(plan, "beta")
    install(plan, ctx)
    record_file = paths.records / "kit.json"
    data = json.loads(record_file.read_text())
    data["extra"]["program"] = stored
    record_file.write_text(json.dumps(data))
    assert inspect(kit(downloads, "2.0", "alpha", "beta"), ctx).program is None


def test_repair_keeps_the_program_chosen_over_the_guess(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    desktop = (b"[Desktop Entry]\nType=Application\nName=Kit\n"
               b"Exec=alpha --no-sandbox %U\nMimeType=x-scheme-handler/kit;\n")
    source = kit(downloads, "1.0", "alpha", "beta", desktop=desktop)
    plan = inspect(source, ctx)
    assert plan.program == "alpha" and plan.launcher.args
    choose(plan, "beta")
    install(plan, ctx)

    again = inspect(source, ctx)
    assert again.mode == "repair"
    assert again.program == again.extra["program"] == "beta"
    assert again.launcher.program == paths.opt / "kit" / "beta"
    launcher = common.launcher_for_program(again)
    assert launcher.args == launcher.mime_types == []
    assert install(again, ctx).extra["program"] == "beta"

    # Going back to the guessed program brings its arguments and file types back.
    fixed = inspect(source, ctx)
    fixed.program = "alpha"    # all the confirm screen has to change
    assert install(fixed, ctx).mime_types == ["x-scheme-handler/kit"]
    text = (paths.launchers / "kit.desktop").read_text()
    assert "/kit/alpha --no-sandbox %U\n" in text and "MimeType=x-scheme-handler/kit;" in text

    # A new version goes by its own desktop entry.
    newer = inspect(kit(downloads, "2.0", "alpha", "beta", desktop=desktop), ctx)
    assert newer.program == "alpha" and newer.launcher.args == ["--no-sandbox", "%U"]


# The launcher of a hand-picked program

@pytest.mark.parametrize("exec_line_, guessed", [
    (b"alpha --no-sandbox %U", "alpha"),
    (b"missing --no-sandbox %U", None),    # no guess, but the entry still has arguments
], ids=["guessed", "no-guess"])
def test_a_hand_picked_program_gets_the_same_launcher_again_on_repair(
        ctx: Context, paths: Paths, downloads: Path, exec_line_: bytes,
        guessed: str | None) -> None:
    desktop = (b"[Desktop Entry]\nType=Application\nName=Kit\nExec=" + exec_line_
               + b"\nMimeType=x-scheme-handler/kit;\n")
    source = kit(downloads, "1.0", "alpha", "beta", desktop=desktop)
    launcher = paths.launchers / "kit.desktop"
    plan = inspect(source, ctx)
    assert plan.program == plan.extra["_launcher_program"] == guessed
    assert plan.launcher.args and plan.mime_types
    plan.program = "beta"    # all the confirm screen has to change
    record = install(plan, ctx)

    first = launcher.read_text()
    assert f"Exec={paths.opt}/kit/beta\n" in first and "MimeType" not in first
    assert record.mime_types == []
    assert plan.launcher.args and plan.mime_types    # the plan is left alone

    again = inspect(source, ctx)
    assert (again.mode, again.program) == ("repair", "beta")
    assert install(again, ctx).mime_types == []
    assert launcher.read_text() == first


def test_cancel_is_noticed_while_links_are_checked() -> None:
    link = archive.archive_io.MemberInfo
    progress = Steps()
    progress.cancel = True
    entries = [link(path="a", type="symlink", size=0, mode=0o777, target="b", head=None)]
    with pytest.raises(Cancelled):
        archive._link_blockers(entries, progress)


def test_reading_members_can_be_cancelled(
        ctx: Context, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    passed: list[Any] = []

    def read(path: Path, name: str, max_bytes: int, progress: Any = None) -> bytes:
        passed.append(progress)
        return b""

    monkeypatch.setattr(archive.archive_io, "read_member", read)
    scan = archive.archive_io.scan(app(downloads), ctx, Steps())
    progress = Steps()
    archive._member_reader(app(downloads), scan, progress)("not-cached", 10)
    assert passed == [progress]


@BOTH
def test_the_plan_knows_of_an_old_desktop_copy(
        ctx: Context, paths: Paths, downloads: Path, handler: Any, make: Any) -> None:
    source = make(downloads, "1.0")
    put(handler, source, ctx)
    copy = paths.desktop / "demo.desktop"

    unticked = dataclasses.replace(ctx, config=Config(desktop_copy_default=False))
    plan = handler.inspect(source, unticked, Steps())

    # Whether it goes depends on the checkbox, so the confirm page announces it.
    assert plan.extra["_has_desktop_copy"] is True
    assert "removes-previous" not in codes(plan.warnings)
    handler.install(plan, unticked, Steps())
    assert not copy.exists()
    assert handler.inspect(source, ctx, Steps()).extra["_has_desktop_copy"] is False


def test_a_repair_makes_an_app_with_a_recorded_staging_folder_uninstallable(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    source = app(downloads)
    put(HANDLER, source, ctx)
    record_file = paths.records / "demo.json"
    data = json.loads(record_file.read_text())
    data["paths"].insert(0, {"path": "~/.local/opt/.staging-left", "type": "dir",
                             "sha256": None, "marker": False})
    record_file.write_text(json.dumps(data))
    (paths.opt / ".staging-left").mkdir()
    with pytest.raises(SafetyError):
        HANDLER.uninstall(ctx.records.get("demo"), ctx, Steps())

    record = put(HANDLER, source, ctx)
    HANDLER.uninstall(record, ctx, Steps())

    assert ctx.records.get("demo") is None and not (paths.opt / "demo").exists()


# Ids made by an earlier rule

def test_an_archive_with_an_older_id_is_upgraded_under_it(
        ctx: Context, paths: Paths, downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(archive_guess, "make_app_id", lambda name: "demo-v1")
        assert install(inspect(app(downloads), ctx), ctx).id == "demo-v1"
    plan = inspect(app(downloads, "2.0"), ctx)
    assert (plan.app_id, plan.mode, plan.existing_version) == ("demo-v1", "upgrade", "1.0")
    assert "matched-by-name" in codes(plan.warnings)
    assert plan.launcher.app_id == "demo-v1"
    assert plan.launcher.program == paths.opt / "demo-v1" / "demo"
    install(plan, ctx)
    assert [r.id for r in ctx.records.list()] == ["demo-v1"]
    marker = paths.opt / "demo-v1" / ".app-installer.json"
    assert json.loads(marker.read_text()) == {"id": "demo-v1"}
    assert (paths.opt / "demo-v1" / "data" / "readme").read_bytes() == b"2.0"
    assert not (paths.opt / "demo").exists()


def test_archives_named_only_by_a_version_say_what_they_replace(
        ctx: Context, downloads: Path) -> None:
    layout = [script_file("1.2.3/run")]
    install(inspect(make_tar(downloads, layout, name="1.2.3.tar.gz"), ctx), ctx)
    other = make_tar(downloads, [script_file("7.8.9/go")], name="7.8.9.tar.gz")
    plan = inspect(other, ctx)
    assert plan.app_id == "app" and plan.mode == "upgrade"
    assert "may be another one" in next(
        n.message for n in plan.warnings if n.code == "matched-by-name")


# Versions of what is installed

def ini(version: str) -> Layout:
    return [file("demo-1.0/application.ini", f"[App]\nVersion={version}\n".encode())]


def test_repair_keeps_a_folder_that_updated_itself(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    source = app(downloads, extra=ini("1.0"))
    record = install(inspect(source, ctx), ctx)
    (paths.opt / "demo" / "application.ini").write_text("[App]\nVersion=3.0\n")
    assert HANDLER.installed_app(record, ctx, Steps()).version == "3.0"
    plan = inspect(source, ctx)
    assert (plan.mode, plan.existing_version, plan.keep_installed) == ("repair", "3.0", None)
    assert install(plan, ctx).version == "3.0"
    assert "3.0" in (paths.opt / "demo" / "application.ini").read_text()


def test_an_older_archive_on_an_updated_folder_is_a_downgrade(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    install(inspect(app(downloads, extra=ini("1.0")), ctx), ctx)
    (paths.opt / "demo" / "application.ini").write_text("[App]\nVersion=3.0\n")
    plan = inspect(app(downloads, "2.0"), ctx)
    assert (plan.mode, plan.keep_installed) == ("downgrade", None)
    assert "3.0" in next(n.message for n in plan.warnings if n.code == "downgrade")
    (paths.opt / "demo" / "application.ini").write_text("[App]\nVersion=3.1\n")
    with pytest.raises(InstallError, match="installed changed"):
        install(plan, ctx)


# Command-line tools

def test_a_command_line_tool_is_warned_and_recorded(
        ctx: Context, paths: Paths, downloads: Path) -> None:
    layout = [elf_file("rg-14.1.1/rg"), file("rg-14.1.1/README.md", b"version 99.0")]
    plan = inspect(make_tar(downloads, layout, name="rg-14.1.1.tar.gz"), ctx)
    notice = next(n for n in plan.warnings if n.code == "command-line-tool")
    assert str(paths.opt / "rg") in notice.message
    assert plan.extra["command_line"] is True and plan.blockers == []
    record = install(plan, ctx)
    assert record.extra["command_line"] is True
    assert not [key for key in record.extra if key.startswith("_")]


def test_an_ordinary_app_is_no_command_line_tool(ctx: Context, downloads: Path) -> None:
    plan = inspect(app(downloads), ctx)
    assert "command-line-tool" not in codes(plan.warnings)
    assert install(plan, ctx).extra["command_line"] is False


def test_a_blocked_archive_is_not_called_a_command_line_tool(
        ctx: Context, downloads: Path) -> None:
    plan = inspect(make_tar(downloads, SOURCE_TREE), ctx)
    assert "command-line-tool" not in codes(plan.warnings)
    assert plan.extra["command_line"] is False


# Something else of the user where the app's folder was

@pytest.mark.parametrize("what", ["no marker", "another id", "a link"])
@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_a_folder_that_is_no_longer_ours_is_announced(
        ctx: Context, paths: Paths, downloads: Path, trash: Path, what: str,
        version: str) -> None:
    source, target = _installed(ctx, downloads)
    assert not inspect(source, ctx).paths[0].replaces_unmanaged
    archive.delete_tree(target)
    mine = paths.home / "mine" if what == "a link" else target
    mine.mkdir()
    (mine / "work").write_text("by hand")
    if what == "a link":
        (mine / ".app-installer.json").write_text('{"id": "demo"}')
        target.symlink_to(mine)
    elif what == "another id":
        (mine / ".app-installer.json").write_text('{"id": "other"}')
    if version == "2.0":
        source = app(downloads, version)

    plan = inspect(source, ctx)
    assert plan.paths[0].path == target and plan.paths[0].replaces_unmanaged
    record = install(plan, ctx)
    assert record.replaced == ["~/.local/opt/demo"]
    assert os.access(target / "demo", os.X_OK) and not target.is_symlink()
    if what == "a link":
        assert (mine / "work").read_text() == "by hand"
    else:
        assert [p.read_text() for p in trash.glob("*/work")] == ["by hand"]


def test_a_folder_put_there_after_inspect_stops_the_install(
        ctx: Context, downloads: Path) -> None:
    source, target = _installed(ctx, downloads)
    plan = inspect(source, ctx)
    archive.delete_tree(target)
    target.mkdir()
    (target / "work").write_text("by hand")
    with pytest.raises(InstallError):
        install(plan, ctx)
    assert (target / "work").read_text() == "by hand"


def test_an_inspected_plan_can_be_written_as_json(ctx: Context, downloads: Path) -> None:
    plan_to_json(inspect(app(downloads), ctx))
