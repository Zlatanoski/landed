"""Contract types and their JSON form."""

from __future__ import annotations

import dataclasses
import inspect
import json
from pathlib import Path

import pytest

from app_installer import model
from app_installer.handlers import base
from app_installer.model import (
    Candidate, DesktopEntry, Notice, Plan, PlannedPath, Record, RecordedPath,
    expand_path, merge_extra, plan_from_json, plan_to_json, record_from_dict, record_from_json,
    record_to_dict, record_to_json, shorten_path,
)
from app_installer.system import LaunchResult, Runner, RunResult, refresh_menu

HOME = Path("/home/someone")


def _fields(cls: type) -> list[str]:
    return [f.name for f in dataclasses.fields(cls)]


def test_field_names_and_order_match_the_contract() -> None:
    assert _fields(Notice) == ["code", "message"]
    assert _fields(PlannedPath) == ["path", "type", "role", "replaces_unmanaged"]
    assert _fields(Candidate) == ["rel_path", "score"]
    assert _fields(DesktopEntry) == (
        "app_id name program args icon generic_name comment categories keywords "
        "mime_types startup_wm_class terminal translations").split()
    assert _fields(Plan) == (
        "kind app_id name original_name version source source_sha256 source_size "
        "source_mtime_ns mode existing_version paths launcher icon_bytes icon_ext "
        "mime_types register_mime desktop_copy program candidates warnings blockers "
        "extra keep_installed old_launchers trash_old_launchers").split()
    assert _fields(RecordedPath) == ["path", "type", "sha256", "marker"]
    assert _fields(Record) == (
        "schema id name kind version state installed_at source paths replaced "
        "user_overrides mime_types extra").split()
    assert _fields(RunResult) == ["code", "stdout", "stderr"]
    assert _fields(LaunchResult) == ["code", "output"]
    assert _fields(base.Context) == ["paths", "config", "runner", "records"]


def test_defaults_match_the_contract() -> None:
    entry = DesktopEntry("a", "A", Path("/p"), [], None)
    assert (entry.generic_name, entry.comment, entry.categories, entry.keywords,
            entry.mime_types, entry.startup_wm_class, entry.terminal,
            entry.translations) == (None, None, [], [], [], None, False, {})
    assert PlannedPath(Path("/p"), "file", "icon").replaces_unmanaged is False
    assert RecordedPath("~/a", "file", None).marker is False
    plan = _empty_plan()
    assert (plan.keep_installed, plan.old_launchers, plan.trash_old_launchers) == (
        None, [], False)
    assert LaunchResult(None).output == ""


@pytest.mark.parametrize("function,expected", [
    (base.Handler.detect, "(self, path)"),
    (base.Handler.inspect, "(self, path, ctx, progress)"),
    (base.Handler.install, "(self, plan, ctx, progress)"),
    (base.Handler.uninstall, "(self, record, ctx, progress)"),
    (base.Progress.step, "(self, text, fraction=None)"),
    (base.RpmBackend.install, "(self, rpm, *, reinstall, require_signature, proof, ctx, progress, "
                              "upgrade=False)"),
    (base.RpmBackend.protected, "(self, ctx)"),
    (base.RpmBackend.preview_install, "(self, rpm, *, reinstall, ctx)"),
    (base.RpmBackend.trace, "(self, build, recorded, proof, ctx, *, fresh, seen_tids=())"),
    (base.RpmBackend.check_remove, "(self, build, ctx)"),
    (base.RpmBackend.remove, "(self, build, ctx, progress)"),
    (base.RpmDatabase.builds, "(self, name)"),
    (base.RpmDatabase.snapshot, "(self)"),
    (base.RpmDatabase.details, "(self, build)"),
    (base.RpmDatabase.owners, "(self, path)"),
    (base.Progress.privileged, "(self)"),
    (model.Journal.created, "(self, path, type, *, marker=False)"),
    (model.Journal.moved_aside, "(self, original, aside)"),
    (model.RecordStore.begin, "(self, plan)"),
    (model.RecordStore.cleanup, "(self, record)"),
    (model.RecordStore.cleanup_effect, "(self, record)"),
    (model.RecordStore.unreadable, "(self)"),
    (model.RecordStore.set_aside, "(self, app_id)"),
    (model.RecordStore.note, "(self, record, seen)"),
    (Runner.launch, "(self, argv, *, cwd, watch, cancelled)"),
    (refresh_menu, "(launchers, runner)"),
])
def test_protocol_signatures(function, expected: str) -> None:
    signature = inspect.signature(function)
    bare = signature.replace(
        parameters=[p.replace(annotation=p.empty) for p in signature.parameters.values()],
        return_annotation=signature.empty)
    assert str(bare) == expected


