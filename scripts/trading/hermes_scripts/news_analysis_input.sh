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
# D4b: 分析素材生产 wrapper = merge去重(D2) + 行业拆分(D3)
# 时点: 14:10 / 18:40
# 产出: ${TSP_HOME}/scripts/trading/news/raw/analysis_input.json + sector_news.json
# 需求源: trading/docs/新闻管线改造-滚动24h增量链-20260904.md
set -u
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
mkdir -p "$LOG_DIR"
LOG="${LOG_DIR}/news_analysis_input_${DATE}.log"

PY=${TSP_HOME}/scripts/trading/.venv/bin/python3
SCRIPTS=${TSP_HOME}/scripts/trading/scripts
OUT_MERGE=${TSP_HOME}/scripts/trading/news/raw/analysis_input.json
OUT_SECTOR=${TSP_HOME}/scripts/trading/news/raw/sector_news.json

FAIL=0

( cd "$SCRIPTS" && "$PY" merge_analysis_input.py ) >> "$LOG" 2>&1
[ $? -eq 0 ] && [ -s "$OUT_MERGE" ] || FAIL=1

( cd "$SCRIPTS" && "$PY" news_sector_split.py ) >> "$LOG" 2>&1
[ $? -eq 0 ] && [ -s "$OUT_SECTOR" ] || FAIL=1

if [ "$FAIL" -eq 0 ]; then
  echo "$(date '+%F %T') news_analysis_input OK merge=$(wc -c < "$OUT_MERGE")B sector=$(wc -c < "$OUT_SECTOR")B" >> "$LOG"
  exit 0
else
  echo "$(date '+%F %T') news_analysis_input FAILED (merge/sector 任一产物缺失)" >> "$LOG"
  exit 1
fi
