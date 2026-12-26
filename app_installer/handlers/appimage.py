"""Install one AppImage file as ~/Applications/<id>.AppImage.

The dropped file is only ever read: it is never run, moved or made executable.
"""

from __future__ import annotations

import dataclasses
import os
import stat
from pathlib import Path

from app_installer.desktop_entry import ParsedEntry
from app_installer.detect import elf_info, sniff
from app_installer.found import same_app_launchers
from app_installer.handlers.appimage_reader import image_state, read_metadata
from app_installer.handlers.base import Cancelled, Context, InstallError, Journal, Progress
from app_installer.handlers.common import (
    Aside, InstalledApp, appimage_name, apply_overrides, collect_overrides, compare_installed, find_installed,
    install_launcher_and_icon, installed_app, installed_notices, is_unmanaged,
    make_app_id, plan_shared_paths, recheck, recorded_program, running_from, set_aside,
    system_app_notice, uninstall_recorded,
)
from app_installer.model import (
    DesktopEntry, Kind, Notice, Plan, PlannedPath, Record, expand_path,
)
from app_installer.safety import old_desktop_copies, sha256_file

_COPY_CHUNK = 1024 * 1024


class AppImageHandler:
    kind: Kind = "appimage"

    def detect(self, path: Path) -> bool:
        return sniff(path) in ("appimage2", "appimage1")

    def inspect(self, path: Path, ctx: Context, progress: Progress) -> Plan:
        source, digest, info = _hash_source(path, progress)

        blockers = []
        elf = elf_info(source)
        if elf is None or elf.machine != "x86_64" or not elf.is_64bit:
            blockers.append(Notice(
                "wrong-arch", "This AppImage is not built for 64-bit x86 (x86_64) computers."))

        try:
            cut = sniff(source) == "appimage2" and image_state(source) == "cut"
        except OSError as error:
            raise InstallError(f"{source} cannot be read: {error}") from error
        if cut:
            blockers.append(Notice(
                "incomplete", "This AppImage is not complete. The download may have stopped "
                              "early. Download it again."))

        progress.step("Reading the app's details")
        meta = read_metadata(source, ctx)
        if progress.cancelled():
            raise Cancelled()
        entry = ParsedEntry() if meta is None else meta.entry

        name, version = appimage_name(source, entry)
        own_id = make_app_id(name)
        app_id, previous, found_blockers = find_installed(own_id, ctx)
        blockers += found_blockers

        found = compare_installed(previous, "appimage", digest, version, ctx, progress)
        program = ctx.paths.applications / f"{app_id}.AppImage"
        plan = Plan(
            kind="appimage", app_id=app_id, name=name, original_name=name, version=version,
            source=source, source_sha256=digest, source_size=info.st_size,
            source_mtime_ns=info.st_mtime_ns, mode=found.mode,
            existing_version=found.existing_version, paths=[],
            launcher=DesktopEntry(
                app_id=app_id, name=name, program=program, args=list(entry.args), icon=None,
                generic_name=entry.generic_name, comment=entry.comment,
                categories=list(entry.categories), keywords=list(entry.keywords),
                mime_types=list(entry.mime_types), startup_wm_class=entry.startup_wm_class,
                terminal=entry.terminal, translations=dict(entry.translations),
            ),
            icon_bytes=None if meta is None else meta.icon_bytes,
            icon_ext=None if meta is None else meta.icon_ext,
            mime_types=list(entry.mime_types), register_mime=True,
            desktop_copy=ctx.config.desktop_copy_default, program=None, candidates=[],
            warnings=[], blockers=blockers,
            extra={"_own_id": own_id, "_installed_sha256": found.program_sha256,
                   "_opened": str(source),
                   "_launcher_name": "" if meta is None else meta.launcher_name},
        )
        apply_overrides(plan, previous, keep_installed=found.keep_installed)
        plan.paths = [PlannedPath(program, "file", "program", is_unmanaged(program, ctx))]
        plan.paths += plan_shared_paths(plan, ctx)

        _add_warnings(plan, None if meta is None else meta.notices, program)
        plan.warnings += installed_notices(plan, previous, found)
        plan.warnings += shared_warnings(plan, previous, ctx)
        if (plan.paths[0].replaces_unmanaged and not program.is_symlink()
                and source == program.parent.resolve() / program.name):
            plan.warnings.append(Notice(
                "source-replaced",
                f"The file you opened is {program} itself. It goes to the trash, "
                "and an identical managed copy takes its place."))
        plan.old_launchers = same_app_launchers(plan, ctx)
        return plan

    def install(self, plan: Plan, ctx: Context, progress: Progress) -> Record:
        if plan.blockers:
            raise InstallError(" ".join(blocker.message for blocker in plan.blockers))
        program = ctx.paths.applications / f"{plan.app_id}.AppImage"
        planned = [p for p in plan.paths if p.role == "program"]
        if [p.path for p in planned] != [program]:
            raise InstallError("The plan does not install this AppImage where it belongs.")

        recheck(plan, ctx, progress)
        previous = ctx.records.get(plan.app_id)
        plan.extra["_user_overrides"] = collect_overrides(plan)
        asides: list[Aside] = []
        keep = plan.keep_installed is True
        chosen = _with_installed(plan, previous) if keep and previous is not None else plan
        with ctx.records.begin(chosen) as journal:
            if not keep and not (plan.mode == "repair"
                                 and _is_intact(program, plan, previous, ctx, progress)):
                _place_program(plan, ctx, journal, planned[0], previous, asides, progress)
            install_launcher_and_icon(chosen, ctx, journal, previous=previous, asides=asides,
                                      progress=progress)
        record = ctx.records.get(plan.app_id)
        if record is None:
            raise InstallError("The install record could not be read back.")
        return record

    def uninstall(self, record: Record, ctx: Context, progress: Progress) -> None:
        uninstall_recorded(record, ctx, progress)

    def installed_app(self, record: Record, ctx: Context, progress: Progress, *,
                      quick: bool = False) -> InstalledApp:
        return installed_app(record, ctx, progress, quick=quick)


