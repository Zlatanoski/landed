from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from app_installer import safety
from app_installer.handlers.base import Cancelled, Context, InstallError
from app_installer.model import RecordedPath, shorten_path
from app_installer.paths import Paths
from app_installer.system import RunError, RunResult

APP = "demo"
ACTIONS = [safety.check_recorded, safety.guarded_trash, safety.guarded_delete]


class Progress:
    def __init__(self, cancel: bool = False) -> None:
        self.cancel = cancel
        self.fractions: list[float | None] = []

    def step(self, text: str, fraction: float | None = None) -> None:
        self.fractions.append(fraction)

    def cancelled(self) -> bool:
        return self.cancel


def make_file(ctx: Context, path: Path, data: bytes = b"content") -> RecordedPath:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return RecordedPath(shorten_path(path, ctx.paths.home), "file",
                        hashlib.sha256(data).hexdigest())


def make_dir(ctx: Context, path: Path, app_id: str | None = APP) -> RecordedPath:
    path.mkdir(parents=True)
    (path / "program").write_text("x")
    if app_id is not None:
        safety.write_marker(path, app_id)
    return RecordedPath(shorten_path(path, ctx.paths.home), "dir", None, True)


def assert_refused(ctx: Context, recorded: RecordedPath, *, force: bool = True) -> None:
    """Every action refuses, nothing is run and nothing disappears."""
    path = Path(recorded.path.replace("~", str(ctx.paths.home), 1))
    for action in ACTIONS:
        with pytest.raises(safety.SafetyError):
            action(recorded, ctx, app_id=APP, force=force)
        assert os.path.lexists(path)
    assert ctx.runner.calls == []


def test_exceptions_are_install_errors() -> None:
    assert issubclass(safety.SafetyError, InstallError)
    assert issubclass(safety.ChangedFile, safety.SafetyError)
    assert issubclass(safety.TrashFailed, InstallError)


# Hashing and archive names

def test_sha256_file(tmp_path: Path) -> None:
    data = os.urandom(3 * 1024 * 1024)
    path = tmp_path / "f"
    path.write_bytes(data)
    progress = Progress()
    assert safety.sha256_file(path, progress) == hashlib.sha256(data).hexdigest()
    assert progress.fractions[-1] == 1.0 and len(progress.fractions) == 3
    with pytest.raises(Cancelled):
        safety.sha256_file(path, Progress(cancel=True))


def test_sha256_file_rejects_a_fifo_without_hanging(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(safety.SafetyError):
        safety.sha256_file(tmp_path / "pipe")


@pytest.mark.parametrize("name", [
    "a", "dir/file", "./a", ".", "dir/", "..a/b..", "ünïcode/é", "a" * 4096,
    "a/" * 200, "./" * 300 + "a",
])
def test_good_member_paths(name: str) -> None:
    assert safety.check_member_path(name) is None


@pytest.mark.parametrize("name", [
    "", "/etc/passwd", "..", "../a", "a/../b", "a/..", "a\0b", "a\nb", "a\x1b", "a\x7f",
    "a" * 4097, "é" * 2049, "a/" * 201,
])
def test_bad_member_paths(name: str) -> None:
    notice = safety.check_member_path(name)
    assert notice is not None and notice.code and notice.message


@pytest.mark.parametrize("member,target,hard,expected", [
    ("lib.so", "lib.so.1", False, True),
    ("a/b/link", "../c", False, True),
    ("a/b/link", "../../c", False, True),
    ("a/b/link", "../../../c", False, False),
    ("a/link", "./", False, True),
    ("link", "./", False, True),
    ("link", "./..", False, False),
    ("a/link", "x/../../y", False, True),
    ("a/link", "x/../../../y", False, False),
    ("a/link", "../../a/y", False, False),      # leaves the root, even if it returns
    ("./a/link", "../../y", False, False),      # "./" adds no depth
    ("a//link", "../../y", False, False),       # neither does "//"
    ("a/link", "", False, False),
    ("a/link", "/etc/passwd", False, False),
    ("a/b/link", "c/d", True, True),
    ("a/b/link", "../c", True, False),          # hard links start at the root
    ("link", "c/../../d", True, False),
    ("link", "", True, False),
])
def test_link_stays_inside(member: str, target: str, hard: bool, expected: bool) -> None:
    assert safety.link_stays_inside(member, target, hard=hard) is expected


def test_is_inside(tmp_path: Path) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "out").symlink_to(outside)
    (tmp_path / "alias").symlink_to(root)
    assert safety.is_inside(root / "f", root)
    assert safety.is_inside(root / "out", root)            # the final link is not followed
    assert not safety.is_inside(root / "out" / "f", root)  # earlier ones are
    assert safety.is_inside(tmp_path / "alias" / "f", root)
    assert safety.is_inside(root / "f", tmp_path / "alias")
    assert not safety.is_inside(root, root)
    assert not safety.is_inside(root / "..", root)
    assert not safety.is_inside(tmp_path / "rootless", root)


