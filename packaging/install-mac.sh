#!/bin/sh
# Swoop macOS install: user-local, no elevated rights, Python 3.11+.
# Installs into ~/.local/share/swoop (venv + app), ~/.local/bin/swoop,
# and ~/Applications/Swoop.app (a small bundle wrapping the venv GUI,
# so macOS permission prompts have a stable app to attach to).
#
# Optional extras (network, non-fatal if they fail):
#   Pillow                  installed by default (frame downscale);
#                           SWOOP_NO_EXTRAS=1 skips it
#   SWOOP_MAC_PYOBJC=1      also install pyobjc-framework-Quartz
#                           (scroll/drag/right-click without cliclick)
#   SWOOP_MAC_PYNPUT=1      also install pynput (CLI --live Esc-Esc)
set -eu

SRC="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="${SWOOP_PREFIX:-$HOME/.local/share/swoop}"
BIN_DIR="$HOME/.local/bin"
APP_BUNDLE="${SWOOP_APP_DIR:-$HOME/Applications}/Swoop.app"

if [ "$(uname -s)" != "Darwin" ]; then
    echo "install-mac.sh is for macOS. On Linux use ./install.sh" >&2
    exit 1
fi

PYTHON="${PYTHON:-python3}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "python3 not found. Install Python 3.11+ (python.org or" >&2
    echo "'brew install python'), then re-run." >&2
    exit 1
fi
if ! "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "Swoop needs Python 3.11+, found $("$PYTHON" -c 'import sys; print(sys.version.split()[0])')." >&2
    echo "The system python3 is often older; install a newer one" >&2
    echo "(python.org or 'brew install python') and re-run with" >&2
    echo "PYTHON=/path/to/python3 $0" >&2
    exit 1
fi
if ! "$PYTHON" -c 'import tkinter' 2>/dev/null; then
    echo "Note: this Python has no Tkinter, so 'swoop gui' will not" >&2
    echo "open (the CLI still works). A python.org build, or" >&2
    echo "'brew install python-tk', provides it." >&2
fi

echo "Installing Swoop to $PREFIX"
mkdir -p "$PREFIX" "$BIN_DIR" "$(dirname "$APP_BUNDLE")"
rm -rf "$PREFIX/app"
mkdir -p "$PREFIX/app"
cp -R "$SRC/swoop" "$PREFIX/app/"
cp -R "$SRC/assets" "$PREFIX/app/" 2>/dev/null || true
find "$PREFIX/app" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true

if [ ! -x "$PREFIX/venv/bin/python" ]; then
    "$PYTHON" -m venv "$PREFIX/venv"
fi
VENV_PY="$PREFIX/venv/bin/python"

# The module lives in $PREFIX/app; make it importable via a .pth file.
SITE="$("$VENV_PY" -c 'import site; print(site.getsitepackages()[0])')"
printf '%s\n' "$PREFIX/app" > "$SITE/swoop-app.pth"

cat > "$BIN_DIR/swoop" <<EOF
#!/bin/sh
exec "$VENV_PY" -m swoop "\$@"
EOF
chmod +x "$BIN_DIR/swoop"

# Optional extras. Pillow matters: Retina frames are huge without
# downscaling. Failure is a warning, not an install failure.
if [ "${SWOOP_NO_EXTRAS:-}" != "1" ]; then
    EXTRAS="Pillow"
    if [ "${SWOOP_MAC_PYOBJC:-}" = "1" ]; then
        EXTRAS="$EXTRAS pyobjc-framework-Quartz"
    fi
    if [ "${SWOOP_MAC_PYNPUT:-}" = "1" ]; then
        EXTRAS="$EXTRAS pynput"
    fi
    echo "Installing optional extras: $EXTRAS"
    # shellcheck disable=SC2086
    "$VENV_PY" -m pip install --quiet $EXTRAS \
        || echo "Warning: extras failed to install; Swoop still runs (frames stay full-size without Pillow)." >&2
fi

# ---- Swoop.app bundle -------------------------------------------------
echo "Building $APP_BUNDLE"
rm -rf "$APP_BUNDLE"
mkdir -p "$APP_BUNDLE/Contents/MacOS" "$APP_BUNDLE/Contents/Resources"

cat > "$APP_BUNDLE/Contents/MacOS/Swoop" <<EOF
#!/bin/sh
exec "$VENV_PY" -m swoop gui
EOF
chmod +x "$APP_BUNDLE/Contents/MacOS/Swoop"

VERSION="$("$VENV_PY" -c 'import swoop; print(swoop.__version__)' 2>/dev/null || echo 0.3.0)"
cat > "$APP_BUNDLE/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>Swoop</string>
    <key>CFBundleDisplayName</key>
    <string>Swoop</string>
    <key>CFBundleIdentifier</key>
    <string>app.swoop.Swoop</string>
    <key>CFBundleVersion</key>
    <string>$VERSION</string>
    <key>CFBundleShortVersionString</key>
    <string>$VERSION</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleExecutable</key>
    <string>Swoop</string>
    <key>CFBundleIconFile</key>
    <string>icon</string>
    <key>LSMinimumSystemVersion</key>
    <string>11.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSMicrophoneUsageDescription</key>
    <string>Swoop records your voice request when you use voice input.</string>
    <key>NSAppleEventsUsageDescription</key>
    <string>Swoop controls System Events to click and type in Drive mode.</string>
</dict>
</plist>
EOF

# Icon: assets/icon.png -> icon.icns via sips + iconutil when present.
if [ -f "$SRC/assets/icon.png" ] \
    && command -v sips >/dev/null 2>&1 \
    && command -v iconutil >/dev/null 2>&1; then
    ICONSET="$(mktemp -d)/icon.iconset"
    mkdir -p "$ICONSET"
    for size in 16 32 64 128 256 512; do
        sips -z "$size" "$size" "$SRC/assets/icon.png" \
            --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
        double=$((size * 2))
        sips -z "$double" "$double" "$SRC/assets/icon.png" \
            --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
    done
    if iconutil -c icns "$ICONSET" \
        -o "$APP_BUNDLE/Contents/Resources/icon.icns"; then
        echo "Icon built from assets/icon.png"
    else
        echo "Warning: iconutil failed; the app uses a generic icon." >&2
    fi
    rm -rf "$(dirname "$ICONSET")"
else
    echo "Note: sips/iconutil or assets/icon.png missing; generic icon."
fi

# Ad-hoc signature: gives the bundle a stable identity for the
# permission lists. Non-fatal when codesign is unavailable.
if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - "$APP_BUNDLE" 2>/dev/null \
        || echo "Note: ad-hoc codesign failed; continuing unsigned."
fi

echo
echo "Done. Next:"
echo "  swoop doctor     # probes Screen Recording + Accessibility"
echo "  swoop demo       # scripted offline dry-run, no key needed"
echo "  swoop gui        # the mac window (or open ~/Applications/Swoop.app)"
echo
echo "Permissions (System Settings -> Privacy & Security):"
echo "  Screen Recording -> enable Swoop (and Terminal, if you run"
echo "                      the CLI from a terminal), then reopen it"
echo "  Accessibility    -> enable Swoop (and Terminal likewise)"
echo "  Microphone       -> only for voice input"
echo "Full mouse control (move/drag/scroll/right-click) needs"
echo "cliclick ('brew install cliclick') or pyobjc"
echo "(SWOOP_MAC_PYOBJC=1 ./packaging/install-mac.sh)."
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "Note: $BIN_DIR is not on your PATH; add it or call $BIN_DIR/swoop" ;;
esac
