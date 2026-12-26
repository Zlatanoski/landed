"""One JSON file per installed app, which doubles as the rollback journal.

While an install runs, <id>.json has state "installing" and a sibling
<id>.journal keeps what the record format has no room for: the renamed-aside
pairs, the previous record, and which paths existed at the start.

An install counts as complete, although still "installing", once an aside is
gone and no rollback was marked, and either the new item at its original path was
journalled, or nothing is there and the app's program exists: handlers trash
asides only after everything else succeeded. The new files are then kept and the
record is finished as "installed", never rolled back. Staging folders and .part
files are never a program, and never part of an installed record.

A rollback is marked before anything is restored, in the journal or, if that
cannot be written (a full disk), by renaming it to <id>.journal-rollback.

Clean up may run days later, when the user has long used the app. It therefore moves
the program to the trash, or if that fails renames it, and never deletes it.

A record or journal that cannot be read is never overwritten or removed, only renamed
to <name>.unreadable-<random> by set_aside(), when the user asks for that.

An RPM is different: its files belong to the package manager, and only the rpm
database knows whether it was installed. RpmRecovery answers that for Clean up. In
begin(), a block that ends normally has installed the package, and one that raises
has not, unless it raises Unconfirmed: the record then stays "installing".

A lock on the records folder is held while an install, a clean-up or an
uninstall runs, so that a second window neither starts another one nor mistakes
a running install for an interrupted one. The system drops the lock if the
process dies.
"""

from __future__ import annotations

import builtins
import fcntl
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from app_installer.config import Config
from app_installer.handlers.base import Context, InstallError
from app_installer.model import (
    SCHEMA, CleanupEffect, Plan, Record, RecordedPath, expand_path, merge_extra, record_from_dict,
    record_to_dict, record_to_json, same_installation, shorten_path,
)
from app_installer.paths import Paths
from app_installer.safety import (
    delete_tree, read_marker, trash_aside, trash_program, unused_name,
)
from app_installer.system import Runner

_ID = re.compile(r"[a-z0-9-]+")
_OVERRIDES = ("name", "icon", "extra_args")
_LOCK_WAIT = 1.0    # interrupted() in another window holds the lock for a moment
_BUSY = ("Another Landed window is installing or removing something. "
         "Try again when it has finished.")
_log = logging.getLogger(__name__)

# What Clean up does with an interrupted RPM install: drop the record, finish it as
# installed, or restore the previous one. InstallError if that cannot be decided now.
RpmRecovery = Callable[[Record, Context], Literal["drop", "finish", "restore"]]


class Unconfirmed(InstallError):
    """Something was changed, or may have been, and the record could not follow. It is kept."""


class UnusableJournal(InstallError):
    """What an interrupted install did cannot be told, so nothing is undone."""


def unreadable_text(app_id: str) -> str:
    return (f"The install record of {app_id} cannot be read, so nothing was changed. "
            "Remove it from the list on the start screen first. The app's files stay.")


