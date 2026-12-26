"""Read bundled desktop entries as untrusted data and write our own launchers.

Args, as in ParsedEntry.args and DesktopEntry.args, have the Exec quoting removed
but keep the percent encoding: "%U" is a field code and "%%" a literal percent.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app_installer.model import DesktopEntry

MAX_ENTRY_BYTES = 64 * 1024

_GROUP = "[Desktop Entry]"
_FALLBACK_ICON = "application-x-executable"

_TRANSLATION_KEY = re.compile(
    r"(Name|GenericName|Comment|Keywords)"
    r"\[[a-z]{2,3}(_([A-Z]{2}|[0-9]{3}))?(\.[A-Za-z0-9-]+)?(@[A-Za-z0-9]+)?\]"
)

# Media types that desktop-file-validate accepts and that still make sense.
_MIME_TYPE = re.compile(
    r"(application|audio|chemical|font|image|inode|message|model|multipart|text|video"
    r"|x-content|x-scheme-handler)/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"
)

# Registered main and additional categories. The reserved ones (Screensaver,
# TrayIcon, Applet, Shell) are left out: they are only valid with OnlyShowIn.
_CATEGORIES = frozenset("""
AudioVideo Audio Video Development Education Game Graphics Network Office Science
Settings System Utility Building Debugger IDE GUIDesigner Profiling RevisionControl
Translation Calendar ContactManagement Database Dictionary Chart Email Finance
FlowChart PDA ProjectManagement Presentation Spreadsheet WordProcessor 2DGraphics
VectorGraphics RasterGraphics 3DGraphics Scanning OCR Photography Publishing Viewer
TextTools DesktopSettings HardwareSettings Printing PackageManager Dialup
InstantMessaging Chat IRCClient Feed FileTransfer HamRadio News P2P RemoteAccess
Telephony TelephonyTools VideoConference WebBrowser WebDevelopment Midi Mixer
Sequencer Tuner TV AudioVideoEditing Player Recorder DiscBurning ActionGame
AdventureGame ArcadeGame BoardGame BlocksGame CardGame KidsGame LogicGame
RolePlaying Shooter Simulation SportsGame StrategyGame Art Construction Music
Languages ArtificialIntelligence Astronomy Biology Chemistry ComputerScience
DataVisualization Economy Electricity Geography Geology Geoscience History
Humanities ImageProcessing Literature Maps Math NumericalAnalysis MedicalSoftware
Physics Robotics Spirituality Sports ParallelComputing Amusement Archiving
Compression Electronics Emulator Engineering FileTools FileManager TerminalEmulator
Filesystem Monitor Security Accessibility Calculator Clock TextEditor Documentation
Adult Core KDE COSMIC GNOME XFCE DDE GTK Qt Motif Java ConsoleOnly
""".split())
_EXTENSION_CATEGORY = re.compile(r"X-[A-Za-z0-9-]+")

# Characters that force an Exec argument to be quoted (Desktop Entry spec).
_RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")
_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "csh", "tcsh", "fish", "busybox"})
# Reorder the text around them or show nothing. Not here: the joiners and marks
# (U+200C to U+200F) that Persian, Arabic, Hebrew and emoji names need.
_INVISIBLE = re.compile("[\u200b\u2060\ufeff\u202a-\u202e\u2066-\u2069]")
_STRING_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


@dataclass
class ParsedEntry:
    """What we keep of a bundled desktop entry. Every value is untrusted."""

    name: str | None = None
    generic_name: str | None = None
    comment: str | None = None
    categories: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    mime_types: list[str] = field(default_factory=list)
    startup_wm_class: str | None = None
    terminal: bool = False
    # e.g. "Name[de]". A Keywords value is a ";" list with "\;" for a literal ";".
    translations: dict[str, str] = field(default_factory=dict)
    exec_program: str | None = None     # only for finding the program, never run
    args: list[str] = field(default_factory=list)
    icon: str | None = None
    version: str | None = None
    hidden: bool = False                # not shown in menus: Hidden or NoDisplay
    through_env: bool = False           # started through "env" or with VAR=value in front
    own_id: str | None = None           # X-AppInstaller-Id: a launcher of this app


# Parsing

def parse_untrusted(data: bytes) -> ParsedEntry:
    """Parse the [Desktop Entry] group. Never raises; oversized input gives nothing."""
    if len(data) > MAX_ENTRY_BYTES:
        return ParsedEntry()
    raw = _main_group(data.decode("utf-8-sig", errors="replace"))

    def text(key: str) -> str | None:
        return _clean(_unescape(raw.get(key, ""))).strip() or None

    def name(key: str) -> str | None:
        return visible_name(text(key) or "") or None

    entry = ParsedEntry(
        name=name("Name"),
        generic_name=text("GenericName"),
        comment=text("Comment"),
        categories=_categories(_split_list(raw.get("Categories", ""))),
        keywords=_texts(_split_list(raw.get("Keywords", ""))),
        mime_types=_mime_types(_split_list(raw.get("MimeType", ""))),
        startup_wm_class=text("StartupWMClass"),
        terminal=raw.get("Terminal", "").strip() == "true",
        icon=text("Icon"),
        version=text("X-AppImage-Version"),
        hidden=any(raw.get(key, "").strip().lower() == "true" for key in ("Hidden", "NoDisplay")),
        own_id=text("X-AppInstaller-Id"),
    )
    for key, value in raw.items():
        if _TRANSLATION_KEY.fullmatch(key):
            if key.startswith("Keywords["):
                translated = _join_keywords(_texts(_split_list(value)))
            else:
                translated = name(key) if key.startswith("Name[") else text(key)
            if translated:
                entry.translations[key] = translated
    command = split_exec(_unescape(raw.get("Exec", ""))) or []
    tokens = _skip_env(command)
    entry.through_env = len(tokens) < len(command)
    entry.exec_program, entry.args = _parse_exec(tokens)
    return entry


def _main_group(content: str) -> dict[str, str]:
    """Raw (still escaped) key/value pairs of the first [Desktop Entry] group."""
    values: dict[str, str] = {}
    inside = False
    # Not splitlines(): it also splits at characters that are not line ends here.
    for line in content.split("\n"):
        line = line.removesuffix("\r")
        if line.startswith("["):
            if inside:
                break
            inside = line.rstrip() == _GROUP
        elif inside and not line.startswith("#"):
            key, separator, value = line.partition("=")
            if separator:
                values[key.strip()] = value.lstrip(" \t")
    return values


def _unescape(value: str) -> str:
    """Undo the general escaping of string values. Unknown escapes are kept."""
    return re.sub(
        r"\\(.)", lambda m: _STRING_ESCAPES.get(m[1], m[0]), value, flags=re.DOTALL
    )


def _split_list(value: str) -> list[str]:
    """Split a raw list value at unescaped ";" and unescape the items."""
    items = [""]
    for token in re.findall(r"\\.|.", value, flags=re.DOTALL):
        if token == ";":
            items.append("")
        else:
            items[-1] += ";" if token == "\\;" else _unescape(token)
    return [item for item in items if item]


def split_exec(command: str) -> list[str] | None:
    """Split an unescaped Exec value into arguments; None if a quote is left open."""
    tokens: list[str] = []
    current: str | None = None
    pattern = r""""(?:\\.|[^"\\])*"|'[^']*'|\\.|[ \t\r\n]+|[^"'\\ \t\r\n]+|."""
    for piece in re.findall(pattern, command, flags=re.DOTALL):
        if piece.isspace():
            if current is not None:
                tokens.append(current)
                current = None
            continue
        if piece in ('"', "'"):
            return None
        if piece[0] == '"':
            piece = re.sub(r'\\(["`$\\])', r"\1", piece[1:-1])
        elif piece[0] == "'":
            piece = piece[1:-1]
        elif piece[0] == "\\":
            piece = piece[1:] or piece
        current = (current or "") + piece
    if current is not None:
        tokens.append(current)
    return tokens