# Inspecting

def _hash_source(path: Path, progress: Progress) -> tuple[Path, str, os.stat_result]:
    """The resolved file, its hash, and the stat that belongs to that hash."""
    try:
        source = Path(path).resolve(strict=True)
        before = os.stat(source)
        digest = sha256_file(source, progress)
        after = os.stat(source)
    except (OSError, RuntimeError, ValueError) as error:
        raise InstallError(f"{path} cannot be read: {error}") from error
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise InstallError(f"{path} changed while it was being checked. Open it again.")
    return source, digest, after


def _add_warnings(plan: Plan, notices: list[Notice] | None, program: Path) -> None:
    """notices is None when the metadata could not be read.

    Replaced unmanaged items get no warning here: the confirm screen adds one for
    every PlannedPath flagged replaces_unmanaged.
    """
    if notices is None:
        plan.warnings.append(Notice(
            "metadata-unreadable",
            "The app's details could not be read from this file. Check the name, "
            "and pick an icon if you want one."))
    else:
        plan.warnings.extend(notices)
    args = plan.launcher.args if plan.launcher is not None else []
    if any(arg == "--no-sandbox" or arg.startswith("--no-sandbox=") for arg in args):
        plan.warnings.append(Notice(
            "no-sandbox-flag",
            "The app's own launcher passes --no-sandbox, which turns off its sandbox."))
    if plan.mode == "downgrade" and plan.keep_installed is None:
        plan.warnings.append(Notice(
            "downgrade",
            f"This is a downgrade: version {plan.existing_version} is installed, "
            f"and this file is version {plan.version}."))
    # The AppImage runtime stays running from the file itself while the app is open.
    if running_from(program):
        plan.warnings.append(Notice(
            "app-running", f"{plan.name} seems to be running. Close it before continuing."))


# Warnings of both file handlers

def shared_warnings(plan: Plan, previous: Record | None, ctx: Context) -> list[Notice]:
    """A hidden system launcher, and installed items that go to the trash.

    Call once plan.paths is complete.
    """
    notices = []
    hidden = system_app_notice(plan.app_id, ctx)
    if hidden is not None:
        notices.append(hidden)
    if previous is None or previous.state != "installed":
        return notices
    planned = {p.path for p in plan.paths}
    left = old_desktop_copies(previous, ctx.paths)
    recorded = [path for p in previous.paths
                if (path := expand_path(p.path, ctx.paths.home)) not in left]
    # Whether the installed Desktop copy goes depends on the checkbox: the confirm page says it.
    desktop = ctx.paths.desktop
    desktop_copy = None if desktop is None else desktop / f"{plan.app_id}.desktop"
    plan.extra["_has_desktop_copy"] = (
        desktop_copy is not None and desktop_copy in recorded and os.path.lexists(desktop_copy))
    removed = [path for path in recorded if path not in planned and os.path.lexists(path)]
    # Only when the program goes: a new icon type alone is not worth a warning.
    if any(path.parent in (ctx.paths.applications, ctx.paths.opt) for path in removed):
        notices.append(Notice(
            "removes-previous",
            f"This replaces the installed {previous.name}. These go to the trash: "
            + ", ".join(map(str, removed))))
    notices += [own_files_notice(path) for path in removed if path.parent == ctx.paths.opt]
    return notices