@contextmanager
def locked(paths: Paths, kind: int = fcntl.LOCK_EX,
           wait: float | None = None) -> Iterator[None]:
    """Lock the records folder; InstallError if another holder keeps it.

    Not reentrant: nothing called under the lock may take it again.
    """
    try:
        paths.records.mkdir(parents=True, exist_ok=True)
        handle = os.open(paths.records, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise InstallError(f"Could not open {paths.records}: {error}") from error
    try:
        deadline = time.monotonic() + (_LOCK_WAIT if wait is None else wait)
        while True:
            try:
                fcntl.flock(handle, kind | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise InstallError(_BUSY) from None
                time.sleep(0.02)
            except OSError as error:  # a file system without locks
                _log.warning("cannot lock %s: %s", paths.records, error)
                break
        yield
    finally:
        os.close(handle)  # also releases the lock


@dataclass
class _Side:
    """The contents of <id>.journal. All paths are in the "~/" form."""

    previous: Record | None = None
    kept: list[str] = field(default_factory=list)       # previous paths present at begin
    # What of _places() and .kept- items was there at begin. None: an older journal.
    existed: list[str] | None = None
    aside: list[tuple[str, str]] = field(default_factory=list)   # (original, aside)
    rolling_back: bool = False


class _FileJournal:
    def __init__(self, store: FileRecordStore, record: Record, side: _Side,
                 plan: Plan) -> None:
        self.store = store
        self.record = record
        self.side = side
        self.plan = plan

    def created(self, path: Path, type: Literal["file", "dir"], *, marker: bool = False) -> None:
        text = self.store._short(path)
        entry = RecordedPath(text, type, None, marker)
        for index, old in enumerate(self.record.paths):
            if old.path == text:
                self.record.paths[index] = entry
                break
        else:
            self.record.paths.append(entry)
        self.save()

    def moved_aside(self, original: Path, aside: Path) -> None:
        self.side.aside.append((self.store._short(original), self.store._short(aside)))
        self.store._write_side(self.record.id, self.side)

    def replaced(self, original_path: Path) -> None:
        self.record.replaced.append(self.store._short(original_path))
        self.save()

    def refresh(self) -> None:
        """Take over what the handler may have changed in plan.extra."""
        overrides = self.plan.extra.get("_user_overrides") or {}
        self.record.user_overrides = {key: overrides.get(key) for key in _OVERRIDES}
        public = {k: v for k, v in self.plan.extra.items() if not k.startswith("_")}
        self.record.extra = json.loads(json.dumps(public))

    def save(self) -> None:
        self.refresh()
        self.store._write_record(self.record)


class FileRecordStore:
    def __init__(self, paths: Paths, runner: Runner | None = None,
                 rpm_recovery: RpmRecovery | None = None) -> None:
        self.paths = paths
        self.runner = runner    # for the trash, when Clean up finishes an install
        self.rpm_recovery = rpm_recovery

    # Reading

    def list(self) -> builtins.list[Record]:
        try:
            files = sorted(self.paths.records.glob("*.json"))
        except OSError:
            return []
        found = (self.get(file.stem) for file in files)
        return [record for record in found if record is not None and _is_listed(record)]

    def get(self, app_id: str) -> Record | None:
        if not _ID.fullmatch(app_id):
            return None
        try:
            data = _read_json(self._record_file(app_id))
            record = _checked_record(data)
        except (OSError, ValueError, RecursionError):
            return None
        return record if record.id == app_id else None

    def unreadable(self) -> builtins.list[str]:
        """The ids whose record file is there but cannot be used."""
        try:
            ids = sorted(file.stem for file in self.paths.records.glob("*.json"))
        except OSError:
            return []
        return [app_id for app_id in ids if _ID.fullmatch(app_id) and self._is_unreadable(app_id)]

    def _is_unreadable(self, app_id: str) -> bool:
        return self.get(app_id) is None and os.path.lexists(self._record_file(app_id))

    def interrupted(self) -> builtins.list[Record]:
        found = [record for record in self.list() if record.state == "installing"]
        if not found:
            return []
        try:
            # Read again under the lock: the install may have finished meanwhile.
            with locked(self.paths, fcntl.LOCK_SH, wait=0):
                return [record for record in self.list() if record.state == "installing"]
        except InstallError:
            return []  # not interrupted, but running now

    # Changing

    def remove(self, app_id: str) -> None:
        if not _ID.fullmatch(app_id):
            raise ValueError(f"not an app id: {app_id!r}")
        try:
            self._record_file(app_id).unlink(missing_ok=True)
            self._remove_side(app_id)
            if self.paths.records.is_dir():
                _fsync_dir(self.paths.records)
        except OSError as error:
            raise InstallError(f"Could not remove the install record: {error}") from error

    def set_aside(self, app_id: str) -> Path:
        """Rename a record that cannot be used, and its journal. Returns the new name."""
        if not _ID.fullmatch(app_id):
            raise ValueError(f"not an app id: {app_id!r}")
        with locked(self.paths):
            record = self.get(app_id)
            usable = (not self._is_unreadable(app_id) if record is None
                      else record.state != "installing"
                      or self._read_side(app_id) is not None)
            if usable:
                raise InstallError("What is installed changed. Look at the list again.")
            try:
                # The record last: until then this can be repeated.
                for file in (self._side_file(app_id), self._rollback_file(app_id)):
                    if os.path.lexists(file):
                        os.rename(file, unused_name(file, "unreadable"))
                file = self._record_file(app_id)
                kept = unused_name(file, "unreadable")
                os.rename(file, kept)
                _fsync_dir(self.paths.records)
            except OSError as error:
                raise InstallError(f"Could not rename the install record: {error}") from error
            return kept

    def left_items(self, app_id: str) -> builtins.list[Path]:
        """What an interrupted install left under other names. For set_aside(): it forgets them."""
        record, side = self.get(app_id), self._read_side(app_id)
        found = {*self._beside(app_id, "old", record), *self._beside(app_id, "kept", record)}
        if side is not None:
            found.update(path for _, aside in side.aside
                         if self._may_touch(path := self._full(aside)) and os.path.lexists(path))
        created = set() if record is None else {self._full(p.path) for p in record.paths}
        others = {self._full(p.path) for r in self.list() if r.id != app_id for p in r.paths}
        for path in self.paths.opt.glob(".staging-*"):
            marker = read_marker(path)
            # Without a readable record nothing names the folder, so an unclaimed one counts too.
            if (path in created or marker == app_id
                    or record is None and marker is None and path not in others):
                found.add(path)
        return sorted(found)

    def note(self, record: Record, seen: Mapping[str, Any]) -> None:
        """Merge what was seen into the record's extra. Best effort: never raises InstallError.

        Not to be called while holding the lock.
        """
        try:
            with locked(self.paths, wait=0):
                current = self.get(record.id)
                if (current is None or current.state != "installed"
                        or not same_installation(current, record)):
                    return
                extra = merge_extra(current.extra, seen)
                if extra != current.extra:
                    self._write_record(replace(current, extra=extra))
        except InstallError as error:
            _log.info("could not note anything about %s: %s", record.id, error)

    @contextmanager
    def begin(self, plan: Plan) -> Iterator[_FileJournal]:
        with locked(self.paths), self._begin(plan) as journal:
            yield journal

    @contextmanager
    def _begin(self, plan: Plan) -> Iterator[_FileJournal]:
        if not _ID.fullmatch(plan.app_id):
            raise InstallError(f"Not a valid app id: {plan.app_id!r}")
        previous = self.get(plan.app_id)
        if previous is None and self._is_unreadable(plan.app_id):
            raise InstallError(unreadable_text(plan.app_id))
        if previous is not None and previous.state == "installing":
            # Starting over would lose the only trace of the interrupted install.
            raise InstallError(
                f"An earlier install of {previous.name} was interrupted. Clean it up first."
            )
        there = [*self._places(plan.app_id), *self._beside(plan.app_id, "kept", previous)]
        side = _Side(previous=previous,
                     existed=[self._short(path) for path in there if os.path.lexists(path)])
        if previous is not None:
            side.kept = [p.path for p in previous.paths if os.path.lexists(self._full(p.path))]
        record = Record(
            schema=SCHEMA, id=plan.app_id, name=plan.name, kind=plan.kind,
            version=plan.version, state="installing",
            installed_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            source={"filename": plan.source.name, "sha256": plan.source_sha256,
                    "size": plan.source_size},
            paths=[], replaced=[], user_overrides={},
            mime_types=builtins.list(plan.mime_types) if plan.register_mime else [],
            extra={},
        )
        journal = _FileJournal(self, record, side, plan)
        try:
            # A mark left by an earlier install must not count for this one.
            self._rollback_file(record.id).unlink(missing_ok=True)
        except OSError as error:
            raise InstallError(f"Could not save the install record: {error}") from error
        # The side file goes first: an "installing" record must never lack it.
        self._write_side(record.id, side)
        body_done = False
        try:
            journal.save()
            yield journal
            body_done = True
            journal.refresh()
            self._finish(record, side)
        except Unconfirmed:
            raise  # Clean up decides later
        except BaseException as error:
            complete = False
            try:
                complete = (body_done if record.kind == "rpm"
                            else self._is_complete(record, side))
                if complete:
                    journal.refresh()
                    self._finish(record, side)
                else:
                    for problem in self._roll_back(record, side):
                        _log.warning("rollback of %s: %s", record.id, problem)
            except Exception as failure:
                _log.exception("rollback of %s failed", record.id)
                if complete and body_done and isinstance(error, Exception):
                    raise Unconfirmed(
                        f"{record.name} was installed, but its record could not be completed. "
                        f"Use Clean up to finish it. {failure}") from error
            else:
                # Only the first attempt to save the record failed.
                if complete and body_done and isinstance(error, Exception):
                    return
            raise

    def cleanup_effect(self, record: Record) -> CleanupEffect | None:
        """What cleanup would do now with an AppImage or archive. Changes nothing."""
        with locked(self.paths, fcntl.LOCK_SH, wait=0):
            current = self.get(record.id)
            if current is None or current.state != "installing":
                return None
            side = self._usable_side(current)
            if self._is_complete(current, side):
                asides = [self._full(aside) for _, aside in side.aside]
                return CleanupEffect(True, False, [p for p in asides if os.path.lexists(p)])
            # With its aside gone, the item at an original path is the restored old one.
            replaced = {original: os.path.lexists(self._full(aside))
                        for original, aside in side.aside}
            programs = [self._full(p.path) for p in current.paths
                        if replaced.get(p.path, p.path not in side.kept)]
            return CleanupEffect(False, side.previous is not None, [
                path for path in programs
                if self._is_program(path, current.id) and os.path.lexists(path)])

    def cleanup(self, record: Record) -> builtins.list[str]:
        """Roll back an interrupted install, or finish it if it was already complete.

        Returns what the user should know about items that were left somewhere.
        """
        with locked(self.paths):
            return self._cleanup(record)

    def _cleanup(self, record: Record) -> builtins.list[str]:
        current = self.get(record.id)
        if current is None or current.state != "installing":
            return []
        if current.kind == "rpm":
            return self._cleanup_rpm(current)
        side = self._usable_side(current)
        if self._is_complete(current, side):
            self._trash_leftovers(current, side)
            self._finish(current, side)
            return []
        return self._undo(current, side)

    def _usable_side(self, record: Record) -> _Side:
        """The journal of an "installing" record, which never lacks one."""
        side = self._read_side(record.id)
        if side is None:
            text = (f"The notes about the interrupted install of {record.name} are missing or "
                    "damaged, so nothing was changed.")
            if old := self._beside(record.id, "old", record):
                text += "\nThese may belong to the earlier version:\n" + "\n".join(map(str, old))
            raise UnusableJournal(text)
        return side

    def _undo(self, record: Record, side: _Side) -> builtins.list[str]:
        notes: builtins.list[str] = []
        problems = self._roll_back(record, side, notes)
        if problems:
            raise InstallError("Could not clean up everything: " + "; ".join(problems + notes))
        return notes

    def _cleanup_rpm(self, record: Record) -> builtins.list[str]:
        if self.rpm_recovery is None or self.runner is None:
            raise InstallError("What was installed cannot be checked.")
        action = self.rpm_recovery(record, Context(self.paths, Config(), self.runner, self))
        side = self._read_side(record.id)
        if action == "finish":    # the rpm database is enough for this
            self._finish(record, side or _Side())
            return []
        if side is None:    # an earlier version may be installed, and its record was in there
            side = self._usable_side(record)
        if action == "drop":
            side.previous = None
        return self._undo(record, side)    # also deletes the staging folder

    # Finishing and rolling back

    def _trash_leftovers(self, record: Record, side: _Side) -> None:
        """Trash what a complete install had set aside and not yet trashed."""
        owned = set() if side.previous is None else {p.path for p in side.previous.paths}
        created = {p.path for p in record.paths}
        warnings: builtins.list[str] = []
        for original_text, aside_text in side.aside:
            original, aside = self._full(original_text), self._full(aside_text)
            if os.path.lexists(aside):
                try:
                    if self.runner is None:
                        raise InstallError("the trash is not available")
                    trash_aside(aside, Context(self.paths, Config(), self.runner, self))
                except Exception as error:
                    warnings.append("Could not move the old item to the trash; "
                                    f"it is still at {aside} ({error}).")
                    _log.warning("%s: %s", record.id, warnings[-1])
                    continue
            elif original_text not in created and os.path.lexists(original):
                continue  # never renamed
            if original_text not in owned and original_text not in record.replaced:
                record.replaced.append(original_text)
        _add_warnings(record, warnings)

    def _is_complete(self, record: Record, side: _Side) -> bool:
        if side.rolling_back:  # a restored aside is gone too
            return False
        created = {p.path for p in record.paths}
        has_program = self._has_program(record, side)
        return any(
            not os.path.lexists(self._full(aside))
            and (original in created
                 or (has_program and not os.path.lexists(self._full(original))))
            for original, aside in side.aside
        )

    def _has_program(self, record: Record, side: _Side) -> bool:
        """Whether a program exists, newly placed or kept by a repair."""
        # A program of the other kind is one that this install was to replace.
        same_kind = side.previous is not None and side.previous.kind == record.kind
        previous = side.previous.paths if same_kind else []
        for entry in [*record.paths, *previous]:
            path = self._full(entry.path)
            if self._is_program(path, record.id) and os.path.lexists(path):
                return True
        return False

    def _is_program(self, path: Path, app_id: str) -> bool:
        return (path.parent in (self.paths.applications, self.paths.opt)
                and not self._is_temporary(path, app_id))

    def _is_temporary(self, path: Path, app_id: str) -> bool:
        """A staging folder or a half-copied AppImage."""
        if path.parent == self.paths.opt:
            return path.name.startswith(".staging-")
        return path == self.paths.applications / f".{app_id}.AppImage.part"

    def _discard(self, entry: RecordedPath, record: Record) -> None:
        """Remove a temporary item that is left over; warn if it stays."""
        path = self._full(entry.path)
        try:
            self._delete(path, entry.type)
        except Exception as error:
            _log.warning("could not remove %s: %s", path, error)
        if os.path.lexists(path):
            _add_warnings(record, [f"A temporary item could not be removed: {path}"])

    def _finish(self, record: Record, side: _Side) -> None:
        final: builtins.list[RecordedPath] = []
        for entry in record.paths:
            path = self._full(entry.path)
            if self._is_temporary(path, record.id):
                self._discard(entry, record)
                continue
            if not os.path.lexists(path):
                continue  # renamed or removed during the install
            if entry.type == "file":
                try:
                    entry = replace(entry, sha256=_hash(path))
                except OSError as error:
                    raise InstallError(f"Could not read {path}: {error}") from error
            final.append(entry)
        # What the previous version owned and this install left in place (the
        # program on repair, say) still belongs to the app.
        if side.previous is not None:
            journalled = {entry.path for entry in final}
            for old in side.previous.paths:
                path = self._full(old.path)
                if self._is_temporary(path, record.id):
                    self._discard(old, record)
                elif old.path not in journalled and os.path.lexists(path):
                    final.append(old)
        # A copy: if the write fails, the rollback still needs the journal as it was.
        self._write_record(replace(record, paths=final, state="installed"))
        try:
            self._remove_side(record.id)
        except OSError:
            _log.warning("could not remove the journal of %s", record.id)  # ignored once installed

    def _roll_back(self, record: Record, side: _Side,
                   notes: builtins.list[str] | None = None) -> builtins.list[str]:
        """Undo an install. Safe to repeat. Returns what could not be undone.

        Clean up passes notes, for what the user should know. The program is then not
        deleted: files may have been saved in it since.
        """
        problems: builtins.list[str] = []
        if not self._mark_rolling_back(record.id, side):
            # Unmarked, a restored item would later look like one that was trashed.
            return ["the rollback could not be recorded, so nothing was changed"]

        # What is at or below a renamed-aside path is dealt with further down, and
        # what is in "kept" was there before this install.
        originals = [self._full(original) for original, _ in side.aside]
        created = {p.path for p in record.paths}
        for entry in reversed(record.paths):
            path = self._full(entry.path)
            if entry.path in side.kept or any(path.is_relative_to(o) for o in originals):
                continue
            try:
                if notes is not None and self._is_program(path, record.id):
                    if self._may_delete(path, entry.type):
                        self._put_away(path, notes)
                else:
                    self._delete(path, entry.type)
            except Exception as error:
                problems.append(f"{entry.path}: {error}")

        for original_text, aside_text in reversed(side.aside):
            original, aside = self._full(original_text), self._full(aside_text)
            try:
                if not (self._may_touch(original) and self._may_touch(aside)):
                    _log.warning("not restoring outside the allowed folders: %s", original_text)
                    continue
                if not os.path.lexists(aside):
                    continue  # never renamed, or already put back
                if os.path.lexists(original) and original_text not in created:
                    # Not known to be ours: the user or another program may have put it there.
                    kept = unused_name(original, "kept")
                    os.rename(original, kept)
                    _log.warning("%s was not created by this install; it is now %s",
                                 original, kept)
                    if notes is not None:
                        notes.append(f"{original} is in no install record, so it was kept. "
                                     f"It is now at {kept}.")
                elif (notes is not None and os.path.lexists(original)
                        and self._is_program(original, record.id)):
                    self._put_away(original, notes)
                elif original.is_dir() and not original.is_symlink():
                    delete_tree(original)
                else:
                    original.unlink(missing_ok=True)
                os.rename(aside, original)
            except Exception as error:
                problems.append(f"{original_text}: {error}")

        if notes is not None and record.kind != "rpm":
            self._note_leftovers(record, side, notes)
        if not problems:
            try:
                if side.previous is None:
                    self.remove(record.id)
                else:
                    self._write_record(side.previous)
                    self._remove_side(record.id)
            except Exception as error:
                problems.append(f"record {record.id}: {error}")
        return problems

    def _put_away(self, path: Path, notes: builtins.list[str]) -> None:
        """Move a program to the trash; if that fails, rename it. Never deletes."""
        try:
            if self.runner is None:
                raise InstallError("the trash is not available")
            trash_program(path, Context(self.paths, Config(), self.runner, self))
        except Exception as error:
            if not os.path.lexists(path):
                return
            kept = unused_name(path, "kept")
            os.rename(path, kept)
            notes.append(f"Could not move {path} to the trash; it is now at {kept} ({error}).")
            _log.warning("%s", notes[-1])

    def _places(self, app_id: str) -> builtins.list[Path]:
        """Where the program, icon and launchers of an app with this id go."""
        launcher = f"{app_id}.desktop"
        places = [self.paths.opt / app_id, self.paths.applications / f"{app_id}.AppImage",
                  self.paths.icons / f"{app_id}.png", self.paths.icons / f"{app_id}.svg",
                  self.paths.launchers / launcher]
        if self.paths.desktop is not None:
            places.append(self.paths.desktop / launcher)
        return places

    def _beside(self, app_id: str, tag: str, record: Record | None) -> builtins.list[Path]:
        """Items named <name>.<tag>-<random> that belong to the app's own names."""
        names = {path.name for path in self._places(app_id)}
        if record is not None:
            names.update(self._full(p.path).name for p in record.paths)
        pattern = re.compile(
            f"(?:{'|'.join(map(re.escape, sorted(names)))})\\.{tag}-[0-9a-f]{{8}}")
        found: builtins.list[Path] = []
        for root in self.paths.allowed_roots():
            try:
                found += [root / name for name in os.listdir(root) if pattern.fullmatch(name)]
            except OSError:
                continue
        return sorted(found)

    def _note_leftovers(self, record: Record, side: _Side, notes: builtins.list[str]) -> None:
        """Name what a crash left before it was journalled. It is not removed.

        Never what was there before the install, such as the user's only copy of the file.
        """
        if side.existed is None:    # not known, so everything may have been there
            return
        known = {*side.existed, *(original for original, _ in side.aside)}
        if side.previous is not None:
            known.update(p.path for p in side.previous.paths)
        for path in self._places(record.id):
            if self._short(path) not in known and self._looks_left(path, record):
                notes.append(f"{path} is in no install record, so it was not removed. The "
                             "interrupted install may have made it. Look at it first.")
        said = "\n".join(notes)
        notes += [f"An earlier copy is still at {path}."
                  for path in self._beside(record.id, "kept", record)
                  if self._short(path) not in known and str(path) not in said]

    def _looks_left(self, path: Path, record: Record) -> bool:
        """Whether the install made this: by its marker or hash, or because it is empty."""
        try:
            info = os.lstat(path)
            if path.parent == self.paths.opt:
                return stat.S_ISDIR(info.st_mode) and read_marker(path) == record.id
            if not stat.S_ISREG(info.st_mode):
                return False
            if path.parent == self.paths.applications:
                return (info.st_size == record.source.get("size")
                        and _hash(path) == record.source.get("sha256"))
            return info.st_size == 0
        except OSError:
            return False

    def _mark_rolling_back(self, app_id: str, side: _Side) -> bool:
        """Record that a rollback started; False if that is impossible."""
        side.rolling_back = True
        try:
            self._write_side(app_id, side)
            return True
        except Exception as error:
            _log.warning("could not update the journal of %s: %s", app_id, error)
        marked = self._rollback_file(app_id)
        try:
            os.replace(self._side_file(app_id), marked)    # needs no free space
        except OSError as error:
            if os.path.lexists(marked):
                return True    # marked by an earlier attempt
            _log.warning("could not mark the rollback of %s: %s", app_id, error)
            return False
        try:
            _fsync_dir(self.paths.records)
        except OSError as error:
            _log.warning("could not sync %s: %s", self.paths.records, error)
        return True

    def _delete(self, path: Path, type: str) -> None:
        """Remove something this install created. Anything doubtful is left alone."""
        if not self._may_delete(path, type):
            return
        if type == "dir":
            delete_tree(path)  # does not follow symlinks inside
        else:
            path.unlink()

    def _may_delete(self, path: Path, type: str) -> bool:
        """Whether path is there, in an allowed folder, and what was created."""
        if not self._may_touch(path):
            _log.warning("not deleting outside the allowed folders: %s", path)
            return False
        try:
            mode = os.lstat(path).st_mode
        except FileNotFoundError:
            return False
        if stat.S_ISDIR(mode) if type == "dir" else type == "file" and stat.S_ISREG(mode):
            return True
        _log.warning("not deleting %s: it is not the %s that was created", path, type)
        return False

    def _may_touch(self, path: Path) -> bool:
        """Strictly inside an allowed folder, with no symlink on the way down."""
        roots = self.paths.allowed_roots()
        if not path.is_absolute() or ".." in path.parts or path in roots:
            return False
        for root in roots:
            if path.is_relative_to(root):
                # The root itself may be a symlink the user set up.
                expected = os.path.join(os.path.realpath(root), path.parent.relative_to(root))
                return os.path.realpath(path.parent) == os.path.normpath(expected)
        return False

    # Files

    def _short(self, path: Path) -> str:
        return shorten_path(path, self.paths.home)

    def _full(self, text: str) -> Path:
        return expand_path(text, self.paths.home)

    def _record_file(self, app_id: str) -> Path:
        return self.paths.records / f"{app_id}.json"

    def _side_file(self, app_id: str) -> Path:
        return self.paths.records / f"{app_id}.journal"

    def _rollback_file(self, app_id: str) -> Path:
        """The journal's name if it had to be renamed to mark a rollback."""
        return self.paths.records / f"{app_id}.journal-rollback"

    def _remove_side(self, app_id: str) -> None:
        self._side_file(app_id).unlink(missing_ok=True)
        self._rollback_file(app_id).unlink(missing_ok=True)

    def _write_record(self, record: Record) -> None:
        _save(self._record_file(record.id), record_to_json(record))

    def _write_side(self, app_id: str, side: _Side) -> None:
        data = {
            "previous": None if side.previous is None else record_to_dict(side.previous),
            "kept": side.kept,
            "existed": side.existed,
            "aside": side.aside,
            "rolling_back": side.rolling_back,
        }
        _save(self._side_file(app_id), json.dumps(data, indent=2))

    def _read_side(self, app_id: str) -> _Side | None:
        """None if the journal is missing or damaged."""
        file = self._rollback_file(app_id)
        marked = os.path.lexists(file)
        try:
            data = _read_json(file if marked else self._side_file(app_id))
            previous = data["previous"]
            if previous is not None:
                previous = _checked_record(previous)
                if previous.id != app_id:
                    raise ValueError("journal of another app")
            aside = [(original, moved) for original, moved in data["aside"]]
            kept = builtins.list(data["kept"])
            existed = data.get("existed")
            if existed is not None:
                existed = builtins.list(existed)
            if not all(isinstance(t, str) for t in [
                    *kept, *(existed or []), *(t for pair in aside for t in pair)]):
                raise ValueError("path is not a string")
            return _Side(previous, kept, existed, aside, marked or data["rolling_back"] is True)
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            _log.warning("no usable journal for %s: %s", app_id, error)
            return None


def _is_listed(record: Record) -> bool:
    """An RPM that the app does not own is only there while its install runs."""
    return (record.kind != "rpm" or record.state == "installing"
            or record.extra.get("owned") is True)


def _add_warnings(record: Record, warnings: builtins.list[str]) -> None:
    if warnings:
        earlier = record.extra.get("warnings")
        record.extra["warnings"] = [
            *(earlier if isinstance(earlier, builtins.list) else []), *warnings]


def _checked_record(data: Any) -> Record:
    """record_from_dict, plus the types the rest of the app relies on."""
    record = record_from_dict(data)
    valid = (
        isinstance(record.id, str) and _ID.fullmatch(record.id)
        and isinstance(record.name, str)
        and record.kind in ("appimage", "archive", "rpm")
        and (record.version is None or isinstance(record.version, str))
        and record.state in ("installing", "installed")
        and isinstance(record.installed_at, str)
        and all(isinstance(v, dict) for v in (record.source, record.user_overrides, record.extra))
        and all(isinstance(v, builtins.list) for v in (record.replaced, record.mime_types))
        and all(
            isinstance(p.path, str) and "\0" not in p.path and p.type in ("file", "dir")
            for p in record.paths
        )
    )
    if not valid:
        raise ValueError("malformed record")
    return record


def _read_json(path: Path) -> Any:
    if not stat.S_ISREG(os.stat(path).st_mode):  # reading a FIFO would block
        raise ValueError(f"not a regular file: {path}")
    return json.loads(path.read_bytes())


def _hash(path: Path) -> str | None:
    if not stat.S_ISREG(os.lstat(path).st_mode):
        return None
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _save(path: Path, text: str) -> None:
    try:
        _write_atomic(path, text)
    except OSError as error:
        raise InstallError(f"Could not save the install record: {error}") from error


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    _fsync_dir(path.parent)


def _fsync_dir(folder: Path) -> None:
    handle = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)
