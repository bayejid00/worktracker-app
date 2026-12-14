#!/bin/bash
# Builds assets/WorkTracker.icns from assets/icon.png (macOS only: needs sips + iconutil).
set -euo pipefail
cd "$(dirname "$0")/.."
SET=assets/WorkTracker.iconset
rm -rf "$SET" && mkdir -p "$SET"
for s in 16 32 128 256 512; do
  sips -z $s $s assets/icon.png --out "$SET/icon_${s}x${s}.png" >/dev/null
  sips -z $((s*2)) $((s*2)) assets/icon.png --out "$SET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$SET" -o assets/WorkTracker.icns
rm -rf "$SET"
echo "made assets/WorkTracker.icns"
