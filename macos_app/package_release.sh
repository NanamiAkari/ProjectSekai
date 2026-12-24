#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="${1:-v1.1.0}"
OUT_DIR="${2:-$ROOT/dist}"
PKG_NAME="PJSK-Auto-${VERSION}-macOS-arm64"
STAGE_DIR="$(mktemp -d)/${PKG_NAME}"

trap 'rm -rf "$(dirname "$STAGE_DIR")"' EXIT

cd "$ROOT"

echo "Building PJSK Auto.app (${VERSION})..."
PJSK_APP_VERSION="${VERSION#v}" python3 "$ROOT/macos_app/build_app.py"
codesign -v "$ROOT/PJSK Auto.app"

echo "Staging release package: $PKG_NAME"
mkdir -p "$STAGE_DIR" "$OUT_DIR"

ditto "$ROOT/PJSK Auto.app" "$STAGE_DIR/PJSK Auto.app"
cp "$ROOT/setup.sh" "$STAGE_DIR/setup.sh"
cp "$ROOT/首次安装.command" "$STAGE_DIR/首次安装.command"
cp "$ROOT/README.md" "$STAGE_DIR/README.md"
cp "$ROOT/requirements.txt" "$STAGE_DIR/requirements.txt"
cp "$ROOT/config.json" "$STAGE_DIR/config.json"
cp "$ROOT/run.py" "$STAGE_DIR/run.py"
cp "$ROOT/auto_ap.py" "$STAGE_DIR/auto_ap.py"

rsync -a --exclude '__pycache__' --exclude '*.pyc' --exclude '.DS_Store' "$ROOT/src/" "$STAGE_DIR/src/"
rsync -a --exclude '.DS_Store' "$ROOT/playtools_bridge/" "$STAGE_DIR/playtools_bridge/"
mkdir -p "$STAGE_DIR/data"

chmod +x "$STAGE_DIR/setup.sh" "$STAGE_DIR/首次安装.command" "$STAGE_DIR/playtools_bridge/install_bridge.sh" "$STAGE_DIR/auto_ap.py"

ZIP_PATH="$OUT_DIR/${PKG_NAME}.zip"
rm -f "$ZIP_PATH"
ditto -c -k --sequesterRsrc --keepParent "$STAGE_DIR" "$ZIP_PATH"

(
  cd "$OUT_DIR"
  shasum -a 256 "${PKG_NAME}.zip" > SHA256SUMS.txt
)

echo "Created release archive: $ZIP_PATH"
ls -lh "$ZIP_PATH" "$OUT_DIR/SHA256SUMS.txt"
cat "$OUT_DIR/SHA256SUMS.txt"
