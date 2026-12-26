"""Tests for found.py and safety.trash_original, on folders built like the real cases.

unsquashfs, bwrap and desktop-file-validate run for real; everything else goes to
the FakeRunner. No test opens the real rpm database.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import builders as b
import pytest
from test_appimage_handler import (  # noqa: F401  (fixtures)
    DESKTOP, Steps, build, ctx, handler, inspect, install, not_running, record_store, snapshot, trash,
)

from app_installer import found, safety
from app_installer.found import FoundApp, find_apps, references, same_app_launchers
from app_installer.handlers import common
from app_installer.handlers.archive import ArchiveHandler
from app_installer.handlers.base import Cancelled, Context, InstallError, RpmBuild, RpmDetails
from app_installer.handlers.rpm import FEDORA
from app_installer.model import Record, RecordedPath
from app_installer.safety import SafetyError, TrashFailed, trash_original
from app_installer.system import RunError, RunResult

ELF = b.elf_header()


@pytest.fixture(autouse=True)
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty system: /usr, /opt and the PATH are folders of the test."""
    root = tmp_path / "system"
    for name in ("usr/share/applications", "usr/bin", "opt"):
        (root / name).mkdir(parents=True)
    monkeypatch.setattr(found, "SYSTEM_LAUNCHERS", root / "usr/share/applications")
    monkeypatch.setattr(found, "SYSTEM_OPT", root / "opt")
    monkeypatch.setattr(found, "_USR", root / "usr")
    monkeypatch.setenv("PATH", str(root / "usr/bin"))
    return root


class Database:
    """The rpm database: what is installed, by whom it was made, and what it owns."""

    def __init__(self) -> None:
        self.installed: dict[str, tuple[RpmBuild, str | None]] = {}
        self.owned: dict[str, str] = {}
        self.broken: set[str] = set()

    def builds(self, name: str) -> list[RpmBuild]:
        return [self.installed[name][0]] if name in self.installed else []

    def snapshot(self) -> frozenset[RpmBuild]:
        raise AssertionError("not needed")

    def details(self, item: RpmBuild) -> RpmDetails:
        return RpmDetails(self.installed[item.name][1], ())

    def owners(self, path: str) -> list[str]:
        if path in self.broken:
            raise InstallError("The rpm database cannot be read.")
        return [self.owned[path]] if path in self.owned else []


def put(path: Path, data: bytes = ELF, mode: int = 0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)
    return path


def launcher(folder: Path, name: str, command: object, *lines: str, title: str = "Tool") -> Path:
    text = "\n".join(["[Desktop Entry]", "Type=Application", f"Name={title}",
                      f"Exec={command}", *lines, ""])
    return put(folder / f"{name}.desktop", text.encode(), 0o644)


def search(ctx: Context, database: Any = None, progress: Steps | None = None) -> list[FoundApp]:
    return find_apps(ctx, database, progress or Steps())


def paths_of(apps: list[FoundApp]) -> list[Path | None]:
    return [app.path for app in apps]


# AppImages

def test_an_appimage_is_found_by_content_in_each_folder(ctx: Context) -> None:
    home = ctx.paths.home
    made = build(ctx, "1.0", name="Demo without extension")
    for folder in (ctx.paths.applications, ctx.paths.desktop):
        folder.mkdir()
    put(ctx.paths.applications / "copy.bin", made.read_bytes() + b"1", 0o644)
    put(ctx.paths.desktop / "Other.AppImage", made.read_bytes() + b"2")
    put(ctx.paths.downloads / "fake.AppImage", b"only the name")
    put(ctx.paths.downloads / "deeper" / "Not.AppImage", made.read_bytes(), 0o644)
    put(home / "Outside.AppImage", made.read_bytes())
    apps = search(ctx)
    assert {(app.kind, app.name, app.version, app.path, app.detail, app.refusal)
            for app in apps} == {
        ("appimage", "Demo App", "1.0", made, "In the Downloads folder", ""),
        ("appimage", "Demo App", "1.0", ctx.paths.applications / "copy.bin",
         "In the Applications folder", ""),
        ("appimage", "Demo App", "1.0", ctx.paths.desktop / "Other.AppImage",
         "In the Desktop folder", "")}


def test_an_appimage_is_found_by_its_launcher_anywhere_and_only_once(ctx: Context) -> None:
    made = build(ctx)
    outside = put(ctx.paths.home / "tools" / "x", made.read_bytes())
    (ctx.paths.downloads / "link.AppImage").symlink_to(made)
    file = launcher(ctx.paths.launchers, "one", outside)
    launcher(ctx.paths.launchers, "two", outside)
    apps = search(ctx)
    assert sorted(paths_of(apps)) == sorted([made, outside])
    assert next(a for a in apps if a.path == outside).detail == f"Started by {file}"


def test_an_unreadable_appimage_keeps_its_file_name(ctx: Context) -> None:
    ctx.paths.downloads.mkdir()
    made = b.make_type1_appimage(ctx.paths.downloads, name="Old-Tool-1.2.AppImage")
    [app] = search(ctx)
    assert (app.name, app.version, app.path) == ("Old-Tool-1.2", "1.2", made)


