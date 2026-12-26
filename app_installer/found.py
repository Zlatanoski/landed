"""Apps that are already on this computer but were not installed by this app.

Everything here only reads: nothing is written, moved or started, and nothing is
recorded. Launchers, units and file names are untrusted data.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote_to_bytes

from app_installer.desktop_entry import MAX_ENTRY_BYTES, ParsedEntry, parse_untrusted, split_exec
from app_installer.detect import elf_info, is_script, sniff
from app_installer.handlers.appimage_reader import read_metadata
from app_installer.handlers.archive_guess import BUILD_MARKERS, DENY, NOT_PROGRAMS
from app_installer.handlers.base import Cancelled, Context, Progress, RpmDatabase
from app_installer.handlers.common import (
    NO_NAME, appimage_name, find_installed, find_version, make_app_id, system_app_notice,
)
from app_installer.handlers.rpm import FEDORA
from app_installer.handlers.rpm_backend import DNF5, QUERY_TIMEOUT
from app_installer.model import Plan, expand_path
from app_installer.safety import (
    is_temporary, portable_folders, read_marker, sha256_file,
)

SYSTEM_LAUNCHERS = Path("/usr/share/applications")
SYSTEM_OPT = Path("/opt")
_USR = Path("/usr")
_NOT_THE_FOLDER = frozenset({"bin", "app", "usr"})    # a program lies in there, inside its folder
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "csh", "tcsh", "fish", "busybox"})
_OTHER_MANAGERS = re.compile(r"flatpak|snap|steam|wine(64)?(-.*)?|proton.*")
_WEB_APP = re.compile(r"--app(-id)?=.*", re.DOTALL)
_SOURCE_TREE = (*BUILD_MARKERS, ".git", ".hg", ".svn", "package.json", "pom.xml",
                "build.gradle", "build.gradle.kts", "setup.py")
_PYTHON = ("pyvenv.cfg", "conda-meta")
_BUILD_TOOLS = frozenset({"gradlew", "mvnw"})
_NEVRA = re.compile(r"(?P<name>.+)-[0-9]+:[^-]+-[^-]+\.[^-.]+")
_ALL = "1..999999999"
# Framework names that unrelated apps have in common.
_GENERIC_CLASSES = frozenset({"electron", "java", "python", "python3", "chromium", "nwjs"})
_NORMAL_USERS = range(1000, 2**32 - 1)    # the last number means that no user is known
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FoundApp:
    kind: Literal["appimage", "folder", "rpm"]
    name: str
    version: str | None
    path: Path | None                           # None for an RPM
    detail: str                                 # where it was found, or the vendor
    refusal: str = ""                           # an AppImage: why it cannot be added


def find_apps(ctx: Context, database: RpmDatabase | None, progress: Progress,
              failed: list[str] | None = None) -> list[FoundApp]:
    """AppImages, unpacked folders and RPM packages, in this order.

    Without a database there are no RPMs, and nothing in /opt or /usr. "rpm" is added to
    failed if the packages could not be read.
    """
    search = _Search(ctx, database, progress)
    search.launchers()
    search.folders()
    found = search.found
    if database is not None:
        packages = search.attempt("the packages", lambda: _packages(ctx, database, progress),
                                  logging.WARNING)
        if packages is None and failed is not None:
            failed.append("rpm")
        found += packages or []
    if progress.cancelled():
        raise Cancelled()
    kinds = ("appimage", "folder", "rpm")
    return sorted(found, key=lambda app: (kinds.index(app.kind), app.name.casefold()))


def add_refusal(file: Path, app_id: str, ctx: Context) -> str:
    """Why this app does not offer to add a found AppImage, or ""."""
    if beside := portable_folders(file):
        return (f"It keeps its settings next to the file, in {beside[0]}. "
                "A managed copy would start without them.")
    hidden = system_app_notice(app_id, ctx)
    return "" if hidden is None else hidden.message


# Searching

class _Search:
    def __init__(self, ctx: Context, database: RpmDatabase | None, progress: Progress) -> None:
        self.found: list[FoundApp] = []
        self._ctx = ctx
        self._database = database
        self._progress = progress
        self._seen: set[Path] = set()
        self._managed = {_real(path) for path in _recorded(ctx)}
        paths = ctx.paths
        self._named = [("Applications", paths.applications), ("Downloads", paths.downloads),
                       ("Desktop", paths.desktop)]
        self._roots = [folder for folder in (
            paths.downloads, paths.desktop, paths.opt, paths.home / "opt") if folder]
        self._roots = list(dict.fromkeys(map(_real, self._roots)))
        # A folder that holds one of these is not the folder of one app.
        self._shared = [*self._roots, _real(paths.home), _real(paths.applications),
                        _real(paths.launchers), _real(SYSTEM_OPT), _USR / "local"]

    def attempt(self, what: object, work: Callable[[], Any], level: int = logging.INFO) -> Any:
        """One item that cannot be read must not stop the search; None if it cannot."""
        if self._progress.cancelled():
            raise Cancelled()
        try:
            return work()
        except Cancelled:
            raise
        except Exception as error:
            _log.log(level, "skipped %s: %s", what, error)
            return None

    def launchers(self) -> None:
        self._progress.step("Reading the launchers")
        for file in _launcher_files(self._ctx):
            self.attempt(file, lambda: self._launcher(file))

    def folders(self) -> None:
        for name, folder in self._named:
            if folder is not None:
                self._progress.step(f"Looking for AppImages in {folder}")
                for item in self.attempt(folder, lambda: _items(folder)) or []:
                    self.attempt(item, lambda: self._appimage(item, f"In the {name} folder"))
        roots = list(self._roots)
        if self._database is not None:
            roots.append(_real(SYSTEM_OPT))
        for folder in dict.fromkeys(roots):
            self._progress.step(f"Looking for apps in {folder}")
            for item in self.attempt(folder, lambda: _items(folder)) or []:
                self.attempt(item, lambda: self._unpacked(item, folder))

    def _launcher(self, file: Path) -> None:
        entry = _read_entry(file)
        if entry is None or entry.hidden or entry.own_id or entry.through_env:
            return
        program = _program(entry)
        if program is None or _is_foreign(entry, program, self._ctx) or self._is_owned(program):
            return
        detail = f"Started by {file}"
        if self._appimage(program, detail):
            return
        folder = _folder_of(program)
        if not any(shared.is_relative_to(folder) for shared in self._shared):
            self._folder(folder, entry.name or folder.name, detail)

    def _unpacked(self, folder: Path, root: Path) -> None:
        if folder.is_symlink() or not folder.is_dir():
            return
        if any(_is_program(item) for place in (folder, folder / "bin") if place.is_dir()
               for item in _items(place)):
            self._folder(folder, folder.name, f"In {root}")

    def _folder(self, folder: Path, name: str, detail: str) -> None:
        if self._is_ours(folder) or folder in self._seen:
            return
        self._seen.add(folder)
        if read_marker(folder) is not None or _has(folder, _SOURCE_TREE) or _has(folder, _PYTHON):
            return
        if folder.is_relative_to(_real(SYSTEM_OPT)) and any(
                map(self._is_owned, [folder, *_items(folder)])):
            return
        self.found.append(FoundApp(
            "folder", name, find_version(folder.name, r"(?<![A-Za-z0-9.])"), folder, detail))

    def _appimage(self, item: Path, detail: str) -> bool:
        """Whether the file is an AppImage; it is added unless it is there already."""
        file = _real(item)
        if sniff(file) not in ("appimage2", "appimage1"):
            return False
        if self._is_ours(file) or file in self._seen:
            return True
        self._seen.add(file)
        self._progress.step(f"Reading {file.name}")
        meta = read_metadata(file, self._ctx)
        name, version = appimage_name(file, ParsedEntry() if meta is None else meta.entry)
        app_id, _, _ = find_installed(make_app_id(name), self._ctx)
        self.found.append(FoundApp("appimage", name, version, file, detail,
                                   add_refusal(file, app_id, self._ctx)))
        return True

    def _is_ours(self, path: Path) -> bool:
        """In an install record, or a temporary or set-aside item of this app."""
        return any(item in self._managed or is_temporary(item.name)
                   for item in (path, *path.parents))

    def _is_owned(self, path: Path) -> bool:
        if self._database is None:
            return path.is_relative_to(_USR) or path.is_relative_to(_real(SYSTEM_OPT))
        return bool(self._database.owners(str(path)))


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _items(folder: Path) -> list[Path]:
    try:
        return sorted(folder.iterdir())
    except FileNotFoundError:
        return []


def _has(folder: Path, names: Iterable[str]) -> bool:
    return any(os.path.lexists(folder / name) for name in names)


def _recorded(ctx: Context) -> Iterator[Path]:
    for record in ctx.records.list():
        for recorded in record.paths:
            yield expand_path(recorded.path, ctx.paths.home)


def _launcher_files(ctx: Context) -> list[Path]:
    """The launchers directly in the launchers folder and on the Desktop."""
    files: list[Path] = []
    for folder in (ctx.paths.launchers, ctx.paths.desktop):
        try:
            files += [] if folder is None else [
                item for item in _items(folder) if item.name.endswith(".desktop")]
        except OSError as error:
            _log.info("skipped %s: %s", folder, error)
    return files


def _read(file: Path) -> bytes:
    """A small regular file; OSError or ValueError if it is anything else."""
    # O_NONBLOCK: opening a FIFO must not hang.
    fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = handle.read(MAX_ENTRY_BYTES + 1)
    if len(data) > MAX_ENTRY_BYTES:
        raise ValueError("too large")
    return data


def _read_entry(file: Path) -> ParsedEntry | None:
    try:
        return parse_untrusted(_read(file))
    except (OSError, ValueError):
        return None


def _program(entry: ParsedEntry) -> Path | None:
    """The existing file that a launcher starts, with all links followed."""
    name = entry.exec_program
    if name is None or (not name.startswith("/") and "/" in name):
        return None
    found = Path(name) if name.startswith("/") else _on_path(name)
    program = None if found is None else _real(found)
    return program if program is not None and program.is_file() else None


def _on_path(name: str, *more: Path) -> Path | None:
    """The program that a bare name in a launcher or unit stands for."""
    folders = [Path(folder) for folder in os.environ.get("PATH", os.defpath).split(os.pathsep)
               if folder.startswith("/")]
    files = (folder / name for folder in (*folders, *more))
    return next((file for file in files if file.is_file() and os.access(file, os.X_OK)), None)


def _is_foreign(entry: ParsedEntry, program: Path, ctx: Context) -> bool:
    """Started by a shell or another app manager, or a web app of a browser."""
    written = Path(entry.exec_program or "")
    for path in (written, program):
        if (path.name in _SHELLS or _OTHER_MANAGERS.fullmatch(path.name.lower())
                or path.suffix.lower() == ".exe"):
            return True
        if any(path.is_relative_to(folder) for folder in (
                "/snap", "/var/lib/snapd", "/var/lib/flatpak",
                ctx.paths.launchers.parent / "flatpak")):
            return True
    return any(_WEB_APP.fullmatch(arg) or arg.startswith("steam://") for arg in entry.args)


def _folder_of(program: Path) -> Path:
    folder = program.parent
    while folder.name in _NOT_THE_FOLDER:
        folder = folder.parent
    return folder


def _is_program(file: Path) -> bool:
    name = file.name.lower()
    if (DENY.fullmatch(name) or name in NOT_PROGRAMS or name in _BUILD_TOOLS
            or not file.is_file() or not os.access(file, os.X_OK)):
        return False
    if elf_info(file) is not None:
        return True
    with file.open("rb") as handle:
        return is_script(handle.read(2))


# RPM packages

def _packages(ctx: Context, database: RpmDatabase, progress: Progress) -> list[FoundApp]:
    progress.step("Looking at the installed packages")
    recorded = {str(record.extra.get("name")) for record in ctx.records.list()
                if record.kind == "rpm"}
    names: dict[str, list[str]] = {}
    for file in _items(SYSTEM_LAUNCHERS):
        if progress.cancelled():
            raise Cancelled()
        entry = _read_entry(file) if file.name.endswith(".desktop") else None
        if entry is not None and not entry.hidden and entry.exec_program is not None:
            for package in database.owners(str(file)):
                names.setdefault(package, []).append(entry.name or package)
    found = []
    for package, titles in names.items():
        if package in recorded:
            continue
        for build in database.builds(package):
            vendor = database.details(build).vendor
            if vendor != FEDORA:
                # Several launchers: none of them alone names the package.
                title = titles[0] if len(titles) == 1 else package
                found.append((build, FoundApp(
                    "rpm", title, build.version, None, vendor or "Unknown vendor")))
    if not found:
        return []
    with tempfile.TemporaryDirectory(prefix="landed-") as folder:
        # dnf5 would write its log into the home folder.
        env = {"LC_ALL": "C", "XDG_STATE_HOME": folder}

        def query(*args: str) -> str:
            if progress.cancelled():
                raise Cancelled()
            result = ctx.runner.run([DNF5, *args], timeout=QUERY_TIMEOUT, env=env)
            if result.code != 0:
                raise ValueError(f"dnf5 exited with code {result.code}")
            return result.stdout.decode("utf-8")

        chosen = _chosen(query("repoquery", "--installed",
                               "--queryformat", "%{name}\\t%{arch}\\t%{reason}\\n"))
        found = [(build, app) for build, app in found if (build.name, build.arch) in chosen]
        if not found:
            return []
        progress.step("Reading the package history")
        later = _added_later(json.loads(query("history", "info", _ALL, "--json")))
    return [app for build, app in found if build.name in later]


def _chosen(text: str) -> set[tuple[str, str]]:
    """Name and architecture of the packages that a person asked for."""
    rows = [line.split("\t") for line in text.splitlines() if line]
    return {(name, arch) for name, arch, reason in rows if reason in ("User", "External User")}


def _added_later(history: Any) -> set[str]:
    """Packages whose first history entry is an install after the system's setup.

    The setup is everything before the first transaction by a normal user.
    """
    transactions = sorted(history, key=lambda item: item["id"])
    first: dict[str, tuple[bool, set[str]]] = {}
    is_setup = True
    for item in transactions:
        is_setup = is_setup and item["user_id"] not in _NORMAL_USERS
        actions: dict[str, set[str]] = {}
        for package in item["packages"]:
            match = _NEVRA.fullmatch(package["nevra"])
            if match is None:
                raise ValueError(f"unexpected package name {package['nevra']!r}")
            actions.setdefault(match["name"], set()).add(package["action"])
        for name, done in actions.items():
            first.setdefault(name, (is_setup, done))
    # Anything but an install: it was there before the history begins.
    return {name for name, (setup, done) in first.items() if not setup and done == {"Install"}}


# Launchers of the same app

def same_app_launchers(plan: Plan, ctx: Context) -> list[Path]:
    """Launchers that this app did not write and that look like the plan's app."""
    opened = _real(Path(plan.extra.get("_opened") or plan.source))
    bundled = plan.extra.get("_launcher_name")
    wm_class = None if plan.launcher is None else plan.launcher.startup_wm_class
    if wm_class and wm_class.lower() in _GENERIC_CLASSES:
        wm_class = None
    # NO_NAME is the id of every name without a usable letter.
    ids = {plan.app_id, plan.extra.get("_own_id")} - {NO_NAME}
    own = {*_recorded(ctx), *(planned.path for planned in plan.paths)}
    found = []
    for file in _launcher_files(ctx):
        if file in own or file.is_symlink():
            continue
        entry = _read_entry(file)
        if entry is None or entry.own_id:
            continue
        program = _program(entry)
        if program == opened:
            found.append(file)
            continue
        # What shares only a name may be a web app, or belong to another app manager.
        if (entry.hidden or entry.exec_program is None
                or _is_foreign(entry, program or Path(entry.exec_program), ctx)):
            continue
        if ((wm_class and entry.startup_wm_class == wm_class)
                or (bundled and file.name == bundled)
                or (entry.name and make_app_id(entry.name) in ids)):
            found.append(file)
    return found


