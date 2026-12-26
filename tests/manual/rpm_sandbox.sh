#!/bin/bash
# Real package transactions in a throwaway root folder. Not part of pytest.
# usage: tests/manual/rpm_sandbox.sh
#
# Needs rpmbuild. Never run it as root: "unshare -r" gives dnf5 and rpm root rights
# only over files that this user owns, so they cannot change the computer.
set -u -o pipefail

if [ "$(id -u)" -eq 0 ] || [ "$EUID" -eq 0 ]; then
    echo "Do not run this as root." >&2
    exit 2
fi
for tool in dnf5 rpm rpmbuild unshare python3; do
    [ -x "/usr/bin/$tool" ] || { echo "$tool is missing" >&2; exit 2; }
done
unshare -r true || { echo "user namespaces are not available" >&2; exit 2; }

PROJECT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd) || exit 2
T=$(mktemp -d "${TMPDIR:-/tmp}/rpm-sandbox.XXXXXX") || exit 2
export LC_ALL=C HOME=$T/home
unset XDG_DATA_HOME XDG_CONFIG_HOME XDG_CACHE_HOME XDG_STATE_HOME    # nothing outside $T
mkdir "$T/home" "$T/a" "$T/b" "$T/parts"
FAILED=0
ROOT=
REPO=()                                     # extra dnf5 options for the metadata test

host_packages() {
    /usr/bin/rpm -qa --qf '%{NEVRA} %{INSTALLTID} %{SHA256HEADER}\n' | sort
}

pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; sed 's/^/      /' "$T/out"; FAILED=1; }
check() {                                   # check <text> <command...>
    local text=$1; shift
    if "$@"; then pass "$text"; else fail "$text"; fi
}
says() { grep -qE -- "$1" "$T/out"; }
is() { [ "$1" = "$2" ] || { echo "expected '$2', got '$1'" >>"$T/out"; false; }; }

new_root() { ROOT=$(mktemp -d "$T/roots/XXXX") || exit 2; }
dnf() {
    unshare -r /usr/bin/dnf5 "--installroot=${ROOT:?}" --use-host-config '--disablerepo=*' \
        "${REPO[@]}" "$@" >"$T/out" 2>&1
}
in_root() { unshare -r /usr/bin/rpm --root "${ROOT:?}" "$@"; }
installed() { in_root -qa --qf '%{NAME}-%{VERSION}\n' | sort | paste -sd ' '; }
header() { in_root -q --qf '%{SHA256HEADER}' "$1"; }
file_header() { /usr/bin/rpm -qp --nosignature --qf '%{SHA256HEADER}' "$1" 2>/dev/null; }

# build <folder> <name> <version> [spec line] [ghost file] [script]
build() {
    local spec=$T/$1-$2-$3.spec install= ghost=
    if [ -n "${5:-}" ]; then
        install="mkdir -p %{buildroot}${5%/*}; touch %{buildroot}$5"
        ghost="%ghost $5"
    fi
    printf '%s\n' "Name: $2" "Version: $3" 'Release: 1' "Summary: test $1" 'License: MIT' \
        'BuildArch: noarch' "${4:-}" '%description' "built in $1" \
        '%install' "$install" "${6:-}" '%files' "$ghost" >"$spec"
    /usr/bin/rpmbuild -bb --define "_topdir $T/top/$1-$2-$3" --define "_rpmdir $T/$1" \
        --define '_rpmfilename %%{NAME}-%%{VERSION}.rpm' "$spec" >"$spec.log" 2>&1 ||
        { cat "$spec.log"; echo "rpmbuild failed" >&2; exit 2; }
}

# The app's own backend, with its commands redirected into the throwaway root.
cat >"$T/backend.py" <<'PYTHON'
import dataclasses, os, re, sys, tempfile
import rpm
from pathlib import Path
sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from app_installer.config import Config
from app_installer.handlers.base import Context, RemovalRefused, RpmBuild
from app_installer.handlers import rpm as rpm_handler, rpm_backend, rpm_inspect
from app_installer.handlers.rpm_backend import DNF5, PKEXEC, RPM, DnfRpmBackend
from app_installer.paths import Paths
from app_installer.records import FileRecordStore
from app_installer.system import SubprocessRunner

