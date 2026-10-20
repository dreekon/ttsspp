#!/bin/bash
# tsp_repair_2026_lots.sh — 收盘后从 LGDB 重拉 2026 全分区日K (经 /100 transform 统一手口径)
# 一次性修复: 2026-01-05~09-07 是 LGDB 换源引入的股口径段, 09-08 起已是手。
# 重拉 [2026-01-01, today] 覆盖 2026 全分区 → 全库手口径一致 (2004-2025 本就是手)。
# 若与 TSP 盘后管道抢 run_slot (job 拒绝), 每 10 分钟重试, 最多 6 次 (1 小时)。
LOG=/tmp/tsp_repair_2026_lots.log
for i in 1 2 3 4 5 6; do
  echo "[$(date '+%H:%M:%S')] attempt $i" >> "$LOG"
  R=$(curl -s -m 30 -X POST http://127.0.0.1:3028/api/kline/repair_daily \
      -H "Content-Type: application/json" -d '{"start_date":"2026-01-01"}')
  echo "$R" >> "$LOG"
  echo "$R" | grep -q '"job_id"' && { echo "JOB_STARTED job_id=$(echo "$R" | grep -oE '\"job_id\":\"[^\"]*\"')" >> "$LOG"; exit 0; }
  sleep 600
done
echo "FAILED: 重试 6 次均未拿到 job_id" >> "$LOG"
exit 1
