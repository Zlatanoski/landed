# Build with packaging/build.sh.
Name:           landed
Version:        0.2.0
Release:        1%{?dist}
Summary:        Install AppImages, app archives and RPM packages by drag and drop
License:        GPL-3.0-or-later
Source0:        %{name}-%{version}.tar.gz
URL:            https://github.com/Zlatanoski/landed
BuildArch:      noarch
# The name of the first beta
Obsoletes:      app-installer < 0.2.0

BuildRequires:  desktop-file-utils
BuildRequires:  python3-devel

Requires:       python3 >= 3.13
Requires:       python3-pyside6
Requires:       python3-rpm
# Decodes SVG icons
Requires:       qt6-qtsvg
# Read AppImages without running them
Requires:       bubblewrap
Requires:       squashfs-tools
# Many AppImages need libfuse.so.2 to start
Requires:       fuse-libs
# Install and remove RPM packages, with the password prompt
Requires:       dnf5
Requires:       polkit
Requires:       rpm
# gio, gtk-launch, update-desktop-database, systemd-cat
Requires:       glib2
Requires:       gtk3
Requires:       desktop-file-utils
Requires:       systemd
Requires:       hicolor-icon-theme
Requires:       shared-mime-info

%description
Landed installs an AppImage, an unpacked app archive (.tar.*, .zip) or an
RPM package that you drop on its window. It adds a menu entry, lists what it
installed, and uninstalls it again. It never removes packages that it did not add.

%prep
%autosetup

%build

%install
install -d %{buildroot}%{_datadir}/%{name}
cp -r app_installer %{buildroot}%{_datadir}/%{name}/
find %{buildroot}%{_datadir}/%{name} -type d -exec chmod 755 {} +
find %{buildroot}%{_datadir}/%{name} -type f -exec chmod 644 {} +
%py_byte_compile %{python3} %{buildroot}%{_datadir}/%{name}
install -Dpm 755 packaging/landed.sh %{buildroot}%{_bindir}/%{name}
install -Dpm 644 packaging/io.github.zlatanoski.landed.desktop %{buildroot}%{_datadir}/applications/io.github.zlatanoski.landed.desktop
install -Dpm 644 packaging/io.github.zlatanoski.landed.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/io.github.zlatanoski.landed.svg

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/io.github.zlatanoski.landed.desktop

%files
%license LICENSE
%doc packaging/README.md
%{_bindir}/%{name}
%{_datadir}/%{name}/
%{_datadir}/applications/io.github.zlatanoski.landed.desktop
%{_datadir}/icons/hicolor/scalable/apps/io.github.zlatanoski.landed.svg

%changelog
* Sat Dec 26 2026 Landed authors - 0.2.0-1
- Renamed from App Installer to Landed

* Sat Dec 26 2026 Landed authors - 0.1.0-1
- First package