# What still refers to a file

def references(file: Path, ctx: Context) -> list[Path]:
    """Launchers, autostart entries and user units that name the file or start it by a link,
    and links to it in ~/.local/bin, which are commands.

    One that cannot be read counts as well. The launchers that this app has just
    written do not.
    """
    file = Path(file)
    paths = ctx.paths
    ours = _just_written(ctx)
    entries: list[Path] = []
    for folder, suffix, deep in (
            (paths.launchers, ".desktop", True), (paths.desktop, ".desktop", False),
            (paths.config_home / "autostart", ".desktop", True),
            (paths.config_home / "systemd" / "user", "", True),
            (paths.launchers.parent / "systemd" / "user", "", True)):
        if folder is not None:
            entries += _entries(folder, suffix, deep)
    return [entry for entry in dict.fromkeys(entries)
            if entry not in ours and _refers(entry, file, paths.home)
            ] + _commands(file, paths.home / ".local" / "bin")


def _commands(file: Path, folder: Path) -> list[Path]:
    """The links in folder that lead to the file; the folder itself if it cannot be listed."""
    target = _real(file)
    try:
        return [item for item in _items(folder) if item.is_symlink() and _real(item) == target]
    except OSError:
        return [folder]


def _entries(folder: Path, suffix: str, deep: bool) -> list[Path]:
    """The files in folder with this suffix; also each folder that cannot be listed.

    A link to a folder is not followed, but the desktop does: it counts as one of those.
    """
    found = []
    try:
        for item in _items(folder):
            if item.is_dir() and not item.is_symlink():
                found += _entries(item, suffix, deep) if deep else []
            elif item.is_dir():
                found += [item] if deep else []
            elif item.name.endswith(suffix):
                found.append(item)
    except OSError:
        found.append(folder)
    return found


