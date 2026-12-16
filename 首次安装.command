#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
bash "$ROOT/setup.sh"
echo ""
echo "正在启动 PJSK Auto.app ..."
open "$ROOT/PJSK Auto.app"