def own_files_notice(folder: Path) -> Notice:
    """An install folder that goes to the trash as a whole."""
    return Notice("own-files",
                  f"Anything saved inside {folder} moves to the trash with the old version. "
                  "Copy what you want to keep first.")


# Installing

def _with_installed(plan: Plan, previous: Record) -> Plan:
    """The plan for the record when the installed program is kept.

    It still is the program of the earlier download, whatever changed it since.
    """
    source = previous.source
    return dataclasses.replace(
        plan, version=plan.existing_version,
        source=Path(str(source.get("filename", ""))),
        source_sha256=source.get("sha256"), source_size=source.get("size"))


def _is_intact(program: Path, plan: Plan, previous: Record | None, ctx: Context,
               progress: Progress) -> bool:
    """Whether a repair can leave the installed program as it is."""
    found = None if previous is None else recorded_program(previous, ctx)
    # An app that updated itself to this very version: only a copy made here is recorded.
    if found is None or found[1].sha256 != plan.source_sha256:
        return False
    try:
        mode = os.lstat(program).st_mode
        if not stat.S_ISREG(mode) or not mode & stat.S_IXUSR:
            return False
        return sha256_file(program, progress) == plan.source_sha256
    except OSError:
        return False


def _place_program(plan: Plan, ctx: Context, journal: Journal, planned: PlannedPath,
                   previous: Record | None, asides: list[Aside], progress: Progress) -> None:
    """Copy to a .part file, verify it, move the old program aside and name the new one."""
    program = planned.path
    part = program.with_name(f".{program.name}.part")
    created = False
    try:
        program.parent.mkdir(parents=True, exist_ok=True)
        _remove_stale_part(part, plan.source, ctx)
        handle = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        try:
            journal.created(part, "file")
            _copy(plan, handle, progress)
            if sha256_file(part, progress) != plan.source_sha256:
                raise InstallError(
                    "The copy does not match the file that was checked. Open it again.")
            os.fchmod(handle, 0o755)
            os.fsync(handle)
        finally:
            os.close(handle)

        if os.path.lexists(program):
            owned = previous is not None and any(
                expand_path(p.path, ctx.paths.home) == program for p in previous.paths)
            if owned:
                set_aside(program, journal, asides, unmanaged=False)
            elif planned.replaces_unmanaged:
                set_aside(program, journal, asides, unmanaged=True)
            # Otherwise it appeared meanwhile, and the link below fails.
        _name_program(part, program, journal)
    except OSError as error:
        raise InstallError(f"Could not install {program}: {error}") from error
    finally:
        if created:
            part.unlink(missing_ok=True)


def _remove_stale_part(part: Path, source: Path, ctx: Context) -> None:
    """Remove what a crash left behind; anything but a plain file is left alone."""
    try:
        info = os.lstat(part)
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or part.parent != ctx.paths.applications
            or os.path.samefile(part, source)):
        raise InstallError(f"{part} is in the way. Move it somewhere else and try again.")
    part.unlink()


def _copy(plan: Plan, target: int, progress: Progress) -> None:
    # O_NONBLOCK: if the source became a FIFO, opening it must not hang.
    fd = os.open(plan.source, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise InstallError(f"{plan.source} is not a regular file.")
        copied = 0
        while True:
            if progress.cancelled():
                raise Cancelled()
            chunk = source.read(_COPY_CHUNK)
            if not chunk:
                return
            copied += len(chunk)
            if copied > plan.source_size:    # never fill the disk from a growing file
                raise InstallError(f"{plan.source} changed while it was being copied.")
            pending = memoryview(chunk)
            while pending:
                pending = pending[os.write(target, pending):]
            progress.step("Copying the program", copied / plan.source_size)


def _name_program(part: Path, program: Path, journal: Journal) -> None:
    """Give the verified copy its name, never replacing anything."""
    os.link(part, program)      # unlike rename, fails if the name is taken
    try:
        journal.created(program, "file")
    except BaseException:
        program.unlink(missing_ok=True)
        raise
    part.unlink()
    folder = os.open(program.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)
