"""What every handler receives and implements."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from app_installer.config import Config
from app_installer.model import Journal, Kind, Plan, Record, RecordStore
from app_installer.paths import Paths
from app_installer.system import Runner

__all__ = [
    "Cancelled", "Context", "Handler", "HistoryUnclear", "InstallError", "Journal",
    "PreviewFailed", "Progress", "RecordStore", "RemovalRefused", "RpmBackend", "RpmBuild",
    "RpmChange", "RpmDatabase", "RpmDetails", "RpmRemoval", "RpmState", "RpmStatus",
    "Unfinished", "check_names",
]


@dataclass(frozen=True)
class Context:
    paths: Paths
    config: Config
    runner: Runner
    records: RecordStore


class Progress(Protocol):
    def step(self, text: str, fraction: float | None = None) -> None: ...
    def cancelled(self) -> bool: ...
    def privileged(self) -> None: ...
        # Phase 2: called just before a root command. Raises Cancelled if a cancel was already
        # requested; afterwards cancel requests are ignored until the job ends.


class Cancelled(Exception):
    """The user cancelled."""


class InstallError(Exception):
    """The message is shown to the user."""


class Handler(Protocol):
    kind: Kind

    def detect(self, path: Path) -> bool: ...                     # reads at most 64 KiB
    def inspect(self, path: Path, ctx: Context, progress: Progress) -> Plan: ...
    def install(self, plan: Plan, ctx: Context, progress: Progress) -> Record: ...
    def uninstall(self, record: Record, ctx: Context, progress: Progress) -> None: ...


# Phase 2

@dataclass(frozen=True)
class RpmBuild:
    """One build of a package, in a file or in the rpm database."""

    name: str
    epoch: int                                  # a missing epoch is 0
    version: str
    release: str
    arch: str
    header_sha256: str | None                   # SHA256HEADER; None only for very old packages
    install_tid: int | None = field(default=None, compare=False)   # INSTALLTID; None for a file

    @property
    def nevra(self) -> str:
        return f"{self.name}-{self.epoch}:{self.version}-{self.release}.{self.arch}"


_NAME_RULES = {
    "name": re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*"),
    "version": re.compile(r"[A-Za-z0-9._+~^]+"),
    "release": re.compile(r"[A-Za-z0-9._+~^]+"),
    "arch": re.compile(r"[a-z0-9_]+"),
}


def check_names(build: RpmBuild) -> None:
    """Refuse values that dnf5 or rpm could take for an option, a pattern or a path."""
    for label, rule in _NAME_RULES.items():
        value = getattr(build, label)
        # The values may come from a record file that was edited by hand.
        if not isinstance(value, str) or not rule.fullmatch(value):
            raise InstallError(f"The package has an invalid {label}: {value!r}")
    if type(build.epoch) is not int or build.epoch < 0:
        raise InstallError(f"The package has an invalid epoch: {build.epoch!r}")


@dataclass(frozen=True)
class RpmChange:
    """One row of a dnf5 preview."""

    action: Literal["install", "install-dependency", "install-weak", "upgrade", "downgrade",
                    "reinstall", "remove", "remove-dependent", "remove-unused"]
    name: str
    evr: str                                    # "epoch:version-release"
    arch: str
    repo: str                                   # "@commandline" for the dropped file
    replaces: tuple[tuple[str, str, str], ...]  # (name, evr, arch) of each "replacing" line


class PreviewFailed(InstallError):
    """The code becomes the blocker code."""

    code: Literal["cannot-resolve", "preview-failed"]

    def __init__(self, code: Literal["cannot-resolve", "preview-failed"],
                 message: str = "The package manager could not show what would change.") -> None:
        super().__init__(message)
        self.code = code


class RemovalRefused(InstallError):
    needed_by: tuple[str, ...]                  # empty if refused for another reason

    def __init__(self, message: str, needed_by: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.needed_by = needed_by


# Phase 3

class HistoryUnclear(InstallError):
    """It cannot be decided now whose package it is; not a broken chain."""


class Unfinished(HistoryUnclear):
    """The package is still the app's, but an update of it was interrupted or is running."""


# How the installed package relates to a record.
RpmState = Literal["ours", "updated", "gone", "changed"]


@dataclass(frozen=True)
class RpmDetails:
    vendor: str | None
    ghosts: tuple[str, ...]                     # %ghost paths that no other package owns


@dataclass(frozen=True)
class RpmStatus:
    state: RpmState
    version: str | None                         # installed now
    reason: str = ""                            # for "changed": why, in one sentence


@dataclass(frozen=True)
class RpmRemoval:
    """What the uninstall dialog has to say."""

    build: RpmBuild                             # exactly what will be removed
    updated: bool                               # it is not the build that the app installed
    ghosts: tuple[str, ...]                     # existing files that go with it
    unchecked: int                              # %ghost paths that cannot be checked without root
    notes: tuple[str, ...]                      # for example a changed vendor


class RpmDatabase(Protocol):
    """Read-only; implemented in handlers/rpm_inspect.py."""

    def builds(self, name: str) -> list[RpmBuild]: ...    # exact name, every version and arch
    def snapshot(self) -> frozenset[RpmBuild]: ...
    def details(self, build: RpmBuild) -> RpmDetails: ...  # Phase 3, of an installed build
    def owners(self, path: str) -> list[str]: ...         # packages that own this path
    def files(self, name: str) -> frozenset[str]: ...     # all that builds of that name own


class RpmBackend(Protocol):
    """Implemented in handlers/rpm_backend.py."""

    def protected(self, ctx: Context) -> frozenset[str]: ...
    def preview_install(self, rpm: Path, *, reinstall: bool, ctx: Context) -> list[RpmChange]: ...
    def install(self, rpm: Path, *, reinstall: bool, require_signature: bool,
                proof: str | None, ctx: Context, progress: Progress,
                upgrade: bool = False) -> None: ...   # upgrade: never put in an older build
    def trace(self, build: RpmBuild, recorded: RpmBuild, proof: str, ctx: Context, *,
              fresh: bool, seen_tids: Sequence[int] = ()) -> Literal["ours", "updated"]: ...
              # Phase 3. RemovalRefused: not the app's; HistoryUnclear: cannot be told now
              # Unfinished: the app's, but in the middle of an update
    def check_remove(self, build: RpmBuild, ctx: Context) -> None: ...   # RemovalRefused if not safe
    def remove(self, build: RpmBuild, ctx: Context, progress: Progress) -> None: ...
