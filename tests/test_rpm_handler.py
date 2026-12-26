"""RpmHandler with a fake package manager and the real record store.

The fake world keeps an rpm database and a package history the way dnf5 and rpm do,
so that ownership and "what is really installed" are decided by the handler alone.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app_installer.detect import sniff
from app_installer.handlers import rpm as rpm_module
from app_installer.handlers.base import (
    Cancelled, Context, HistoryUnclear, InstallError, PreviewFailed, RemovalRefused, RpmBuild,
    RpmChange, RpmDetails, RpmStatus, Unfinished,
)
from app_installer.handlers.rpm import (
    RpmHandler, UnsupportedRpmHandler, mentioned_by_process, rpm_app_id, system_rpm_handler,
)
from app_installer.handlers.rpm_backend import CommandFailed
from app_installer.handlers.rpm_inspect import RpmFile, RpmInfo
from app_installer.model import Plan, Record, record_from_json, record_to_json
from app_installer.paths import Paths
from app_installer.records import FileRecordStore, Unconfirmed, UnusableJournal, locked

PROJECT = Path(__file__).resolve().parent.parent


def build(name: str = "demo", version: str = "2.0", arch: str = "x86_64", *,
          header: str | None = None, epoch: int = 0) -> RpmBuild:
    return RpmBuild(name, epoch, version, "1", arch,
                    header or f"hash-{name}-{version}-{arch}")


def evr(item: RpmBuild) -> str:
    return f"{item.epoch}:{item.version}-{item.release}"


def row(action: Any, item: RpmBuild, repo: str = "updates",
        *replaces: RpmBuild) -> RpmChange:
    return RpmChange(action, item.name, evr(item), item.arch, repo,
                     tuple((old.name, evr(old), old.arch) for old in replaces))


class World:
    """Database and backend in one: what is installed, and who added it."""

    def __init__(self) -> None:
        self.installed: list[RpmBuild] = []
        self.history: dict[int, str | None] = {}    # install transaction -> proof
        self.replacing: set[int] = set()            # transactions that replaced a build
        self.updated_from: dict[int, int] = {}      # by updates outside the app
        self.unclear = False                        # the history cannot be read now
        self.unfinished = False                     # the last update has no end
        self.vendor: str | None = "ACME"            # of what is installed
        self.ghosts: tuple[str, ...] = ()
        self.file = build()                         # the package in the dropped file
        self.info: dict[str, Any] = {}
        self.signature = "trusted"
        self.extra_rows: list[RpmChange] = []
        self.dropped_row: RpmChange | None = None
        self.protected_names = frozenset({"glibc"})
        self.owned_paths: set[str] = set()
        self.own_files: set[str] = set()            # of the installed builds of demo
        self.looked_up: list[str] = []
        self.calls: list[str] = []
        self.install_args: dict[str, Any] = {}
        self.staged: dict[str, Any] = {}
        self.on_install: Callable[[World], None] = World.do_install
        self.on_remove: Callable[[World, RpmBuild], None] = World.do_remove
        self.on_preview: Callable[[int], None] | None = None
        self.refusal: RemovalRefused | None = None
        self.unreadable = False
        self.locked_during: list[bool] = []
        self.headers_read: list[Path] = []
        self.previewed: list[Path] = []
        self.paths: Paths | None = None
        self._tid = 100

    # Acting on the world

    def add(self, item: RpmBuild, proof: str | None = None) -> RpmBuild:
        self._tid += 1
        item = dataclasses.replace(item, install_tid=self._tid)
        self.history[self._tid] = proof
        self.installed.append(item)
        return item

    def update(self, item: RpmBuild) -> RpmBuild:
        """What a system update does."""
        [old] = self.builds(item.name)
        self.drop(item.name)
        new = self.add(item)
        self.updated_from[new.install_tid] = old.install_tid
        return new

    def drop(self, name: str) -> None:
        self.installed = [b for b in self.installed if b.name != name]

    def do_install(self) -> None:
        replaced = self.builds(self.file.name)
        self.drop(self.file.name)
        self.add(self.file, self.install_args["proof"])
        if replaced:
            self.replacing.add(self._tid)

    def do_remove(self, item: RpmBuild) -> None:
        self.installed.remove(item)

    def note_lock(self) -> None:
        assert self.paths is not None
        try:
            with locked(self.paths, wait=0):
                self.locked_during.append(False)
        except InstallError:
            self.locked_during.append(True)

    # Reading the file

    def header(self, path: Path) -> RpmInfo:
        self.headers_read.append(path)
        values = dict(build=self.file, vendor="ACME", summary="A demo", license="MIT",
                      size=1000, files=(), has_scripts=False, is_source=False)
        return RpmInfo(**{**values, **self.info})

    def signature_of(self, path: Path, ctx: Context) -> Any:
        self.calls.append("signature")
        return self.signature

    # RpmDatabase

    def builds(self, name: str) -> list[RpmBuild]:
        if self.unreadable:
            raise InstallError("The rpm database cannot be read.")
        return [b for b in self.installed if b.name == name]

    def snapshot(self) -> frozenset[RpmBuild]:
        if self.unreadable:
            raise InstallError("The rpm database cannot be read.")
        return frozenset(self.installed)

    def details(self, item: RpmBuild) -> RpmDetails:
        assert item in self.installed
        return RpmDetails(self.vendor, self.ghosts)

    def owners(self, path: str) -> list[str]:
        self.looked_up.append(path)
        return ["owner"] if path in self.owned_paths | self.own_files else []

    def files(self, name: str) -> frozenset[str]:
        if self.unreadable:
            raise InstallError("The rpm database cannot be read.")
        return frozenset(self.own_files if self.builds(name) else ())

    # RpmBackend

    def protected(self, ctx: Context) -> frozenset[str]:
        return self.protected_names

    def preview_install(self, rpm: Path, *, reinstall: bool, ctx: Context) -> list[RpmChange]:
        self.calls.append("preview")
        self.previewed.append(rpm)
        if self.on_preview:
            self.on_preview(self.calls.count("preview"))
        if self.dropped_row is not None:
            return [self.dropped_row, *self.extra_rows]
        old = [b for b in self.installed if b.name == self.file.name]
        if reinstall:
            action = "reinstall"
        elif not old:
            action = "install"
        else:
            action = "downgrade" if old[0].version > self.file.version else "upgrade"
        return [row(action, self.file, "@commandline", *old), *self.extra_rows]

    def install(self, rpm: Path, *, reinstall: bool, require_signature: bool,
                proof: str | None, ctx: Context, progress: Any,
                upgrade: bool = False) -> None:
        self.calls.append("install")
        self.install_args = dict(reinstall=reinstall, require_signature=require_signature,
                                 proof=proof, upgrade=upgrade)
        self.staged = dict(path=rpm, mode=rpm.stat().st_mode & 0o777, data=rpm.read_bytes(),
                           folder=rpm.parent.stat().st_mode & 0o777,
                           privileged=is_privileged(progress))
        self.note_lock()
        self.on_install(self)

    def trace(self, item: RpmBuild, recorded: RpmBuild, proof: Any, ctx: Context, *,
              fresh: bool, seen_tids: Any = ()) -> Any:
        self.calls.append("trace")
        if self.unclear:
            raise HistoryUnclear("An update is still running.")
        chain = [item.install_tid]
        while chain[-1] in self.updated_from:
            chain.append(self.updated_from[chain[-1]])
        if (proof is None or self.history.get(chain[-1]) != proof
                or fresh and chain[-1] in self.replacing or not set(seen_tids) <= set(chain)
                or len(chain) == 1 and item != recorded):
            raise RemovalRefused("The history does not fit.")
        if self.unfinished:
            raise Unfinished("An update was interrupted.")
        return "ours" if len(chain) == 1 else "updated"

    def check_remove(self, item: RpmBuild, ctx: Context) -> None:
        self.calls.append("check_remove")
        if self.refusal:
            raise self.refusal

    def remove(self, item: RpmBuild, ctx: Context, progress: Any) -> None:
        self.calls.append("remove")
        assert is_privileged(progress)
        self.note_lock()
        self.on_remove(self, item)


def is_privileged(progress: Any) -> bool:
    if isinstance(progress, FakeProgress):
        return progress.is_privileged
    return progress._thread.privileged    # the worker's own, in test_ui_rpm.py


class FakeProgress:
    def __init__(self) -> None:
        self.is_privileged = False
        self.cancel = False

    def step(self, text: str, fraction: float | None = None) -> None:
        pass

    def cancelled(self) -> bool:
        return self.cancel

    def privileged(self) -> None:
        if self.cancel:
            raise Cancelled()
        self.is_privileged = True


@pytest.fixture
def world(paths: Paths) -> World:
    made = World()
    made.paths = paths
    return made


@pytest.fixture
def handler(world: World) -> RpmHandler:
    return RpmHandler(world.header, world.signature_of, world, world)


@pytest.fixture
def record_store(paths: Paths, fake_runner: Any, handler: RpmHandler) -> FileRecordStore:
    return FileRecordStore(paths, fake_runner, handler.recover)


@pytest.fixture
def progress() -> FakeProgress:
    return FakeProgress()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "demo.rpm"
    path.write_bytes(b"\xed\xab\xee\xdb" + b"payload" * 100)
    return path


@pytest.fixture
def inspect(handler, ctx, progress, source) -> Callable[[], Plan]:
    return lambda: handler.inspect(source, ctx, progress)


@pytest.fixture
def install(handler, ctx, inspect) -> Callable[[], Record]:
    def run() -> Record:
        plan = inspect()
        assert plan.blockers == []
        return handler.install(plan, ctx, FakeProgress())
    return run


APP_ID = rpm_app_id("demo", "x86_64")


def folder_entry(path: Path, **values: Any) -> RpmFile:
    """A folder in a package that has the owner and mode of the existing one."""
    there = path.stat() if path.is_dir() else path.parent.stat()
    same = dict(mode=there.st_mode & 0o7777, user=path.parent.owner(), group=path.parent.group())
    return RpmFile(str(path), True, False, **{**same, **values})


def codes(plan: Plan) -> list[str]:
    return [b.code for b in plan.blockers]


def warned(plan: Plan) -> list[str]:
    return [w.code for w in plan.warnings]


def leftovers(paths: Paths) -> list[Path]:
    return list(paths.opt.glob(".staging-*")) if paths.opt.exists() else []


def fail(code: int | None = 1, text: str = "it broke") -> Callable[[World], None]:
    def action(world: World, *_: Any) -> None:
        raise CommandFailed(text, code)
    return action


def dismiss(world: World, *_: Any) -> None:
    raise Cancelled("The password prompt was dismissed.")


def nothing(world: World, *_: Any) -> None:
    pass


def edit_record(paths: Paths, record: Record, **extra: Any) -> None:
    changed = dataclasses.replace(record, extra={**record.extra, **extra})
    (paths.records / f"{record.id}.json").write_text(record_to_json(changed))


# The app id

def test_app_id() -> None:
    assert rpm_app_id("demo", "x86_64").startswith("rpm-demo-")
    assert rpm_app_id("demo", "x86_64") != rpm_app_id("demo", "i686")
    assert rpm_app_id("a.b", "noarch") != rpm_app_id("a-b", "noarch")    # same slug
    long = rpm_app_id("Libre_Office++" * 9, "noarch")
    assert long.startswith("rpm-libre-office-") and len(long) == 4 + 30 + 1 + 8
    import hashlib
    assert rpm_app_id("Demo", "noarch") == (
        "rpm-demo-" + hashlib.sha256(b"Demo.noarch").hexdigest()[:8])


# Inspect

def test_plan_of_a_new_package(inspect, world, source) -> None:
    dependency = build("libdemo", "1.0")
    world.extra_rows = [row("install-dependency", dependency, "fedora")]
    plan = inspect()
    assert (plan.kind, plan.app_id, plan.name, plan.version) == (
        "rpm", APP_ID, "demo", "2.0-1")
    assert (plan.mode, plan.existing_version, plan.blockers, plan.warnings) == (
        "install", None, [], [])
    assert (plan.paths, plan.launcher, plan.mime_types, plan.register_mime,
            plan.desktop_copy, plan.program) == ([], None, [], False, False, None)
    assert plan.extra["owned"] is True and plan.extra["signature"] == "trusted"
    assert len(plan.extra["_changes"]) == 2
    json.dumps(plan.extra)
    assert "install" not in world.calls


@pytest.mark.parametrize("state, blocker, warning", [
    ("trusted", [], []), ("unknown-key", [], ["untrusted-package"]),
    ("unsigned", [], ["untrusted-package"]), ("bad", ["bad-signature"], []),
    ("no-digest", ["no-digest"], []),
])
def test_signature_states(inspect, world, state, blocker, warning) -> None:
    world.signature = state
    plan = inspect()
    assert codes(plan) == blocker and warned(plan) == warning
    assert plan.extra["signature"] == state
    assert ("preview" in world.calls) is (not blocker)    # later steps are skipped


def test_untrusted_warning_names_vendor_and_scripts(inspect, world) -> None:
    world.signature, world.info = "unsigned", {"has_scripts": True}
    text = inspect().warnings[0].message
    assert "ACME" in text and "as root" in text


@pytest.mark.parametrize("info, code", [
    ({"is_source": True}, "source-rpm"),
    ({"build": build(arch="s390x")}, "wrong-arch"),
    ({"build": build(name="-e")}, "bad-name"),
])
def test_header_blockers_end_the_inspection(inspect, world, info, code) -> None:
    world.info = info
    assert codes(inspect()) == [code]
    assert world.calls == []


def test_hostile_text_is_cleaned(inspect, world, ctx) -> None:
    world.info = {"vendor": "AC\u202eME\nroot <b>\udcff", "summary": "x" * 5000}
    plan = inspect()
    assert plan.extra["_vendor"] == "AC\ufffdME\ufffdroot <b>\ufffd"
    assert len(plan.extra["_summary"]) <= 501
    json.dumps(plan.extra).encode()


def test_unreadable_header_and_file(handler, ctx, progress, source, world, tmp_path) -> None:
    with pytest.raises(InstallError, match="cannot be read"):
        handler.inspect(tmp_path / "none.rpm", ctx, progress)
    progress.cancel = True
    with pytest.raises(Cancelled):
        handler.inspect(source, ctx, progress)


def test_unreadable_database_is_a_blocker(inspect, world) -> None:
    world.unreadable = True
    assert codes(inspect()) == ["preview-failed"]


@pytest.mark.parametrize("code", ["cannot-resolve", "preview-failed"])
def test_failed_preview(inspect, world, code) -> None:
    def refuse(_: int) -> None:
        raise PreviewFailed(code, "Problem:\n  nothing provides libx")
    world.on_preview = refuse
    plan = inspect()
    assert codes(plan) == [code] and "libx" in plan.blockers[0].message


def test_preview_must_hold_exactly_the_dropped_package(inspect, world) -> None:
    for wrong in (row("install", world.file, "fedora"),
                  row("install", build("other"), "@commandline"),
                  row("install", build(version="3.0"), "@commandline")):
        world.dropped_row = wrong
        assert codes(inspect()) == ["preview-failed"]
    world.dropped_row = None
    world.extra_rows = [row("install", build("second"), "@commandline")]
    assert codes(inspect()) == ["preview-failed"]


@pytest.mark.parametrize("change", [
    row("remove", build("victim")), row("remove-dependent", build("victim")),
    row("remove-unused", build("victim")),
    row("install", build("new"), "fedora", build("victim")),
])
def test_would_remove(inspect, world, change) -> None:
    world.extra_rows = [change]
    plan = inspect()
    assert codes(plan) == ["would-remove"] and "victim.x86_64" in plan.blockers[0].message


def test_another_arch_that_replaces_the_installed_one(inspect, world) -> None:
    world.add(build(version="1.0"))
    world.file = build(arch="i686")
    plan = inspect()
    assert "would-remove" in codes(plan) and "demo.x86_64" in plan.blockers[0].message


def test_noarch_may_replace_another_arch(inspect, world) -> None:
    world.add(build(version="1.0"))
    world.file = build(arch="noarch")
    assert codes(inspect()) == []


def test_would_downgrade(inspect, world, install) -> None:
    world.extra_rows = [row("downgrade", build("lib", "1.0"), "fedora", build("lib", "2.0"))]
    plan = inspect()
    assert codes(plan) == ["would-downgrade"] and "lib.x86_64" in plan.blockers[0].message

    world.extra_rows = []
    world.add(build(version="3.0"))    # not ours
    plan = inspect()
    assert codes(plan) == ["would-downgrade"] and "newer version" in plan.blockers[0].message


def test_our_own_package_may_be_downgraded(inspect, world, install) -> None:
    install()
    world.file = build(version="1.0")
    plan = inspect()
    assert (codes(plan), plan.mode, plan.existing_version, warned(plan)) == (
        [], "downgrade", "2.0-1", ["downgrade"])


def test_would_overwrite(inspect, world, tmp_path) -> None:
    present = [tmp_path / f"file{n}" for n in range(12)]
    for path in present:
        path.touch()
    owned, ghost, folder = tmp_path / "owned", tmp_path / "ghost", tmp_path / "folder"
    owned.touch(), ghost.touch(), folder.mkdir()
    dangling = tmp_path / "link"
    dangling.symlink_to("nowhere")
    world.owned_paths = {str(owned)}
    fine = [RpmFile(str(owned), False, False), RpmFile(str(ghost), False, True),
            RpmFile(str(folder), True, False), RpmFile(str(tmp_path / "new"), False, False)]
    world.info = {"files": tuple(fine)}
    assert codes(inspect()) == []
    world.info = {"files": (*fine, RpmFile(str(dangling), False, False))}
    assert codes(inspect()) == ["would-overwrite"]
    world.info = {"files": tuple(RpmFile(str(p), False, False) for p in present)}
    [blocker] = inspect().blockers
    assert "Move them away first" in blocker.message and blocker.message.endswith("and 2 more")
    assert blocker.message.count(str(tmp_path)) == 10


def test_a_folder_in_the_package_may_not_replace_a_file(inspect, handler, ctx, world, paths,
                                                        tmp_path) -> None:
    file, dangling, to_file = (tmp_path / name for name in ("file", "dangling", "to_file"))
    folder, to_folder, owned = (tmp_path / name for name in ("folder", "to_folder", "owned"))
    file.touch(), owned.touch(), folder.mkdir()
    dangling.symlink_to("nowhere"), to_file.symlink_to(file), to_folder.symlink_to(folder)
    world.owned_paths = {str(owned)}
    # rpm keeps a folder and a link to a folder, and replaces everything else.
    fine = [folder_entry(path)
            for path in (folder, to_folder, owned, tmp_path / "new")]
    world.info = {"files": tuple(fine)}
    plan = inspect()
    assert codes(plan) == [] and warned(plan) == []
    for path in (file, dangling, to_file):
        world.info = {"files": (*fine, RpmFile(str(path), True, False))}
        [blocker] = inspect().blockers
        assert blocker.code == "would-overwrite" and blocker.message.endswith(f": {path}")

    world.info = {"files": tuple(fine)}
    (tmp_path / "new").touch()    # since the inspection
    refused(handler, plan, ctx, world, paths, "has changed")


def test_folder_that_would_change(inspect, install, world, tmp_path) -> None:
    folder, link, owned, fine = (tmp_path / name for name in ("data", "link", "owned", "fine"))
    for path in (folder, owned, fine):
        path.mkdir()
        path.chmod(0o700)
    link.symlink_to(folder)
    world.owned_paths = {str(owned)}
    same = [folder_entry(fine), folder_entry(folder), folder_entry(link),
            folder_entry(owned, mode=0o777), folder_entry(tmp_path / "new", mode=0o777),
            RpmFile(str(folder), True, True, 0o777)]    # rpm does not touch a %ghost folder
    world.info = {"files": tuple(same)}
    assert warned(inspect()) == []
    for path, change in ((folder, {"mode": 0o777}), (folder, {"mode": 0o1700}),
                         (folder, {"user": "nobody-we-know"}),
                         (folder, {"group": "nobody-we-know"}), (link, {"mode": 0o777})):
        world.info = {"files": (*same, folder_entry(path, **change))}
        plan = inspect()
        assert codes(plan) == [] and warned(plan) == ["changed-folders"]
        entry = world.info["files"][-1]
        assert plan.warnings[0].message.endswith(
            f"change them back: {path} (new owner {entry.user}:{entry.group}, "
            f"new mode {entry.mode:04o})")
    install()    # a warning only


@pytest.fixture
def accounts(monkeypatch, tmp_path) -> Path:
    """Another account's home, and accounts whose home must not count."""
    other = tmp_path / "accounts" / "other"
    other.mkdir(parents=True)
    (tmp_path / "service").mkdir()
    entry = rpm_module.pwd.getpwuid(os.getuid())
    fake = [(1001, str(other)), (65534, "/"), (200, str(tmp_path / "service"))]
    made = [rpm_module.pwd.struct_passwd((*entry[:2], uid, *entry[3:5], home, entry[6]))
            for uid, home in fake]
    monkeypatch.setattr(rpm_module.pwd, "getpwall", lambda: made)
    return other


