#!/bin/bash
# Build the bundled hev-socks5-tunnel from the upstream tag, with ONE release's
# own toolchain.
#
#   tools/build_tunnel.sh <ubuntu-suite>     e.g.  tools/build_tunnel.sh jammy
#
# Why this exists.  The binary in data/bin is not a plain build of upstream:
# upstream's library half already takes a tunnel descriptor from its caller,
# but its main() never passed one, so the executable always opened /dev/net/tun
# itself -- which needs privilege.  PdaNet has NetworkManager create the card
# and hands the descriptor down in HEV_TUN_FD, so the no-password path rests on
# main() reading that variable.  That change lives in
# tools/hev-tun-fd-from-env.patch; the source tree it was first made in was
# lost, and the 1.0.7 binary could not be rebuilt from it.  From here on the
# binary is this tag plus that patch, nothing else.
#
# Why a release's own toolchain.  A binary built on a newer system asks for a
# newer glibc than older releases have (1.0.7's asked for 2.38, which 22.04
# does not have; the cause was GCC 15, whose headers turn strtoul into
# __isoc23_strtoul).  Built with 22.04's own GCC 11.4 the same source asks for
# glibc 2.34 at most, which every release from 22.04 up has.
#
# How it stays honest.  The build runs in a bubblewrap box that has no network,
# no host /tmp and no host home.  Every tool of the release -- gcc, cpp, as,
# ld, ar, strip, make -- is started through the release's OWN program loader
# with a library path that leads into the release's root only, because a tool
# of one release running on the loader and libc of another segfaults (that was
# measured, not assumed: the 22.04 assembler on this machine's libc).  The
# compiler is pointed at the release's root with --sysroot, so the headers,
# start files and libraries it uses can only be that release's.
#
# What it needs from you, once per release, with no root:
#   a scratch root holding that release's gcc, libc6-dev, binutils and make,
#   unpacked from its own .deb files.  The script makes one under its work
#   folder from the archive with apt-get, in a private config, and downloads
#   nothing else.  Pass --offline <root> to use one you already have.
#
#   tools/build_tunnel.sh jammy [--offline /path/to/root] [--out FILE]
set -u

SUITE="${1:-}"
OFFLINE=""
OUT=""
shift || true
while [ $# -gt 0 ]; do
    case "$1" in
        --offline) OFFLINE="$2"; shift 2 ;;
        --out) OUT="$2"; shift 2 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
done
if [ -z "$SUITE" ]; then
    sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2
fi

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
PATCH="$HERE/hev-tun-fd-from-env.patch"
TAG="2.20.0"
WORK="${TUNNEL_BUILD_WORK:-/tmp/pdanet-tunnel-build}"
mkdir -p "$WORK"

for tool in git bwrap patch dpkg-deb; do
    command -v "$tool" >/dev/null 2>&1 || { echo "$tool is not installed" >&2; exit 1; }
done

# ---------------------------------------------------------------- the source
SRC="$WORK/hev-socks5-tunnel-$TAG"
if [ ! -d "$SRC/.git" ]; then
    rm -rf "$SRC"
    git clone -q --branch "$TAG" --depth 1 \
        https://github.com/heiher/hev-socks5-tunnel.git "$SRC" || exit 1
    git -C "$SRC" submodule update -q --init --depth 1 --recursive || exit 1
fi
rm -rf "$WORK/tree"
mkdir -p "$WORK/tree"
git -C "$SRC" archive --format=tar --prefix=tree/ "$TAG" | tar -x -C "$WORK" || exit 1
# git archive leaves submodule folders empty; fill them with their pinned checkouts.
for sub in src/core third-part/hev-task-system third-part/lwip third-part/yaml; do
    mkdir -p "$WORK/tree/$sub"
    (cd "$SRC/$sub" && git archive --format=tar HEAD) | tar -x -C "$WORK/tree/$sub" || exit 1
done
# The pinned commits, written down so the binary can be traced back to them.
{
    echo "hev-socks5-tunnel $TAG $(git -C "$SRC" rev-parse --short HEAD)"
    git -C "$SRC" submodule status --recursive
    echo "+ tools/hev-tun-fd-from-env.patch"
} > "$WORK/tree/SOURCE.txt"

patch -d "$WORK/tree" -p1 --no-backup-if-mismatch -s < "$PATCH" || {
    echo "the patch does not apply to tag $TAG" >&2; exit 1; }
echo 75dbc1e > "$WORK/tree/.rev-id"
rm -rf "$WORK/tree/bin" "$WORK/tree/build" "$WORK/tree/third-part/"*/bin

# ------------------------------------------------------- the release's tools
REL_ROOT="$WORK/root-$SUITE"
if [ -n "$OFFLINE" ]; then
    REL_ROOT="$(cd "$OFFLINE" && pwd)"
