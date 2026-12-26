"""Path, symlink and marker checks; hashing; guarded trash and delete."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app_installer.handlers.base import Cancelled, Context, InstallError, Progress
from app_installer.model import Notice, Record, RecordedPath, expand_path
from app_installer.paths import Paths
from app_installer.system import RunError

MARKER_NAME = ".app-installer.json"
GIO = "/usr/bin/gio"
GIO_TIMEOUT = 30
MAX_MEMBER_PATH_BYTES = 4096
_MAX_MARKER_BYTES = 4096
_HASH_CHUNK = 1024 * 1024
# The visible form made by aside_name, and the hidden one of earlier versions.
_ASIDE_NAME = re.compile(r".+\.old-[0-9a-f]{8}|\..+\.old-[A-Za-z0-9_-]+", re.DOTALL)
_MAX_NAME_BYTES = 255
_MAX_MEMBER_DEPTH = 200


class SafetyError(InstallError):
    """A path failed a check, so nothing was done with it."""


class ChangedFile(SafetyError):
    """A recorded file no longer has its recorded content."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"{path} was changed after it was installed")
        self.path = path


class TrashFailed(InstallError):
    """gio could not move the item to the trash; the caller may offer to delete it."""

    def __init__(self, path: Path, reason: str = "") -> None:
        detail = f": {reason}" if reason else ""
        super().__init__(f"could not move {path} to the trash{detail}")
        self.path = path


# Hashing

def sha256_file(path: Path, progress: Progress | None = None) -> str:
    """Hex SHA-256 of a regular file. Raises Cancelled, SafetyError or OSError."""
    # O_NONBLOCK: opening a FIFO must not hang before we can reject it.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise SafetyError(f"{path} is not a regular file")
        digest = hashlib.sha256()
        done = 0
        while True:
            if progress is not None and progress.cancelled():
                raise Cancelled()
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
            done += len(chunk)
            if progress is not None:
                fraction = min(1.0, done / info.st_size) if info.st_size else None
                progress.step("Checking file", fraction)


# Archive member names

def check_member_path(name: str) -> Notice | None:
    """A blocker for an archive member name that must not be extracted, else None."""
    if len(name.encode("utf-8", "surrogateescape")) > MAX_MEMBER_PATH_BYTES:
        return Notice("path-too-long", "The archive contains a path that is too long.")
    if any(unicodedata.category(char) == "Cc" for char in name):
        return Notice("path-control-chars",
                      f"The archive contains a name with control characters: {name!r}")
    if not name:
        return Notice("path-empty", "The archive contains an entry without a name.")
    if name.startswith("/"):
        return Notice("path-absolute", f"The archive contains an absolute path: {name}")
    if ".." in name.split("/"):
        return Notice("path-parent", f"The archive contains a path with '..': {name}")
    # Deleting a tree keeps a file descriptor open per level.
    if sum(part not in ("", ".") for part in name.split("/")) > _MAX_MEMBER_DEPTH:
        return Notice("path-too-deep", "The archive contains folders nested too deeply.")
    return None


def link_stays_inside(member_path: str, target: str, *, hard: bool = False) -> bool:
    """Whether a link in an archive points inside the archive root.

    Purely lexical. A symlink target is relative to the member's folder; a tar
    hard-link target (hard=True) is relative to the archive root.
    """
    if not target or target.startswith("/") or "\0" in target:
        return False
    stack: list[str] = []
    base = [] if hard else member_path.split("/")[:-1]
    for part in [*base, *target.split("/")]:
        if part in ("", "."):
            continue
        if part != "..":
            stack.append(part)
        elif stack:
            stack.pop()
        else:
            return False
    return True


# Locations

def is_inside(path: Path, root: Path) -> bool:
    """Whether path is strictly below root.

    Symlinks are followed in root and in the folders leading to path, but not in
    the last component of path.
    """
    if ".." in path.parts:
        return False
    real = Path(os.path.realpath(path.parent)) / path.name
    real_root = Path(os.path.realpath(root))
    return real != real_root and real.is_relative_to(real_root)


