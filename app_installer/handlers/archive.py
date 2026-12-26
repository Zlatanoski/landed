"""Install tar and zip archives into ~/.local/opt/<id>.

Everything about the archive is untrusted. install() reads it again rather than
believing what the Plan carries, and builds the whole folder in a staging folder
next to the target, so that putting it in place is a single rename.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

from app_installer.detect import sniff
from app_installer.found import same_app_launchers
from app_installer.handlers import archive_io
from app_installer.handlers.appimage import own_files_notice, shared_warnings
from app_installer.handlers.archive_guess import Guess, ReadMember, guess, strip_prefix
from app_installer.handlers.base import Cancelled, Context, InstallError, Journal, Progress
from app_installer.handlers.common import (
    Aside, InstalledApp, apply_overrides, collect_overrides, compare_installed, find_installed,
    install_launcher_and_icon, installed_app, installed_notices, is_older, is_unmanaged,
    launcher_for_program, owns, plan_shared_paths, recheck, running_from, set_aside,
    uninstall_recorded,
)
from app_installer.icon_render import usable_icon
from app_installer.model import (
    DesktopEntry, Kind, Mode, Notice, Plan, PlannedPath, Record,
)
from app_installer.safety import (
    MARKER_NAME, delete_tree, read_marker, sha256_file, write_marker,
)

_log = logging.getLogger(__name__)

_MAX_LINK_HOPS = 40


class ArchiveHandler:
    kind: Kind = "archive"

    def detect(self, path: Path) -> bool:
        return sniff(path) in ("tar", "zip")

    # Inspect

    def inspect(self, path: Path, ctx: Context, progress: Progress) -> Plan:
        source = Path(os.path.realpath(path))
        try:
            info = os.stat(source)
            digest = sha256_file(source, progress)  # also refuses what is not a file
        except OSError as error:
            raise InstallError(f"{source} cannot be read: {error}") from error
        scan = archive_io.scan(source, ctx, progress)

        blockers = list(scan.blockers)
        # A refused archive is not examined further; its file name is enough to show.
        entries = [] if blockers else scan.entries
        progress.step("Looking for the program")
        found = guess(entries, _member_reader(source, scan, progress), source.name,
                      lambda data: usable_icon(data, ctx.runner))
        if progress.cancelled():
            raise Cancelled()
        blockers += found.blockers
        blockers += _link_blockers(entries, progress)
        if not blockers and found.program is None and not found.candidates:
            blockers.append(Notice(
                "no-program", "No program that can be started was found in this archive."))

        app_id, previous, found_blockers = find_installed(found.app_id, ctx)
        blockers += found_blockers
        installed = compare_installed(previous, "archive", digest, found.version, ctx, progress)
        program = _preselected(found, previous, installed.mode)
        command_line = found.command_line and not blockers

        target = ctx.paths.opt / app_id
        plan = Plan(
            kind="archive", app_id=app_id, name=found.name, original_name=found.name,
            version=found.version, source=source, source_sha256=digest,
            source_size=info.st_size, source_mtime_ns=info.st_mtime_ns,
            mode=installed.mode, existing_version=installed.existing_version, paths=[],
            launcher=_launcher(found, app_id, program, target),
            icon_bytes=found.icon_bytes, icon_ext=found.icon_ext,
            mime_types=list(found.mime_types), register_mime=True,
            desktop_copy=ctx.config.desktop_copy_default,
            program=program, candidates=list(found.candidates),
            warnings=[], blockers=blockers,
            # The launcher's arguments and file types always are those of the guess;
            # launcher_for_program drops them while another program is chosen.
            extra={"program": program, "icon": found.icon_path,
                   "command_line": command_line, "_launcher_program": found.program,
                   "_own_id": found.app_id, "_installed_sha256": installed.program_sha256,
                   "_opened": str(source), "_launcher_name": found.launcher_name},
        )
        # Before the paths: it can change the icon's type.
        apply_overrides(plan, previous, keep_installed=installed.keep_installed)
        plan.paths = [PlannedPath(target, "dir", "program", is_unmanaged(target, ctx))]
        plan.paths += plan_shared_paths(plan, ctx)

        # Replaced items are not listed here: the confirm screen shows them itself.
        plan.warnings = list(found.warnings)
        if command_line:
            plan.warnings.append(Notice(
                "command-line-tool",
                "This looks like a command-line tool. A menu entry is of little use for it. "
                f"To use it, run the program in {target} in a terminal."))
        if installed.mode == "downgrade":
            plan.warnings.append(Notice(
                "downgrade",
                f"This is older than the installed version {installed.existing_version}."))
        if (previous is not None and previous.state == "installed" and owns(previous, target, ctx)
                and not (installed.mode == "repair" and program is not None
                         and _is_intact(target, app_id, program))):
            plan.warnings.append(own_files_notice(target))
        if running_from(target):
            plan.warnings.append(Notice(
                "app-running", "The app is running. Close it before replacing it."))
        plan.warnings += installed_notices(plan, previous, installed)
        plan.warnings += shared_warnings(plan, previous, ctx)
        plan.old_launchers = same_app_launchers(plan, ctx)
        return plan

    # Install

    def install(self, plan: Plan, ctx: Context, progress: Progress) -> Record:
        recheck(plan, ctx, progress)
        if plan.blockers:
            raise InstallError(" ".join(notice.message for notice in plan.blockers))
        if plan.launcher is None:
            raise InstallError("There is no launcher to install.")
        previous = ctx.records.get(plan.app_id)
        plan.extra["_user_overrides"] = collect_overrides(plan)

        scan = archive_io.scan(plan.source, ctx, progress)
        if scan.blockers:
            raise InstallError(" ".join(notice.message for notice in scan.blockers))
        prefix = strip_prefix(scan.entries)
        program = _checked_program(plan.program, scan.entries, prefix)

        plan.extra["program"] = program
        if not _has_vendor_icon(plan):
            plan.extra["icon"] = None  # the icon in use is not the one in the folder

        target = ctx.paths.opt / plan.app_id
        launcher = launcher_for_program(plan)
        keep = plan.mode == "repair" and _is_intact(target, plan.app_id, program)
        version = plan.version
        if keep and (version is None or is_older(version, plan.existing_version)):
            version = plan.existing_version     # the app updated itself in its folder
        # The copy shares plan.extra, so warnings still reach the record.
        chosen = dataclasses.replace(
            plan, version=version,
            launcher=dataclasses.replace(launcher, program=target / program),
            mime_types=list(launcher.mime_types))
        asides: list[Aside] = []
        with ctx.records.begin(chosen) as journal:
            if not keep:
                _place(plan, target, prefix, program, scan, ctx, journal,
                       previous=previous, asides=asides, progress=progress)
            install_launcher_and_icon(chosen, ctx, journal, previous=previous,
                                      asides=asides, progress=progress)
        record = ctx.records.get(plan.app_id)
        assert record is not None
        return record

    def uninstall(self, record: Record, ctx: Context, progress: Progress) -> None:
        uninstall_recorded(record, ctx, progress)

    def installed_app(self, record: Record, ctx: Context, progress: Progress, *,
                      quick: bool = False) -> InstalledApp:
        return installed_app(record, ctx, progress, quick=quick)


# Planning

def _member_reader(source: Path, scan: archive_io.ScanResult,
                   progress: Progress) -> ReadMember:
    """read_member for guess: each real read decompresses the archive again."""
    read = functools.partial(archive_io.read_member, source, progress=progress)

    def reader(name: str, max_bytes: int) -> bytes:
        if progress.cancelled():
            raise Cancelled()
        known = scan.small_files.get(name)
        return read(name, max_bytes) if known is None else known[:max_bytes]

    return reader


def _preselected(found: Guess, previous: Record | None, mode: Mode) -> str | None:
    """The guessed program, or the one that the installed version uses.

    Always on repair, so that it does not silently switch programs; otherwise
    only when no single program can be guessed.
    """
    chosen = None if previous is None else previous.extra.get("program")
    if (chosen == found.program or chosen not in [c.rel_path for c in found.candidates]
            or (found.program is not None and mode != "repair")):
        return found.program
    return chosen


def _launcher(found: Guess, app_id: str, program: str | None, target: Path) -> DesktopEntry:
    launcher = DesktopEntry(
        app_id=app_id, name=found.name,
        # Without a chosen program, the install folder stands in until the user picks.
        program=target if program is None else target / program,
        args=list(found.args),
        icon=None, startup_wm_class=found.startup_wm_class,
        mime_types=list(found.mime_types),
    )
    entry = found.entry
    if entry is not None:
        launcher.generic_name = entry.generic_name
        launcher.comment = entry.comment
        launcher.categories = list(entry.categories)
        launcher.keywords = list(entry.keywords)
        launcher.terminal = entry.terminal
        launcher.translations = dict(entry.translations)
    return launcher


def _has_vendor_icon(plan: Plan) -> bool:
    return (plan.icon_bytes is not None
            and hashlib.sha256(plan.icon_bytes).hexdigest()
            == plan.extra.get("_original_icon_sha256"))


# Links and the program

def _follow(path: str, readlink: Callable[[str], str | None]) -> str | None:
    """Where path leads, staying inside the install folder the whole way.

    Both paths are relative to that folder. None if the way leaves it, even to
    come back by the folder's old name (it is renamed), or never ends.
    """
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
        done.append(part)
        target = readlink("/".join(done))
        if target is None:
            continue
        hops += 1
        if hops > _MAX_LINK_HOPS or target.startswith("/"):
            return None
        done.pop()
        todo += target.split("/")[::-1]
    return "/".join(done)


def _links(entries: list[archive_io.MemberInfo], prefix: str) -> dict[str, str]:
    return {entry.path[len(prefix):]: entry.target for entry in entries
            if entry.type == "symlink" and entry.path.startswith(prefix)}


def _link_outside(path: str) -> str:
    return f"The archive contains a link that leads out of its folder: {path}"


def _link_blockers(entries: list[archive_io.MemberInfo],
                   progress: Progress) -> list[Notice]:
    """The scan checked links against the archive root; flattening moves the root."""
    links = _links(entries, strip_prefix(entries))
    for path in links:
        if progress.cancelled():
            raise Cancelled()
        if _follow(path, links.get) is None:
            return [Notice("link-outside", _link_outside(path))]
    return []


def _checked_program(program: str | None, entries: list[archive_io.MemberInfo],
                     prefix: str) -> str:
    """The chosen program, if the archive really has such a file."""
    if program is None:
        raise InstallError("No program was chosen.")
    refused = InstallError(f"The archive has no program file {program!r}.")
    if any(part in ("", ".", "..") for part in program.split("/")) or program == MARKER_NAME:
        raise refused
    files = {entry.path[len(prefix):] for entry in entries
             if entry.type in ("file", "hardlink") and entry.path.startswith(prefix)}
    if _follow(program, _links(entries, prefix).get) not in files:
        raise refused
    return program


def _disk_link(root: Path, path: str) -> str | None:
    full = root / path
    return os.readlink(full) if os.path.islink(full) else None


def _program_file(root: Path, program: str) -> Path | None:
    """The regular file that program leads to inside root, or None."""
    real = _follow(program, functools.partial(_disk_link, root))
    if real is None:
        return None
    try:
        # stat follows the links as the kernel would when starting the program.
        if not stat.S_ISREG(os.stat(root / program).st_mode):
            return None
    except OSError:
        return None
    return root / real


def _is_intact(target: Path, app_id: str, program: str) -> bool:
    """Whether the installed folder can be kept by a repair."""
    if target.is_symlink() or not target.is_dir() or read_marker(target) != app_id:
        return False
    file = _program_file(target, program)
    return file is not None and bool(file.stat().st_mode & stat.S_IXUSR)


def _check_links(root: Path) -> None:
    def fail(error: OSError) -> None:
        raise error

    for folder, folders, files in os.walk(root, onerror=fail):
        for name in folders + files:
            full = os.path.join(folder, name)
            if not os.path.islink(full):
                continue
            path = os.path.relpath(full, root)
            if _follow(path, functools.partial(_disk_link, root)) is None:
                raise InstallError(_link_outside(path))


# Placing the folder

def _place(plan: Plan, target: Path, prefix: str, program: str,
           scan: archive_io.ScanResult, ctx: Context, journal: Journal, *,
           previous: Record | None, asides: list[Aside], progress: Progress) -> None:
    """Unpack into staging, check the result and rename it to target."""
    staging = ctx.paths.staging_name()
    journal.created(staging, "dir")  # first, so that "Clean up" removes it after a crash
    try:
        ctx.paths.new_staging(staging)
    except OSError as error:
        raise InstallError(f"Could not create a folder in {ctx.paths.opt}: {error}") from error
    try:
        archive_io.extract(plan.source, staging, scan, ctx, progress, plan.source_sha256)
        root = staging / prefix  # staging itself when there is no single top folder
        if root.is_symlink() or not root.is_dir():
            raise InstallError(f"{plan.source} changed while it was being installed.")
        _remove_shipped_marker(root)
        _check_links(root)

        file = _program_file(root, program)
        if file is None:
            raise InstallError(f"The program {program!r} is missing after unpacking.")
        mode = stat.S_IMODE(file.stat().st_mode)
        if not mode & stat.S_IXUSR:  # for example a zip made without Unix modes
            file.chmod(mode | 0o111)
        write_marker(root, plan.app_id)
        root.chmod(0o755)  # staging is private, the installed folder is not

        if progress.cancelled():
            raise Cancelled()
        progress.step("Moving the app into place")
        if os.path.lexists(target):
            owned = previous is not None and owns(previous, target, ctx)
            announced = any(p.path == target and p.replaces_unmanaged for p in plan.paths)
            if owned or announced:
                set_aside(target, journal, asides, unmanaged=not owned)
        # rename would replace an empty folder that appeared meanwhile.
        if os.path.lexists(target):
            raise InstallError(f"{target} appeared during the install. Nothing was replaced.")
        os.rename(root, target)
        journal.created(target, "dir", marker=True)
    except OSError as error:
        raise InstallError(f"Could not install into {target}: {error}") from error
    finally:
        if os.path.lexists(staging):
            try:
                delete_tree(staging)
            except OSError:
                _log.exception("could not remove %s", staging)


def _remove_shipped_marker(root: Path) -> None:
    """An archive's own marker is never trusted or written through."""
    marker = root / MARKER_NAME
    if marker.is_dir() and not marker.is_symlink():
        delete_tree(marker)
    else:
        marker.unlink(missing_ok=True)
