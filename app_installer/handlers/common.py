"""Install steps shared by the AppImage and archive handlers.

A handler's install() runs, in this order: recheck, records.get (the previous
record), collect_overrides into plan.extra['_user_overrides'], records.begin,
place the program, install_launcher_and_icon.
"""

from __future__ import annotations

import base64
import configparser
import dataclasses
import hashlib
import json
import logging
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app_installer.desktop_entry import (
    MAX_ENTRY_BYTES, ParsedEntry, parse_untrusted, render, visible_name,
)
from app_installer.detect import sniff
from app_installer.handlers.appimage_reader import image_state, read_metadata
from app_installer.handlers.base import Cancelled, Context, InstallError, Journal, Progress
from app_installer.model import (
    DesktopEntry, Kind, Mode, Notice, Plan, PlannedPath, Record, RecordedPath, expand_path,
    same_installation,
)
from app_installer.paths import system_data_dirs
from app_installer.records import locked, unreadable_text
from app_installer.safety import (
    ChangedFile, aside_name, check_recorded, guarded_delete, guarded_trash,
    old_desktop_copies, read_marker, rename_aside, sha256_file, trash_aside,
)
from app_installer.system import RunError, refresh_menu

_log = logging.getLogger(__name__)

_MAX_ID = 48
_NOISE = frozenset({
    "linux", "x64", "x86", "x86-64", "amd64", "64", "64bit", "appimage",
    "portable", "public", "bin", "gtk", "qt",
})
_MORE_NOISE = frozenset({"musl", "gnu", "unknown", "linux64", "stable"})  # never the first part
NO_NAME = "app"        # the id when nothing is left of a name
_CHANNELS = "(?:alpha|beta|rc|preview|pre|dev|nightly|canary|insiders|insider|snapshot|eap)"
_CHANNEL = re.compile(rf"({_CHANNELS})[0-9]*")
_TEST_SUFFIX = rf"(?:[-+_~ .]?{_CHANNELS}\.?[0-9]*(?![A-Za-z0-9]))?"

DESKTOP_FILE_VALIDATE = "/usr/bin/desktop-file-validate"
TOOL_TIMEOUT = 30
_MAX_NAME = 200
_MAX_ICON_BYTES = 5 * 2**20
_PNG = b"\x89PNG\r\n\x1a\n"
_MAX_VERSION = 100
MAX_VENDOR_BYTES = 2**20
# The Firefox family and Electron, in the program's folder.
VERSION_FILES = ("application.ini", "resources/app/package.json")
# Numbers, then nothing, a pre-release tag, one letter, or a separated suffix.
# Anything else (a commit hash, "continuous") is not a version we can order.
_VERSION = re.compile(
    r"[vV]?([0-9]+(?:\.[0-9]+)*)"
    rf"([-+_~ .]?{_CHANNELS}[-._]?[0-9]*|[a-z]|[-+_~ ][0-9A-Za-z.+_~-]*)?"
)


def _is_version_part(part: str) -> bool:
    return re.fullmatch(r"v?[0-9]+", part) is not None


def _is_removable(parts: list[str], index: int) -> bool:
    """Whether the last part, at index, says nothing about which app this is."""
    part = parts[index]
    # A version such as 5.3.1 has been split into plain numbers by now.
    if re.fullmatch(r"[0-9]+", part) or part in _NOISE:
        return True
    if index == 0:
        return False
    if _is_version_part(part) or part in _MORE_NOISE:
        return True
    # A commit hash. Words such as "facade" and "deadbeef" have no digit.
    return (re.fullmatch(r"[0-9a-f]{7,}", part) is not None
            and re.search(r"[0-9]", part) is not None and re.search(r"[a-f]", part) is not None
            and any(map(_is_version_part, parts[:index])))


def make_app_id(source_name: str) -> str:
    """The stable id of an app."""
    parts = [part for part in re.split(r"[^a-z0-9]+", source_name.lower()) if part]
    while parts and _is_removable(parts, len(parts) - 1):
        parts.pop()
    # A channel stays, so that a test version never replaces the normal app.
    channel = _CHANNEL.fullmatch(parts[-1]) if parts else None
    if channel is not None and len(parts) > 1 and _is_version_part(parts[-2]):
        parts.pop()
        # The first part stays: 2048-beta is not the same app as 1010-beta.
        while len(parts) > 1 and _is_removable(parts, len(parts) - 1):
            parts.pop()
        parts.append(channel[1])
    return "-".join(parts)[:_MAX_ID].strip("-") or NO_NAME