def test_home_folder_is_not_taken_over(inspect, world, paths, tmp_path, accounts) -> None:
    config = paths.home / ".config"
    config.mkdir(exist_ok=True)
    link = tmp_path / "link"
    link.symlink_to(paths.home)
    for path in (paths.home, config, link, accounts, accounts.parent):
        world.info = {"files": (folder_entry(path, mode=0o1777),)}
        [blocker] = inspect().blockers
        assert blocker.code == "home-folder" and blocker.message.endswith(f": {path}")
        world.info = {"files": (folder_entry(path),)}    # as it is
        assert codes(inspect()) == []
    # A package of the user's own may list it: that changes nothing.
    world.owned_paths = {str(config)}
    world.info = {"files": (folder_entry(config, mode=0o1777),)}
    assert codes(inspect()) == ["home-folder"]


def test_folders_around_the_homes_do_not_block(inspect, world, tmp_path, accounts) -> None:
    world.owned_paths = {"/", "/home", str(accounts.parent)}    # by Fedora's filesystem package
    world.info = {"files": tuple(RpmFile(path, True, False, 0o1777) for path in (
        "/", "/home", str(accounts.parent)))}
    assert codes(inspect()) == []
    world.info = {"files": (folder_entry(tmp_path / "service", mode=0o1777),)}
    plan = inspect()
    assert codes(plan) == [] and warned(plan) == ["changed-folders"]


