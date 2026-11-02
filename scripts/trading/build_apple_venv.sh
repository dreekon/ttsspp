#!/bin/bash
# 重建 scripts/trading/.venv-apple —— 保留 Apple 签名的体检脚本解释器
#
# 为什么需要它（2026-10-21 实测）：
#   macOS 15 本地网络隐私按「责任进程归属」拦截访问私网的行为，
#   uv 装的 .venv/bin/python（adhoc 签名）在 Hermes gateway 上下文里
#   连不上内网 LGDB 10.10.10.15:7899（该地址 2026-11-01 已停服、读服务回迁
#   NAS 10.10.10.10:7899），报 [Errno 65] No route to host。
#   /usr/bin/python3（CommandLineTools, Identifier=com.apple.python3,
#   TeamIdentifier=59GAB85EFG）是 Apple 签名，在同一上下文里连通。
#   本脚本基于它建 venv，venv 的 bin/python3 真实路径仍指向 Apple 签名二进制，
#   因此既能用 venv 的 site-packages，又保留豁免。
#
# 用法： bash scripts/trading/build_apple_venv.sh
set -euo pipefail

TSP_HOME="${TSP_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
TARGET="${TSP_HOME}/scripts/trading/.venv-apple"

echo "[1/4] 检查 Apple 签名 python3"
PY="/usr/bin/python3"
[ -x "$PY" ] || { echo "  ✗ 找不到 $PY"; exit 1; }
"$PY" -VV
"$PY" -c "import sys; print('  →', sys.executable)"

echo "[2/4] 重建 venv: $TARGET"
rm -rf "$TARGET"
"$PY" -m venv "$TARGET"

echo "[3/4] 安装依赖"
# urllib3<2：Python 3.9 链的是 LibreSSL，urllib3 v2 会刷 NotOpenSSLWarning 污染 stderr
"$TARGET/bin/python3" -m pip install --disable-pip-version-check --quiet \
  "requests" "beautifulsoup4" "urllib3<2"

echo "[4/4] 验证"
"$TARGET/bin/python3" - <<'PY'
import sys, socket
print(f"  python = {sys.executable}")
import requests, bs4, urllib3
print(f"  requests={requests.__version__} bs4={bs4.__version__} urllib3={urllib3.__version__}")
s = socket.socket(); s.settimeout(6)
try:
    s.connect(("10.10.10.10", 7899)); print("  LGDB 10.10.10.10:7899 → TCP OK")
except Exception as e:
    print(f"  LGDB 10.10.10.10:7899 → FAIL {type(e).__name__}: {e}")
    print("  ⚠ 若在受限上下文失败，确认 /usr/bin/python3 的签名未失效")
finally:
    s.close()
PY

echo
echo "✅ 完成。体检脚本会自动优先使用该 venv："
echo "   ${TSP_HOME}/scripts/trading/scripts/system_health_check.sh"
