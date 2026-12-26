"""Guess what to launch from an unpacked-on-paper archive.

Everything in the archive is untrusted and nothing is run. Every path in a Guess
is relative to the install folder, that is, with a single top-level folder
removed (see strip_prefix).
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from app_installer.desktop_entry import (
    MAX_ENTRY_BYTES, ParsedEntry, parse_untrusted, visible_name,
)
from app_installer.detect import elf_info, is_script
from app_installer.handlers.base import Cancelled
from app_installer.handlers.common import (
    MAX_VENDOR_BYTES, VERSION_FILES, find_version, make_app_id, vendor_version,
)
from app_installer.icon_render import OTHER_SUFFIXES, is_icon
from app_installer.model import Candidate, Notice

MAX_ICON_BYTES = 5 * 2**20
_MAX_ICON_PIXELS = 1024
_NATIVE_SUFFIXES = (".svg", ".png")     # installed as they are
_ICON_SUFFIXES = (*_NATIVE_SUFFIXES, *OTHER_SUFFIXES)     # best first

# Bounds on what a hostile archive can make us do.
_MAX_HOPS = 40
_MAX_HEAD_READS = 200
_MAX_DESKTOP_FILES = 10
_MAX_ICON_READS = 3
_MAX_CANDIDATES = 100

_MAX_DEPTH = 2
_CLOSE = 15

_ARCHIVE_SUFFIXES = (
    ".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst", ".tgz", ".txz", ".tbz2", ".tbz",
    ".tzst", ".tar", ".zip",
)
DENY = re.compile(
    r"chrome-sandbox|chrome_crashpad_handler|.*\.so.*|.*-thumbnailer|.*-system-info.*"
    r"|uninstall.*|update.*|.*\.bat"
)
# Scripts that build or install a program are not the program.
NOT_PROGRAMS = frozenset({"install", "install.sh", "configure"})
BUILD_MARKERS = (
    "configure", "CMakeLists.txt", "Makefile", "meson.build", "Cargo.toml", "go.mod",
    "pyproject.toml",
)
# Where a package-like tree keeps its desktop entry, below _MAX_DEPTH.
_ENTRY_FOLDERS = ("share/applications", "usr/share/applications")
# A field code that receives files or links; "%%f" is a literal "%f".
_TAKES_FILES = re.compile(r"(?<!%)(?:%%)*%[fFuU]")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "csh", "tcsh", "fish", "busybox"})
_PLATFORM_WORDS = frozenset({
    "linux", "x64", "x86", "amd64", "64", "64bit", "arm64", "aarch64", "appimage",
    "portable", "public", "bin", "gtk", "qt", "musl", "gnu", "unknown", "linux64", "stable",
})


class ArchiveEntry(Protocol):
    """One member of an archive, as handlers/archive_io.py reports it."""

    path: str                     # without a leading "./" or a trailing "/"
    type: Literal["file", "dir", "symlink", "hardlink"]
    size: int
    mode: int
    target: str | None
    head: bytes | None            # the first 64 bytes, when already known


# read_member(name, max_bytes): at most the first max_bytes bytes of a member.
ReadMember = Callable[[str, int], bytes]
# convert(data): an icon of any format as a PNG or SVG, or None; see icon_render.usable_icon.
ConvertIcon = Callable[[bytes], tuple[bytes, Literal["png", "svg"]] | None]


@dataclass
class Guess:
    source_name: str
    app_id: str
    name: str
    version: str | None
    program: str | None
    candidates: list[Candidate]
    icon_path: str | None
    icon_bytes: bytes | None
    icon_ext: Literal["png", "svg"] | None
    entry: ParsedEntry | None
    startup_wm_class: str | None
    args: list[str]
    mime_types: list[str]
    blockers: list[Notice]
    warnings: list[Notice]
    command_line: bool            # probably a command-line tool
    launcher_name: str = ""       # the file name of the desktop entry


@dataclass
class _Manifest:
    name: str | None = None
    version: str | None = None
    launcher: str | None = None
    icon: str | None = None
    wm_class: str | None = None


# Paths

def _normal(path: str) -> str | None:
    """A relative path without "." parts, or None if it is empty or leads outside."""
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if path.startswith("/") or ".." in parts or "\0" in path:
        return None
    return "/".join(parts) or None


def strip_prefix(entries: Iterable[ArchiveEntry]) -> str:
    """"top/" if everything sits in one top-level folder, else ""."""
    tops: set[str] = set()
    is_folder = is_file = False
    for entry in entries:
        path = _normal(entry.path)
        if path is None:
            continue
        top, _, rest = path.partition("/")
        tops.add(top)
        if rest or entry.type == "dir":
            is_folder = True
        else:
            is_file = True
        if len(tops) > 1:
            return ""
    return f"{tops.pop()}/" if tops and is_folder and not is_file else ""


def _depth(path: str) -> int:
    return path.count("/") + 1


def _base(path: str) -> str:
    return path.rpartition("/")[2]


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _join(folder: str, path: str) -> str:
    return f"{folder}/{path}" if folder else path


class _Tree:
    """The archive as it will look in the install folder."""

    def __init__(self, entries: Sequence[ArchiveEntry], read_member: ReadMember) -> None:
        self.prefix = strip_prefix(entries)
        self._read = read_member
        self.entries: dict[str, ArchiveEntry] = {}
        self.folders: set[str] = set()
        self._heads: dict[str, bytes] = {}
        self._head_reads = 0
        self._resolved: dict[str, str | None] = {}
        self._plain: dict[str, bool] = {"": True}
        for entry in entries:
            path = self._relative(entry.path)
            if path is None:
                continue
            self.entries[path] = entry      # a repeated name: the last one is extracted
            parent = _folder(path)
            while parent and parent not in self.folders:
                self.folders.add(parent)
                parent = _folder(parent)

    def _relative(self, path: str) -> str | None:
        normal = _normal(path)
        if normal is None or not (normal + "/").startswith(self.prefix):
            return None
        return normal[len(self.prefix):] or None

    def resolve(self, path: str) -> str | None:
        """The regular file that path leads to, following links inside the archive."""
        entry = self.entries.get(path)
        if entry is not None and entry.type == "file" and self._is_plain(_folder(path)):
            return path
        if path not in self._resolved:      # long chains of links are slow to walk
            self._resolved[path] = self._follow(path)
        return self._resolved[path]

    def _is_plain(self, folder: str) -> bool:
        """Whether folder and all its parents are real folders, not links or files."""
        if folder not in self._plain:
            entry = self.entries.get(folder)
            self._plain[folder] = ((entry is None or entry.type == "dir")
                                   and self._is_plain(_folder(folder)))
        return self._plain[folder]

    def _follow(self, path: str) -> str | None:
        todo = path.split("/")[::-1]
        done: list[str] = []
        hops = 0
        while todo:
            part = todo.pop()
            if part in ("", "."):
                continue
            if part == "..":
                if not done:
                    return None
                done.pop()
                continue
            current = "/".join([*done, part])
            entry = self.entries.get(current)
            if entry is not None and entry.type in ("symlink", "hardlink"):
                hops += 1
                target = entry.target
                if hops > _MAX_HOPS or not target or target.startswith("/"):
                    return None
                if entry.type == "hardlink":    # relative to the archive root
                    target = self._relative(target)
                    if target is None:
                        return None
                    done = []
                todo.extend(target.split("/")[::-1])
                continue
            if entry is None:
                if current not in self.folders:
                    return None
            elif entry.type == "file" and todo:
                return None
            done.append(part)
        result = "/".join(done)
        entry = self.entries.get(result)
        return result if entry is not None and entry.type == "file" else None

    def size(self, path: str) -> int:
        return self.entries[path].size

    def executable(self, path: str) -> bool:
        return bool(self.entries[path].mode & 0o111)

    def known_head(self, path: str) -> bytes | None:
        return self.entries[path].head

    def head(self, path: str) -> bytes:
        """The first bytes of a resolved file; reads only if the scan did not."""
        known = self.entries[path].head
        if known is not None:
            return known
        if path not in self._heads:
            if self._head_reads >= _MAX_HEAD_READS:
                return b""
            self._head_reads += 1
            self._heads[path] = self.read(path, 64) or b""
        return self._heads[path]

    def read(self, path: str, limit: int) -> bytes | None:
        try:
            return self._read(self.entries[path].path, limit)[:limit]
        except Cancelled:
            raise
        except Exception:       # a broken or encrypted member: treat it as absent
            return None

    def read_whole(self, path: str, limit: int) -> bytes | None:
        """The content of a resolved file, or None if it is larger than limit."""
        if self.size(path) > limit:
            return None
        return self.read(path, limit)


# Names

def _clean(value: object, limit: int = 200) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(c for c in value if unicodedata.category(c) not in ("Cc", "Cs"))
    return text.strip()[:limit] or None


def _name(value: object, limit: int = 100) -> str | None:
    """The app's name exactly as the confirm screen will show it. If that had to
    change it, the change would count as an edit by the user."""
    if not isinstance(value, str):
        return None
    text = re.sub("[\u2028\u2029]", "", _clean(value, len(value)) or "")
    return visible_name(text)[:limit].strip() or None


def _without_suffix(name: str) -> str:
    for suffix in _ARCHIVE_SUFFIXES:
        if name.lower().endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)]
    return name


def _readable(source_name: str) -> str:
    parts = [part for part in re.split(r"[-_\s]+", source_name) if part]
    while parts and (re.fullmatch(r"[vV]?\d+(\.\d+)*", parts[-1])
                     or parts[-1].lower() in _PLATFORM_WORDS):
        parts.pop()
    words = [part[:1].upper() + part[1:] if part.islower() else part for part in parts]
    return " ".join(words) or "App"


def _version_in(name: str) -> str | None:
    # Only if nothing else matches: a version after "letters.", as in tsetup.6.3.10.
    return find_version(name, r"(?<![A-Za-z0-9.])", r"(?<=[A-Za-z]\.)")


def _version_of_files(tree: _Tree, program: str | None) -> str | None:
    """The version in the vendor's files at the top or beside the program."""
    def read(name: str) -> bytes | None:
        path = tree.resolve(name)
        return None if path is None else tree.read_whole(path, MAX_VENDOR_BYTES)

    real = None if program is None else tree.resolve(program)
    folders = dict.fromkeys(["", _folder(real or "")])
    return vendor_version(read, [_join(folder, name) for folder in folders
                                 for name in VERSION_FILES])