# Marker

def test_marker_round_trip(tmp_path: Path) -> None:
    assert safety.read_marker(tmp_path) is None
    safety.write_marker(tmp_path, APP)
    assert (tmp_path / safety.MARKER_NAME).name == ".app-installer.json"
    assert safety.read_marker(tmp_path) == APP


@pytest.mark.parametrize("content", [
    b"", b"not json", b"[]", b'{"id": 5}', b"{}", b"\xff", b"[" * 4000,
    b'{"id": "demo", "pad": "' + b"x" * 5000 + b'"}',
])
def test_invalid_marker_counts_as_missing(tmp_path: Path, content: bytes) -> None:
    (tmp_path / safety.MARKER_NAME).write_bytes(content)
    assert safety.read_marker(tmp_path) is None


def test_symlink_and_fifo_markers(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text('{"id": "demo"}')
    folder = tmp_path / "folder"
    folder.mkdir()
    marker = folder / safety.MARKER_NAME
    marker.symlink_to(real)
    assert safety.read_marker(folder) is None
    safety.write_marker(folder, "other")        # replaces the link, leaves its target
    assert real.read_text() == '{"id": "demo"}' and not marker.is_symlink()
    assert safety.read_marker(folder) == "other"
    marker.unlink()
    os.mkfifo(marker)
    assert safety.read_marker(folder) is None


# Guarded trash and delete: success

def test_trash_matching_file_and_folder(ctx: Context) -> None:
    file = ctx.paths.applications / "-demo.AppImage"
    folder = ctx.paths.opt / APP
    safety.check_recorded(make_file(ctx, file), ctx, app_id=APP)
    assert ctx.runner.calls == []
    safety.guarded_trash(make_file(ctx, file), ctx, app_id=APP)
    safety.guarded_trash(make_dir(ctx, folder), ctx, app_id=APP)
    assert ctx.runner.argvs() == [["/usr/bin/gio", "trash", "--", str(file)],
                                  ["/usr/bin/gio", "trash", "--", str(folder)]]
    assert [c.timeout for c in ctx.runner.calls] == [30, 30]


def test_every_allowed_folder_is_accepted(ctx: Context) -> None:
    for root in ctx.paths.allowed_roots():
        safety.guarded_trash(make_file(ctx, root / "f"), ctx, app_id=APP)
    assert len(ctx.runner.calls) == 5


def test_delete_matching_file_and_folder(ctx: Context) -> None:
    file = ctx.paths.desktop / "demo.desktop"
    folder = ctx.paths.opt / APP
    safety.guarded_delete(make_file(ctx, file), ctx, app_id=APP)
    safety.guarded_delete(make_dir(ctx, folder), ctx, app_id=APP)
    assert not file.exists() and not folder.exists()
    assert ctx.paths.desktop.is_dir() and ctx.paths.opt.is_dir()
    assert ctx.runner.calls == []


def test_delete_handles_read_only_folders_and_does_not_follow_links(
        ctx: Context, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    outside.chmod(0o500)
    folder = ctx.paths.opt / APP
    recorded = make_dir(ctx, folder)
    deep = folder / "ro" / "deeper"
    deep.mkdir(parents=True)
    (deep / "f").write_text("x")
    (folder / "ro" / "link").symlink_to(outside)
    (folder / "filelink").symlink_to(outside / "keep")
    closed = folder / "closed"
    closed.mkdir()
    (closed / "f").write_text("x")
    closed.chmod(0)
    deep.chmod(0o500)
    (folder / "ro").chmod(0o500)
    folder.chmod(0o500)
    try:
        safety.guarded_delete(recorded, ctx, app_id=APP)
        assert not folder.exists()
        assert (outside / "keep").read_text() == "x"
        assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    finally:
        outside.chmod(0o700)


@pytest.mark.parametrize("obstacle", ["item", "late", "crash"])
def test_a_permanent_delete_that_stops_can_be_repeated(
        ctx: Context, monkeypatch: pytest.MonkeyPatch, obstacle: str) -> None:
    folder = ctx.paths.opt / APP
    recorded = replace(make_dir(ctx, folder), marker=True)
    (folder / "zz").mkdir()
    (folder / "zz" / "f").write_text("x")
    real = Path.rmdir

    def rmdir(path: Path) -> None:
        if obstacle == "late":    # a running app writes something at the last moment
            (path / "new").write_text("x")
        elif obstacle == "crash":
            raise KeyboardInterrupt
        real(path)

    def refuse(path: Path) -> None:
        raise OSError(16, "Device or resource busy")

    with monkeypatch.context() as patch:
        if obstacle == "item":
            patch.setattr(safety, "delete_tree", refuse)
        else:
            patch.setattr(Path, "rmdir", rmdir)
        with pytest.raises(KeyboardInterrupt if obstacle == "crash" else InstallError):
            safety.guarded_delete(recorded, ctx, app_id=APP)
    if obstacle == "crash":
        assert list(folder.iterdir()) == []
    else:
        assert safety.read_marker(folder) == APP
    safety.guarded_delete(recorded, ctx, app_id=APP)
    assert not folder.exists()


def test_only_an_empty_install_folder_may_lack_its_marker(ctx: Context) -> None:
    recorded = replace(make_dir(ctx, ctx.paths.opt / APP, None), marker=True)
    for file in (ctx.paths.opt / APP).iterdir():
        file.unlink()
    safety.check_recorded(recorded, ctx, app_id=APP)
    (ctx.paths.opt / APP / "mine").write_text("x")
    assert_refused(ctx, recorded)
    with pytest.raises(safety.SafetyError, match="move it somewhere else, then uninstall again"):
        safety.check_recorded(recorded, ctx, app_id=APP)
    (ctx.paths.opt / APP / "mine").unlink()
    assert_refused(ctx, replace(recorded, marker=False))


def test_missing_paths_are_quiet(ctx: Context) -> None:
    for path, type in [(ctx.paths.applications / "gone", "file"),
                       (ctx.paths.opt / "gone", "dir"),
                       (ctx.paths.icons / "no" / "such" / "file", "file")]:
        recorded = RecordedPath(shorten_path(path, ctx.paths.home), type, None)
        for action in ACTIONS:
            action(recorded, ctx, app_id=APP)
    assert ctx.runner.calls == []


def test_allowed_folder_behind_a_symlinked_home(ctx: Context, tmp_path: Path) -> None:
    link = tmp_path / "homelink"
    link.symlink_to(ctx.paths.home)
    linked = replace(ctx, paths=Paths.from_env({"HOME": str(link)}))
    recorded = make_file(linked, linked.paths.applications / "demo")
    assert recorded.path == "~/Applications/demo"
    safety.guarded_trash(recorded, linked, app_id=APP)
    assert linked.runner.argvs() == [["/usr/bin/gio", "trash", "--", str(link / "Applications/demo")]]


def test_allowed_folder_that_is_itself_a_symlink(ctx: Context, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    ctx.paths.desktop.symlink_to(tmp_path / "elsewhere")
    safety.guarded_delete(make_file(ctx, ctx.paths.desktop / "f"), ctx, app_id=APP)
    assert list((tmp_path / "elsewhere").iterdir()) == []


# Guarded trash and delete: refusals

@pytest.mark.parametrize("place", ["Documents/f", ".bashrc", ".local/optional/f"])
def test_refuses_outside_the_allowed_folders(ctx: Context, place: str) -> None:
    assert_refused(ctx, make_file(ctx, ctx.paths.home / place))


def test_refuses_outside_even_when_missing(ctx: Context) -> None:
    with pytest.raises(safety.SafetyError):
        safety.guarded_trash(RecordedPath("~/Documents/gone", "file", None), ctx, app_id=APP)


@pytest.mark.parametrize("text", [
    "~/Desktop/../.bashrc", "~/Desktop/x/../f", "~//etc/passwd", "relative/f",
    "/etc/passwd", "~/Desktop/a\0b",
])
def test_refuses_bad_recorded_paths(ctx: Context, text: str) -> None:
    ctx.paths.desktop.mkdir(parents=True)
    for action in ACTIONS:
        with pytest.raises(safety.SafetyError):
            action(RecordedPath(text, "file", None), ctx, app_id=APP, force=True)
    assert ctx.runner.calls == []


@pytest.mark.parametrize("name", ["applications", "opt", "launchers", "icons", "desktop"])
def test_never_touches_an_allowed_folder_itself(ctx: Context, name: str) -> None:
    root = getattr(ctx.paths, name)
    root.mkdir(parents=True)
    safety.write_marker(root, APP)
    assert_refused(ctx, RecordedPath(shorten_path(root, ctx.paths.home), "dir", None, True))


def test_never_touches_a_folder_containing_an_allowed_folder(ctx: Context) -> None:
    inner = ctx.paths.opt / APP
    nested = replace(ctx, paths=replace(ctx.paths, icons=inner / "icons"))
    assert_refused(nested, make_dir(nested, inner))


@pytest.mark.parametrize("location", ["outside", "inside"])
def test_refuses_a_symlink(ctx: Context, location: str) -> None:
    target = make_file(ctx, ctx.paths.applications / "real")
    folder = ctx.paths.home if location == "outside" else ctx.paths.desktop
    folder.mkdir(exist_ok=True)
    link = folder / "link"
    link.symlink_to(ctx.paths.applications / "real")
    assert_refused(ctx, replace(target, path=shorten_path(link, ctx.paths.home)))


def test_refuses_a_symlinked_folder_with_a_matching_marker(ctx: Context) -> None:
    make_dir(ctx, ctx.paths.opt / "real")
    (ctx.paths.opt / APP).symlink_to(ctx.paths.opt / "real")
    assert_refused(ctx, RecordedPath("~/.local/opt/demo", "dir", None, True))


@pytest.mark.parametrize("target_is_allowed", [False, True])
def test_refuses_a_symlinked_parent(ctx: Context, target_is_allowed: bool) -> None:
    real = ctx.paths.applications if target_is_allowed else ctx.paths.home / "Documents"
    recorded = make_file(ctx, real / "f")
    ctx.paths.desktop.mkdir()
    (ctx.paths.desktop / "sub").symlink_to(real)
    assert_refused(ctx, replace(recorded, path="~/Desktop/sub/f"))
    assert (real / "f").exists()


@pytest.mark.parametrize("marker", [None, "other-app"])
def test_refuses_a_folder_without_the_right_marker(ctx: Context, marker: str | None) -> None:
    recorded = make_dir(ctx, ctx.paths.opt / APP, marker)
    assert_refused(ctx, recorded)
    # The marker is required even if the record does not ask for one.
    assert_refused(ctx, replace(recorded, marker=False))


def test_refuses_a_folder_not_directly_in_opt(ctx: Context) -> None:
    assert_refused(ctx, make_dir(ctx, ctx.paths.opt / "a" / "b"))
    assert_refused(ctx, make_dir(ctx, ctx.paths.desktop / "folder"))


def test_refuses_a_changed_type(ctx: Context) -> None:
    file = make_file(ctx, ctx.paths.opt / "f")
    folder = make_dir(ctx, ctx.paths.opt / APP)
    assert_refused(ctx, replace(file, type="dir"))
    assert_refused(ctx, replace(folder, type="file"))


def test_changed_file_needs_force(ctx: Context) -> None:
    path = ctx.paths.launchers / "demo.desktop"
    recorded = make_file(ctx, path)
    path.write_bytes(b"edited")
    for action in ACTIONS:
        with pytest.raises(safety.ChangedFile) as caught:
            action(recorded, ctx, app_id=APP)
        assert caught.value.path == path and path.exists()
    assert ctx.runner.calls == []
    safety.check_recorded(recorded, ctx, app_id=APP, force=True)
    safety.guarded_trash(recorded, ctx, app_id=APP, force=True)
    assert ctx.runner.argvs() == [["/usr/bin/gio", "trash", "--", str(path)]]
    safety.guarded_delete(recorded, ctx, app_id=APP, force=True)
    assert not path.exists()


def test_file_without_a_recorded_hash_counts_as_changed(ctx: Context) -> None:
    recorded = replace(make_file(ctx, ctx.paths.desktop / "f"), sha256=None)
    with pytest.raises(safety.ChangedFile):
        safety.guarded_trash(recorded, ctx, app_id=APP)


@pytest.mark.parametrize("reply", [RunResult(1, b"", b"no trash here"),
                                   RunError("gio timed out")])
def test_trash_failure(ctx: Context, reply: object) -> None:
    ctx.runner.script("gio", reply)
    path = ctx.paths.applications / "f"
    with pytest.raises(safety.TrashFailed) as caught:
        safety.guarded_trash(make_file(ctx, path), ctx, app_id=APP)
    assert caught.value.path == path and path.exists()
    aside = safety.rename_aside(path)
    with pytest.raises(safety.TrashFailed) as caught:
        safety.trash_aside(aside, ctx)
    assert caught.value.path == aside and aside.exists()


# Renaming aside

def test_rename_and_restore(tmp_path: Path) -> None:
    path = tmp_path / "app"
    path.write_text("old")
    planned = safety.aside_name(path)
    assert planned.parent == tmp_path and planned.name.startswith("app.old-")
    assert not planned.exists() and path.exists()
    assert safety.rename_aside(path, planned) == planned
    assert not path.exists() and planned.read_text() == "old"
    safety.restore_aside(planned, path)
    assert path.read_text() == "old" and not planned.exists()
    other = safety.rename_aside(path)
    assert other != planned and other.name.startswith("app.old-")


def test_rename_and_restore_never_overwrite(tmp_path: Path) -> None:
    path, taken = tmp_path / "app", tmp_path / ".app.old-1"
    path.write_text("new")
    taken.write_text("old")
    with pytest.raises(safety.SafetyError):
        safety.rename_aside(path, taken)
    with pytest.raises(safety.SafetyError):
        safety.restore_aside(taken, path)
    with pytest.raises(safety.SafetyError):
        safety.rename_aside(path, tmp_path / "elsewhere" / ".app.old-2")
    assert path.read_text() == "new" and taken.read_text() == "old"


def test_restore_when_the_rename_never_happened(tmp_path: Path) -> None:
    path = tmp_path / "app"
    path.write_text("x")
    safety.restore_aside(safety.aside_name(path), path)
    assert path.read_text() == "x"
    with pytest.raises(safety.SafetyError):
        safety.restore_aside(tmp_path / ".gone.old-1", tmp_path / "gone")


@pytest.mark.parametrize("kind", ["file", "folder", "symlink", "dangling"])
def test_trash_aside(ctx: Context, tmp_path: Path, kind: str) -> None:
    path = ctx.paths.desktop / "thing"
    path.parent.mkdir()
    if kind == "file":
        path.write_text("unmanaged")
    elif kind == "folder":
        path.mkdir()
    else:
        path.symlink_to(tmp_path if kind == "symlink" else tmp_path / "nothing")
    aside = safety.rename_aside(path)
    safety.trash_aside(aside, ctx)
    assert ctx.runner.argvs() == [["/usr/bin/gio", "trash", "--", str(aside)]]
    assert ctx.runner.calls[0].timeout == 30


def test_trash_aside_deeper_and_missing(ctx: Context) -> None:
    deep = ctx.paths.opt / "a" / "b"
    make_file(ctx, deep / ".f.old-00ff00ff")
    safety.trash_aside(deep / ".f.old-00ff00ff", ctx)
    safety.trash_aside(deep / ".gone.old-00ff00ff", ctx)
    assert len(ctx.runner.calls) == 1


def test_trash_aside_refusals(ctx: Context) -> None:
    outside = ctx.paths.home / "Documents"
    make_file(ctx, outside / ".f.old-1")
    make_file(ctx, ctx.paths.desktop / "not-aside")
    (ctx.paths.desktop / "sub").symlink_to(outside)
    for path in [outside / ".f.old-1", ctx.paths.desktop / "not-aside",
                 ctx.paths.desktop / "sub" / ".f.old-1", ctx.paths.desktop,
                 ctx.paths.desktop / ".." / "Documents" / ".f.old-1",
                 ctx.paths.desktop / "f.old-version"]:    # a name we never make
        with pytest.raises(safety.SafetyError):
            safety.trash_aside(path, ctx)
    assert ctx.runner.calls == []


@pytest.mark.parametrize("name,expected", [
    ("demo.desktop", "demo.desktop.old-"), (".hidden", "hidden.old-"), ("é" * 127, "é"),
])
def test_aside_names_are_visible_and_fit(tmp_path: Path, name: str, expected: str) -> None:
    path = tmp_path / name
    path.write_text("x")
    aside = safety.aside_name(path)
    assert aside.name.startswith(expected) and not aside.name.endswith(".desktop")
    assert len(os.fsencode(aside.name)) <= 255
    safety.rename_aside(path, aside)