def test_home_folder_is_checked_again(inspect, handler, ctx, world, paths) -> None:
    config = paths.home / ".config"
    config.mkdir(exist_ok=True)
    world.info = {"files": (folder_entry(config),)}
    plan = inspect()
    assert plan.blockers == []

    def change(count: int) -> None:    # while the last preview runs
        config.chmod(0o711)
    world.on_preview = change
    refused(handler, plan, ctx, world, paths, "home folder")


def test_only_folders_that_would_change_are_looked_up(inspect, world, tmp_path) -> None:
    world.info = {"files": (folder_entry(tmp_path),)}
    inspect()
    assert world.looked_up == []


def test_files_of_the_installed_build_are_not_looked_up(inspect, handler, ctx, world,
                                                        tmp_path) -> None:
    """One lookup per file takes minutes for a package with many files."""
    mine, ghost, alias = (tmp_path / name for name in ("mine", "ghost", "alias"))
    mine.touch(), ghost.touch(), alias.touch()
    world.add(build(version="1.0"))
    world.own_files = {str(mine), str(ghost)}
    world.owned_paths = {str(alias)}            # as through a link: listed under another name
    world.info = {"files": (RpmFile(str(mine), False, False), RpmFile(str(ghost), False, True),
                            RpmFile(str(alias), False, False))}
    plan = inspect()
    assert plan.blockers == [] and world.looked_up == [str(alias)]

    world.own_files.remove(str(mine))           # since the inspection
    with pytest.raises(InstallError, match="would overwrite"):
        handler.install(plan, ctx, FakeProgress())
    assert "install" not in world.calls


def test_link_to_a_folder_that_cannot_be_read(inspect, world, tmp_path) -> None:
    closed, link = tmp_path / "closed", tmp_path / "link"
    (closed / "folder").mkdir(parents=True)
    link.symlink_to(closed / "folder")
    world.info = {"files": (RpmFile(str(link), True, False),)}
    closed.chmod(0)
    try:
        plan = inspect()
    finally:
        closed.chmod(0o700)
    assert codes(plan) == [] and warned(plan) == ["unchecked-files"]


def test_existing_ghost_files(inspect, install, world, tmp_path) -> None:
    present = [tmp_path / f"ghost{n}" for n in range(12)]
    for path in present:
        path.touch()
    owned, folder, link = tmp_path / "owned", tmp_path / "folder", tmp_path / "link"
    owned.touch(), folder.mkdir(), link.symlink_to("nowhere")
    world.owned_paths = {str(owned)}
    fine = [RpmFile(str(owned), False, True), RpmFile(str(tmp_path / "new"), False, True),
            RpmFile(str(folder), True, True), RpmFile(str(folder), False, True)]
    world.info = {"files": tuple(fine)}
    assert warned(inspect()) == []
    world.info = {"files": (*fine, RpmFile(str(link), False, True))}
    [warning] = inspect().warnings
    assert warning.code == "ghost-files" and warning.message.endswith(f": {link}")
    assert "deleted when it is uninstalled" in warning.message

    world.info = {"files": tuple(RpmFile(str(path), False, True) for path in present)}
    [warning] = inspect().warnings
    assert warning.message.endswith("and 2 more")
    install()    # a warning only, and not a reason to stop at the second check


def test_unchecked_files(inspect, world, tmp_path) -> None:
    closed = tmp_path / "closed"
    closed.mkdir(mode=0)
    world.info = {"files": (RpmFile(str(closed / "a\nb"), False, False),)}
    try:
        plan = inspect()
    finally:
        closed.chmod(0o700)
    assert codes(plan) == [] and warned(plan) == ["unchecked-files"]
    assert "\n" not in plan.warnings[0].message


def test_protected_package(inspect, world) -> None:
    world.protected_names = frozenset({"demo"})
    assert codes(inspect()) == ["protected-package"]


def test_replacing_a_protected_package(inspect, world) -> None:
    world.dropped_row = row("install", world.file, "@commandline", build("glibc"))
    plan = inspect()
    assert codes(plan) == ["would-remove", "protected-package"]
    assert "glibc" in plan.blockers[1].message


def test_updates_others(inspect, world) -> None:
    world.extra_rows = [row("upgrade", build("lib", "2.0"), "updates", build("lib", "1.0"))]
    plan = inspect()
    assert codes(plan) == [] and warned(plan) == ["updates-others"]


def test_already_installed(inspect, world) -> None:
    world.add(build())
    assert codes(inspect()) == ["already-installed"]
    assert "preview" not in world.calls


def test_other_arch(inspect, world, install) -> None:
    install()
    world.file = build(arch="i686")
    plan = inspect()
    assert codes(plan) == ["other-arch"] and "x86_64" in plan.blockers[0].message
    world.drop("demo")    # the record alone does not count
    assert codes(inspect()) == []


@pytest.mark.parametrize("change", [
    {"kind": "appimage"}, {"extra": {"name": "other", "arch": "x86_64", "owned": True}},
    {"extra": {"name": "demo", "arch": "i686", "owned": True}},
])
def test_id_conflict(inspect, install, world, paths, change) -> None:
    record = install()
    world.drop("demo")
    clash = dataclasses.replace(record, **change)
    clash.extra.pop("_message", None)
    (paths.records / f"{APP_ID}.json").write_text(record_to_json(clash))
    assert codes(inspect()) == ["id-conflict"]


@pytest.mark.parametrize("version", ["2.0", "3.0"])
def test_unreadable_record_blocks(inspect, install, world, paths, ctx, version) -> None:
    install()
    (paths.records / f"{APP_ID}.json").write_text("{broken")
    world.file = build(version=version)
    [blocker] = inspect().blockers
    assert blocker.code == "unreadable-record" and "cannot be read" in blocker.message
    ctx.records.set_aside(APP_ID)
    plan = inspect()
    if version == "2.0":
        assert "has no record of installing it" in plan.blockers[0].message
    else:
        assert plan.blockers == [] and warned(plan) == ["preinstalled"]


def test_interrupted_install_blocks(inspect, install, world, paths) -> None:
    record = install()
    broken = dataclasses.replace(record, state="installing")
    (paths.records / f"{APP_ID}.json").write_text(record_to_json(broken))
    assert codes(inspect()) == ["interrupted-install"]


