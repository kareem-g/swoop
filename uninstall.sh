#!/bin/sh
# Remove the user-local Swoop install. Settings (~/.config/swoop) and
# run logs (~/.local/share/swoop/runs) are kept unless --purge is given.
set -eu
PREFIX="${SWOOP_PREFIX:-$HOME/.local/share/swoop}"
rm -f "$HOME/.local/bin/swoop"
rm -f "$HOME/.local/share/applications/swoop.desktop"
rm -f "$HOME/.config/autostart/swoop.desktop"
rm -f "$HOME/.local/share/icons/hicolor/512x512/apps/swoop.png"
rm -rf "$PREFIX/app" "$PREFIX/venv"
if [ "${1:-}" = "--purge" ]; then
    rm -rf "$PREFIX" "$HOME/.config/swoop"
    echo "Swoop removed, including settings and run logs."
else
    echo "Swoop removed. Settings and run logs kept (use --purge to delete)."
fi