# Rule 1: the vendor manifest

def _read_manifest(tree: _Tree) -> _Manifest:
    path = tree.resolve("product-info.json")
    data = None if path is None else tree.read_whole(path, MAX_VENDOR_BYTES)
    if data is None:
        return _Manifest()
    try:
        content = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return _Manifest()
    if not isinstance(content, dict):
        return _Manifest()

    manifest = _Manifest(
        name=_name(content.get("name")),
        version=_clean(content.get("version"), 50),
        icon=_manifest_path(content.get("svgIconPath")),
    )
    launch = _linux_launch(content.get("launch"))
    if launch is not None:
        manifest.launcher = _manifest_path(launch.get("launcherPath"))
        manifest.wm_class = _clean(launch.get("startupWmClass"))
    return manifest


def _manifest_path(value: object) -> str | None:
    return _normal(value) if isinstance(value, str) and len(value) <= 4096 else None


def _linux_launch(launch: object) -> dict | None:
    """The launch entry for Linux on x86_64. Old manifests name no architecture."""
    if not isinstance(launch, list):
        return None
    linux = [item for item in launch
             if isinstance(item, dict) and str(item.get("os")).lower() == "linux"]
    for wanted in (("amd64", "x86_64", "x64"), ("",)):
        for item in linux:
            if str(item.get("arch", "")).lower() in wanted:
                return item
    return None