# Install

def test_install(install, world, source, paths, ctx) -> None:
    result = install()
    record = ctx.records.get(APP_ID)
    assert record is not None and record.state == "installed" and record.paths == []
    extra = record.extra
    assert {k: extra[k] for k in ("name", "epoch", "version", "release", "arch")} == {
        "name": "demo", "epoch": 0, "version": "2.0", "release": "1", "arch": "x86_64"}
    assert extra["owned"] is True and extra["header_sha256"] == world.file.header_sha256
    assert not any(key.startswith("_") for key in extra)
    assert extra["proof"] == world.install_args["proof"] and extra["fresh"] is True
    assert result.extra["_message"] == "" and result.extra["warnings"] == []
    assert record_from_json(record_to_json(record)) == record

    assert world.staged["data"] == source.read_bytes()
    assert world.staged["path"].name == "package.rpm"
    assert world.previewed == world.headers_read == [source, world.staged["path"]]
    assert (world.staged["mode"], world.staged["folder"]) == (0o400, 0o700)
    assert world.staged["privileged"] and world.locked_during == [True]
    assert world.install_args["require_signature"] and not world.install_args["reinstall"]
    assert not world.install_args["upgrade"]
    assert leftovers(paths) == []


@pytest.mark.parametrize("state", ["unknown-key", "unsigned"])
def test_signature_is_not_required_of_an_untrusted_file(install, world, state) -> None:
    world.signature = state
    install()
    assert world.install_args["require_signature"] is False


def test_plan_with_a_blocker_is_refused(inspect, handler, ctx, world) -> None:
    world.signature = "bad"
    plan = inspect()
    with pytest.raises(InstallError, match="checksum"):
        handler.install(plan, ctx, FakeProgress())
    assert "install" not in world.calls


def refused(handler, plan, ctx, world, paths, match: str) -> None:
    with pytest.raises(InstallError, match=match):
        handler.install(plan, ctx, FakeProgress())
    assert "install" not in world.calls
    assert ctx.records.get(plan.app_id) is None and leftovers(paths) == []


def test_changed_source(inspect, handler, ctx, world, paths, source) -> None:
    plan = inspect()
    source.write_bytes(b"other")
    refused(handler, plan, ctx, world, paths, "changed since")


def test_changed_content_with_the_same_times(inspect, handler, ctx, world, paths,
                                             source) -> None:
    plan = inspect()
    info = source.stat()
    source.write_bytes(b"x" * info.st_size)
    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
    refused(handler, plan, ctx, world, paths, "does not match")


def test_changed_preview(inspect, handler, ctx, world, paths) -> None:
    plan = inspect()
    world.extra_rows = [row("remove", build("victim"))]
    refused(handler, plan, ctx, world, paths, "What would be installed has changed")


def test_changed_row_in_the_preview(inspect, handler, ctx, world, paths) -> None:
    lib = build("lib")
    world.extra_rows = [row("install-dependency", lib, "fedora")]
    plan = inspect()
    assert plan.blockers == []
    world.extra_rows = [row("install-dependency", lib, "fedora", build("victim"))]
    refused(handler, plan, ctx, world, paths, "What would be installed has changed")


def test_installed_packages_changed(inspect, handler, ctx, world, paths) -> None:
    plan = inspect()
    world.dropped_row = row("install", world.file, "@commandline")    # the same preview
    world.add(build(version="1.0"))
    refused(handler, plan, ctx, world, paths, "What would be installed has changed")


def test_file_in_the_way_since_inspect(inspect, handler, ctx, world, paths, tmp_path) -> None:
    world.info = {"files": (RpmFile(str(tmp_path / "way"), False, False),)}
    plan = inspect()
    (tmp_path / "way").touch()
    refused(handler, plan, ctx, world, paths, "has changed")


def test_cancel_just_before_the_password(inspect, handler, ctx, world, paths) -> None:
    plan, progress = inspect(), FakeProgress()

    def cancel(count: int) -> None:
        progress.cancel = True
    world.on_preview = cancel
    with pytest.raises(Cancelled):
        handler.install(plan, ctx, progress)
    assert "install" not in world.calls and ctx.records.get(APP_ID) is None
    assert leftovers(paths) == []


# Truth: the database decides

@pytest.mark.parametrize("action, error, text", [
    (nothing, InstallError, "not installed"), (dismiss, Cancelled, "dismissed"),
    (fail(127, "Administrator rights were not granted."), InstallError, "not granted"),
    (fail(1), InstallError, "it broke"), (fail(None), InstallError, "it broke"),
])
def test_nothing_was_installed(inspect, handler, ctx, world, paths, action, error,
                               text) -> None:
    world.on_install = action
    with pytest.raises(error, match=text) as caught:
        handler.install(inspect(), ctx, FakeProgress())
    assert "makecache" not in str(caught.value)
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


@pytest.mark.parametrize("code, hint", [(1, True), (126, False), (127, False), (None, False)])
def test_makecache_hint_needs_a_download(inspect, handler, ctx, world, code, hint) -> None:
    world.extra_rows = [row("install-dependency", build("lib"), "fedora")]
    world.on_install = fail(code)
    with pytest.raises(InstallError) as caught:
        handler.install(inspect(), ctx, FakeProgress())
    assert ("sudo dnf makecache" in str(caught.value)) is hint


def test_failed_command_but_installed(install, world, ctx) -> None:
    def action(world: World) -> None:
        world.do_install()
        raise CommandFailed("scriptlet failed\nlast line", 1)
    world.on_install = action
    record = install()
    assert "last line" in record.extra["warnings"][0]
    assert ctx.records.get(APP_ID).state == "installed"


@pytest.mark.parametrize("action, error", [(nothing, InstallError), (dismiss, Cancelled)])
def test_other_header_hash(inspect, handler, ctx, world, action, error) -> None:
    def other(world: World) -> None:
        world.add(build(header="other"))
        action(world)
    world.on_install = other
    with pytest.raises(error) as caught:
        handler.install(inspect(), ctx, FakeProgress())
    if error is InstallError:
        assert "not the file you checked" in str(caught.value)
    assert ctx.records.get(APP_ID) is None


def test_unexpected_changes_are_reported(install, world) -> None:
    world.add(build("bystander"))
    world.extra_rows = [row("install-dependency", build("lib"), "fedora")]

    def action(world: World) -> None:
        world.do_install()
        world.add(build("lib"))
        world.add(build("surprise"))
        world.drop("bystander")
    world.on_install = action
    [warning] = install().extra["warnings"]
    assert warning.splitlines() == [
        "Other packages changed at the same time:",
        "bystander-0:2.0-1.x86_64 was removed", "surprise-0:2.0-1.x86_64 was added"]


@pytest.mark.parametrize("action", [nothing, dismiss, fail(1)])
def test_failed_upgrade_keeps_the_previous_record(install, inspect, handler, ctx, world,
                                                  action) -> None:
    install()
    before = ctx.records.get(APP_ID)
    world.file, world.on_install = build(version="3.0"), action
    plan = inspect()
    assert (plan.mode, plan.existing_version) == ("upgrade", "2.0-1")
    with pytest.raises((InstallError, Cancelled)):
        handler.install(plan, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) == before
    assert handler.status(before, ctx) == RpmStatus("ours", "2.0-1")


def test_reinstall(install, inspect, world, ctx) -> None:
    install()
    before = ctx.records.get(APP_ID)
    assert inspect().mode == "repair"
    install()
    assert world.install_args["reinstall"] is True
    after = ctx.records.get(APP_ID)
    assert after.extra["owned"] and after.extra["proof"] != before.extra["proof"]


@pytest.mark.parametrize("action, error", [
    (nothing, InstallError), (dismiss, Cancelled), (fail(1), InstallError)])
def test_failed_reinstall(install, inspect, handler, ctx, world, action, error) -> None:
    install()
    before = ctx.records.get(APP_ID)
    world.on_install = action
    with pytest.raises(error):
        handler.install(inspect(), ctx, FakeProgress())
    assert ctx.records.get(APP_ID) == before
    assert handler.status(before, ctx).state == "ours"


def test_database_unreadable_after_the_install(inspect, handler, ctx, world, paths) -> None:
    def action(world: World) -> None:
        world.do_install()
        world.unreadable = True
    world.on_install = action
    with pytest.raises(Unconfirmed, match="Clean up"):
        handler.install(inspect(), ctx, FakeProgress())
    [record] = ctx.records.interrupted()
    with pytest.raises(InstallError):
        ctx.records.cleanup(record)    # still unreadable: nothing is lost
    world.unreadable = False
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID).state == "installed" and leftovers(paths) == []


def test_database_unreadable_after_a_refused_prompt(inspect, handler, ctx, world) -> None:
    def action(world: World) -> None:
        world.unreadable = True
        dismiss(world)
    world.on_install = action
    with pytest.raises(Cancelled):
        handler.install(inspect(), ctx, FakeProgress())
    assert ctx.records.get(APP_ID) is None


def test_snapshot_fails_after_the_install(install, handler, ctx, world, monkeypatch) -> None:
    calls, real = [], world.snapshot

    def snapshot() -> frozenset[RpmBuild]:
        calls.append(1)
        if len(calls) > 1:
            raise InstallError("unreadable")
        return real()
    monkeypatch.setattr(world, "snapshot", snapshot)
    assert "could not check" in install().extra["warnings"][0]
    assert ctx.records.get(APP_ID).state == "installed"


