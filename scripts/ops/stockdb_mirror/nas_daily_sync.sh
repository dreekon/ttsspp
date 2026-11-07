#!/bin/bash
# NAS 侧同步：.15 已发布新快照 -> 停 stockdb -> 拉数据 -> 修 CURRENT -> 起 stockdb
#             -> 采集每表水位并原子发布 current.json（D11–D13）
#
# 与旧版的区别：不再“等今天 ready，6 小时超时”。触发由 stockdb_watch.py 负责，
# 本脚本只处理「已经确认有新快照」的一次同步。EXPECTED_MANIFEST_SHA 由 watcher
# 传入；缺失时也接受，但会先做两次清单一致性校验。
set -u
cd /vol1/1000/appdata/stockdb || exit 1
WIN="http://10.10.10.15:8000"
LOG=/vol1/1000/appdata/stockdb/nas_daily_sync.log
SNAPSHOT_DIR=/vol1/1000/appdata/stockdb/snapshot
EXPECTED_SHA="${EXPECTED_MANIFEST_SHA:-}"

log() { echo "[$(date '+%F %T')] $*" | tee -a $LOG; }

manifest_sha() {
  curl -sf --max-time 120 "$WIN/manifest.txt" 2>/dev/null | tr -d '\r' | sha256sum | cut -d' ' -f1
}

log '===== nas daily sync start ====='

# 1. 前置检查：.15 的 HTTP 镜像是否活着
if ! curl -sf --max-time 10 "$WIN/health" >/dev/null 2>&1; then
  log 'ERROR: .15 HTTP mirror (8000) unreachable, abort'
  exit 2
fi
log 'step1: .15 mirror OK'

# 2. 清单稳定性：genman 正在重写时两次 sha 会不同，此时不能停服。
SHA1=$(manifest_sha)
sleep 15
SHA2=$(manifest_sha)
if [ -z "$SHA1" ] || [ "$SHA1" != "$SHA2" ]; then
  log "ERROR: manifest unstable or empty (${SHA1:0:12} != ${SHA2:0:12}), abort"
  exit 6
fi
if [ -n "$EXPECTED_SHA" ] && [ "$EXPECTED_SHA" != "$SHA2" ]; then
  log "WARN: expected ${EXPECTED_SHA:0:12} but mirror now ${SHA2:0:12}; syncing current mirror"
fi
MANIFEST_SHA="$SHA2"
log "step2: manifest stable ${MANIFEST_SHA:0:12}"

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
else
  log 'ERROR: stockdb not serving after restart'
  log '===== nas daily sync FAILED (rc=5) ====='
  exit 5
fi

# 8. 每表水位 + 原子发布（失败保留旧 current.json，并写 stale.json）
log 'step8: publishing table watermark snapshot'
if ! python3 /vol1/1000/appdata/stockdb/table_watermark.py \
      --base "$SNAPSHOT_DIR" --publish --source-manifest-sha "$MANIFEST_SHA" >>$LOG 2>&1; then
  log 'ERROR: watermark publish failed; current.json kept, stale.json written'
  log '===== nas daily sync FAILED (rc=7) ====='
  exit 7
fi

log '===== nas daily sync done (rc=0) ====='
exit 0