# Rule 2: a bundled desktop entry

def _read_desktop_entry(tree: _Tree) -> tuple[ParsedEntry | None, str | None, str]:
    """The entry to use, the program it names (if found) and the entry's path."""
    desktop = [path for path in tree.entries if path.lower().endswith(".desktop")]
    paths = sorted((path for path in desktop if _depth(path) <= _MAX_DEPTH),
                   key=lambda path: (_depth(path), path))
    fallback: tuple[ParsedEntry | None, str | None, str] = (None, None, "")
    for path in paths[:_MAX_DESKTOP_FILES]:
        found = _usable_entry(tree, path)
        if found is None:
            continue
        if found[1] is not None:
            return found
        if fallback[0] is None:
            fallback = found
    # Deeper, in the standard folders: only an unambiguous entry with a program.
    deeper = [path for path in desktop if _folder(path) in _ENTRY_FOLDERS]
    if len(deeper) <= _MAX_DESKTOP_FILES:
        usable = [found for path in deeper if (found := _usable_entry(tree, path))]
        if len(usable) == 1 and usable[0][1] is not None:
            return usable[0]
    return fallback


def _usable_entry(tree: _Tree, path: str) -> tuple[ParsedEntry, str | None, str] | None:
    """One desktop file as above, or None if it is unreadable or an uninstaller."""
    real = tree.resolve(path)
    data = None if real is None else tree.read_whole(real, MAX_ENTRY_BYTES)
    if data is None:
        return None
    entry = parse_untrusted(data)
    if entry.name is None and entry.exec_program is None:
        return None
    labels = (_base(path), entry.name or "", _base(entry.exec_program or ""))
    if any("uninstall" in label.lower() for label in labels):
        return None
    return entry, _find_exec(tree, entry.exec_program, _folder(path)), path