def appimage_name(source: Path, entry: ParsedEntry) -> tuple[str, str | None]:
    """Name and version from the bundled desktop entry, else from the file name."""
    file_name = re.sub(r"\.appimage$", "", source.name, flags=re.IGNORECASE)
    file_name = "".join(c for c in file_name
                        if unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp"))
    file_name = visible_name(file_name)[:_MAX_NAME].strip() or NO_NAME
    version = entry.version or find_version(file_name, r"(?<![0-9.])")
    return ((entry.name or "")[:_MAX_NAME].strip() or file_name,
            version[:_MAX_VERSION] if version else None)


# Versions

def find_version(name: str, *before: str) -> str | None:
    """The version in a file or folder name; each before is a pattern that must precede it."""
    for start in before:
        found = re.search(rf"{start}[vV]?([0-9]+(?:\.[0-9]+)+{_TEST_SUFFIX})", name, re.IGNORECASE)
        if found:
            return found[1]
    # weka-3-8-7: fewer than three groups could be anything, and a last 64 is the platform.
    found = re.search(
        r"(?<![A-Za-z0-9.])[vV]?([0-9]+(?:-(?!(?:32|64)(?![A-Za-z0-9]))[0-9]+){2,})(?![A-Za-z0-9.])"
        rf"({_TEST_SUFFIX})", name, re.IGNORECASE)
    return found[1].replace("-", ".") + found[2] if found else None


def _parse_version(text: str | None) -> tuple[list[int], str] | None:
    if text is None or len(text) > _MAX_VERSION:
        return None
    match = _VERSION.fullmatch(text.strip())
    if match is None:
        return None
    return [int(part) for part in match[1].split(".")], (match[2] or "").lower()


def is_older(new: str | None, old: str | None) -> bool:
    """True only when both versions parse and new is clearly the lower one."""
    a, b = _parse_version(new), _parse_version(old)
    if a is None or b is None:
        return False
    width = max(len(a[0]), len(b[0]))
    new_core = a[0] + [0] * (width - len(a[0]))
    old_core = b[0] + [0] * (width - len(b[0]))
    if new_core != old_core:
        return new_core < old_core
    if not b[1] and re.match(rf"[-+_~ .]?{_CHANNELS}(?![a-z])", a[1]):
        return True     # 1.2-beta3 comes before 1.2
    # Same numbers: suffixes are only comparable when their words agree ("rc1", "rc2").
    new_parts, old_parts = (re.findall(r"[0-9]+|[a-z]+", suffix) for suffix in (a[1], b[1]))
    if [p for p in new_parts if not p.isdigit()] != [p for p in old_parts if not p.isdigit()]:
        return False
    return ([int(p) for p in new_parts if p.isdigit()]
            < [int(p) for p in old_parts if p.isdigit()])


def vendor_version(read: Callable[[str], bytes | None], names: Iterable[str]) -> str | None:
    """The version in the first of the vendor's files that has one.

    read gives the content of a file, or None if it is missing or above MAX_VENDOR_BYTES.
    """
    for name in names:
        data = read(name)
        if data is None:
            continue
        try:
            text = data.decode("utf-8-sig")
            if name.endswith(".ini"):
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(text)
                version = parser.get("App", "Version", fallback=None)
            else:
                content = json.loads(text)
                version = content.get("version") if isinstance(content, dict) else None
        except (ValueError, RecursionError, configparser.Error):
            continue
        if isinstance(version, str) and _parse_version(version) is not None:
            return version.strip()
    return None


# What is installed

@dataclass(frozen=True)
class InstalledApp:
    version: str | None                         # of what is on disk, else the recorded one
    changed: bool = False                       # an AppImage that differs from the recorded hash
    damaged: bool = False                       # changed, and no longer readable as an AppImage


def match_installed(app_id: str, ctx: Context) -> list[Record]:
    """The installed apps that a file with this id belongs to.

    Ids made by an earlier rule may still hold a version. RPMs never take part.
    """
    exact = ctx.records.get(app_id)
    if exact is not None and exact.kind != "rpm":
        return [exact]
    return [
        record for record in ctx.records.list()
        if record.kind != "rpm" and make_app_id(record.id) == app_id
        # An id that may have been cut short does not tell the whole name.
        and len(record.id) < _MAX_ID - 1
    ]


def find_installed(own_id: str, ctx: Context) -> tuple[str, Record | None, list[Notice]]:
    """The id to install under, the record it belongs to, and blockers.

    own_id is the id made from the file. An app installed under an older id keeps that.
    """
    matches = match_installed(own_id, ctx)
    if len(matches) > 1:
        names = ", ".join(_name_and_version(r.name, r.version) + f" ({r.id})" for r in matches)
        return own_id, None, [Notice(
            "several-installed",
            f"Several installed apps match this file: {names}. "
            "Uninstall the ones you do not need first.")]
    if not matches:
        if own_id in ctx.records.unreadable():
            return own_id, None, [Notice("unreadable-record", unreadable_text(own_id))]
        if ctx.records.get(own_id) is None:
            return own_id, None, []
        return own_id, None, [Notice(
            "id-conflict", f"An installed RPM package already uses the id {own_id}.")]
    previous = matches[0]
    if previous.state != "installing":
        return previous.id, previous, []
    return previous.id, previous, [Notice(
        "interrupted-install",
        f"An earlier install of {previous.name} was interrupted. "
        "Clean it up on the start screen first.")]


def recorded_program(record: Record, ctx: Context) -> tuple[Path, RecordedPath] | None:
    """The recorded AppImage or install folder."""
    kind, parent = (("file", ctx.paths.applications) if record.kind == "appimage"
                    else ("dir", ctx.paths.opt))
    for recorded in record.paths:
        path = expand_path(recorded.path, ctx.paths.home)
        if record.kind != "rpm" and recorded.type == kind and path.parent == parent:
            return path, recorded
    return None


def installed_app(record: Record, ctx: Context, progress: Progress, *,
                  quick: bool = False) -> InstalledApp:
    """What is on disk now; the app may have updated itself. Nothing is run.

    quick compares only the size of an AppImage instead of its hash.
    """
    return _examine(record, ctx, progress, quick)[0]


def _examine(record: Record, ctx: Context, progress: Progress | None,
             quick: bool = False) -> tuple[InstalledApp, str | None]:
    """installed_app, and the hash of an AppImage unless quick; None if there is no such file."""
    unchanged = InstalledApp(record.version)
    found = recorded_program(record, ctx)
    if found is None:
        return unchanged, None
    path, recorded = found
    if record.kind == "archive":
        version = _folder_version(path, record)
        # The recorded one may come from a name that says more than the vendor's files.
        if version is None or is_older(version, record.version):
            return unchanged, None
        return InstalledApp(version), None

    digest = None
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return unchanged, None
        if quick:
            changed = info.st_size != record.source.get("size")
        else:
            digest = sha256_file(path, progress)
            changed = digest != recorded.sha256
    except OSError:
        return unchanged, None
    if not changed:
        return unchanged, digest
    meta = read_metadata(path, ctx)
    if meta is None and _is_damaged(path):
        return InstalledApp(record.version, changed=True, damaged=True), digest
    # The recorded version is not the one of this file, so an unknown one stays unknown.
    version = None if meta is None else meta.entry.version
    return InstalledApp(version[:_MAX_VERSION] if version else None, changed=True), digest


def _is_damaged(path: Path) -> bool:
    """Whether a file whose details cannot be read is no whole AppImage any more.

    Some kinds can never be read here, and a tool may fail just now: that is no damage.
    """
    kind = sniff(path)
    if kind != "appimage2":
        return kind != "appimage1"
    try:
        return image_state(path) in ("cut", "none")
    except OSError:
        return False


def _folder_version(folder: Path, record: Record) -> str | None:
    """The version that the vendor's files in an install folder give."""
    if folder.is_symlink() or read_marker(folder) != record.id:
        return None
    root = Path(os.path.realpath(folder))

    def read(name: str) -> bytes | None:
        try:
            real = Path(os.path.realpath(root / name, strict=True))
            if not real.is_relative_to(root):
                return None
            with open(os.open(real, os.O_RDONLY | os.O_NONBLOCK), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_VENDOR_BYTES:
                    return None
                return file.read(MAX_VENDOR_BYTES)
        except (OSError, ValueError):
            return None

    names = ["product-info.json", *VERSION_FILES]
    program = record.extra.get("program")
    if isinstance(program, str):
        try:
            beside = Path(os.path.realpath(root / program)).parent
        except ValueError:
            beside = root
        if beside != root and beside.is_relative_to(root):
            names += [f"{beside.relative_to(root)}/{name}" for name in VERSION_FILES]
    return vendor_version(read, names)


@dataclass(frozen=True)
class Comparison:
    """How a file relates to what is installed."""

    mode: Mode
    existing_version: str | None = None
    keep_installed: bool | None = None          # as in Plan
    program_sha256: str | None = None           # of the installed AppImage
    damaged: bool = False


def compare_installed(previous: Record | None, kind: Kind, sha256: str, version: str | None,
                      ctx: Context, progress: Progress | None = None) -> Comparison:
    """Compare a file of this kind, hash and version with the app it belongs to."""
    if previous is None:
        return Comparison("install")
    app, installed = _examine(previous, ctx, progress)
    asks = app.changed and not app.damaged and installed != sha256
    older, newer = is_older(version, app.version), is_older(app.version, version)
    mode: Mode = "downgrade" if older else "upgrade"
    if installed == sha256 or (previous.source.get("sha256") == sha256
                               and not (asks and (older or newer))):
        mode = "repair"
    # Only an AppImage can be kept by an AppImage; a clearly newer file is a plain upgrade.
    keep = True if asks and not newer and previous.kind == kind else None
    return Comparison(mode, app.version, keep, installed, app.damaged)


def resolve_mode(app_id: str, sha256: str, version: str | None,
                 ctx: Context) -> tuple[Mode, str | None]:
    """The mode for a file with this id, and the installed version."""
    previous = ctx.records.get(app_id)
    kind: Kind = "appimage" if previous is None else previous.kind
    found = compare_installed(previous, kind, sha256, version, ctx)
    return found.mode, found.existing_version


def installed_notices(plan: Plan, previous: Record | None, found: Comparison) -> list[Notice]:
    """Warnings about the app that this file belongs to."""
    if previous is None or previous.state != "installed":
        return []
    notices = []
    own_id = plan.extra.get("_own_id", plan.app_id)
    installed = _name_and_version(previous.name, found.existing_version)
    replaced = ("" if plan.mode == "repair" or plan.keep_installed is not None
                else " Installing this file replaces it.")
    if own_id != previous.id:
        notices.append(Notice(
            "matched-by-name",
            f"This counts as the same app as the installed {installed}, because the names are "
            f"the same without version numbers ({previous.id}).{replaced}"))
    elif own_id == NO_NAME and replaced:
        notices.append(Notice(
            "matched-by-name",
            f"The name of this app says too little to tell it from the installed {installed}, "
            f"which may be another one.{replaced}"))
    elif (replaced and not previous.user_overrides.get("name")
            and _not_in_id(plan.original_name) != _not_in_id(previous.name)):
        notices.append(Notice(
            "matched-by-name",
            f"The names differ, so the installed {installed} may be another app.{replaced}"))
    if plan.keep_installed is not None:
        notices.append(Notice(
            "program-changed",
            "The installed program was changed after it was installed. It may have updated "
            f"itself. Installed: {_version_text(found.existing_version)}. "
            f"This file: {_version_text(plan.version)}. "
            "The installed program is kept unless you choose the one from this file."))
    if found.damaged:
        notices.append(Notice(
            "program-damaged",
            "The installed program was changed after it was installed and is damaged. "
            "The one from this file replaces it."))
    return notices


def _not_in_id(name: str) -> set[str]:
    """The letters and signs that tell apps apart but that make_app_id leaves out."""
    return {c for c in unicodedata.normalize("NFC", name).lower()
            if c in "+#" or not c.isascii() and unicodedata.category(c).startswith("L")}


def _version_text(version: str | None) -> str:
    return f"version {version}" if version else "unknown version"


def _name_and_version(name: str, version: str | None) -> str:
    return f"{name} {version}" if version else name


# Launching

@dataclass(frozen=True)
class LaunchCommand:
    argv: list[str]
    terminal: bool


def launch_command(record: Record, ctx: Context) -> LaunchCommand:
    """What the recorded launcher starts, if that still is the installed program."""
    launcher = ctx.paths.launchers / f"{record.id}.desktop"
    found = recorded_program(record, ctx)
    if found is None or launcher not in [
            expand_path(p.path, ctx.paths.home) for p in record.paths]:
        raise InstallError(f"{record.name} has no launcher that this app made.")
    try:
        with open(os.open(launcher, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise InstallError(f"{launcher} is not a regular file.")
            data = file.read(MAX_ENTRY_BYTES + 1)
    except OSError as error:
        raise InstallError(f"The launcher cannot be read: {error}") from error
    entry = parse_untrusted(data)

    changed = InstallError(f"{launcher} was changed and does not start the installed program.")
    if entry.exec_program is None:
        raise changed
    program, target = Path(entry.exec_program), found[0]
    if record.kind == "appimage":
        inside = program == target and not program.is_symlink()
    else:
        inside = (program.is_relative_to(target) and ".." not in program.parts
                  and not target.is_symlink()
                  and Path(os.path.realpath(program)).is_relative_to(os.path.realpath(target)))
    if not inside:
        raise changed
    if not program.is_file():
        raise InstallError(f"{program} is missing.")

    args = []
    for arg in entry.args:
        plain = re.sub(r"%(.)", lambda code: "%" if code[1] == "%" else "", arg)
        if plain or not arg:    # an argument that only was a field code goes
            args.append(plain)
    return LaunchCommand([str(program), *args], entry.terminal)


# Overrides

def apply_overrides(plan: Plan, previous: Record | None, *,
                    keep_installed: bool | None = None) -> None:
    """Reapply the user's earlier name and icon. Call before paths are planned.

    keep_installed is what the confirm screen starts with, None if there is nothing to ask.
    """
    plan.keep_installed = keep_installed
    plan.extra.pop("warnings", None)
    plan.extra["_original_icon_sha256"] = (
        None if plan.icon_bytes is None else hashlib.sha256(plan.icon_bytes).hexdigest()
    )
    if previous is None:
        return
    name = previous.user_overrides.get("name")
    if isinstance(name, str):
        name = visible_name("".join(
            c for c in name if unicodedata.category(c) not in ("Cc", "Cs", "Zl", "Zp")
        ))[:_MAX_NAME].strip()
        if name:
            plan.name = name
            if plan.launcher is not None:
                plan.launcher.name = name
    icon = _decode_icon(previous.user_overrides.get("icon"))
    if icon is not None:
        plan.extra["_vendor_icon"] = (plan.icon_bytes, plan.icon_ext)  # for the UI
        plan.icon_bytes, plan.icon_ext = icon


def _decode_icon(value: Any) -> tuple[bytes, Literal["png", "svg"]] | None:
    """A stored icon override, or None if it is not a plausible PNG or SVG."""
    if not isinstance(value, dict):
        return None
    ext, text = value.get("ext"), value.get("data")
    if not isinstance(text, str) or len(text) > _MAX_ICON_BYTES * 4 // 3 + 4:
        return None
    try:
        data = base64.b64decode(text, validate=True)
    except ValueError:
        return None
    if len(data) > _MAX_ICON_BYTES:
        return None
    if ext == "png" and data.startswith(_PNG):
        return data, "png"
    if ext == "svg" and data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith((b"<svg", b"<?xml")):
        return data, "svg"
    return None


def collect_overrides(plan: Plan) -> dict[str, Any]:
    """What the user changed, in the form the record stores."""
    icon = None
    # Without apply_overrides the vendor's icon is unknown, so nothing is pinned.
    if plan.icon_bytes is not None and plan.icon_ext and "_original_icon_sha256" in plan.extra:
        if hashlib.sha256(plan.icon_bytes).hexdigest() != plan.extra["_original_icon_sha256"]:
            icon = {"ext": plan.icon_ext,
                    "data": base64.b64encode(plan.icon_bytes).decode("ascii")}
    name = plan.name if plan.name != plan.original_name else None
    # The confirm screen has no way to edit arguments.
    return {"name": name, "icon": icon, "extra_args": None}


# Planning and rechecking

def launcher_for_program(plan: Plan) -> DesktopEntry:
    """plan.launcher for the program chosen now; the plan is not changed.

    plan.extra['_launcher_program'] names the program that the launcher's
    arguments and file types belong to. Plans without the key get their
    launcher as it is.
    """
    launcher = plan.launcher
    assert launcher is not None
    if "_launcher_program" not in plan.extra or plan.program is None:
        return launcher
    folder = next(p.path for p in plan.paths if p.role == "program")
    launcher = dataclasses.replace(launcher, program=folder / plan.program)
    if plan.program != plan.extra["_launcher_program"]:
        launcher.args, launcher.mime_types = [], []
    return launcher


def system_app_notice(app_id: str, ctx: Context) -> Notice | None:
    """A warning if our launcher would hide one that is installed on the system."""
    for folder in system_data_dirs(ctx.paths):
        launcher = folder / "applications" / f"{app_id}.desktop"
        if os.path.exists(launcher):
            return Notice(
                "hides-system-app",
                f"This will hide the launcher of an app installed on the system: {launcher}")
    return None


def is_unmanaged(path: Path, ctx: Context) -> bool:
    """Whether something is at path that no installed record owns."""
    if not os.path.lexists(path):
        return False
    return not any(owns(record, path, ctx) for record in ctx.records.list()
                   if record.state == "installed")


def owns(record: Record, path: Path, ctx: Context) -> bool:
    """Whether what is at path now belongs to the record.

    A folder must still have the app's marker: the user may have put another one there.
    """
    return any(
        expand_path(recorded.path, ctx.paths.home) == path
        and (recorded.type != "dir"
             or not path.is_symlink() and read_marker(path) == record.id)
        for recorded in record.paths)


def _icon_path(plan: Plan, ctx: Context) -> Path | None:
    """Where the icon goes now; the confirm screen may have changed its type."""
    if plan.icon_bytes is None or plan.icon_ext not in ("png", "svg"):
        return None
    return ctx.paths.icons / f"{plan.app_id}.{plan.icon_ext}"


def plan_shared_paths(plan: Plan, ctx: Context) -> list[PlannedPath]:
    """Icon (if any), launcher and Desktop copy.

    Without a Desktop folder there is no copy, and plan.desktop_copy is switched off.
    """
    launcher = f"{plan.app_id}.desktop"
    desktop = ctx.paths.desktop
    if desktop is None:
        plan.desktop_copy = False
    wanted: list[tuple[Path | None, Literal["icon", "launcher", "desktop_copy"]]] = [
        (_icon_path(plan, ctx), "icon"),
        (ctx.paths.launchers / launcher, "launcher"),
        (None if desktop is None else desktop / launcher, "desktop_copy"),
    ]
    return [
        PlannedPath(path, "file", role, is_unmanaged(path, ctx))
        for path, role in wanted if path is not None
    ]


def recheck(plan: Plan, ctx: Context, progress: Progress | None = None) -> None:
    """Raise InstallError if anything changed since the Plan was made."""
    plan.extra.pop("warnings", None)  # from an earlier attempt with this Plan
    try:
        info = os.stat(plan.source)
    except OSError as error:
        raise InstallError(f"{plan.source} can no longer be read: {error}") from error
    if (not stat.S_ISREG(info.st_mode) or info.st_size != plan.source_size
            or info.st_mtime_ns != plan.source_mtime_ns):
        raise InstallError(f"{plan.source} changed since it was checked. Open it again.")
    app_id, previous, blockers = find_installed(plan.extra.get("_own_id", plan.app_id), ctx)
    now = compare_installed(previous, plan.kind, plan.source_sha256, plan.version, ctx, progress)
    if (blockers or app_id != plan.app_id
            or (now.mode, now.existing_version) != (plan.mode, plan.existing_version)
            or now.program_sha256 != plan.extra.get("_installed_sha256", now.program_sha256)
            or (plan.keep_installed is not None and now.keep_installed is None)):
        raise InstallError("What is installed changed since the file was checked. Open it again.")

    icon = _icon_path(plan, ctx)
    for planned in plan.paths:
        if planned.role == "desktop_copy" and not plan.desktop_copy:
            continue
        if planned.role == "icon" and planned.path != icon:
            continue
        if is_unmanaged(planned.path, ctx) != planned.replaces_unmanaged:
            raise InstallError(f"{planned.path} changed since the file was checked. Open it again.")
    if icon is not None and not any(p.path == icon for p in plan.paths) and is_unmanaged(icon, ctx):
        raise InstallError(f"{icon} already exists and was not created by this app.")


# Installing

@dataclass
class Aside:
    """An item renamed out of the way, to be trashed once the install succeeded."""

    original: Path
    aside: Path
    unmanaged: bool


def set_aside(path: Path, journal: Journal, asides: list[Aside], *, unmanaged: bool) -> None:
    aside = aside_name(path)
    journal.moved_aside(path, aside)  # first, so that a crash can still be undone
    try:
        rename_aside(path, aside)
    except OSError as error:
        raise InstallError(f"Could not move {path} out of the way: {error}") from error
    asides.append(Aside(path, aside, unmanaged))


def _warn(plan: Plan, text: str) -> None:
    plan.extra.setdefault("warnings", []).append(text)


def _check_cancelled(progress: Progress) -> None:
    if progress.cancelled():
        raise Cancelled()


def install_launcher_and_icon(plan: Plan, ctx: Context, journal: Journal, *,
                              previous: Record | None, asides: list[Aside],
                              progress: Progress) -> None:
    """Write icon, launcher and Desktop copy, then trash what was set aside.

    Call inside records.begin(), with the program already in place.
    """
    _check_cancelled(progress)
    progress.step("Creating the launcher")
    if plan.launcher is None:
        raise InstallError("There is no launcher to install.")

    icon = _icon_path(plan, ctx)
    translations = plan.launcher.translations
    if plan.name != plan.original_name:
        # A translated name would hide the new one on a localised desktop.
        translations = {k: v for k, v in translations.items() if not k.startswith("Name[")}
    entry = dataclasses.replace(plan.launcher, name=plan.name, icon=icon,
                                translations=translations)
    try:
        text = render(entry, register_mime=plan.register_mime).encode("utf-8")
    except ValueError as error:
        raise InstallError(f"The launcher cannot be written: {error}") from error

    launcher = ctx.paths.launchers / f"{plan.app_id}.desktop"
    files: list[tuple[Path, bytes, int]] = []
    if icon is not None:
        files.append((icon, plan.icon_bytes or b"", 0o644))
    files.append((launcher, text, 0o644))
    if plan.desktop_copy and ctx.paths.desktop is not None:
        files.append((ctx.paths.desktop / launcher.name, text, 0o755))

    new_paths = {path for path, _, _ in files}
    new_paths.update(p.path for p in plan.paths if p.role == "program")
    owned = [] if previous is None else [
        (recorded, expand_path(recorded.path, ctx.paths.home)) for recorded in previous.paths
    ]
    owned_paths = {path for _, path in owned}
    announced = {p.path for p in plan.paths if p.replaces_unmanaged}

    for path, data, mode in files:
        if os.path.lexists(path):
            if path in owned_paths:
                set_aside(path, journal, asides, unmanaged=False)
            elif path in announced:
                set_aside(path, journal, asides, unmanaged=True)
            # Otherwise it appeared meanwhile, and the exclusive create fails.
        _create_file(path, data, mode, journal)

    # What the previous version owned and this one does not have would be orphaned.
    # A Desktop copy in an earlier Desktop folder is left alone and stays in the record.
    left = [] if previous is None else old_desktop_copies(previous, ctx.paths)
    for recorded, path in owned:
        if path in new_paths or path in left or not os.path.lexists(path):
            continue
        try:
            check_recorded(recorded, ctx, app_id=plan.app_id, force=True)
        except InstallError as error:
            _warn(plan, f"An item of the previous version was left in place: {error}")
            continue
        set_aside(path, journal, asides, unmanaged=False)

    if plan.trash_old_launchers:
        from app_installer.found import same_app_launchers     # it imports this module
        for path in same_app_launchers(plan, ctx):
            if path in plan.old_launchers and path not in new_paths:
                set_aside(path, journal, asides, unmanaged=True)

    _validate(launcher, plan, ctx)
    for problem in refresh_menu(ctx.paths.launchers, ctx.runner):
        _warn(plan, problem)

    _check_cancelled(progress)
    # From here on nothing may raise or cancel: the old version may be in the trash.
    for item in asides:
        _trash(item, plan, ctx, journal)


def _create_file(path: Path, data: bytes, mode: int, journal: Journal) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # O_EXCL: never write through or over something that is already there.
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(handle, "wb") as file:
            journal.created(path, "file")
            os.fchmod(file.fileno(), mode)  # independent of the umask
            file.write(data)
    except OSError as error:
        raise InstallError(f"Could not write {path}: {error}") from error


def _validate(launcher: Path, plan: Plan, ctx: Context) -> None:
    try:
        result = ctx.runner.run([DESKTOP_FILE_VALIDATE, str(launcher)], timeout=TOOL_TIMEOUT)
    except RunError as error:
        _warn(plan, f"The launcher was not validated: {error}")
        return
    if result.code != 0:
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace").strip()
        raise InstallError(f"The launcher is not valid: {output[:2000]}")


def _trash(item: Aside, plan: Plan, ctx: Context, journal: Journal) -> None:
    try:
        trash_aside(item.aside, ctx)
    except Exception as error:  # nothing may escape at this point
        _warn(plan, f"Could not move the old item to the trash; it is still at {item.aside} "
                    f"({error}).")
        return
    if item.unmanaged:
        try:
            journal.replaced(item.original)
        except Exception:
            _log.exception("could not record that %s was replaced", item.original)


# Uninstalling

def uninstall_recorded(record: Record, ctx: Context, progress: Progress,
                       force_changed: bool = False, delete_permanently: bool = False) -> None:
    """Trash every recorded path and drop the record.

    Only a Desktop copy in an earlier Desktop folder is left alone.

    The keys '_force_changed' and '_delete_permanently' in record.extra do the
    same as the arguments, for callers that only have Handler.uninstall.
    """
    force_changed = force_changed or record.extra.get("_force_changed") is True
    delete_permanently = delete_permanently or record.extra.get("_delete_permanently") is True

    # Held so that no other window installs or removes meanwhile.
    with locked(ctx.paths):
        current = ctx.records.get(record.id)
        if (current is None or current.state != "installed"
                or not same_installation(current, record)):
            raise InstallError("What is installed changed. Look at the list again.")

        left = old_desktop_copies(record, ctx.paths)
        paths = [p for p in record.paths if expand_path(p.path, ctx.paths.home) not in left]
        # Every check first, so that a refusal leaves the whole app in place.
        changed: list[Path] = []
        for recorded in paths:
            try:
                check_recorded(recorded, ctx, app_id=record.id, force=force_changed)
            except ChangedFile as error:
                changed.append(error.path)
        if changed:
            first = ChangedFile(changed[0])
            first.paths = changed
            raise first

        _check_cancelled(progress)
        remove = guarded_delete if delete_permanently else guarded_trash
        for recorded in reversed(paths):
            progress.step(f"Removing {recorded.path}")
            remove(recorded, ctx, app_id=record.id, force=force_changed)
        ctx.records.remove(record.id)

    for problem in refresh_menu(ctx.paths.launchers, ctx.runner):
        _log.warning("%s", problem)


# Running programs

def running_from(path: Path, proc_root: Path = Path("/proc")) -> bool:
    """Whether a process runs the file at path, or a program below that folder."""
    target = Path(os.path.realpath(path))
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            executable = os.readlink(proc_root / entry / "exe")
        except OSError:  # gone, a kernel thread, or another user's
            continue
        if Path(executable.removesuffix(" (deleted)")).is_relative_to(target):
            return True
    return False