@pytest.mark.parametrize("suffix", [".home", ".config"])
def test_portable_settings_prevent_adding(ctx: Context, suffix: str) -> None:
    made = build(ctx)
    beside = Path(f"{made}{suffix}")
    beside.mkdir()
    [app] = search(ctx)
    assert str(beside) in app.refusal


def test_a_clash_with_a_system_launcher_prevents_adding(ctx: Context, tmp_path: Path) -> None:
    build(ctx)
    clash = put(tmp_path / "system-data/applications/demo-app.desktop", b"")
    [app] = search(ctx)
    assert str(clash) in app.refusal


def test_managed_and_temporary_items_are_not_shown(ctx: Context) -> None:
    made = build(ctx)
    install(ctx, made)
    data = made.read_bytes()
    made.unlink()
    for name in (".new.AppImage.part", "demo-app.AppImage.old-0123abcd"):
        put(ctx.paths.applications / name, data)
    put(ctx.paths.opt / ".staging-abc" / "tool")
    put(ctx.paths.opt / "tool.old-0123abcd" / "tool")
    launcher(ctx.paths.launchers, "mine", ctx.paths.applications / "demo-app.AppImage")
    assert search(ctx) == []


# Folders

def test_unpacked_folders_with_a_program_at_the_top_or_in_bin(
        ctx: Context, system: Path) -> None:
    home = ctx.paths.home
    expected = [
        put(ctx.paths.downloads / "weka-3-8-7" / "weka.sh", b"#!/bin/sh\n").parent,
        put(ctx.paths.desktop / "tool" / "bin" / "tool").parent.parent,
        put(ctx.paths.opt / "one" / "one").parent,
        put(home / "opt" / "two" / "two").parent,
        put(system / "opt" / "three" / "three").parent]
    put(ctx.paths.downloads / "data" / "deep" / "er" / "tool")
    put(ctx.paths.downloads / "notes" / "tool", ELF, 0o644)
    put(ctx.paths.downloads / "pictures" / "photo", b"no program")
    put(home / "elsewhere" / "tool")
    apps = search(ctx, Database())
    assert {app.kind for app in apps} == {"folder"}
    assert sorted(paths_of(apps)) == sorted(expected)
    weka = next(app for app in apps if app.path == expected[0])
    assert (weka.name, weka.version, weka.detail) == (
        "weka-3-8-7", "3.8.7", f"In {ctx.paths.downloads}")


@pytest.mark.parametrize("inside", ["bin/tool", "app/tool", "tool"])
def test_a_folder_started_by_a_launcher(ctx: Context, inside: str) -> None:
    folder = ctx.paths.home / "somewhere" / "My Tool"
    put(folder / inside)
    file = launcher(ctx.paths.desktop, "tool", f'"{folder / inside}" %U', title="Nice Tool")
    assert search(ctx) == [FoundApp("folder", "Nice Tool", None, folder, f"Started by {file}")]


def test_a_program_in_a_shared_folder_is_not_an_app_folder(ctx: Context) -> None:
    home = ctx.paths.home
    for number, program in enumerate([
            home / ".local/bin/tool", home / "bin/tool", home / "tool",
            ctx.paths.downloads / "tool"]):
        launcher(ctx.paths.launchers, f"t{number}", put(program))
    assert search(ctx) == []


@pytest.mark.parametrize("marker", [
    ".git", "Makefile", "CMakeLists.txt", "pyproject.toml", "Cargo.toml", "package.json",
    "pyvenv.cfg", "conda-meta"])
@pytest.mark.parametrize("started", [False, True])
def test_source_trees_and_python_environments_are_skipped(
        ctx: Context, marker: str, started: bool) -> None:
    program = put(ctx.paths.downloads / "project" / "bin" / "run", b"#!/bin/sh\n")
    assert len(search(ctx)) == 1
    put(ctx.paths.downloads / "project" / marker, b"")
    if started:
        launcher(ctx.paths.launchers, "project", program)
    assert search(ctx) == []


@pytest.mark.parametrize("name", ["gradlew", "configure", "install.sh", "lib.so.1", "uninstall"])
def test_a_helper_does_not_make_a_folder_an_app(ctx: Context, name: str) -> None:
    put(ctx.paths.downloads / "thing" / name, b"#!/bin/sh\n")
    assert search(ctx) == []


def test_managed_folders_are_skipped_also_without_a_record(ctx: Context) -> None:
    program = put(ctx.paths.opt / "mine" / "mine")
    put(ctx.paths.opt / "mine" / safety.MARKER_NAME, b'{"id": "mine"}', 0o644)
    launcher(ctx.paths.launchers, "mine", program)
    assert search(ctx) == []


def test_an_opt_folder_with_one_owned_item_belongs_to_a_package(
        ctx: Context, system: Path) -> None:
    folder = system / "opt" / "viewer"
    put(folder / "viewer")
    put(folder / "logs", b"")
    launcher(ctx.paths.launchers, "viewer", folder / "viewer")
    database = Database()
    assert paths_of(search(ctx, database)) == [folder]
    database.owned[str(folder / "logs")] = "viewer"
    assert search(ctx, database) == []


def test_without_a_database_nothing_in_opt_or_usr(
        ctx: Context, system: Path, fake_runner: Any) -> None:
    for name in ("opt/one", "usr/lib/two"):
        launcher(ctx.paths.launchers, name[-3:], put(system / name / "tool"))
    assert search(ctx) == [] and fake_runner.argvs("dnf5") == []
    assert len(search(ctx, Database())) == 2


