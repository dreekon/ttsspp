#!/bin/bash
# 15:10 收盘板块/概念数据采集 → daily_sectors + daily_concepts
# 使用 TradingAgents daily_review.py（自带venv激活 + 同花顺API采集 + 入库）
# 16:00 daily_board_report.sh 复盘需要此数据

TRADING_AGENTS="/vol1/1000/appdata/tsp/scripts/trading-agents"
LOG_DIR="/vol1/1000/appdata/tsp/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/collect_sectors_${DATE}.log"

mkdir -p "$LOG_DIR"

echo "===== 收盘板块/概念数据采集开始 $(date) =====" | tee -a "$LOG_FILE"
cd "$TRADING_AGENTS"
/usr/bin/python3 "${TRADING_AGENTS}/scripts/daily_review.py" >> "$LOG_FILE" 2>&1; E=$?
echo "===== 采集结束 $(date) exit=$E =====" | tee -a "$LOG_FILE"

# 提取关键信息
SECTORS=$(grep -oP '板块.*?写入 \K\d+' "$LOG_FILE" | tail -1)
CONCEPTS=$(grep -oP '概念.*?写入 \K\d+' "$LOG_FILE" | tail -1)
LATEST=$(grep -oP '最新日期: \K[\d-]+' "$LOG_FILE" | tail -1)
LATEST="${LATEST:-$(grep -oP '写入 \d+ 行.*?\K[\d-]+' "$LOG_FILE" | tail -1)}"

echo "板块: ${SECTORS:-N/A} · 概念: ${CONCEPTS:-N/A} · 最新: ${LATEST:-N/A} | exit=$E" | tee -a "$LOG_FILE"
exit $E
