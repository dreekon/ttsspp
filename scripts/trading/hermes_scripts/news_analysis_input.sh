#!/bin/bash
# D4b: 分析素材生产 wrapper = merge去重(D2) + 行业拆分(D3)
# 时点: 14:10 / 18:40
# 产出: /vol1/1000/appdata/tsp/scripts/trading/news/raw/analysis_input.json + sector_news.json
# 需求源: trading/docs/新闻管线改造-滚动24h增量链-20260904.md
set -u
LOG_DIR="/vol1/1000/appdata/tsp/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
mkdir -p "$LOG_DIR"
LOG="${LOG_DIR}/news_analysis_input_${DATE}.log"

PY=/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3
SCRIPTS=/vol1/1000/appdata/tsp/scripts/trading/scripts
OUT_MERGE=/vol1/1000/appdata/tsp/scripts/trading/news/raw/analysis_input.json
OUT_SECTOR=/vol1/1000/appdata/tsp/scripts/trading/news/raw/sector_news.json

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