root, extra = sys.argv[2], sys.argv[3].split()
assert root.startswith(os.environ["HOME"].removesuffix("home") + "roots/")

for option in extra:
    if option.startswith("--setopt=cachedir="):
        rpm_backend.SYSTEM_CACHE = Path(option.removeprefix("--setopt=cachedir="))

class SandboxRunner(SubprocessRunner):
    def run(self, argv, **kwargs):
        argv = list(argv)
        if argv[:2] == [PKEXEC, "--disable-internal-agent"]:
            argv = argv[2:]
        prefix = {DNF5: [DNF5, f"--installroot={root}", "--use-host-config",
                         "--disablerepo=*", *extra],
                  RPM: [RPM, "--root", root]}[argv[0]]
        rest = argv[1:]
        # The app's own cache folder takes the place of the one of the test, also for root.
        for option in [a for a in rest if a.startswith("--setopt=cachedir=")]:
            prefix = [a for a in prefix if "cachedir=" not in a]
            rest.append(option.replace("cachedir", "system_cachedir"))
        return super().run(["/usr/bin/unshare", "-r", *prefix, *rest], **kwargs)

class Progress:
    def step(self, text, fraction=None): print("|", text)
    def cancelled(self): return False
    def privileged(self): pass

def build(nevra):
    name, epoch, version, release, arch = re.fullmatch(
        r"(.+)-(\d+):([^-]+)-([^-]+)\.([^.]+)", nevra).groups()
    out = SubprocessRunner().run(
        ["/usr/bin/unshare", "-r", RPM, "--root", root, "-q", "--qf",
         "%{INSTALLTID} %{SHA256HEADER}", name], timeout=30)
    tid, header = out.stdout.decode().split() if out.code == 0 else (None, None)
    return RpmBuild(name, int(epoch), version, release, arch, header, tid and int(tid))

def is_ours(build, proof, fresh):
    try:
        return backend.trace(build, build, proof, ctx, fresh=fresh) == "ours"
    except RemovalRefused:
        return False

# The whole handler, looking at the throwaway root instead of the computer.
def app_in_root():
    real, present = rpm.TransactionSet, rpm_handler._is_present
    rpm_inspect.rpm.TransactionSet = lambda: real(root)
    rpm_handler._is_present = lambda path: present(root + path)
    handler = rpm_handler.RpmHandler(rpm_inspect.read_header, lambda path, ctx: "unsigned",
                                     rpm_inspect.SystemRpmDatabase(), backend)
    store = FileRecordStore(ctx.paths, ctx.runner, handler.recover)
    return handler, dataclasses.replace(ctx, records=store)

def app(action, *args):
    handler, ctx = app_in_root()
    if action == "install":
        plan = handler.inspect(Path(args[0]), ctx, Progress())
        print(*(f"blocker {b.code}: {b.message}" for b in plan.blockers), sep="\n")
        print("mode:", plan.mode)
        print(handler.install(plan, ctx, Progress()).extra["_message"])
        return
    if action == "cleanup":
        [record] = ctx.records.interrupted()
        ctx.records.cleanup(record)
        return
    [record] = [r for r in ctx.records.list() if r.name == args[0]]
    if action == "status":
        status = handler.status(record, ctx)
        print("status:", status.state, status.version, status.reason)
    elif action == "forget":
        handler.forget(record, ctx)
    elif action == "uninstall":
        removal = handler.plan_removal(record, ctx, Progress())
        print("removal:", removal.build.nevra, "updated" if removal.updated else "ours",
              *removal.ghosts)
        handler.uninstall(record, ctx, Progress(), confirmed=removal.build)
        print("records:", len(ctx.records.list()))

