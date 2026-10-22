#!/bin/bash
# TSP 每日备份：① 推送自有 Gitea(origin) ② 导出 bundle 到 NAS ③ 数据快照 ④ 保留 30 天
# 设计说明：bundle 先在本地 staging 生成再复制到 NAS，避免 launchd 环境下直接写网络卷失败。
set -uo pipefail

REPO="/Users/admin/projects/tsp"
NAS="/Users/admin/data/projects/tsp-backup"
STAGE="$REPO/data/backup-staging"
KEEP=30
LOG="$REPO/data/backup.log"
TS=$(date +%Y-%m-%d)
STAMP=$(date +%Y%m%d-%H%M%S)

log() { echo "[$(date "+%F %T")] $*" >> "$LOG"; }

cd "$REPO" 2>/dev/null || { log "FATAL repo not found: $REPO"; exit 1; }
log "=== start head=$(git rev-parse --short HEAD) uid=$(id -u) ==="
log "diag: mount=$(mount | grep -c "/Users/admin/data (nfs") nas_dir=$([ -d "$NAS" ] && echo yes || echo no) nas_w=$([ -w "$NAS" ] && echo yes || echo no)"

# 1) 推送已提交内容到 Gitea（--all 与 --tags 参数互斥，必须分两次）
if git remote | grep -qx origin; then
  OK=1
  GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10" git push -q origin --all  >>"$LOG" 2>&1 || OK=0
  GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10" git push -q origin --tags >>"$LOG" 2>&1 || OK=0
  if [ "$OK" = "1" ]; then log "push OK -> $(git remote get-url origin)"; else log "push FAILED"; fi
else
  log "WARN 未配置 origin"
fi

# 2) 本地 staging 生成 bundle
mkdir -p "$STAGE" 2>/dev/null
B="$STAGE/tsp-code-$STAMP.bundle"
BUNDLE_OK=0
if git bundle create "$B" --all >>"$LOG" 2>&1 && git bundle verify "$B" >>"$LOG" 2>&1; then
  BUNDLE_OK=1; log "bundle built $(du -h "$B" | cut -f1)"
else
  log "bundle BUILD FAILED"
fi

# 数据快照（不可再生部分）
T="$STAGE/tsp-data-$STAMP.tgz"
if tar -czf "$T" -C "$REPO" .env data/user_data 2>/dev/null; then
  log "data snapshot $(du -h "$T" | cut -f1)"
else
  log "data snapshot FAILED"
fi

# 3) 复制到 NAS
D="$NAS/$TS"
if mkdir -p "$D" 2>/dev/null; then
  [ "$BUNDLE_OK" = "1" ] && cp "$B" "$D/" 2>>"$LOG" && log "bundle -> NAS $(basename "$B")"
  [ -f "$T" ] && cp "$T" "$D/" 2>>"$LOG" && log "data -> NAS $(basename "$T")"
  # 校验
  if [ -f "$D/$(basename "$B")" ] && [ "$(stat -f%z "$D/$(basename "$B")")" = "$(stat -f%z "$B")" ]; then
    log "NAS verify OK"
  else
    log "NAS verify FAILED (launchd 可能无网络卷权限)"
  fi
  find "$D" -name "*.lock" -delete 2>/dev/null
else
  log "WARN NAS 不可写，仅保留本地 staging"
fi

# 4) 清理 staging（保留最近 2 份）
ls -1t "$STAGE"/*.bundle 2>/dev/null | tail -n +3 | while read -r f; do rm -f "$f"; done
ls -1t "$STAGE"/*.tgz 2>/dev/null | tail -n +3 | while read -r f; do rm -f "$f"; done

# 5) NAS 轮转
COUNT=$(ls -1d "$NAS"/20*/ 2>/dev/null | wc -l | tr -d " ")
if [ "$COUNT" -gt "$KEEP" ]; then
  ls -1d "$NAS"/20*/ | sort | head -n $((COUNT-KEEP)) | while read -r old; do
    rm -rf "$old" && log "prune $(basename "$old")"
  done
fi

log "=== done dirty=$(git status --porcelain | wc -l | tr -d " ") ==="
