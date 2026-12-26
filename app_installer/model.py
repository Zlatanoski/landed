"""Plan and Record data, their JSON form (schema 1), and the record store protocols."""

from __future__ import annotations

import base64
import builtins
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, ContextManager, Literal, Protocol, TypeVar

SCHEMA = 1

Kind = Literal["appimage", "archive", "rpm"]
Mode = Literal["install", "repair", "upgrade", "downgrade"]


@dataclass
class Notice:                                   # used for warnings and blockers
    code: str                                   # stable, e.g. "source-code", "wrong-arch"
    message: str                                # shown to the user


@dataclass
class PlannedPath:
    path: Path
    type: Literal["file", "dir"]
    role: Literal["program", "icon", "launcher", "desktop_copy"]
    replaces_unmanaged: bool = False            # exists and is not in any record


@dataclass
class Candidate:
    rel_path: str
    score: int


@dataclass
class DesktopEntry:                             # parsing and rendering live in desktop_entry.py
    app_id: str
    name: str
    program: Path                               # absolute path of the installed program
    args: list[str]                             # bundled arguments, field codes such as %U kept
    icon: Path | None
    generic_name: str | None = None
    comment: str | None = None
    categories: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    mime_types: list[str] = field(default_factory=list)
    startup_wm_class: str | None = None
    terminal: bool = False
    translations: dict[str, str] = field(default_factory=dict)   # e.g. "Name[de]": "..."


@dataclass
class Plan:
    kind: Kind
    app_id: str
    name: str                                   # editable on the confirm screen
    original_name: str
    version: str | None
    source: Path
    source_sha256: str
    source_size: int
    source_mtime_ns: int
    mode: Mode
    existing_version: str | None
    paths: list[PlannedPath]
    launcher: DesktopEntry | None               # None for rpm
    icon_bytes: bytes | None
    icon_ext: Literal["png", "svg"] | None
    mime_types: list[str]
    register_mime: bool
    desktop_copy: bool
    program: str | None                         # archives: path relative to the install folder
    candidates: list[Candidate]                 # archives
    warnings: list[Notice]
    blockers: list[Notice]                      # non-empty means no install button
    extra: dict[str, Any]                       # private to the handler, JSON-serialisable
    keep_installed: bool | None = None          # None means there is nothing to ask
    old_launchers: list[Path] = field(default_factory=list)      # look like the same app
    trash_old_launchers: bool = False


@dataclass
class RecordedPath:
    path: str                                   # stored with a leading "~/"
    type: Literal["file", "dir"]
    sha256: str | None                          # files only
    marker: bool = False                        # dirs: must contain .app-installer.json


@dataclass
class Record:                                   # JSON form is shown under "Install record"
    schema: int
    id: str
    name: str
    kind: Kind
    version: str | None
    state: Literal["installing", "installed"]
    installed_at: str
    source: dict[str, Any]
    paths: list[RecordedPath]
    replaced: list[str]
    user_overrides: dict[str, Any]
    mime_types: list[str]
    extra: dict[str, Any]


# Record store protocols. They live here so that handlers.base can type Context
# without importing records.py.

class Journal(Protocol):
    def created(self, path: Path, type: Literal["file", "dir"], *, marker: bool = False) -> None: ...
    def moved_aside(self, original: Path, aside: Path) -> None: ...   # renamed back on rollback
    def replaced(self, original_path: Path) -> None: ...             # unmanaged item, now in the trash


@dataclass(frozen=True)
class CleanupEffect:
    """What Clean up will do with an interrupted install."""

    finish: bool                # everything is in place, so only the record is completed
    restores: bool              # an earlier version is put back
    trash: list[Path]


class RecordStore(Protocol):
    # builtins.list: inside this class "list" also names the method below.
    def list(self) -> builtins.list[Record]: ...
    def get(self, app_id: str) -> Record | None: ...
    def begin(self, plan: Plan) -> ContextManager[Journal]: ...   # on exception: roll back, re-raise
    def remove(self, app_id: str) -> None: ...
    def interrupted(self) -> builtins.list[Record]: ...           # state == "installing"
    def cleanup_effect(self, record: Record) -> CleanupEffect | None: ...  # None: nothing to clean up
    # Roll back or finish an interrupted install. Returns what the user should know.
    def cleanup(self, record: Record) -> builtins.list[str]: ...
    def unreadable(self) -> builtins.list[str]: ...               # ids whose record cannot be read
    def set_aside(self, app_id: str) -> Path: ...                 # rename such a record, delete nothing
    def left_items(self, app_id: str) -> builtins.list[Path]: ... # what lies there under other names
    def note(self, record: Record, seen: Mapping[str, Any]) -> None: ...   # best effort, into extra


