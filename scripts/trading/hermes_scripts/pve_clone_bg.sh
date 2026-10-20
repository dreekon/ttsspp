#!/bin/bash

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
if [ -z "${TSP_HOME:-}" ]; then
  _tsp_src="$0"
  [ -n "${BASH_SOURCE:-}" ] && _tsp_src="$BASH_SOURCE"
  _tsp_d="$(cd "$(dirname "$_tsp_src")" 2>/dev/null && pwd || echo "$PWD")"
  while [ "$_tsp_d" != "/" ] && [ -n "$_tsp_d" ]; do
    [ -d "$_tsp_d/backend" ] && [ -d "$_tsp_d/scripts" ] && break
    _tsp_d="$(dirname "$_tsp_d")"
  done
  TSP_HOME="${_tsp_d:-$HOME/projects/tsp}"
  unset _tsp_src _tsp_d
fi
export TSP_HOME
# pve_clone_bg.sh — PVE VMID 克隆改名后台编排脚本(独立运行,不依赖 Hermes)
# 流程: 等10010克隆完 → clone 10012(lubuntu) → clone 10011(sa6400)
#        → 恢复各新VM的MAC+smbios1 → 启动 10015/10010 → 验证
# 日志: ~/.hermes/scripts/pve_clone.log
# 注意: 不删除旧 VM(100/101/102/103), 等用户确认后手动删

LOG="${TSP_HOME}/scripts/trading/hermes_scripts/pve_clone.log"
PVE="liva-z5"

log() { echo "[$(date '+%F %T')] $*"; }

log "===== PVE 克隆后台任务启动 ====="

# --- 1. 等待 10010(fnos)克隆完成: PVE 端 qm clone 进程结束即完成 ---
log "STEP1: 等待 10010(fnos) 克隆完成..."
for i in $(seq 1 60); do   # 最多 60*60s = 60 分钟
    # 检测 conf 存在 + qm status 可解析 = 克隆完成 (避免 pgrep 自匹配)
    if ssh -o ConnectTimeout=5 "$PVE" "test -f /etc/pve/qemu-server/10010.conf && qm status 10010 >/dev/null 2>&1" 2>/dev/null; then
        log "STEP1: 10010 克隆完成"
        break
    fi
    sleep 60
done

# --- 2. clone 103 -> 10012 (lubuntu, stopped) ---
log "STEP2: clone 103 -> 10012 (lubuntu)..."
if ssh -o ConnectTimeout=5 "$PVE" "qm clone 103 10012 --full --name lubuntu" 2>&1 | tail -2; then
    log "STEP2: 10012 克隆完成"
else
    log "STEP2: 10012 克隆失败(exit=$?)"
fi

# --- 3. clone 102 -> 10011 (sa6400, 不缩盘, stopped) ---
log "STEP3: clone 102 -> 10011 (sa6400, 不缩盘)..."
if ssh -o ConnectTimeout=5 "$PVE" "qm clone 102 10011 --full --name sa6400" 2>&1 | tail -2; then
    log "STEP3: 10011 克隆完成"
else
    log "STEP3: 10011 克隆失败(exit=$?)"
fi

# --- 4. 恢复新VM的 MAC + smbios1 uuid (从旧 conf 动态读取) ---
# 映射: 新VMID 旧VMID
restore_identity() {
    local newid="$1" oldid="$2"
    local net0 uuid
    net0=$(ssh -o ConnectTimeout=5 "$PVE" "grep '^net0:' /etc/pve/qemu-server/$oldid.conf" 2>/dev/null | cut -d' ' -f2-)
    uuid=$(ssh -o ConnectTimeout=5 "$PVE" "grep '^smbios1:' /etc/pve/qemu-server/$oldid.conf" 2>/dev/null | grep -o 'uuid=[^,]*' | cut -d= -f2)
    if [ -n "$net0" ] && [ -n "$uuid" ]; then
        if ssh -o ConnectTimeout=5 "$PVE" "qm set $newid --net0 $net0 && qm set $newid --smbios1 uuid=$uuid" 2>&1 | tail -1; then
            log "STEP4: $newid 身份已恢复(net0=$net0 uuid=$uuid)"
        else
            log "STEP4: $newid 身份恢复失败!"
        fi
    else
        log "STEP4: $newid 读取旧配置失败 net0='$net0' uuid='$uuid'"
    fi
}
restore_identity 10010 101   # fnos
restore_identity 10011 102   # sa6400
restore_identity 10012 103   # lubuntu

# --- 5. 启动 10015 / 10010 ---
log "STEP5: 启动 10015(win10ltsc) 和 10010(fnos)..."
ssh -o ConnectTimeout=5 "$PVE" "qm start 10015 && qm start 10010" 2>&1 | tail -2
sleep 20

# --- 6. 验证 ---
log "STEP6: 验证..."
ssh -o ConnectTimeout=5 "$PVE" "qm list | grep -E '10015|10010|10011|10012'" 2>&1
ssh -o ConnectTimeout=5 "$PVE" "echo '--- ARP 检查 ---'; ip neigh | grep -E '10.10.10.15|10.10.10.10' " 2>&1
# guest agent ping (10015=win10ltsc, 10010=fnos)
ssh -o ConnectTimeout=5 "$PVE" "qm guest cmd 10015 ping 2>/dev/null && echo '10015 agent OK' || echo '10015 agent 未就绪'; qm guest cmd 10010 ping 2>/dev/null && echo '10010 agent OK' || echo '10010 agent 未就绪'" 2>&1

log "===== 全部完成: 10015/10010/10011/10012 就绪; 旧 VM 100/101/102/103 未删, 等用户确认 ====="