elif [ ! -x "$REL_ROOT/usr/bin/gcc" ]; then
    echo "laying out $SUITE's toolchain in $REL_ROOT (downloads, installs nothing)"
    A="$WORK/apt-$SUITE"
    rm -rf "$REL_ROOT"; mkdir -p "$REL_ROOT" "$A/lists/partial" "$A/archives/partial"
    printf 'deb [trusted=yes] http://archive.ubuntu.com/ubuntu %s main universe\ndeb [trusted=yes] http://archive.ubuntu.com/ubuntu %s-updates main universe\n' \
        "$SUITE" "$SUITE" > "$A/sources.list"
    : > "$A/status"
    printf 'Dir::Etc::sourcelist "%s/sources.list";\nDir::Etc::sourceparts "-";\nDir::Etc::main "-";\nDir::Etc::parts "-";\nDir::State::lists "%s/lists";\nDir::Cache "%s/archives";\nDir::State::status "%s/status";\nAPT::Get::List-Cleanup "0";\nAPT::Install-Recommends "0";\nAcquire::Retries "2";\nAcquire::http::Timeout "30";\n' \
        "$A" "$A" "$A" "$A" > "$A/apt.conf"
    apt-get -c "$A/apt.conf" update -qq || exit 1
    apt-get -c "$A/apt.conf" -y -qq --download-only --no-install-recommends install \
        gcc libc6-dev binutils make >/dev/null || exit 1
    for deb in "$A"/archives/*.deb; do
        dpkg-deb -x "$deb" "$REL_ROOT" || exit 1
    done
fi
for tool in usr/bin/gcc usr/bin/make usr/bin/as usr/bin/ld usr/bin/ar usr/bin/strip; do
    [ -x "$REL_ROOT/$tool" ] || { echo "$REL_ROOT/$tool is missing; not a toolchain root" >&2; exit 1; }
done
[ -e "$REL_ROOT/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2" ] || {
    echo "$REL_ROOT has no loader; not a release root" >&2; exit 1; }
mkdir -p "$REL_ROOT/usr/local/include" "$REL_ROOT/usr/local/lib" "$REL_ROOT/home"

# ----------------------------------------------------------- inside the box
# Two wrappers stand between make and the release's tools: one starts a tool
# of the release through the release's own loader; the others are named as
# make and gcc expect to find them.
mkdir -p "$WORK/tree/.tools"
cat > "$WORK/tree/.tools/relrun" <<'EOF'
#!/bin/sh
# relrun <program of the release> [args...]
RL=/rel/lib/x86_64-linux-gnu
exec "$RL/ld-linux-x86-64.so.2" --library-path "$RL:/rel/usr/lib/x86_64-linux-gnu" "$@"
EOF
for t in gcc cpp ar strip make as ld; do
    printf '#!/bin/sh\nexec /work/.tools/relrun /rel/usr/bin/%s "$@"\n' "$t" \
        > "$WORK/tree/.tools/$t"
done
chmod +x "$WORK/tree/.tools/"*

bwrap --unshare-all --die-with-parent --new-session --dev /dev \
    --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --ro-bind /lib64 /lib64 \
    --ro-bind "$REL_ROOT" /rel --bind "$WORK/tree" /work --chdir /work \
    --setenv PATH "/work/.tools:/usr/bin:/bin" --setenv HOME /home \
    -- /work/.tools/make -j"$(nproc)" \
       CC="/work/.tools/gcc --sysroot=/rel" AR=/work/.tools/ar STRIP=/work/.tools/strip \
       PP="/work/.tools/cpp --sysroot=/rel" CFLAGS="--sysroot=/rel" \
       > "$WORK/build-$SUITE.log" 2>&1
rc=$?
if [ $rc -ne 0 ] || [ ! -x "$WORK/tree/bin/hev-socks5-tunnel" ]; then
    echo "the build failed; see $WORK/build-$SUITE.log" >&2
    tail -n 15 "$WORK/build-$SUITE.log" >&2
    exit 1
fi

NEW="$WORK/tree/bin/hev-socks5-tunnel"
FLOOR="$(objdump -T "$NEW" | grep -oE 'GLIBC_[0-9.]+' | sort -t. -k2,2n -k3,3n -u | tail -1)"
echo "built $("$NEW" --version 2>&1 | sed -n 2p)"
echo "glibc floor: $FLOOR   compiler: $(readelf -p .comment "$NEW" | grep -oE 'GCC: \([^)]*\)' | head -1)"

# The one check that matters for this program: the binary must know the
# descriptor variable at all.
if ! strings -n 6 "$NEW" | grep -qx 'HEV_TUN_FD'; then
    echo "the binary does not carry HEV_TUN_FD; the patch was not applied" >&2
    exit 1
fi

DEST="${OUT:-$ROOT/data/bin/hev-socks5-tunnel}"
if [ -f "$DEST" ] && ! cmp -s "$NEW" "$DEST"; then
    cp -p "$DEST" "$DEST.prev"
    echo "the previous binary is kept as $DEST.prev"
fi
cp "$NEW" "$DEST"
chmod 0755 "$DEST"
echo "installed as $DEST"
echo "source record: $WORK/tree/SOURCE.txt"
