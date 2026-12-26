"""FileRecordStore: atomic writes, the journal, rollback and recovery."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app_installer import records
from app_installer.handlers.base import Cancelled, InstallError
from app_installer.model import CleanupEffect, Plan, Record, plan_to_json, record_from_json
from app_installer.paths import Paths
from app_installer.records import FileRecordStore, UnusableJournal
from app_installer.safety import write_marker
from app_installer.system import RunResult


@pytest.fixture
def trash(tmp_path: Path, fake_runner: Any) -> Path:
    """A fake "gio trash" that really moves the item."""
    folder = tmp_path / "trash"
    folder.mkdir()

    def move(argv: list[str]) -> None:
        shutil.move(argv[-1], folder / Path(argv[-1]).name)

    fake_runner.script("gio", move)
    return folder


class Crash(BaseException):
    """Stands for the process dying."""


@pytest.fixture
def store(paths: Paths) -> FileRecordStore:
    for root in (*paths.allowed_roots(), paths.records):
        root.mkdir(parents=True, exist_ok=True)
    return FileRecordStore(paths)


def make_plan(app_id: str = "demo", **changes: Any) -> Plan:
    values: dict[str, Any] = dict(
        kind="appimage", app_id=app_id, name="Demo", original_name="Demo", version="1.0",
        source=Path("/downloads/Demo-1.0.AppImage"), source_sha256="ab" * 32, source_size=10,
        source_mtime_ns=1, mode="install", existing_version=None, paths=[], launcher=None,
        icon_bytes=None, icon_ext=None, mime_types=["x-scheme-handler/demo"],
        register_mime=True, desktop_copy=True, program=None, candidates=[], warnings=[],
        blockers=[], extra={},
    )
    values.update(changes)
    return Plan(**values)


def snapshot(root: Path) -> dict[str, tuple]:
    result: dict[str, tuple] = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(folder) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                content: Any = os.readlink(path)
            else:
                content = path.read_bytes() if stat.S_ISREG(mode) else None
            result[str(path.relative_to(root))] = (mode, content)
    return result


def on_disk(paths: Paths, app_id: str = "demo") -> dict[str, Any]:
    return json.loads((paths.records / f"{app_id}.json").read_text())


def put(journal: Any, path: Path, data: bytes) -> None:
    path.write_bytes(data)
    journal.created(path, "file")


def replace_file(journal: Any, path: Path, data: bytes) -> Path:
    """What a handler does to replace an item."""
    aside = path.with_name(f".{path.name}.old-x1")
    journal.moved_aside(path, aside)
    path.rename(aside)
    put(journal, path, data)
    return aside


def install_v1(store: FileRecordStore, paths: Paths) -> None:
    folder = paths.opt / "demo"
    with store.begin(make_plan(extra={"program": "run"})) as journal:
        folder.mkdir()
        (folder / "run").write_bytes(b"v1")
        journal.created(folder, "dir", marker=True)
        put(journal, paths.launchers / "demo.desktop", b"old launcher")
        put(journal, paths.icons / "demo.png", b"old icon")


def upgrade_to_v2(journal: Any, paths: Paths) -> list[Path]:
    """Everything an archive upgrade does, short of trashing the asides."""
    folder = paths.opt / "demo"
    staging = paths.new_staging()
    journal.created(staging, "dir")
    (staging / "run").write_bytes(b"v2")
    old = paths.opt / ".demo.old-x1"
    journal.moved_aside(folder, old)
    folder.rename(old)
    staging.rename(folder)
    journal.created(folder, "dir", marker=True)
    launcher = replace_file(journal, paths.launchers / "demo.desktop", b"new launcher")
    icon = replace_file(journal, paths.icons / "demo.png", b"new icon")
    put(journal, paths.desktop / "demo.desktop", b"new copy")
    return [old, launcher, icon]


# The installed record

def test_installed_record(store: FileRecordStore, paths: Paths) -> None:
    program = paths.applications / "demo.AppImage"
    part = paths.applications / ".demo.AppImage.part"
    with store.begin(make_plan()) as journal:
        put(journal, part, b"unfinished")
        part.rename(program)
        journal.created(program, "file")
        program.write_bytes(b"final content")  # the hash must be of this
        journal.replaced(paths.desktop / "old.desktop")

    data = on_disk(paths)
    assert data["state"] == "installed"
    assert data["paths"] == [{
        "path": "~/Applications/demo.AppImage", "type": "file",
        "sha256": hashlib.sha256(b"final content").hexdigest(),
    }]
    assert data["replaced"] == ["~/Desktop/old.desktop"]
    assert data["source"] == {"filename": "Demo-1.0.AppImage", "sha256": "ab" * 32, "size": 10}
    assert data["user_overrides"] == {"name": None, "icon": None, "extra_args": None}
    assert data["mime_types"] == ["x-scheme-handler/demo"]
    assert len(data["installed_at"]) == 20 and data["installed_at"].endswith("Z")
    assert set(data) == {
        "schema", "id", "name", "kind", "version", "state", "installed_at", "source",
        "paths", "replaced", "user_overrides", "mime_types", "extra",
    }
    assert os.listdir(paths.records) == ["demo.json"]
    assert [r.id for r in store.list()] == ["demo"]
    assert store.get("demo") == record_from_json((paths.records / "demo.json").read_text())
    assert store.interrupted() == []


def test_private_extra_and_overrides_follow_the_plan(store: FileRecordStore, paths: Paths) -> None:
    plan = make_plan(register_mime=False, extra={"program": "a", "_secret": "s"})
    with store.begin(plan):
        first = on_disk(paths)
        plan.extra["icon"] = "i.png"
        plan.extra["_user_overrides"] = {"name": "Mine"}
    assert first["extra"] == {"program": "a"} and first["mime_types"] == []
    data = on_disk(paths)
    assert data["extra"] == {"program": "a", "icon": "i.png"}
    assert data["user_overrides"] == {"name": "Mine", "icon": None, "extra_args": None}
    assert "_secret" not in (paths.records / "demo.json").read_text()


def test_each_step_is_persisted_at_once(store: FileRecordStore, paths: Paths) -> None:
    with store.begin(make_plan()) as journal:
        assert on_disk(paths)["state"] == "installing"
        assert on_disk(paths)["paths"] == []
        put(journal, paths.icons / "demo.png", b"i")
        assert [p["path"] for p in on_disk(paths)["paths"]] == [
            "~/.local/share/icons/app-installer/demo.png"]
        journal.moved_aside(paths.desktop / "a", paths.desktop / ".a.old")
        side = json.loads((paths.records / "demo.journal").read_text())
        assert side["aside"] == [["~/Desktop/a", "~/Desktop/.a.old"]]
        put(journal, paths.launchers / "demo.desktop", b"l")
        assert len(on_disk(paths)["paths"]) == 2
        journal.replaced(paths.desktop / "a")
        assert on_disk(paths)["replaced"] == ["~/Desktop/a"]
        assert len(store.list()) == 1


@pytest.mark.parametrize("error", [Crash, OSError])
def test_failure_between_temp_file_and_rename_keeps_old_record(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
    error: type[BaseException],
) -> None:
    install_v1(store, paths)
    before = (paths.records / "demo.json").read_bytes()
    seen: list[str] = []

    def die(source: str, target: Path) -> None:
        seen.append(Path(source).read_text())
        raise error("died")

    monkeypatch.setattr(records.os, "replace", die)
    with pytest.raises(InstallError if error is OSError else error, match="died"):
        with store.begin(make_plan(version="2.0")):
            pytest.fail("the block must not run")
    assert seen  # the new content had been written to a temp file
    assert (paths.records / "demo.json").read_bytes() == before
    assert os.listdir(paths.records) == ["demo.json"]


def test_leftover_temp_file_is_not_an_app(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    (paths.records / ".demo.json.abc.tmp").write_text("{half")
    assert [r.id for r in store.list()] == ["demo"]


# Rollback

@pytest.mark.parametrize("error", [InstallError, Cancelled, KeyboardInterrupt])
def test_rollback_restores_home_byte_for_byte(
    store: FileRecordStore, paths: Paths, error: type[BaseException],
) -> None:
    launcher = paths.launchers / "demo.desktop"
    launcher.write_bytes(b"unmanaged")
    link = paths.desktop / "demo.desktop"
    link.symlink_to("elsewhere")
    before = snapshot(paths.home)
    with pytest.raises(error):
        with store.begin(make_plan()) as journal:
            staging = paths.new_staging()
            journal.created(staging, "dir")
            (staging / "f").write_bytes(b"x")
            staging.rename(paths.opt / "demo")
            journal.created(paths.opt / "demo", "dir", marker=True)
            replace_file(journal, launcher, b"ours")
            replace_file(journal, link, b"ours")
            put(journal, paths.icons / "demo.png", b"icon")
            journal.created(paths.applications / "never-made", "file")
            raise error("boom")
    assert snapshot(paths.home) == before
    assert store.list() == []


def test_rollback_removes_read_only_folders(store: FileRecordStore, paths: Paths) -> None:
    before = snapshot(paths.home)
    with pytest.raises(InstallError):
        with store.begin(make_plan()) as journal:
            locked = paths.opt / "demo" / "locked"
            locked.mkdir(parents=True)
            (locked / "f").write_bytes(b"x")
            locked.chmod(0o555)
            journal.created(paths.opt / "demo", "dir", marker=True)
            raise InstallError("boom")
    assert snapshot(paths.home) == before


def test_aside_registered_but_never_renamed(store: FileRecordStore, paths: Paths) -> None:
    launcher = paths.launchers / "demo.desktop"
    launcher.write_bytes(b"unmanaged")
    before = snapshot(paths.home)
    with pytest.raises(OSError):
        with store.begin(make_plan()) as journal:
            journal.moved_aside(launcher, launcher.with_name(".x"))
            raise OSError("rename failed")
    assert snapshot(paths.home) == before


def test_unjournalled_item_is_kept_under_another_name(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    folder = paths.opt / "demo"
    with pytest.raises(InstallError):
        with store.begin(make_plan(mode="upgrade")) as journal:
            journal.moved_aside(folder, paths.opt / ".demo.old-x1")
            folder.rename(paths.opt / ".demo.old-x1")
            folder.mkdir()  # died before created()
            (folder / "half").write_bytes(b"x")
            raise InstallError("boom")
    [kept] = paths.opt.glob("demo.kept-*")
    assert (kept / "half").read_bytes() == b"x"
    shutil.rmtree(kept)
    assert snapshot(paths.home) == before


@pytest.mark.parametrize("mode", ["upgrade", "downgrade", "repair"])
def test_upgrade_rollback_restores_old_record(
    store: FileRecordStore, paths: Paths, mode: str,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    old = store.get("demo")
    with pytest.raises(InstallError, match="boom"):
        with store.begin(make_plan(mode=mode, version="2.0")) as journal:
            upgrade_to_v2(journal, paths)
            current = store.get("demo")
            assert current is not None and current.state == "installing"
            assert current.version == "2.0"
            raise InstallError("boom")
    assert store.get("demo") == old
    assert snapshot(paths.home) == before


def test_repair_rollback_keeps_an_existing_file_journalled_again(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    with pytest.raises(InstallError):
        with store.begin(make_plan(mode="repair")) as journal:
            journal.created(paths.opt / "demo", "dir", marker=True)
            raise InstallError("boom")
    assert snapshot(paths.home) == before


def test_successful_upgrade_keeps_what_was_left_in_place(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    with store.begin(make_plan(mode="repair")) as journal:
        aside = replace_file(journal, paths.launchers / "demo.desktop", b"repaired")
        aside.unlink()  # trashed
    record = store.get("demo")
    assert record is not None and record.state == "installed"
    assert sorted(p.path for p in record.paths) == [
        "~/.local/opt/demo",
        "~/.local/share/applications/demo.desktop",
        "~/.local/share/icons/app-installer/demo.png",
    ]


def test_one_failing_item_does_not_stop_the_rest(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = paths.opt / "demo"
    icon = paths.icons / "demo.png"

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("locked")

    with monkeypatch.context() as patch:
        patch.setattr(records, "delete_tree", refuse)
        with pytest.raises(InstallError, match="original"):
            with store.begin(make_plan()) as journal:
                put(journal, icon, b"i")
                folder.mkdir()
                journal.created(folder, "dir")
                raise InstallError("original")
    assert not icon.exists()
    assert folder.exists()
    record = store.get("demo")
    assert record is not None and record.state == "installing"  # can be retried
    store.cleanup(record)
    assert not folder.exists() and store.list() == []


def test_cleanup_reports_what_it_could_not_undo(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    crash_install(store, paths, lambda journal: put(journal, paths.icons / "demo.png", b"i"))
    monkeypatch.setattr(store, "_delete", lambda *a: (_ for _ in ()).throw(OSError("locked")))
    with pytest.raises(InstallError, match="locked"):
        store.cleanup(store.interrupted()[0])
    assert [r.id for r in store.interrupted()] == ["demo"]


# Interrupted installs

def crash_install(store: FileRecordStore, paths: Paths, work: Any, **plan: Any) -> None:
    """Run work inside begin and leave the disk as a dead process would."""
    with pytest.MonkeyPatch.context() as patch:
        # A dead process neither finishes nor rolls back.
        patch.setattr(store, "_is_complete", lambda *args: False)
        patch.setattr(store, "_roll_back", lambda *args: [])
        with pytest.raises(Crash):
            with store.begin(make_plan(**plan)) as journal:
                work(journal)
                raise Crash


def test_recovery_of_an_interrupted_upgrade(
    store: FileRecordStore, paths: Paths, fake_runner: Any, trash: Path,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    old = store.get("demo")
    crash_install(store, paths, lambda j: upgrade_to_v2(j, paths), mode="upgrade", version="2.0")

    fresh = FileRecordStore(paths, fake_runner)
    [pending] = fresh.interrupted()
    assert pending.version == "2.0" and [r.id for r in fresh.list()] == ["demo"]
    assert fresh.cleanup(pending) == []
    assert snapshot(paths.home) == before
    assert (trash / "demo" / "run").read_bytes() == b"v2"    # it may hold the user's files
    assert fresh.get("demo") == old
    fresh.cleanup(pending)  # a stale object must not undo the restored app
    assert snapshot(paths.home) == before


def test_a_running_install_is_not_interrupted_for_another_window(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(records, "_LOCK_WAIT", 0.05)
    other = FileRecordStore(paths)
    with store.begin(make_plan()) as journal:
        put(journal, paths.icons / "demo.png", b"i")
        assert other.interrupted() == []
        with pytest.raises(InstallError, match="Another Landed window"):
            other.cleanup(other.list()[0])
        with pytest.raises(InstallError, match="Another Landed window"):
            with other.begin(make_plan("second")):
                pytest.fail("the block must not run")
        assert (paths.icons / "demo.png").read_bytes() == b"i"
    assert store.get("demo").state == "installed"
    with other.begin(make_plan("second")):
        pass
    assert other.get("second").state == "installed"


def test_a_killed_install_can_be_cleaned_up(store: FileRecordStore, paths: Paths) -> None:
    """The lock must not outlive the process that held it."""
    script = """
