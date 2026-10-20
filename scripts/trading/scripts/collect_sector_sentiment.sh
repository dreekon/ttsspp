#!/bin/bash
# 板块情绪采集 wrapper — 调用 venv Python 跑主脚本（cron 用）
VENV_PYTHON="/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3"
BASE_DIR="/vol1/1000/appdata/tsp/scripts/trading/scripts"
LOG_DIR="/vol1/1000/appdata/tsp/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/sector_sentiment_${DATE}.log"

mkdir -p "$LOG_DIR"
echo "===== 板块情绪采集开始 $(date) =====" >> "$LOG_FILE"
cd "$BASE_DIR"
$VENV_PYTHON collect_sector_sentiment.py "$@" >> "$LOG_FILE" 2>&1
EXIT_CODE=$?

echo "===== 采集结束 exit=$EXIT_CODE $(date) =====" >> "$LOG_FILE"
exit $EXIT_CODE
