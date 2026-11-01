#!/bin/bash
# NAS 侧每日同步：等 .15 完成下载 -> 停 stockdb -> 拉数据 -> 修 CURRENT -> 起 stockdb
set -u
cd /vol1/1000/appdata/stockdb || exit 1
WIN="http://10.10.10.15:8000"
LOG=/vol1/1000/appdata/stockdb/nas_daily_sync.log

log() { echo "[$(date '+%F %T')] $*" | tee -a $LOG; }

log '===== nas daily sync start ====='

# 1. 前置检查：.15 的 HTTP 镜像是否活着
if ! curl -sf --max-time 10 "$WIN/health" >/dev/null 2>&1; then
  log 'ERROR: .15 HTTP mirror (8000) unreachable, abort'
  exit 2
fi
log 'step1: .15 mirror OK'

# 2. 等 .15 今天的 ready 标记（最多等 6 小时，每 3 分钟查一次）
log 'step2: waiting for .15 sync_ready marker (today)'
TODAY=$(date +%Y-%m-%d)
DEADLINE=$(( $(date +%s) + 6*3600 ))
READY=0
while [ $(date +%s) -lt $DEADLINE ]; do
  MARK=$(curl -s --max-time 10 "$WIN/sync_ready.json" 2>/dev/null)
  if echo "$MARK" | grep -q "$TODAY"; then
    log "  ready detected: $MARK"
    READY=1
    break
  fi
  log "  not ready yet (${MARK:-no marker}), retry in 180s"
  sleep 180
done
if [ "$READY" -ne 1 ]; then
  log 'ERROR: .15 did not signal ready within 6h, abort (stockdb keeps running)'
  exit 6
fi

# 3. 停 stockdb（释放 LevelDB 文件锁）
log 'step3: stopping stockdb.service'
systemctl stop stockdb.service
sleep 3

# 4. 拉数据
log 'step4: running stockdb_sync_from_win.sh'
if ! bash ./stockdb_sync_from_win.sh >> $LOG 2>&1; then
  log 'ERROR: sync script failed'
  systemctl start stockdb.service
  log 'stockdb.service restarted after failure'
  exit 3
fi

# 5. 修 CURRENT
log 'step5: syncing CURRENT files'
FIXED=0
for shard in data data1; do
  [ -d "$shard" ] || continue
  remote=$(curl -s --max-time 15 "$WIN/$shard/CURRENT" | tr -d '\r\n')
  if [ -z "$remote" ]; then
    log "  WARN: $shard/CURRENT empty from .15"
    continue
  fi
  local_cur=$(cat "$shard/CURRENT" 2>/dev/null | tr -d '\r\n')
  if [ "$local_cur" != "$remote" ]; then
    if [ ! -f "$shard/$remote" ]; then
      log "  ERROR: $shard CURRENT -> $remote but MANIFEST missing, abort"
      systemctl start stockdb.service
      exit 4
    fi
    printf '%s\n' "$remote" > "$shard/CURRENT"
    log "  $shard CURRENT: $local_cur -> $remote"
    FIXED=$((FIXED+1))
  fi
done
log "step5: CURRENT fixed=$FIXED"

# 6. 起 stockdb
log 'step6: starting stockdb.service'
systemctl start stockdb.service
sleep 8

# 7. 验证
if curl -sf --max-time 20 "http://127.0.0.1:7899/?cmd=vals&json=1&t=日k:000001" >/dev/null 2>&1; then
  log 'verify: stockdb read OK'
  log '===== nas daily sync done (rc=0) ====='
  exit 0
else
  log 'ERROR: stockdb not serving after restart'
  log '===== nas daily sync FAILED (rc=5) ====='
  exit 5
fi
