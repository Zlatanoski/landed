# Landed

Drop an AppImage, an app archive (`.tar.*`, `.zip`) or an RPM package on the window, look at
what will happen, and click Install. The app adds a menu entry, lists what it installed, and
uninstalls it again. It is made for Fedora 45 with KDE Plasma. GNOME and other Fedora
versions have not been tested yet.

Install: `sudo dnf install ./landed-VERSION.noarch.rpm`

Update: the same command with the newer file. Close Landed first. The first beta was called
App Installer; Landed replaces it and keeps its list of apps. Use the command for that: App
Installer itself refuses to install Landed.

Remove: `sudo dnf remove --no-autoremove landed`. The apps that you installed with it
stay, and so does its list of them, in `~/.local/share/app-installer`.

Good to know:

- The app does not check whether a program is safe. Only install software you trust.
- RPM packages ask for an administrator password. AppImages and archives do not.
- The app only uninstalls packages that it added itself.
- "Also put a launcher on the Desktop" has no visible effect on GNOME, which shows no icons
  there.
- Started from a terminal with `landed`, it prints more about problems.

Landed is free software under the GNU General Public License, version 3 or later,
without any warranty. The full text is in `/usr/share/licenses/landed/LICENSE`.
