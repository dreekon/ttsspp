#!/bin/bash
# 19:00 合并复盘：板块持续性复盘 + 每日复盘
# - daily_board_report.py 自行发飞书卡片（不输出stdout）
# - daily_board_review_v6.py 输出 tee 到 stdout（cron no_agent 投递飞书）+ 日志
export FEISHU_APP_ID=cli_aabcf917e738dbd8
export FEISHU_APP_SECRET=kIYAd652lHSo0TpEQ9RyM8co7l4n12WC

LOG_DIR="/vol1/1000/appdata/tsp/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
mkdir -p "$LOG_DIR"

# 1. 板块持续性复盘（脚本内部发飞书卡片）
echo "===== 合并复盘开始 $(date) =====" | tee -a "${LOG_DIR}/board_review_${DATE}.log"
echo "--- 板块复盘 ---" | tee -a "${LOG_DIR}/board_review_${DATE}.log"
/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/daily_board_report.py >> "${LOG_DIR}/board_review_${DATE}.log" 2>&1
BC=$?

# 2. 每日复盘v6（tee 到 stdout → cron 投递飞书 + 日志；过滤 urllib3 warning 噪声）
echo "--- 每日复盘v6 ---" | tee -a "${LOG_DIR}/board_review_${DATE}.log"
/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/daily_board_review_v6.py 2>&1 | grep -vE "NotOpenSSLWarning|warnings.warn|^2026-.*INFO \|" | tee -a "${LOG_DIR}/board_review_${DATE}.log"
RC=$?

echo "===== 合并复盘结束 $(date) 板块exit=$BC 交易exit=$RC =====" | tee -a "${LOG_DIR}/board_review_${DATE}.log"

exit $((BC | RC))