def merge_extra(extra: Mapping[str, Any], seen: Mapping[str, Any]) -> dict[str, Any]:
    """extra with what was seen: a list is added to, each value once, and never replaced."""
    merged = dict(extra)
    for key, value in seen.items():
        if isinstance(value, list):
            earlier = merged.get(key)
            known = list(earlier) if isinstance(earlier, list) else []
            for item in value:
                if item not in known:
                    known.append(item)
            value = known
        merged[key] = value
    return merged


def same_installation(a: Record, b: Record) -> bool:
    """Whether both describe the same install; the rest of extra may differ."""
    return all(getattr(a, name) == getattr(b, name) for name in (
        "id", "kind", "state", "version", "installed_at", "source", "paths")
    ) and a.extra.get("proof") == b.extra.get("proof")


# "~/" shortening for recorded paths.

def shorten_path(path: Path, home: Path) -> str:
    """Return "~/..." for a path below home, otherwise the path unchanged."""
    if path != home and path.is_relative_to(home):
        return "~/" + path.relative_to(home).as_posix()
    return str(path)


def expand_path(text: str, home: Path) -> Path:
    """Reverse of shorten_path."""
    if text.startswith("~/"):
        return home / text[2:]
    return Path(text)


# Plan JSON

def plan_to_dict(plan: Plan) -> dict[str, Any]:
    data = asdict(plan)
    data["schema"] = SCHEMA
    data["source"] = str(plan.source)
    for item, planned in zip(data["paths"], plan.paths):
        item["path"] = str(planned.path)
    data["old_launchers"] = [str(path) for path in plan.old_launchers]
    if plan.launcher is not None:
        data["launcher"]["program"] = str(plan.launcher.program)
        icon = plan.launcher.icon
        data["launcher"]["icon"] = None if icon is None else str(icon)
    if plan.icon_bytes is not None:
        data["icon_bytes"] = base64.b64encode(plan.icon_bytes).decode("ascii")
    return data


def plan_from_dict(data: dict[str, Any]) -> Plan:
    """Build a Plan; raise ValueError if the data is not a schema 1 plan."""
    return _load(data, "plan", _plan)


def _plan(data: dict[str, Any]) -> Plan:
    data.pop("schema")
    data["source"] = Path(data["source"])
    data["paths"] = [PlannedPath(**{**p, "path": Path(p["path"])}) for p in data["paths"]]
    launcher = data["launcher"]
    if launcher is not None:
        icon = launcher["icon"]
        data["launcher"] = DesktopEntry(**{
            **launcher,
            "program": Path(launcher["program"]),
            "icon": None if icon is None else Path(icon),
        })
    if data["icon_bytes"] is not None:
        data["icon_bytes"] = base64.b64decode(data["icon_bytes"], validate=True)
    data["candidates"] = [Candidate(**c) for c in data["candidates"]]
    data["warnings"] = [Notice(**n) for n in data["warnings"]]
    data["blockers"] = [Notice(**n) for n in data["blockers"]]
    data["old_launchers"] = [Path(path) for path in data.get("old_launchers", [])]
    return Plan(**data)


def plan_to_json(plan: Plan) -> str:
    return json.dumps(plan_to_dict(plan), indent=2)


def plan_from_json(text: str | bytes) -> Plan:
    return plan_from_dict(json.loads(text))


# Record JSON

def record_to_dict(record: Record) -> dict[str, Any]:
    data = asdict(record)
    for item in data["paths"]:
        # As in the plan's example: no null hash for folders, "marker" only when set.
        if item["sha256"] is None:
            del item["sha256"]
        if not item["marker"]:
            del item["marker"]
    return data


def record_from_dict(data: dict[str, Any]) -> Record:
    """Build a Record; raise ValueError if the data is not a schema 1 record."""
    return _load(data, "record", _record)


def _record(data: dict[str, Any]) -> Record:
    data["paths"] = [
        RecordedPath(**{"sha256": None, **p}) for p in data["paths"]
    ]
    return Record(**data)


def record_to_json(record: Record) -> str:
    return json.dumps(record_to_dict(record), indent=2)


def record_from_json(text: str | bytes) -> Record:
    return record_from_dict(json.loads(text))


_T = TypeVar("_T")


def _load(data: Any, what: str, build: Callable[[dict[str, Any]], _T]) -> _T:
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ValueError(f"not a schema {SCHEMA} {what}")
    try:
        return build(dict(data))  # a copy: the builders replace keys
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"malformed {what}: {error!r}") from error
