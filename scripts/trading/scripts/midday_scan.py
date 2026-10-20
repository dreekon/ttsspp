#!/usr/bin/env python3
"""
11:30 午间扫描（每天推送）
- 上午板块强弱扫描
- 情绪指标（涨停/跌停）
- 持仓状态检查
- 【建议：不买】纯观察，等14:30尾盘决策
"""
import os
import sys
import logging
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from trading_common import (
    get_sectors_realtime, get_market_snapshot, get_holdings_status,
    match_etf_for_sector, check_success_domain
)
from datetime import datetime
import lgdb_reader as lgdb
log = logging.getLogger(__name__)

def get_sentiment_today():
    """今日情绪指标（如已采集）"""
    try:
        today = datetime.now().strftime('%Y-%m-%d')
        target = today.replace('-', '')
        rows = lgdb.vals(lgdb.TABLE_SENTIMENT, target)
        rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        if not rows:
            return None
        r = rows[0]
        return (
            r.get("limit_up_count"),
            r.get("limit_down_count"),
            r.get("broken_up_count"),
            r.get("strong_count"),
        )
    except Exception:
        log.exception('get_sentiment_today failed')
        return None

def generate_report():
    lines = []
    now = datetime.now()
    lines.append("━" * 40)
    lines.append(f"  🌅 11:30 午间扫描")
    lines.append(f"  {now.strftime('%Y-%m-%d %H:%M')}")
    lines.append("━" * 40)
    lines.append("\n⚠️ 午间数据仅作观察，下午有30%反转概率，不构成买入建议\n")
    
    # 大盘
    m = get_market_snapshot()
    lines.append("📊 大盘上午状态:")
    if m.get('sh'):
        s = m['sh']
        lines.append(f"  沪指 {s['cur']:.2f} ({s['chg_pct']:+.2f}%)")
    if m.get('sz'):
        s = m['sz']
        lines.append(f"  深指 {s['cur']:.2f} ({s['chg_pct']:+.2f}%)")
    if m.get('cy'):
        s = m['cy']
        lines.append(f"  创业板 {s['cur']:.2f} ({s['chg_pct']:+.2f}%)")
    
    # 情绪
    sent = get_sentiment_today()
    if sent:
        lu, ld, bu, strong = sent
        ratio = f"{lu}/{ld}" if ld else f"{lu}/0"
        emotion = "🔥 强势" if lu>ld*3 else "🟢 活跃" if lu>ld else "🟡 一般" if lu>ld/2 else "🔴 疲弱"
        lines.append(f"\n📊 情绪指标（截至上午）:")
        lines.append(f"  涨停{lu} 跌停{ld} 炸板{bu} 比例 {ratio}  → {emotion}")
    
    # 板块 TOP10 & 领跌
    sectors = get_sectors_realtime()
    if sectors:
        lines.append(f"\n📈 上午强势板块 TOP8:")
        for s in sectors[:8]:
            etf = match_etf_for_sector(s['name'])
            etf_str = f" → {etf['name']}" if etf else ""
            sd = check_success_domain(s['name'])
            sd_str = f" 🏆" if sd else ""
            lines.append(f"  {s['rank']}. {s['name']:<10} {s['pct']:+.2f}% 净流入{s['capital_in']}亿{etf_str}{sd_str}")
        
        # 最弱
        weak_sectors = sorted(sectors, key=lambda x: x['pct'])[:5]
        lines.append(f"\n📉 上午最弱板块 TOP5（下午需警惕反弹陷阱）:")
        for s in weak_sectors:
            lines.append(f"  · {s['name']:<10} {s['pct']:+.2f}%")
    
    # 持仓状态
    hs = get_holdings_status()
    lines.append("\n" + "─" * 40)
    if hs['empty']:
        lines.append("💼 持仓状态: ✅ 空仓")
        lines.append("   打磨期继续保持，等14:30尾盘决策")
    else:
        lines.append("💼 持仓状态:")
        for item in hs['items']:
            pnl_icon = "🟢" if item['pnl_pct'] > 0 else "🔴" if item['pnl_pct'] < -5 else "🟡"
            lines.append(f"  {pnl_icon} {item['name']} 现价{item['cur']:.3f} 浮亏{item['pnl_pct']:+.2f}%")
        lines.append(f"\n  总浮盈亏: {hs['pnl']:+.0f}元 ({hs['pnl_pct']:+.2f}%)")
    
    lines.append("\n" + "━" * 40)
    lines.append("  ⏰ 下一次推送：14:30 尾盘决策")
    lines.append("  📋 那时才是操作时点，现在只观察")
    lines.append("━" * 40)
    
    return "\n".join(lines)

if __name__ == "__main__":
    print(generate_report())
