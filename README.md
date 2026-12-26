# Landed

**Drop a download, get an app.** Landed installs AppImages, app archives (`.tar.*`, `.zip`)
and RPM packages by drag and drop. It shows what will happen before it does anything, adds a
menu entry, lists what it installed, and uninstalls it again.

**This is a beta.** It has been tested on Fedora 45 with KDE Plasma. GNOME and other Fedora
versions have not been tested yet.

## Install

Download the `.rpm` file from the [latest release](https://github.com/Zlatanoski/landed/releases),
open a terminal in the folder with the file, and run:

```
sudo dnf install ./landed-0.2.0-1.fc45.noarch.rpm
```

This brings in everything the app needs and adds Landed to the application menu. The package
is not signed; each release page lists its SHA-256, which
`sha256sum` followed by the file name should show too. To update, close Landed and run the
same command with the name of the newer file.

To remove it: `sudo dnf remove --no-autoremove landed`. The apps that you installed with it stay.

**Coming from App Installer:** close it and use the command above; App Installer itself refuses
to install Landed. If you had pinned it or made it the default for a file type, do that again
for Landed. If you had started it from a source folder, run `landed --remove-launcher` once.

The first beta was called App Installer. Landed replaces it and keeps its list of apps, which
is why some folders, such as `~/.local/share/app-installer`, still have the old name.

## Good to know

- Landed does not check whether a program is safe. Only install software you trust.
- RPM packages ask for an administrator password. AppImages and archives do not.
- Archives must contain a program that is ready to run. Source code is not built.
- Something went wrong? Start `landed` in a terminal, and open an issue with what it prints.

## What the app does with installed apps

- "Open" and "Launch" start the program itself and watch it for 4 seconds. If it closes with
  an error, the app shows the exit code and the program's last lines. Programs that need a
  terminal open in one. Closing Landed never stops a program that it started.
- An app that looks like a command-line tool gets no "Open" or "Launch" button. The confirm
  and result screens show the full path of its program instead.
- Before a file replaces an installed app, the confirm screen names the app and its version.
  The button says "Replace" when one of the two versions is unknown. If an AppImage has
  changed since it was installed, for example by updating itself, you choose whether to keep
  it or to put in the version from the file.
- The app only uninstalls packages that it added itself. That still works after system
  updates have changed them; the dialog then says so, and lists files that would be deleted
  with the package. A package that something else has changed or installed again is not
  uninstalled: "Remove from list" only removes its entry here.
- "Find apps already on this computer…" lists AppImages, unpacked folders and RPM packages that
  were installed without this app. It only looks: it changes nothing and has no Uninstall
  button. An AppImage can be added; the app then installs its own copy, and afterwards you can
  move the old file to the trash, unless something still uses it.
- If a dropped file looks like an app that already has a launcher of its own, the confirm
  screen shows that launcher. With the tick it goes to the trash; the old program stays.
- For a file that it cannot install, such as a `.deb`, a `.flatpakref` or an installer
  script, the app says what kind of file it is and what to look for instead.

## Running from the source folder

It runs on the system's Python and needs some Fedora packages:

```
sudo dnf install python3-pyside6 python3-rpm qt6-qtsvg squashfs-tools bubblewrap fuse-libs
```

```
/usr/bin/python3 -m app_installer           # open the window
/usr/bin/python3 -m app_installer FILE      # open it and check FILE
/usr/bin/python3 -m app_installer --install-launcher    # add it to the menu and "Open with"
/usr/bin/python3 -m app_installer --remove-launcher     # undo
```

The launcher stores the path of the source folder, so run `--install-launcher` again if you
move it. It is not needed, and is refused, when the RPM package is installed.

`packaging/build.sh` builds the RPM package from the last commit into `dist/`. It needs
`rpm-build`, `python3-devel` and `desktop-file-utils`.

## Development setup

The virtual environment can see the system packages:

```
uv venv --system-site-packages --python /usr/bin/python3
uv pip install pytest pytest-qt
```

## Tests

```
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest
```

Tests run against a temporary home. `tests/conftest.py` blocks writes to the
real home (except inside this project folder), any use of the real rpm database,
and real runs of `pkexec`, `sudo`, `dnf5`, `rpm`, `gio`, `gtk-launch`,
`update-desktop-database`, `kbuildsycoca6`, `systemd-cat`, `journalctl`, `kdialog`,
`zenity` and `notify-send`.

## Rules for the code

- Only `app_installer/paths.py` reads `HOME` or XDG variables.
- Only `app_installer/system.py` starts processes.
- Every helper is called by its fixed path in `/usr/bin`, never by its bare name:
  a program in `~/.local/bin` could otherwise pose as a missing helper.
- The core has no Qt imports. The exceptions are `svg_child.py` and `image_child.py`, separate
  scripts: icons are untrusted, and these decode them in a process of their own.

## Tests by hand

`tests/manual/rpm_sandbox.sh` installs and removes real packages in throwaway folders.
`tests/manual/t20/STEPS.md` is a checklist with the real password prompt, for a virtual
machine. Installing, updating outside the app, refusing an unsafe uninstall, and uninstalling
have been tested that way on Fedora 45 KDE. Not tested yet: GNOME, other Fedora versions, an
update through Discover, wrong passwords, and a signed package with the real prompt.

## License

Copyright (C) 2026 the Landed authors

Landed is free software: you can redistribute it and/or modify it under the terms
of the GNU General Public License as published by the Free Software Foundation, either
version 3 of the License, or (at your option) any later version. It is distributed in the
hope that it will be useful, but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. The full text is in `LICENSE`
(SPDX: `GPL-3.0-or-later`).