def _lstat_allowed(path: Path, ctx: Context) -> os.stat_result | None:
    """Check where path is, then lstat it; None if it no longer exists.

    The path must be strictly inside an allowed folder with no symlinked folder
    between the two. The allowed folder itself may be reached through symlinks.
    """
    if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
        raise SafetyError(f"{str(path)!r} is not a plain absolute path")
    roots = ctx.paths.allowed_roots()
    if any(root.is_relative_to(path) for root in roots):
        raise SafetyError(f"{path} is, or contains, one of the app's folders")
    above = [root for root in roots if path.is_relative_to(root)]
    if not above:
        raise SafetyError(f"{path} is outside the folders the app manages")
    current = max(above, key=lambda root: len(root.parts))

    *folders, name = path.relative_to(current).parts
    try:
        for folder in folders:
            current /= folder
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode):
                raise SafetyError(f"{current} is a symlink, so {path} is left alone")
        return os.lstat(current / name)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as error:
        raise SafetyError(f"cannot check {path}: {error}") from error


def old_desktop_copies(record: Record, paths: Paths) -> list[Path]:
    """Recorded Desktop copies in an earlier Desktop folder. The app leaves them alone.

    Only a file named <id>.desktop outside the allowed folders counts, and only if the
    record also holds the launcher in the current launchers folder: it could otherwise
    be the launcher itself. Any other path out there must still be refused.
    """
    name = f"{record.id}.desktop"
    roots = paths.allowed_roots()
    files = [expand_path(p.path, paths.home) for p in record.paths if p.type == "file"]
    if paths.launchers / name not in files:
        return []
    return [path for path in files
            if path.name == name and path.is_absolute() and ".." not in path.parts
            and not any(path.is_relative_to(root) or root.is_relative_to(path)
                        for root in roots)]


# Marker

def write_marker(folder: Path, app_id: str) -> None:
    """Mark folder as installed by this app under app_id."""
    marker = folder / MARKER_NAME
    try:
        # An archive may ship its own marker, even as a symlink: never write through it.
        marker.unlink(missing_ok=True)
        with marker.open("x", encoding="utf-8") as handle:
            json.dump({"id": app_id}, handle)
    except OSError as error:
        raise SafetyError(f"cannot write {marker}: {error}") from error


