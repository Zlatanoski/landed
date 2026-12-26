"""Changes to rpm packages, through dnf5, rpm and pkexec.

Everything here fails closed: output that is not understood completely is an
error, never a guess.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import tempfile
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from app_installer.handlers.base import (
    Cancelled, Context, HistoryUnclear, InstallError, PreviewFailed, Progress, RemovalRefused,
    RpmBuild, RpmChange, Unfinished, check_names,
)
from app_installer.system import RunError, RunResult

DNF5 = "/usr/bin/dnf5"
RPM = "/usr/bin/rpm"
PKEXEC = "/usr/bin/pkexec"

QUERY_TIMEOUT = 30
PREVIEW_TIMEOUT = 120
_PRIVILEGED_OUTPUT = 256 * 2**20
_C_LOCALE = {"LC_ALL": "C"}
SYSTEM_CACHE = Path("/var/cache/libdnf5")
# What dnf5 writes itself, or does not need for a preview.
_NOT_METADATA = frozenset({"solv", "attrs", "packages"})

_PROOF = re.compile(r"app-installer-owned-[0-9a-f]{32}")
_NEVRA = re.compile(r"(?P<name>.+)-[0-9]+:[^-]+-[^-]+\.[^-.]+")
_ADDING = frozenset({"Install", "Upgrade", "Downgrade", "Reinstall"})

_NOT_ADDED = "The package history does not show that this app installed this package."
_CHANGED = "This package was changed outside this app, in a way that cannot be followed."

_NO_COLOR = "--setopt=color=never"           # dnf.conf may ask for color codes in the table
_TABLE = re.compile(r"Package\s+Arch\s+Version\s+Repository\s+Size\s*")
_SUMMARY = "Transaction Summary:"
_COUNT = re.compile(r"\s+(?P<label>[A-Z][a-z]+):\s+(?P<count>1 package|[0-9]+ packages)\s*")
_EVR = re.compile(r"[0-9]+:[^-\s]+-[^-\s]+")
_SIZE = re.compile(r"[0-9.]+ [KMGTPE]?i?B")
_ACTIONS = {
    "Installing:": "install",
    "Installing dependencies:": "install-dependency",
    "Installing weak dependencies:": "install-weak",
    "Upgrading:": "upgrade",
    "Downgrading:": "downgrade",
    "Reinstalling:": "reinstall",
    "Removing:": "remove",
    "Removing dependent packages:": "remove-dependent",
    "Removing unused dependencies:": "remove-unused",
}
_COUNTED = {
    "Installing": {"install", "install-dependency", "install-weak"},
    "Upgrading": {"upgrade"},
    "Downgrading": {"downgrade"},
    "Reinstalling": {"reinstall"},
    "Removing": {"remove", "remove-dependent", "remove-unused"},
}

_UNRESOLVED = "Failed to resolve the transaction"
_NO_CACHE = "no cache for repository"
_PROTECTED = ("protected packages", "removing of running kernel")
_NEEDED_BY = re.compile(r"\s+.+ is needed by \(installed\) (?P<name>\S+)-[^-\s]+-[^-\s]+")
_TAIL = 10
_MAX_PROBLEMS = 20


class CommandFailed(InstallError):
    """A privileged command failed. The code is None if it could not be run or followed."""

    def __init__(self, message: str, code: int | None) -> None:
        super().__init__(message)
        self.code = code


class DnfRpmBackend:
    """Implements RpmBackend."""

    def protected(self, ctx: Context) -> frozenset[str]:
        result = _query([DNF5, "--dump-main-config"], QUERY_TIMEOUT, ctx)
        values = re.findall(r"(?m)^protected_packages[ \t]*=(.*)$", _text(result.stdout))
        names = {item.strip() for value in values for item in value.split(",")}
        names = {name for name in names if name and not name.startswith("glob:")}
        if result.code != 0 or len(values) != 1 or not names:
            raise PreviewFailed(
                "preview-failed", "The list of packages that Fedora protects could not be read.")
        return frozenset(names)

    def preview_install(self, rpm: Path, *, reinstall: bool, ctx: Context) -> list[RpmChange]:
        with _temporary_folder() as folder:
            try:
                cache = _cache_view(folder / "cache")
                path = _rpm_named(rpm, folder)
            except OSError as error:
                raise PreviewFailed(
                    "preview-failed", f"Cannot prepare the file for a preview: {error}") from error
            return _preview([DNF5, "reinstall" if reinstall else "install", "--assumeno",
                             f"--setopt=cachedir={cache}", "--setopt=cacheonly=metadata",
                             _NO_COLOR, path], ctx)

    def install(self, rpm: Path, *, reinstall: bool, require_signature: bool,
                proof: str | None, ctx: Context, progress: Progress,
                upgrade: bool = False) -> None:
        # dnf5 takes any other argument for a package name.
        if not rpm.is_absolute() or rpm.suffix != ".rpm":
            raise InstallError(f"Not the path of a package file: {rpm}")
        # "install" would replace a newer version that was put in since the preview.
        command = "reinstall" if reinstall else "upgrade" if upgrade else "install"
        argv = [DNF5, command, "-y",
                "--setopt=cacheonly=metadata", "--disable-plugin=expired-pgp-keys"]
        if proof is not None:
            if not _is_proof(proof):
                raise InstallError("The proof of this install is not valid.")
            argv.append(f"--comment={proof}")
        if require_signature:
            argv.append("--setopt=localpkg_gpgcheck=1")
        _run_as_root([*argv, str(rpm)], ctx, progress)

    def trace(self, build: RpmBuild, recorded: RpmBuild, proof: str, ctx: Context, *,
              fresh: bool, seen_tids: Sequence[int] = ()) -> Literal["ours", "updated"]:
        try:
            check_names(build)
            check_names(recorded)
        except InstallError as error:
            raise RemovalRefused(str(error)) from error
        # The proof and the seen values may come from a record that was edited by hand.
        if (build.name != recorded.name or not _is_proof(proof)
                or type(build.install_tid) is not int or not isinstance(seen_tids, (list, tuple))
                or any(type(tid) is not int for tid in seen_tids)):
            raise RemovalRefused(_NOT_ADDED)
        try:
            history = _history(build.name, ctx)
        except (PreviewFailed, ValueError, TypeError, KeyError, RecursionError) as error:
            raise HistoryUnclear("The package history cannot be read now.") from error
        return _follow(build, recorded, proof, history, fresh, seen_tids)

    def check_remove(self, build: RpmBuild, ctx: Context) -> None:
        check_names(build)
        _check_preview(build, ctx)
        _check_erase(build, ctx)

    def remove(self, build: RpmBuild, ctx: Context, progress: Progress) -> None:
        self.check_remove(build, ctx)
        _run_as_root([RPM, "-e", build.nevra], ctx, progress)


# Running commands

def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _query(argv: Sequence[str], timeout: float, ctx: Context) -> RunResult:
    """Run a command that changes nothing."""
    try:
        return ctx.runner.run(argv, timeout=timeout, env=_C_LOCALE)
    except RunError as error:
        raise PreviewFailed(
            "preview-failed", f"The package manager did not answer: {error}") from error


def _run_as_root(argv: Sequence[str], ctx: Context, progress: Progress) -> None:
    tail: deque[str] = deque(maxlen=_TAIL)

    def on_line(line: str) -> None:
        if line.strip():
            tail.append(line)
            try:
                progress.step(line)
            except Exception:  # must not interrupt a transaction that runs as root
                pass

    try:
        result = ctx.runner.run([PKEXEC, "--disable-internal-agent", *argv], timeout=None,
                                max_output=_PRIVILEGED_OUTPUT, on_line=on_line)
    except RunError as error:
        raise CommandFailed("\n".join([str(error), *tail]), None) from error
    if result.code == 0:
        return
    if result.code == 126:
        raise Cancelled("The password prompt was dismissed.")
    if result.code == 127:
        raise CommandFailed("\n".join(["Administrator rights were not granted.", *tail]), 127)
    raise CommandFailed(
        "\n".join([f"The package manager failed (exit code {result.code}).", *tail]), result.code)


# Preview

@contextmanager
def _temporary_folder() -> Iterator[Path]:
    """In /tmp, not in opt/: after a crash, nothing else would remove it."""
    try:
        folder = Path(tempfile.mkdtemp(prefix="landed-"))
    except OSError as error:
        raise PreviewFailed(
            "preview-failed", f"Cannot prepare the file for a preview: {error}") from error
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)   # removes links, not what they lead to


def _rpm_named(rpm: Path, folder: Path) -> str:
    """A path for the file that ends in .rpm, which dnf5 needs to see a file in it."""
    path = os.path.abspath(rpm)
    if path.endswith(".rpm"):
        return path
    link = folder / "package.rpm"
    link.symlink_to(path)
    return str(link)


def _cache_view(view: Path) -> Path:
    """A cache folder with links to root's metadata.

    The preview must see the metadata that the root command will use. But dnf5 replaces a
    search index ("solv") that is missing or that it finds unsuitable, and stops if it may
    not. Only root may in the system's cache, so here it replaces a link.
    """
    view.mkdir()
    for repo in _entries(SYSTEM_CACHE):
        if not repo.is_dir():
            continue
        try:
            items = _entries(repo)
        except PermissionError:
            # dnf5 itself must say so if it needs this repository. It could leave out one
            # that is missing here without a word.
            (view / repo.name).symlink_to(repo)
            continue
        try:
            indexes = _entries(repo / "solv")
        except PermissionError:
            indexes = []            # dnf5 makes new ones
        (view / repo.name / "solv").mkdir(parents=True)
        for item in items:
            if item.name not in _NOT_METADATA:
                (view / repo.name / item.name).symlink_to(item)
        for index in indexes:
            (view / repo.name / "solv" / index.name).symlink_to(index)
    return view


def _entries(folder: Path) -> list[Path]:
    try:
        return list(folder.iterdir())
    except FileNotFoundError:       # never made, or dnf5 is replacing it
        return []


def _preview(argv: Sequence[str], ctx: Context) -> list[RpmChange]:
    result = _query(argv, PREVIEW_TIMEOUT, ctx)
    # The exit code says nothing here: a good preview exits 1.
    lines = [line for line in _text(result.stdout).split("\n") if line.strip()]
    if any(_TABLE.fullmatch(line) for line in lines):
        return parse_preview(lines)
    if lines == ["Nothing to do."]:
        return []
    errors = [line for line in _text(result.stderr).split("\n") if line.strip()]
    for index, line in enumerate(errors):
        if line.startswith(_UNRESOLVED):
            raise PreviewFailed("cannot-resolve", _problems(errors[index + 1:]))
    message = "\n".join(["The package manager could not show what would change.",
                         *errors[-_TAIL:]])
    if any(_NO_CACHE in line for line in errors):
        message += "\nRun `sudo dnf makecache` and try again."
    raise PreviewFailed("preview-failed", message)


def _problems(lines: list[str]) -> str:
    """The reasons dnf5 gives, without its advice to skip or erase packages."""
    kept = []
    for line in lines:
        if line.startswith("You can try"):
            break
        if "--skip-broken" not in line and "--allowerasing" not in line:
            kept.append(line)
    if len(kept) > _MAX_PROBLEMS:
        kept[_MAX_PROBLEMS:] = ["…"]
    return "\n".join(["This cannot be done with the packages on this system.", *kept])


def parse_preview(lines: Sequence[str]) -> list[RpmChange]:
    """The rows of a dnf5 transaction table, given every line of its stdout."""
    lines = [line for line in lines if line.strip()]
    if not lines or not _TABLE.fullmatch(lines[0]) or lines.count(_SUMMARY) != 1:
        raise _not_understood("no complete table")
    end = lines.index(_SUMMARY)
    changes: list[RpmChange] = []
    action: Any = None
    in_group = False                            # a row of the current heading was seen
    for line in lines[1:end]:
        fields = line.split()
        if line in _ACTIONS:
            action, in_group = _ACTIONS[line], False
        elif action is None or not line[0].isspace():
            raise _not_understood(line)
        elif fields[0] == "replacing" and len(fields) == 7:
            if not in_group:
                raise _not_understood(line)
            name, evr, arch, _ = _row(fields[1:], line)
            changes[-1] = replace(
                changes[-1], replaces=(*changes[-1].replaces, (name, evr, arch)))
        else:
            name, evr, arch, repo = _row(fields, line)
            changes.append(RpmChange(action, name, evr, arch, repo, ()))
            in_group = True
    _check_counts(changes, lines[end + 1:])
    return changes


def _row(fields: list[str], line: str) -> tuple[str, str, str, str]:
    if (len(fields) != 6 or not _EVR.fullmatch(fields[2])
            or not _SIZE.fullmatch(" ".join(fields[4:]))):
        raise _not_understood(line)
    name, arch, evr, repo = fields[:4]
    return name, evr, arch, repo


def _check_counts(changes: list[RpmChange], lines: Sequence[str]) -> None:
    stated: dict[str, int] = {}
    for line in lines:
        match = _COUNT.fullmatch(line)
        if match is None or match["label"] in stated:
            raise _not_understood(line)
        stated[match["label"]] = int(match["count"].split()[0])
    # dnf5 repeats a package that several rows replace, but counts it once.
    found = {"Replacing": len({old for change in changes for old in change.replaces})}
    for label, actions in _COUNTED.items():
        found[label] = sum(change.action in actions for change in changes)
    if not changes or stated.keys() - found.keys() or any(
            stated.get(label, 0) != count for label, count in found.items()):
        raise _not_understood("the summary does not match the table")


def _not_understood(detail: str) -> PreviewFailed:
    return PreviewFailed(
        "preview-failed", f"The package manager's preview was not understood: {detail.strip()}")


# Removal

def _check_preview(build: RpmBuild, ctx: Context) -> None:
    try:
        rows = _preview([DNF5, "remove", "--assumeno", "--no-autoremove", _NO_COLOR,
                         build.nevra], ctx)
    except PreviewFailed as error:
        if error.code != "cannot-resolve":
            raise
        if any(text in str(error) for text in _PROTECTED):
            raise RemovalRefused(
                f"Fedora protects {build.name} or something that needs it, "
                "so it cannot be removed.") from error
        raise RemovalRefused(f"{build.name} cannot be removed safely.\n{error}") from error
    evr = f"{build.epoch}:{build.version}-{build.release}"
    target = ("remove", build.name, evr, build.arch)
    others = [row for row in rows if (row.action, row.name, row.evr, row.arch) != target]
    if needed_by := [row.name for row in others if row.action == "remove-dependent"]:
        raise _needed(build, needed_by)
    if others or len(rows) != 1:
        raise RemovalRefused(f"Removing exactly {build.nevra} is not possible.")


def _check_erase(build: RpmBuild, ctx: Context) -> None:
    result = _query([RPM, "-e", "--test", build.nevra], QUERY_TIMEOUT, ctx)
    if result.code == 0:
        return
    lines = _text(result.stderr).splitlines()
    if needed_by := [match["name"] for line in lines if (match := _NEEDED_BY.fullmatch(line))]:
        raise _needed(build, needed_by)
    raise RemovalRefused("\n".join([f"{build.name} cannot be removed safely.", *lines[-_TAIL:]]))


def _needed(build: RpmBuild, needed_by: list[str]) -> RemovalRefused:
    names = tuple(sorted(set(needed_by)))
    return RemovalRefused(f"{build.name} is needed by: {', '.join(names)}", names)


# History

@dataclass(frozen=True)
class _Transaction:
    """One transaction of the dnf5 history, with its rows for one package name."""

    id: int
    start: int
    end: int                                    # 0 if it was interrupted
    ok: bool
    comment: str
    rows: tuple[tuple[str, str], ...]           # (action, nevra)

    def added(self) -> list[str]:
        return [nevra for action, nevra in self.rows if action in _ADDING]

    def replaced(self) -> list[str]:
        return [nevra for action, nevra in self.rows if action == "Replaced"]


def _is_proof(text: Any) -> bool:
    return isinstance(text, str) and _PROOF.fullmatch(text) is not None


def _history_json(args: Sequence[str], ctx: Context) -> list[Any]:
    result = _query([DNF5, "history", *args], QUERY_TIMEOUT, ctx)
    data = json.loads(result.stdout)
    if result.code != 0 or not isinstance(data, list):
        raise ValueError("unexpected history output")
    return data


def _history(name: str, ctx: Context) -> list[_Transaction]:
    """The transactions that touched the package, oldest first."""
    only = f"--contains-pkgs={name}"
    listed = sorted(_whole(item["id"]) for item in _history_json(["list", "--json", only], ctx))
    if not listed:
        return []
    found = [_transaction(item, name) for item in _history_json(
        ["info", f"{listed[0]}..{listed[-1]}", "--json", only], ctx)]
    found.sort(key=lambda transaction: transaction.id)
    if [t.id for t in found] != listed or len(set(listed)) != len(listed):
        raise ValueError("the two history commands do not agree")
    return found


def _transaction(item: Any, name: str) -> _Transaction:
    rows = tuple((_string(package["action"]), _string(package["nevra"]))
                 for package in item["packages"] if _is_named(package["nevra"], name))
    return _Transaction(
        _whole(item["id"]), _whole(item["start_time"]), _whole(item["end_time"]),
        _string(item["status"]) == "Ok", _string(item["comment"]), rows)


def _is_named(nevra: str, name: str) -> bool:
    if match := _NEVRA.fullmatch(nevra):
        return match["name"] == name
    if nevra.startswith(f"{name}-"):
        raise ValueError(f"not understood: {nevra!r}")
    return False


def _whole(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"not a whole number: {value!r}")
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError(f"not a text: {value!r}")
    return value


def _follow(build: RpmBuild, recorded: RpmBuild, proof: str, history: list[_Transaction],
            fresh: bool, seen_tids: Sequence[int]) -> Literal["ours", "updated"]:
    """The rule for trace(), without the reading of the history."""
    tagged = [t for t in history if t.comment == proof]
    if len(tagged) != 1 or tagged[0].added() != [recorded.nevra]:
        raise RemovalRefused(_NOT_ADDED)
    [own] = tagged
    history = [t for t in history if t.rows]

    start = history.index(own)
    if not fresh:
        installs = [index for index, t in enumerate(history[:start + 1])
                    if any(action == "Install" for action, _ in t.rows)]
        if not installs:
            raise RemovalRefused(_NOT_ADDED)
        start = installs[-1]
    # With "fresh", any other action means that this replaced a build which another program
    # added after the app had looked. rpm leaves no trace in this history, so an old install
    # by the app could be mistaken for that build.
    first = history[start]
    if ([action for action, _ in first.rows] != ["Install"] or not _is_proof(first.comment)
            or not _has_arch(first.added()[0], recorded)):
        raise RemovalRefused(_NOT_ADDED)

    chain = [first]
    possible = set(first.added())               # what may be installed after this one
    for transaction in history[start + 1:]:
        if all(action == "Reason Change" for action, _ in transaction.rows):
            continue
        added, replaced = transaction.added(), transaction.replaced()
        # "possible" holds more than one build only after a transaction that did not succeed.
        if (sorted(action for action, _ in transaction.rows if action != "Replaced")
                not in (["Downgrade"], ["Reinstall"], ["Upgrade"])
                or not _has_arch(added[0], recorded)
                or not replaced or len(set(replaced)) != len(replaced)
                or not possible.issuperset(replaced)):
            raise RemovalRefused(_CHANGED)
        chain.append(transaction)
        possible = {added[0]} if transaction.ok else {added[0], *replaced}

    # What is installed was put there by the last transaction that succeeded, or by one of
    # the failed or interrupted ones after it.
    settled = max((index for index, t in enumerate(chain) if t.ok), default=0)
    source = None
    for transaction in chain[settled:]:
        earliest, latest = _window(transaction, history)
        if transaction.added() == [build.nevra] and earliest <= build.install_tid <= latest:
            source = transaction
    if build.nevra not in possible or source is None:
        raise RemovalRefused(_CHANGED)
    if build.nevra == recorded.nevra and build.header_sha256 != recorded.header_sha256:
        raise RemovalRefused(_CHANGED)
    windows = [_window(transaction, history) for transaction in chain]
    if not all(any(start <= tid <= end for start, end in windows) for tid in seen_tids):
        raise RemovalRefused(_CHANGED)
    last = chain[-1]
    if not last.ok and not last.end and not last is source is own:
        raise Unfinished("An update was interrupted or is still running. "
                         "The next update settles this.")
    return "ours" if source is own else "updated"


def _has_arch(nevra: str, recorded: RpmBuild) -> bool:
    return nevra.rpartition(".")[2] == recorded.arch


def _window(transaction: _Transaction, history: list[_Transaction]) -> tuple[int, float]:
    """When a build that this transaction added can have been installed."""
    if transaction.ok or transaction.end:
        return transaction.start, transaction.end
    # Interrupted: until the next transaction with this name.
    later = history[history.index(transaction) + 1:]
    return transaction.start, later[0].start if later else math.inf