def _parse_exec(tokens: list[str]) -> tuple[str | None, list[str]]:
    if not tokens:
        return None, []
    program = _clean(tokens[0]).replace("%%", "%")
    if not program or re.fullmatch(r"%[A-Za-z]", program):
        return None, []
    args = tokens[1:]
    # A shell's arguments are a script for the shell, not options for the program.
    if os.path.basename(program) in _SHELLS:
        args = []
    return program, _clean_args(args)


def _skip_env(tokens: list[str]) -> list[str]:
    """Drop a leading "env [options] VAR=value ..." and return what it would run."""
    index = 0
    in_env = False
    while index < len(tokens):
        token = tokens[index]
        if os.path.basename(token) == "env":
            in_env = True
        elif in_env and token in ("-u", "--unset", "-C", "--chdir"):
            index += 1
        elif in_env and (token.startswith(("-S", "--split-string"))):
            return []
        elif not (in_env and token.startswith("-")) and not re.match(r"[A-Za-z_]\w*=", token):
            break
        index += 1
    return tokens[index:]


# Cleaning, shared by parsing and rendering

def _clean(text: str) -> str:
    """Remove control characters; the ones that separate words become spaces."""
    text = re.sub("[\t\n\v\f\r\u2028\u2029]", " ", text)
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cs"))


def visible_name(name: str) -> str:
    """An app's name without characters that hide or reorder it.

    For names only: in a path or an argument these characters must stay.
    """
    return _INVISIBLE.sub("", name).strip()


def menu_name(name: str, translations: Mapping[str, str], environ: Mapping[str, str]) -> str:
    """The name that the user's menu will show: a translation, if one fits the language."""
    locale = next((value for key in ("LC_ALL", "LC_MESSAGES", "LANG")
                   if (value := environ.get(key))), "C")
    if locale in ("C", "POSIX"):
        return name
    for wanted in [*environ.get("LANGUAGE", "").split(":"), locale]:
        parts = re.fullmatch(r"([^_.@]+)(_[^.@]+)?(\.[^@]+)?(@.+)?", wanted)
        if parts is None:
            continue
        language, country, encoding, modifier = (part or "" for part in parts.groups())
        for tail in dict.fromkeys((modifier, "")):
            for middle in dict.fromkeys((country, "")):
                for code in dict.fromkeys((encoding, "")):
                    found = translations.get(f"Name[{language}{middle}{code}{tail}]")
                    if found:
                        return found
    return name


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _texts(items: Iterable[str]) -> list[str]:
    return _unique(_clean(item).strip() for item in items)