def read_marker(folder: Path) -> str | None:
    """The app id in folder's marker; None if it is missing or not trustworthy."""
    try:
        fd = os.open(folder / MARKER_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(_MAX_MARKER_BYTES + 1)
        if len(raw) > _MAX_MARKER_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    app_id = data.get("id") if isinstance(data, dict) else None
    return app_id if isinstance(app_id, str) else None


# Guarded trash and delete

def _checked_target(recorded: RecordedPath, ctx: Context, app_id: str,
                    force: bool) -> Path | None:
    """The path to act on, or None if it is already gone. Raises if a check fails."""
    path = expand_path(recorded.path, ctx.paths.home)
    info = _lstat_allowed(path, ctx)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise SafetyError(f"{path} is a symlink")
    if recorded.type == "dir":
        if not stat.S_ISDIR(info.st_mode):
            raise SafetyError(f"{path} is no longer a folder")
        if path.parent != ctx.paths.opt:
            raise SafetyError(f"{path} is not directly inside {ctx.paths.opt}")
        # A permanent delete that stopped at the very end leaves an empty folder.
        if read_marker(path) != app_id and not (recorded.marker and _is_empty(path)):
            raise SafetyError(
                f"{path} has no marker saying it belongs to {app_id}. An uninstall may have "
                "stopped half-way, or something else put the folder there. Look at what is in "
                "it, move it somewhere else, then uninstall again.")
    elif recorded.type == "file":
        if not stat.S_ISREG(info.st_mode):
            raise SafetyError(f"{path} is no longer a regular file")
        if not force:
            try:
                digest = sha256_file(path)
            except OSError as error:
                raise SafetyError(f"cannot read {path}: {error}") from error
            if digest != recorded.sha256:
                raise ChangedFile(path)
    else:
        raise SafetyError(f"{path} has an unknown type in the record: {recorded.type!r}")
    return path


def _is_empty(folder: Path) -> bool:
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def check_recorded(recorded: RecordedPath, ctx: Context, *, app_id: str,
                   force: bool = False) -> None:
    """Every check of guarded_trash and guarded_delete, without acting.

    force only skips the hash comparison of a file.
    """
    _checked_target(recorded, ctx, app_id, force)


def guarded_trash(recorded: RecordedPath, ctx: Context, *, app_id: str,
                  force: bool = False) -> None:
    """Move a recorded path to the trash; a path that is already gone is fine."""
    path = _checked_target(recorded, ctx, app_id, force)
    if path is not None:
        _gio_trash(path, ctx)


def guarded_delete(recorded: RecordedPath, ctx: Context, *, app_id: str,
                   force: bool = False) -> None:
    """Permanently delete a recorded path; a path that is already gone is fine."""
    path = _checked_target(recorded, ctx, app_id, force)
    if path is None:
        return
    try:
        if recorded.type == "dir":
            _delete_marked(path, app_id)
        else:
            path.unlink(missing_ok=True)
    except OSError as error:
        raise InstallError(f"could not delete {path}: {error}") from error


def _delete_marked(top: Path, app_id: str) -> None:
    """Delete an install folder, its marker last: without it no retry would be allowed."""
    _make_writable(top)
    with os.scandir(top) as found:
        entries = list(found)
    for entry in entries:
        if entry.name == MARKER_NAME:
            continue
        if entry.is_dir(follow_symlinks=False):
            delete_tree(Path(entry.path))
        else:
            os.unlink(entry.path)
    (top / MARKER_NAME).unlink(missing_ok=True)
    try:
        top.rmdir()
    except OSError:    # something was added meanwhile, by a running app perhaps
        write_marker(top, app_id)
        raise


def delete_tree(top: Path) -> None:
    """Delete a folder that may contain read-only folders. No checks: see guarded_delete."""
    # Entries cannot be removed from a read-only folder, so open every folder up
    # first. Symlinks are skipped: chmod would change their target.
    _make_writable(top)
    for folder, subfolders, _files in os.walk(top):
        for name in subfolders:
            child = os.path.join(folder, name)
            if not os.path.islink(child):
                _make_writable(child)  # before os.walk tries to list it
    shutil.rmtree(top)  # removes symlinks themselves, never follows them


def _make_writable(folder: str | Path) -> None:
    mode = stat.S_IMODE(os.lstat(folder).st_mode)
    if mode & stat.S_IRWXU != stat.S_IRWXU:
        os.chmod(folder, mode | stat.S_IRWXU)


def trash_program(path: Path, ctx: Context) -> None:
    """Trash a program that an interrupted install put in place. Never deletes.

    The caller has checked that the install created it.
    """
    if path.parent not in (ctx.paths.applications, ctx.paths.opt):
        raise SafetyError(f"{path} is not where programs are installed")
    if _lstat_allowed(path, ctx) is None:
        return
    _gio_trash(path, ctx)
    if os.path.lexists(path):
        raise TrashFailed(path, "it is still there")


def _gio_trash(path: Path, ctx: Context) -> None:
    try:
        result = ctx.runner.run([GIO, "trash", "--", str(path)], timeout=GIO_TIMEOUT)
    except RunError as error:
        raise TrashFailed(path, str(error)) from error
    if result.code != 0:
        raise TrashFailed(path, result.stderr.decode("utf-8", errors="replace").strip())


# The file that a managed copy was made of

def portable_folders(file: Path) -> list[Path]:
    """<file>.home and <file>.config, where an AppImage keeps its settings if they exist."""
    beside = [file.with_name(file.name + suffix) for suffix in (".home", ".config")]
    return [path for path in beside if os.path.lexists(path)]


def is_temporary(name: str) -> bool:
    """Whether this app gives such a name to staging folders, copies and set-aside items."""
    return (name.startswith(".staging-") or (name.startswith(".") and name.endswith(".part"))
            or _ASIDE_NAME.fullmatch(name) is not None)


def check_original(file: Path, sha256: str, ctx: Context) -> None:
    """Raise SafetyError, with the reason, unless trash_original may move the file."""
    try:
        with _open_original(file, sha256, ctx):
            pass
    except OSError as error:
        raise SafetyError(f"{file} cannot be read: {error}") from error


def trash_original(file: Path, sha256: str, ctx: Context) -> None:
    """Move the file that a managed copy was made of to the trash. Never deletes."""
    try:
        with _open_original(file, sha256, ctx):
            _gio_trash(file, ctx)
    except OSError as error:
        raise SafetyError(f"{file} cannot be read: {error}") from error
    if os.path.lexists(file):
        raise TrashFailed(file, "it is still there")


@contextmanager
def _open_original(file: Path, sha256: str, ctx: Context) -> Iterator[None]:
    """Every condition for trashing the old file of an added app, checked on the opened file."""
    # Both import this module.
    from app_installer.found import references
    from app_installer.handlers.common import running_from

    paths = ctx.paths
    folders = [folder for folder in (paths.applications, paths.downloads, paths.desktop) if folder]
    if file.parent not in [*folders, *(Path(os.path.realpath(folder)) for folder in folders)]:
        raise SafetyError(f"{file} is not directly in Applications, Downloads or the Desktop folder")
    try:
        fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if file.is_symlink():
            raise SafetyError(f"{file} is a symlink") from error
        raise
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        os.close(fd)
        raise SafetyError(f"{file} is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != sha256:
            raise SafetyError(f"{file} was changed since it was checked")
        if any(os.path.realpath(expand_path(recorded.path, paths.home)) == os.path.realpath(file)
               for record in ctx.records.list() for recorded in record.paths):
            raise SafetyError(f"{file} belongs to an installed app")
        if beside := portable_folders(file):
            raise SafetyError(f"{beside[0]} belongs to it")
        if running_from(file):
            raise SafetyError(f"{file} is running")
        if users := references(file, ctx):
            raise SafetyError("these still refer to it: " + ", ".join(map(str, users)))
        now, opened = os.lstat(file), os.fstat(handle.fileno())
        if any((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
               for info in (now, opened)):
            raise SafetyError(f"{file} was changed since it was checked")
        yield


# Renaming aside

def unused_name(path: Path, tag: str) -> Path:
    """An unused, visible '<name>.<tag>-<random>' next to path."""
    while True:
        suffix = f".{tag}-{secrets.token_hex(4)}"
        stem = path.name.lstrip(".") or "item"
        encoded = os.fsencode(stem)
        limit = _MAX_NAME_BYTES - len(suffix)
        if len(encoded) > limit:
            stem = encoded[:limit].decode("utf-8", "ignore")
        unused = path.with_name(stem + suffix)
        if not os.path.lexists(unused):
            return unused


def aside_name(path: Path) -> Path:
    """An unused '<name>.old-<random>' next to path, so it can be journalled first."""
    return unused_name(path, "old")


def rename_aside(path: Path, aside: Path | None = None) -> Path:
    """Rename path out of the way inside its folder and return the new path."""
    if aside is None:
        aside = aside_name(path)
    if aside.parent != path.parent:
        raise SafetyError(f"{aside} is not in the same folder as {path}")
    if os.path.lexists(aside):  # os.rename would silently replace it
        raise SafetyError(f"{aside} already exists")
    os.rename(path, aside)
    return aside


def restore_aside(aside: Path, original: Path) -> None:
    """Give a renamed-aside item its name back, without replacing anything.

    If there is nothing aside and the original is there, the rename never
    happened (it is journalled first), and nothing is done.
    """
    if not os.path.lexists(aside):
        if os.path.lexists(original):
            return
        raise SafetyError(f"cannot restore {original}: {aside} is gone")
    if os.path.lexists(original):
        raise SafetyError(f"cannot restore {original}: something else is there now")
    os.rename(aside, original)


def trash_aside(aside: Path, ctx: Context) -> None:
    """Trash an item this app renamed aside.

    It may be unmanaged, so there is no marker or hash to check. A symlink is
    trashed itself, not its target.
    """
    if not _ASIDE_NAME.fullmatch(aside.name):
        raise SafetyError(f"{aside} was not renamed aside by this app")
    if _lstat_allowed(aside, ctx) is not None:
        _gio_trash(aside, ctx)
