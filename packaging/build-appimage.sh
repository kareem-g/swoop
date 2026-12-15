#!/bin/sh
# Build an AppImage (needs appimagetool on PATH).
# Note: portal/host integration still comes from the host system —
# capture, input consent, AT-SPI and the keyring are host services.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
APPDIR="$(mktemp -d)/Swoop.AppDir"
mkdir -p "$APPDIR/usr/lib/swoop" "$OUT"
cp -R "$ROOT/swoop" "$ROOT/assets" "$APPDIR/usr/lib/swoop/"
find "$APPDIR" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
cp "$ROOT/assets/icon.png" "$APPDIR/swoop.png"
cp "$ROOT/packaging/si.minicode.swoop.desktop" "$APPDIR/swoop.desktop"
sed -i 's/^Icon=.*/Icon=swoop/' "$APPDIR/swoop.desktop"
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
PYTHONPATH="$HERE/usr/lib/swoop${PYTHONPATH:+:$PYTHONPATH}" \
    exec python3 -m swoop "$@"
EOF
chmod +x "$APPDIR/AppRun"
ARCH="${ARCH:-x86_64}" appimagetool "$APPDIR" "$OUT/Swoop-x86_64.AppImage"
echo "built $OUT/Swoop-x86_64.AppImage (needs host python3.11+ and portals)"