def test_exceptions_and_reexports() -> None:
    assert issubclass(base.Cancelled, Exception) and issubclass(base.InstallError, Exception)
    assert base.RecordStore is model.RecordStore and base.Journal is model.Journal


BUILD = base.RpmBuild("gcc-c++", 0, "1.2~rc1^git", "3.fc45", "x86_64", "ab" * 32)


def test_rpm_types_match_the_contract() -> None:
    assert _fields(base.RpmBuild) == (
        "name epoch version release arch header_sha256 install_tid").split()
    assert _fields(base.RpmChange) == "action name evr arch repo replaces".split()
    assert _fields(base.RpmDetails) == ["vendor", "ghosts"]
    assert _fields(base.RpmStatus) == ["state", "version", "reason"]
    assert _fields(base.RpmRemoval) == "build updated ghosts unchecked notes".split()
    assert base.RpmStatus("gone", None).reason == ""
    assert BUILD.nevra == "gcc-c++-0:1.2~rc1^git-3.fc45.x86_64"
    # The transaction id says when a build was installed, not which build it is.
    assert BUILD.install_tid is None
    assert len({BUILD, dataclasses.replace(BUILD, install_tid=5)}) == 1
    assert BUILD != dataclasses.replace(BUILD, header_sha256=None)


def test_rpm_errors_are_shown_to_the_user() -> None:
    failed = base.PreviewFailed("cannot-resolve", "nothing provides x")
    assert isinstance(failed, base.InstallError)
    assert (failed.code, str(failed)) == ("cannot-resolve", "nothing provides x")
    assert str(base.PreviewFailed("preview-failed"))
    refused = base.RemovalRefused("needed", ("a", "b"))
    assert isinstance(refused, base.InstallError)
    assert (refused.needed_by, str(refused)) == (("a", "b"), "needed")
    assert base.RemovalRefused("protected").needed_by == ()
    unclear = base.HistoryUnclear("later")
    assert isinstance(unclear, base.InstallError) and not isinstance(unclear, base.RemovalRefused)


@pytest.mark.parametrize("changes", [
    {}, {"name": "7zip"}, {"name": "a.b_c+d-e"}, {"arch": "noarch"}, {"epoch": 3},
])
def test_check_names_accepts(changes: dict) -> None:
    base.check_names(dataclasses.replace(BUILD, **changes))


@pytest.mark.parametrize("field,value", [
    *[("name", v) for v in ("", "a*", "a/b", "/a", "a b", "a\n", "-a", "--nodeps", ".a",
                            "a?", "[a]", "a:b", "\u00e4", None)],
    *[(f, v) for f in ("version", "release")
      for v in ("", "1-2", "1*", "1/2", "1 2", "1\n", "1:2", "\u0661", 1)],
    *[("arch", v) for v in ("", "x86-64", "X86", "*", "x86_64\n", "a b", "a/b", None)],
    *[("epoch", v) for v in ("0", "*", -1, None, True)],
])
def test_check_names_refuses(field: str, value: object) -> None:
    with pytest.raises(base.InstallError, match=field):
        base.check_names(dataclasses.replace(BUILD, **{field: value}))


def _full_plan() -> Plan:
    launcher = DesktopEntry(
        app_id="app", name="Äpp \udcff", program=Path("/h/Applications/app.AppImage"),
        args=["--no-sandbox", "%U"], icon=Path("/h/icons/app.png"),
        generic_name="Editor", comment="c", categories=["Utility"], keywords=["k"],
        mime_types=["text/plain"], startup_wm_class="app", terminal=True,
        translations={"Name[de]": "Anwendung"})
    return Plan(
        kind="appimage", app_id="app", name="Edited", original_name="App", version="1.0",
        source=Path("/tmp/dir with space/App \udcff.AppImage"), source_sha256="ab" * 32,
        source_size=2**40, source_mtime_ns=1_760_000_000_123_456_789, mode="upgrade",
        existing_version="0.9",
        paths=[PlannedPath(Path("/h/Applications/app.AppImage"), "file", "program"),
               PlannedPath(Path("/h/Desktop/app.desktop"), "file", "desktop_copy", True)],
        launcher=launcher, icon_bytes=bytes(range(256)), icon_ext="png",
        mime_types=["text/plain"], register_mime=False, desktop_copy=False,
        program="bin/app", candidates=[Candidate("bin/app", 70), Candidate("x", -40)],
        warnings=[Notice("app-running", "running")], blockers=[Notice("b", "m")],
        extra={"nested": {"list": [1, "two", None, True]}}, keep_installed=False,
        old_launchers=[Path("/h/.local/share/applications/Äpp \udcff.desktop")],
        trash_old_launchers=True)


