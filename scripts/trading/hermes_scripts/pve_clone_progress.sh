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
# pve_clone_progress.sh — cron 进度推送: 日志有变化才输出(空输出=cron静默)
LOG="${TSP_HOME}/scripts/trading/hermes_scripts/pve_clone.log"
STATE="${TSP_HOME}/scripts/trading/.hermes/cache/pve_clone_state.hash"
mkdir -p "$(dirname "$STATE")"

[ -f "$LOG" ] || exit 0
H=$(md5 -q "$LOG" 2>/dev/null)
[ -z "$H" ] && exit 0
if [ -f "$STATE" ] && [ "$(cat "$STATE" 2>/dev/null)" = "$H" ]; then
    exit 0   # 无变化, 静默
fi
echo "$H" > "$STATE"
echo "【PVE 克隆进度】$(date '+%F %T')"
tail -12 "$LOG"