def _find_exec(tree: _Tree, command: str | None, folder: str) -> str | None:
    if not command or _base(command) in _SHELLS or not _base(command):
        return None
    if not command.startswith("/") and "/" in command:
        for path in (_join(folder, command), command):
            normal = _normal(path)
            if normal is not None and tree.resolve(normal) is not None:
                return normal
        return None
    # A bare name, or a path on the vendor's machine: match by name.
    name = _base(command)
    matches = []
    for path in tree.entries:
        if _base(path) != name or "node_modules" in path.split("/"):
            continue
        real = tree.resolve(path)
        if real is not None and tree.executable(real):
            matches.append(path)
    return min(matches, default=None, key=lambda path: (
        not command.endswith("/" + path), _depth(path), _folder(path) != folder, path))


# Rule 3: scoring

def _score(path: str, token: str, is_elf: bool, names: set[str]) -> int:
    raw = _base(path).lower()
    name = raw.removesuffix(".sh")
    score = 0
    if name == token:
        score += 50
    elif name.startswith(token):
        score += 25
    if _depth(path) == 1:
        score += 20
    if _folder(path) == "bin":
        score += 10
    score += 10 if is_elf else 5
    # "x.sh" or "x-launcher" next to a plain "x" is a wrapper around it.
    stem = name.removesuffix("-launcher")
    if stem != raw and stem in names:
        score -= 15
    if DENY.fullmatch(name):
        score -= 40
    return score


def _programs(tree: _Tree) -> list[tuple[str, str]]:
    """(path, resolved file) of every executable program near the top."""
    found = []
    for path in sorted(tree.entries, key=lambda path: (_depth(path), path)):
        name = _base(path).lower()
        # A desktop file may start with "#!" (Tor Browser), but it is not a program.
        if _depth(path) > _MAX_DEPTH or name in NOT_PROGRAMS or name.endswith(".desktop"):
            continue
        real = tree.resolve(path)
        if real is None or not tree.executable(real):
            continue
        head = tree.head(real)
        if head.startswith(b"\x7fELF") or is_script(head):
            found.append((path, real))
    return found


def _rank(tree: _Tree, programs: list[tuple[str, str]], token: str) -> dict[str, Candidate]:
    """Scored candidates by resolved file; links to one file count once."""
    names = {_base(path).lower() for path, _ in programs}
    best: dict[str, tuple[tuple, Candidate]] = {}
    for path, real in programs:
        score = _score(path, token, tree.head(real).startswith(b"\x7fELF"), names)
        key = (_depth(path), -score, path != real, path)
        if real not in best or key < best[real][0]:
            best[real] = key, Candidate(path, score)
    return {real: candidate for real, (_, candidate) in best.items()}


def _order(candidate: Candidate) -> tuple[int, int, str]:
    return -candidate.score, _depth(candidate.rel_path), candidate.rel_path