def test_record_cannot_be_saved(inspect, handler, ctx, world, monkeypatch) -> None:
    store = ctx.records
    real = store._write_record

    def write(record: Record) -> None:
        if record.state == "installed":
            raise InstallError("disk full")
        real(record)
    monkeypatch.setattr(store, "_write_record", write)
    with pytest.raises(Unconfirmed, match="was installed"):
        handler.install(inspect(), ctx, FakeProgress())
    monkeypatch.undo()
    [record] = store.interrupted()
    store.cleanup(record)
    assert store.get(APP_ID).state == "installed"
    assert handler.status(store.get(APP_ID), ctx).state == "ours"


# Ownership

@pytest.mark.parametrize("there", [build(version="1.0"), build(version="1.0", arch="noarch")])
def test_preexisting_package_is_updated_but_never_ours(
        install, inspect, handler, ctx, world, paths, there) -> None:
    world.add(there)
    assert warned(inspect()) == ["preinstalled"]
    result = install()
    assert world.install_args["proof"] is None
    assert "already on your system" in result.extra["_message"]
    assert ctx.records.list() == [] and ctx.records.get(APP_ID) is None

    # A record file made to match does not help: the history has no such proof.
    paths.records.mkdir(parents=True, exist_ok=True)
    clean = {k: v for k, v in result.extra.items() if k not in ("_message", "warnings")}
    forged = dataclasses.replace(result, extra=clean)
    for proof in (None, "app-installer-owned-" + "0" * 32):
        edit_record(paths, forged, owned=True, proof=proof)
        record = ctx.records.get(APP_ID)
        with pytest.raises(RemovalRefused):
            handler.plan_removal(record, ctx, FakeProgress())
        with pytest.raises(RemovalRefused):
            handler.uninstall(record, ctx, FakeProgress())
    assert "remove" not in world.calls and world.builds("demo")


def test_preexisting_other_arch(inspect, world) -> None:
    world.add(build(arch="i686", version="2.0"))
    world.dropped_row = row("install", world.file, "@commandline")    # side by side
    plan = inspect()
    assert plan.extra["owned"] is False and warned(plan) == ["preinstalled"]


def beside(world: World) -> None:
    """dnf5 adds the package and keeps the other build, as for another arch or a kernel."""
    world.dropped_row = row("install", world.file, "@commandline")
    world.on_install = lambda world: world.add(world.file, world.install_args["proof"])


@pytest.mark.parametrize("there", [build(arch="i686"), build(version="1.0")])
def test_installed_beside_another_build(inspect, install, ctx, world, there) -> None:
    world.add(there)
    beside(world)
    [warning] = inspect().warnings
    assert "in addition to it" in warning.message and "update" not in warning.message
    result = install()
    assert result.extra["_message"].startswith("Installed in addition")
    assert not any(key.startswith("_beside") for key in result.extra)
    assert len(world.builds("demo")) == 2 and ctx.records.list() == []


def test_not_installed_beside_our_own_build(ours, inspect, handler, ctx, world) -> None:
    """The app could then follow neither build."""
    world.file = build(version="3.0")
    beside(world)
    plan = inspect()
    assert codes(plan) == ["beside-own"] and "Uninstall the other" in plan.blockers[0].message
    assert handler.status(ours, ctx).state == "ours"

    world.unfinished = True                     # installing a file must still settle this
    assert codes(inspect()) == []


@pytest.mark.parametrize("end", [dismiss, nothing])
def test_installed_by_someone_else_meanwhile(install, ctx, world, end) -> None:
    def action(world: World) -> None:
        world.add(world.file)
        end(world)
    world.on_install = action
    record = install()
    assert "another program" in record.extra["_message"]
    assert ctx.records.list() == [] and ctx.records.get(APP_ID) is None


def other_program_installs_first(world: World) -> None:
    """While the prompt is open, so dnf5 replaces a build that the app did not add."""
    world.add(build(version="1.0"))
    world.do_install()


def test_build_replaced_by_a_fresh_install_is_not_ours(install, ctx, world) -> None:
    world.on_install = other_program_installs_first
    assert "another program" in install().extra["_message"]
    assert ctx.records.list() == [] and ctx.records.get(APP_ID) is None


def test_record_says_whether_the_install_was_fresh(ours, handler, ctx, world, paths) -> None:
    world.replacing.add(world.builds("demo")[0].install_tid)
    assert handler.status(ours, ctx).state == "changed"
    for fresh in (False, None, "yes"):    # only true counts
        edit_record(paths, ours, fresh=fresh)
        assert handler.status(ctx.records.get(APP_ID), ctx).state == "ours"


def test_upgrade_of_our_own_package_stays_ours(install, handler, ctx, world) -> None:
    install()
    world.file = build(version="3.0")
    assert install().extra["warnings"] == []    # the old build was meant to go
    [record] = ctx.records.list()
    assert record.version == "3.0-1" and record.extra["owned"] is True
    assert record.extra["fresh"] is False
    assert handler.plan_removal(record, ctx, FakeProgress()) is not None


@pytest.mark.parametrize("change", ["updated", "reinstalled", "second build"])
def test_changed_outside_the_app(install, handler, ctx, world, change) -> None:
    install()
    if change != "second build":
        world.drop("demo")
    version = {"updated": "4.0", "reinstalled": "2.0", "second build": "1.0"}[change]
    world.add(build(version=version))
    [record] = ctx.records.list()
    status = handler.status(record, ctx)
    assert status.state == "changed" and f"{version}-1" in status.version and status.reason
    for call in (handler.plan_removal, handler.uninstall):
        with pytest.raises(RemovalRefused):
            call(record, ctx, FakeProgress())
    assert "check_remove" not in world.calls and "remove" not in world.calls
    assert ctx.records.get(APP_ID).extra == {
        **record.extra, "seen_tids": [b.install_tid for b in world.installed]}


@pytest.mark.parametrize("own", [True, False])
@pytest.mark.parametrize("there", [True, False])
def test_after_updating_itself_the_app_asks_for_a_restart(install, world, monkeypatch,
                                                          own, there) -> None:
    if own:
        monkeypatch.setattr(rpm_module, "OWN_PACKAGE", "demo")
    if there:
        world.add(build(version="1.0"))
    message = install().extra.get("_message", "")
    assert ("open it again" in message) is (own and there)
    assert ("already on your system" in message) is there


def test_updating_a_changed_package_drops_the_old_record(install, ctx, world) -> None:
    install()
    world.drop("demo")
    world.add(build(version="2.5"))
    world.file = build(version="3.0")
    assert "already on your system" in install().extra["_message"]
    assert ctx.records.get(APP_ID) is None


# Uninstall

@pytest.fixture
def ours(install, ctx) -> Record:
    install()
    [record] = ctx.records.list()
    return record


def test_uninstall(ours, handler, ctx, world) -> None:
    world.calls.clear()
    assert handler.plan_removal(ours, ctx, FakeProgress()) is not None
    assert "remove" not in world.calls and ctx.records.get(APP_ID) == ours
    handler.uninstall(ours, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) is None and world.installed == []
    assert world.locked_during[-1] is True


@pytest.mark.parametrize("refusal", [
    RemovalRefused("demo is needed by: tool", ("tool",)),
    RemovalRefused("Fedora protects demo."),
])
def test_refused_removal(ours, handler, ctx, world, refusal) -> None:
    world.refusal = refusal
    for call in (handler.plan_removal, handler.uninstall):
        with pytest.raises(RemovalRefused) as caught:
            call(ours, ctx, FakeProgress())
        assert caught.value is refusal
    assert "remove" not in world.calls and ctx.records.get(APP_ID) == ours


def test_already_gone(ours, handler, ctx, world) -> None:
    world.drop("demo")
    progress = FakeProgress()
    assert handler.plan_removal(ours, ctx, progress) is None
    assert ctx.records.get(APP_ID) == ours
    handler.uninstall(ours, ctx, progress)
    assert ctx.records.get(APP_ID) is None
    assert not progress.is_privileged and "remove" not in world.calls


@pytest.mark.parametrize("action, error", [
    (fail(1), InstallError), (dismiss, Cancelled), (nothing, InstallError)])
def test_failed_removal_keeps_the_record(ours, handler, ctx, world, action, error) -> None:
    world.on_remove = action
    with pytest.raises(error):
        handler.uninstall(ours, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) == ours


def test_removed_although_the_command_failed(ours, handler, ctx, world) -> None:
    def action(world: World, item: RpmBuild) -> None:
        world.do_remove(item)
        raise CommandFailed("scriptlet failed", 1)
    world.on_remove = action
    handler.uninstall(ours, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) is None


@pytest.mark.parametrize("end, error", [
    (fail(1, "package is not installed"), RemovalRefused), (dismiss, Cancelled)])
def test_updated_while_the_prompt_was_open(ours, handler, ctx, world, end, error) -> None:
    def action(world: World, item: RpmBuild) -> None:
        world.do_remove(item)
        world.add(build(version="3.0"))
        end(world)
    world.on_remove = action
    with pytest.raises(error) as caught:
        handler.uninstall(ours, ctx, FakeProgress())
    if error is RemovalRefused:
        assert "changed outside" in str(caught.value)
    assert ctx.records.get(APP_ID) == ours
    status = handler.status(ours, ctx)
    assert (status.state, status.version) == ("changed", "3.0-1")


def test_removed_while_another_build_was_added(ours, handler, ctx, world) -> None:
    def action(world: World, item: RpmBuild) -> None:
        world.do_remove(item)
        world.add(build(arch="i686"))
    world.on_remove = action
    handler.uninstall(ours, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) is None and len(world.installed) == 1


