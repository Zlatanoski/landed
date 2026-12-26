"""Install and remove one RPM package through dnf5 and rpm.

The rpm database decides what happened, never an exit code, and the package history
decides whether a package is the app's own, never a record file. The shared
resolve_mode(), recheck() and uninstall_recorded() must not be used here: they go by
the app's records.
"""

from __future__ import annotations

import dataclasses
import grp
import hashlib
import json
import logging
import os
import pwd
import re
import secrets
import stat
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from app_installer.detect import sniff
from app_installer.handlers.base import (
    Cancelled, Context, HistoryUnclear, InstallError, Journal, PreviewFailed, Progress,
    RemovalRefused, RpmBackend, RpmBuild, RpmChange, RpmDatabase, RpmRemoval, RpmStatus,
    Unfinished, check_names,
)
from app_installer.handlers.rpm_backend import DNF5, PKEXEC, RPM, CommandFailed, DnfRpmBackend
from app_installer.model import (
    Kind, Mode, Notice, Plan, Record, expand_path, same_installation,
)
from app_installer.records import Unconfirmed, locked, unreadable_text
from app_installer.safety import sha256_file

try:
    from app_installer.handlers import rpm_inspect
except (ImportError, AttributeError):    # python3-rpm is missing or too old
    rpm_inspect = None

if TYPE_CHECKING:
    from app_installer.handlers.rpm_inspect import RpmFile, RpmInfo, SignatureState

_log = logging.getLogger(__name__)

HeaderReader = Callable[[Path], "RpmInfo"]
SignatureReader = Callable[[Path, Context], "SignatureState"]
# Whose the installed build is: the app's own, or one that updates put in its place.
Followed = Literal["ours", "updated"]

DROPPED = "@commandline"            # the repository dnf5 shows for a file
FEDORA = "Fedora Project"          # the vendor of Fedora's own packages
_COPY_CHUNK = 1024 * 1024
_MAX_TEXT = 500
_MAX_PATHS = 10
_BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_MODES: dict[str, Mode] = {"install": "install", "upgrade": "upgrade",
                           "downgrade": "downgrade", "reinstall": "repair"}
_MAKECACHE = "If a download failed, run `sudo dnf makecache` and try again."
_CHANGED_SINCE = "What would be installed has changed. Open the file again."
_LIST_CHANGED = "What is installed has changed. Look at the list again."
_CHANGED_OUTSIDE = "This package was changed outside this app, so the app will not remove it."
_UNSUPPORTED = ("RPM packages cannot be installed or removed on this computer: "
                "dnf5, rpm, rpmkeys, pkexec or python3-rpm is missing.")


OWN_PACKAGE = "landed"    # see packaging/