def _is_app(path: str, app_id: str) -> bool:
    """Whether the file has the app's own name, as an app id spells it."""
    own = make_app_id(_base(path).lower().removesuffix(".sh"))
    # A source host's "Download ZIP" adds the branch to the folder's name.
    return app_id in (own, f"{own}-main", f"{own}-master")


def _begins_app_id(path: str, app_id: str) -> bool:
    """Whether a file at the top has the name that the app id begins with.

    The rest of the id is then a branch, a commit or a pre-release: neofetch in
    neofetch-7.2.0-rc1. Enough to tell an app from source code, not for more.
    """
    own = make_app_id(_base(path).lower().removesuffix(".sh"))
    return not _folder(path) and app_id.startswith(f"{own}-")


def _denied(path: str, app_id: str) -> bool:
    """A helper that is never preselected, unless the app itself has that name."""
    name = _base(path).lower().removesuffix(".sh")
    return not _is_app(path, app_id) and DENY.fullmatch(name) is not None


# Icons

def _png_side(head: bytes | None) -> int | None:
    """The larger side of a PNG, if the bytes reach its header."""
    if head is None or len(head) < 24 or head[12:16] != b"IHDR":
        return None
    return max(int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big"))


def _icon_suffix(name: str) -> str:
    """The name's icon file suffix as written, or ""."""
    suffix = name[name.rfind("."):] if "." in name else ""
    return suffix if suffix.lower() in _ICON_SUFFIXES else ""


def _icon_stem(path: str) -> str:
    return _base(path).removesuffix(_icon_suffix(path))


def _icon_order(tree: _Tree, path: str) -> tuple:
    """SVG first, then the largest PNG, then what has to be converted."""
    real = tree.resolve(path)
    assert real is not None
    side = _png_side(tree.known_head(real))
    if side is None:
        sized = re.search(r"(?:^|/)(\d+)x\d+(?:/|$)", _folder(path))
        side = int(sized[1]) if sized else 0
    return (_ICON_SUFFIXES.index(_icon_suffix(path).lower()), -side, -tree.size(real), _depth(path), path)


def _usable_icon(tree: _Tree, path: str, suffixes: tuple[str, ...]) -> bool:
    parts = path.lower().split("/")
    name = parts[-1]
    if not name.endswith(suffixes) or "node_modules" in parts:
        return False
    if "sprite" in name or re.search(r"@\d+x\.", name):
        return False
    real = tree.resolve(path)
    if real is None or not 0 < tree.size(real) <= MAX_ICON_BYTES:
        return False
    side = _png_side(tree.known_head(real)) if name.endswith(".png") else None
    return side is None or side <= _MAX_ICON_PIXELS


def _bundled_icons(tree: _Tree, icon: str | None, folder: str,
                   suffixes: tuple[str, ...]) -> list[str]:
    """Files that a desktop entry's Icon= value may mean."""
    if not icon:
        return []
    if not icon.startswith("/") and "/" in icon:
        for path in (_join(folder, icon), icon):
            normal = _normal(path)
            if normal is not None and _usable_icon(tree, normal, suffixes):
                return [normal]
        return []
    stems = {re.sub(r"\.(png|svg)$", "", _base(icon), flags=re.IGNORECASE)}
    if suffixes != _NATIVE_SUFFIXES:
        stems.add(_icon_stem(icon))
    return sorted(
        (path for path in tree.entries
         if _icon_stem(path) in stems and _usable_icon(tree, path, suffixes)),
        key=lambda path: _icon_order(tree, path),
    )


def _named_icons(tree: _Tree, names: set[str], suffixes: tuple[str, ...]) -> list[str]:
    """Files called icon, logo or after the app, in the usual icon folders.

    Firefox and its relatives number their icons instead of naming them.
    """
    wanted = {"icon", "logo"} | names

    def usual(folder: str) -> bool:
        parts = folder.lower().split("/")
        return (not folder or parts[-1] in ("resources", "assets")
                or parts[-2:] == ["resources", "linux"]
                or re.search(r"(^|/)share/icons/hicolor/[^/]+/apps$", folder) is not None)

    return sorted(
        (path for path in tree.entries
         if (_icon_stem(path).lower() in wanted and usual(_folder(path))
             or re.search(r"(^|/)(browser/)?chrome/icons/default/default\d+\.png$", path))
         and _usable_icon(tree, path, suffixes)),
        key=lambda path: _icon_order(tree, path),
    )


_Icon = tuple[str, bytes, Literal["png", "svg"]]


def _load_icon(tree: _Tree, paths: list[str], rejected: dict[str, bytes | None]) -> _Icon | None:
    """The first of the paths whose content really is a PNG or SVG."""
    for path in list(dict.fromkeys(paths))[:_MAX_ICON_READS]:
        real = tree.resolve(path)
        assert real is not None
        data = tree.read_whole(real, MAX_ICON_BYTES)
        icon = None if data is None else _native_icon(path, data)
        if icon is not None:
            return icon
        rejected[real] = data
    return None


def _native_icon(path: str, data: bytes) -> _Icon | None:
    if path.lower().endswith(".svg"):
        return (path, data, "svg") if b"<svg" in data else None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        side = _png_side(data[:24])
        if side is None or side <= _MAX_ICON_PIXELS:
            return path, data, "png"
    return None


def _convert_icon(tree: _Tree, paths: list[str], rejected: dict[str, bytes | None],
                  convert: ConvertIcon) -> _Icon | None:
    """The first of the paths that can be made into an icon.

    rejected holds what _load_icon has read already, such as a JPEG called icon.png.
    """
    reads = conversions = 0      # each of either may take seconds
    done: set[str] = set()
    for path in paths:
        real = tree.resolve(path)
        assert real is not None
        head = tree.known_head(real)
        if real in done or (head and not path.lower().endswith(".svg") and not is_icon(head)):
            continue
        done.add(real)
        if real in rejected:
            data = rejected[real]
        elif reads < _MAX_ICON_READS:
            reads += 1
            data = tree.read_whole(real, MAX_ICON_BYTES)
        else:
            continue
        if data is None:
            continue
        icon = _native_icon(path, data)
        if icon is not None:
            return icon
        if data.startswith(b"\x89PNG") or not is_icon(data):    # a PNG here is too large
            continue
        if conversions == _MAX_ICON_READS:
            break
        conversions += 1
        converted = convert(data)
        if converted is not None:
            return path, *converted
    return None


# The guess

def _blockers(tree: _Tree, app_id: str, vendor_named: bool, program: str | None,
              candidates: list[Candidate]) -> list[Notice]:
    """candidates is empty if nothing but denied files could be started."""
    if not vendor_named and any(tree.resolve(marker) for marker in BUILD_MARKERS):
        # Source trees have executable build scripts, so those alone do not count.
        def built(path: str) -> bool:
            real = tree.resolve(path)
            return not _denied(path, app_id) and (
                _is_app(path, app_id) or _begins_app_id(path, app_id)
                or _folder(path) == "bin"
                or (real is not None and tree.head(real).startswith(b"\x7fELF")))

        if not any(built(c.rel_path) for c in candidates):
            return [Notice("source-code", "This is source code, not a program that can be "
                                          "installed. It has to be built first.")]
    if not candidates:
        if tree.resolve("install.sh"):
            return [Notice("installer-only", "This archive only holds an installer script "
                                             "(install.sh). The script is not run.")]
        return []

    def machine(path: str) -> str | None:
        real = tree.resolve(path)
        info = None if real is None else elf_info(tree.head(real))
        return None if info is None else info.machine

    chosen = None if program is None else machine(program)
    machines = {machine(c.rel_path) for c in candidates} - {None}
    if chosen != "x86_64" and (chosen is not None or (machines and "x86_64" not in machines)):
        return [Notice("wrong-arch", "This program is built for a different processor "
                                     "and does not run on x86_64.")]
    return []


def guess(entries: Sequence[ArchiveEntry], read_member: ReadMember, archive_name: str,
          convert: ConvertIcon = lambda data: None) -> Guess:
    """Pick the name, program and icon. Bad content never raises."""
    tree = _Tree(entries, read_member)
    manifest = _read_manifest(tree)
    entry, entry_program, entry_path = _read_desktop_entry(tree)

    folder_name = tree.prefix.rstrip("/")
    file_name = _without_suffix(_base(archive_name))
    bundled_name = _name(entry.name) if entry else None
    source_name = manifest.name or bundled_name or folder_name or file_name
    app_id = make_app_id(source_name)
    name = manifest.name or bundled_name or _name(_readable(source_name), 200) or "App"
    version = (manifest.version or (_clean(entry.version, 50) if entry else None)
               or _version_in(folder_name) or _version_in(file_name))

    ranked = _rank(tree, _programs(tree), app_id)

    # Rule 1, then rule 2; rule 3 applies only if neither names a real file.
    program = next((path for path in (manifest.launcher, entry_program)
                    if path is not None and tree.resolve(path) is not None), None)
    if program is not None:
        real = tree.resolve(program)
        assert real is not None
        if real in ranked:
            score = ranked[real].score
        else:       # too deep or not marked executable, but named by the vendor
            score = _score(program, app_id, tree.head(real).startswith(b"\x7fELF"), set())
        ranked[real] = Candidate(program, score)
    candidates = sorted(ranked.values(), key=_order)
    vendor_named = program is not None
    if not vendor_named:
        usable = [c for c in candidates if not _denied(c.rel_path, app_id)]
        if not usable:
            candidates = []
        elif len(usable) == 1 or usable[0].score - usable[1].score >= _CLOSE:
            program = usable[0].rel_path
    blockers = _blockers(tree, app_id, vendor_named, program, candidates)
    if len(candidates) > _MAX_CANDIDATES:
        shown = candidates[:_MAX_CANDIDATES]
        if program is not None and all(c.rel_path != program for c in shown):
            shown[-1] = next(c for c in candidates if c.rel_path == program)
        candidates = shown

    if version is None:
        version = _version_of_files(tree, program)

    # Arguments belong to the program the entry names, not to another one.
    args: list[str] = []
    if entry is not None:
        same = (entry_program is None or program is None
                or tree.resolve(entry_program) == tree.resolve(program))
        args = list(entry.args) if same else []
        entry = replace(entry, args=list(args))

    names = {app_id, name.lower()}
    # With nothing preselected, the best-scoring candidate still names the icon.
    likely = program or next(
        (c.rel_path for c in candidates if not _denied(c.rel_path, app_id)), None)
    if likely is not None:
        names.add(_base(likely).lower().removesuffix(".sh"))

    def named_by_vendor(suffixes: tuple[str, ...]) -> list[str]:
        paths = []
        if manifest.icon is not None and _usable_icon(tree, manifest.icon, suffixes):
            paths.append(manifest.icon)
        if entry is not None:
            found = _bundled_icons(tree, entry.icon, _folder(entry_path), suffixes)
            paths += found[:1] if suffixes == _NATIVE_SUFFIXES else found
        return paths

    # Other formats count only when there is no PNG or SVG at all.
    rejected: dict[str, bytes | None] = {}
    icon = (_load_icon(tree, named_by_vendor(_NATIVE_SUFFIXES), rejected)
            or _load_icon(tree, _named_icons(tree, names, _NATIVE_SUFFIXES), rejected)
            or _convert_icon(tree, named_by_vendor(_ICON_SUFFIXES)
                             + _named_icons(tree, names, _ICON_SUFFIXES), rejected, convert))

    warnings = []
    if any(arg == "--no-sandbox" or arg.startswith("--no-sandbox=") for arg in args):
        warnings.append(Notice(
            "no-sandbox-flag",
            "The bundled launcher passes --no-sandbox, which turns off the app's sandbox.",
        ))

    return Guess(
        source_name=source_name,
        app_id=app_id,
        name=name,
        version=version,
        program=program,
        candidates=candidates,
        icon_path=icon[0] if icon else None,
        icon_bytes=icon[1] if icon else None,
        icon_ext=icon[2] if icon else None,
        entry=entry,
        startup_wm_class=manifest.wm_class or (entry.startup_wm_class if entry else None),
        args=args,
        # Without a field code the app would never be handed the file or link.
        mime_types=(list(entry.mime_types)
                    if entry and any(map(_TAKES_FILES.search, args)) else []),
        blockers=blockers,
        warnings=warnings,
        command_line=(icon is None and tree.resolve("product-info.json") is None
                      and not any(path.lower().endswith(".desktop") for path in tree.entries)),
        launcher_name=_base(entry_path),
    )