def _empty_plan() -> Plan:
    return Plan(
        kind="rpm", app_id="x", name="x", original_name="x", version=None,
        source=Path("/x.rpm"), source_sha256="", source_size=0, source_mtime_ns=0,
        mode="install", existing_version=None, paths=[], launcher=None, icon_bytes=None,
        icon_ext=None, mime_types=[], register_mime=True, desktop_copy=True, program=None,
        candidates=[], warnings=[], blockers=[], extra={})


@pytest.mark.parametrize("plan", [
    _full_plan(), _empty_plan(),
    dataclasses.replace(_full_plan(), icon_bytes=b"",
                        launcher=dataclasses.replace(_full_plan().launcher, icon=None)),
], ids=["full", "empty", "no-icon"])
def test_plan_round_trip(plan: Plan) -> None:
    text = plan_to_json(plan)
    text.encode("utf-8")  # writable to disk even with undecodable file names
    loaded = plan_from_json(text)
    assert loaded == plan  # dataclass equality also compares Path and bytes types
    assert type(loaded.source) is type(plan.source)
    assert json.loads(text)["schema"] == 1


def test_a_plan_from_before_phase_3_loads() -> None:
    data = json.loads(plan_to_json(_empty_plan()))
    for key in ("keep_installed", "old_launchers", "trash_old_launchers"):
        del data[key]
    assert plan_from_json(json.dumps(data)) == _empty_plan()


def test_merge_extra() -> None:
    extra = {"keep": 1, "seen": ["a"], "odd": "text"}
    merged = merge_extra(extra, {"seen": ["b", "a", "b"], "odd": ["x"], "new": 2})
    assert merged == {"keep": 1, "seen": ["a", "b"], "odd": ["x"], "new": 2}
    assert extra == {"keep": 1, "seen": ["a"], "odd": "text"}    # the input is not changed


def _record() -> Record:
    return Record(
        schema=1, id="obsidian", name="Obsidian", kind="archive", version=None,
        state="installed", installed_at="2026-12-24T17:40:12Z",
        source={"filename": "o.tar.gz", "sha256": "aa", "size": 5},
        paths=[RecordedPath("~/.local/opt/obsidian", "dir", None, True),
               RecordedPath("~/.local/share/applications/obsidian.desktop", "file", "bb")],
        replaced=["~/Desktop/obsidian.desktop"],
        user_overrides={"name": None, "icon": None, "extra_args": None},
        mime_types=["x-scheme-handler/obsidian"], extra={"program": "obsidian"})


def test_record_round_trip() -> None:
    record = _record()
    assert record_from_json(record_to_json(record)) == record


def test_record_json_has_the_documented_shape() -> None:
    data = record_to_dict(_record())
    assert list(data) == _fields(Record)
    assert data["paths"] == [
        {"path": "~/.local/opt/obsidian", "type": "dir", "marker": True},
        {"path": "~/.local/share/applications/obsidian.desktop", "type": "file",
         "sha256": "bb"}]


def test_loading_does_not_modify_the_input() -> None:
    data = record_to_dict(_record())
    copy = json.loads(json.dumps(data))
    record_from_dict(data)
    assert data == copy


@pytest.mark.parametrize("text", [
    "[]", "null", "{}", '{"schema": 2}', '{"schema": 1}',
    '{"schema": 1, "paths": [5]}', '{"schema": 1, "paths": null}', "not json",
])
def test_bad_json_is_a_value_error(text: str) -> None:
    for load in (record_from_json, plan_from_json):
        with pytest.raises(ValueError):
            load(text)


@pytest.mark.parametrize("path,short", [
    (HOME / ".local/opt/app", "~/.local/opt/app"),
    (HOME / "Desktop/a b.desktop", "~/Desktop/a b.desktop"),
    (Path("/home/someone-else/x"), "/home/someone-else/x"),
    (Path("/srv/data/x"), "/srv/data/x"),
    (HOME, str(HOME)),
])
def test_path_shortening(path: Path, short: str) -> None:
    assert shorten_path(path, HOME) == short
    assert expand_path(short, HOME) == path