def rpm_app_id(name: str, arch: str) -> str:
    """The app id of a package."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30]
    digest = hashlib.sha256(f"{name}.{arch}".encode("utf-8", "surrogateescape")).hexdigest()
    return f"rpm-{slug}-{digest[:8]}"


def is_rpm_app_id(app_id: str) -> bool:
    return re.fullmatch(r"rpm-[a-z0-9-]*-[0-9a-f]{8}", app_id) is not None


def system_rpm_handler() -> RpmHandler | UnsupportedRpmHandler:
    """The handler for this computer."""
    tools = [DNF5, RPM, PKEXEC] + ([] if rpm_inspect is None else [rpm_inspect.RPMKEYS])
    if rpm_inspect is None or not all(os.access(tool, os.X_OK) for tool in tools):
        return UnsupportedRpmHandler()
    return RpmHandler(rpm_inspect.read_header, rpm_inspect.signature_state,
                      rpm_inspect.SystemRpmDatabase(), DnfRpmBackend())


class UnsupportedRpmHandler:
    """Stands in where a tool is missing: every RPM is blocked, nothing is changed."""

    kind: Kind = "rpm"

    def detect(self, path: Path) -> bool:
        return sniff(path) == "rpm"

    def inspect(self, path: Path, ctx: Context, progress: Progress) -> Plan:
        plan = _new_plan(path, progress)
        plan.blockers.append(Notice("rpm-unsupported", _UNSUPPORTED))
        return plan

    def _refuse(self, *args: Any) -> Any:
        raise InstallError(_UNSUPPORTED)

    install = uninstall = status = plan_removal = forget = recover = _refuse

    def removal_command(self, record: Record, ctx: Context) -> str | None:
        return None


@dataclass
class _Result:
    """What the result page has to say after a success."""

    message: str = ""
    warnings: list[str] = dataclasses.field(default_factory=list)


class RpmHandler:
    kind: Kind = "rpm"

    def __init__(self, header_reader: HeaderReader, signature_reader: SignatureReader,
                 database: RpmDatabase, backend: RpmBackend) -> None:
        self._read_header = header_reader
        self._read_signature = signature_reader
        self._database = database
        self._backend = backend

    def detect(self, path: Path) -> bool:
        return sniff(path) == "rpm"

    # Inspect

    def inspect(self, path: Path, ctx: Context, progress: Progress) -> Plan:
        plan = _new_plan(path, progress)
        progress.step("Reading the package")
        info = self._read_header(plan.source)
        _describe(plan, info)
        plan.blockers += rpm_inspect.header_blockers(info)
        if plan.blockers:
            return plan

        _check_cancelled(progress)
        progress.step("Checking the signature")
        signature = self._read_signature(plan.source, ctx)
        plan.extra["signature"] = signature
        if signature == "bad":
            plan.blockers.append(Notice(
                "bad-signature",
                "The signature or a checksum of this package is wrong. "
                "The file is damaged or was changed."))
        elif signature == "no-digest":
            plan.blockers.append(Notice(
                "no-digest", "This package is too old: it has no checksum Fedora accepts."))
        if plan.blockers:
            return plan

        _check_cancelled(progress)
        try:
            followed = self._compare_installed(plan, info.build, ctx)
            if not plan.blockers:
                self._add_preview(plan, info, followed == "updated", ctx, progress)
        except PreviewFailed as error:
            plan.blockers.append(Notice(error.code, str(error)))
        except InstallError as error:    # the rpm database or the history cannot be read
            plan.blockers.append(Notice("preview-failed", str(error)))
        _check_cancelled(progress)
        if not plan.blockers:
            _add_warnings(plan, info)
        return plan

    def _compare_installed(self, plan: Plan, build: RpmBuild, ctx: Context) -> Followed | None:
        """Step 5: what is installed, and whether it is the app's own."""
        previous = ctx.records.get(plan.app_id)
        if previous is None and plan.app_id in ctx.records.unreadable():
            plan.blockers.append(Notice("unreadable-record", unreadable_text(plan.app_id)))
            return None
        if previous is not None and (previous.kind != "rpm" or (
                previous.extra.get("name"), previous.extra.get("arch")
        ) != (build.name, build.arch)):
            plan.blockers.append(Notice(
                "id-conflict",
                f"The app's record {plan.app_id} belongs to something else, "
                "so this package cannot be recorded."))
            return None
        if previous is not None and previous.state == "installing":
            plan.blockers.append(Notice(
                "interrupted-install",
                f"An earlier install of {build.name} was interrupted. "
                "Clean it up on the start screen first."))
            return None

        installed = self._database.builds(build.name)
        plan.extra["_installed"] = _build_rows(installed)
        for record in ctx.records.list():
            other = _recorded_build(record)
            if (other is not None and other.name == build.name and other.arch != build.arch
                    and any(item.arch == other.arch for item in installed)):
                plan.blockers.append(Notice(
                    "other-arch",
                    "This app already installed this package for another architecture "
                    f"({other.arch}). Uninstall that one first."))
                return None
        followed = None
        if previous is not None and installed:
            try:
                _, followed = self._follow(previous, installed, ctx)
            except Unfinished:
                followed = "updated"        # installing this file settles it
                plan.extra["_unfinished"] = True
            except RemovalRefused as reason:
                _log.info("%s is not the app's any more: %s", previous.id, reason)
        plan.extra["owned"] = followed is not None or not installed
        if any(item.nevra == build.nevra for item in installed):
            if followed is not None:
                plan.mode = "repair"
            else:
                plan.blockers.append(Notice(
                    "already-installed",
                    "This version is already installed, and this app has no record of "
                    "installing it."))
        return followed

    def _follow(self, record: Record, installed: list[RpmBuild],
                ctx: Context) -> tuple[RpmBuild, Followed]:
        """The installed build, if the record still stands for it.

        RemovalRefused with the reason if not, HistoryUnclear if that cannot be told now,
        and Unfinished if it does, but an update did not end.
        """
        recorded = _recorded_build(record)
        if recorded is None:
            raise RemovalRefused("The app's record of this package cannot be used.")
        if record.extra.get("seen_gone"):
            raise RemovalRefused("This package was removed and installed again outside this app.")
        state: Followed = "updated"
        unfinished = None
        for build in installed:
            try:
                state = self._trace(build, recorded, record.extra, ctx)
            except Unfinished as error:
                state, unfinished = "updated", error
            if (state == "updated" and record.extra.get("vendor") != FEDORA
                    and self._database.details(build).vendor == FEDORA):
                raise RemovalRefused("Fedora provides this package now.")
        if len(installed) > 1:
            raise Unfinished("An update did not finish, so two versions are installed.")
        if unfinished is not None:
            raise unfinished
        return installed[0], state

    def _trace(self, build: RpmBuild, recorded: RpmBuild, extra: dict[str, Any],
               ctx: Context) -> Followed:
        """How the install that a plan or record describes led to this build."""
        return self._backend.trace(
            build, recorded, extra.get("proof"), ctx, fresh=extra.get("fresh") is True,
            seen_tids=extra.get("seen_tids", ()))

    def _added(self, build: RpmBuild, extra: dict[str, Any], ctx: Context) -> bool:
        """Whether the install that a plan or record describes put exactly this build there."""
        try:
            return self._trace(build, build, extra, ctx) == "ours"
        except RemovalRefused:
            return False

    def _add_preview(self, plan: Plan, info: RpmInfo, updated: bool, ctx: Context,
                     progress: Progress) -> None:
        """Step 6: what dnf5 would do."""
        build, owned = info.build, plan.extra["owned"]
        progress.step("Checking what would change")
        changes = self._backend.preview_install(
            plan.source, reinstall=plan.mode == "repair", ctx=ctx)
        plan.extra["_changes"] = _change_rows(changes)
        dropped = [change for change in changes if change.repo == DROPPED]
        if len(dropped) != 1 or (dropped[0].name, dropped[0].evr, dropped[0].arch) != (
                build.name, _evr(build), build.arch):
            raise PreviewFailed(
                "preview-failed", "The package manager would not install exactly this package.")
        target = dropped[0]
        mode = _MODES.get(target.action)
        if mode is None or (mode == "repair") != (plan.mode == "repair"):
            raise PreviewFailed(
                "preview-failed",
                "The package manager would not do what is expected with this package.")
        plan.mode = mode
        plan.existing_version = next(
            (_short_evr(evr) for name, evr, _ in target.replaces if name == build.name), None)
        plan.extra["_beside"] = beside = (
            bool(plan.extra["_installed"]) and target.action == "install"
            and all(name != build.name for name, _, _ in target.replaces))

        block = plan.blockers.append
        if beside and owned and not plan.extra["_unfinished"]:
            block(Notice("beside-own",
                         "This app already installed another version of this package, and "
                         "this one would not replace it. With both installed, the app could "
                         "uninstall neither. Uninstall the other version first."))
        if removed := _removed(changes):
            block(Notice("would-remove",
                         "Installing this package would remove or replace other packages: "
                         + ", ".join(removed)))
        others = [change for change in changes if change is not target]
        if older := [_label(c) for c in others if c.action == "downgrade"]:
            block(Notice("would-downgrade",
                         "Installing this package would downgrade other packages: "
                         + ", ".join(older)))
        if mode == "downgrade" and not owned:
            block(Notice("would-downgrade",
                         "A newer version of this package is already on your system. "
                         "The app will not downgrade a package it did not add."))
        elif mode == "downgrade" and updated:
            block(Notice("would-downgrade",
                         "System updates have installed a newer version. "
                         "The app will not go back to an older one."))
        overwritten, unchecked = self._overwritten(info, progress)
        if overwritten:
            block(_overwrite_notice(overwritten))
        homes = self._changed_homes(info, ctx)
        if homes:
            block(_home_notice(homes))
        names = {build.name, *(name for name, _, _ in target.replaces)}
        if protected := sorted(names & self._backend.protected(ctx)):
            block(Notice("protected-package",
                         "Fedora protects this package, so the app does not change it: "
                         + ", ".join(protected)))

        if mode == "downgrade":
            plan.warnings.append(Notice(
                "downgrade",
                f"This is a downgrade: version {plan.existing_version} is installed, "
                f"and this file is version {plan.version}."))
        if updated := [_label(c) for c in others if c.action == "upgrade"]:
            plan.warnings.append(Notice(
                "updates-others", "This also updates other packages: " + ", ".join(updated)))
        if ghosts := self._existing_ghosts(info):
            plan.warnings.append(Notice(
                "ghost-files",
                "These existing files will belong to the package and are deleted when it is "
                f"uninstalled: {_path_list(ghosts)}"))
        if folders := [f"{_line(item.path, 400)} (new owner {_line(item.user, 40)}:"
                       f"{_line(item.group, 40)}, new mode {item.mode:04o})"
                       for item in self._changed_folders(info) if item.path not in homes]:
            plan.warnings.append(Notice(
                "changed-folders",
                "This package changes the owner or the access rights of these existing "
                "folders, and uninstalling it does not change them back: "
                f"{_path_list(folders)}"))
        if unchecked:
            plan.warnings.append(Notice(
                "unchecked-files",
                "Without administrator rights the app cannot tell whether these files exist "
                "already and would be overwritten: " + _path_list(unchecked)))

    def _overwritten(self, info: RpmInfo, progress: Progress) -> tuple[list[str], list[str]]:
        """Existing files that no package owns, and paths that could not be checked."""
        found, unchecked = [], []
        unowned = self._unowned(info)
        for number, item in enumerate(info.files):
            if item.is_ghost:
                continue
            if number % 50 == 0:
                _check_cancelled(progress)
                progress.step("Checking for files in the way", number / len(info.files))
            try:
                if not os.path.isabs(item.path):
                    raise ValueError("relative path")
                os.lstat(item.path)
                if item.is_dir and _is_folder(item.path):
                    continue
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                unchecked.append(item.path)
                continue
            if unowned(item.path):
                found.append(item.path)
        return found, unchecked

    def _existing_ghosts(self, info: RpmInfo) -> list[str]:
        """Existing files that no package owns and that this one would take over.

        rpm does not write a %ghost file, but it deletes it with the package.
        """
        unowned = self._unowned(info)
        return [item.path for item in info.files
                if item.is_ghost and _is_present(item.path) and unowned(item.path)]

    def _changed_folders(self, info: RpmInfo) -> list[RpmFile]:
        """Existing folders that no package owns and that rpm would not leave as they are."""
        unowned = self._unowned(info)
        return [item for item in info.files if _would_change(item) and unowned(item.path)]

    def _changed_homes(self, info: RpmInfo, ctx: Context) -> list[str]:
        """Folders that rpm would change and that are, hold or lie inside a home folder.

        One that holds a home counts only if no package owns it: / and /home are Fedora's.
        """
        homes, unowned = _home_folders(ctx), self._unowned(info)
        found = []
        for item in info.files:
            if not _would_change(item):
                continue
            places = _both_ways(item.path)
            if (any(place.is_relative_to(home) for place in places for home in homes)
                    or any(top in place.parents for place in places for top in _both_ways("/home"))
                    or any(home.is_relative_to(place) for place in places for home in homes)
                    and unowned(item.path)):
                found.append(item.path)
        return found

    def _unowned(self, info: RpmInfo) -> Callable[[str], bool]:
        """A test for paths that no package owns.

        One lookup takes milliseconds and an update has thousands of files, so what the
        installed builds of the package own is read at once. Never keep it for later.
        """
        known = self._database.files(info.build.name)
        return lambda path: path not in known and not self._database.owners(path)

    # Install

    def install(self, plan: Plan, ctx: Context, progress: Progress) -> Record:
        if plan.blockers:
            raise InstallError("\n".join(blocker.message for blocker in plan.blockers))
        build = _build_of(plan.extra)
        check_names(build)
        if plan.app_id != rpm_app_id(build.name, build.arch):
            raise InstallError("The plan does not belong to this package.")
        if plan.extra["signature"] not in ("trusted", "unknown-key", "unsigned"):
            raise InstallError("The signature of this package was not checked.")
        _check_source(plan)
        plan.extra["proof"] = (
            f"app-installer-owned-{secrets.token_hex(16)}" if plan.extra["owned"] else None)
        # Saved with the record: after a crash, Clean up needs it to tell whose build it is.
        plan.extra["fresh"] = not plan.extra["_installed"]

        with ctx.records.begin(plan) as journal:
            result = self._install(plan, build, ctx, journal, progress)
        record = ctx.records.get(plan.app_id)
        if record is None:
            raise Unconfirmed(
                f"{plan.name} is installed, but the app's record of it cannot be read.")
        if not plan.extra["owned"]:
            _drop_unowned(record, ctx)
        # Only for the result page: the saved record does not get these.
        warnings = [*record.extra.get("warnings", []), *result.warnings]
        extra = {**record.extra, "warnings": warnings, "_message": result.message}
        return dataclasses.replace(record, extra=extra)

    def _install(self, plan: Plan, build: RpmBuild, ctx: Context, journal: Journal,
                 progress: Progress) -> _Result:
        copy = _staged_copy(plan, ctx, journal, progress)
        self._check_again(plan, build, copy, ctx, progress)
        before = self._database.snapshot()

        progress.privileged()
        # From here on only the rpm database says what happened.
        error: Exception | None = None
        try:
            self._backend.install(
                copy, reinstall=plan.mode == "repair",
                require_signature=plan.extra["signature"] == "trusted",
                proof=plan.extra["proof"], ctx=ctx, progress=progress,
                upgrade=plan.mode == "upgrade")
        except Exception as caught:
            error = caught
        try:
            installed = self._database.builds(build.name)
        except InstallError as unreadable:
            if _never_ran(error):
                raise error from unreadable
            raise Unconfirmed("\n".join([
                "The package manager has finished, but the app cannot check what is installed. "
                "Use Clean up on the start screen to check again.",
                str(unreadable), *([] if error is None else [str(error)])])) from error

        found = next((item for item in installed if item == build), None)
        if found is None:
            raise self._not_installed(plan, build, installed, error) from error
        try:
            ours = plan.extra["owned"] and self._added(found, plan.extra, ctx)
        except HistoryUnclear as unclear:
            if _never_ran(error):
                raise error from unclear
            raise Unconfirmed("\n".join([
                "The package is installed, but the app cannot confirm now that this app "
                "installed it. Use Clean up on the start screen to check again.",
                str(unclear), *([] if error is None else [str(error)])])) from unclear
        if plan.mode == "repair" and not ours:
            # The package was there before, so its presence says nothing.
            raise _failure(error, "The package was not reinstalled.", plan) from error
        return self._succeeded(plan, before, ours, error)

    def _check_again(self, plan: Plan, build: RpmBuild, copy: Path, ctx: Context,
                     progress: Progress) -> None:
        """Step 5: the package and its effect must still be what the user saw."""
        progress.step("Checking again what would change")
        info = self._read_header(copy)
        if (info.build != build
                or _build_rows(self._database.builds(build.name)) != plan.extra["_installed"]):
            raise InstallError(_CHANGED_SINCE)
        overwritten, _ = self._overwritten(info, progress)
        if overwritten:
            raise InstallError(f"{_CHANGED_SINCE}\n{_overwrite_notice(overwritten).message}")
        changes = self._backend.preview_install(
            copy, reinstall=plan.mode == "repair", ctx=ctx)
        if _change_rows(changes) != plan.extra["_changes"]:
            raise InstallError(_CHANGED_SINCE)
        if homes := self._changed_homes(info, ctx):    # last, as close to the install as it gets
            raise InstallError(f"{_CHANGED_SINCE}\n{_home_notice(homes).message}")

    def _not_installed(self, plan: Plan, build: RpmBuild, installed: list[RpmBuild],
                       error: Exception | None) -> Exception:
        if any(item.nevra == build.nevra for item in installed):
            text = "The installed package is not the file you checked."
            return error if isinstance(error, Cancelled) else InstallError(text)
        if error is None and installed and _build_rows(installed) != plan.extra["_installed"]:
            return InstallError(
                "Another version was installed in the meantime. Nothing was changed.")
        return _failure(
            error, "The package manager reported no error, but the package is not installed.",
            plan)

    def _succeeded(self, plan: Plan, before: frozenset[RpmBuild], ours: bool,
                   error: Exception | None) -> _Result:
        """The package is installed; nothing may raise any more."""
        result = _Result()
        if plan.extra["owned"] and not ours:
            result.message = ("This package was installed by another program, "
                              "so it is not in this app's list.")
        elif not ours and plan.extra["_beside"]:
            result.message = ("Installed in addition to the version that was already on your "
                              "system, so it is not in this app's list.")
        elif not ours:
            result.message = ("Updated. This package was already on your system, "
                              "so it is not in this app's list.")
        if plan.extra["_installed"] and plan.extra["name"] == OWN_PACKAGE:
            result.message = (f"{result.message}\nClose Landed and open it again "
                              "to use the new version.").lstrip()
        if not ours:
            plan.extra["owned"], plan.extra["proof"] = False, None
        if error is not None:
            _log.warning("installing %s: the command failed, but it is installed: %r",
                         plan.app_id, error)
            if ours or not isinstance(error, Cancelled):
                result.warnings.append(
                    f"The package is installed, but the package manager reported:\n{error}")
        try:
            if unexpected := _unexpected(plan, before, self._database.snapshot()):
                result.warnings.append(
                    "Other packages changed at the same time:\n" + "\n".join(unexpected))
        except Exception as failure:
            _log.warning("comparing the installed packages: %s", failure)
            result.warnings.append("The app could not check whether other packages changed.")
        return result

    # Uninstall

    def plan_removal(self, record: Record, ctx: Context,
                     progress: Progress) -> RpmRemoval | None:
        """What uninstall() would remove, None if nothing is installed; changes nothing."""
        with locked(ctx.paths):
            current = _current(record, ctx)
            found = self._removable(current, ctx, progress)
            if found is None:
                return None
            build, state = found
            self._check_remove(build, ctx, progress)
            details = self._database.details(build)
        present = [(path, _is_present(path)) for path in details.ghosts]
        notes = []
        vendor, recorded = _optional_line(details.vendor), current.extra.get("vendor")
        if state == "updated" and "vendor" in current.extra and vendor != recorded:
            notes.append(f"The vendor has changed since you installed it: from "
                         f"{_line(recorded or 'none')} to {vendor or 'none'}.")
        return RpmRemoval(
            build=build, updated=state == "updated",
            ghosts=tuple(path for path, there in present if there),
            unchecked=sum(there is None for _, there in present), notes=tuple(notes))

    def uninstall(self, record: Record, ctx: Context, progress: Progress, *,
                  confirmed: RpmBuild | None = None) -> None:
        """Remove the package: the confirmed build, or without one only the app's own."""
        with locked(ctx.paths):
            found = self._removable(_current(record, ctx), ctx, progress)
            if found is None:
                ctx.records.remove(record.id)
                return
            build, state = found
            if confirmed is None and state != "ours":
                raise RemovalRefused(_CHANGED_OUTSIDE)
            if confirmed is not None and _build_rows([build]) != _build_rows([confirmed]):
                raise InstallError(_LIST_CHANGED)
            self._check_remove(build, ctx, progress)
            progress.privileged()
            error: Exception | None = None
            try:
                self._backend.remove(build, ctx, progress)
            except Exception as caught:
                error = caught
            try:
                installed = self._database.builds(build.name)
            except InstallError as unreadable:
                if _never_ran(error):
                    raise error from unreadable
                raise Unconfirmed("\n".join([
                    "The package manager has finished, but the app cannot check whether "
                    f"{build.name} was removed. It stays in the list for now.",
                    str(unreadable), *([] if error is None else [str(error)])])) from error
            if build in installed:
                raise error or InstallError(
                    "The package manager reported no error, but the package is still installed.")
            if installed and error is not None:
                # Another program replaced the build while the prompt was open.
                if isinstance(error, Cancelled):
                    raise error
                raise RemovalRefused(_CHANGED_OUTSIDE) from error
            if error is not None:
                _log.warning("%s is removed, although the command failed: %r",
                             build.nevra, error)
            try:
                ctx.records.remove(record.id)
            except InstallError as failure:
                raise Unconfirmed(f"{build.name} was uninstalled, but it could not be taken "
                                  f"off the list: {failure}") from failure

    def _removable(self, current: Record, ctx: Context,
                   progress: Progress) -> tuple[RpmBuild, Followed] | None:
        """Steps 1 and 2 under the lock: the build to remove, None if none is installed."""
        progress.step("Checking whether it can be removed")
        if current.extra.get("owned") is not True:
            raise RemovalRefused("This app did not add this package, so it will not remove it.")
        recorded = _build_of(current.extra)
        check_names(recorded)
        installed = self._database.builds(recorded.name)
        return self._follow(current, installed, ctx) if installed else None

    def _check_remove(self, build: RpmBuild, ctx: Context, progress: Progress) -> None:
        """Step 3."""
        _check_cancelled(progress)
        self._backend.check_remove(build, ctx)
        _check_cancelled(progress)

    def forget(self, record: Record, ctx: Context) -> None:
        """Take a package off the list. Never removes a package.

        Refused while it can be uninstalled, or while that cannot be told.
        """
        with locked(ctx.paths):
            current = ctx.records.get(record.id)
            if current is None:
                return
            if (current.kind != "rpm" or current.state != "installed"
                    or not self._is_lost(current, ctx)):
                raise InstallError(_LIST_CHANGED)
            ctx.records.remove(current.id)

    def _is_lost(self, record: Record, ctx: Context) -> bool:
        """Whether the package is gone, or no longer the app's."""
        try:
            installed = self._database.builds(_name_in(record))
            if installed:
                self._follow(record, installed, ctx)
        except RemovalRefused:
            return True
        return not installed

    # For the installed list and Clean up

    def status(self, record: Record, ctx: Context) -> RpmStatus:
        """How the system compares with the record.

        Slow, so not for the UI thread, and not to be called while holding the lock, because
        it saves what it saw. InstallError if the database or the history cannot be read.
        """
        current = ctx.records.get(record.id)
        if current is not None and same_installation(current, record):
            record = current    # with what was seen since the list was read
        try:
            installed = self._database.builds(_name_in(record))
        except RemovalRefused as reason:
            return RpmStatus("changed", None, str(reason))
        if not installed:
            ctx.records.note(record, {"seen_gone": True})
            return RpmStatus("gone", None)
        version = ", ".join(map(_version, installed))
        try:
            _, state = self._follow(record, installed, ctx)
        except (RemovalRefused, HistoryUnclear) as reason:
            # A later update must not hide what is there now.
            ctx.records.note(record, {"seen_tids": [
                build.install_tid for build in installed if build.install_tid is not None]})
            if isinstance(reason, HistoryUnclear):
                raise
            return RpmStatus("changed", version, str(reason))
        return RpmStatus(state, version)

    def removal_command(self, record: Record, ctx: Context) -> str | None:
        """How to remove exactly this package elsewhere; None whenever that is not certain.

        Slow, so not for the UI thread.
        """
        try:
            [build] = self._database.builds(record.extra["name"])
            self._backend.check_remove(build, ctx)
            check_names(build)
        except Exception as error:
            _log.info("no command to remove %s: %r", record.id, error)
            return None
        return f"sudo dnf remove --no-autoremove {build.nevra}"

    def recover(self, record: Record, ctx: Context) -> Literal["drop", "finish", "restore"]:
        """What to do with an install that was interrupted (records.RpmRecovery)."""
        for recorded in record.paths:
            path = expand_path(recorded.path, ctx.paths.home)
            if path.name.startswith(".staging-") and mentioned_by_process(path):
                raise InstallError("The package manager is still working. "
                                   "Try again when it has finished.")
        if record.extra.get("owned") is not True:
            return "drop"
        build = _recorded_build(record)
        if build is None:
            return "restore"
        found = next((b for b in self._database.builds(build.name) if b == build), None)
        if found is not None and self._added(found, record.extra, ctx):
            return "finish"
        return "restore"


