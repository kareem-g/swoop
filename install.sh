#!/bin/sh
# Swoop user-local install: no elevated rights, any distro with
# Python 3.11+. Installs into ~/.local/share/swoop (venv + app),
# ~/.local/bin/swoop, a desktop entry, and the icon.
set -eu

SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${SWOOP_PREFIX:-$HOME/.local/share/swoop}"
BIN_DIR="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
ICON_BASE="$HOME/.local/share/icons/hicolor"

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "python3 not found. Install Python 3.11+ with your package manager, then re-run." >&2
    exit 1
fi
"$PYTHON" - <<'PY'
import sys
if sys.version_info < (3, 11):
    sys.exit(f"Swoop needs Python 3.11+, found {sys.version.split()[0]}")
PY

echo "Installing Swoop to $PREFIX"
mkdir -p "$PREFIX" "$BIN_DIR" "$APP_DIR" "$ICON_BASE"
rm -rf "$PREFIX/app"
mkdir -p "$PREFIX/app"
cp -R "$SRC/swoop" "$PREFIX/app/"
cp -R "$SRC/assets" "$PREFIX/app/" 2>/dev/null || true
find "$PREFIX/app" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

if [ ! -x "$PREFIX/venv/bin/python" ]; then
    # --system-site-packages so distro PyGObject/GTK is visible in the venv.
    "$PYTHON" -m venv --system-site-packages "$PREFIX/venv" 2>/dev/null \
        || "$PYTHON" -m venv "$PREFIX/venv"
fi

cat > "$BIN_DIR/swoop" <<EOF
#!/bin/sh
exec "$PREFIX/venv/bin/python" -m swoop "\$@"
EOF
# The module lives in $PREFIX/app; make it importable via a .pth file.
SITE="$("$PREFIX/venv/bin/python" -c 'import site; print(site.getsitepackages()[0])')"
printf '%s\n' "$PREFIX/app" > "$SITE/swoop-app.pth"
chmod +x "$BIN_DIR/swoop"

for size in 16 24 32 48 64 128 256 512; do
    mkdir -p "$ICON_BASE/${size}x${size}/apps"
    cp "$SRC/assets/icons/${size}x${size}/swoop.png" \
        "$ICON_BASE/${size}x${size}/apps/swoop.png" 2>/dev/null \
        || cp "$SRC/assets/icon.png" \
            "$ICON_BASE/${size}x${size}/apps/swoop.png" 2>/dev/null \
        || true
done
command -v gtk-update-icon-cache >/dev/null 2>&1 \
    && gtk-update-icon-cache -q "$ICON_BASE" 2>/dev/null || true
cat > "$APP_DIR/swoop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Swoop
Comment=Talk, it clicks.
Exec=$BIN_DIR/swoop gui
Icon=swoop
Terminal=false
Categories=Utility;Accessibility;
Keywords=voice;agent;automation;assistant;
StartupNotify=true
StartupWMClass=app.swoop.Swoop
EOF
chmod +x "$APP_DIR/swoop.desktop"
# Desktop icon too, when a Desktop folder exists (GNOME needs the
# file executable + trusted metadata to show/launch it).
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DESKTOP_DIR" ]; then
    cp "$APP_DIR/swoop.desktop" "$DESKTOP_DIR/Swoop.desktop"
    chmod +x "$DESKTOP_DIR/Swoop.desktop"
    command -v gio >/dev/null 2>&1 && \
        gio set "$DESKTOP_DIR/Swoop.desktop" \
            metadata::trusted true 2>/dev/null || true
    echo "Desktop icon: $DESKTOP_DIR/Swoop.desktop"
fi
command -v update-desktop-database >/dev/null 2>&1 \
    && update-desktop-database "$APP_DIR" 2>/dev/null || true

# Autostart fallback (works with or without a systemd user session):
# only created when the user asks for it.
if [ "${SWOOP_AUTOSTART:-}" = "1" ]; then
    mkdir -p "$HOME/.config/autostart"
    cp "$APP_DIR/swoop.desktop" "$HOME/.config/autostart/swoop.desktop"
    echo "Autostart entry written to ~/.config/autostart/swoop.desktop"
fi

echo
echo "Done. Next:"
echo "  swoop doctor     # what works here, exact fix commands for the rest"
echo "  swoop demo       # scripted offline dry-run, no key needed"
echo "  swoop gui        # the desktop app"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "Note: $BIN_DIR is not on your PATH; add it or call $BIN_DIR/swoop" ;;
esac
