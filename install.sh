#!/usr/bin/env bash
# Install PdaNet for Linux into the user's home directory.
#
# No root is needed.  Everything lands under ~/.local and the desktop entry is
# refreshed through update-desktop-database when available.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
APPDIR="$PREFIX/share/pdanet-linux"
BINDIR="$PREFIX/bin"
APPSDIR="$PREFIX/share/applications"
ICONROOT="$PREFIX/share/icons/hicolor"

say() { printf '  %s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }

step "Checking dependencies"
missing=()
for tool in python3; do
    command -v "$tool" >/dev/null 2>&1 || missing+=("$tool")
done
if ! python3 -c 'import gi; gi.require_version("Gtk","4.0"); gi.require_version("Adw","1")' 2>/dev/null; then
    missing+=("python3-gi gir1.2-gtk-4.0 gir1.2-adw-1")
fi
if [ ${#missing[@]} -gt 0 ]; then
    printf 'Missing dependencies: %s\n' "${missing[*]}" >&2
    printf 'On Debian/Ubuntu:\n  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1\n' >&2
    exit 1
fi
say "python3 + GTK4 + libadwaita present"

step "Installing to $APPDIR"
mkdir -p "$APPDIR" "$BINDIR" "$APPSDIR"
rm -rf "$APPDIR/pdanet_linux"
cp -r "$HERE/pdanet_linux" "$APPDIR/"
cp -r "$HERE/data" "$APPDIR/" 2>/dev/null || true
chmod +x "$APPDIR"/data/bin/* 2>/dev/null || true
cp "$HERE/pdanet" "$APPDIR/pdanet"
chmod +x "$APPDIR/pdanet"
mkdir -p "$APPDIR/tools"
cp "$HERE/tools/diagnose.py" "$APPDIR/tools/diagnose.py"
chmod +x "$APPDIR/tools/diagnose.py"
cp "$HERE/tools/tcping.py" "$APPDIR/tools/tcping.py"
chmod +x "$APPDIR/tools/tcping.py"
say "package files copied"

step "Creating launcher"
cat > "$BINDIR/pdanet" <<LAUNCHER
#!/usr/bin/env bash
exec python3 -I -B "$APPDIR/pdanet" "\$@"
LAUNCHER
chmod +x "$BINDIR/pdanet"
cat > "$BINDIR/pdanet-diagnose" <<LAUNCHER2
#!/usr/bin/env bash
exec python3 -I -B "$APPDIR/tools/diagnose.py" "\$@"
LAUNCHER2
chmod +x "$BINDIR/pdanet-diagnose"
cat > "$BINDIR/pdanet-ping" <<LAUNCHER3
#!/usr/bin/env bash
exec python3 -I -B "$APPDIR/tools/tcping.py" "\$@"
LAUNCHER3
chmod +x "$BINDIR/pdanet-ping"
say "$BINDIR/pdanet"
say "$BINDIR/pdanet-diagnose"
say "$BINDIR/pdanet-ping"

step "Installing desktop entry and icons"
sed "s|^Exec=.*|Exec=$BINDIR/pdanet|; s|^TryExec=.*|TryExec=$BINDIR/pdanet|" \
    "$HERE/data/io.github.pdanet_linux.desktop" > "$APPSDIR/io.github.pdanet_linux.desktop"
chmod 644 "$APPSDIR/io.github.pdanet_linux.desktop"
# Every size the desktop asks for, plus the vector source.  A single 256px
# PNG is what makes an icon look soft in the panel, which wants 16 or 24.
copied=0
if [ -d "$HERE/data/icons/hicolor" ]; then
    while IFS= read -r png; do
        size="$(basename "$(dirname "$(dirname "$png")")")"
        mkdir -p "$ICONROOT/$size/apps"
        cp "$png" "$ICONROOT/$size/apps/io.github.pdanet_linux.png"
        copied=$((copied + 1))
    done < <(find "$HERE/data/icons/hicolor" -path '*/apps/*.png')
fi
# The tray icon goes into the theme's status directory, under its own name:
# the tray asks the session's icon theme for it by name, and a theme looks in
# hicolor/<size>/status.  It is copied as it is named, not renamed.
#
# Only the SVG is installed.  A symbolic icon is recoloured by the shell when
# it draws it, and only an SVG can be; a PNG at the same name wins the lookup
# at its own size and keeps its baked-in colour.  That is exactly why the
# icon was invisible on a dark panel (a #2e2e2e drawing on a #2b2b2b bar is a
# contrast of 1.03), so no PNG is written for it at any size.
while IFS= read -r svg; do
    rel="$(dirname "$(dirname "$svg")")"
    mkdir -p "$ICONROOT/$(basename "$rel")/status"
    cp "$svg" "$ICONROOT/$(basename "$rel")/status/$(basename "$svg")"
    copied=$((copied + 1))
done < <(find "$HERE/data/icons/hicolor" -path '*/status/*.svg' 2>/dev/null)
# Take away the drawings of earlier versions, and the rasters of 1.0.7 to
# 1.0.12.  A theme finds an icon by the name of its file, so a leftover
# pdanet-tray.png (1.0.6) or pdanet-tray-symbolic.png (1.0.7-1.0.12) is found
# before the SVG and brings back an icon that cannot follow the theme.  The
# package removes them on upgrade by itself (dpkg takes away what the old
# version owned and the new one does not ship); this installer has no dpkg,
# so it takes them away here.
removed=0
for size in 16x16 24x24 32x32 48x48 scalable; do
    for old in "$ICONROOT/$size/status/pdanet-tray.png" \
               "$ICONROOT/$size/status/pdanet-tray.svg" \
               "$ICONROOT/$size/status/pdanet-tray-symbolic.png"; do
        if [ -f "$old" ]; then
            rm -f "$old" && removed=$((removed + 1))
        fi
    done
done
if [ "$removed" -gt 0 ]; then
    say "removed $removed tray icon file(s) of the previous version, which do not follow the theme"
fi
if [ -f "$HERE/data/icons/app.svg" ]; then
    mkdir -p "$ICONROOT/scalable/apps"
    cp "$HERE/data/icons/app.svg" "$ICONROOT/scalable/apps/io.github.pdanet_linux.svg"
    copied=$((copied + 1))
fi
if [ "$copied" -gt 0 ]; then
    say "$copied icon files installed (16px to 512px, plus SVG and the tray icon)"
else
    say "no icons found to install"
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$APPSDIR" 2>/dev/null || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$PREFIX/share/icons/hicolor" 2>/dev/null || true
fi

step "Checking the tunnel component"
if [ -x "$APPDIR/data/bin/hev-socks5-tunnel" ]; then
    say "bundled hev-socks5-tunnel present"
elif command -v hev-socks5-tunnel >/dev/null 2>&1; then
    say "system hev-socks5-tunnel found: $(command -v hev-socks5-tunnel)"
else
    printf 'hev-socks5-tunnel is missing and could not be bundled.\n' >&2
    printf 'Build it from https://github.com/heiher/hev-socks5-tunnel and place it at\n' >&2
    printf '  %s\n' "$APPDIR/data/bin/hev-socks5-tunnel" >&2
    exit 1
fi

step "Checking the network stack"
if command -v nmcli >/dev/null 2>&1; then
    if [ "$(nmcli -t -f RUNNING general 2>/dev/null)" = "running" ]; then
        say "NetworkManager is running — the card will be created without root"
    else
        say "nmcli found but NetworkManager is not running; the app will ask for"
        say "administrator rights through pkexec/sudo instead"
    fi
else
    say "NetworkManager is not installed; the app will ask for administrator"
    say "rights through pkexec/sudo to create the network card"
fi

step "Removing connections left by older versions"
# Older builds created the card with ip/pkexec and left a persistent connection
# behind.  One that autoconnects would install a default route into a card
# nothing reads, which blackholes the machine, so clear it out now.
#
# Two things this step must never do, both learned the hard way:
#
# * It must not touch a connection that is in use.  The program's own
#   connection has the same name, and deleting it under a running program
#   cuts that desktop off the internet until the program reconnects.  So
#   only a connection that is NOT active is removed.
# * It must not run at all when the installer is pointed somewhere other
#   than the user's own ~/.local.  That is a test or a scratch install; its
#   files land under PREFIX, but nmcli always acts on the real system.
#   Running this installer with PREFIX=/tmp/something once deleted the live
#   connection of the desktop it was run on.
if [ "$PREFIX" = "$HOME/.local" ]; then
    for stale in pdanet pdanet-test; do
        if nmcli -t -f NAME,DEVICE con show 2>/dev/null | cut -d: -f1,2 | grep -qx "$stale:"; then
            nmcli con delete "$stale" >/dev/null 2>&1 \
                && say "removed stale connection '$stale' (it was not in use)"
        fi
    done
    say "no stale connections remain"
else
    say "skipped: PREFIX is not the user's own folder, so the system's connections are left alone"
fi

step "Fetching adb if needed"
if command -v adb >/dev/null 2>&1; then
    say "system adb found: $(command -v adb)"
elif [ -x "$APPDIR/tools/platform-tools/adb" ]; then
    say "bundled adb already present"
else
    say "no adb yet — PdaNet will offer to download it on first launch"
fi

step "Setting up the tray icon"
# The icon is shown by AyatanaAppIndicator3, the one tray library the GNOME
# tray host lists; it runs in a helper process of its own because it is bound
# to GTK3 and the program is GTK4.  It needs three packages.  The .deb depends
# on them; this installer has no root, so if the system lacks any of them they
# are vendored beside the app with apt-get download, the way the rest of this
# installer works.
VENDOR="$APPDIR/vendor"
TRAY_PACKAGES="gir1.2-ayatanaappindicator3-0.1 libayatana-appindicator3-1 gir1.2-gtk-3.0"
if python3 -I -c 'import gi; gi.require_version("AyatanaAppIndicator3","0.1"); import gi.repository.AyatanaAppIndicator3' 2>/dev/null; then
    say "tray library present — the close button hides to the tray"
else
    if [ -d "$VENDOR/girepository-1.0" ] && [ -n "$(ls -A "$VENDOR/girepository-1.0" 2>/dev/null)" ]; then
        say "tray library already vendored — the close button hides to the tray"
    elif command -v apt-get >/dev/null 2>&1 && command -v dpkg-deb >/dev/null 2>&1; then
        say "downloading the tray library (no root needed)"
        tmp="$(mktemp -d)"
        if ( cd "$tmp" && apt-get download $TRAY_PACKAGES >/dev/null 2>&1 ); then
            mkdir -p "$VENDOR/girepository-1.0" "$VENDOR/lib"
            for deb in "$tmp"/*.deb; do
                dpkg-deb -x "$deb" "$tmp/root" 2>/dev/null || true
            done
            # The typelibs, and every shared object the tray needs that the
            # system does not already have: the tray library, its indicator
            # and ido libraries, and the menu library.  GTK3 itself is left to
            # the system -- it is large, and a second copy beside the app
            # would not be the one the typelib expects.
            find "$tmp/root" -name '*.typelib' -exec cp {} "$VENDOR/girepository-1.0/" \; 2>/dev/null || true
            for soname in libayatana-appindicator3 libayatana-indicator3 libayatana-ido3-0.4 \
                          libdbusmenu-glib libdbusmenu-gtk3; do
                find "$tmp/root" -name "${soname}*.so*" -exec cp -a {} "$VENDOR/lib/" \; 2>/dev/null || true
            done
            if [ -n "$(ls -A "$VENDOR/girepository-1.0" 2>/dev/null)" ]; then
                say "tray library vendored into $VENDOR — the close button hides to the tray"
            else
                say "download failed — with no tray icon the close button quits the app"
            fi
        else
            say "download failed — with no tray icon the close button quits the app"
        fi
        rm -rf "$tmp"
    else
        say "no apt-get — with no tray icon the close button quits the app"
    fi
fi

cat <<EOF

Done.

  Run it:        $BINDIR/pdanet
  Or from menu:  "PdaNet"

Uninstall with: $HERE/uninstall.sh
EOF
