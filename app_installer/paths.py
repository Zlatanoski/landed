"""Every location the app touches. The only module that reads HOME or XDG variables."""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

# The name before "Landed". What is on disk keeps it (this folder, safety.MARKER_NAME,
# X-AppInstaller-Id, the proof in the package history), so that the app still knows
# everything that was installed under the old name.
APP_DIR = "app-installer"
_MAX_USER_DIRS_BYTES = 64 * 1024
_USER_DIR = re.compile(r"[ \t]*XDG_(DESKTOP|DOWNLOAD)_DIR[ \t]*=[ \t]*(.*)")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"')


def _xdg_dir(env: Mapping[str, str], name: str, default: Path) -> Path:
    # The XDG spec says empty and relative values must be ignored.
    value = env.get(name, "")
    return Path(value) if os.path.isabs(value) else default


def system_data_dirs(paths: "Paths", env: Mapping[str, str] = os.environ) -> tuple[Path, ...]:
    """The data folders of the system (XDG_DATA_DIRS), without the user's own."""
    value = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    own = os.path.realpath(paths.launchers.parent)
    return tuple(
        Path(folder) for folder in value.split(":")
        if os.path.isabs(folder) and os.path.realpath(folder) != own
    )


def _user_dirs(config_home: Path, home: Path) -> dict[str, Path | None]:
    """The DESKTOP and DOWNLOAD lines of user-dirs.dirs, read as data and never by a shell.

    None: the line is there, but its value is not "$HOME/..." or an absolute path.
    """
    file = config_home / "user-dirs.dirs"
    try:
        # is_file() first: opening a FIFO would block.
        if not file.is_file():
            return {}
        with file.open("rb") as handle:
            raw = handle.read(_MAX_USER_DIRS_BYTES + 1)
    except OSError:
        return {}
    if len(raw) > _MAX_USER_DIRS_BYTES:
        return {}
    found: dict[str, Path | None] = {}
    for line in os.fsdecode(raw).split("\n"):
        if match := _USER_DIR.match(line):
            found[match[1]] = _user_dir_value(match[2], home)    # the last line counts
    return found


def _user_dir_value(text: str, home: Path) -> Path | None:
    match = _QUOTED.match(text)
    if match is None:
        return None
    value = re.sub(r"\\(.)", r"\1", match[1])
    # Judged before the backslashes are taken out: "\$HOME" is not the variable.
    if match[1] == "$HOME" or match[1].startswith("$HOME/"):
        value = f"{home}/{value[len('$HOME'):]}"
    elif not value.startswith("/"):
        return None
    if "\0" in value or ".." in value.split("/"):
        return None
    return Path("/" + value.lstrip("/"))    # Path would keep a leading "//"


def _holds(folder: Path, other: Path) -> bool:
    """Whether folder is or contains other, by name or where the two lead to."""
    return (other.is_relative_to(folder)
            or Path(os.path.realpath(other)).is_relative_to(os.path.realpath(folder)))


@dataclass(frozen=True)
class Paths:
    home: Path
    applications: Path      # ~/Applications
    opt: Path               # ~/.local/opt
    launchers: Path         # ~/.local/share/applications
    icons: Path             # ~/.local/share/icons/app-installer
    desktop: Path | None    # from user-dirs.dirs, else ~/Desktop; None: no Desktop folder
    downloads: Path | None  # the same for ~/Downloads; never an allowed folder
    config_home: Path       # ~/.config
    records: Path           # ~/.local/share/app-installer/records
    config_file: Path       # ~/.config/app-installer/config.json

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Paths":
        value = env.get("HOME", "")
        # "/" or a relative HOME would put the allowed folders in the wrong place.
        if not os.path.isabs(value) or Path(value) == Path("/"):
            raise ValueError("HOME is not set to a usable absolute path")
        home = Path(value)
        data = _xdg_dir(env, "XDG_DATA_HOME", home / ".local" / "share")
        config = _xdg_dir(env, "XDG_CONFIG_HOME", home / ".config")
        applications = home / "Applications"
        opt = home / ".local" / "opt"
        launchers = data / "applications"
        icons = data / "icons" / APP_DIR
        records = data / APP_DIR / "records"
        config_file = config / APP_DIR / "config.json"

        user_dirs = _user_dirs(config, home)
        desktop = user_dirs.get("DESKTOP", home / "Desktop")
        # The app may trash things in the Desktop folder, so it must be a folder of its
        # own. "$HOME/", which switches it off, would put all of the home at risk.
        if desktop is not None and (
                not desktop.is_relative_to(home) or _holds(desktop, home)
                or any(_holds(desktop, own) or _holds(own, desktop) for own in (
                    applications, opt, launchers, icons, records.parent, config_file.parent))):
            desktop = None
        downloads = user_dirs.get("DOWNLOAD", home / "Downloads")
        if downloads is not None and _holds(downloads, home):
            downloads = None
        return cls(
            home=home, applications=applications, opt=opt, launchers=launchers, icons=icons,
            desktop=desktop, downloads=downloads, config_home=config, records=records,
            config_file=config_file,
        )

    def allowed_roots(self) -> tuple[Path, ...]:
        """The only folders in which the app may trash or delete anything."""
        roots = (self.applications, self.opt, self.launchers, self.icons)
        return roots if self.desktop is None else (*roots, self.desktop)

    def staging_name(self) -> Path:
        """An unused opt/.staging-<random>, so that it can be journalled before it exists."""
        while True:
            staging = self.opt / f".staging-{secrets.token_hex(8)}"
            if not os.path.lexists(staging):
                return staging

    def new_staging(self, staging: Path | None = None) -> Path:
        """Create opt/.staging-<random>, or the given staging_name(), with mode 0700."""
        self.opt.mkdir(parents=True, exist_ok=True)
        if staging is not None:
            staging.mkdir(0o700)
            staging.chmod(0o700)
            return staging
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.opt))
        staging.chmod(0o700)  # independent of the umask
        return staging