ctx = Context(Paths.from_env(os.environ), Config(), SandboxRunner(), None)
backend = DnfRpmBackend()
command, *args = sys.argv[4:]
try:
    if command == "preview":
        for row in backend.preview_install(Path(args[1]), reinstall=args[0] == "reinstall", ctx=ctx):
            print(row.action, row.name, row.evr, row.arch, row.repo, *(r[0] for r in row.replaces))
    elif command == "install":
        backend.install(Path(args[1]), reinstall=args[0] == "reinstall",
                        upgrade=args[0] == "upgrade", require_signature=False,
                        proof=args[2] if len(args) > 2 else None, ctx=ctx, progress=Progress())
    elif command == "added":
        print("added:", is_ours(build(args[0]), args[1], args[2:] == ["fresh"]))
    elif command == "trace":    # <installed> <recorded> <its header> <proof> [seen tid...]
        recorded = dataclasses.replace(build(args[1]), header_sha256=args[2])
        print("trace:", backend.trace(build(args[0]), recorded, args[3], ctx, fresh=True,
                                      seen_tids=[int(tid) for tid in args[4:]]))
    elif command == "app":
        app(*args)
    elif command == "remove":
        backend.remove(build(args[0]), ctx, Progress())
    elif command == "protected":
        print(*sorted(backend.protected(ctx)))
    else:
        raise SystemExit(f"unknown command {command}")
except Exception as error:
    print(f"{type(error).__name__}: {error} needed_by={getattr(error, 'needed_by', ())}")
    raise SystemExit(1)
PYTHON
backend() {
    /usr/bin/python3 -I "$T/backend.py" "$PROJECT" "${ROOT:?}" "${REPO[*]}" "$@" >"$T/out" 2>&1
}
refused() { ! "$@"; }

PARTS=()
part() {                                    # part <function>: run it beside the others
    (
        W=$T
        T=$W/parts/$1 HOME=$W/parts/$1/home
        export TMPDIR=$T/tmp                # must exist, or Python quietly uses /tmp
        mkdir "$T" "$HOME" "$T/roots" "$TMPDIR" || exit 1
        ln -s "$W/a" "$W/b" "$W/backend.py" "$T/"
        "$1" >"$T/log" 2>&1
        exit $FAILED
    ) &
    PARTS+=("$1:$!")
}

echo "Working in $T"
host_packages >"$T/host-before"

# This script runs until dnf5 is killed, unless the root folder has a file "fast". After
# %post of an update, the new version is installed and the old one not yet removed.
WAIT=$'-p <lua>\nlocal stop = os.time() + (io.open("/fast") and 0 or 60)\nwhile os.time() < stop do end'
BREAK=$'-p <lua>\nerror("broken")'
build a app 1 &
build b app 1 &
build a app 2 &
build a app 3 &
build a needs 1 'Requires: app' &
build a other 1 'Obsoletes: victim' &
build a victim 1 &
build a uses 1 'Requires: lib' &
build a lib 1 &
build a lib 2 'Obsoletes: victim' &
build a slow 1 &
build a slow 2 '' '' "%post $WAIT" &
build a slow 3 &
build a ghost 1 &
build a ghost 2 '' /var/lib/ghost/data &
build a renamed 1 'Obsoletes: app' &
build a bad 1 &
build a bad 2 '' '' "%pre $BREAK" &
build a bad 3 'Vendor: Someone Else' &
build a badpre 1 '' '' "%pre $BREAK" &
build a badpost 1 '' '' "%post $BREAK" &
build a kern 1 'Provides: installonlypkg(kernel)' &
build a kern 2 'Provides: installonlypkg(kernel)' &
build a late 1 '' '' "%posttrans $WAIT" &
wait
[ "$(ls "$T/a" "$T/b" | grep -c 'rpm$')" -eq 24 ] || { echo "rpmbuild failed" >&2; exit 2; }
P1=app-installer-owned-11111111111111111111111111111111
P2=app-installer-owned-22222222222222222222222222222222
P3=app-installer-owned-33333333333333333333333333333333

