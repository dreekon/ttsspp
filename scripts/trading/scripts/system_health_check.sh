#!/bin/bash

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
if [ -z "${TSP_HOME:-}" ]; then
  _tsp_src="$0"
  [ -n "${BASH_SOURCE:-}" ] && _tsp_src="$BASH_SOURCE"
  _tsp_d="$(cd "$(dirname "$_tsp_src")" 2>/dev/null && pwd || echo "$PWD")"
  while [ "$_tsp_d" != "/" ] && [ -n "$_tsp_d" ]; do
    [ -d "$_tsp_d/backend" ] && [ -d "$_tsp_d/scripts" ] && break
    _tsp_d="$(dirname "$_tsp_d")"
  done
  TSP_HOME="${_tsp_d:-$HOME/projects/tsp}"
  unset _tsp_src _tsp_d
fi
export TSP_HOME
# --- 解释器选择（2026-10-21）---
# macOS 15 本地网络隐私会按「责任进程归属」拦截未使用 Apple 签名的第三方二进制，
# 导致 uv 装的 .venv/bin/python3 在 Hermes gateway 上下文里连不上内网 LGDB
# (10.10.10.15:7899，该地址 2026-11-01 已停服、读服务回迁 NAS 10.10.10.10:7899)，
# 报 [Errno 65] No route to host。
# .venv-apple 基于 /usr/bin/python3 (CommandLineTools, Identifier=com.apple.python3,
# TeamIdentifier=59GAB85EFG) 建立，保留 Apple 签名，因而在受限上下文里也能连通私网。
# 优先用 .venv-apple，不存在则回退到原 .venv。
_APPLE_PY="${TSP_HOME}/scripts/trading/.venv-apple/bin/python3"
if [ -x "$_APPLE_PY" ]; then
  exec "$_APPLE_PY" ${TSP_HOME}/scripts/trading/scripts/system_health_check.py "$@"
fi
${TSP_HOME}/scripts/trading/.venv/bin/python3 ${TSP_HOME}/scripts/trading/scripts/system_health_check.py "$@"