def test_database_unreadable_after_the_removal(ours, handler, ctx, world) -> None:
    def action(world: World, item: RpmBuild) -> None:
        world.do_remove(item)
        world.unreadable = True
    world.on_remove = action
    with pytest.raises(Unconfirmed, match="cannot check"):
        handler.uninstall(ours, ctx, FakeProgress())
    assert ctx.records.get(APP_ID) == ours


def test_cancelled_before_the_password(ours, handler, ctx, world) -> None:
    progress = FakeProgress()
    progress.cancel = True
    with pytest.raises(Cancelled):
        handler.uninstall(ours, ctx, progress)
    assert "remove" not in world.calls and ctx.records.get(APP_ID) == ours


@pytest.mark.parametrize("extra", [
    {"owned": False}, {"owned": "yes"}, {"name": "-e"}, {"name": None}, {"epoch": "0"}])
def test_edited_record_is_refused(ours, handler, ctx, world, paths, extra) -> None:
    world.calls.clear()
    edit_record(paths, ours, **extra)
    record = ctx.records.get(APP_ID)
    for call in (handler.plan_removal, handler.uninstall):
        with pytest.raises(InstallError):
            call(record, ctx, FakeProgress())
    assert not {"remove", "check_remove"} & set(world.calls)


def test_replaced_record_is_refused(ours, handler, ctx, world, install) -> None:
    install()    # reinstalled from another window
    with pytest.raises(InstallError, match="Look at the list again"):
        handler.uninstall(ours, ctx, FakeProgress())
    assert "remove" not in world.calls


# Remove from list

@pytest.mark.parametrize("change", ["gone", "changed"])
def test_forget(ours, handler, ctx, world, change) -> None:
    world.drop("demo")
    if change == "changed":
        world.add(build(version="9"))
    world.calls.clear()
    handler.forget(ours, ctx)
    assert ctx.records.get(APP_ID) is None
    assert set(world.calls) <= {"trace"}
    assert len(world.installed) == (change == "changed")


def test_forget_refuses_what_can_be_uninstalled(ours, handler, ctx, world) -> None:
    world.calls.clear()
    with pytest.raises(InstallError, match="Look at the list again"):
        handler.forget(ours, ctx)
    assert ctx.records.get(APP_ID) == ours and set(world.calls) <= {"trace"}


def test_command_to_remove_it_elsewhere(ours, handler, ctx, world) -> None:
    world.drop("demo")
    world.add(build(version="9", epoch=1))
    world.calls.clear()
    assert (handler.removal_command(ours, ctx)
            == "sudo dnf remove --no-autoremove demo-1:9-1.x86_64")
    assert world.calls == ["check_remove"] and ctx.records.get(APP_ID) == ours


@pytest.mark.parametrize("problem", [
    "none", "two builds", "refused", "preview failed", "unreadable", "crash", "odd version",
    "no name"])
def test_no_command_unless_it_is_certain(ours, handler, ctx, world, monkeypatch, problem) -> None:
    world.drop("demo")
    if problem != "none":
        world.add(build(version="9; ls" if problem == "odd version" else "9"))
    if problem == "two builds":
        world.add(build(version="8"))
    elif problem == "refused":
        world.refusal = RemovalRefused("demo is needed by: tool", ("tool",))
    elif problem == "preview failed":
        world.refusal = PreviewFailed("preview-failed")
    elif problem == "crash":
        world.refusal = RuntimeError("a bug")
    elif problem == "no name":
        del ours.extra["name"]
    world.unreadable = problem == "unreadable"
    assert handler.removal_command(ours, ctx) is None


@pytest.mark.parametrize("method", ["plan_removal", "forget"])
def test_another_window_holds_the_lock(ours, handler, ctx, world, paths, method) -> None:
    if method == "forget":
        world.drop("demo")    # otherwise it would refuse anyway
    arguments = [ours, ctx] + ([] if method == "forget" else [FakeProgress()])
    with locked(paths), pytest.raises(InstallError, match="Another Landed window"):
        getattr(handler, method)(*arguments)
    assert ctx.records.get(APP_ID) == ours


# Updated outside the app

NEW = build(version="4.0")


@pytest.fixture
def updated(ours, world) -> Record:
    """The record of 2.0, after a system update to 4.0."""
    world.update(NEW)
    world.calls.clear()
    return ours


def saved(ctx: Context) -> dict[str, Any]:
    return ctx.records.get(APP_ID).extra


def removal_refused(handler, ctx, record, world) -> str:
    """Every way to remove it refuses; the reason."""
    with pytest.raises(RemovalRefused) as caught:
        handler.plan_removal(record, ctx, FakeProgress())
    with pytest.raises(RemovalRefused):
        handler.uninstall(record, ctx, FakeProgress(), confirmed=world.installed[0])
    assert "remove" not in world.calls and ctx.records.get(APP_ID) is not None
    return str(caught.value)


def test_status(ours, handler, ctx, world) -> None:
    before = saved(ctx)
    assert handler.status(ours, ctx) == RpmStatus("ours", "2.0-1")
    world.update(NEW)
    assert handler.status(ours, ctx) == RpmStatus("updated", "4.0-1")
    assert saved(ctx) == before                        # nothing to note
    world.drop("demo")
    assert handler.status(ours, ctx) == RpmStatus("gone", None)
    world.add(build(version="5.0"))
    status = handler.status(ours, ctx)
    assert (status.state, status.version) == ("changed", "5.0-1") and status.reason


def test_uninstall_an_updated_package(updated, handler, ctx, world) -> None:
    removal = handler.plan_removal(updated, ctx, FakeProgress())
    assert (removal.build, removal.updated, removal.ghosts, removal.unchecked,
            removal.notes) == (NEW, True, (), 0, ())
    assert "remove" not in world.calls and ctx.records.get(APP_ID) == updated
    with pytest.raises(RemovalRefused, match="changed outside"):    # not shown to anyone
        handler.uninstall(updated, ctx, FakeProgress())
    assert "remove" not in world.calls
    handler.uninstall(updated, ctx, FakeProgress(), confirmed=removal.build)
    assert world.installed == [] and ctx.records.get(APP_ID) is None


def test_plan_removal_of_our_own_build(ours, handler, ctx, world) -> None:
    removal = handler.plan_removal(ours, ctx, FakeProgress())
    assert removal.build == world.installed[0] and removal.updated is False
    world.refusal = RemovalRefused("demo is needed by: tool", ("tool",))
    with pytest.raises(RemovalRefused, match="needed by"):
        handler.plan_removal(ours, ctx, FakeProgress())
    world.drop("demo")
    assert handler.plan_removal(ours, ctx, FakeProgress()) is None
    assert ctx.records.get(APP_ID) == ours


def test_an_updated_package_is_not_taken_off_the_list(updated, handler, ctx) -> None:
    with pytest.raises(InstallError, match="Look at the list again"):
        handler.forget(updated, ctx)
    assert ctx.records.get(APP_ID) == updated


@pytest.mark.parametrize("change", ["update", "same version", "another build", "header"])
def test_only_the_build_that_was_shown_is_removed(updated, handler, ctx, world, change) -> None:
    shown = handler.plan_removal(updated, ctx, FakeProgress()).build
    if change == "header":
        shown = dataclasses.replace(shown, header_sha256="other")
    else:
        world.update({"update": build(version="5.0"), "same version": NEW,
                      "another build": build(version="4.0", header="new")}[change])
    with pytest.raises(InstallError, match="Look at the list again"):
        handler.uninstall(updated, ctx, FakeProgress(), confirmed=shown)
    assert "remove" not in world.calls and ctx.records.get(APP_ID) == updated


def test_updated_again_while_the_prompt_was_open(updated, handler, ctx, world) -> None:
    def action(world: World, item: RpmBuild) -> None:
        world.update(build(version="5.0"))
        raise CommandFailed("package demo-0:4.0-1.x86_64 is not installed", 1)
    world.on_remove = action
    shown = handler.plan_removal(updated, ctx, FakeProgress()).build
    with pytest.raises(RemovalRefused, match="changed outside"):
        handler.uninstall(updated, ctx, FakeProgress(), confirmed=shown)
    assert ctx.records.get(APP_ID) == updated
    assert handler.status(updated, ctx) == RpmStatus("updated", "5.0-1")


def test_confirmed_but_gone(updated, handler, ctx, world) -> None:
    shown = handler.plan_removal(updated, ctx, FakeProgress()).build
    world.drop("demo")
    handler.uninstall(updated, ctx, FakeProgress(), confirmed=shown)
    assert ctx.records.get(APP_ID) is None and "remove" not in world.calls


# What was seen

def test_seen_gone_is_never_forgotten(ours, handler, ctx, world, inspect) -> None:
    [item] = world.installed
    world.drop("demo")
    handler.status(ours, ctx)
    assert saved(ctx)["seen_gone"] is True
    world.installed.append(item)                       # looks as if nothing had happened
    assert handler.status(ours, ctx).state == "changed"
    world.update(NEW)
    status = handler.status(ours, ctx)
    assert status.state == "changed" and "removed" in status.reason
    assert "removed" in removal_refused(handler, ctx, ctx.records.get(APP_ID), world)
    assert inspect().extra["owned"] is False


def test_build_from_plain_rpm_is_never_forgotten(ours, handler, ctx, world, inspect) -> None:
    [own] = world.installed
    world.drop("demo")
    stray = world.add(build(version="2.0"))            # rpm -e and rpm -i
    assert handler.status(ours, ctx).state == "changed"
    assert handler.status(ours, ctx).state == "changed"
    assert saved(ctx)["seen_tids"] == [stray.install_tid]    # once
    # The dnf5 history knows only the app's install, so this looks like an unbroken chain.
    new = world.update(NEW)
    world.updated_from[new.install_tid] = own.install_tid
    assert handler.status(ours, ctx).state == "changed"
    assert saved(ctx)["seen_tids"] == [stray.install_tid, new.install_tid]
    removal_refused(handler, ctx, ctx.records.get(APP_ID), world)
    assert inspect().extra["owned"] is False


