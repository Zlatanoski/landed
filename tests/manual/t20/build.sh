#!/bin/bash
# Builds the small packages for STEPS.md. Installs nothing.
# usage: tests/manual/t20/build.sh <new folder>
set -eu -o pipefail
[ $# -eq 1 ] || { echo "usage: $0 <new folder>" >&2; exit 2; }
[ "$(id -u)" -ne 0 ] || { echo "Do not run this as root." >&2; exit 2; }
[ -x /usr/bin/rpmbuild ] || { echo "rpmbuild is missing" >&2; exit 2; }
mkdir -- "$1"
OUT=$(cd -- "$1" && pwd)
TOP=$(mktemp -d)
trap 'rm -rf -- "$TOP"' EXIT

build() {                       # build <name> <version> <tag line> [install script]
    local spec=$TOP/$1.spec
    {
        printf '%s\n' "Name: $1" "Version: $2" 'Release: 1' "Summary: Landed test" \
            'License: MIT' 'BuildArch: noarch' "$3" '%description' 'Test package for T20.' \
            '%install' "mkdir -p %{buildroot}/usr/share/$1" \
            "echo $2 > %{buildroot}/usr/share/$1/version"
        [ -z "${4:-}" ] || printf '%s\n' '%post' "$4"
        printf '%s\n' '%files' "/usr/share/$1"
    } >"$spec"
    /usr/bin/rpmbuild -bb --quiet --define "_topdir $TOP" --define "_rpmdir $OUT" \
        --define '_rpmfilename %%{NAME}-%%{VERSION}.rpm' "$spec"
}

build t20-app 1 ''
build t20-app 2 ''
build t20-needs 1 'Requires: t20-app'
build t20-base 1 ''
build t20-base 2 ''
build t20-replaces 1 'Obsoletes: t20-base < 9'
build t20-slow 1 '' 'sleep 60'
ls -1 -- "$OUT"