# Launchers that are skipped

def test_programs_of_a_package_are_skipped(ctx: Context) -> None:
    program = put(ctx.paths.home / "vendor" / "tool")
    launcher(ctx.paths.launchers, "tool", program)
    database = Database()
    assert paths_of(search(ctx, database)) == [program.parent]
    database.owned[str(program)] = "tool"
    assert search(ctx, database) == []


@pytest.mark.parametrize("lines", [
    ["NoDisplay=true"], ["Hidden=true"], ["X-AppInstaller-Id=tool"]])
def test_hidden_and_own_launchers_are_skipped(ctx: Context, lines: list[str]) -> None:
    program = put(ctx.paths.home / "vendor" / "tool")
    file = launcher(ctx.paths.launchers, "tool", program)
    assert len(search(ctx)) == 1
    launcher(ctx.paths.launchers, "tool", program, *lines)
    assert file.exists() and search(ctx) == []


@pytest.mark.parametrize("command", [
    "env LANG=C {program}", "LANG=C {program}", "sh -c {program}", "/usr/bin/bash {program}",
    "flatpak run org.example.Tool", "{home}/x/flatpak run org.example.Tool",
    "/var/lib/flatpak/exports/bin/org.example.Tool", "/snap/bin/tool",
    "{home}/x/steam steam://rungameid/1", "{home}/x/game steam://rungameid/1",
    "{home}/x/wine tool.exe", "{home}/x/wine64-stable tool.exe", "{home}/x/tool.exe",
    "{home}/x/chrome --app-id=abc", "{home}/x/chrome --app=https://example.org",
    "{home}/missing/tool", "relative/tool", "nowhere", '"open quote', "",
    "{home}/loop/tool"])
def test_skipped_launchers(ctx: Context, command: str) -> None:
    home = ctx.paths.home
    program = put(home / "vendor" / "tool")
    for name in ("flatpak", "steam", "game", "wine", "wine64-stable", "tool.exe", "chrome"):
        put(home / "x" / name)
    (home / "loop").symlink_to(home / "loop")
    launcher(ctx.paths.launchers, "tool", command.format(program=program, home=home))
    assert search(ctx) == []


def test_a_bare_name_is_looked_up_and_its_link_followed(ctx: Context, system: Path) -> None:
    snap = put(ctx.paths.home / "x" / "snap")
    (system / "usr/bin/tool").symlink_to(snap)
    launcher(ctx.paths.launchers, "tool", "tool")
    assert search(ctx) == []
    (system / "usr/bin/tool").unlink()
    (system / "usr/bin/tool").symlink_to(put(ctx.paths.home / "vendor" / "tool"))
    assert paths_of(search(ctx)) == [ctx.paths.home / "vendor"]


# The search itself

def test_one_unreadable_item_never_stops_the_search(ctx: Context, system: Path) -> None:
    downloads, launchers = ctx.paths.downloads, ctx.paths.launchers
    good = put(downloads / "good" / "good").parent
    (downloads / "a-loop").symlink_to(downloads / "a-loop")
    (downloads / "a-dangling").symlink_to(downloads / "nothing")
    os.mkfifo(downloads / "a-pipe")
    closed = put(downloads / "a-closed" / "tool").parent
    closed.chmod(0)
    launchers.mkdir(parents=True)
    (launchers / "a-loop.desktop").symlink_to(launchers / "a-loop.desktop")
    os.mkfifo(launchers / "a-pipe.desktop")
    put(launchers / "a-huge.desktop", b"x" * (found.MAX_ENTRY_BYTES + 1))
    (launchers / "a-folder.desktop").mkdir()
    bad = put(ctx.paths.home / "bad" / "bad")
    launcher(launchers, "bad", bad)
    database = Database()
    database.broken = {str(bad), str(system / "opt" / "broken")}
    put(system / "opt" / "broken" / "tool")
    try:
        assert paths_of(search(ctx, database)) == [good]
    finally:
        closed.chmod(0o755)


def test_the_search_can_be_cancelled_at_every_step(ctx: Context, fake_runner: Any) -> None:
    build(ctx)
    put(ctx.paths.opt / "one" / "one")
    whole = Steps()
    search(ctx, Database(), whole)
    texts = [text for text, _ in whole.steps]
    assert len(texts) >= 6
    for number in range(len(texts)):
        progress = Steps()

        def stop(_: str) -> None:
            progress.cancel = len(progress.steps) > number

        progress.on_step = stop
        with pytest.raises(Cancelled):
            search(ctx, Database(), progress)
        assert len(progress.steps) <= number + 2


def test_a_search_changes_nothing(ctx: Context, system: Path, fake_runner: Any) -> None:
    made = build(ctx)
    install(ctx, build(ctx, desktop=DESKTOP.replace("Demo App", "Other"), name="o.AppImage"))
    launcher(ctx.paths.launchers, "old", made)
    put(ctx.paths.downloads / "tool" / "tool")
    database = packages(system, fake_runner, chrome={})
    fake_runner.calls.clear()

    def state() -> dict[str, Any]:
        everything = {str(p): p.lstat() for p in ctx.paths.home.rglob("*")}
        return {"files": snapshot(ctx.paths.home), "facts": {
            name: (info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns)
            for name, info in everything.items()}}

    before = state()
    assert {app.kind for app in search(ctx, database)} == {"appimage", "folder", "rpm"}
    assert state() == before
    assert {call.name for call in fake_runner.calls} == {"dnf5"}
    assert fake_runner.launches == []
    for call in fake_runner.calls:
        # dnf5 writes a log, and must not do so in the home folder.
        assert not Path(call.env["XDG_STATE_HOME"]).is_relative_to(ctx.paths.home)
        assert not Path(call.env["XDG_STATE_HOME"]).exists()