def test_a_check_during_an_update_does_no_harm(ours, handler, ctx, world) -> None:
    [old] = world.installed
    new = world.add(NEW)                               # both are there for a moment
    world.updated_from[new.install_tid] = old.install_tid
    world.unfinished = True
    with pytest.raises(Unfinished, match="two versions"):
        handler.status(ours, ctx)
    assert saved(ctx)["seen_tids"] == [old.install_tid, new.install_tid]
    world.installed.remove(old)
    world.unclear = True
    with pytest.raises(HistoryUnclear):
        handler.status(ours, ctx)
    world.unclear = world.unfinished = False
    assert handler.status(ours, ctx) == RpmStatus("updated", "4.0-1")
    record = ctx.records.get(APP_ID)
    shown = handler.plan_removal(record, ctx, FakeProgress()).build
    handler.uninstall(record, ctx, FakeProgress(), confirmed=shown)
    assert ctx.records.get(APP_ID) is None


def test_status_does_not_wait_for_the_lock(ours, handler, ctx, world, paths) -> None:
    world.drop("demo")
    with locked(paths):
        assert handler.status(ours, ctx).state == "gone"
    assert "seen_gone" not in saved(ctx)


def test_removal_and_forget_note_nothing(ours, handler, ctx, world, monkeypatch) -> None:
    """They hold the lock, so noting would only fail."""
    monkeypatch.setattr(ctx.records, "note", lambda *args: pytest.fail("noted"))
    world.add(NEW)                                     # beside the old one, with plain rpm
    with pytest.raises(RemovalRefused, match="does not fit"):
        handler.plan_removal(ours, ctx, FakeProgress())
    handler.forget(ours, ctx)
    assert ctx.records.get(APP_ID) is None


def test_a_new_install_forgets_what_was_seen(ours, handler, ctx, world, install) -> None:
    world.drop("demo")
    handler.status(ours, ctx)
    install()
    assert not {"seen_gone", "seen_tids"} & set(saved(ctx))
    assert handler.status(ctx.records.get(APP_ID), ctx).state == "ours"


@pytest.mark.parametrize("wrong", ["100", 7, {"a": 1}])
def test_edited_seen_values_never_help(ours, handler, ctx, world, paths, wrong) -> None:
    edit_record(paths, ours, seen_gone=wrong)
    assert handler.status(ctx.records.get(APP_ID), ctx).state == "changed"


# Files that go with it, and the vendor

def test_ghost_files_are_named(updated, handler, ctx, world, tmp_path, monkeypatch) -> None:
    file, link, folder = tmp_path / "file", tmp_path / "link", tmp_path / "folder"
    file.touch(), link.symlink_to(folder), folder.mkdir()
    private = tmp_path / "private"
    private.mkdir(mode=0)
    # Only the update claims them, so the inspected file (world.info) does not name them.
    world.ghosts = tuple(map(str, (
        file, link, folder, tmp_path / "none", file / "below", private / "a", private / "b")))
    try:
        removal = handler.plan_removal(updated, ctx, FakeProgress())
    finally:
        private.chmod(0o700)
    assert removal.ghosts == (str(file), str(link)) and removal.unchecked == 2


def test_taken_over_by_fedora(updated, handler, ctx, world, paths, inspect) -> None:
    world.vendor = "Fedora Project"
    for vendor in ("ACME", None, "missing"):           # "missing": a record from before
        if vendor == "missing":
            clean = {k: v for k, v in updated.extra.items() if k != "vendor"}
            old = dataclasses.replace(updated, extra=clean)
            (paths.records / f"{APP_ID}.json").write_text(record_to_json(old))
        else:
            edit_record(paths, updated, vendor=vendor)
        record = ctx.records.get(APP_ID)
        status = handler.status(record, ctx)
        assert status.state == "changed" and "Fedora" in status.reason
        assert "Fedora" in removal_refused(handler, ctx, record, world)
        assert inspect().extra["owned"] is False
    handler.forget(record, ctx)
    assert ctx.records.get(APP_ID) is None


def test_a_package_that_was_from_fedora_all_along(ours, handler, ctx, world, paths) -> None:
    world.vendor = "Fedora Project"
    clean = {k: v for k, v in ours.extra.items() if k != "vendor"}
    (paths.records / f"{APP_ID}.json").write_text(
        record_to_json(dataclasses.replace(ours, extra=clean)))
    record = ctx.records.get(APP_ID)
    assert handler.status(record, ctx).state == "ours"
    assert handler.plan_removal(record, ctx, FakeProgress()).notes == ()
    edit_record(paths, ours, vendor="Fedora Project")
    world.update(NEW)
    assert handler.status(ctx.records.get(APP_ID), ctx).state == "updated"
    shown = handler.plan_removal(ctx.records.get(APP_ID), ctx, FakeProgress())
    assert shown.updated and shown.notes == ()


def test_another_vendor_is_a_note(updated, handler, ctx, world, paths) -> None:
    assert saved(ctx)["vendor"] == "ACME"
    world.vendor = "Evil\u202e Corp"
    [note] = handler.plan_removal(updated, ctx, FakeProgress()).notes
    assert "from ACME to Evil\ufffd Corp" in note
    world.vendor = None
    [note] = handler.plan_removal(updated, ctx, FakeProgress()).notes
    assert "from ACME to none" in note
    clean = {k: v for k, v in updated.extra.items() if k != "vendor"}
    (paths.records / f"{APP_ID}.json").write_text(
        record_to_json(dataclasses.replace(updated, extra=clean)))
    world.vendor = "ACME"
    assert handler.plan_removal(ctx.records.get(APP_ID), ctx, FakeProgress()).notes == ()


# Dropping a file on an updated package

def test_upgrade_of_an_updated_package_stays_ours(updated, handler, ctx, world, install) -> None:
    world.file = build(version="5.0")
    install()
    after = ctx.records.get(APP_ID)
    assert after.extra["owned"] and after.extra["proof"] != updated.extra["proof"]
    assert after.extra["proof"] == world.install_args["proof"] and after.version == "5.0-1"
    assert handler.status(after, ctx).state == "ours"


def test_reinstall_of_the_updated_version(updated, ctx, world, inspect, install) -> None:
    world.file = NEW
    assert inspect().mode == "repair"
    install()
    assert ctx.records.get(APP_ID).version == "4.0-1"


def test_an_updated_package_is_never_downgraded(updated, inspect) -> None:
    plan = inspect()                                   # 2.0 again, from Downloads
    assert codes(plan) == ["would-downgrade"]
    assert "System updates" in plan.blockers[0].message


def test_other_arch_after_an_update(updated, inspect, world) -> None:
    world.file = build(arch="i686")
    plan = inspect()
    assert codes(plan) == ["other-arch"] and "x86_64" in plan.blockers[0].message


# The history cannot tell now

def test_unclear_history_blocks_the_inspection(updated, inspect, handler, ctx, world) -> None:
    world.unclear, world.file = True, build(version="5.0")
    plan = inspect()
    assert codes(plan) == ["preview-failed"] and "still running" in plan.blockers[0].message
    for call in (handler.plan_removal, handler.uninstall):
        with pytest.raises(HistoryUnclear):
            call(updated, ctx, FakeProgress())
    with pytest.raises(HistoryUnclear):
        handler.forget(updated, ctx)
    assert ctx.records.get(APP_ID) == updated and "remove" not in world.calls


@pytest.mark.parametrize("before", [False, True])
def test_unclear_history_after_the_install(inspect, handler, ctx, world, before, request) -> None:
    if before:
        request.getfixturevalue("install")()           # so that this one is a reinstall

    def action(world: World) -> None:
        world.do_install()
        world.unclear = True
    world.on_install = action
    with pytest.raises(Unconfirmed, match="Clean up"):
        handler.install(inspect(), ctx, FakeProgress())
    [record] = ctx.records.interrupted()
    with pytest.raises(HistoryUnclear):
        ctx.records.cleanup(record)
    assert ctx.records.interrupted() == [record]
    world.unclear = False
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID).state == "installed"
    assert handler.status(ctx.records.get(APP_ID), ctx).state == "ours"


@pytest.mark.parametrize("both", [False, True])
def test_during_an_update_the_package_stays_on_the_list(
        ours, handler, ctx, world, inspect, install, both) -> None:
    """It may be running, or was interrupted; the next version from a file settles it."""
    [old] = world.installed
    new = world.add(NEW) if both else world.update(NEW)
    world.updated_from[new.install_tid] = old.install_tid
    world.unfinished = True
    for call in (handler.plan_removal, handler.uninstall):
        with pytest.raises(Unfinished):
            call(ours, ctx, FakeProgress())
    with pytest.raises(Unfinished):
        handler.forget(ours, ctx)
    assert ctx.records.get(APP_ID) == ours and "remove" not in world.calls
    if not both:                                       # 2.0 again would be a downgrade
        assert codes(inspect()) == ["would-downgrade"]
    world.file = NEW
    assert inspect().mode == "repair"
    world.file = build(version="5.0")
    plan = inspect()
    assert plan.mode == "upgrade" and plan.extra["owned"] is True and plan.blockers == []
    world.unfinished = False
    install()
    record = ctx.records.get(APP_ID)
    assert record.version == "5.0-1" and handler.status(record, ctx).state == "ours"