def _categories(items: Iterable[str]) -> list[str]:
    valid = _unique(
        item for item in _texts(items)
        if item in _CATEGORIES or _EXTENSION_CATEGORY.fullmatch(item)
    )
    # The validator requires AudioVideo next to Audio or Video.
    if {"Audio", "Video"} & set(valid) and "AudioVideo" not in valid:
        valid.insert(0, "AudioVideo")
    return valid


def _mime_types(items: Iterable[str]) -> list[str]:
    return _unique(item for item in _texts(items) if _MIME_TYPE.fullmatch(item))


def _clean_args(args: Iterable[str]) -> list[str]:
    """Keep the allowed field codes, at most one of %f %F %u %U; escape stray "%"."""
    has_file_code = False
    quoted = False      # whether the argument being cleaned needs quotes

    def replace(match: re.Match[str]) -> str:
        nonlocal has_file_code
        code, arg = match[1], match.string
        if code in tuple("idDnNvm"):
            return ""
        if code not in tuple("fFuUck"):
            return "%%" + ("" if code == "%" else code)
        # Field codes must not end up inside quotes.
        if quoted:
            return ""
        if code in "fFuU":
            # %F and %U are only valid as a whole argument.
            if has_file_code or (code in "FU" and arg != match[0]):
                return ""
            has_file_code = True
        return match[0]

    result = []
    for arg in map(_clean, args):
        quoted = bool(_RESERVED & set(arg))     # once: per field code is quadratic
        cleaned = re.sub(r"%(.?)", replace, arg)
        if cleaned or not arg:
            result.append(cleaned)
    return result


# Rendering

def _quote(argument: str) -> str:
    """The Exec quoting layer; the string escaping is applied to the whole line."""
    if argument and not _RESERVED & set(argument):
        return argument
    return '"' + re.sub(r'(["`$\\])', r"\\\1", argument) + '"'


def _escape(value: str) -> str:
    """The general escaping of string values."""
    value = value.replace("\\", "\\\\")
    value = value.replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    # A leading space would be taken as padding after "=".
    return "\\s" + value[1:] if value.startswith(" ") else value


def _escape_list(items: list[str]) -> str:
    return "".join(_escape(item).replace(";", "\\;") + ";" for item in items)


def _join_keywords(items: list[str]) -> str:
    return ";".join(item.replace("\\", "\\\\").replace(";", "\\;") for item in items)


def _path_text(path: os.PathLike[str]) -> str:
    """A path as text. Removing characters would point elsewhere, so refuse instead."""
    text = os.fspath(path)
    if _clean(text) != text:
        raise ValueError(f"path contains control characters: {text!r}")
    return text


def exec_line(entry: DesktopEntry) -> str:
    """The exact "Exec=..." line of the launcher."""
    program = _quote(_path_text(entry.program).replace("%", "%%"))
    command = " ".join([program, *map(_quote, _clean_args(entry.args))])
    return "Exec=" + _escape(command)


def render(entry: DesktopEntry, *, register_mime: bool = True) -> str:
    """The launcher file text. Every value is cleaned or escaped."""
    lines = [_GROUP, "Type=Application"]
    translations = sorted(entry.translations.items())

    def add_text(key: str, value: str | None) -> None:
        value = _clean(value or "").strip()
        if not value:
            return
        lines.append(f"{key}={_escape(value)}")
        # A translation is only valid next to its untranslated key.
        for translated_key, translated in translations:
            if translated_key.startswith(key + "[") and _TRANSLATION_KEY.fullmatch(translated_key):
                text = _clean(translated).strip()
                if text:
                    lines.append(f"{translated_key}={_escape(text)}")

    def add_list(key: str, items: list[str]) -> None:
        if items:
            lines.append(f"{key}={_escape_list(items)}")

    add_text("Name", _clean(entry.name).strip() or entry.app_id)
    add_text("GenericName", entry.generic_name)
    add_text("Comment", entry.comment)
    lines.append(exec_line(entry))
    lines.append(f"TryExec={_escape(_path_text(entry.program))}")
    icon = _FALLBACK_ICON if entry.icon is None else _path_text(entry.icon)
    lines.append(f"Icon={_escape(icon)}")
    lines.append(f"Terminal={'true' if entry.terminal else 'false'}")
    add_list("Categories", _categories(entry.categories))
    keywords = _texts(entry.keywords)
    add_list("Keywords", keywords)
    if keywords:
        for key, value in translations:
            if key.startswith("Keywords[") and _TRANSLATION_KEY.fullmatch(key):
                add_list(key, _texts(_split_list(value)))
    if register_mime:
        add_list("MimeType", _mime_types(entry.mime_types))
    add_text("StartupWMClass", entry.startup_wm_class)
    lines.append(f"X-AppInstaller-Id={_escape(_clean(entry.app_id))}")
    return "\n".join(lines) + "\n"