dnf5_and_rpm() {
echo "== dnf5 and rpm"
new_root
check "an unsigned package is refused with gpgcheck" \
    refused dnf install -y --setopt=localpkg_gpgcheck=1 "$T/a/app-1.rpm"
check "... and nothing is installed" is "$(installed)" ""
dnf install -y --comment=$P1 "$T/a/app-1.rpm"
check "the first build is installed" is "$(header app)" "$(file_header "$T/a/app-1.rpm")"
check "the two builds of the same version differ" \
    refused is "$(file_header "$T/a/app-1.rpm")" "$(file_header "$T/b/app-1.rpm")"
check "installing the same version again exits 0" dnf install -y --comment=$P2 "$T/b/app-1.rpm"
check "... says there is nothing to do" says '^Nothing to do'
check "... and keeps the first build" is "$(header app)" "$(file_header "$T/a/app-1.rpm")"
dnf history info 1 --json
check "the comment is in the history" says "\"comment\":\"$P1\""
dnf history list --json
check "the history lists the first install" says "comment=$P1"
check "... but not the install that did nothing" refused says "$P2"
dnf reinstall -y "$T/b/app-1.rpm"
check "reinstall replaces it with the other build" \
    is "$(header app)" "$(file_header "$T/b/app-1.rpm")"

dnf install -y "$T/a/needs-1.rpm"
in_root -e app-0:1-1.noarch >"$T/out" 2>&1
check "rpm -e refuses a package that another one needs" says 'is needed by \(installed\) needs-1'
in_root -e needs-0:9-1.noarch >"$T/out" 2>&1
check "rpm -e refuses a wrong version" says 'is not installed'
check "... and both are still there" is "$(installed)" "app-1 needs-1"
check "rpm -e removes an exact match" in_root -e needs-0:1-1.noarch
check "... and only that" is "$(installed)" "app-1"
check "dnf5 still works afterwards" dnf install -y "$T/a/needs-1.rpm"

}

the_backend() {
echo "== the app's backend"
new_root
check "it reads the protected packages" backend protected
check "... and systemd is one of them" says '(^| )systemd( |$)'
backend preview install "$T/a/app-1.rpm"
check "it understands a preview" is "$(cat "$T/out")" "install app 0:1-1 noarch @commandline"
cp "$T/a/app-1.rpm" "$T/a/app-1.RPM"
backend preview install "$T/a/app-1.RPM"
check "... of a file with another extension" \
    is "$(cat "$T/out")" "install app 0:1-1 noarch @commandline"
check "... whose temporary folder is gone" is "$(ls -A "$TMPDIR" 2>&1)" ""
REPO=(--setopt=color=always)
dnf install --assumeno "$T/a/app-1.rpm"
check "dnf5 can be told to print colors" says $'\e\\[1m'
backend preview install "$T/a/app-1.rpm"
check "... which the preview turns off" \
    is "$(cat "$T/out")" "install app 0:1-1 noarch @commandline"
REPO=()
check "it installs" backend install install "$T/a/app-1.rpm" $P1
backend added app-0:1-1.noarch $P1
check "its proof is found" says '^added: True'
backend added app-0:1-1.noarch $P2
check "another proof is not" says '^added: False'
backend preview install "$T/a/app-1.rpm"
check "a preview with nothing to do is empty" is "$(cat "$T/out")" ""
backend preview reinstall "$T/b/app-1.rpm"
check "it understands a reinstall" is "$(cat "$T/out")" "reinstall app 0:1-1 noarch @commandline app"
backend preview install "$T/a/app-2.rpm"
check "it understands an upgrade" is "$(cat "$T/out")" "upgrade app 0:2-1 noarch @commandline app"
backend install install "$T/a/app-2.rpm" $P2
backend added app-0:2-1.noarch $P2
check "an upgrade of our own package is ours" says '^added: True'
dnf install -y "$T/a/needs-1.rpm"
check "it refuses to remove a needed package" refused backend remove app-0:2-1.noarch
check "... and names the other one" says "^RemovalRefused: .*needed_by=\('needs',\)"
check "it refuses a wrong version" refused backend remove needs-0:9-1.noarch
check "... and both are still there" is "$(installed)" "app-2 needs-1"
REPO=(--setopt=color=always)
check "it removes an exact match, also with colors" backend remove needs-0:1-1.noarch
REPO=()
check "... and only that" is "$(installed)" "app-2"
check "then the other one" backend remove app-0:2-1.noarch
check "... and nothing is left" is "$(installed)" ""
dnf install -y "$T/a/app-1.rpm"
backend added app-0:1-1.noarch $P1
check "the same package installed outside the app is not ours" says '^added: False'
backend install install "$T/a/app-2.rpm" $P3
backend added app-0:2-1.noarch $P3
check "... nor is our upgrade of it" says '^added: False'
new_root
backend install install "$T/a/app-1.rpm" $P1
backend added app-0:1-1.noarch $P1 fresh
check "a fresh install is ours" says '^added: True'
in_root -e app-0:1-1.noarch
in_root -i --nosignature "$T/a/app-1.rpm" >"$T/out" 2>&1
backend install install "$T/a/app-2.rpm" $P2
backend added app-0:2-1.noarch $P2 fresh
check "... but not one that replaced a build from plain rpm" says '^added: False'
dnf install -y "$T/a/app-3.rpm"
check "an upgrade to an older version does nothing" \
    backend install upgrade "$T/a/app-2.rpm" $P3
check "... and keeps the newer one" is "$(installed)" "app-3"
new_root
dnf install -y "$T/a/victim-1.rpm"
backend preview install "$T/a/other-1.rpm"
check "it shows a package that would be replaced" \
    is "$(cat "$T/out")" "install other 0:1-1 noarch @commandline victim"
backend preview install "$T/a/uses-1.rpm"
check "it reports a missing dependency" says '^PreviewFailed: .*'
check "... without advice to skip it" refused says 'skip-broken|allowerasing'

}