# RPM packages

def packages(system: Path, fake_runner: Any, *, setup: bool = True, **given: dict[str, Any]
             ) -> Database:
    """Installed packages, each with a visible launcher and one history entry."""
    database = Database()
    reasons = []
    history = [transaction(1, 0, ("image-app", "Install")), transaction(2, 0),
               transaction(3, 1000)] if setup else []
    for number, (name, facts) in enumerate(given.items(), 10):
        facts = {"vendor": "ACME", "reason": "User", "tid": number, "user": 1000,
                 "action": "Install", "lines": []} | facts
        item = RpmBuild(name, 0, "2.0", "1", "x86_64", "hash")
        database.installed[name] = (item, facts["vendor"])
        file = launcher(system / "usr/share/applications", name, f"/usr/bin/{name}",
                        *facts["lines"], title=name.title())
        database.owned[str(file)] = name
        reasons.append(f"{name}\tx86_64\t{facts['reason']}\n")
        if facts["tid"]:
            history.append(transaction(facts["tid"], facts["user"], (name, facts["action"])))

    def dnf5(argv: list[str]) -> RunResult:
        if argv[1:3] == ["repoquery", "--installed"]:
            return RunResult(0, "".join(reasons).encode(), b"")
        assert argv[1:3] == ["history", "info"] and argv[-1] == "--json", argv
        return RunResult(0, json.dumps(history[::-1]).encode(), b"")

    fake_runner.script("dnf5", dnf5)
    return database


def transaction(number: int, user: int, *rows: tuple[str, str]) -> dict[str, Any]:
    return {"id": number, "user_id": user, "status": "Ok", "packages": [
        {"nevra": f"{name}-0:2.0-1.x86_64", "action": action, "reason": "User",
         "repository": "a1b2c3"} for name, action in rows]}


def rpms(ctx: Context, database: Any) -> list[tuple[str, str | None, str]]:
    apps = search(ctx, database)
    assert all(app.kind == "rpm" and app.path is None and not app.refusal for app in apps)
    return [(app.name, app.version, app.detail) for app in apps]


def test_a_package_that_the_user_added(ctx: Context, system: Path, fake_runner: Any) -> None:
    database = packages(system, fake_runner, chrome={"vendor": "Google LLC"},
                        tool={"reason": "External User", "vendor": None})
    assert rpms(ctx, database) == [("Chrome", "2.0", "Google LLC"),
                                   ("Tool", "2.0", "Unknown vendor")]
    argvs = fake_runner.argvs("dnf5")
    assert [argv[1] for argv in argvs] == ["repoquery", "history"]    # the history once


@pytest.mark.parametrize("facts", [
    {"vendor": FEDORA}, {"reason": "Dependency"}, {"reason": "Group"},
    {"reason": "Weak Dependency"}, {"lines": ["NoDisplay=true"]},
    {"tid": 2, "user": 0},              # part of the image, from a repository with a random name
    {"tid": None},                      # not in the history
    {"action": "Upgrade"},              # older than the history
], ids=str)
def test_packages_that_are_not_shown(
        ctx: Context, system: Path, fake_runner: Any, facts: dict[str, Any]) -> None:
    assert rpms(ctx, packages(system, fake_runner, chrome=facts, other={})) == [
        ("Other", "2.0", "ACME")]


def test_a_package_added_later_by_root_is_shown(
        ctx: Context, system: Path, fake_runner: Any) -> None:
    assert len(rpms(ctx, packages(system, fake_runner, telegram={"tid": 126, "user": 0}))) == 1


@pytest.mark.parametrize("user", [0, 2**32 - 1], ids=["root", "nobody known"])
def test_without_a_normal_user_everything_is_the_setup(
        ctx: Context, system: Path, fake_runner: Any, user: int) -> None:
    assert rpms(ctx, packages(system, fake_runner, setup=False, chrome={"user": user})) == []


def test_a_package_without_a_launcher_is_not_shown(
        ctx: Context, system: Path, fake_runner: Any) -> None:
    database = packages(system, fake_runner, chrome={})
    (system / "usr/share/applications/chrome.desktop").unlink()
    assert rpms(ctx, database) == [] and fake_runner.argvs("dnf5") == []


def test_several_launchers_show_the_package_name(
        ctx: Context, system: Path, fake_runner: Any) -> None:
    database = packages(system, fake_runner, chrome={})
    second = launcher(system / "usr/share/applications", "second", "chrome", title="Second")
    database.owned[str(second)] = "chrome"
    assert [name for name, _, _ in rpms(ctx, database)] == ["chrome"]


