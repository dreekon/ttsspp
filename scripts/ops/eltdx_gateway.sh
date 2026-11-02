#!/bin/bash
# eltdx 本地 HTTP 网关 —— 由 launchd com.tickflow.tsp.eltdx 常驻守护
#
# 为什么常驻而不是定时跑：TSP 的 PullScheduler 在进程内按 schedule_time 触发拉取，
# 那一刻网关必须活着，否则整轮拉取失败。
#
# 为什么用 scripts/trading/.venv：只有这个 venv 装了 eltdx（带 Mach-O x86_64 原生库）。
set -u
TSP_HOME="/Users/admin/projects/tsp"
cd "$TSP_HOME" || exit 1
PY="$TSP_HOME/scripts/trading/.venv/bin/python"
LOG="$TSP_HOME/data/eltdx-gateway.log"

echo "[$(date '+%F %T')] ===== eltdx gateway start =====" >> "$LOG"
exec "$PY" "$TSP_HOME/scripts/ops/eltdx_gateway.py" --port 8775 >> "$LOG" 2>&1
