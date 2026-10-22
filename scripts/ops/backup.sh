#!/bin/bash
# TSP 每日备份：① 推送自有 Gitea(origin) ② 导出完整 bundle 到 NAS ③ 数据快照 ④ 保留 30 天
set -uo pipefail

REPO="/Users/admin/projects/tsp"
NAS="/Users/admin/data/projects/tsp-backup"
KEEP=30
LOG="$REPO/data/backup.log"
TS=$(date +%Y-%m-%d)
STAMP=$(date +%Y%m%d-%H%M%S)

log() { echo "[$(date "+%F %T")] $*" >> "$LOG"; }

cd "$REPO" 2>/dev/null || { log "FATAL repo not found: $REPO"; exit 1; }
log "=== backup start (head=$(git rev-parse --short HEAD)) ==="

# 1) 推送已提交内容到 Gitea
if git remote | grep -qx origin; then
  if GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=no -o ConnectTimeout=10" \
     git push -q origin --all --tags >>"$LOG" 2>&1; then
    log "push OK -> $(git remote get-url origin)"
  else
    log "push FAILED (Gitea 不可达？下次重试)"
  fi
else
  log "WARN 未配置 origin，跳过推送"
fi

# 2) bundle 到 NAS（NFS 不可建裸仓库，bundle 是单文件，已验证可行）
D="$NAS/$TS"
mkdir -p "$D" 2>/dev/null
if [ -d "$D" ]; then
  B="$D/tsp-code-$STAMP.bundle"
  if git bundle create "$B" --all >>"$LOG" 2>&1 && git bundle verify "$B" >>"$LOG" 2>&1; then
    chmod 600 "$B"
    log "bundle OK $(basename "$B") $(du -h "$B" | cut -f1)"
    T="$D/tsp-data-$STAMP.tgz"
    if tar -czf "$T" -C "$REPO" .env data/user_data 2>/dev/null; then
      chmod 600 "$T"; log "data OK $(basename "$T") $(du -h "$T" | cut -f1)"
    fi
  else
    log "bundle FAILED"
  fi
else
  log "WARN NAS 不可写，跳过 bundle"
fi

# 3) 轮转
COUNT=$(ls -1d "$NAS"/20*/ 2>/dev/null | wc -l | tr -d " ")
if [ "$COUNT" -gt "$KEEP" ]; then
  ls -1d "$NAS"/20*/ | sort | head -n $((COUNT-KEEP)) | while read -r old; do
    rm -rf "$old" && log "prune $(basename "$old")"
  done
fi

log "=== backup done (dirty=$(git status --porcelain | wc -l | tr -d " ") files) ==="
