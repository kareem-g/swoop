#!/bin/sh
# Build an .rpm from a checkout (needs rpmbuild; no elevated rights).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
mkdir -p "$OUT"
cd "$ROOT"
rpmbuild -bb --define "_rpmdir $OUT" --define "_builddir $ROOT" \
    packaging/swoop.spec
echo "built under $OUT"
