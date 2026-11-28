#!/usr/bin/env bash
set -euo pipefail

VENDOR_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$VENDOR_DIR/opencode"
OVERLAY="$VENDOR_DIR/opencode-overlay"
COMMIT="59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9"

if [ ! -d "$TARGET" ]; then
  git init "$TARGET"
  git -C "$TARGET" remote add origin https://github.com/anomalyco/opencode.git
  git -C "$TARGET" fetch --depth 1 origin "$COMMIT"
  git -C "$TARGET" checkout FETCH_HEAD
fi

if git -C "$TARGET" apply --check "$OVERLAY/internal.patch" 2>/dev/null; then
  git -C "$TARGET" apply "$OVERLAY/internal.patch"
fi

mkdir -p "$TARGET/packages/core/src/zrent"
cp -f "$OVERLAY/packages/core/src/zrent/plugin.ts" "$TARGET/packages/core/src/zrent/plugin.ts"
cp -f "$OVERLAY/packages/core/test/zrent-mode.test.ts" "$TARGET/packages/core/test/zrent-mode.test.ts"

cd "$TARGET"
bun install
cd "$TARGET/packages/core"
bun test test/zrent-mode.test.ts
