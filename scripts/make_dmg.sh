#!/bin/bash
# Packages dist/WorkTracker.app into release/WorkTracker-<version>-arm64.dmg (drag-to-Applications layout).
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="${1:-dev}"
APP="dist/WorkTracker.app"
[ -d "$APP" ] || { echo "missing $APP - run: python setup.py py2app"; exit 1; }
STAGE="$(mktemp -d)"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"
mkdir -p release
OUT="release/WorkTracker-${VERSION}-arm64.dmg"
rm -f "$OUT"
hdiutil create -volname "WorkTracker ${VERSION}" -srcfolder "$STAGE" -ov -format UDZO "$OUT" >/dev/null
echo "built $OUT"