# The plan

def _new_plan(path: Path, progress: Progress) -> Plan:
    """Step 1: hash the file."""
    try:
        source = Path(path).resolve(strict=True)
        info = os.stat(source)    # before hashing, so that a later change is noticed
        digest = sha256_file(source, progress)
    except (OSError, RuntimeError, ValueError) as error:
        raise InstallError(f"{_line(path)} cannot be read: {error}") from error
    name = _line(source.name, 200)
    return Plan(
        kind="rpm", app_id=rpm_app_id(source.name, ""), name=name, original_name=name,
        version=None, source=source, source_sha256=digest, source_size=info.st_size,
        source_mtime_ns=info.st_mtime_ns, mode="install", existing_version=None, paths=[],
        launcher=None, icon_bytes=None, icon_ext=None, mime_types=[], register_mime=False,
        desktop_copy=False, program=None, candidates=[], warnings=[], blockers=[], extra={})


def _describe(plan: Plan, info: RpmInfo) -> None:
    """Step 2: the package's own details, made safe to store and show."""
    build = info.build
    plan.app_id = rpm_app_id(build.name, build.arch)
    plan.name = plan.original_name = _line(build.name, 200)
    plan.version = _line(_version(build), 200)
    plan.extra.update({
        # A valid name is not changed by _line, and an invalid one is blocked.
        "name": _line(build.name), "epoch": build.epoch, "version": _line(build.version),
        "release": _line(build.release), "arch": _line(build.arch),
        "header_sha256": None if build.header_sha256 is None else _line(build.header_sha256),
        "signature": None, "owned": False, "proof": None, "fresh": False,
        "vendor": _optional_line(info.vendor),
        "_vendor": _optional_line(info.vendor), "_summary": _optional_line(info.summary),
        "_license": _optional_line(info.license), "_size": info.size,
        "_file_count": info.file_count, "_has_scripts": info.has_scripts,
        "_changes": [], "_installed": [], "_beside": False, "_unfinished": False,
    })


