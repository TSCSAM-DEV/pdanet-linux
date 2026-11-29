#!/usr/bin/env bash
# Remove PdaNet for Linux from the user's home directory.
set -euo pipefail

PREFIX="${PREFIX:-$HOME/.local}"
APPDIR="$PREFIX/share/pdanet-linux"

printf 'Removing %s\n' "$APPDIR"
rm -rf "$APPDIR"
rm -f "$PREFIX/bin/pdanet"
rm -f "$PREFIX/bin/pdanet-diagnose"
rm -f "$PREFIX/share/applications/io.github.pdanet_linux.desktop"
for size in 16x16 24x24 32x32 48x48 64x64 128x128 256x256 512x512 scalable; do
    rm -f "$PREFIX/share/icons/hicolor/$size/apps/io.github.pdanet_linux.png" \
          "$PREFIX/share/icons/hicolor/$size/apps/io.github.pdanet_linux.svg"
done

# Drop the network card's connection, if one is still registered.  Left behind,
# it would autoconnect on the next login and point a default route at a card
# nothing reads.
if command -v nmcli >/dev/null 2>&1; then
    for stale in pdanet pdanet-test; do
        if nmcli -t -f NAME con show 2>/dev/null | cut -d: -f1 | grep -qx "$stale"; then
            nmcli con delete "$stale" >/dev/null 2>&1 \
                && printf "Removed network connection '%s'\n" "$stale"
        fi
    done
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$PREFIX/share/applications" 2>/dev/null || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$PREFIX/share/icons/hicolor" 2>/dev/null || true
fi

printf 'Done.\n'