newer_metadata() {
echo "== newer repository metadata"
make_repo() {                               # make_repo <version of lib> [obsoleted package]
    local d=$T/live rpm=lib-$1.rpm obsoletes=
    rm -rf "$T/live"
    mkdir -p "$d/repodata"
    cp "$T/a/lib-1.rpm" "$T/a/lib-2.rpm" "$d/"
    [ $# -lt 2 ] || obsoletes="<rpm:obsoletes><rpm:entry name=\"$2\"/></rpm:obsoletes>"
    cat >"$d/repodata/primary.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<metadata xmlns="http://linux.duke.edu/metadata/common" xmlns:rpm="http://linux.duke.edu/metadata/rpm" packages="1"><package type="rpm"><name>lib</name><arch>noarch</arch><version epoch="0" ver="$1" rel="1"/><checksum type="sha256" pkgid="YES">$(sha256sum "$d/$rpm" | cut -c1-64)</checksum><summary>t</summary><description>t</description><packager/><url/><time file="1" build="1"/><size package="$(stat -c%s "$d/$rpm")" installed="0" archive="124"/><location href="$rpm"/><format><rpm:license>MIT</rpm:license><rpm:vendor/><rpm:group/><rpm:buildhost/><rpm:sourcerpm/><rpm:header-range start="0" end="1"/><rpm:provides><rpm:entry name="lib" flags="EQ" epoch="0" ver="$1" rel="1"/></rpm:provides>$obsoletes</format></package></metadata>
XML
    local sum; sum=$(sha256sum "$d/repodata/primary.xml" | cut -c1-64)
    cat >"$d/repodata/repomd.xml" <<XML
<?xml version="1.0" encoding="UTF-8"?>
<repomd xmlns="http://linux.duke.edu/metadata/repo"><revision>$1</revision><data type="primary"><checksum type="sha256">$sum</checksum><open-checksum type="sha256">$sum</open-checksum><location href="repodata/primary.xml"/><timestamp>1</timestamp><size>$(stat -c%s "$d/repodata/primary.xml")</size></data></repomd>
XML
}
use_cache() {
    REPO=("--repofrompath=t,file://$T/live" --setopt=t.gpgcheck=0 --setopt=t.metadata_expire=172800
          --setopt=t.skip_if_unavailable=0
          "--setopt=cachedir=$T/$1" "--setopt=system_cachedir=$T/$1")
}
make_repo 1
new_root
use_cache cache-old
dnf install -y "$T/a/victim-1.rpm"          # fills the older cache
make_repo 2 victim
use_cache cache-new
dnf install --assumeno "$T/a/uses-1.rpm"
check "the newer metadata would replace an installed package" says 'replacing victim'
use_cache cache-old
backend preview install "$T/a/uses-1.rpm"
check "the preview with the older cache would not" \
    is "$(sort "$T/out")" "$(printf '%s\n' 'install uses 0:1-1 noarch @commandline' \
        'install-dependency lib 0:1-1 noarch t' | sort)"
index=$(echo "$T"/cache-old/t-*/solv/t.solv)
cp "$index" "$T/index"
echo "not an index" >"$index"
backend preview install "$T/a/uses-1.rpm"
check "an index that dnf5 cannot use does not stop the preview" says 'install-dependency lib 0:1-1'
check "... and the preview does not write to the cache" is "$(cat "$index")" "not an index"
cp "$T/index" "$index"
check "the install uses the older cache too" backend install install "$T/a/uses-1.rpm" $P1
check "... and the installed package stays" is "$(installed)" "lib-1 uses-1 victim-1"
use_cache cache-none
backend preview install "$T/a/app-1.rpm"
check "without a cache it says what to run" says 'sudo dnf makecache'
REPO=()
}

app_root() {                                # the app takes an empty database for a broken one
    new_root
    dnf install -y "$T/a/lib-1.rpm"
}
traced() {                                  # traced <installed version> [seen tid...]
    local version=$1; shift
    backend trace "app-0:$version-1.noarch" app-0:1-1.noarch "$(file_header "$T/a/app-1.rpm")" \
        $P1 "$@"
}
tid() { in_root -q --qf '%{INSTALLTID}' "$1"; }

updates() {
echo "== updates outside the app"
new_root
backend install install "$T/a/app-1.rpm" $P1
check "the app's own install" traced 1
check "... is ours" says '^trace: ours'
FIRST=$(tid app)
sleep 1
dnf install -y "$T/a/app-2.rpm"
traced 2 "$FIRST"
check "an update is followed" says '^trace: updated'
dnf mark -y dependency app
check "a changed reason is in the history" dnf history info last --json
check "... under that name" says 'Reason Change'
traced 2
check "... and changes nothing" says '^trace: updated'
dnf downgrade -y "$T/a/app-1.rpm"
check "a downgrade" is "$(installed)" "app-1"
traced 1
check "... is followed" says '^trace: updated'
dnf reinstall -y "$T/a/app-1.rpm"
dnf history info last --json
check "a reinstall" says '"action":"Reinstall"'
traced 1
check "... is followed" says '^trace: updated'
dnf reinstall -y "$T/b/app-1.rpm"
traced 1
check "... but not to another build with the same version" says '^RemovalRefused'
dnf install -y "$T/a/app-2.rpm"
traced 2
check "an update after that is followed" says '^trace: updated'
traced 2 5
check "... but not if a build was seen that the history does not know" says '^RemovalRefused'
dnf remove -y app
dnf install -y "$T/a/app-1.rpm"
traced 1
check "a removal and a new install are not followed" says '^RemovalRefused'

new_root
backend install install "$T/a/app-1.rpm" $P1
in_root -U --nosignature "$T/a/app-2.rpm" >"$T/out" 2>&1
traced 2
check "an update with plain rpm is not followed" says '^RemovalRefused'
dnf install -y "$T/a/app-3.rpm"
traced 3
check "... nor is the next one with dnf5" says '^RemovalRefused'
}

two_builds() {
echo "== two builds, and another name"
new_root
backend install install "$T/a/app-1.rpm" $P1
in_root -i --force --nosignature "$T/a/app-2.rpm" >"$T/out" 2>&1
check "two builds are installed" is "$(installed)" "app-1 app-2"
dnf install -y "$T/a/app-3.rpm"
check "an update replaces both" is "$(installed)" "app-3"
traced 3
check "... and is not followed, because nothing was interrupted" says '^RemovalRefused'

app_root
backend app install "$T/a/app-1.rpm"
in_root -i --force --nosignature "$T/a/app-2.rpm" >"$T/out" 2>&1
backend app status app
check "a second build from plain rpm is no interrupted update" \
    says '^status: changed .*cannot be followed'
rm -r "$HOME"; mkdir "$HOME"

app_root
backend app install "$T/a/app-1.rpm"
check "the app installs a package" is "$(installed)" "app-1 lib-1"
dnf install -y "$T/a/renamed-1.rpm"
check "a package with another name replaces it" is "$(installed)" "lib-1 renamed-1"
backend app status app
check "... and the app's is gone" says '^status: gone'
dnf remove -y renamed
in_root -i --nosignature "$T/a/app-1.rpm" >"$T/out" 2>&1
dnf install -y "$T/a/app-2.rpm"
backend app status app
check "what was seen as missing is never the app's again" says '^status: changed 2-1 .*removed'

app_root
rm -r "$HOME"; mkdir "$HOME"
backend app install "$T/a/app-1.rpm"
in_root -e app-0:1-1.noarch
sleep 1
in_root -i --nosignature "$T/a/app-1.rpm" >"$T/out" 2>&1
backend app status app
check "a new install with plain rpm is noticed" says '^status: changed'
sleep 1
dnf install -y "$T/a/app-2.rpm"
backend app status app
check "... and not forgotten after an update" says '^status: changed 2-1'
}

copy() {                                    # go on in a copy of the root folder and records
    rm -rf "$HOME"; cp -a "$T/saved-home" "$HOME"
    cp -a "$SAVED" "$SAVED-$1"; ROOT=$SAVED-$1
}
wait_for() {                                # wait_for <packages>
    for _ in $(seq 100); do [ "$(installed)" = "$1" ] && return; sleep 0.2; done
    echo "still: $(installed)" >>"$T/out"; false
}

interrupted() {
echo "== an interrupted update"
app_root
backend app install "$T/a/slow-1.rpm"
backend app status slow
check "the app's own install is ours" says '^status: ours 1-1'
unshare -r /usr/bin/dnf5 "--installroot=${ROOT:?}" --use-host-config '--disablerepo=*' \
    install -y "$T/a/slow-2.rpm" >"$T/slow" 2>&1 &
local child=$!
wait_for "lib-1 slow-1 slow-2"
backend app status slow
check "during an update there are two builds" says '^Unfinished: .*two versions'
backend app forget slow
check "... and the package stays on the list" says '^Unfinished'
kill -KILL $child
wait $child 2>/dev/null
dnf history info last --json
check "dnf5 was killed" says '"status":"Started"'
check "... and both builds stay" is "$(installed)" "lib-1 slow-1 slow-2"
touch "$ROOT/fast"
SAVED=$ROOT
cp -a "$HOME" "$T/saved-home"
copy one
in_root -e slow-0:1-1.noarch
backend app status slow
check "with one build left, nothing can be said for now" says '^Unfinished: An update was inter'
copy newer
backend app install "$T/a/slow-3.rpm"
check "the app can install the next version" is "$(installed)" "lib-1 slow-3"
backend app status slow
check "... which stays the app's" says '^status: ours 3-1'
check "... and can be uninstalled" backend app uninstall slow
check "... completely" is "$(installed)" "lib-1"
copy again
backend app install "$T/a/slow-2.rpm"
check "the same version again" says '^mode: repair'
check "... leaves only that one" is "$(installed)" "lib-1 slow-2"
backend app status slow
check "... which is the app's" says '^status: ours 2-1'
copy end
dnf install -y "$T/a/slow-3.rpm"
check "the next update replaces both" is "$(installed)" "lib-1 slow-3"
dnf history info last --json
check "... in two rows" is "$(grep -c '"action":"Replaced"' "$T/out")" 2
backend app status slow
check "... and settles it" says '^status: updated 3-1'
}

failed_updates() {
echo "== an update that failed"
app_root
backend app install "$T/a/bad-1.rpm"
check "a version whose script fails is not installed" refused dnf install -y "$T/a/bad-2.rpm"
dnf history info last --json
check "... which is in the history" says '"status":"Error"'
check "... and the old version stays" is "$(installed)" "bad-1 lib-1"
backend app status bad
check "... as the app's own" says '^status: ours 1-1'
backend app install "$T/a/bad-2.rpm"
check "it fails in the app too" is "$(installed)" "bad-1 lib-1"
backend app status bad
check "... and changes nothing" says '^status: ours 1-1'
backend app install "$T/a/bad-3.rpm"
check "the next version, of another vendor, can be installed" is "$(installed)" "bad-3 lib-1"
backend app status bad
check "... and is ours" says '^status: ours 3-1'
check "... and can be uninstalled" backend app uninstall bad
check "... completely" is "$(installed)" "lib-1"

for other in badpre badpost; do
    app_root
    rm -r "$HOME"; mkdir "$HOME"
    backend app install "$T/a/app-1.rpm"
    dnf install -y "$T/a/app-2.rpm" "$T/a/$other-1.rpm"
    backend app status app
    check "an update beside a package with a failing script ($other) is followed" \
        says '^status: updated 2-1'
    backend app install "$T/a/app-3.rpm"
    backend app status app
    check "... and the next version is ours" says '^status: ours 3-1'
done
}

killed_install() {
echo "== the app's own install, killed near its end"
app_root
backend app install "$T/a/late-1.rpm" &
local child=$!
wait_for "late-1 lib-1"
pkill -KILL -f -- "--installroot=$ROOT "
wait $child
check "dnf5 was killed while the app waited" says 'mode: install'
dnf history info last --json
check "... and says so" says '"status":"Started"'
backend app status late
check "the package is the app's" says '^status: ours 1-1'
touch "$ROOT/fast"
check "... and can be uninstalled" backend app uninstall late

app_root
rm -r "$HOME"; mkdir "$HOME"
/usr/bin/python3 -I "$T/backend.py" "$PROJECT" "$ROOT" "" app install "$T/a/late-1.rpm" \
    >"$T/killed" 2>&1 &
child=$!
wait_for "late-1 lib-1"
kill -KILL $child
backend app cleanup
check "Clean up waits while dnf5 runs" says 'still working'
pkill -KILL -f -- "--installroot=$ROOT "
wait $child 2>/dev/null
sleep 0.5
check "then it finishes the record" backend app cleanup
backend app status late
check "... and the package is the app's" says '^status: ours 1-1'
}

ghost_file() {
echo "== a ghost file"
app_root
backend app install "$T/a/ghost-1.rpm"
mkdir -p "$ROOT/var/lib/ghost"
echo mine >"$ROOT/var/lib/ghost/data"
dnf install -y "$T/a/ghost-2.rpm"
check "an update takes over an existing file" is "$(cat "$ROOT/var/lib/ghost/data")" mine
backend app status ghost
check "... and is followed" says '^status: updated 2-1'
check "the app uninstalls it" backend app uninstall ghost
check "... after naming the version and the file" \
    says '^removal: ghost-0:2-1.noarch updated /var/lib/ghost/data$'
check "... which rpm has deleted" refused test -e "$ROOT/var/lib/ghost/data"
check "... and takes it off the list" says '^records: 0'
check "... and removes nothing else" is "$(installed)" "lib-1"
}

beside() {
echo "== a package that is installed beside the old one"
app_root
dnf install -y "$T/a/kern-1.rpm"
backend app install "$T/a/kern-2.rpm"
check "the app says so" says '^Installed in addition'
check "... and both are there" is "$(installed)" "kern-1 kern-2 lib-1"

app_root
backend app install "$T/a/kern-1.rpm"
check "beside its own it is blocked" refused backend app install "$T/a/kern-2.rpm"
check "... with a reason" says '^blocker beside-own'
check "... and nothing changed" is "$(installed)" "kern-1 lib-1"
backend app status kern
check "... so the first one is still the app's" says '^status: ours 1-1'
check "... and can be uninstalled" backend app uninstall kern
}

for name in dnf5_and_rpm the_backend newer_metadata updates two_builds interrupted \
        failed_updates killed_install ghost_file beside; do
    part "$name"
done
for entry in "${PARTS[@]}"; do
    wait "${entry#*:}" || FAILED=1
    cat "$T/parts/${entry%%:*}/log"
done

echo "== this computer"
host_packages >"$T/host-after"
diff "$T/host-before" "$T/host-after" >"$T/out"
check "its own packages are unchanged" cmp -s "$T/host-before" "$T/host-after"

if [ $FAILED -eq 0 ]; then
    rm -rf "$T"
    echo "ALL PASSED"
else
    echo "FAILED, files kept in $T"
fi
exit $FAILED