def _add_warnings(plan: Plan, info: RpmInfo) -> None:
    """Step 7."""
    signature = plan.extra["signature"]
    if signature in ("unknown-key", "unsigned"):
        reason = ("This package is not signed" if signature == "unsigned"
                  else "This package is signed with a key that this computer does not know")
        vendor = plan.extra["_vendor"]
        claim = f"It says it is from: {vendor}" if vendor else "It names no vendor"
        scripts = ("It has install scripts, and these run as root"
                   if info.has_scripts else
                   "It has no install scripts. In a package that has them, they run as root")
        plan.warnings.insert(0, Notice(
            "untrusted-package",
            f"{reason}, so nobody can tell who made it. {claim}. {scripts}."))
    if plan.extra["_beside"] and not plan.extra["owned"]:
        plan.warnings.append(Notice(
            "preinstalled",
            "Another version of this package is already on your system. This one will be "
            "installed in addition to it, but the app will not list it or offer to "
            "uninstall it."))
    elif not plan.extra["owned"]:
        plan.warnings.append(Notice(
            "preinstalled",
            "This package is already on your system. The app will update it, "
            "but will not list it or offer to uninstall it."))


def _line(text: object, limit: int = _MAX_TEXT) -> str:
    """One line of text from a package, without characters that could mislead."""
    line = "".join(
        "\ufffd" if c in _BIDI or unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") else c
        for c in str(text)[:limit + 1])
    return line if len(line) <= limit else line[:limit] + "…"