def test_fedora_takes_over_in_an_interrupted_update(ours, handler, ctx, world, inspect) -> None:
    world.update(NEW)
    world.unfinished, world.vendor = True, "Fedora Project"
    status = handler.status(ours, ctx)
    assert status.state == "changed" and "Fedora provides" in status.reason
    world.file = build(version="5.0")
    assert inspect().extra["owned"] is False


def test_newer_version_installed_while_the_prompt_was_open(ours, inspect, handler, ctx,
                                                           world) -> None:
    """dnf5 upgrade then does nothing and reports no error."""
    world.file = build(version="3.0")
    world.on_install = lambda world: world.update(NEW)
    with pytest.raises(InstallError, match="Another version was installed in the meantime"):
        handler.install(inspect(), ctx, FakeProgress())
    assert world.install_args["upgrade"] is True
    assert ctx.records.get(APP_ID) == ours
    assert handler.status(ours, ctx).state == "updated"


def test_unclear_history_after_a_refused_prompt(updated, inspect, handler, ctx, world) -> None:
    """A system update installs the very same build while the prompt is open."""
    def action(world: World) -> None:
        world.update(world.file)
        world.unclear = True
        dismiss(world)
    world.file, world.on_install = build(version="5.0"), action
    with pytest.raises(Cancelled):
        handler.install(inspect(), ctx, FakeProgress())
    assert ctx.records.get(APP_ID) == updated


# Crash recovery

class Crash(BaseException):
    pass


@pytest.fixture
def crash(inspect, handler, ctx, world, monkeypatch):
    """Install, and die where the package manager runs: no rollback happens."""
    def run(action: Callable[[World], None] = nothing) -> Record:
        def die(world: World) -> None:
            action(world)
            raise Crash
        world.on_install = die
        plan = inspect()
        with monkeypatch.context() as patch:
            patch.setattr(FileRecordStore, "_roll_back",
                          lambda *args: (_ for _ in ()).throw(OSError("dead")))
            with pytest.raises(Crash):
                handler.install(plan, ctx, FakeProgress())
        world.on_install = World.do_install
        [record] = ctx.records.interrupted()
        return record
    return run


def test_crash_before_the_package_manager(crash, ctx, paths) -> None:
    record = crash()
    assert leftovers(paths)
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


def test_crash_after_the_install(crash, handler, ctx, paths) -> None:
    ctx.records.cleanup(crash(World.do_install))
    record = ctx.records.get(APP_ID)
    assert record.state == "installed" and record.paths == [] and leftovers(paths) == []
    assert handler.plan_removal(record, ctx, FakeProgress()) is not None


def test_crash_while_someone_else_installed_it(crash, ctx, paths) -> None:
    ctx.records.cleanup(crash(lambda world: world.add(world.file) and None))
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


def test_crash_after_replacing_a_build_of_another_program(crash, ctx, paths) -> None:
    ctx.records.cleanup(crash(other_program_installs_first))
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


def test_crash_of_an_upgrade(install, crash, ctx, world) -> None:
    install()
    before = ctx.records.get(APP_ID)
    world.file = build(version="3.0")
    ctx.records.cleanup(crash())
    assert ctx.records.get(APP_ID) == before


@pytest.mark.parametrize("owned", [True, False])
def test_damaged_journal_never_drops_the_record(install, crash, ctx, world, paths,
                                                owned) -> None:
    if owned:
        install()
    else:
        world.add(build())
    world.file = build(version="3.0")
    record = crash()
    (paths.records / f"{APP_ID}.journal").write_text("{")
    with pytest.raises(UnusableJournal, match="nothing was changed"):
        ctx.records.cleanup(record)
    assert ctx.records.interrupted() == [record] and leftovers(paths)
    assert ctx.records.left_items(APP_ID) == leftovers(paths)
    kept = ctx.records.set_aside(APP_ID)
    assert kept.exists() and ctx.records.list() == []


def test_damaged_journal_of_a_finished_install(crash, ctx, paths) -> None:
    record = crash(World.do_install)
    (paths.records / f"{APP_ID}.journal").write_text("{")
    assert ctx.records.cleanup(record) == []    # the rpm database is enough
    assert ctx.records.get(APP_ID).state == "installed"


def test_crash_of_an_update_that_is_not_ours(crash, ctx, world, paths) -> None:
    world.add(build(version="1.0"))
    record = crash(World.do_install)
    assert record.extra["owned"] is False and record in ctx.records.list()
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


def test_crash_of_such_an_update_drops_an_outdated_record(install, crash, ctx, world,
                                                          paths) -> None:
    install()
    world.drop("demo")
    world.add(build(version="2.5"))    # updated outside the app
    world.file = build(version="3.0")
    record = crash(World.do_install)
    assert record.extra["owned"] is False
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID) is None and leftovers(paths) == []


def test_cleanup_waits_for_a_running_package_manager(crash, ctx, world, paths) -> None:
    record = crash()
    package = leftovers(paths)[0] / "package.rpm"
    child = subprocess.Popen(
        [sys.executable, "-c", "input()", str(package)], stdin=subprocess.PIPE)
    try:
        with pytest.raises(InstallError, match="still working"):
            ctx.records.cleanup(record)
        assert package.exists() and ctx.records.get(APP_ID) == record
    finally:
        child.communicate(b"\n")
    ctx.records.cleanup(record)
    assert ctx.records.get(APP_ID) is None


def test_mentioned_by_process(tmp_path: Path) -> None:
    (tmp_path / "12").mkdir()
    (tmp_path / "13").mkdir()    # ended meanwhile: no cmdline
    (tmp_path / "12" / "cmdline").write_bytes(b"dnf5\0/x/.staging-ab/package.rpm\0")
    assert mentioned_by_process(Path("/x/.staging-ab"), tmp_path)
    assert not mentioned_by_process(Path("/x/.staging-cd"), tmp_path)
    with pytest.raises(InstallError):
        mentioned_by_process(Path("/x"), tmp_path / "none")


def test_store_without_a_recovery_keeps_the_record(crash, paths, fake_runner) -> None:
    record = crash()
    plain = FileRecordStore(paths, fake_runner)
    with pytest.raises(InstallError, match="cannot be checked"):
        plain.cleanup(record)
    assert plain.get(APP_ID) == record


def test_unowned_records_are_not_listed(ours, ctx, paths) -> None:
    edit_record(paths, ours, owned=False)
    assert ctx.records.list() == [] and ctx.records.get(APP_ID) is not None


# Without the tools

@pytest.mark.parametrize("missing", ["DNF5", "RPM", "PKEXEC", "RPMKEYS", "python3-rpm"])
def test_missing_tool(monkeypatch, tmp_path, ctx, source, missing) -> None:
    tool = tmp_path / "tool"
    tool.write_text("")
    tool.chmod(0o755)
    for name in ("DNF5", "RPM", "PKEXEC"):
        monkeypatch.setattr(rpm_module, name, str(tool))
    monkeypatch.setattr(rpm_module.rpm_inspect, "RPMKEYS", str(tool))
    assert isinstance(system_rpm_handler(), RpmHandler)
    if missing == "python3-rpm":
        monkeypatch.setattr(rpm_module, "rpm_inspect", None)
    else:
        owner = rpm_module.rpm_inspect if missing == "RPMKEYS" else rpm_module
        monkeypatch.setattr(owner, missing, str(tmp_path / "none"))
    handler = system_rpm_handler()
    assert isinstance(handler, UnsupportedRpmHandler)
    assert sniff(source) == "rpm" and handler.detect(source)
    plan = handler.inspect(source, ctx, FakeProgress())
    assert codes(plan) == ["rpm-unsupported"]
    with pytest.raises(InstallError, match="python3-rpm"):
        handler.install(plan, ctx, FakeProgress())
    for method in (handler.uninstall, handler.plan_removal, handler.status, handler.forget,
                   handler.recover):
        with pytest.raises(InstallError, match="python3-rpm"):
            method(None, ctx, FakeProgress())
    assert handler.removal_command(None, ctx) is None


def test_import_without_python3_rpm() -> None:
    code = ("import sys; sys.modules['rpm'] = None; sys.path.insert(0, sys.argv[1])\n"
            "from app_installer.handlers.rpm import system_rpm_handler\n"
            "print(type(system_rpm_handler()).__name__)")
    done = subprocess.run([sys.executable, "-I", "-c", code, str(PROJECT)],
                          capture_output=True, text=True, timeout=30)
    assert done.stdout.strip() == "UnsupportedRpmHandler", done.stderr


def test_ghost_folder_over_something_else(inspect, world, tmp_path) -> None:
    file, link, folder = tmp_path / "file", tmp_path / "link", tmp_path / "folder"
    file.touch(), link.symlink_to(folder), folder.mkdir()
    # rpm goes by what is on disk: it deletes a file or link even for a "%ghost %dir".
    for path in (file, link):
        world.info = {"files": (RpmFile(str(path), True, True),)}
        plan = inspect()
        assert plan.blockers == []
        assert [w.code for w in plan.warnings if w.code == "ghost-files"] == ["ghost-files"]
    world.info = {"files": (RpmFile(str(folder), True, True),)}
    assert "ghost-files" not in [w.code for w in inspect().warnings]


def test_link_that_rpm_does_not_trust(inspect, world, tmp_path) -> None:
    """rpm replaces a link that belongs to neither root nor the owner of the folder."""
    link = tmp_path / "link"
    link.symlink_to("/usr/share")
    world.info = {"files": (RpmFile(str(link), True, False),)}
    assert [b.code for b in inspect().blockers] == ["would-overwrite"]
