#!/bin/bash
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BRIDGE_SRC="$PROJECT_ROOT/playtools_bridge/pjsk_touch_bridge.m"
BACKUP_DIR="$PROJECT_ROOT/data/playtools_backup"
PT_FW="$HOME/Library/Frameworks/PlayTools.framework"
PT_VER="$PT_FW/Versions/A"
PT_BIN="$PT_VER/PlayTools"
PT_ORIG="$PT_VER/PlayTools_orig"

if [[ "${1:-}" == "--restore" ]]; then
    if [[ ! -d "$BACKUP_DIR/PlayTools.framework" ]]; then
        echo "ERROR: No backup found at $BACKUP_DIR/PlayTools.framework" >&2
        exit 1
    fi
    rm -rf "$PT_FW"
    ditto "$BACKUP_DIR/PlayTools.framework" "$PT_FW"
    echo "Restored original PlayTools.framework from $BACKUP_DIR/PlayTools.framework"
    exit 0
fi

# 1. One-time pristine backup of original PlayTools.framework
mkdir -p "$BACKUP_DIR"
if [[ ! -d "$BACKUP_DIR/PlayTools.framework" ]]; then
    echo "Backing up original PlayTools.framework -> $BACKUP_DIR/PlayTools.framework"
    ditto "$PT_FW" "$BACKUP_DIR/PlayTools.framework"
fi

# 2. Ensure PlayTools_orig exists from pristine backup
if [[ ! -f "$PT_ORIG" ]]; then
    cp "$BACKUP_DIR/PlayTools.framework/Versions/A/PlayTools" "$PT_ORIG"
    chmod 755 "$PT_ORIG"
    install_name_tool -id "@loader_path/PlayTools_orig" "$PT_ORIG"
    codesign --force --sign - "$PT_ORIG"
fi

# 3. Compile Mac Catalyst re-export wrapper PlayTools binary
SDK_PATH="$(xcrun --show-sdk-path)"
TMP_OUT="$PT_VER/PlayTools.new"

echo "Compiling PJSK Multi-Touch Bridge into PlayTools.framework (SDK: $SDK_PATH)..."
clang -x objective-c -fobjc-arc -O2 -Wall -Wextra \
    -target arm64-apple-ios14.0-macabi \
    -isysroot "$SDK_PATH" \
    -isystem "$SDK_PATH/System/iOSSupport/usr/include" \
    -iframework "$SDK_PATH/System/iOSSupport/System/Library/Frameworks" \
    -dynamiclib \
    -install_name "@rpath/PlayTools.framework/PlayTools" \
    -Wl,-reexport_library,"$PT_ORIG" \
    -framework UIKit -framework Foundation -framework CoreGraphics \
    -o "$TMP_OUT" \
    "$BRIDGE_SRC"

mv "$TMP_OUT" "$PT_BIN"
chmod 755 "$PT_BIN"

# 4. Ad-hoc sign the binary and framework bundle
codesign --force --sign - "$PT_ORIG"
codesign --force --sign - "$PT_BIN"
codesign --force --sign - "$PT_FW"

echo "Installed PJSK Multi-Touch Bridge successfully!"
otool -L "$PT_BIN" | head -n 12
