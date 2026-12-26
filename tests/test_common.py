"""The shared install steps, against the real FileRecordStore."""

from __future__ import annotations

import base64
import dataclasses
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app_installer import records
from app_installer.handlers.base import Cancelled, Context, InstallError
from app_installer.handlers.common import (
    MAX_VENDOR_BYTES, Aside, InstalledApp, apply_overrides, collect_overrides, find_installed,
    find_version, install_launcher_and_icon, installed_app, is_unmanaged, launch_command,
    make_app_id, match_installed, plan_shared_paths, recheck, resolve_mode, running_from,
    set_aside, vendor_version,
    uninstall_recorded, system_app_notice, launcher_for_program,
)
from app_installer.model import DesktopEntry, Notice, Plan, PlannedPath, Record, RecordedPath
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
from app_installer.safety import ChangedFile, SafetyError, TrashFailed, sha256_file
from app_installer.system import CommandMissing, RunError, RunResult
from builders import PNG_BYTES, SVG_BYTES, make_png

OTHER_PNG = make_png(2)


class Steps:
    """A Progress that can be told to cancel."""

    def __init__(self) -> None:
        self.cancel = False

    def step(self, text: str, fraction: float | None = None) -> None:
        pass

    def cancelled(self) -> bool:
        return self.cancel


@pytest.fixture
def record_store(paths: Paths) -> FileRecordStore:
    return FileRecordStore(paths)


@pytest.fixture
def trash(tmp_path: Path, fake_runner: Any) -> Path:
    """A fake "gio trash" that moves the item into a folder."""
    folder = tmp_path / "trash"
    folder.mkdir()

    def move(argv: list[str]) -> None:
        source = Path(argv[-1])
        os.rename(source, folder / f"{len(list(folder.iterdir()))}-{source.name}")

    fake_runner.script("gio", move)
    return folder


def trashed(trash: Path) -> list[str]:
    """Original names of what is in the trash, without the aside suffix."""
    names = [item.name.split("-", 1)[1] for item in trash.iterdir()]
    return sorted(n.rsplit(".old-", 1)[0] for n in names)


def snapshot(home: Path) -> dict[str, tuple[int, Any]]:
    """Every file and link below home; folders stay after a rollback by design."""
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


def make_plan(ctx: Context, *, content: bytes = b"program v1", version: str | None = "1.0",
              icon: bytes | None = PNG_BYTES, ext: str | None = "png", name: str = "Demo",
              rename_to: str | None = None, new_icon: tuple[bytes, str] | None = None,
              desktop_copy: bool = True) -> Plan:
    """What a handler's inspect does, followed by the user's edits."""
    source = ctx.paths.home / "Downloads" / f"Demo-{version}.AppImage"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(content)
    info = source.stat()
    digest = sha256_file(source)
    program = ctx.paths.applications / "demo.AppImage"
    mode, existing = resolve_mode("demo", digest, version, ctx)
    plan = Plan(
        kind="appimage", app_id="demo", name=name, original_name=name, version=version,
        source=source, source_sha256=digest, source_size=info.st_size,
        source_mtime_ns=info.st_mtime_ns, mode=mode, existing_version=existing, paths=[],
        launcher=DesktopEntry("demo", name, program, ["%U"], None,
                              translations={"Name[de]": "Vorführung", "Comment[de]": "Hallo"},
                              comment="Hello"),
        icon_bytes=icon, icon_ext=ext if icon else None,
        mime_types=["x-scheme-handler/demo"], register_mime=True, desktop_copy=True,
        program=None, candidates=[], warnings=[], blockers=[], extra={},
    )
    plan.launcher.mime_types = list(plan.mime_types)
    apply_overrides(plan, ctx.records.get("demo"))
    plan.paths = [PlannedPath(program, "file", "program", is_unmanaged(program, ctx))]
    plan.paths += plan_shared_paths(plan, ctx)
    if rename_to is not None:
        plan.name = plan.launcher.name = rename_to
    if new_icon is not None:
        plan.icon_bytes, plan.icon_ext = new_icon
    plan.desktop_copy = desktop_copy
    return plan


def install(plan: Plan, ctx: Context, progress: Steps | None = None) -> Record:
    """What a handler's install does, in the same order."""
    progress = progress or Steps()
    recheck(plan, ctx)
    previous = ctx.records.get(plan.app_id)
    plan.extra["_user_overrides"] = collect_overrides(plan)
    asides: list[Aside] = []
    with ctx.records.begin(plan) as journal:
        program = plan.paths[0]
        if plan.mode != "repair":
            if os.path.lexists(program.path):
                set_aside(program.path, journal, asides, unmanaged=program.replaces_unmanaged)
            program.path.parent.mkdir(parents=True, exist_ok=True)
            program.path.write_bytes(plan.source.read_bytes())
            journal.created(program.path, "file")
        install_launcher_and_icon(plan, ctx, journal, previous=previous, asides=asides,
                                  progress=progress)
    return ctx.records.get(plan.app_id)


def launcher_path(ctx: Context) -> Path:
    return ctx.paths.launchers / "demo.desktop"


def desktop_path(ctx: Context) -> Path:
    return ctx.paths.desktop / "demo.desktop"