def _optional_line(text: str | None) -> str | None:
    return _line(text) if text else None


def _evr(build: RpmBuild) -> str:
    return f"{build.epoch}:{build.version}-{build.release}"


def _short_evr(evr: str) -> str:
    return evr.removeprefix("0:")


def _version(build: RpmBuild) -> str:
    return _short_evr(_evr(build))


def _label(change: RpmChange) -> str:
    return f"{change.name}.{change.arch}"


def _removed(changes: Iterable[RpmChange]) -> list[str]:
    """Packages that would go, or be replaced by something that is not an update."""
    gone = set()
    for change in changes:
        if change.action.startswith("remove"):
            gone.add(_label(change))
        for name, _, arch in change.replaces:
            if name != change.name or (
                    arch != change.arch and "noarch" not in (arch, change.arch)):
                gone.add(f"{name}.{arch}")
    return sorted(gone)


def _is_folder(path: str) -> bool:
    """Whether rpm would keep what is there as the folder.

    It keeps a folder, and a link to one if root or the owner of the folder made it.
    """
    try:
        found, target = os.lstat(path), os.stat(path)
        return stat.S_ISDIR(target.st_mode) and (
            not stat.S_ISLNK(found.st_mode) or found.st_uid in (0, target.st_uid))
    except FileNotFoundError:    # a link to nothing
        return False