def record(app_id: str, kind: str = "rpm", **changes: Any) -> Record:
    values = dict(schema=1, id=app_id, name=app_id, kind=kind, version="1", state="installed",
                  installed_at="2026-01-01T00:00:00Z", source={}, paths=[], replaced=[],
                  user_overrides={}, mime_types=[], extra={})
    return Record(**values | changes)


def test_a_package_of_this_app_is_not_shown(
        ctx: Context, system: Path, fake_runner: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    database = packages(system, fake_runner, chrome={}, other={})
    mine = record("rpm-chrome", extra={"name": "chrome", "arch": "x86_64"})
    monkeypatch.setattr(ctx.records, "list", lambda: [mine])
    assert rpms(ctx, database) == [("Other", "2.0", "ACME")]


@pytest.mark.parametrize("reply", [
    RunError("dnf5 timed out"), RunResult(1, b"", b"no"), RunResult(0, b"not json", b""),
    RunResult(0, b"{}", b""), RunResult(0, b"[]", b""), RunResult(0, b'[{"id": 1}]', b"")])
@pytest.mark.parametrize("command", ["repoquery", "history"])
def test_an_unclear_answer_lists_no_packages_and_keeps_the_rest(
        ctx: Context, system: Path, fake_runner: Any, reply: Any, command: str) -> None:
    folder = put(ctx.paths.opt / "one" / "one").parent
    database = packages(system, fake_runner, chrome={})
    [good] = fake_runner._replies["dnf5"]

    def dnf5(argv: list[str]) -> RunResult:
        if argv[1] != command:
            return good(argv)
        if isinstance(reply, RunError):
            raise reply
        return reply

    fake_runner.script("dnf5", dnf5)
    assert paths_of(search(ctx, database)) == [folder]


# Launchers of the same app

OLD = {
    "starts-it": dict(command="{file}"),
    "starts-it-through-env": dict(command="env A=1 {file} %U"),
    "starts-it-through-a-link": dict(command="{link}"),
    "wm-class": dict(lines=["StartupWMClass=DemoWM"]),
    "app": dict(),      # the bundled launcher's file name
    "name": dict(title="Demo App 2"),
}


def old_launcher(ctx: Context, made: Path, name: str, folder: Path | None = None) -> Path:
    facts = OLD[name]
    link = ctx.paths.home / "link"
    if not link.is_symlink():
        link.symlink_to(made)
    other = put(ctx.paths.home / "vendor" / "tool")
    return launcher(folder or ctx.paths.launchers, name,
                    facts.get("command", str(other)).format(file=made, link=link),
                    *facts.get("lines", []), title=facts.get("title", "Tool"))




@pytest.mark.parametrize("name", OLD)
@pytest.mark.parametrize("place", ["launchers", "desktop"])
def test_each_sign_of_the_same_app(ctx: Context, name: str, place: str) -> None:
    made = build(ctx)
    plan = inspect(ctx, made)
    file = old_launcher(ctx, made, name, getattr(ctx.paths, place))
    if name == "app":
        file = file.rename(file.with_name(plan.extra["_launcher_name"]))
    plan = inspect(ctx, made)
    assert plan.old_launchers == [file] and plan.trash_old_launchers is False


def test_launchers_that_are_never_listed(ctx: Context, tmp_path: Path) -> None:
    made = build(ctx)
    launchers = ctx.paths.launchers
    launcher(launchers, "unrelated", "/usr/bin/true")
    launcher(launchers, "of-this-app", made, "X-AppInstaller-Id=other")
    outside = launcher(tmp_path, "outside", made)
    (launchers / "link.desktop").symlink_to(outside)
    launcher(launchers / "deeper", "deep", made)
    recorded = launcher(launchers, "recorded", made)
    ctx.records.list = lambda: [record("other", "appimage", paths=[RecordedPath(
        "~/" + str(recorded.relative_to(ctx.paths.home)), "file", None)])]
    launcher(launchers, "demo-app", made)       # the path of the new launcher itself
    assert same_app_launchers(inspect(ctx, made), ctx) == []


def test_names_without_letters_are_not_the_same_app(ctx: Context) -> None:
    made = build(ctx, desktop=DESKTOP.replace("Name=Demo App", "Name=демо"))
    launcher(ctx.paths.launchers, "other", "/usr/bin/true", title="другое")
    plan = inspect(ctx, made)
    assert plan.app_id == "app" and plan.old_launchers == []


def test_an_archive_lists_old_launchers_too(ctx: Context) -> None:
    ctx.paths.downloads.mkdir()
    made = b.make_tar(ctx.paths.downloads, b.BLENDER, "gz", name="blender-5.3.1.tar.gz")
    by_name = launcher(ctx.paths.launchers, "old", "/usr/bin/true", title="Blender")
    by_file = launcher(ctx.paths.desktop, "blender", "/usr/bin/true")
    archive = ArchiveHandler()
    plan = archive.inspect(made, ctx, Steps())
    # The one on the Desktop has the name of the new Desktop copy, which replaces it.
    assert plan.old_launchers == [by_name] and by_file in [p.path for p in plan.paths]
    assert plan.extra["_launcher_name"] == "blender.desktop"
    plan.trash_old_launchers = True
    archive.install(plan, ctx, Steps())
    assert not by_name.exists()


def test_an_old_launcher_goes_to_the_trash_only_with_the_tick(
        ctx: Context, trash: Path) -> None:
    made = build(ctx)
    file = old_launcher(ctx, made, "wm-class")
    program = ctx.paths.home / "vendor" / "tool"
    before = snapshot(ctx.paths.home / "vendor")
    install(ctx, made)
    assert file.exists() and program.exists()

    plan = inspect(ctx, made)
    plan.trash_old_launchers = True
    later = launcher(ctx.paths.launchers, "later", made)    # not in the list that was shown
    done = handler.install(plan, ctx, Steps())
    assert not file.exists() and later.exists()
    assert any("wm-class.desktop" in item.name for item in trash.iterdir())
    assert snapshot(ctx.paths.home / "vendor") == before and made.exists()
    assert done.replaced == ["~/.local/share/applications/wm-class.desktop"]


def test_a_launcher_that_no_longer_matches_stays(ctx: Context) -> None:
    made = build(ctx)
    file = old_launcher(ctx, made, "name")
    plan = inspect(ctx, made)
    plan.trash_old_launchers = True
    launcher(ctx.paths.launchers, "name", "/usr/bin/true", title="Something else")
    handler.install(plan, ctx, Steps())
    assert file.exists()


def test_a_failed_install_puts_old_launchers_back(
        ctx: Context, fake_runner: Any, trash: Path) -> None:
    made = build(ctx)
    old_launcher(ctx, made, "name")
    plan = inspect(ctx, made)
    plan.trash_old_launchers = True
    before = snapshot(ctx.paths.home)
    seen = []

    def refuse(argv: list[str]) -> RunResult:
        seen.append((ctx.paths.launchers / "name.desktop").exists())
        return RunResult(1, b"error: bad", b"")

    fake_runner.script("desktop-file-validate", refuse)
    with pytest.raises(InstallError, match="not valid"):
        handler.install(plan, ctx, Steps())
    assert seen == [False]      # it had been set aside
    after = snapshot(ctx.paths.home)
    assert {k: v for k, v in after.items() if "app-installer" not in k} == {
        k: v for k, v in before.items() if "app-installer" not in k}
    assert list(trash.iterdir()) == []


# What refers to a file

NAME = "My 100% App.AppImage"


@pytest.fixture
def old(ctx: Context) -> Path:
    return put(ctx.paths.downloads / NAME, b"the old file")


@pytest.mark.parametrize("place, text", [
    ("{data}/applications/a.desktop", '[Desktop Entry]\nExec="{file}" %U\n'),
    ("{data}/applications/deep/a.desktop", '[Desktop Entry]\nExec="{file}" %U\n'),
    ("{data}/applications/a.desktop", '[Desktop Entry]\nNoDisplay=true\nExec="{file}"\n'),
    ("{data}/applications/a.desktop", '[Desktop Entry]\nHidden=true\nExec=env A=1 "{file}"\n'),
    ("{data}/applications/a.desktop",
     "[Desktop Entry]\nExec=sh -c \"exec '$HOME/Downloads/My 100%% App.AppImage'\"\n"),
    ("{home}/Desktop/a.desktop", '[Desktop Entry]\nTryExec={file}\nExec=x\n'),
    ("{home}/.config/autostart/a.desktop", '[Desktop Entry]\nExec="{file}"\n'),
    ("{home}/.config/systemd/user/a.service", '[Service]\nExecStart="%h/Downloads/My 100%% App.AppImage"\n'),
    ("{home}/.config/systemd/user/a.service",
     "[Service]\nExecStart=%h/Downloads/My\\x20100%%\\x20App.AppImage\n"),
    ("{home}/.config/systemd/user/a.service.d/x.conf", '[Service]\nExecStart=-"{file}"\n'),
    ("{data}/systemd/user/a.service", '[Service]\nExecStart="{file}"\n'),
    ("{data}/applications/a.desktop",
     "[Desktop Entry]\nType=Link\nURL=file:///x/My%20100%25%20App.AppImage\n"),
    # Started by a link with another name.
    ("{data}/applications/a.desktop", "[Desktop Entry]\nExec={home}/link %U\n"),
    ("{data}/applications/a.desktop", "[Desktop Entry]\nExec=sh -c \"exec ~/link\"\n"),
    ("{data}/applications/a.desktop", "[Desktop Entry]\nExec=./link\nPath={home}\n"),
    ("{home}/.config/systemd/user/a.service", "[Service]\nExecStart=-%h/link --x\n"),
    ("{home}/.config/autostart/a.desktop", "[Desktop Entry]\nExec=short\n"),
])
def test_what_refers_to_the_old_file(ctx: Context, old: Path, place: str, text: str) -> None:
    home = ctx.paths.home
    (home / "link").symlink_to(old)
    (home / ".local/bin").mkdir(parents=True)
    short = home / ".local/bin/short"       # counts itself, as a command
    short.symlink_to(old)
    values = {"home": home, "data": home / ".local/share", "file": old}
    assert references(old, ctx) == [short]
    entry = put(Path(place.format(**values)), text.format(**values).encode(), 0o644)
    assert references(old, ctx) == [entry, short]
    with pytest.raises(SafetyError, match="still refer to it"):
        trash_original(old, digest(old), ctx)
    assert old.exists()


@pytest.mark.parametrize("kind", ["dangling", "huge", "closed", "pipe"])
def test_an_entry_that_cannot_be_read_counts(ctx: Context, old: Path, kind: str) -> None:
    entry = ctx.paths.launchers / "a.desktop"
    entry.parent.mkdir(parents=True)
    if kind == "dangling":
        entry.symlink_to("nothing")
    elif kind == "pipe":
        os.mkfifo(entry)
    else:
        put(entry, b"x" * (found.MAX_ENTRY_BYTES + 1) if kind == "huge" else b"",
            0 if kind == "closed" else 0o644)
    assert references(old, ctx) == [entry]


def test_a_folder_that_cannot_be_read_counts(ctx: Context, old: Path) -> None:
    folder = ctx.paths.config_home / "autostart"
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        assert references(old, ctx) == [folder]
    finally:
        folder.chmod(0o755)


def test_what_does_not_refer_to_it(ctx: Context, old: Path) -> None:
    launcher(ctx.paths.launchers, "a", "/usr/bin/true %U")
    units = ctx.paths.config_home / "systemd/user"
    units.mkdir(parents=True)
    (units / "masked.service").symlink_to("/dev/null")
    put(ctx.paths.desktop / "notes.txt", NAME.encode())
    assert references(old, ctx) == []


def test_only_the_unchanged_new_launcher_is_left_out(ctx: Context) -> None:
    made = build(ctx, name="demo-app.AppImage")     # the name that the managed copy has too
    install(ctx, made)
    assert references(made, ctx) == []
    new = ctx.paths.launchers / "demo-app.desktop"
    new.write_text(new.read_text() + f"\n# {made}\n")
    assert references(made, ctx) == [new]


# The old file

def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def refuse(old: Path, ctx: Context, match: str, sha256: str | None = None) -> None:
    sha256 = sha256 or digest(old)
    before = snapshot(ctx.paths.home)
    for function in (safety.check_original, trash_original):
        with pytest.raises(SafetyError, match=match):
            function(old, sha256, ctx)
    assert snapshot(ctx.paths.home) == before


@pytest.mark.parametrize("folder", ["applications", "downloads", "desktop"])
def test_the_old_file_goes_to_the_trash(ctx: Context, trash: Path, folder: str) -> None:
    old = put(getattr(ctx.paths, folder) / NAME, b"the old file")
    neighbour = put(old.with_name("neighbour"))
    safety.check_original(old, digest(old), ctx)
    assert old.exists()
    trash_original(old, digest(old), ctx)
    assert not old.exists() and neighbour.exists()
    assert [item.read_bytes() for item in trash.iterdir()] == [b"the old file"]


def test_a_downloads_folder_behind_a_link(ctx: Context, tmp_path: Path) -> None:
    real = tmp_path / "disk"
    old = put(real / NAME, b"the old file")
    ctx.paths.downloads.symlink_to(real)
    trash_original(old, digest(old), ctx)
    assert not old.exists()


@pytest.mark.parametrize("place", ["Downloads/deeper", ".", ".local/opt", "Documents"])
def test_not_outside_the_three_folders(ctx: Context, place: str) -> None:
    refuse(put(ctx.paths.home / place / NAME), ctx, "not directly in")


def test_not_a_link_a_folder_or_a_pipe(ctx: Context, old: Path) -> None:
    link = ctx.paths.downloads / "link"
    link.symlink_to(old)
    refuse(link, ctx, "symlink")
    folder = put(ctx.paths.downloads / "folder" / "x").parent
    refuse(folder, ctx, "not a regular file", "0" * 64)
    pipe = ctx.paths.downloads / "pipe"
    os.mkfifo(pipe)
    refuse(pipe, ctx, "not a regular file", "0" * 64)


def test_not_a_missing_file(ctx: Context) -> None:
    refuse(ctx.paths.downloads / "gone", ctx, "cannot be read", "0" * 64)


def test_not_with_another_hash(ctx: Context, old: Path) -> None:
    refuse(old, ctx, "was changed", "0" * 64)


@pytest.mark.parametrize("suffix", [".home", ".config"])
def test_not_with_portable_settings(ctx: Context, old: Path, suffix: str) -> None:
    Path(f"{old}{suffix}").mkdir()
    refuse(old, ctx, suffix)


def test_not_while_it_runs(ctx: Context, old: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "running_from", lambda path: path == old)
    refuse(old, ctx, "is running")


def test_not_a_file_that_already_had_the_managed_name(ctx: Context) -> None:
    made = build(ctx)
    managed = put(ctx.paths.applications / "demo-app.AppImage", made.read_bytes())
    sha256 = digest(managed)
    install(ctx, managed)
    assert digest(managed) == sha256
    refuse(managed, ctx, "belongs to an installed app")


def test_not_when_it_changes_during_the_checks(
        ctx: Context, old: Path, monkeypatch: pytest.MonkeyPatch, trash: Path) -> None:
    sha256 = digest(old)

    def swap(path: Path) -> bool:
        old.unlink()
        put(old, b"another file")
        return False

    monkeypatch.setattr(common, "running_from", swap)
    with pytest.raises(SafetyError, match="was changed"):
        trash_original(old, sha256, ctx)
    assert old.read_bytes() == b"another file" and list(trash.iterdir()) == []


@pytest.mark.parametrize("reply", [
    RunResult(1, b"", b"no trash here"), RunError("gio timed out"), RunResult(0, b"", b"")])
def test_without_a_trash_the_file_stays(
        ctx: Context, old: Path, fake_runner: Any, reply: Any) -> None:
    fake_runner.script("gio", reply)
    before = snapshot(ctx.paths.home)
    with pytest.raises(TrashFailed):
        trash_original(old, digest(old), ctx)
    assert snapshot(ctx.paths.home) == before
    assert fake_runner.argvs("gio") == [["/usr/bin/gio", "trash", "--", str(old)]]


def test_a_found_folder_cannot_reach_the_trash(ctx: Context, trash: Path) -> None:
    folder = put(ctx.paths.downloads / "tool" / "tool").parent
    assert paths_of(search(ctx)) == [folder]
    refuse(folder, ctx, "not a regular file", "0" * 64)
    refuse(folder / "tool", ctx, "not directly in")
    # Nor does the module know a function that trashes or deletes.
    names = set(vars(found))
    assert not {name for name in names if "trash" in name or "delete" in name}
    assert list(trash.iterdir()) == []


@pytest.mark.parametrize("place, text", [
    ("{data}/applications/a.desktop",
     "[Desktop Entry]\nExec=sh -c \"exec ~/Downloads/My*.AppImage\"\n"),
    ("{home}/.config/systemd/user/a.service",
     "[Service]\nExecStart=/bin/sh -c 'exec %h/Downloads/My?100*'\n"),
])
def test_a_pattern_that_fits_refers_to_it(ctx: Context, old: Path, place: str, text: str) -> None:
    home = ctx.paths.home
    entry = put(Path(place.format(home=home, data=home / ".local/share")), text.encode(), 0o644)
    assert references(old, ctx) == [entry]


def test_patterns_that_do_not_fit(ctx: Context, old: Path) -> None:
    launcher(ctx.paths.launchers, "a", "sh -c \"exec ~/Downloads/Other*.AppImage\"",
             "MimeType=*;")
    put(ctx.paths.config_home / "systemd/user/a.timer", b"[Timer]\nOnCalendar=*-*-* *\n", 0o644)
    assert references(old, ctx) == []


def test_a_linked_folder_of_launchers_counts(ctx: Context, old: Path, tmp_path: Path) -> None:
    """The desktop reads what is in it, so the old file may be started from there."""
    launcher(tmp_path / "elsewhere", "a", f'"{old}"')
    ctx.paths.launchers.mkdir(parents=True)
    link = ctx.paths.launchers / "more"
    link.symlink_to(tmp_path / "elsewhere")
    assert references(old, ctx) == [link]


def test_a_command_that_is_a_link_counts(ctx: Context, old: Path) -> None:
    commands = ctx.paths.home / ".local/bin"
    put(commands / "script", b"#!/bin/sh\n")
    (commands / "other").symlink_to("/usr/bin/true")
    assert references(old, ctx) == []
    (commands / "demo").symlink_to(old)
    assert references(old, ctx) == [commands / "demo"]
    commands.chmod(0)
    try:
        assert references(old, ctx) == [commands]
    finally:
        commands.chmod(0o755)


@pytest.mark.parametrize("command, lines", [
    ("/usr/bin/flatpak run org.demo", []), ("/usr/bin/chrome --app-id=abc", []),
    ("/usr/bin/other", ["NoDisplay=true"]), ("/usr/bin/other", ["Hidden=true"]), ("", []),
])
def test_a_shared_name_is_not_enough(ctx: Context, command: str, lines: list[str]) -> None:
    """A web app, one of another app manager, or an entry that is in no menu."""
    made = build(ctx)
    launcher(ctx.paths.launchers, "x", command, "StartupWMClass=DemoWM", *lines, title="Demo App")
    assert inspect(ctx, made).old_launchers == []


def test_a_hidden_launcher_of_the_same_file_is_listed(ctx: Context) -> None:
    made = build(ctx)
    file = launcher(ctx.paths.launchers, "x", made, "NoDisplay=true")
    assert inspect(ctx, made).old_launchers == [file]


def test_the_window_class_of_a_framework_says_nothing(ctx: Context) -> None:
    made = build(ctx, desktop=DESKTOP.replace("DemoWM", "Electron"))
    launcher(ctx.paths.launchers, "x", "/usr/bin/other", "StartupWMClass=Electron")
    assert inspect(ctx, made).old_launchers == []


def test_a_link_to_a_folder_outside_is_not_searched(ctx: Context) -> None:
    put(ctx.paths.home / "code/proj/tool")
    ctx.paths.downloads.mkdir()
    (ctx.paths.downloads / "link").symlink_to(ctx.paths.home / "code/proj")
    assert search(ctx) == []


def test_packages_that_cannot_be_read_are_reported(
        ctx: Context, system: Path, fake_runner: Any, caplog: pytest.LogCaptureFixture) -> None:
    database = packages(system, fake_runner, chrome={})
    failed: list[str] = []
    assert len(find_apps(ctx, database, Steps(), failed)) == 1 and failed == []
    fake_runner.script("dnf5", RunError("dnf5 timed out"))
    assert find_apps(ctx, database, Steps(), failed) == [] and failed == ["rpm"]
    assert any(r.levelname == "WARNING" and "timed out" in r.getMessage() for r in caplog.records)
