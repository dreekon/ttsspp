#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
09:30 竞价快报 + 原油夜盘分析
- 空仓：只推原油夜盘走势
- 有持仓：推持仓开盘分析 + 原油夜盘
"""
import os, re, sys, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from datetime import datetime

def get_futures(code):
    """新浪期货行情"""
    url = f"https://hq.sinajs.cn/list={code}"
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://finance.sina.com.cn"
        })
        r = urllib.request.urlopen(req, timeout=5)
        t = r.read().decode('gbk', errors='replace')
        m = re.search(r'="(.*)"', t)
        if m:
            parts = m.group(1).split(',')
            return parts
    except:
        pass
    return None

def get_crude_oil_analysis():
    """原油夜盘分析"""
    lines = []
    brn = get_futures('hf_OIL')
    cl = get_futures('hf_CL')
    sc = get_futures('nf_SC0')
    
    now = datetime.now()
    lines.append("━" * 40)
    lines.append(f"  🛢️ 原油夜盘 · {now.strftime('%m-%d %H:%M')}")
    lines.append("━" * 40)
    
    if brn and brn[0]:
        price = float(brn[0])
        prev = float(brn[7]) if brn[7] else 0
        high = float(brn[4]) if brn[4] else 0
        low = float(brn[5]) if brn[5] else 0
        pct = (price/prev - 1)*100 if prev > 0 else 0
        lines.append(f"\n📈 布伦特原油: {price:.3f}")
        lines.append(f"   昨收 {prev:.3f}  最高 {high:.3f}  最低 {low:.3f}")
        if pct > 3:
            lines.append(f"   涨幅 {pct:+.2f}% 🔥 大涨")
        elif pct > 1:
            lines.append(f"   涨幅 {pct:+.2f}% 🟢 上涨")
        elif pct > -1:
            lines.append(f"   涨跌 {pct:+.2f}% ⚪ 平盘")
        elif pct > -3:
            lines.append(f"   跌幅 {pct:+.2f}% 🟡 下跌")
        else:
            lines.append(f"   跌幅 {pct:+.2f}% 🔴 大跌")
    
    if cl and cl[0]:
        price = float(cl[0])
        prev = float(cl[7]) if cl[7] else 0
        pct = (price/prev - 1)*100 if prev > 0 else 0
        lines.append(f"\n📈 WTI原油: {price:.3f}  ({pct:+.2f}%)")
    
    if sc and sc[2]:
        price = float(sc[2])
        prev = float(sc[10]) if len(sc) > 10 and sc[10] else 0
        pct = (price/prev - 1)*100 if prev > 0 else 0
        lines.append(f"\n📈 上海原油: {price:.1f}  ({pct:+.2f}%)")
    
    # 综合判断
    if brn and brn[0] and cl and cl[0]:
        brn_pct = (float(brn[0])/float(brn[7]) - 1)*100 if float(brn[7]) > 0 else 0
        lines.append(f"\n📊 综合判断:")
        if brn_pct > 5:
            lines.append(f"   🔥 原油大涨 {brn_pct:.1f}%，今天A股油气板块大概率高开")
            lines.append(f"   如果持有原油LOF，关注开盘后是否有溢价回落，建议不追高")
        elif brn_pct > 2:
            lines.append(f"   🟢 原油上涨 {brn_pct:.1f}%，A股油气板块可能小幅高开")
            lines.append(f"   关注开盘后量能是否持续")
        elif brn_pct > -2:
            lines.append(f"   ⚪ 原油价格平稳，对A股影响有限")
        elif brn_pct > -5:
            lines.append(f"   🟡 原油下跌 {brn_pct:.1f}%，持有油气品种需警惕")
        else:
            lines.append(f"   🔴 原油大跌 {brn_pct:.1f}%，油气板块今日承压")
    
    return lines

def get_market_open():
    """大盘开盘情况"""
    lines = []
    try:
        indexes = {
            'sh000001': '上证指数',
            'sz399001': '深证成指',
            'sz399006': '创业板指',
        }
        for idx, name in indexes.items():
            market = "sh" if idx.startswith('sh') else "sz"
            code = idx[2:]
            url = f"http://qt.gtimg.cn/q={market}{code}"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            resp = urllib.request.urlopen(req, timeout=5)
            raw = resp.read().decode('gbk', errors='replace')
            parts = raw.split("~")
            if len(parts) > 45:
                open_p = float(parts[5]) if parts[5] else 0
                prev = float(parts[4]) if parts[4] else 0
                price = float(parts[3]) if parts[3] else 0
                pct = (price/prev - 1)*100 if prev > 0 else 0
                open_pct = (open_p/prev - 1)*100 if prev > 0 else 0
                lines.append(f"📊 {name}: 开盘 {open_p:.2f} ({open_pct:+.2f}%)  现价 {price:.2f} ({pct:+.2f}%)")
    except:
        pass
    return lines


def generate_report():
    lines = []
    now = datetime.now()
    lines.append("━" * 40)
    lines.append(f"  🌅 09:30 开盘竞价快报")
    lines.append(f"  {now.strftime('%Y-%m-%d %H:%M')}")
    lines.append("━" * 40)
    
    # 大盘开盘
    mkt = get_market_open()
    if mkt:
        lines.append("")
        lines.extend(mkt)
    
    # 原油夜盘分析
    lines.append("")
    lines.extend(get_crude_oil_analysis())
    
    lines.append("\n" + "━" * 40)
    lines.append(f"  下一次推送：11:30 午间扫描")
    lines.append("━" * 40)
    
    return "\n".join(lines)


if __name__ == "__main__":
    print(generate_report())