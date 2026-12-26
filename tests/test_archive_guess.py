"""Guessing name, program and icon from mirrored archive layouts.

The entries and read_member are fakes with the shapes of handlers/archive_io.py.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

import pytest

from app_installer.handlers import archive_guess
from app_installer.handlers.archive_guess import Guess, guess, strip_prefix
from app_installer.handlers.base import Cancelled
from builders import (AARCH64_APP, BLENDER, GHIDRA, INSTALLER_SCRIPT_ONLY, JETBRAINS,
                      POSTMAN, PNG_BYTES, SOURCE_TREE, SVG_BYTES, Entry, Layout, directory,
                      elf_file, file, hardlink, make_png, script_file, symlink, with_parents)


@dataclass
class FakeEntry:
    path: str
    type: str
    size: int
    mode: int
    target: str | None
    head: bytes | None


class Fake:
    """A layout as scan results plus read_member, recording every read."""

    def __init__(self, layout: Sequence[Entry], *, heads: bool = True) -> None:
        self.data = {e.path: e.data for e in layout}
        self.entries = [
            FakeEntry(e.path, e.kind, len(e.data), e.mode, e.target or None,
                      e.data[:64] if heads and e.kind == "file" else None)
            for e in with_parents(layout)
        ]
        self.reads: list[tuple[str, int]] = []

    def read(self, name: str, max_bytes: int) -> bytes:
        self.reads.append((name, max_bytes))
        return self.data[name][:max_bytes]

    def guess(self, archive_name: str = "download.tar.gz") -> Guess:
        return guess(self.entries, self.read, archive_name)


def run(layout: Sequence[Entry], archive_name: str = "download.tar.gz") -> Guess:
    return Fake(layout).guess(archive_name)


def codes(notices) -> list[str]:
    return [n.code for n in notices]


def scores(result: Guess) -> dict[str, int]:
    return {c.rel_path: c.score for c in result.candidates}


def entry_file(path: str = "app/app.desktop", **keys: str) -> Entry:
    lines = "".join(f"{key}={value}\n" for key, value in keys.items())
    return file(path, f"[Desktop Entry]\n{lines}".encode())


def manifest(content: object, path: str = "t/product-info.json") -> Entry:
    return file(path, json.dumps(content).encode())


# The real layouts

@pytest.mark.parametrize("heads", [True, False])
def test_jetbrains(heads):
    result = Fake(JETBRAINS, heads=heads).guess()
    assert result.program == "bin/idea"
    assert (result.icon_path, result.icon_ext) == ("bin/idea.svg", "svg")
    assert result.icon_bytes == SVG_BYTES
    assert (result.source_name, result.name, result.app_id) == (
        "IntelliJ IDEA", "IntelliJ IDEA", "intellij-idea")
    assert result.version == "2026.2.2"
    assert result.startup_wm_class == "jetbrains-idea"
    assert "bin/idea" in scores(result) and "bin/idea.sh" in scores(result)
    assert result.blockers == [] and result.warnings == []


@pytest.mark.parametrize("heads", [True, False])
def test_blender(heads):
    result = Fake(BLENDER, heads=heads).guess()
    assert result.program == "blender"
    assert result.icon_path == "blender.svg"
    assert (result.name, result.app_id, result.version) == ("Blender", "blender", "5.3.1")
    assert result.args == ["%f"]
    assert result.entry is not None and result.entry.generic_name == "3D modeler"
    assert result.startup_wm_class == "Blender"
    assert result.mime_types == ["application/x-blender"]
    assert result.candidates[0].rel_path == "blender"
    assert scores(result)["blender"] == 80 and scores(result)["blender-launcher"] == 35
    assert result.blockers == []


def test_blender_scoring_without_its_desktop_file():
    result = run([e for e in BLENDER if not e.path.endswith(".desktop")])
    assert result.program == "blender"
    assert result.name == "Blender"
    # A name that starts with the app's keeps those points: 25+20+10-40.
    assert scores(result)["blender-thumbnailer"] == 15
    assert scores(result)["lib/libcycles.so.5.3.1"] < 0
    # The two library links are one file with the library.
    assert [p for p in scores(result) if "libcycles" in p] == ["lib/libcycles.so.5.3.1"]


def test_postman():
    result = run(POSTMAN, "postman-linux-x64.tar.gz")
    assert result.program == "Postman"
    assert result.icon_path == "app/resources/app/assets/icon.png"
    assert result.icon_ext == "png" and result.icon_bytes == make_png(128)
    assert (result.name, result.app_id, result.version) == ("Postman", "postman", None)
    assert scores(result)["Postman"] == 80
    assert "app/Postman" not in scores(result)
    assert scores(result)["app/chrome-sandbox"] < 0
    assert result.blockers == []


def test_ghidra():
    result = run(GHIDRA)
    assert result.program == "ghidraRun"
    assert (result.name, result.app_id, result.version) == ("Ghidra", "ghidra", "12.1.4")
    assert scores(result) == {"ghidraRun": 50, "support/analyzeHeadless": 5,
                              "support/launch.sh": 5}
    assert result.icon_bytes is None and result.icon_path is None
    assert result.blockers == []


def test_two_equal_candidates_preselect_nothing():
    result = run([elf_file("t/one/tool"), elf_file("t/two/tool")])
    assert result.program is None
    assert sorted(scores(result)) == ["one/tool", "two/tool"]
    assert result.blockers == []


@pytest.mark.parametrize("other, selected", [
    # 50 against 50: too close. 55 against 35: clear.
    ([script_file("t/tool-a.sh"), script_file("t/tool-b")], None),
    ([elf_file("t/tool"), script_file("t/tool-launcher")], "tool"),
])
def test_close_threshold(other, selected):
    assert run(other).program == selected


def test_a_lead_of_exactly_15_is_not_close():
    # "tool" in the root: 50+20+5 = 75; "x/tool": 50+10 = 60.
    result = run([script_file("tool/tool"), elf_file("tool/x/tool")])
    assert [c.score for c in result.candidates] == [75, 60]
    assert result.program == "tool"


def test_a_lead_of_5_is_close():
    # 50+20+5 = 75 against 50+10+10 = 70.
    result = run([script_file("tool/tool"), elf_file("tool/bin/tool")])
    assert [c.score for c in result.candidates] == [75, 70]
    assert result.program is None


@pytest.mark.parametrize("name", ["uninstall", "update-helper", "libfoo.so",
                                  "x-thumbnailer", "x-system-info.sh", "go.bat"])
def test_deny_list(name):
    result = run([script_file("t/t"), script_file(f"t/{name}")])
    assert scores(result)[name] == 20 + 5 - 40


def test_programs_need_the_executable_bit_and_magic_and_depth_two():
    result = run([elf_file("t/noexec", mode=0o644), file("t/data", b"data", 0o755),
                  elf_file("t/a/b/deep"), script_file("t/run")])
    assert list(scores(result)) == ["run"]


def test_link_out_of_the_archive_is_not_a_candidate():
    result = run([elf_file("t/real"), symlink("t/abs", "/usr/bin/real"),
                  symlink("t/up", "../../real"), symlink("t/loop", "loop")])
    assert list(scores(result)) == ["real"]


# Blockers and warnings

@pytest.mark.parametrize("layout, code", [
    (SOURCE_TREE, "source-code"),
    (AARCH64_APP, "wrong-arch"),
    (INSTALLER_SCRIPT_ONLY, "installer-only"),
])
def test_blockers(layout: Layout, code: str):
    assert codes(run(layout).blockers) == [code]


def test_source_with_an_executable_configure_is_source_code():
    layout = [script_file("s/configure"), file("s/main.c", b"int main(){}")]
    assert codes(run(layout).blockers) == ["source-code"]


def test_a_makefile_next_to_a_program_is_not_source_code():
    result = run([file("t/Makefile", b"all:\n"), elf_file("t/t")])
    assert result.blockers == [] and result.program == "t"


def test_install_script_is_never_chosen():
    result = run([script_file("thing/install.sh"), elf_file("thing/bin/server")])
    assert result.program == "bin/server"
    assert result.blockers == []


def test_mixed_architectures_with_an_x86_64_program_are_fine():
    result = run([elf_file("t/t"), elf_file("t/helper", "aarch64")])
    assert result.program == "t" and result.blockers == []


def test_chosen_program_of_another_architecture_blocks():
    result = run([elf_file("t/t", "aarch64"), elf_file("t/x/helper")])
    assert result.program == "t"
    assert codes(result.blockers) == ["wrong-arch"]


def test_all_elf_candidates_foreign_blocks_without_a_choice():
    result = run([elf_file("t/a/x", "aarch64"), elf_file("t/b/x", "other")])
    assert result.program is None
    assert codes(result.blockers) == ["wrong-arch"]


def test_no_sandbox_warning():
    result = run([entry_file(Name="App", Exec="app --no-sandbox %U"), elf_file("app/app")])
    assert result.args == ["--no-sandbox", "%U"]
    assert codes(result.warnings) == ["no-sandbox-flag"]


# Manifest

LINUX = {"os": "Linux", "arch": "amd64"}


def test_manifest_picks_the_linux_x86_64_launch_entry():
    launch = [{"os": "macOS", "arch": "amd64", "launcherPath": "mac"},
              {"os": "Linux", "arch": "aarch64", "launcherPath": "arm"},
              {**LINUX, "launcherPath": "bin/right", "startupWmClass": "wm"}]
    result = run([manifest({"name": "T", "launch": launch}), elf_file("t/mac"),
                  elf_file("t/arm"), elf_file("t/bin/right")])
    assert result.program == "bin/right" and result.startup_wm_class == "wm"
    assert "bin/right" in scores(result)


def test_manifest_pick_beats_scores_and_may_be_deep():
    result = run([manifest({"launch": [{**LINUX, "launcherPath": "a/b/c"}]}),
                  elf_file("t/t"), elf_file("t/a/b/c")])
    assert result.program == "a/b/c"
    assert set(scores(result)) == {"t", "a/b/c"}


@pytest.mark.parametrize("launcher", [
    "/usr/bin/env", "../t/t", "missing", "lib", "outside", "", 5, None, ["t"], "t\0",
])
def test_unusable_launcher_path_falls_through(launcher):
    result = run([manifest({"launch": [{**LINUX, "launcherPath": launcher}]}),
                  elf_file("t/t"), directory("t/lib"), symlink("t/outside", "/bin/sh")])
    assert result.program == "t"
    assert list(scores(result)) == ["t"]


@pytest.mark.parametrize("content", [
    b"", b"nonsense", b"\xff\xfe", b"[1,2]", b'"text"', b"null", b"[" * 60000,
    b'{"a":' * 30000, b'{"name": 1, "version": {}, "launch": "x", "svgIconPath": []}',
    b'{"launch": [1, null, "x", {"os": 3}]}', b'{"name": "\\ud800\\u0000"}',
])
def test_hostile_manifest_never_raises(content):
    result = run([file("t/product-info.json", content), elf_file("t/t")])
    assert (result.program, result.name, result.app_id) == ("t", "T", "t")


def test_a_manifest_as_large_as_a_real_one_is_read():
    content = {"name": "Big", "modules": ["m" * 100] * 4000,
               "launch": [{**LINUX, "launcherPath": "go"}]}
    assert len(json.dumps(content)) > 400_000
    result = run([manifest(content), elf_file("t/go"), elf_file("t/t")])
    assert (result.name, result.program) == ("Big", "go")


def test_oversized_manifest_is_not_read():
    fake = Fake([manifest({"name": "Big", "x": "m" * (4 * 2**20)}), elf_file("t/t")])
    assert fake.guess().name == "T"
    assert fake.reads == []


def test_manifest_through_a_link_to_outside_is_not_read():
    result = run([symlink("t/product-info.json", "/etc/passwd"), elf_file("t/t")])
    assert result.program == "t"


# Desktop entries

@pytest.mark.parametrize("command", [
    "tool", "/opt/vendor/bin/tool", "bin/tool", "./bin/tool", "env A=1 /x/tool",
])
def test_exec_forms_are_matched(command):
    result = run([entry_file(Name="Vendor", Exec=f"{command} --flag"),
                  elf_file("app/bin/tool"), elf_file("app/vendor")])
    assert result.program == "bin/tool"
    assert result.args == ["--flag"]


@pytest.mark.parametrize("command", ["sh -c x", "../../bin/sh", "missing", "/usr/bin/nothing"])
def test_exec_that_names_nothing_falls_back_to_scoring(command):
    result = run([entry_file(Name="Vendor", Exec=command), elf_file("app/vendor")])
    assert result.program == "vendor"


def test_uninstaller_entry_is_ignored_and_a_resolving_entry_preferred():
    result = run([
        entry_file("app/a-uninstall.desktop", Name="Remove", Exec="tool --remove"),
        entry_file("app/b.desktop", Name="Broken", Exec="gone --broken"),
        entry_file("app/c.desktop", Name="Good", Exec="tool --good"),
        elf_file("app/tool"),
    ])
    assert (result.name, result.program, result.args) == ("Good", "tool", ["--good"])


def test_arguments_of_another_program_are_dropped():
    result = run([manifest({"launch": [{**LINUX, "launcherPath": "main"}]}),
                  entry_file("t/x.desktop", Name="X", Exec="other --no-sandbox"),
                  elf_file("t/main"), elf_file("t/other")])
    assert result.program == "main"
    assert result.args == [] and result.entry.args == [] and result.warnings == []


def test_oversized_desktop_file_and_one_too_deep_are_not_read():
    fake = Fake([file("t/big.desktop", b"[Desktop Entry]\nName=Big\n" + b"#" * 70_000),
                 entry_file("t/a/b/deep.desktop", Name="Deep"), elf_file("t/t")])
    assert fake.guess().name == "T"
    assert fake.reads == []


# Icons

def test_svg_preferred_then_largest_png_up_to_1024():
    base = [elf_file("t/t"), file("t/resources/icon.png", make_png(64)),
            file("t/assets/logo.png", make_png(256)), file("t/t.png", make_png(2048))]
    assert run(base).icon_path == "assets/logo.png"
    assert run([*base, file("t/share/icons/hicolor/scalable/apps/t.svg", SVG_BYTES)]
               ).icon_ext == "svg"


@pytest.mark.parametrize("path", [
    "t/node_modules/x/assets/icon.png", "t/assets/icon@2x.png", "t/assets/icon-sprite.png",
    "t/other/icon.png", "t/assets/random.png",
])
def test_skipped_icons(path):
    assert run([elf_file("t/t"), file(path, PNG_BYTES)]).icon_path is None


def test_oversized_icon_is_not_read():
    fake = Fake([elf_file("t/t"), file("t/icon.png", make_png() + bytes(5 * 2**20))])
    assert fake.guess().icon_path is None
    assert fake.reads == []


def test_unusable_manifest_icon_falls_back_and_only_one_icon_is_read():
    fake = Fake([manifest({"svgIconPath": "../x.svg"}), elf_file("t/t"),
                 file("t/icon.svg", SVG_BYTES), file("t/logo.png", PNG_BYTES)])
    assert fake.guess().icon_path == "icon.svg"
    assert [name for name, _ in fake.reads] == ["t/product-info.json", "t/icon.svg"]


def test_icon_link_is_read_through_its_target():
    fake = Fake([elf_file("t/t"), file("t/data/real.png", PNG_BYTES),
                 symlink("t/icon.png", "data/real.png")])
    result = fake.guess()
    assert (result.icon_path, result.icon_bytes) == ("icon.png", PNG_BYTES)
    assert fake.reads == [("t/data/real.png", 5 * 2**20)]


def test_icon_that_is_not_an_image_is_dropped():
    assert run([elf_file("t/t"), file("t/icon.png", b"<html>")]).icon_bytes is None


# Names, versions, the top folder

def test_strip_prefix():
    def prefix(*layout):
        return strip_prefix(Fake(list(layout)).entries)

    assert prefix(elf_file("top/a"), elf_file("top/b/c")) == "top/"
    assert prefix(directory("top")) == "top/"
    assert prefix(elf_file("tool")) == ""
    assert prefix(elf_file("top/a"), file("README")) == ""
    assert prefix(elf_file("a/x"), elf_file("b/x")) == ""
    assert prefix() == ""


def test_flat_archive_is_named_from_the_file():
    result = run([elf_file("my-tool")], "my-tool-2.4.1-linux-x86_64.tar.xz")
    assert (result.name, result.app_id, result.version) == ("My Tool", "my-tool", "2.4.1")
    assert result.program == "my-tool"


def test_single_top_level_file_is_not_stripped():
    result = run([elf_file("tool")], "tool.zip")
    assert result.program == "tool" and result.app_id == "tool"


def test_version_from_bundled_entry_beats_the_folder_name():
    result = run([entry_file("a-1.0/a.desktop", Name="A", **{"X-AppImage-Version": "9.9"}),
                  elf_file("a-1.0/a")])
    assert result.version == "9.9"


def test_hardlinked_program_counts_once():
    result = run([elf_file("t/t"), hardlink("t/bin/t", "t/t")])
    assert scores(result) == {"t": 80}


# Reading

def test_read_errors_are_not_raised_but_cancel_is():
    fake = Fake(JETBRAINS)

    def broken(name: str, limit: int) -> bytes:
        raise OSError("corrupt")

    result = guess(fake.entries, broken, "x.tar.gz")
    assert result.icon_bytes is None and result.blockers == []

    def cancelled(name: str, limit: int) -> bytes:
        raise Cancelled

    with pytest.raises(Cancelled):
        guess(fake.entries, cancelled, "x.tar.gz")


def test_only_the_small_files_are_read_when_heads_are_known():
    fake = Fake(BLENDER)
    fake.guess()
    assert [name.split("/")[1] for name, _ in fake.reads] == ["blender.desktop", "blender.svg"]


# Regressions on mirrored downloads

def test_a_desktop_file_with_a_shebang_is_not_a_program():
    # Tor Browser: the entry runs a shell, so it names no program.
    tor = (b"#!/usr/bin/env ./Browser/execdesktop\n[Desktop Entry]\nName=Tor Browser Setup\n"
           b"Exec=sh -c 'x'\n")
    result = run([file("tor-browser/start-tor-browser.desktop", tor, 0o755),
                  elf_file("tor-browser/Browser/firefox"),
                  script_file("tor-browser/Browser/start-tor-browser")])
    assert result.program is None
    assert sorted(scores(result)) == ["Browser/firefox", "Browser/start-tor-browser"]


@pytest.mark.parametrize("layout, code", [
    ([script_file("theme/install.sh"), script_file("theme/uninstall.sh")], ["installer-only"]),
    ([elf_file("synth/synth.so")], []),     # the handler then reports "no-program"
])
def test_only_denied_files_are_no_candidates(layout, code):
    result = run(layout)
    assert (result.program, result.candidates, codes(result.blockers)) == (None, [], code)


def test_a_denied_file_is_listed_but_not_preselected():
    result = run([script_file("t/uninstall"), script_file("t/x/y")])
    assert result.program == "x/y"
    assert sorted(scores(result)) == ["uninstall", "x/y"]


def test_an_app_named_like_a_denied_file_is_preselected():
    result = run([elf_file("updater/updater")])
    assert result.program == "updater" and result.blockers == []


def test_a_denied_program_named_by_the_vendor_is_kept():
    result = run([entry_file(Name="X", Exec="update-x"), elf_file("app/update-x")])
    assert result.program == "update-x"


@pytest.mark.parametrize("layout", [
    [file("cmake-4.1.0/CMakeLists.txt", b""), script_file("cmake-4.1.0/bootstrap"),
     script_file("cmake-4.1.0/configure")],
    [script_file("hello-2.12/configure"), file("hello-2.12/Makefile", b""),
     script_file("hello-2.12/build-aux/install-sh"), script_file("hello-2.12/build-aux/depcomp")],
])
def test_build_scripts_do_not_hide_source_code(layout):
    assert codes(run(layout).blockers) == ["source-code"]


@pytest.mark.parametrize("program", [
    script_file("neofetch/neofetch"), script_file("t/bin/run"), elf_file("t/tool"),
])
def test_a_release_with_a_makefile_is_not_source_code(program):
    assert run([program, file(program.path.split("/")[0] + "/Makefile", b"")]).blockers == []


@pytest.mark.parametrize("layout, program, icon", [
    ([elf_file("firefox/firefox"),
      file("firefox/browser/chrome/icons/default/default32.png", make_png(32)),
      file("firefox/browser/chrome/icons/default/default128.png", make_png(128))],
     "firefox", "browser/chrome/icons/default/default128.png"),
    ([elf_file("VSCode-linux-x64/code"), script_file("VSCode-linux-x64/bin/code"),
      file("VSCode-linux-x64/resources/app/resources/linux/code.png", make_png(512))],
     "code", "resources/app/resources/linux/code.png"),
])
def test_icons_of_firefox_and_vscode(layout, program, icon):
    result = run(layout)
    assert (result.program, result.icon_path) == (program, icon)


@pytest.mark.parametrize("archive_name, version", [
    ("tsetup.6.3.10.tar.xz", "6.3.10"),
    ("glibc.2.17-app-3.4.5.tar.xz", "3.4.5"),
])
def test_version_after_a_dot(archive_name, version):
    assert run([elf_file("Telegram/Telegram")], archive_name).version == version


@pytest.mark.parametrize("command, mime", [
    ('bash -c "zotero -url %U"', []),
    ("zotero --literal=%%U", []),
    ("zotero", []),
    ("zotero -url %U", ["text/x-bibtex"]),
])
def test_file_types_need_a_field_code(command, mime):
    result = run([entry_file(Name="Zotero", Exec=command, MimeType="text/x-bibtex;"),
                  elf_file("app/zotero")])
    assert result.mime_types == mime


def nvim_entry(folder: str, name: str = "nvim", command: str = "nvim %F") -> Entry:
    return entry_file(f"n/{folder}/{name}.desktop", Name="Neovim", Exec=command,
                      Terminal="true")


@pytest.mark.parametrize("folder", ["share/applications", "usr/share/applications"])
def test_the_single_entry_in_share_applications_is_used(folder):
    result = run([nvim_entry(folder), elf_file("n/bin/nvim"), file("n/README", b"")])
    assert (result.program, result.name, result.args) == ("bin/nvim", "Neovim", ["%F"])
    assert result.entry is not None and result.entry.terminal


@pytest.mark.parametrize("entries", [
    [nvim_entry("share/applications"), nvim_entry("share/applications", "app-settings")],
    [nvim_entry("share/applications", command="gone")],
    [nvim_entry("share/other")],
])
def test_other_deep_entries_are_not_used(entries):
    result = run([*entries, elf_file("n/bin/nvim"), file("n/README", b"")])
    assert result.entry is None and result.program == "bin/nvim"


def test_a_shallow_entry_beats_share_applications():
    result = run([entry_file("n/a.desktop", Name="Shallow", Exec="nvim"),
                  nvim_entry("share/applications"), elf_file("n/bin/nvim")])
    assert result.name == "Shallow"


@pytest.mark.parametrize("folder, name", [
    ("neofetch-master", "neofetch"), ("neofetch-main", "neofetch"),
    ("my_tool-1.0", "my_tool"), ("my.tool", "my.tool.sh"),
    ("neofetch-develop", "neofetch"), ("neofetch-7.2.0-rc1", "neofetch"),
    ("neofetch-" + "0a1b" * 10, "neofetch"),
])
def test_a_program_named_like_the_app_id_is_not_source_code(folder, name):
    result = run([script_file(f"{folder}/{name}"), file(f"{folder}/Makefile", b"")])
    assert (result.program, result.blockers) == (name, [])


@pytest.mark.parametrize("folder", ["update_manager-2.0", "update_manager-master"])
def test_a_lone_program_named_like_a_denied_file(folder):
    result = run([elf_file(f"{folder}/update_manager"), file(f"{folder}/LICENSE", b"")])
    assert (result.program, result.blockers) == ("update_manager", [])


@pytest.mark.parametrize("layout, program, icon", [
    ([elf_file("thunderbird/thunderbird"),
      file("thunderbird/chrome/icons/default/default128.png", make_png(128)),
      file("thunderbird/chrome/icons/default/default256.png", make_png(256))],
     "thunderbird", "chrome/icons/default/default256.png"),
    ([elf_file("VSCode-linux-x64/code"), script_file("VSCode-linux-x64/bin/code"),
      elf_file("VSCode-linux-x64/bin/code-tunnel"),
      file("VSCode-linux-x64/resources/app/resources/linux/code.png", make_png(512))],
     None, "resources/app/resources/linux/code.png"),
])
def test_icons_of_thunderbird_and_the_full_vscode(layout, program, icon):
    result = run(layout)
    assert (result.program, result.icon_path) == (program, icon)


def test_each_link_chain_is_walked_once(monkeypatch):
    walked = []
    follow = archive_guess._Tree._follow

    def counted(tree, path):
        walked.append(path)
        return follow(tree, path)

    monkeypatch.setattr(archive_guess._Tree, "_follow", counted)
    run([elf_file("t/tool"), symlink("t/icon.png", "real.png"),
         file("t/real.png", make_png(64))])
    assert len(walked) == len(set(walked))


def test_files_in_real_folders_are_resolved_without_a_walk(monkeypatch):
    monkeypatch.setattr(archive_guess._Tree, "_follow", lambda self, path: "walked")
    layout = [file("t/real/a", b""), file("t/link/b", b""), file("t/c", b"")]
    link = FakeEntry("t/link", "symlink", 0, 0o777, "real", None)
    tree = archive_guess._Tree([*Fake(layout).entries, link], lambda *args: b"")
    assert tree.resolve("real/a") == "real/a" and tree.resolve("c") == "c"
    assert tree.resolve("link/b") == tree.resolve("link") == "walked"


# Icons that need converting

OTHER = b"\0\0\1\0good"     # recognised as an ICO
BROKEN = b"\0\0\1\0broken"


def converted(layout: Sequence[Entry], archive_name: str = "t.zip") -> Guess:
    fake = Fake(layout)
    return guess(fake.entries, fake.read, archive_name,
                 lambda data: (PNG_BYTES, "png") if data == OTHER else None)


def test_an_ico_named_after_the_app_is_converted():
    result = converted([script_file("weka-3-8-7/weka.sh"), file("weka-3-8-7/weka.gif", OTHER),
                        file("weka-3-8-7/weka.ico", OTHER)])
    assert (result.icon_path, result.icon_bytes, result.icon_ext) == (
        "weka.ico", PNG_BYTES, "png")


@pytest.mark.parametrize("name", ["icon.webp", "Logo.JPEG", "t.icns", "assets/icon.xpm"])
def test_other_suffixes_are_found(name):
    assert converted([elf_file("t/t"), file(f"t/{name}", OTHER)]).icon_path == name


def test_a_png_wins_over_what_needs_converting():
    result = converted([elf_file("t/t"), file("t/icon.icns", OTHER),
                        file("t/logo.png", PNG_BYTES)])
    assert result.icon_path == "logo.png"


def test_the_next_icon_is_tried_when_one_cannot_be_converted():
    result = converted([elf_file("t/t"), file("t/t.icns", BROKEN),
                        file("t/t.ico", OTHER)])
    assert result.icon_path == "t.ico"


@pytest.mark.parametrize("value", ["tool", "tool.xpm", "tool.ico"])
def test_a_bundled_entry_can_name_an_ico(value):
    result = converted([elf_file("t/t"), entry_file("t/t.desktop", Name="T", Exec="t", Icon=value),
                        file("t/pics/tool.ico", OTHER)])
    assert result.icon_path == "pics/tool.ico"


def test_a_png_wins_over_an_ico_that_the_entry_names():
    result = converted([elf_file("t/t"), entry_file("t/t.desktop", Name="T", Exec="t", Icon="tool"),
                        file("t/tool.ico", OTHER), file("t/icon.png", PNG_BYTES)])
    assert result.icon_path == "icon.png"


def test_a_misnamed_image_is_used_only_without_a_real_png():
    jpeg = b"\xff\xd8\xffx"
    layout = [elf_file("t/t"), file("t/icon.png", jpeg + bytes(1000))]
    fake = Fake(layout)
    result = guess(fake.entries, fake.read, "t.zip", lambda data: (PNG_BYTES, "png"))
    assert (result.icon_path, result.icon_bytes) == ("icon.png", PNG_BYTES)
    assert converted([*layout, file("t/logo.png", PNG_BYTES)]).icon_path == "logo.png"


def test_an_icon_name_may_end_like_an_image():
    result = run([elf_file("t/t"), entry_file("t/t.desktop", Name="T", Exec="t", Icon="foo.gif"),
                  file("t/x/foo.gif.png", PNG_BYTES)])
    assert result.icon_path == "x/foo.gif.png"


def test_conversions_are_limited():
    tries = []
    fake = Fake([elf_file("t/t"), *(file(f"t/{stem}.{ext}", OTHER) for stem in ("t", "icon")
                                    for ext in ("ico", "icns", "bmp", "xpm"))])
    assert guess(fake.entries, fake.read, "t.zip", tries.append).icon_path is None
    assert len(tries) == 3


@pytest.mark.parametrize("extra", [("foo.svg", b"junk"), ("foo.png", make_png(512))])
def test_a_literal_icon_name_comes_first(extra):
    result = converted([elf_file("t/t"), entry_file("t/t.desktop", Name="T", Exec="t", Icon="foo.gif"),
                        file(f"t/{extra[0]}", extra[1]), file("t/foo.gif.png", PNG_BYTES)])
    assert result.icon_path == "foo.gif.png"


def test_files_that_are_no_images_do_not_use_up_the_tries():
    junk = [file(f"t/t.{ext}", b"junk") for ext in ("svgz", "icns", "ico")]
    assert converted([elf_file("t/t"), *junk, file("t/t.webp", OTHER)]).icon_path == "t.webp"


def test_the_icon_of_the_entry_is_converted_before_a_misnamed_one():
    result = converted([elf_file("t/t"), entry_file("t/t.desktop", Name="T", Exec="t", Icon="foo"),
                        file("t/foo.ico", OTHER), file("t/resources/icon.png", OTHER)])
    assert result.icon_path == "foo.ico"


def test_an_oversized_png_is_refused_under_any_name():
    result = converted([elf_file("t/t"), file("t/t.ico", make_png(1100)), file("t/t.xpm", OTHER)])
    assert result.icon_path == "t.xpm"


# Versions and command-line tools

@pytest.mark.parametrize("archive_name, version", [
    ("weka-3-8-7.zip", "3.8.7"),
    ("weka-3-8.zip", None),
    ("app-1.2-beta3.tar.gz", "1.2-beta3"),
    ("app.tar.gz", None),
])
def test_version_forms_in_archive_names(archive_name, version):
    assert run([elf_file("app")], archive_name).version == version


@pytest.mark.parametrize("path, data, version", [
    ("t/application.ini", b"[App]\nVersion=140.1\n", "140.1"),
    ("t/resources/app/package.json", b'{"version": "1.90.2"}', "1.90.2"),
    ("t/README.md", b"t version 9.0", None),
    ("t/package.json", b'{"version": "9.0"}', None),
    ("t/application.ini", b"[App]\nVersion=1.0\n" + b"#" * 2**20, None),
])
def test_version_from_the_vendors_files(path, data, version):
    layout = [elf_file("t/t"), file(path, data)]
    assert run(layout).version == version


def test_version_beside_a_program_deeper_down():
    layout = [elf_file("t/app/T"), symlink("t/T", "app/T"),
              file("t/app/resources/app/package.json", b'{"version": "11.2"}')]
    assert run(layout).version == "11.2"


def test_the_names_come_before_the_vendors_files():
    layout = [elf_file("t-2.5/t"), file("t-2.5/application.ini", b"[App]\nVersion=9.0\n")]
    assert run(layout).version == "2.5"


@pytest.mark.parametrize("extra, expected", [
    ([], True),
    ([file("t/README.md", b"x")], True),
    ([file("t/t.png", PNG_BYTES)], False),
    ([entry_file("t/t.desktop", Name="T", Exec="t")], False),
    ([entry_file("t/a/b/c/d/t.desktop", Name="T", Exec="t")], False),
    ([manifest({"name": "T"})], False),
    ([manifest(["broken"])], False),
])
def test_command_line_tool(extra, expected):
    assert run([elf_file("t/t"), *extra]).command_line is expected


def test_graphical_apps_are_no_command_line_tools():
    assert not any(run(layout).command_line for layout in (JETBRAINS, BLENDER, POSTMAN))


def test_the_file_name_of_the_launcher() -> None:
    assert run(BLENDER).launcher_name == "blender.desktop"
    assert run(POSTMAN).launcher_name == run(JETBRAINS).launcher_name == ""


@pytest.mark.parametrize("name", ["De\u202emo\u200b", "De\u2028mo", "\ufeff Demo"])
def test_invisible_characters_are_removed_from_the_name(name: str) -> None:
    manifest = file("demo/product-info.json", json.dumps({"name": name}).encode())
    assert run([manifest, elf_file("demo/demo")]).name == "Demo"


def test_invisible_characters_are_removed_from_a_folder_name() -> None:
    assert run([elf_file("De\u202emo\u200b/demo")]).name == "Demo"


def test_a_shortened_name_has_no_space_at_its_end() -> None:
    manifest = file("demo/product-info.json", json.dumps({"name": "x" * 99 + " y"}).encode())
    assert run([manifest, elf_file("demo/demo")]).name == "x" * 99
