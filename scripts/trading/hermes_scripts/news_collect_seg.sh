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
# D4a: 新闻分段采集 wrapper（cron no_agent 调用）
# 时点: 14:00 / 18:30 / 08:25(由 briefing_materials.sh 并入调用)
# 产出: ${TSP_HOME}/scripts/trading/news/raw/seg/YYYY-MM-DD_HHMM.json（滚动24h窗口）
# 需求源: trading/docs/新闻管线改造-滚动24h增量链-20260904.md
set -u
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
mkdir -p "$LOG_DIR"
LOG="${LOG_DIR}/news_collect_seg_${DATE}.log"

PY=${TSP_HOME}/scripts/trading/.venv/bin/python3
SCRIPTS=${TSP_HOME}/scripts/trading/scripts
SEG_DIR=${TSP_HOME}/scripts/trading/news/raw/seg

mkdir -p "$SEG_DIR"
( cd "$SCRIPTS" && "$PY" collect_news_seg.py ) >> "$LOG" 2>&1
RC=$?

# 产物校验：今天有新 seg 文件且非空
LATEST=$(ls -t "$SEG_DIR"/${DATE}_*.json 2>/dev/null | head -1)
if [ "$RC" -eq 0 ] && [ -n "$LATEST" ] && [ -s "$LATEST" ]; then
  echo "$(date '+%F %T') news_collect_seg wrapper OK file=$LATEST size=$(wc -c < "$LATEST")" >> "$LOG"
  exit 0
else
  echo "$(date '+%F %T') news_collect_seg wrapper FAILED rc=$RC latest=$LATEST" >> "$LOG"
  exit 1
fi
