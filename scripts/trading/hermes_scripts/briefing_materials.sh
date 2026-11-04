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
# 08:25 早报素材预采集（供 08:30 agent 早报 cron 只读文件，agent 不再自己跑脚本）
# 产出：${TSP_HOME}/scripts/trading/news/raw/briefing_materials.md
#   区块0 = premarket_facts.py 盘前事实（隔夜外盘/连板股/风险公告/停复牌/新股）
#   区块1 = daily_board_review_v6.py 复盘（LGDB 7899 读层）
#   区块2 = 增量新闻（fetch_incremental_news.py 拉取+解析，原早报agent第2步前移）
#   区块3 = 昨日新闻分析 md 头部（已分析内容去重用）
set -u

LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
OUT="${TSP_HOME}/scripts/trading/news/raw/briefing_materials.md"
FACTS_PY="${TSP_HOME}/scripts/ops/premarket_facts.py"
mkdir -p "$LOG_DIR" "$(dirname "$OUT")"

PY=${TSP_HOME}/scripts/trading/.venv/bin/python3
V6=${TSP_HOME}/scripts/trading/scripts/daily_board_review_v6.py
SCRIPTS=${TSP_HOME}/scripts/trading/scripts

# ── 步骤0：滚动24h分段采集（D1，产出 seg/YYYY-MM-DD_HHMM.json，供全链统一去重）──
( "${TSP_HOME}/scripts/trading/hermes_scripts/news_collect_seg.sh" ) >> "${LOG_DIR}/briefing_materials_${DATE}.log" 2>&1
echo "$(date '+%F %T') seg-collect rc=$?" >> "${LOG_DIR}/briefing_materials_${DATE}.log"

# ── 步骤A：拉增量新闻 + 解析成纯文本（原早报 agent 第2步，前移到模型外）──
INCR_JSON="$SCRIPTS/../news/raw/incremental_latest.json"
( cd "$SCRIPTS" && "$PY" fetch_incremental_news.py ) >> "${LOG_DIR}/briefing_materials_${DATE}.log" 2>&1
INCR_RC=$?
NEWS_BLOCK=""
if [ "$INCR_RC" -eq 0 ] && [ -s "$INCR_JSON" ]; then
  NEWS_BLOCK=$("$PY" - "$INCR_JSON" <<'PYEOF'
import json, sys
d = json.load(open(sys.argv[1]))
for cat in ['cn_finance','tech_business','en_finance']:
    items = d['categorized'].get(cat, [])
    if not items:
        continue
    print(f"### {cat}（{len(items)}条）")
    for i in items[:40]:
        print(f"[{i.get('feed_title','?')}] {i.get('title','')}")
    print()
for r in d.get('douyin_doubao', []):
    print(f"[豆包] {r.get('title','')}: {r.get('summary','')[:80]}")
PYEOF
)
fi
if [ -z "$NEWS_BLOCK" ]; then
  NEWS_BLOCK="(增量新闻不可用: fetch_rc=$INCR_RC)"
fi

# 区块0: 盘前事实（隔夜外盘 / 连板股 / 风险公告 / 停复牌 / 新股）
# eltdx + 腾讯 gtimg + 新浪期指。失败不阻断早报, 只留一行说明。
FACTS=""
if [ -f "$FACTS_PY" ]; then
  FACTS=$("$PY" "$FACTS_PY" 2>>"${LOG_DIR}/briefing_materials_${DATE}.log")
  FACTS_RC=$?
  if [ -z "$FACTS" ]; then
    FACTS="(盘前事实不可用: premarket_facts rc=$FACTS_RC)"
  fi
else
  FACTS="(盘前事实脚本缺失: $FACTS_PY)"
fi

{
echo "# 早报素材 · 生成于 $(date '+%Y-%m-%d %H:%M:%S')"
echo
echo "$FACTS"
echo
echo "## 区块1：昨日复盘（daily_board_review_v6，读 LGDB 7899）"
echo
# 过滤 urllib3/logging 噪声，只留报告正文
"$PY" "$V6" 2>&1 | grep -vE "NotOpenSSLWarning|warnings.warn|^2026-.*INFO \|" | head -80
V6RC=$?
echo
echo "## 区块2：增量新闻（昨日16:00 → 今晨，含豆包分析补充源）"
echo
echo "$NEWS_BLOCK"
echo
echo "## 区块3：最近新闻分析 md（路径与头部）"
echo
LATEST=$(ls -t "${TSP_HOME}/scripts/trading/news/"[0-9][0-9][0-9][0-9]-*.md 2>/dev/null | head -1)
if [ -n "$LATEST" ]; then
  echo "最近文件: $LATEST"
  echo '```'
  head -120 "$LATEST"
  echo '```'
else
  echo "(无历史新闻分析 md)"
fi
echo
echo "--- 素材结束 v6rc=$V6RC ---"
} > "$OUT" 2>> "${LOG_DIR}/briefing_materials_${DATE}.log"

RC=$?
echo "$(date '+%F %T') briefing_materials rc=$RC size=$(wc -c < "$OUT")" >> "${LOG_DIR}/briefing_materials_${DATE}.log"
exit $RC