def _would_change(item: RpmFile) -> bool:
    """Whether rpm would give an existing folder another owner or other access rights."""
    if not item.is_dir or item.is_ghost:
        return False
    try:
        if not os.path.isabs(item.path) or not _is_folder(item.path):
            return False
        found = os.stat(item.path)    # rpm follows a link that it keeps
    except (OSError, ValueError):     # missing, or already reported as not checked
        return False
    return (stat.S_IMODE(found.st_mode), _name_of(pwd.getpwuid, found.st_uid),
            _name_of(grp.getgrgid, found.st_gid)) != (item.mode, item.user, item.group)


def _name_of(lookup: Callable[[int], Any], number: int) -> str | None:
    try:
        return lookup(number)[0]
    except KeyError:
        return None


def _both_ways(path: str | Path) -> set[Path]:
    """The path as it is written and where it leads to."""
    text = "/" + os.path.normpath(path).lstrip("/")
    return {Path(text), Path(os.path.realpath(text))}


def _home_folders(ctx: Context) -> set[Path]:
    """The home folders of the user, of root and of the other normal accounts."""
    homes = [ctx.paths.home, "/root", *(
        account.pw_dir for account in pwd.getpwall()
        if account.pw_uid >= 1000 and os.path.isabs(account.pw_dir))]
    # An account without a home, such as nobody, has "/".
    return {place for home in homes for place in _both_ways(home)} - {Path("/")}


