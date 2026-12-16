#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

echo "=================================================="
echo "  PJSK AUTO · macOS 环境初始化脚本"
echo "=================================================="
echo "安装目录: $ROOT"
echo ""

# 1. Remove macOS Gatekeeper quarantine attribute (if downloaded from GitHub Releases)
if command -v xattr >/dev/null 2>&1; then
    echo "[1/4] 清理 macOS 下载隔离属性 (com.apple.quarantine)..."
    xattr -dr com.apple.quarantine "$ROOT" 2>/dev/null || true
fi

# 2. Check Xcode Command Line Tools (required for compiling UITouch bridge & Vision OCR)
echo "[2/4] 检查 Xcode Command Line Tools..."
if ! xcode-select -p >/dev/null 2>&1; then
    echo "⚠️  未检测到 Xcode Command Line Tools（安装 10 指触控桥和 Vision OCR 需要它）。"
    echo "   正在触发系统安装弹窗，请按提示完成安装后重新运行本脚本。"
    xcode-select --install 2>/dev/null || true
    exit 1
fi
echo "   ✓ Xcode CLT 已就绪: $(xcode-select -p)"

# 3. Pick Python 3 & create local isolated .venv
echo "[3/4] 配置本地 Python 虚拟环境 (.venv)..."
PY_BIN=""
for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)" /usr/bin/python3; do
    if [[ -n "$cand" && -x "$cand" ]]; then
        PY_BIN="$cand"
        break
    fi
done

if [[ -z "$PY_BIN" ]]; then
    echo "❌ 未找到 python3，请先安装 Python 3（例如 brew install python 或安装 Xcode CLT）。"
    exit 1
fi
echo "   使用解释器: $PY_BIN ($("$PY_BIN" --version 2>&1))"

if [[ ! -x "$ROOT/.venv/bin/python3" ]]; then
    "$PY_BIN" -m venv "$ROOT/.venv"
fi

"$ROOT/.venv/bin/python3" -m pip install --upgrade pip >/dev/null 2>&1 || true
"$ROOT/.venv/bin/python3" -m pip install -r "$ROOT/requirements.txt"
"$ROOT/.venv/bin/python3" -c "import PIL, numpy, requests; print('   ✓ 核心依赖校验通过: pillow / numpy / requests')"

# 4. Check PlayCover PlayTools.framework
echo "[4/4] 检查 PlayCover 触控桥状态..."
PT_FW="$HOME/Library/Frameworks/PlayTools.framework"
if [[ -d "$PT_FW" ]]; then
    if [[ "${1:-}" == "--with-bridge" ]]; then
        bash "$ROOT/playtools_bridge/install_bridge.sh"
    else
        echo "   ✓ 检测到 PlayTools.framework。"
        echo "   💡 启动应用后点击顶部「🔧 覆盖触控桥」（或执行 bash playtools_bridge/install_bridge.sh）即可启用 10 指原生触控。"
    fi
else
    echo "   ℹ️  尚未检测到 $PT_FW（请先安装 PlayCover 3.x 并导入 PJSK 日服 IPA）。"
fi

echo ""
echo "✅ 初始化完成！现在可以直接双击运行「PJSK Auto.app」。"
echo "⚠️  注意：请保持 PJSK Auto.app 与本目录内的 src/、playtools_bridge/ 在同一文件夹中。"