def _just_written(ctx: Context) -> set[Path]:
    """The unchanged launchers of the newest install."""
    records = [record for record in ctx.records.list() if record.state == "installed"]
    newest = max((record.installed_at for record in records), default="")
    found = set()
    for record in records:
        for recorded in record.paths if record.installed_at == newest else []:
            path = expand_path(recorded.path, ctx.paths.home)
            try:
                if path.name.endswith(".desktop") and sha256_file(path) == recorded.sha256:
                    found.add(path)
            except Exception:       # then it counts like any other launcher
                continue
    return found


def _refers(entry: Path, file: Path, home: Path) -> bool:
    if os.path.realpath(entry) == os.devnull:    # a masked unit
        return False
    try:
        data = _read(entry)
    except (OSError, ValueError):
        return True
    name = os.fsencode(file.name)
    plain = _plain(data)
    if name in data or _plain(name) in plain or name in unquote_to_bytes(data):
        return True
    if _has_pattern(os.fsdecode(plain), file.name):
        return True
    target = _real(file)
    return any(_real(path) == target for path in _started(os.fsdecode(plain), home))


def _plain(data: bytes) -> bytes:
    """Without the escapes of desktop entries and systemd units."""
    data = re.sub(rb"\\x([0-9A-Fa-f]{2})", lambda m: bytes([int(m[1], 16)]), data)
    data = data.replace(b"\\s", b" ").replace(b"\\", b"")
    return data.replace(b"%%", b"%")


