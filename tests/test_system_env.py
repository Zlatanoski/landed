"""The env argument of Runner.run."""

from __future__ import annotations

import json
import os
import sys

import pytest

from app_installer.system import RunError, SubprocessRunner
from conftest import FakeRunner

DUMP = [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"]


def _child_env(env: dict[str, str] | None) -> dict[str, str]:
    return json.loads(SubprocessRunner().run(DUMP, timeout=20, env=env).stdout)


def test_env_is_added_to_the_inherited_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INHERITED", "kept")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    before = dict(os.environ)
    child = _child_env({"LC_ALL": "C", "ADDED": "new"})
    assert (child["INHERITED"], child["LC_ALL"], child["ADDED"]) == ("kept", "C", "new")
    assert child["HOME"] == before["HOME"] and child["PATH"] == before["PATH"]
    assert dict(os.environ) == before


@pytest.mark.parametrize("env", [None, {}])
def test_without_env_the_child_inherits_everything(
        monkeypatch: pytest.MonkeyPatch, env: dict[str, str] | None) -> None:
    monkeypatch.setenv("INHERITED", "kept")
    assert _child_env(env)["INHERITED"] == "kept"


def test_an_impossible_env_is_a_run_error() -> None:
    with pytest.raises(RunError):
        _child_env({"A": "nul\0byte"})


def test_the_fake_runner_records_env(fake_runner: FakeRunner) -> None:
    env = {"LC_ALL": "C"}
    fake_runner.run(["tool"], timeout=1, env=env)
    fake_runner.run(["tool"], timeout=1)
    env["LC_ALL"] = "changed later"
    assert [c.env for c in fake_runner.calls] == [{"LC_ALL": "C"}, None]