def _is_present(path: str) -> bool | None:
    """Whether something other than a folder is there; None if that cannot be checked.

    rpm deletes a %ghost folder only when it is empty.
    """
    try:
        return None if not os.path.isabs(path) else not stat.S_ISDIR(os.lstat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return None


def _path_list(paths: list[str]) -> str:
    shown = ", ".join(_line(path) for path in paths[:_MAX_PATHS])
    more = len(paths) - _MAX_PATHS
    return f"{shown} and {more} more" if more > 0 else shown


def _overwrite_notice(paths: list[str]) -> Notice:
    return Notice("would-overwrite",
                  "This package would overwrite files that no package owns. "
                  f"Move them away first: {_path_list(paths)}")


def _home_notice(paths: list[str]) -> Notice:
    return Notice("home-folder",
                  "This package would change the owner or the access rights of a home folder or "
                  "of folders that belong to one. You could lose access to your own files, so "
                  f"the app does not install it: {_path_list(paths)}")


# Plain lists, in a fixed order, so that they survive JSON and can be compared.

def _change_rows(changes: Iterable[RpmChange]) -> list[list[Any]]:
    return sorted([c.action, c.name, c.evr, c.arch, c.repo, sorted(map(list, c.replaces))]
                  for c in changes)


def _build_rows(builds: Iterable[RpmBuild]) -> list[list[Any]]:
    """With the time of the install: the same build installed again is a change."""
    return sorted(([b.name, b.epoch, b.version, b.release, b.arch, b.header_sha256,
                    b.install_tid] for b in builds), key=json.dumps)


# Records

def _build_of(extra: dict[str, Any]) -> RpmBuild:
    """The package that a plan or record names. The values are not checked."""
    return RpmBuild(*(extra.get(key) for key in (
        "name", "epoch", "version", "release", "arch", "header_sha256")))


def _recorded_build(record: Record) -> RpmBuild | None:
    """The build of an RPM record that says it is the app's own; None if it is unusable."""
    if record.kind != "rpm" or record.extra.get("owned") is not True:
        return None
    build = _build_of(record.extra)
    try:
        check_names(build)
    except InstallError:
        return None
    return build if isinstance(build.header_sha256, str) and build.header_sha256 else None


def _name_in(record: Record) -> str:
    name = record.extra.get("name")
    if not isinstance(name, str) or not name:
        raise RemovalRefused("The app's record of this package cannot be used.")
    return name


def _current(record: Record, ctx: Context) -> Record:
    """The saved record, if it is still about the installation that the user sees."""
    current = ctx.records.get(record.id)
    if (current is None or current.kind != "rpm" or current.state != "installed"
            or _identity(current) != _identity(record)):
        raise InstallError(_LIST_CHANGED)
    return current


def _identity(record: Record) -> tuple[Any, ...]:
    """What tells one installation from another."""
    return (record.installed_at, record.version, record.source, _build_of(record.extra),
            record.extra.get("proof"))


def _drop_unowned(record: Record, ctx: Context) -> None:
    """Step 11. The package is installed, so a failure is only logged: such a record
    is never listed."""
    try:
        with locked(ctx.paths):
            current = ctx.records.get(record.id)
            if current is not None and _identity(current) == _identity(record):
                ctx.records.remove(record.id)
    except InstallError as error:
        _log.warning("could not drop the record %s: %s", record.id, error)


# Installing

def _check_cancelled(progress: Progress) -> None:
    if progress.cancelled():
        raise Cancelled()


def _check_source(plan: Plan) -> None:
    try:
        info = os.stat(plan.source)
    except OSError as error:
        raise InstallError(f"{_line(plan.source)} can no longer be read: {error}") from error
    if (not stat.S_ISREG(info.st_mode) or info.st_size != plan.source_size
            or info.st_mtime_ns != plan.source_mtime_ns):
        raise InstallError(f"{_line(plan.source)} changed since it was checked. Open it again.")


def _staged_copy(plan: Plan, ctx: Context, journal: Journal, progress: Progress) -> Path:
    """A private, verified copy. dnf5 only takes a path for a file if it ends in .rpm."""
    try:
        staging = ctx.paths.new_staging()
        try:
            journal.created(staging, "dir")
        except BaseException:
            staging.rmdir()
            raise
        copy = staging / "package.rpm"
        target = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(target, "wb") as writer:
            # O_NONBLOCK: if the source became a FIFO, opening it must not hang.
            source = os.open(plan.source, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(source, "rb") as reader:
                _copy(reader, writer, plan.source_size, progress)
        if sha256_file(copy, progress) != plan.source_sha256:
            raise InstallError("The copy does not match the file that was checked. Open it again.")
    except OSError as error:
        raise InstallError(f"Could not copy the package: {error}") from error
    return copy


def _copy(reader: Any, writer: Any, size: int, progress: Progress) -> None:
    copied = 0
    while chunk := reader.read(_COPY_CHUNK):
        _check_cancelled(progress)
        copied += len(chunk)
        if copied > size:    # never fill the disk from a growing file
            raise InstallError("The file changed while it was being copied.")
        writer.write(chunk)
        progress.step("Copying the package", copied / size)


def _never_ran(error: Exception | None) -> bool:
    """Whether pkexec did not get as far as starting the command."""
    return (isinstance(error, (Cancelled, PreviewFailed, RemovalRefused))
            or isinstance(error, CommandFailed) and error.code == 127)


def _failure(error: Exception | None, silent: str, plan: Plan) -> Exception:
    """The error to report when the package was not installed."""
    if error is None:
        return InstallError(silent)
    downloads = any(repo != DROPPED for _, _, _, _, repo, _ in plan.extra["_changes"])
    if (isinstance(error, CommandFailed) and error.code not in (None, 126, 127)
            and downloads):
        return InstallError(f"{error}\n{_MAKECACHE}")
    return error


def _unexpected(plan: Plan, before: frozenset[RpmBuild],
                after: frozenset[RpmBuild]) -> list[str]:
    """What changed although the preview did not list it."""
    added = {(name, evr, arch) for _, name, evr, arch, _, _ in plan.extra["_changes"]}
    replaced = {tuple(old) for row in plan.extra["_changes"] for old in row[5]}
    found = [f"{b.nevra} was added" for b in after - before
             if (b.name, _evr(b), b.arch) not in added]
    found += [f"{b.nevra} was removed" for b in before - after
              if (b.name, _evr(b), b.arch) not in replaced]
    return [_line(text) for text in sorted(found)]


# Recovery

def mentioned_by_process(path: Path, proc_root: Path = Path("/proc")) -> bool:
    """Whether a running command has this path in its arguments."""
    needle = os.fsencode(path)
    try:
        entries = [entry for entry in os.listdir(proc_root) if entry.isdigit()]
    except OSError as error:
        raise InstallError(f"The running programs cannot be listed: {error}") from error
    for entry in entries:
        try:
            if needle in (proc_root / entry / "cmdline").read_bytes():
                return True
        except OSError:    # gone meanwhile
            continue
    return False
