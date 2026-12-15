#!/bin/sh
# Build a .deb without elevated rights (dpkg-deb --root-owner-group).
# Usage: packaging/build-deb.sh [output-dir]
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
VERSION="$(python3 -c "import sys; sys.path.insert(0, '$ROOT'); import swoop; print(swoop.__version__)")"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/DEBIAN" "$STAGE/usr/lib/swoop" "$STAGE/usr/bin" \
    "$STAGE/usr/share/applications" \
    "$STAGE/usr/share/icons/hicolor/512x512/apps"
cp -R "$ROOT/swoop" "$ROOT/assets" "$STAGE/usr/lib/swoop/"
find "$STAGE" -name '__pycache__' -type d -exec rm -rf {} + 2>/dev/null || true
cat > "$STAGE/usr/bin/swoop" <<'EOF'
#!/bin/sh
PYTHONPATH="/usr/lib/swoop${PYTHONPATH:+:$PYTHONPATH}" exec python3 -m swoop "$@"
EOF
chmod 755 "$STAGE/usr/bin/swoop"
cp "$ROOT/packaging/app.swoop.Swoop.desktop" \
    "$STAGE/usr/share/applications/swoop.desktop"
sed -i 's/^Icon=.*/Icon=swoop/' "$STAGE/usr/share/applications/swoop.desktop"
for size in 16 24 32 48 64 128 256 512; do
    mkdir -p "$STAGE/usr/share/icons/hicolor/${size}x${size}/apps"
    cp "$ROOT/assets/icons/${size}x${size}/swoop.png" \
        "$STAGE/usr/share/icons/hicolor/${size}x${size}/apps/swoop.png"
done
cat > "$STAGE/DEBIAN/control" <<EOF
Package: swoop
Version: $VERSION
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.11)
Recommends: python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, gir1.2-atspi-2.0, xdg-desktop-portal, libsecret-tools
Maintainer: Swoop contributors
Description: Talk, it clicks. Linux voice+screen agent.
 Voice/text in, continuous screen frames to a planner model, streamed
 one-command-per-line execution under a safety gate. Dry-run default.
EOF
find "$STAGE" -type d -exec chmod 755 {} +
mkdir -p "$OUT"
dpkg-deb --root-owner-group --build "$STAGE" "$OUT/swoop_${VERSION}_all.deb"
echo "built $OUT/swoop_${VERSION}_all.deb"