def put(path: Path, data: bytes = b"mine\n", mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def recorded(record: Record) -> list[str]:
    return [p.path for p in record.paths]


ALL_PATHS = [
    "~/Applications/demo.AppImage",
    "~/.local/share/icons/app-installer/demo.png",
    "~/.local/share/applications/demo.desktop",
    "~/Desktop/demo.desktop",
]


# App id and mode

@pytest.mark.parametrize("source, expected", [
    ("Obsidian", "obsidian"),
    ("blender-5.3.1-linux-x64", "blender"),
    ("ghidra_12.1.4_PUBLIC", "ghidra"),
    ("IntelliJ IDEA", "intellij-idea"),
    ("Tool-1.0-x86_64.AppImage", "tool"),
    ("1.2.3", "app"),
    ("../..", "app"),
    ("a" * 47 + " bcd", "a" * 47),
    ("node-v24.1.0-linux-x64", "node"),
    ("Godot_v4.5-stable_linux.x86_64", "godot"),
    ("ripgrep-14.1.1-x86_64-unknown-linux-musl", "ripgrep"),
    ("fd-v10.2.0-x86_64-unknown-linux-gnu", "fd"),
    ("App-1.2.0-a1b2c3d", "app"),
    ("Tool-v3-0a1b2c3d4e5f-linux64", "tool"),
    ("Tool-a1b2c3d", "tool-a1b2c3d"),           # no version before it: may be a name
    ("Tool-1.2-abc123", "tool-1-2-abc123"),     # too short for a commit
    ("Tool-1.2-deadbeef", "tool-1-2-deadbeef"),
    ("deadbeef-1.9.6", "deadbeef"),
    ("facade", "facade"),
    ("my-facade-2.0", "my-facade"),
    ("1password", "1password"),
    ("1password-8.10.0", "1password"),
    ("v24.1.0", "v24"),
    ("unknown", "unknown"),
    ("GNU", "gnu"),
    ("stable-2.0", "stable"),
    ("App-1.1", "app"),
    ("App-1.2-beta3", "app-beta"),
    ("App-beta-1.2", "app-beta"),
    ("App-beta3", "app-beta3"),                 # no version: 3 may be part of the name
    ("Zed-v0.200-preview2-linux-x64", "zed-preview"),
    ("Code-1.90-insiders", "code-insiders"),
    ("Thunderbird-linux64-140.0-nightly", "thunderbird-nightly"),
    ("2048-beta", "2048-beta"),
    ("1010-beta", "1010-beta"),
    ("1.0-beta", "1-beta"),
    ("alphabet-1.0", "alphabet"),
    ("photo-dev", "photo-dev"),
    ("tool-1.0-aarch64", "tool-1-0-aarch64"),   # not in the list, so nothing is dropped
])
def test_app_id(source: str, expected: str) -> None:
    assert make_app_id(source) == expected


@pytest.mark.parametrize("name", [
    "alpha", "beta", "rc", "pre", "preview", "dev", "nightly", "canary", "insider", "insiders",
    "snapshot", "eap"])
def test_a_channel_is_another_app(name: str) -> None:
    assert make_app_id(f"Tool-{name}") == make_app_id(f"Tool-2.1-{name}4") == f"tool-{name}"
    assert make_app_id(f"tool-{name}") != make_app_id("Tool-2.1")


def saved(ctx: Context, app_id: str, kind: str = "appimage", version: str | None = "1.0",
          state: str = "installed", paths: list[RecordedPath] | None = None,
          **more: Any) -> Record:
    record = Record(1, app_id, app_id.title(), kind, version, state, "now", {"sha256": "a"},
                    paths or [], [], {}, [], more)
    ctx.records._write_record(record)
    return record


def matched(ctx: Context, app_id: str) -> list[str]:
    return sorted(record.id for record in match_installed(app_id, ctx))


def test_an_older_id_is_found_and_kept(ctx: Context) -> None:
    saved(ctx, "node-v24")
    saved(ctx, "nodejs", kind="archive")
    assert matched(ctx, "node") == ["node-v24"]
    app_id, previous, blockers = find_installed("node", ctx)
    assert (app_id, previous.id, blockers) == ("node-v24", "node-v24", [])


def test_the_exact_id_wins(ctx: Context) -> None:
    saved(ctx, "node")
    saved(ctx, "node-v24")
    assert matched(ctx, "node") == ["node"]
    assert find_installed("node", ctx)[0] == "node"


def test_several_matches_block_and_are_named(ctx: Context) -> None:
    saved(ctx, "node-v22", version="22.1")
    saved(ctx, "node-v24", kind="archive", version="24.0")
    app_id, previous, (blocker,) = find_installed("node", ctx)
    assert (app_id, previous, blocker.code) == ("node", None, "several-installed")
    assert "Node-V22 22.1" in blocker.message and "Node-V24 24.0" in blocker.message
    assert "Uninstall the ones you do not need first." in blocker.message


def test_rpms_never_match(ctx: Context) -> None:
    saved(ctx, "node-v24", kind="rpm")
    assert matched(ctx, "node") == []
    assert find_installed("node", ctx) == ("node", None, [])
    saved(ctx, "node", kind="rpm")
    app_id, previous, (blocker,) = find_installed("node", ctx)
    assert (previous, blocker.code) == (None, "id-conflict")


@pytest.mark.parametrize("installed, new", [
    ("app", "app-beta"), ("app-beta", "app"), ("app-beta", "app-nightly"),
    ("nodejs", "node"), ("node-red", "node"), ("tool-a1b2c3d", "tool"),
    ("2048-beta", "1010-beta"), ("1password", "password"), ("deadbeef", "app"),
    ("v24", "app"),
])
def test_different_apps_never_match(ctx: Context, installed: str, new: str) -> None:
    saved(ctx, installed)
    assert matched(ctx, new) == []


def test_an_id_that_was_cut_short_matches_only_itself(ctx: Context) -> None:
    cut = make_app_id("a" * 44 + "-v24-something")
    assert cut == "a" * 44 + "-v24"[:4]
    saved(ctx, cut)
    assert matched(ctx, "a" * 44) == []
    assert matched(ctx, cut) == [cut]


def test_an_unreadable_record_blocks(ctx: Context) -> None:
    ctx.paths.records.mkdir(parents=True, exist_ok=True)
    (ctx.paths.records / "node.json").write_text("{")
    app_id, previous, [blocker] = find_installed("node", ctx)
    assert (app_id, previous, blocker.code) == ("node", None, "unreadable-record")


def test_an_interrupted_older_id_blocks(ctx: Context) -> None:
    saved(ctx, "node-v24", state="installing")
    app_id, _, blockers = find_installed("node", ctx)
    assert (app_id, [b.code for b in blockers]) == ("node-v24", ["interrupted-install"])


def test_modes(ctx: Context, trash: Path) -> None:
    assert resolve_mode("demo", "x", "1.0", ctx) == ("install", None)
    record = install(make_plan(ctx, version="1.5"), ctx)
    same = record.source["sha256"]
    assert resolve_mode("demo", same, "1.5", ctx) == ("repair", "1.5")
    assert resolve_mode("demo", "other", "1.10", ctx) == ("upgrade", "1.5")
    assert resolve_mode("demo", "other", "1.4.9", ctx) == ("downgrade", "1.5")


@pytest.mark.parametrize("old, new, expected", [
    ("1.9.14", "1.10.0", "upgrade"),
    ("1.10.0", "1.9.14", "downgrade"),
    ("v2.0", "1.9", "downgrade"),
    ("1.0", "1.0.0", "upgrade"),
    ("1.0-rc2", "1.0-rc1", "downgrade"),
    ("1.0-rc1", "1.0", "upgrade"),
    ("2.0", "continuous", "upgrade"),
    ("2.0", "1a2b3c4", "upgrade"),
    ("nightly", "1.0", "upgrade"),
    ("2.0", None, "upgrade"),
    (None, "1.0", "upgrade"),
    ("2.0", "1" * 5000, "upgrade"),
    ("1.2", "1.2-beta3", "downgrade"),
    ("1.2-beta3", "1.2", "upgrade"),
    ("1.1", "1.2-beta3", "upgrade"),
    ("1.2-beta3", "1.1", "downgrade"),
    ("1.2.0", "1.2-nightly", "downgrade"),
    ("1.2", "1.2-insiders", "downgrade"),
    ("1.2", "1.2-snapshot.4", "downgrade"),
    ("1.2", "1.2a", "upgrade"),
    ("1.2", "1.2-4", "upgrade"),
    ("1.2", "1.2-betamax", "upgrade"),
    ("1.2-beta1", "1.2-alpha1", "upgrade"),
])
def test_version_comparison(ctx: Context, old: str | None, new: str | None,
                            expected: str) -> None:
    record = Record(1, "demo", "Demo", "appimage", old, "installed", "now",
                    {"sha256": "a"}, [], [], {}, [], {})
    ctx.records._write_record(record)
    assert resolve_mode("demo", "b", new, ctx)[0] == expected


@pytest.mark.parametrize("name, version", [
    ("App-1.2-beta3", "1.2-beta3"),
    ("app_1.2.3-rc.1_amd64", "1.2.3-rc.1"),
    ("App-1.2-nightly", "1.2-nightly"),
    ("App-1.2-betamax", "1.2"),
    ("node-v24.1.0-linux", "24.1.0"),
    ("weka-3-8-7", "3.8.7"),
    ("weka-3-8-7-beta2", "3.8.7-beta2"),
    ("weka-3-8", None),
    ("app-7", None),
    ("app-3-8-64", None),
    ("mp3-2-4-6x", None),
    ("app", None),
])
def test_version_in_a_name(name: str, version: str | None) -> None:
    assert find_version(name, r"(?<![0-9.])") == version


INI = b"[App]\nVendor=Mozilla\nVersion=140.1\n"


@pytest.mark.parametrize("name, data, version", [
    ("application.ini", INI, "140.1"),
    ("application.ini", b"\xef\xbb\xbf" + INI, "140.1"),
    ("application.ini", b"[App]\nVersion=%(x)s\n", None),
    ("application.ini", b"Version=1.0\n", None),
    ("application.ini", b"\xff\xfe", None),
    ("package.json", b'{"version": "1.90.2"}', "1.90.2"),
    ("package.json", b'{"version": 3}', None),
    ("package.json", b'{"version": "none"}', None),
    ("package.json", b'["version"]', None),
    ("package.json", b"[" * 100_000, None),
    ("package.json", None, None),
])
def test_vendor_version(name: str, data: bytes | None, version: str | None) -> None:
    assert vendor_version(lambda asked: data, [name]) == version


# What is on disk

def folder_app(ctx: Context, files: dict[str, bytes], version: str | None = "1.0") -> Record:
    target = ctx.paths.opt / "demo"
    for name, data in {".app-installer.json": b'{"id": "demo"}', **files}.items():
        put(target / name, data)
    return saved(ctx, "demo", kind="archive", version=version, program="lib/demo",
                 paths=[RecordedPath("~/.local/opt/demo", "dir", None, True)])


@pytest.mark.parametrize("files, version", [
    ({"application.ini": INI}, "140.1"),
    ({"resources/app/package.json": b'{"version": "2.5"}'}, "2.5"),
    ({"product-info.json": b'{"version": "2.6"}', "application.ini": INI}, "2.6"),
    ({"lib/demo": b"", "lib/resources/app/package.json": b'{"version": "2.7"}'}, "2.7"),
    ({"application.ini": b"[App]\nVersion=0.4\n"}, "1.0"),      # some internal version
    ({"README": b"version 9.0"}, "1.0"),
    ({"application.ini": INI + b"#" * MAX_VENDOR_BYTES}, "1.0"),
    ({"application.ini": INI, ".app-installer.json": b'{"id": "other"}'}, "1.0"),
])
def test_version_of_an_installed_folder(ctx: Context, files: dict[str, bytes],
                                        version: str) -> None:
    record = folder_app(ctx, files)
    assert installed_app(record, ctx, Steps()) == InstalledApp(version)
    assert installed_app(record, ctx, Steps(), quick=True) == InstalledApp(version)


def test_vendor_files_outside_the_folder_are_not_read(ctx: Context) -> None:
    record = folder_app(ctx, {})
    put(ctx.paths.home / "outside.ini", INI)
    (ctx.paths.opt / "demo" / "application.ini").symlink_to(ctx.paths.home / "outside.ini")
    assert installed_app(record, ctx, Steps()).version == "1.0"
    (ctx.paths.opt / "demo" / "application.ini").unlink()
    os.mkfifo(ctx.paths.opt / "demo" / "application.ini")
    assert installed_app(record, ctx, Steps()).version == "1.0"


# Starting an installed app

def edit(ctx: Context, exec_line: str, more: str = "") -> None:
    launcher_path(ctx).write_text(
        f"[Desktop Entry]\nType=Application\nName=Demo\nExec={exec_line}\n{more}")


def test_launch_command_of_an_installed_app(ctx: Context, trash: Path) -> None:
    plan = make_plan(ctx)
    plan.launcher.args = ["--title", 'two words "quoted" $x `y`', "a\\b", "", "100%%", "--open=%u",
                          "%U"]
    record = install(plan, ctx)
    program = str(ctx.paths.applications / "demo.AppImage")
    command = launch_command(record, ctx)
    assert command.argv == [
        program, "--title", 'two words "quoted" $x `y`', "a\\b", "", "100%", "--open="]
    assert command.terminal is False
    edit(ctx, program, "Terminal=true\n")
    assert launch_command(record, ctx).terminal is True
    edit(ctx, f"env LD_PRELOAD=/tmp/x.so {program} --x")    # only the program is started
    assert launch_command(record, ctx).argv == [program, "--x"]


@pytest.mark.parametrize("command", [
    "/bin/sh", "sh -c true", "{program}.old", "{folder}/other.AppImage", "env X=1 /bin/sh",
    "/bin/sh -c {program}", "{folder}/../Applications/demo.AppImage", "",
])
def test_an_edited_launcher_is_not_started(ctx: Context, trash: Path, command: str) -> None:
    record = install(make_plan(ctx), ctx)
    folder = ctx.paths.applications
    put(folder / "other.AppImage", mode=0o755)
    edit(ctx, command.format(program=folder / "demo.AppImage", folder=folder))
    with pytest.raises(InstallError):
        launch_command(record, ctx)


def test_launch_needs_our_launcher_and_the_program(ctx: Context, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    program = ctx.paths.applications / "demo.AppImage"
    with pytest.raises(InstallError):
        launch_command(dataclasses.replace(record, kind="rpm"), ctx)
    with pytest.raises(InstallError):
        launch_command(dataclasses.replace(record, paths=record.paths[:1]), ctx)

    program.rename(program.with_suffix(".real"))
    with pytest.raises(InstallError, match="missing"):
        launch_command(record, ctx)
    program.symlink_to("/bin/true")
    with pytest.raises(InstallError):
        launch_command(record, ctx)

    program.unlink()
    program.with_suffix(".real").rename(program)
    launch_command(record, ctx)
    copy = launcher_path(ctx).with_suffix(".copy")
    launcher_path(ctx).rename(copy)
    with pytest.raises(InstallError):
        launch_command(record, ctx)
    launcher_path(ctx).symlink_to(copy)
    with pytest.raises(InstallError):
        launch_command(record, ctx)


@pytest.mark.parametrize("command, fine", [
    ("{target}/bin/demo --x", True),
    ("{target}/missing", False),
    ("{target}/out", False),
    ("{target}/../demo/bin/demo", False),
    ("{target}-other/demo", False),
])
def test_launch_command_of_an_archive(ctx: Context, command: str, fine: bool) -> None:
    target = ctx.paths.opt / "demo"
    record = folder_app(ctx, {"bin/demo": b"#!/bin/sh\n"})
    put(ctx.paths.opt / "demo-other" / "demo")
    (target / "out").symlink_to("/bin/true")
    record.paths.append(RecordedPath("~/.local/share/applications/demo.desktop", "file", None))
    launcher_path(ctx).parent.mkdir(parents=True, exist_ok=True)
    edit(ctx, command.format(target=target))
    if fine:
        assert launch_command(record, ctx).argv == [str(target / "bin" / "demo"), "--x"]
    else:
        with pytest.raises(InstallError):
            launch_command(record, ctx)


# Installing

def test_fresh_install(ctx: Context, fake_runner: Any, trash: Path) -> None:
    old_umask = os.umask(0o077)
    try:
        record = install(make_plan(ctx), ctx)
    finally:
        os.umask(old_umask)
    icon = ctx.paths.icons / "demo.png"
    assert record.state == "installed"
    assert recorded(record) == ALL_PATHS
    assert icon.read_bytes() == PNG_BYTES
    assert stat.S_IMODE(icon.stat().st_mode) == 0o644
    assert stat.S_IMODE(launcher_path(ctx).stat().st_mode) == 0o644
    assert stat.S_IMODE(desktop_path(ctx).stat().st_mode) == 0o755
    text = launcher_path(ctx).read_text()
    assert f"Icon={icon}" in text
    assert "MimeType=x-scheme-handler/demo;" in text
    assert "Name[de]=Vorführung" in text
    assert desktop_path(ctx).read_text() == text
    assert fake_runner.argvs() == [
        ["/usr/bin/desktop-file-validate", str(launcher_path(ctx))],
        ["/usr/bin/update-desktop-database", str(ctx.paths.launchers)],
        ["/usr/bin/kbuildsycoca6"],
    ]
    assert "warnings" not in record.extra
    assert not [key for key in record.extra if key.startswith("_")]


def test_real_validator_accepts_the_launcher(ctx: Context, fake_runner: Any) -> None:
    def validate(argv: list[str]) -> RunResult:
        done = subprocess.run(argv, capture_output=True, timeout=30)
        return RunResult(done.returncode, done.stdout, done.stderr)

    assert shutil.which("desktop-file-validate")
    fake_runner.script("desktop-file-validate", validate)
    install(make_plan(ctx), ctx)
    assert launcher_path(ctx).is_file()


def test_unticked_desktop_copy_and_mime(ctx: Context, trash: Path) -> None:
    plan = make_plan(ctx, desktop_copy=False)
    plan.register_mime = False
    record = install(plan, ctx)
    assert not os.path.lexists(desktop_path(ctx))
    assert recorded(record) == ALL_PATHS[:3]
    assert "MimeType=" not in launcher_path(ctx).read_text()


def test_no_icon(ctx: Context, trash: Path) -> None:
    plan = make_plan(ctx, icon=None)
    assert [p.role for p in plan.paths] == ["program", "launcher", "desktop_copy"]
    install(plan, ctx)
    assert "Icon=application-x-executable" in launcher_path(ctx).read_text()
    assert not ctx.paths.icons.exists()


@pytest.mark.parametrize("vendor", [PNG_BYTES, None])
def test_icon_changed_on_the_confirm_screen(ctx: Context, trash: Path,
                                            vendor: bytes | None) -> None:
    plan = make_plan(ctx, icon=vendor, new_icon=(SVG_BYTES, "svg"))
    record = install(plan, ctx)
    icon = ctx.paths.icons / "demo.svg"
    assert icon.read_bytes() == SVG_BYTES
    assert f"Icon={icon}" in launcher_path(ctx).read_text()
    assert "~/.local/share/icons/app-installer/demo.svg" in recorded(record)
    assert not os.path.lexists(ctx.paths.icons / "demo.png")


def test_a_stored_name_loses_its_invisible_characters(ctx: Context) -> None:
    record = install(make_plan(ctx, rename_to="Mine"), ctx)
    plan = make_plan(ctx, content=b"program v2", version="2.0")
    previous = dataclasses.replace(record, user_overrides={"name": "Mi\u202ene\u200b", "icon": None})
    plan.name = "Demo"
    apply_overrides(plan, previous)
    assert plan.name == plan.launcher.name == "Mine"


def test_renaming_drops_translated_names(ctx: Context, trash: Path) -> None:
    install(make_plan(ctx, rename_to="Mine"), ctx)
    text = launcher_path(ctx).read_text()
    assert "Name=Mine\n" in text
    assert "Name[de]" not in text
    assert "Comment[de]=Hallo" in text


# Overrides

def test_overrides_survive_an_upgrade(ctx: Context, trash: Path) -> None:
    first = install(make_plan(ctx, rename_to="Mine", new_icon=(SVG_BYTES, "svg")), ctx)
    assert first.user_overrides == {
        "name": "Mine", "extra_args": None,
        "icon": {"ext": "svg", "data": base64.b64encode(SVG_BYTES).decode()},
    }
    plan = make_plan(ctx, content=b"program v2", version="2.0", icon=OTHER_PNG)
    assert plan.mode == "upgrade"
    assert (plan.name, plan.launcher.name, plan.original_name) == ("Mine", "Mine", "Demo")
    assert (plan.icon_bytes, plan.icon_ext) == (SVG_BYTES, "svg")
    assert str(ctx.paths.icons / "demo.svg") in [str(p.path) for p in plan.paths]
    second = install(plan, ctx)
    assert second.user_overrides == first.user_overrides
    assert "Name=Mine\n" in launcher_path(ctx).read_text()


def test_untouched_fields_are_not_overrides(ctx: Context, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    assert record.user_overrides == {"name": None, "icon": None, "extra_args": None}
    plan = make_plan(ctx, content=b"v2", version="2.0", icon=OTHER_PNG, name="Demo Two")
    assert (plan.name, plan.icon_bytes) == ("Demo Two", OTHER_PNG)


@pytest.mark.parametrize("icon", [
    "text", {}, {"ext": "png", "data": "!!!"}, {"ext": "exe", "data": "aGk="},
    {"ext": "png", "data": base64.b64encode(b"not a png").decode()},
    {"ext": "png", "data": 5},
])
def test_damaged_overrides_are_ignored(ctx: Context, icon: Any) -> None:
    plan = make_plan(ctx)
    previous = Record(1, "demo", "Demo", "appimage", "1", "installed", "now", {}, [], [],
                      {"name": "\n\t", "icon": icon}, [], {})
    apply_overrides(plan, previous)
    assert (plan.name, plan.icon_bytes, plan.icon_ext) == ("Demo", PNG_BYTES, "png")


# Planning and rechecking

def test_unmanaged_and_managed_paths_are_told_apart(ctx: Context, trash: Path) -> None:
    put(launcher_path(ctx))
    desktop_path(ctx).parent.mkdir(parents=True)
    desktop_path(ctx).symlink_to("/nowhere")     # dangling still counts
    plan = make_plan(ctx)
    flags = {p.role: p.replaces_unmanaged for p in plan.paths}
    assert flags == {"program": False, "icon": False, "launcher": True, "desktop_copy": True}
    install(plan, ctx)
    assert not is_unmanaged(launcher_path(ctx), ctx)
    assert not any(p.replaces_unmanaged for p in make_plan(ctx, content=b"v2").paths)


@pytest.mark.parametrize("change", [
    lambda source: source.write_bytes(b"longer than before"),
    lambda source: os.utime(source, ns=(1, 1)),
    lambda source: source.unlink(),
    lambda source: (source.unlink(), source.mkdir()),
])
def test_recheck_fails_when_the_source_changes(ctx: Context, change: Any) -> None:
    plan = make_plan(ctx)
    recheck(plan, ctx)
    change(plan.source)
    with pytest.raises(InstallError):
        recheck(plan, ctx)


def test_recheck_fails_when_a_planned_path_changes(ctx: Context) -> None:
    plan = make_plan(ctx)
    put(launcher_path(ctx))
    before = snapshot(ctx.paths.home)
    with pytest.raises(InstallError, match="demo.desktop"):
        install(plan, ctx)
    assert snapshot(ctx.paths.home) == before

    announced = make_plan(ctx)
    recheck(announced, ctx)
    launcher_path(ctx).unlink()
    with pytest.raises(InstallError):
        recheck(announced, ctx)


def test_recheck_ignores_an_unticked_desktop_copy(ctx: Context) -> None:
    plan = make_plan(ctx, desktop_copy=False)
    put(desktop_path(ctx))
    recheck(plan, ctx)
    plan.desktop_copy = True
    with pytest.raises(InstallError):
        recheck(plan, ctx)


def test_recheck_refuses_an_unannounced_icon(ctx: Context) -> None:
    put(ctx.paths.icons / "demo.svg")
    plan = make_plan(ctx, new_icon=(SVG_BYTES, "svg"))
    with pytest.raises(InstallError, match="demo.svg"):
        recheck(plan, ctx)


def test_recheck_fails_when_the_mode_changes(ctx: Context, trash: Path) -> None:
    stale = make_plan(ctx)
    install(make_plan(ctx, content=b"v2", version="2.0"), ctx)     # another file
    with pytest.raises(InstallError, match="installed changed"):
        recheck(stale, ctx)


@pytest.mark.parametrize("ids", [["demo-v2"], ["demo-v2", "demo-v3"]])
def test_recheck_fails_when_a_matching_app_appears(ctx: Context, ids: list[str]) -> None:
    plan = make_plan(ctx)
    recheck(plan, ctx)
    saved(ctx, "demo-beta")     # another app
    recheck(plan, ctx)
    for app_id in ids:
        saved(ctx, app_id)
    with pytest.raises(InstallError, match="installed changed"):
        recheck(plan, ctx)


def test_apply_overrides_sets_what_is_kept(ctx: Context) -> None:
    plan = make_plan(ctx)
    assert plan.keep_installed is None
    apply_overrides(plan, None, keep_installed=True)
    assert plan.keep_installed is True
    apply_overrides(plan, None)
    assert plan.keep_installed is None


def test_something_appearing_after_recheck_is_not_overwritten(
        ctx: Context, fake_runner: Any) -> None:
    plan = make_plan(ctx)
    with pytest.raises(InstallError, match="demo.desktop"):
        with ctx.records.begin(plan) as journal:
            put(launcher_path(ctx))
            install_launcher_and_icon(plan, ctx, journal, previous=None, asides=[],
                                      progress=Steps())
    assert launcher_path(ctx).read_bytes() == b"mine\n"
    assert not os.path.lexists(ctx.paths.icons / "demo.png")


# Replacing unmanaged items

def test_unmanaged_launcher_is_renamed_aside_then_trashed(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    put(launcher_path(ctx))
    seen: list[bytes] = []

    def look(argv: list[str]) -> None:
        aside, = ctx.paths.launchers.glob("demo.desktop.old-*")
        seen.append(aside.read_bytes())

    fake_runner.script("desktop-file-validate", look)
    record = install(make_plan(ctx), ctx)
    assert seen == [b"mine\n"]
    assert launcher_path(ctx).read_bytes() != b"mine\n"
    assert trashed(trash) == ["demo.desktop"]
    assert next(trash.iterdir()).read_bytes() == b"mine\n"
    assert record.replaced == ["~/.local/share/applications/demo.desktop"]
    assert not list(ctx.paths.launchers.glob("*.old-*"))


@pytest.mark.parametrize("failure", ["invalid", "cancel"])
def test_failure_restores_the_unmanaged_launcher(
        ctx: Context, fake_runner: Any, trash: Path, failure: str) -> None:
    put(launcher_path(ctx))
    put(desktop_path(ctx), mode=0o755)
    plan = make_plan(ctx)
    before = snapshot(ctx.paths.home)
    progress = Steps()
    if failure == "invalid":
        fake_runner.script("desktop-file-validate", RunResult(1, b"error: bad key", b""))
        expected: type[Exception] = InstallError
    else:
        # Cancelled after everything was written, right before the trash.
        fake_runner.script("kbuildsycoca6", lambda argv: setattr(progress, "cancel", True))
        expected = Cancelled
    with pytest.raises(expected):
        install(plan, ctx, progress)
    assert snapshot(ctx.paths.home) == before
    assert not fake_runner.argvs("gio")
    assert ctx.records.get("demo") is None


def test_tool_problems_are_only_warnings(ctx: Context, fake_runner: Any, trash: Path) -> None:
    fake_runner.script("desktop-file-validate", RunError("timed out"))
    fake_runner.script("update-desktop-database", RunResult(1, b"", b""))
    fake_runner.script("kbuildsycoca6", RunError("not found"))
    record = install(make_plan(ctx), ctx)
    assert record.state == "installed"
    assert len(record.extra["warnings"]) == 3


def test_warnings_do_not_carry_over(ctx: Context, fake_runner: Any, trash: Path) -> None:
    plan = make_plan(ctx)
    plan.extra["warnings"] = ["stale"]
    assert "warnings" not in install(plan, ctx).extra
    stale = make_plan(ctx)
    stale.extra["warnings"] = ["stale"]
    apply_overrides(stale, None)
    assert "warnings" not in stale.extra


def test_trash_failure_keeps_the_leftover_and_warns(ctx: Context, fake_runner: Any) -> None:
    put(launcher_path(ctx))
    fake_runner.script("gio", RunResult(1, b"", b"no trash here"))
    record = install(make_plan(ctx), ctx)
    aside, = ctx.paths.launchers.glob("demo.desktop.old-*")
    assert aside.read_bytes() == b"mine\n"
    warning, = record.extra["warnings"]
    assert str(aside) in warning
    assert record.state == "installed"
    assert record.replaced == []


def test_one_trash_failure_does_not_stop_the_others(ctx: Context, fake_runner: Any) -> None:
    put(launcher_path(ctx))
    put(desktop_path(ctx))
    fake_runner.script("gio", RunResult(1, b"", b""), RunResult(0, b"", b""))
    record = install(make_plan(ctx), ctx)
    assert len(fake_runner.argvs("gio")) == 2
    assert len(record.extra["warnings"]) == 1
    assert len(record.replaced) == 1


# Upgrade and repair

def test_upgrade_trashes_the_old_version_and_orphans(ctx: Context, trash: Path) -> None:
    install(make_plan(ctx), ctx)
    plan = make_plan(ctx, content=b"v2", version="2.0", icon=SVG_BYTES, ext="svg",
                     desktop_copy=False)
    record = install(plan, ctx)
    assert trashed(trash) == ["demo.AppImage", "demo.desktop", "demo.desktop", "demo.png"]
    assert recorded(record) == [
        "~/Applications/demo.AppImage",
        "~/.local/share/icons/app-installer/demo.svg",
        "~/.local/share/applications/demo.desktop",
    ]
    assert not os.path.lexists(desktop_path(ctx))
    assert not os.path.lexists(ctx.paths.icons / "demo.png")
    assert record.replaced == []
    assert not list(ctx.paths.home.rglob("*.old-*"))


def test_failed_upgrade_restores_the_old_version(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    old = install(make_plan(ctx), ctx)
    plan = make_plan(ctx, content=b"v2", version="2.0", icon=SVG_BYTES, ext="svg",
                     desktop_copy=False)
    before = snapshot(ctx.paths.home)
    fake_runner.script("desktop-file-validate", RunResult(1, b"bad", b""))
    with pytest.raises(InstallError):
        install(plan, ctx)
    assert snapshot(ctx.paths.home) == before
    assert ctx.records.get("demo") == old


def test_repair_keeps_the_program(ctx: Context, trash: Path) -> None:
    install(make_plan(ctx), ctx)
    launcher_path(ctx).write_text("broken")
    plan = make_plan(ctx)
    assert plan.mode == "repair"
    record = install(plan, ctx)
    assert sorted(recorded(record)) == sorted(ALL_PATHS)
    assert (ctx.paths.applications / "demo.AppImage").read_bytes() == b"program v1"
    assert "Name=Demo" in launcher_path(ctx).read_text()
    assert "demo.AppImage" not in trashed(trash)


def test_old_program_of_another_kind_is_trashed(ctx: Context, trash: Path) -> None:
    folder = ctx.paths.opt / "demo"
    archive = dataclasses.replace(make_plan(ctx, version="0.1"), kind="archive",
                                  source_sha256="a" * 64)
    with ctx.records.begin(archive) as journal:
        put(folder / ".app-installer.json", b'{"id": "demo"}')
        journal.created(folder, "dir", marker=True)
    record = install(make_plan(ctx, version="2.0"), ctx)
    assert not folder.exists()
    assert trashed(trash) == ["demo"]
    assert recorded(record) == ALL_PATHS


def test_orphan_that_fails_the_checks_is_left(ctx: Context, trash: Path) -> None:
    install(make_plan(ctx), ctx)
    png = ctx.paths.icons / "demo.png"
    png.unlink()
    png.symlink_to("/etc/hostname")
    record = install(make_plan(ctx, content=b"v2", version="2.0", icon=None), ctx)
    assert png.is_symlink()
    assert "demo.png" not in trashed(trash)
    assert str(png) in record.extra["warnings"][0]


# Uninstalling

def test_uninstall_removes_exactly_the_recorded_paths(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    bystander = ctx.paths.launchers / "other.desktop"
    put(bystander)
    fake_runner.calls.clear()
    fake_runner.script("kbuildsycoca6", RunError("not found"))     # best effort
    uninstall_recorded(record, ctx, Steps())
    home = ctx.paths.home
    assert [argv[-1] for argv in fake_runner.argvs("gio")] == [
        str(home / p[2:]) for p in reversed(ALL_PATHS)
    ]
    assert bystander.exists()
    assert not any(os.path.lexists(home / p[2:]) for p in ALL_PATHS)
    assert ctx.records.get("demo") is None


def test_uninstall_tolerates_missing_paths(ctx: Context, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    desktop_path(ctx).unlink()
    uninstall_recorded(record, ctx, Steps())
    assert ctx.records.get("demo") is None


def test_uninstall_lists_changed_files_and_touches_nothing(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    launcher_path(ctx).write_text("edited")
    desktop_path(ctx).write_text("edited")
    before = snapshot(ctx.paths.home)
    with pytest.raises(ChangedFile) as caught:
        uninstall_recorded(record, ctx, Steps())
    assert caught.value.paths == [launcher_path(ctx), desktop_path(ctx)]
    assert caught.value.path == launcher_path(ctx)
    assert snapshot(ctx.paths.home) == before
    assert not fake_runner.argvs("gio")


@pytest.mark.parametrize("by_key", [False, True])
def test_uninstall_can_force_and_delete(
        ctx: Context, fake_runner: Any, by_key: bool) -> None:
    record = install(make_plan(ctx), ctx)
    launcher_path(ctx).write_text("edited")
    fake_runner.script("gio", RunResult(1, b"", b"no trash"))
    with pytest.raises(TrashFailed):
        uninstall_recorded(record, ctx, Steps(), force_changed=True)
    assert ctx.records.get("demo") is not None
    fake_runner.calls.clear()
    if by_key:
        record.extra.update(_force_changed=True, _delete_permanently=True)
        uninstall_recorded(record, ctx, Steps())
    else:
        uninstall_recorded(record, ctx, Steps(), force_changed=True, delete_permanently=True)
    assert not fake_runner.argvs("gio")
    assert not any(os.path.lexists(ctx.paths.home / p[2:]) for p in ALL_PATHS)
    assert ctx.records.get("demo") is None


def test_uninstall_refuses_before_touching_anything(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    program = ctx.paths.applications / "demo.AppImage"   # trashed last
    program.unlink()
    program.symlink_to("/etc/hostname")
    with pytest.raises(SafetyError):
        uninstall_recorded(record, ctx, Steps(), force_changed=True)
    assert launcher_path(ctx).exists()
    assert not fake_runner.argvs("gio")


def test_uninstall_can_be_cancelled_before_it_starts(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    record = install(make_plan(ctx), ctx)
    progress = Steps()
    progress.cancel = True
    with pytest.raises(Cancelled):
        uninstall_recorded(record, ctx, progress)
    assert not fake_runner.argvs("gio")


# Running programs

def fake_proc(tmp_path: Path, *targets: str) -> Path:
    proc = tmp_path / "proc"
    for number, target in enumerate(targets, start=100):
        (proc / str(number)).mkdir(parents=True)
        (proc / str(number) / "exe").symlink_to(target)
    (proc / "7").mkdir(parents=True)                # vanished or unreadable: no exe
    (proc / "8").mkdir()
    (proc / "8" / "exe").write_text("not a link")
    (proc / "self").mkdir()
    return proc


def test_running_from(tmp_path: Path) -> None:
    app = tmp_path / "opt" / "demo"
    proc = fake_proc(tmp_path, f"{app}/bin/demo", f"{tmp_path}/x.AppImage (deleted)",
                     f"{tmp_path}/opt/demo-two/demo")
    assert running_from(app, proc)
    assert running_from(tmp_path / "x.AppImage", proc)
    assert not running_from(tmp_path / "opt" / "dem", proc)
    assert not running_from(tmp_path / "y.AppImage", proc)
    assert not running_from(app, tmp_path / "no-proc")


def test_running_from_this_process() -> None:
    assert running_from(Path(sys.executable))


# Uninstalling while something else changed or is changing the app

@pytest.mark.parametrize("change", ["upgraded", "removed", "installing"])
def test_uninstall_refuses_a_stale_record(
        ctx: Context, fake_runner: Any, trash: Path, change: str) -> None:
    stale = install(make_plan(ctx), ctx)
    if change == "upgraded":
        install(make_plan(ctx, content=b"v2", version="2.0"), ctx)
    elif change == "removed":
        ctx.records.remove("demo")
    else:
        file = ctx.paths.records / "demo.json"
        file.write_text(file.read_text().replace('"installed"', '"installing"'))
    before = snapshot(ctx.paths.home)
    fake_runner.calls.clear()
    with pytest.raises(InstallError, match="installed changed"):
        uninstall_recorded(stale, ctx, Steps(), force_changed=True)
    assert snapshot(ctx.paths.home) == before
    assert not fake_runner.argvs("gio")


def test_uninstall_is_refused_while_another_window_installs(
        ctx: Context, fake_runner: Any, trash: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = install(make_plan(ctx), ctx)
    monkeypatch.setattr(records, "_LOCK_WAIT", 0.05)
    fake_runner.calls.clear()
    before = snapshot(ctx.paths.home)
    with records.locked(ctx.paths):
        with pytest.raises(InstallError, match="Another Landed window"):
            uninstall_recorded(record, ctx, Steps())
    assert snapshot(ctx.paths.home) == before
    assert not fake_runner.argvs("gio")


def test_uninstall_holds_the_lock_until_the_record_is_gone(
        ctx: Context, fake_runner: Any, trash: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = install(make_plan(ctx), ctx)
    held: list[bool] = []
    real = ctx.records.remove

    def remove(app_id: str) -> None:
        with pytest.raises(InstallError):
            with records.locked(ctx.paths, wait=0):
                pass
        held.append(True)
        real(app_id)

    monkeypatch.setattr(ctx.records, "remove", remove)
    uninstall_recorded(record, ctx, Steps())
    assert held == [True]


def test_system_app_notice(ctx: Context, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    system = tmp_path / "system"
    put(system / "applications" / "demo.desktop")
    put(launcher_path(ctx))    # the user's own folder does not count
    own = str(ctx.paths.launchers.parent)
    assert system_app_notice("demo", ctx) is None
    monkeypatch.setenv("XDG_DATA_DIRS", f"relative::{own}:{system}")
    notice = system_app_notice("demo", ctx)
    assert notice is not None and notice.code == "hides-system-app"
    assert str(system / "applications" / "demo.desktop") in notice.message
    assert system_app_notice("other", ctx) is None


def test_a_stored_icon_keeps_the_vendors_icon_for_the_ui(ctx: Context) -> None:
    stored = {"ext": "png", "data": base64.b64encode(OTHER_PNG).decode("ascii")}
    previous = Record(1, "demo", "Demo", "appimage", "1", "installed", "now", {}, [], [],
                      {"icon": stored}, [], {})
    for vendor, ext in ((PNG_BYTES, "png"), (None, None)):
        plan = make_plan(ctx, icon=vendor)
        assert "_vendor_icon" not in plan.extra
        apply_overrides(plan, previous)
        assert plan.icon_bytes == OTHER_PNG
        assert plan.extra["_vendor_icon"] == (vendor, ext)


def test_launcher_for_program(ctx: Context) -> None:
    plan = make_plan(ctx)
    assert launcher_for_program(plan) == plan.launcher    # no key: as it is

    folder = ctx.paths.opt / "demo"
    plan.paths = [PlannedPath(folder, "dir", "program")]
    plan.launcher.program = folder / "guess"
    plan.extra["_launcher_program"] = plan.program = "guess"
    assert launcher_for_program(plan) == plan.launcher

    plan.program = "bin/other"
    before = dataclasses.replace(plan.launcher, args=list(plan.launcher.args),
                                 mime_types=list(plan.launcher.mime_types))
    chosen = launcher_for_program(plan)
    assert (chosen.program, chosen.args, chosen.mime_types) == (folder / "bin/other", [], [])
    assert plan.launcher == before and before.args and before.mime_types


# The Desktop folder changes

def with_desktop(ctx: Context, desktop: Path | None) -> Context:
    if desktop is not None:
        desktop.mkdir(parents=True, exist_ok=True)
    paths = dataclasses.replace(ctx.paths, desktop=desktop)
    return dataclasses.replace(ctx, paths=paths, records=FileRecordStore(paths))


def managed(ctx: Context) -> list[Path]:
    paths = ctx.paths
    return [paths.applications / "demo.AppImage", paths.icons / "demo.png", launcher_path(ctx)]


@pytest.mark.parametrize("before, after", [
    ("Schreibtisch", "Bureau"), ("Desktop", "Escritorio"), ("Schreibtisch", None)])
@pytest.mark.parametrize("renamed", [False, True])
def test_uninstall_after_the_desktop_folder_changed(ctx: Context, trash: Path, before: str,
                                                    after: str | None, renamed: bool) -> None:
    home = ctx.paths.home
    old = with_desktop(ctx, home / before)
    install(make_plan(old), old)
    copy = home / before / "demo.desktop"
    content = copy.read_bytes()
    if renamed:
        (home / before).rename(home / "elsewhere")
        copy = home / "elsewhere" / "demo.desktop"

    new = with_desktop(ctx, None if after is None else home / after)
    uninstall_recorded(new.records.get("demo"), new, Steps())
    assert not any(path.exists() for path in managed(new))
    assert copy.read_bytes() == content
    assert trashed(trash) == ["demo.AppImage", "demo.desktop", "demo.png"]
    assert new.records.get("demo") is None


def test_a_changed_old_copy_raises_no_question(ctx: Context, trash: Path) -> None:
    old = with_desktop(ctx, ctx.paths.home / "Old")
    install(make_plan(old), old)
    (ctx.paths.home / "Old" / "demo.desktop").write_text("edited")
    uninstall_recorded(ctx.records.get("demo"), ctx, Steps())
    assert (ctx.paths.home / "Old" / "demo.desktop").read_text() == "edited"


def test_an_upgrade_writes_the_copy_to_the_current_folder(ctx: Context, trash: Path) -> None:
    home = ctx.paths.home
    old = with_desktop(ctx, home / "Schreibtisch")
    install(make_plan(old), old)
    copy = home / "Schreibtisch" / "demo.desktop"
    content = copy.read_bytes()

    new = with_desktop(ctx, home / "Bureau")
    record = install(make_plan(new, content=b"program v2", version="2.0"), new)
    assert copy.read_bytes() == content
    assert desktop_path(new).exists()
    assert {"~/Bureau/demo.desktop", "~/Schreibtisch/demo.desktop"} <= set(recorded(record))
    assert not record.extra.get("warnings")

    # Still left alone when the old copy is no longer wanted, and by the uninstall.
    install(make_plan(new, content=b"program v3", version="3.0", desktop_copy=False), new)
    assert copy.read_bytes() == content and not desktop_path(new).exists()
    uninstall_recorded(new.records.get("demo"), new, Steps())
    assert copy.read_bytes() == content and new.records.get("demo") is None


@pytest.mark.parametrize("complete", [False, True])
def test_cleanup_leaves_the_old_copy_alone(ctx: Context, trash: Path, complete: bool) -> None:
    home = ctx.paths.home
    old = with_desktop(ctx, home / "Schreibtisch")
    first = install(make_plan(old), old)
    copy = home / "Schreibtisch" / "demo.desktop"
    content = copy.read_bytes()
    new = with_desktop(ctx, home / "Bureau")

    plan = make_plan(new, content=b"program v2", version="2.0")
    pid = os.fork()
    if pid == 0:    # dies in the middle of the upgrade
        try:
            with new.records.begin(plan) as journal:
                asides: list[Aside] = []
                set_aside(plan.paths[0].path, journal, asides, unmanaged=False)
                put(plan.paths[0].path, b"program v2")
                journal.created(plan.paths[0].path, "file")
                if complete:
                    install_launcher_and_icon(plan, new, journal, previous=first,
                                              asides=asides, progress=Steps())
                os._exit(0)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    (interrupted,) = new.records.interrupted()
    new.records.cleanup(interrupted)
    assert copy.read_bytes() == content and desktop_path(new).exists() is complete
    assert managed(new)[0].read_bytes() == (b"program v2" if complete else b"program v1")
    assert "~/Schreibtisch/demo.desktop" in recorded(new.records.get("demo"))


@pytest.mark.parametrize("path, type", [
    ("~/Documents/notes.txt", "file"),
    ("~/Old/other.desktop", "file"),
    ("~/Old/demo.desktop", "dir"),
    ("~/Desktop/../Old/demo.desktop", "file"),
    ("~/Old", "dir"),
])
def test_other_paths_outside_the_allowed_folders_are_refused(
        ctx: Context, trash: Path, path: str, type: str) -> None:
    record = install(make_plan(ctx), ctx)
    old = ctx.paths.home / "Old"
    old.mkdir()
    (old / "demo.desktop").write_text("x")
    (old / "other.desktop").write_text("x")
    (ctx.paths.home / "Documents").mkdir()
    (ctx.paths.home / "Documents" / "notes.txt").write_text("x")
    record.paths.append(RecordedPath(path, type, None))
    ctx.records._write_record(record)
    before = snapshot(ctx.paths.home)
    with pytest.raises(SafetyError):
        uninstall_recorded(record, ctx, Steps())
    assert snapshot(ctx.paths.home) == before and trashed(trash) == []


def test_a_launcher_outside_the_allowed_folders_is_refused(ctx: Context, trash: Path) -> None:
    """After a change of XDG_DATA_HOME the old launcher is not a Desktop copy."""
    record = install(make_plan(ctx), ctx)
    paths = dataclasses.replace(ctx.paths, launchers=ctx.paths.home / "data" / "applications")
    moved = dataclasses.replace(ctx, paths=paths)
    before = snapshot(ctx.paths.home)
    with pytest.raises(SafetyError):
        uninstall_recorded(record, moved, Steps())
    assert snapshot(ctx.paths.home) == before


def test_no_desktop_folder(ctx: Context, trash: Path) -> None:
    ctx = with_desktop(ctx, None)
    plan = make_plan(ctx, desktop_copy=True)
    assert [p.role for p in plan.paths] == ["program", "icon", "launcher"]
    record = install(plan, ctx)
    assert recorded(record) == ALL_PATHS[:3]
    assert not (ctx.paths.home / "Desktop" / "demo.desktop").exists()
    plan.desktop_copy = True
    assert len(plan_shared_paths(plan, ctx)) == 2 and plan.desktop_copy is False


def test_a_desktop_folder_on_another_disk(ctx: Context, trash: Path, tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    disk.mkdir()
    ctx.paths.desktop.rmdir() if ctx.paths.desktop.exists() else None
    ctx.paths.desktop.symlink_to(disk)
    record = install(make_plan(ctx), ctx)
    assert (disk / "demo.desktop").exists()
    uninstall_recorded(record, ctx, Steps())
    assert not (disk / "demo.desktop").exists() and ctx.paths.desktop.is_symlink()


def test_a_missing_kbuildsycoca_is_no_warning(ctx: Context, fake_runner: Any,
                                              trash: Path) -> None:
    fake_runner.script("kbuildsycoca6", CommandMissing("none"))
    assert "warnings" not in install(make_plan(ctx), ctx).extra