import json, os, signal, sys
from pathlib import Path
from app_installer.model import plan_from_json
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
store = FileRecordStore(Paths.from_env(json.loads(sys.argv[1])))
icon = Path(sys.argv[3])
with store.begin(plan_from_json(sys.argv[2])) as journal:
    icon.write_bytes(b"i")
    journal.created(icon, "file")
    os.kill(os.getpid(), signal.SIGKILL)
"""
    icon = paths.icons / "demo.png"
    done = subprocess.run(
        [sys.executable, "-c", script, json.dumps({"HOME": str(paths.home)}),
         plan_to_json(make_plan()), str(icon)],
        cwd=Path(__file__).parent.parent, capture_output=True, text=True, timeout=30)
    assert done.returncode == -9, done.stderr
    [pending] = store.interrupted()
    assert icon.exists()
    store.cleanup(pending)
    assert not icon.exists() and store.list() == []


def test_begin_refuses_to_overwrite_an_interrupted_install(
    store: FileRecordStore, paths: Paths,
) -> None:
    crash_install(store, paths, lambda j: put(j, paths.icons / "demo.png", b"i"))
    before = snapshot(paths.home)
    with pytest.raises(InstallError, match="interrupted"):
        with store.begin(make_plan()):
            pytest.fail("the block must not run")
    assert snapshot(paths.home) == before


def test_cleanup_interrupted_during_rollback_can_be_repeated(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
    fake_runner: Any, trash: Path,
) -> None:
    store.runner = fake_runner
    install_v1(store, paths)
    before = snapshot(paths.home)
    crash_install(store, paths, lambda j: upgrade_to_v2(j, paths), mode="upgrade")

    def die(app_id: str) -> None:
        raise Crash

    real = store._write_record
    # Die after all files are undone, before the old record is put back.
    monkeypatch.setattr(store, "_write_record", die)
    with pytest.raises(Crash):
        store.cleanup(store.interrupted()[0])
    monkeypatch.setattr(store, "_write_record", real)
    store.cleanup(store.interrupted()[0])
    assert snapshot(paths.home) == before


@pytest.mark.parametrize("trashed", [0, 1, 2])
def test_crash_after_an_aside_was_trashed_finishes_the_install(
    store: FileRecordStore, paths: Paths, trashed: int,
) -> None:
    install_v1(store, paths)

    def work(journal: Any) -> None:
        aside = upgrade_to_v2(journal, paths)[trashed]
        shutil.rmtree(aside) if aside.is_dir() else aside.unlink()

    crash_install(store, paths, work, mode="upgrade", version="2.0")
    store.cleanup(store.interrupted()[0])

    record = store.get("demo")
    assert record is not None and record.state == "installed" and record.version == "2.0"
    assert (paths.opt / "demo" / "run").read_bytes() == b"v2"
    assert (paths.launchers / "demo.desktop").read_bytes() == b"new launcher"
    assert len(record.paths) == 4  # the staging entry is gone
    assert os.listdir(paths.records) == ["demo.json"]


def test_exception_after_an_aside_was_trashed_keeps_the_new_files(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    with pytest.raises(KeyboardInterrupt):
        with store.begin(make_plan(mode="upgrade", version="2.0")) as journal:
            shutil.rmtree(upgrade_to_v2(journal, paths)[0])
            raise KeyboardInterrupt
    record = store.get("demo")
    assert record is not None and record.state == "installed" and record.version == "2.0"
    assert (paths.opt / "demo" / "run").read_bytes() == b"v2"


def test_failed_final_write_rolls_back_completely(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    real = store._write_record

    def full_disk(record: Any) -> None:
        if record.state == "installed" and record.version == "2.0":
            raise OSError("disk full")
        real(record)

    monkeypatch.setattr(store, "_write_record", full_disk)
    with pytest.raises(OSError, match="disk full"):
        with store.begin(make_plan(mode="upgrade", version="2.0")) as journal:
            upgrade_to_v2(journal, paths)
    assert snapshot(paths.home) == before


# Records on disk are not trusted

def test_corrupt_and_mismatched_records_are_skipped(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    good = on_disk(paths)
    bad = {
        "broken": "{not json",
        "binary": "\udcff",
        "list": "[]",
        "other": json.dumps(good),  # id differs from the file name
        "Bad_Name": json.dumps({**good, "id": "Bad_Name"}),
        "types": json.dumps({**good, "id": "types", "paths": [{"path": 5, "type": "file"}]}),
        "state": json.dumps({**good, "id": "state", "state": "nope"}),
    }
    for name, text in bad.items():
        (paths.records / f"{name}.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    os.mkfifo(paths.records / "fifo.json")
    (paths.records / "folder.json").mkdir()
    assert [r.id for r in store.list()] == ["demo"]
    assert all(store.get(name) is None for name in bad)


def test_unsafe_ids(store: FileRecordStore, paths: Paths) -> None:
    victim = paths.records.parent / "victim.json"
    victim.write_text("{}")
    assert store.get("../victim") is None
    with pytest.raises(ValueError):
        store.remove("../victim")
    with pytest.raises(InstallError):
        with store.begin(make_plan("../victim")):
            pytest.fail("the block must not run")
    assert victim.read_text() == "{}"


def test_remove(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    store.remove("demo")
    store.remove("demo")
    assert store.list() == [] and os.listdir(paths.records) == []


def test_rollback_only_deletes_inside_allowed_folders(
    store: FileRecordStore, paths: Paths,
) -> None:
    outside = paths.home / "Documents"
    (outside / "sub").mkdir(parents=True)
    (outside / "sub" / "keep").write_bytes(b"k")
    (paths.opt / "parent-link").symlink_to(outside)
    (paths.opt / "dir-link").symlink_to(outside)
    (paths.desktop / "file-link").symlink_to(outside / "sub" / "keep")
    (paths.desktop / "keep-dir").mkdir()
    victim = paths.launchers / "victim.desktop"
    victim.write_bytes(b"v")
    before = snapshot(paths.home)

    with pytest.raises(InstallError):
        with store.begin(make_plan()) as journal:
            journal.created(outside / "sub" / "keep", "file")
            journal.created(outside, "dir")
            journal.created(paths.opt / ".." / ".." / "Documents", "dir")
            journal.created(paths.opt / "parent-link" / "sub", "dir")
            journal.created(paths.opt / "parent-link" / "sub" / "keep", "file")
            journal.created(paths.opt / "dir-link", "dir")
            journal.created(paths.desktop / "file-link", "file")
            journal.created(paths.desktop / "keep-dir", "file")  # not what was created
            for root in paths.allowed_roots():
                journal.created(root, "dir")
            # An aside pair leading outside must not remove or move anything.
            journal.moved_aside(outside / "sub" / "keep", victim)
            raise InstallError("boom")
    assert snapshot(paths.home) == before
    assert store.list() == []


def test_allowed_root_that_is_a_symlink_still_works(
    store: FileRecordStore, paths: Paths,
) -> None:
    real = paths.home / "disk"
    real.mkdir()
    paths.applications.rmdir()
    paths.applications.symlink_to(real)
    with pytest.raises(InstallError):
        with store.begin(make_plan()) as journal:
            put(journal, paths.applications / "demo.AppImage", b"a")
            raise InstallError("boom")
    assert os.listdir(real) == []


# A full disk

def full_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(path: Path, text: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(records, "_write_atomic", refuse)


def failed_upgrade_on_a_full_disk(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(InstallError, match="boom"):
        with store.begin(make_plan(mode="upgrade", version="2.0")) as journal:
            upgrade_to_v2(journal, paths)
            full_disk(monkeypatch)
            raise InstallError("boom")


def test_rollback_on_a_full_disk_is_never_taken_for_a_finished_install(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)
    before = snapshot(paths.home)
    old = store.get("demo")
    with monkeypatch.context() as patch:
        failed_upgrade_on_a_full_disk(store, paths, patch)
        assert (paths.records / "demo.journal-rollback").exists()
        assert store.get("demo").state == "installing"
        with pytest.raises(InstallError, match="No space"):
            store.cleanup(store.interrupted()[0])    # still full
    store.cleanup(store.interrupted()[0])
    assert store.get("demo") == old
    assert snapshot(paths.home) == before


def test_nothing_is_restored_if_the_rollback_cannot_be_marked(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
    fake_runner: Any, trash: Path,
) -> None:
    store.runner = fake_runner
    install_v1(store, paths)
    before = snapshot(paths.home)
    real = os.replace

    def replace(source: Any, target: Any) -> None:
        if str(target).endswith("-rollback"):
            raise OSError("no")
        real(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(records.os, "replace", replace)
        failed_upgrade_on_a_full_disk(store, paths, patch)
        assert (paths.opt / "demo" / "run").read_bytes() == b"v2"
        assert (paths.opt / ".demo.old-x1" / "run").read_bytes() == b"v1"
    store.cleanup(store.interrupted()[0])
    assert snapshot(paths.home) == before


def test_an_old_rollback_mark_does_not_count_for_a_new_install(
    store: FileRecordStore, paths: Paths,
) -> None:
    mark = paths.records / "demo.journal-rollback"
    mark.write_text("{}")

    def work(journal: Any) -> None:
        put(journal, paths.icons / "demo.png", b"i")
        assert not mark.exists()

    crash_install(store, paths, work)
    mark.write_text("{}")
    store.remove("demo")
    assert os.listdir(paths.records) == []


# Completion when nothing takes the old item's place

def change_kind(journal: Any, paths: Paths) -> Path:
    """The new version has another program path; the old folder has no successor."""
    put(journal, paths.applications / "demo.AppImage", b"v2")
    old = paths.opt / "demo.old-0000000a"
    journal.moved_aside(paths.opt / "demo", old)
    (paths.opt / "demo").rename(old)
    return old


def test_trashed_item_without_successor_counts_as_complete(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)
    real = store._write_record
    calls: list[int] = []

    def fail_once(record: Any) -> None:
        if record.state == "installed" and not calls:
            calls.append(1)
            raise InstallError("disk full")
        real(record)

    monkeypatch.setattr(store, "_write_record", fail_once)
    with store.begin(make_plan(version="2.0")) as journal:    # no error: it did finish
        shutil.rmtree(change_kind(journal, paths))
    assert calls
    assert store.get("demo").state == "installed" and store.get("demo").version == "2.0"
    assert (paths.applications / "demo.AppImage").read_bytes() == b"v2"


def test_completed_install_whose_record_cannot_be_saved(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)
    with monkeypatch.context() as patch:
        with pytest.raises(InstallError, match="was installed, but.*No space"):
            with store.begin(make_plan(version="2.0")) as journal:
                shutil.rmtree(change_kind(journal, paths))
                full_disk(patch)
    store.cleanup(store.interrupted()[0])
    assert store.get("demo").version == "2.0"
    assert (paths.applications / "demo.AppImage").read_bytes() == b"v2"


# Clean up of a complete install

def interrupted_upgrade(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    (paths.desktop / "demo.desktop").write_bytes(b"mine")

    def work(journal: Any) -> None:
        folder = paths.opt / "demo"
        old = paths.opt / "demo.old-0000000a"
        journal.moved_aside(folder, old)
        folder.rename(old)
        folder.mkdir()
        journal.created(folder, "dir", marker=True)
        copy = paths.desktop / "demo.desktop"
        aside = paths.desktop / "demo.desktop.old-0000000b"
        journal.moved_aside(copy, aside)
        copy.rename(aside)
        put(journal, copy, b"new copy")
        launcher = paths.launchers / "demo.desktop"
        gone = paths.launchers / "demo.desktop.old-0000000c"
        journal.moved_aside(launcher, gone)
        launcher.rename(gone)
        put(journal, launcher, b"new launcher")
        gone.unlink()    # trashed before the process died

    crash_install(store, paths, work, version="2.0")


def test_cleanup_of_a_complete_install_trashes_what_is_left(
    paths: Paths, store: FileRecordStore, fake_runner: Any,
) -> None:
    interrupted_upgrade(store, paths)

    def trash(argv: list[str]) -> None:
        item = Path(argv[-1])
        shutil.rmtree(item) if item.is_dir() else item.unlink()

    fake_runner.script("gio", trash)
    fresh = FileRecordStore(paths, fake_runner)
    fresh.cleanup(fresh.interrupted()[0])
    assert not list(paths.home.rglob("*.old-*"))
    record = fresh.get("demo")
    assert record.state == "installed" and "warnings" not in record.extra
    assert record.replaced == ["~/Desktop/demo.desktop"]    # the unmanaged one only


@pytest.mark.parametrize("with_runner", [False, True])
def test_cleanup_says_what_it_could_not_trash(
    paths: Paths, store: FileRecordStore, fake_runner: Any, with_runner: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    interrupted_upgrade(store, paths)
    fake_runner.script("gio", RunResult(1, b"", b"no trash here"))
    fresh = FileRecordStore(paths, fake_runner if with_runner else None)
    fresh.cleanup(fresh.interrupted()[0])
    record = fresh.get("demo")
    assert record.state == "installed" and record.replaced == []
    left = [paths.opt / "demo.old-0000000a", paths.desktop / "demo.desktop.old-0000000b"]
    assert len(record.extra["warnings"]) == 2
    assert all(path.exists() and str(path) in caplog.text for path in left)


def test_failed_removal_is_an_install_error(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(InstallError, match="read-only"):
        store.remove("demo")


@pytest.mark.parametrize("kind", ["archive", "appimage"])
def test_a_deleted_aside_without_a_new_program_rolls_back(
    store: FileRecordStore, paths: Paths, kind: str,
) -> None:
    """Killed between setting the program aside and placing the new one."""
    name = "demo" if kind == "archive" else "demo.AppImage"
    program = (paths.opt if kind == "archive" else paths.applications) / name
    with store.begin(make_plan()) as journal:
        put(journal, program, b"v1")
        put(journal, paths.launchers / "demo.desktop", b"launcher")
    old = store.get("demo")

    def work(journal: Any) -> None:
        temporary = (paths.opt / ".staging-abc" if kind == "archive"
                     else paths.applications / ".demo.AppImage.part")
        put(journal, temporary, b"v2")
        aside = program.with_name(f"{name}.old-x1")
        journal.moved_aside(program, aside)
        program.rename(aside)
        aside.unlink()    # the user deletes what looks like a leftover

    crash_install(store, paths, work, mode="upgrade", version="2.0")
    store.cleanup(store.interrupted()[0])

    assert store.get("demo") == old
    assert os.listdir(program.parent) == []


def test_a_trashed_item_that_is_not_replaced_keeps_a_repair(
    store: FileRecordStore, paths: Paths,
) -> None:
    program = paths.opt / "demo"
    copy = paths.desktop / "demo.desktop"
    with store.begin(make_plan()) as journal:
        put(journal, program, b"v1")
        put(journal, copy, b"copy")

    def work(journal: Any) -> None:    # a repair that keeps the program and drops the copy
        aside = copy.with_name(f"{copy.name}.old-x1")
        journal.moved_aside(copy, aside)
        copy.rename(aside)
        put(journal, paths.icons / "demo.png", b"icon")
        aside.unlink()

    crash_install(store, paths, work, mode="repair")
    store.cleanup(store.interrupted()[0])

    record = store.get("demo")
    assert record.state == "installed"
    recorded = {paths.home / p.path[2:] for p in record.paths}
    assert recorded == {program, paths.icons / "demo.png"}


@pytest.mark.parametrize("removable", [True, False])
def test_temporary_items_are_never_recorded(
    store: FileRecordStore, paths: Paths, monkeypatch: pytest.MonkeyPatch, removable: bool,
) -> None:
    staging = paths.opt / ".staging-abc"
    part = paths.applications / ".demo.AppImage.part"
    if not removable:
        def refuse(path: Path, type: str) -> None:
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(store, "_delete", refuse)
    with store.begin(make_plan()) as journal:
        staging.mkdir()
        journal.created(staging, "dir")
        put(journal, part, b"half")
        put(journal, paths.opt / "demo", b"program")

    record = store.get("demo")
    assert [p.path for p in record.paths] == ["~/.local/opt/demo"]
    assert staging.exists() is part.exists() is not removable
    warnings = record.extra.get("warnings", [])
    assert len(warnings) == (0 if removable else 2)
    assert removable or (str(staging) in warnings[0] and str(part) in warnings[1])


def test_a_repair_drops_recorded_temporary_items(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    staging = paths.opt / ".staging-abc"
    staging.mkdir()
    data = on_disk(paths)
    data["paths"].insert(0, {"path": "~/.local/opt/.staging-abc", "type": "dir",
                             "sha256": None, "marker": False})
    (paths.records / "demo.json").write_text(json.dumps(data))

    with store.begin(make_plan(mode="repair")) as journal:
        put(journal, paths.desktop / "demo.desktop", b"copy")

    assert not staging.exists()
    recorded = [p.path for p in store.get("demo").paths]
    assert "~/.local/opt/demo" in recorded and not any(".staging-" in p for p in recorded)


def test_a_program_of_the_other_kind_does_not_complete_an_install(
    store: FileRecordStore, paths: Paths,
) -> None:
    """AppImage to archive, killed after an unmanaged folder was set aside."""
    with store.begin(make_plan(kind="appimage")) as journal:
        put(journal, paths.applications / "demo.AppImage", b"v1")
    old = store.get("demo")
    folder = paths.opt / "demo"
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_bytes(b"not ours")

    def work(journal: Any) -> None:
        aside = folder.with_name("demo.old-x1")
        journal.moved_aside(folder, aside)
        folder.rename(aside)
        aside.unlink()

    crash_install(store, paths, work, kind="archive", mode="upgrade", version="2.0")
    store.cleanup(store.interrupted()[0])
    assert store.get("demo") == old


# Notes

@pytest.fixture
def installed(store: FileRecordStore, paths: Paths) -> Record:
    install_v1(store, paths)
    return store.get("demo")


def test_note_adds_to_extra(store: FileRecordStore, paths: Paths, installed: Record) -> None:
    store.note(installed, {"seen": ["a"]})
    # The caller's copy is older by now, but it is still the same installation.
    store.note(installed, {"seen": ["b", "a"], "other": 1})
    record = store.get("demo")
    assert record.extra == {"program": "run", "seen": ["a", "b"], "other": 1}
    assert replace(record, extra=installed.extra) == installed

    file = paths.records / "demo.json"
    before = file.stat().st_ino
    store.note(installed, {"seen": ["a"]})
    assert file.stat().st_ino == before    # nothing new, nothing written


@pytest.mark.parametrize("change", [
    {"version": "0.9"}, {"installed_at": "2020-01-01T00:00:00Z"}, {"source": {}},
    {"paths": []}, {"extra": {"proof": "other"}}, {"id": "missing"}, {"kind": "rpm"},
])
def test_note_leaves_another_installation_alone(store: FileRecordStore, paths: Paths,
                                                installed: Record, change: dict) -> None:
    before = snapshot(paths.records)
    store.note(replace(installed, **change), {"seen": ["a"]})
    assert snapshot(paths.records) == before


def test_note_leaves_an_unfinished_record_alone(store: FileRecordStore, paths: Paths) -> None:
    unfinished = record_from_json(json.dumps({
        "schema": 1, "id": "demo", "name": "Demo", "kind": "appimage", "version": "1",
        "state": "installing", "installed_at": "now", "source": {}, "paths": [],
        "replaced": [], "user_overrides": {}, "mime_types": [], "extra": {}}))
    store._write_record(unfinished)
    before = snapshot(paths.records)
    store.note(unfinished, {"seen": ["a"]})
    assert snapshot(paths.records) == before


def test_note_does_not_wait_for_a_busy_lock(store: FileRecordStore, paths: Paths,
                                            installed: Record) -> None:
    before = on_disk(paths)
    with records.locked(paths):
        started = time.monotonic()
        store.note(installed, {"seen": ["a"]})
        assert time.monotonic() - started < 1
    assert on_disk(paths) == before


# Clean up long after the crash

def used_install(store: FileRecordStore, paths: Paths) -> Path:
    """Killed with all files in place; the app is then used and saves something."""
    folder = paths.opt / "demo"

    def work(journal: Any) -> None:
        folder.mkdir()
        (folder / "run").write_bytes(b"v1")
        journal.created(folder, "dir", marker=True)
        put(journal, paths.launchers / "demo.desktop", b"launcher")

    crash_install(store, paths, work, kind="archive")
    (folder / "save").write_bytes(b"the user's")
    return folder


def test_cleanup_trashes_a_program_that_was_used(
    store: FileRecordStore, paths: Paths, fake_runner: Any, trash: Path,
) -> None:
    folder = used_install(store, paths)
    store.runner = fake_runner
    [pending] = store.interrupted()
    assert store.cleanup_effect(pending) == CleanupEffect(False, False, [folder])
    assert store.cleanup(pending) == []
    assert (trash / "demo" / "save").read_bytes() == b"the user's"
    assert not folder.exists() and not (paths.launchers / "demo.desktop").exists()
    assert store.list() == [] and store.cleanup_effect(pending) is None


@pytest.mark.parametrize("with_runner", [False, True])
@pytest.mark.parametrize("upgrade", [False, True])
def test_cleanup_never_deletes_a_program_it_cannot_trash(
    store: FileRecordStore, paths: Paths, fake_runner: Any, with_runner: bool, upgrade: bool,
) -> None:
    fake_runner.script("gio", RunResult(1, b"", b"no trash here"))
    folder = paths.opt / "demo"
    if upgrade:
        install_v1(store, paths)
        old = store.get("demo")
        crash_install(store, paths, lambda j: upgrade_to_v2(j, paths), mode="upgrade")
        (folder / "save").write_bytes(b"the user's")
    else:
        used_install(store, paths)
    store.runner = fake_runner if with_runner else None
    [pending] = store.interrupted()
    assert store.cleanup_effect(pending) == CleanupEffect(False, upgrade, [folder])
    [note] = store.cleanup(pending)
    [kept] = paths.opt.glob("demo.kept-*")
    assert str(kept) in note and (kept / "save").read_bytes() == b"the user's"
    if upgrade:
        assert (folder / "run").read_bytes() == b"v1" and store.get("demo") == old
    else:
        assert not folder.exists() and store.list() == []


def test_cleanup_repeated_after_a_restore_keeps_the_old_version(
    store: FileRecordStore, paths: Paths, fake_runner: Any, trash: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_v1(store, paths)
    crash_install(store, paths, lambda j: upgrade_to_v2(j, paths), mode="upgrade")
    store.runner = fake_runner
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_record", lambda record: (_ for _ in ()).throw(Crash))
        with pytest.raises(Crash):
            store.cleanup(store.interrupted()[0])
    [pending] = store.interrupted()
    assert store.cleanup_effect(pending) == CleanupEffect(False, True, [])
    store.cleanup(pending)
    assert (paths.opt / "demo" / "run").read_bytes() == b"v1"
    assert os.listdir(trash) == ["demo"]


def test_cleanup_effect_of_a_complete_install(store: FileRecordStore, paths: Paths) -> None:
    interrupted_upgrade(store, paths)
    before = snapshot(paths.home)
    assert store.cleanup_effect(store.interrupted()[0]) == CleanupEffect(
        True, False, [paths.opt / "demo.old-0000000a", paths.desktop / "demo.desktop.old-0000000b"])
    assert snapshot(paths.home) == before


def test_cleanup_reports_a_new_version_that_was_not_journalled(
    store: FileRecordStore, paths: Paths,
) -> None:
    install_v1(store, paths)
    folder = paths.opt / "demo"

    def work(journal: Any) -> None:
        journal.moved_aside(folder, paths.opt / "demo.old-0000000a")
        folder.rename(paths.opt / "demo.old-0000000a")
        folder.mkdir()

    crash_install(store, paths, work, mode="upgrade")
    [note] = store.cleanup(store.interrupted()[0])
    [kept] = paths.opt.glob("demo.kept-*")
    assert f"so it was kept. It is now at {kept}" in note


def test_cleanup_reports_what_was_never_journalled(store: FileRecordStore, paths: Paths) -> None:
    program = paths.applications / "demo.AppImage"
    launcher = paths.launchers / "demo.desktop"
    copy = paths.desktop / "demo.desktop"

    def work(journal: Any) -> None:
        program.write_bytes(b"v1")
        launcher.touch()
        copy.write_bytes(b"the user's")

    crash_install(store, paths, work, source_size=2,
                  source_sha256=hashlib.sha256(b"v1").hexdigest())
    notes = store.cleanup(store.interrupted()[0])
    assert [str(path) in note for path, note in zip([program, launcher], notes, strict=True)] == [
        True, True]
    assert program.exists() and launcher.exists() and copy.exists()
    assert "Look at it first" in notes[0] and "delete" not in "".join(notes)


@pytest.mark.parametrize("older_journal", [False, True])
def test_cleanup_never_names_what_was_there_before(
    store: FileRecordStore, paths: Paths, older_journal: bool,
) -> None:
    source = paths.applications / "demo.AppImage"    # the user's only copy
    source.write_bytes(b"v1")
    folder = paths.opt / "demo"                      # its record was set aside
    folder.mkdir()
    write_marker(folder, "demo")
    (paths.launchers / "demo.desktop").touch()
    (paths.opt / "demo.kept-0000000a").mkdir()
    icon = paths.icons / "demo.png"
    crash_install(store, paths, lambda journal: icon.touch(), source=source, source_size=2,
                  source_sha256=hashlib.sha256(b"v1").hexdigest())
    if older_journal:    # it does not say what was there
        file = paths.records / "demo.journal"
        data = json.loads(file.read_text())
        del data["existed"]
        file.write_text(json.dumps(data))
    notes = store.cleanup(store.interrupted()[0])
    if older_journal:
        assert notes == []
    else:
        [note] = notes
        assert str(icon) in note
    assert source.exists() and folder.exists() and icon.exists()


def test_left_items(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    folder, old = paths.opt / "demo", paths.opt / "demo.old-0000000a"
    staging, unclaimed = paths.opt / ".staging-a", paths.opt / ".staging-c"

    def work(journal: Any) -> None:
        staging.mkdir()
        write_marker(staging, "demo")
        (paths.opt / ".staging-b").mkdir()    # of another app
        write_marker(paths.opt / ".staging-b", "other")
        unclaimed.mkdir()                     # as in the middle of unpacking
        journal.moved_aside(folder, old)
        folder.rename(old)

    crash_install(store, paths, work, mode="upgrade")
    assert store.left_items("demo") == [staging, old]
    (paths.records / "demo.json").write_text("{")
    assert store.left_items("demo") == [staging, unclaimed, old]


# Records and journals that cannot be read

@pytest.mark.parametrize("text", ['{"schema": 2}', "{"])
def test_an_unreadable_record_is_shown_and_never_overwritten(
    store: FileRecordStore, paths: Paths, text: str,
) -> None:
    install_v1(store, paths)
    file = paths.records / "demo.json"
    file.write_text(text)
    before = snapshot(paths.home)
    assert store.list() == [] and store.unreadable() == ["demo"]
    with pytest.raises(InstallError, match="cannot be read"):
        with store.begin(make_plan(mode="upgrade")):
            pytest.fail("the block must not run")
    assert snapshot(paths.home) == before

    kept = store.set_aside("demo")
    assert kept.read_text() == text and kept.name.startswith("demo.json.unreadable-")
    assert store.unreadable() == [] and (paths.opt / "demo" / "run").exists()
    with store.begin(make_plan()):    # the way on
        pass
    assert store.get("demo").state == "installed" and kept.read_text() == text


def test_a_usable_record_is_not_set_aside(store: FileRecordStore, paths: Paths) -> None:
    install_v1(store, paths)
    crash_install(store, paths, lambda j: put(j, paths.icons / "b.png", b"i"), app_id="b")
    before = snapshot(paths.home)
    for app_id in ("demo", "b", "missing"):
        with pytest.raises(InstallError, match="changed"):
            store.set_aside(app_id)
    with pytest.raises(ValueError):
        store.set_aside("../demo")
    assert snapshot(paths.home) == before


@pytest.mark.parametrize("damage", ["cut", "gone", "marked"])
def test_cleanup_without_a_usable_journal_changes_nothing(
    store: FileRecordStore, paths: Paths, damage: str,
) -> None:
    install_v1(store, paths)
    folder, old = paths.opt / "demo", paths.opt / "demo.old-0000000a"

    def work(journal: Any) -> None:
        journal.moved_aside(folder, old)
        folder.rename(old)
        folder.mkdir()
        journal.created(folder, "dir", marker=True)

    crash_install(store, paths, work, mode="upgrade")
    journal = paths.records / "demo.journal"
    if damage == "gone":
        journal.unlink()
    else:
        journal.write_text("{")
    if damage == "marked":
        journal.rename(paths.records / "demo.journal-rollback")
    before = snapshot(paths.home)
    [pending] = store.interrupted()
    for action in (store.cleanup_effect, store.cleanup):
        with pytest.raises(UnusableJournal, match="nothing was changed") as error:
            action(pending)
        assert str(old) in str(error.value)
    assert snapshot(paths.home) == before

    store.set_aside("demo")
    assert store.list() == [] and store.unreadable() == []
    assert folder.exists() and (old / "run").read_bytes() == b"v1"
    unreadable = list(paths.records.glob("*.unreadable-*"))
    assert len(unreadable) == (1 if damage == "gone" else 2) == len(os.listdir(paths.records))


def test_the_rollback_mark_still_counts_as_a_journal(store: FileRecordStore, paths: Paths) -> None:
    crash_install(store, paths, lambda j: put(j, paths.icons / "demo.png", b"i"))
    (paths.records / "demo.journal").rename(paths.records / "demo.journal-rollback")
    assert store.cleanup(store.interrupted()[0]) == []
    assert store.list() == [] and os.listdir(paths.records) == []
