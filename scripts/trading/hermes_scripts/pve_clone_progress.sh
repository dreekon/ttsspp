#!/bin/bash
# pve_clone_progress.sh — cron 进度推送: 日志有变化才输出(空输出=cron静默)
LOG="/vol1/1000/appdata/tsp/scripts/trading/hermes_scripts/pve_clone.log"
STATE="/vol1/1000/appdata/tsp/scripts/trading/.hermes/cache/pve_clone_state.hash"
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
