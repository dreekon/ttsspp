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
# 两融数据采集（18:10 触发）
VENV_PYTHON="${TSP_HOME}/scripts/trading/.venv/bin/python3"
BASE_DIR="${TSP_HOME}/scripts/trading/scripts"
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/margin_${DATE}.log"

mkdir -p "$LOG_DIR"
echo "===== 两融数据采集开始 $(date) =====" | tee "$LOG_FILE"
cd "$BASE_DIR"
$VENV_PYTHON collect_margin.py >> "$LOG_FILE" 2>&1
EXIT_CODE=$?

# 提取关键信息（macOS BSD grep 无 -P，改用 sed）
MARGIN=$(grep -o '两市合计: [0-9.]*亿' "$LOG_FILE" | tail -1 | sed 's/两市合计: //')
DATES=$(grep -o '补回 [0-9]* 天' "$LOG_FILE" | tail -1 | sed 's/补回 //;s/ 天//')
LATEST=$(grep -o '最新日期=[0-9-]*' "$LOG_FILE" | tail -1 | sed 's/最新日期=//')
ROWS=$(grep -o '总行数=[0-9]*' "$LOG_FILE" | tail -1 | sed 's/总行数=//')

echo "===== 采集结束 exit=$EXIT_CODE =====" | tee -a "$LOG_FILE"
echo "两融余额: ${MARGIN:-N/A} | 最新日期: ${LATEST:-N/A} | 累计: ${ROWS:-N/A}行" | tee -a "$LOG_FILE"
exit $EXIT_CODE