#!/bin/bash
# Usage: packaging/build.sh [OUTPUT FOLDER]
# Builds the RPM from the last commit. Needs rpm-build, python3-devel and
# desktop-file-utils, no root rights.
# Raise Release or Version in the spec for every package that is given to someone:
# dnf does not replace an installed package with another build of the same number.
set -euo pipefail
export LC_ALL=C
cd -- "$(dirname -- "$0")/.."
out=$(realpath -m -- "${1:-dist}")
version=$(sed -n 's/^Version: *//p' packaging/landed.spec)
if [ -n "$(git status --porcelain)" ]; then
    echo "There are changes that are not committed; they would be missing from the package." >&2
    exit 1
fi
name=$(rpmspec -q --qf '%{name}-%{version}-%{release}.%{arch}.rpm' packaging/landed.spec)
if [ -e "$out/$name" ]; then
    echo "$out/$name exists. Raise Release in packaging/landed.spec first." >&2
    exit 1
fi
top=$(mktemp -d)
trap 'rm -rf -- "$top"' EXIT
mkdir -p "$top/SOURCES" "$out"
git archive --prefix="landed-$version/" -o "$top/SOURCES/landed-$version.tar.gz" \
    HEAD app_installer packaging LICENSE
# Without the name of this computer, and with the changelog date as the build time, so that
# the same commit gives the same file.
rpmbuild -bb --quiet --define "_topdir $top" --define "_buildhost localhost" \
    --define "use_source_date_epoch_as_buildtime 1" \
    packaging/landed.spec
cp -- "$top"/RPMS/noarch/*.rpm "$out/"
(cd "$out" && sha256sum -- "$name")
