#!/bin/bash
# 两融数据采集（18:10 触发）
VENV_PYTHON="/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3"
BASE_DIR="/vol1/1000/appdata/tsp/scripts/trading/scripts"
LOG_DIR="/vol1/1000/appdata/tsp/scripts/trading/logs"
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