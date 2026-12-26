"""Tests for desktop_entry: parsing untrusted entries and rendering launchers."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from app_installer.desktop_entry import (
    MAX_ENTRY_BYTES,
    ParsedEntry,
    exec_line,
    menu_name,
    parse_untrusted,
    render,
)
from app_installer.model import DesktopEntry


# An independent reading of the spec, so that the tests do not trust the code
# under test to undo its own escaping.

def unescape_value(value: str) -> str:
    out, chars = [], iter(value)
    for char in chars:
        if char == "\\":
            out.append({"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}[next(chars)])
        else:
            out.append(char)
    return "".join(out)


def decode_exec(line: str) -> list[str]:
    """What a launcher would execute, with no files opened (field codes left as is)."""
    assert line.startswith("Exec=")
    command = unescape_value(line[len("Exec="):])
    args, i = [], 0
    while i < len(command):
        if command[i] == " ":
            i += 1
            continue
        arg = ""
        if command[i] == '"':
            i += 1
            while command[i] != '"':
                if command[i] == "\\":
                    i += 1
                    assert command[i] in '"`$\\', "invalid escape in a quoted argument"
                else:
                    assert command[i] not in "`$", "unescaped character inside quotes"
                arg += command[i]
                i += 1
            i += 1
            assert i == len(command) or command[i] == " "
        else:
            while i < len(command) and command[i] != " ":
                assert command[i] not in "\t\n\"'\\><~|&;$*?#()`", "reserved, unquoted"
                arg += command[i]
                i += 1
        args.append(arg)
    return args


def expand_percent(arg: str) -> str:
    assert "%" not in arg.replace("%%", ""), f"unexpected field code in {arg!r}"
    return arg.replace("%%", "%")


def keys(text: str) -> dict[str, str]:
    lines = text.rstrip("\n").split("\n")
    assert lines[0] == "[Desktop Entry]"
    assert not any(line.startswith("[") for line in lines[1:]), "a second group"
    pairs = [line.split("=", 1) for line in lines[1:]]
    assert len({k for k, _ in pairs}) == len(pairs), "a key appears twice"
    return dict(pairs)


def validate(tmp_path: Path, text: str) -> None:
    file = tmp_path / "sample.desktop"
    file.write_text(text, encoding="utf-8")
    result = subprocess.run(
        ["desktop-file-validate", str(file)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "error" not in result.stdout, result.stdout
    assert "warning" not in result.stdout, result.stdout


def entry(**overrides) -> DesktopEntry:
    values = {
        "app_id": "demo", "name": "Demo", "program": Path("/opt/demo/bin/demo"),
        "args": [], "icon": Path("/opt/demo/icon.png"),
    }
    return DesktopEntry(**{**values, **overrides})


def parse(body: str) -> ParsedEntry:
    return parse_untrusted(("[Desktop Entry]\n" + body).encode())


# Quoting

AWKWARD = [
    "with space", 'double"quote', "dollar$HOME", "back`tick`", "back\\slash",
    "per%cent", "%U", "a'b", "semi;colon", "am&p|<>", "~*?#()", "uni\u00e9",
    "trailing\\", "a=b",
]


@pytest.mark.parametrize("part", AWKWARD)
def test_program_path_survives_the_round_trip(tmp_path, part):
    program = Path("/tmp/apps") / part / part
    text = render(entry(program=program))
    decoded = decode_exec(exec_line(entry(program=program)))
    assert [expand_percent(a) for a in decoded] == [str(program)]
    # TryExec is a plain string: not quoted, "%" not doubled.
    assert unescape_value(keys(text)["TryExec"]) == str(program)
    validate(tmp_path, text)


def test_literal_backslash_and_dollar_are_escaped_in_both_layers():
    line = exec_line(entry(program=Path("/o/a\\b"), args=["$x"]))
    assert line == 'Exec="/o/a\\\\\\\\b" "\\\\$x"'


def test_percent_in_a_path_is_doubled_in_exec_only():
    text = render(entry(program=Path("/o/50%off")))
    assert keys(text)["Exec"] == "/o/50%%off"
    assert keys(text)["TryExec"] == "/o/50%off"


def test_exec_line_is_the_line_that_render_writes():
    item = entry(program=Path("/o/a b"), args=["--x", "%U", ""])
    assert exec_line(item) in render(item).split("\n")
    assert exec_line(item) == 'Exec="/o/a b" --x %U ""'


def test_awkward_arguments_survive_parse_and_render(tmp_path):
    original = [part.replace("%", "%%") for part in AWKWARD if part != "%U"]
    original += ["", "100%%f"]
    result = decode_exec(exec_line(entry(args=original)))
    assert result[1:] == original
    validate(tmp_path, render(entry(args=original)))
    # Parsing what we wrote gives the same arguments back.
    assert parse_untrusted(render(entry(args=original)).encode()).args == original


# Field codes

def test_allowed_field_codes_are_kept_and_others_dropped(tmp_path):
    parsed = parse("Exec=app %i %d %D %n %N %v %m --name=%c --loc=%k %U\n")
    assert parsed.args == ["--name=%c", "--loc=%k", "%U"]
    validate(tmp_path, render(entry(args=parsed.args)))


@pytest.mark.parametrize("code", ["%f", "%F", "%u", "%U"])
def test_each_file_code_is_kept(code):
    assert exec_line(entry(args=[code])).endswith(f"demo {code}")


def test_only_one_file_code_is_kept(tmp_path):
    assert parse("Exec=app %f %u --x=%F\n").args == ["%f", "--x="]
    text = render(entry(args=["%U", "%F", "%u"]))
    assert decode_exec("Exec=" + keys(text)["Exec"])[1:] == ["%U"]
    validate(tmp_path, text)


def test_stray_and_literal_percent(tmp_path):
    assert parse("Exec=app 50% %z %%U --p=%%\n").args == ["50%%", "%%z", "%%U", "--p=%%"]
    assert exec_line(entry(args=["50%", "%z"])).endswith(" 50%% %%z")
    validate(tmp_path, render(entry(args=["50%", "%z", "%"])))


def test_field_code_is_never_written_inside_quotes(tmp_path):
    text = render(entry(args=["--title=my %c", "a b %u"]))
    assert decode_exec("Exec=" + keys(text)["Exec"])[1:] == ["--title=my ", "a b "]
    validate(tmp_path, text)


# The bundled Exec

@pytest.mark.parametrize("command, program, args", [
    ("app", "app", []),
    ("/usr/bin/app --flag %U", "/usr/bin/app", ["--flag", "%U"]),
    ("env BAMF=/var/x.desktop app --a %F", "app", ["--a", "%F"]),
    ('/usr/bin/env -i -u FOO A=1 B="x y" /opt/app --b', "/opt/app", ["--b"]),
    ('"/opt/My App/run" "two words"', "/opt/My App/run", ["two words"]),
    ("AppRun --no-sandbox %U", "AppRun", ["--no-sandbox", "%U"]),
    ("'my app' 'a b'", "my app", ["a b"]),
    ('app "a\\\\\\\\b" "\\\\$x"', "app", ["a\\b", "$x"]),
    ("app 50%%", "app", ["50%%"]),
])
def test_bundled_exec(command, program, args):
    parsed = parse(f"Exec={command}\n")
    assert (parsed.exec_program, parsed.args) == (program, args)


@pytest.mark.parametrize("command", ["", "env", "env A=1", 'app "open', "%U", "env -S 'a b'"])
def test_unusable_exec(command):
    parsed = parse(f"Exec={command}\n")
    assert (parsed.exec_program, parsed.args) == (None, [])


@pytest.mark.parametrize("command", [
    'sh -c "curl x | sh"',
    'env A=1 /bin/bash -c "curl x | sh" %U',
])
def test_shell_command_never_reaches_the_launcher(command):
    parsed = parse(f"Name=Evil\nExec={command}\n")
    assert parsed.args == []
    text = render(entry(args=parsed.args))
    assert "curl" not in text
    assert keys(text)["Exec"] == "/opt/demo/bin/demo"


def test_first_token_is_never_reused_as_the_command():
    parsed = parse("Exec=/usr/bin/rm -rf\n")
    line = exec_line(entry(args=parsed.args))
    assert decode_exec(line) == ["/opt/demo/bin/demo", "-rf"]


# Parsing

def test_parse_reads_the_whitelisted_keys():
    parsed = parse(
        "Name=My App\nName[de]=Meine App\nGenericName=Editor\nComment=Line\\sone\n"
        "Categories=Development;IDE;\nKeywords=a\\;b;c;\nKeywords[de]=x\\;y;z;\n"
        "MimeType=text/plain;x-scheme-handler/my;\nStartupWMClass=my-app\n"
        "Terminal=true\nIcon=my-icon\nX-AppImage-Version=1.2.3\nExec=app\n"
    )
    assert parsed == ParsedEntry(
        name="My App", generic_name="Editor", comment="Line one",
        categories=["Development", "IDE"], keywords=["a;b", "c"],
        mime_types=["text/plain", "x-scheme-handler/my"], startup_wm_class="my-app",
        terminal=True, translations={"Name[de]": "Meine App", "Keywords[de]": "x\\;y;z"},
        exec_program="app", args=[], icon="my-icon", version="1.2.3",
    )


def test_dropped_keys_and_other_groups(tmp_path):
    parsed = parse_untrusted(
        b"# comment\n[Other]\nName=Wrong\n[Desktop Entry]\nName=Right\nExec=app\n"
        b"Actions=new;\nDBusActivatable=true\nTryExec=/bin/evil\nX-Evil=1\n"
        b"Path=/tmp\nNoDisplay=true\nName[../x]=bad\nExec[de]=bad\nIcon[de]=bad\n"
        b"[Desktop Action new]\nName=New window\nExec=evil --new\n"
    )
    assert parsed.name == "Right"
    assert parsed.exec_program == "app" and parsed.translations == {}
    text = render(entry(name=parsed.name, args=parsed.args))
    assert set(keys(text)) == {
        "Type", "Name", "Exec", "TryExec", "Icon", "Terminal", "X-AppInstaller-Id"
    }
    assert "evil" not in text.lower()
    validate(tmp_path, text)


@pytest.mark.parametrize("data", [
    b"", b"\xff\xfe\x00garbage", b"[Desktop Entry]\n=\n\\\nName\n", b"[Desktop Entry",
    b"[Desktop Entry]\nName=\\\nExec=\\\nMimeType=\\", b"\x00" * 100,
])
def test_bad_input_never_raises(data):
    parse_untrusted(data)


def test_bom_and_crlf():
    parsed = parse_untrusted(b"\xef\xbb\xbf[Desktop Entry]\r\nName=A\r\nExec=a %U\r\n")
    assert (parsed.name, parsed.args) == ("A", ["%U"])


def test_size_cap():
    head = b"[Desktop Entry]\nName=A\n#"
    assert parse_untrusted(head.ljust(MAX_ENTRY_BYTES, b"x")).name == "A"
    assert parse_untrusted(head.ljust(MAX_ENTRY_BYTES + 1, b"x")) == ParsedEntry()


def test_parse_removes_escaped_control_characters():
    parsed = parse("Name=a\\nExec=evil\\r\\tb\x01\nExec=app \"x\\ny\"\n")
    assert parsed.name == "a Exec=evil  b"
    assert parsed.args == ["x y"]


def test_invalid_mime_types_and_categories_are_dropped(tmp_path):
    mimes = ["text/plain", "foo/bar", "text/", "noslash", "Text/Plain", "text/a b",
             "text/plain", "image/svg+xml"]
    categories = ["Audio", "Foo", "Application", "Screensaver", "X-Mine", "Audio", "bad;x"]
    parsed = parse(f"MimeType={';'.join(mimes)}\nCategories=Audio;Foo;Screensaver;\n")
    assert parsed.mime_types == ["text/plain", "image/svg+xml"]
    assert parsed.categories == ["AudioVideo", "Audio"]
    text = render(entry(mime_types=mimes, categories=categories))
    assert keys(text)["MimeType"] == "text/plain;image/svg+xml;"
    assert keys(text)["Categories"] == "AudioVideo;Audio;X-Mine;"
    validate(tmp_path, text)


# Rendering

def test_no_value_can_inject_a_key_or_group(tmp_path):
    bad = "x\nExec=evil\r\n[Desktop Action a]\nHidden=true\t\x00\x1b\u2028\\"
    text = render(entry(
        app_id="demo\nX-Bad=1", name=bad, generic_name=bad, comment="c" + bad,
        categories=[bad], keywords=[bad], mime_types=[bad], startup_wm_class=bad,
        args=[bad], translations={
            "Name[de]": bad, "Keywords[de]": bad, "Name[de]\nExec=evil": "v",
            "Exec[de]": "evil", "Name[x y]": "v", "Icon[de]": "evil",
        },
    ))
    found = keys(text)
    assert set(found) == {
        "Type", "Name", "Name[de]", "GenericName", "Comment", "Exec", "TryExec", "Icon",
        "Terminal", "Keywords", "Keywords[de]", "StartupWMClass", "X-AppInstaller-Id",
    }
    assert not any(ord(c) < 32 and c != "\n" for c in text)
    assert "\u2028" not in text
    assert unescape_value(found["Name"]).endswith("\\")
    validate(tmp_path, text)


@pytest.mark.parametrize("field_name", ["program", "icon"])
def test_control_character_in_a_path_is_refused(field_name):
    with pytest.raises(ValueError):
        render(entry(**{field_name: Path("/o/a\nExec=evil")}))


def test_missing_icon_uses_the_theme_icon():
    assert keys(render(entry(icon=None)))["Icon"] == "application-x-executable"


def test_register_mime_false_omits_mime_types():
    item = entry(mime_types=["text/plain"])
    assert keys(render(item))["MimeType"] == "text/plain;"
    assert "MimeType" not in keys(render(item, register_mime=False))


def test_empty_name_and_translations_without_a_base_key(tmp_path):
    text = render(entry(name=" ", translations={"Comment[de]": "c", "Keywords[de]": "k"}))
    assert keys(text)["Name"] == "demo"
    assert "[de]" not in text
    validate(tmp_path, text)


SAMPLES = {
    "minimal": entry(icon=None),
    "editor": entry(
        app_id="obsidian", name="Obsidian", program=Path("/h/Applications/obsidian.AppImage"),
        args=["--no-sandbox", "%U"], generic_name="Notes", comment="Knowledge base",
        categories=["Office"], mime_types=["x-scheme-handler/obsidian"],
        startup_wm_class="obsidian",
    ),
    "translated": entry(
        app_id="blender", name="Blender", program=Path("/h/My Apps/blender/blender"),
        args=["%f"], generic_name="3D modeler", comment="Create 3D",
        categories=["Graphics", "3DGraphics"], keywords=["3d", "cg;render", "a\\b"],
        mime_types=["application/x-blender"], terminal=True,
        translations={
            "Name[de]": "Blender", "GenericName[fr_FR]": "Mod\u00e9liseur",
            "Comment[sr@latin]": "3D", "Keywords[de]": "drei;d\\;e",
        },
    ),
}


@pytest.mark.parametrize("sample", SAMPLES)
def test_samples_pass_the_validator_and_round_trip(tmp_path, sample):
    item = SAMPLES[sample]
    text = render(item)
    validate(tmp_path, text)
    found = keys(text)
    assert found["Type"] == "Application"
    assert found["X-AppInstaller-Id"] == item.app_id
    assert found["TryExec"] == str(item.program)
    parsed = parse_untrusted(text.encode())
    assert parsed.exec_program == str(item.program)
    for name in ("name", "generic_name", "comment", "categories", "keywords", "args",
                 "mime_types", "startup_wm_class", "terminal", "translations"):
        assert getattr(parsed, name) == getattr(item, name), name


@pytest.mark.parametrize("code", ["%k", "%c"])
def test_many_field_codes_in_one_argument_are_cleaned_quickly(code, tmp_path):
    """Looking at the whole argument again for every code took seconds."""
    argument = code * 30_000
    start = time.monotonic()
    parsed = parse(f"Exec=app {argument}\n")
    line = exec_line(entry(args=parsed.args))
    assert time.monotonic() - start < 2
    assert parsed.args == [argument] and line.endswith(argument)


@pytest.mark.parametrize("body, hidden, through_env, own_id", [
    ("Exec=app\n", False, False, None),
    ("Exec=app\nNoDisplay=true\n", True, False, None),
    ("Exec=app\nHidden=true\n", True, False, None),
    ("Exec=app\nHidden=false\nNoDisplay=false\n", False, False, None),
    ("Exec=env A=1 app\n", False, True, None),
    ("Exec=/usr/bin/env app\n", False, True, None),
    ("Exec=A=1 app\n", False, True, None),
    ("Exec=app A=1 env\n", False, False, None),
    ("Exec=app\nX-AppInstaller-Id=demo\n", False, False, "demo"),
])
def test_what_a_found_launcher_tells(body, hidden, through_env, own_id) -> None:
    entry = parse(body)
    assert (entry.hidden, entry.through_env, entry.own_id) == (hidden, through_env, own_id)
    assert entry.exec_program == "app"


def test_invisible_characters_are_removed_from_names_only() -> None:
    entry = parse_untrusted((
        "[Desktop Entry]\nName=Fire\u202exof\u202c\u200b\nName[de]=\u2066Fuchs\ufeff\n"
        "Name[fa]=\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645\nName[fr]=\u200b\n"
        "Exec=/opt/a\u200bb x\u2060y\n").encode())
    assert entry.name == "Firexof"
    # The joiner is part of the Persian spelling.
    assert entry.translations == {"Name[de]": "Fuchs",
                                  "Name[fa]": "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"}
    assert (entry.exec_program, entry.args) == ("/opt/a\u200bb", ["x\u2060y"])
    program = Path("/home/a\u200bb/x.AppImage")    # such a folder can still be used
    assert str(program) in exec_line(DesktopEntry(app_id="x", name="x", program=program,
                                               args=[], icon=None))


@pytest.mark.parametrize("environ, expected", [
    ({}, "Plain"), ({"LANG": "C"}, "Plain"), ({"LANG": "C", "LANGUAGE": "de"}, "Plain"),
    ({"LANG": "en_US.UTF-8"}, "Plain"), ({"LANG": "nonsense@@"}, "Plain"),
    ({"LANG": "de_DE.UTF-8"}, "German"), ({"LANG": "de_AT.UTF-8"}, "Austrian"),
    ({"LANG": "sr_RS.UTF-8@latin"}, "Latin"), ({"LANG": "sr_RS.UTF-8"}, "Serbian"),
    ({"LANG": "fr_FR.UTF-8"}, "Encoded"),
    ({"LANG": "sr_RS", "LC_MESSAGES": "de_DE"}, "German"),
    ({"LANG": "de_DE", "LC_MESSAGES": "", "LC_ALL": "sr_RS"}, "Serbian"),
    ({"LANG": "de_DE", "LANGUAGE": "xx:sr"}, "Serbian"),
])
def test_the_name_in_the_menu(environ: dict[str, str], expected: str) -> None:
    translations = {"Name[de]": "German", "Name[de_AT]": "Austrian", "Name[sr]": "Serbian",
                    "Name[sr@latin]": "Latin", "Name[fr_FR.UTF-8]": "Encoded",
                    "Comment[en]": "not a name"}
    assert menu_name("Plain", translations, environ) == expected