def _has_pattern(text: str, name: str) -> bool:
    """Whether a shell pattern in an entry matches the file name, as in ~/Downloads/App*."""
    for line in text.split("\n"):
        key, _, value = line.partition("=")
        if key.strip() in ("OnCalendar", "MimeType"):       # patterns, but not of files
            continue
        for word in re.split(r"[\s\"'();&|]+", value):
            last = word.rpartition("/")[2]
            if any(sign in last for sign in "*?[") and fnmatch.fnmatchcase(name, last):
                return True
    return False


def _started(text: str, home: Path) -> Iterator[Path]:
    """Every path in an entry, written in full, relative to home, or as a bare command."""
    values = [line.partition("=")[::2] for line in text.split("\n")]
    folders = [_expand(value.strip(), home) for key, value in values
               if key.strip() in ("Path", "WorkingDirectory")]
    for key, value in values:
        words = split_exec(value) or []
        # Also the words inside an argument, as in: sh -c "exec ~/bin/app"
        for word in dict.fromkeys([*words, *value.split(), *(w for x in words for w in x.split())]):
            word = _expand(word.strip("\"'();&|"), home)
            if not word or "\0" in word:
                continue
            if word.startswith("/"):
                yield Path(word)
                continue
            yield from (Path(folder, word) for folder in folders if folder.startswith("/"))
            if "/" not in word and (command := _on_path(word, home / ".local" / "bin")):
                yield command


def _expand(word: str, home: Path) -> str:
    word = word.lstrip("@-:+!")     # prefixes of a systemd command
    return re.sub(r"^(%h|\$HOME|\$\{HOME\}|~)(?=/|$)", lambda _: str(home), word)
