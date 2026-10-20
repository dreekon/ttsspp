#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
collect_remote_aux.py — 辅助行情数据采集 → LGDB
采集内容(收盘后运行):
  1. 行业板块行情  → daily_sectors  (同花顺 thshy, 翻页 page=1,2 采集全量 90 个板块)
  2. 概念板块行情  → daily_concepts (同花顺 gnSection, 复用 daily_review.get_concept_data)
  3. 大盘指数      → daily_market   (腾讯 qt.gtimg.cn, 复用 daily_review.get_market_breadth)
  4. 北向资金      → north_bound    (同花顺 hsgtApi 分钟级累计净买入)
写入方式: LgdbClient.mset 按 lgdb_schema.py key 结构写中文表，幂等覆盖。
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()
import os
import sys
import json
import re
import time
from datetime import datetime, date

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# 复用 trading-agents daily_review 的采集函数 (macOS 迁移后路径, /home/admin 在 macOS 无效)
sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
import daily_review as dr  # noqa: E402
from retry_utils import requests_get as _retry_get
from lgdb_client import LgdbClient
from lgdb_writer import lgdb_len, spec_for, write_rows


def get_sector_data_paged():
    """同花顺行业板块数据(翻页全量版, 与 daily_review.get_sector_data 同字段/同解析)

    同花顺 thshy 默认页只渲染 50 行, 历史回填(akshare)有 90 个板块 → 口径不一致。
    统一排序参数翻页: page=1 返回 50 行, page=2 返回 40 行, 两页并集=90 零重叠。
    按 code 去重(字典), 空 tbody / 请求失败即停止翻页, 用已收集部分返回。
    """
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "http://q.10jqka.com.cn/",
    }
    result = {}
    for page in range(1, 4):  # 最多翻 3 页防死循环
        try:
            r = requests.get(
                f"http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/{page}/",
                headers=headers, timeout=15)
            r.encoding = "gbk"
            html = r.text
        except Exception as e:
            print(f"[板块翻页失败 page={page}] {e}", file=sys.stderr)
            break

        tables = re.findall(r'<tbody[^>]*>(.*?)</tbody>', html, re.DOTALL)
        if not tables:
            break
        trs = re.findall(r'<tr[^>]*>(.*?)</tr>', tables[0], re.DOTALL)
        if not trs:
            break

        for tr in trs:
            tds = re.findall(r'<td[^>]*>(.*?)</td>', tr, re.DOTALL)
            if len(tds) < 8:
                continue
            vals = [re.sub(r'<[^>]+>', '', td).strip() for td in tds]

            lead_code = ""
            lead_name = ""
            for td in tds:
                links = re.findall(r'<a[^>]*href="([^"]*)"[^>]*>([^<]+)</a>', td)
                for href, text in links:
                    if '/stockpage.10jqka.com.cn/' in href:
                        lead_code = href.split('/')[-2]
                        lead_name = text.strip()
                        break
                if lead_code:
                    break

            try:
                m_code = re.search(r'q\.10jqka\.com\.cn/thshy/detail/code/(\d+)/', tr)
                code = m_code.group(1) if m_code else f"THSY{len(result):03d}"
                result[code] = {
                    "code": code,
                    "name": vals[1],
                    "chg": float(vals[2]),
                    "volume_wan": float(vals[3]) if vals[3] and vals[3] != '--' else 0,
                    "amount_yi": float(vals[4]) if vals[4] and vals[4] != '--' else 0,
                    "flow": float(vals[5]) * 10000 if vals[5] and vals[5] != '--' else 0,
                    "up_count": int(vals[6]),
                    "down_count": int(vals[7]),
                    "avg_price": float(vals[8]) if len(vals) > 8 and vals[8] and vals[8] != '--' else 0,
                    "lead_stock": lead_name if lead_name else vals[9] if len(vals) > 9 else "",
                    "lead_price": vals[10] if len(vals) > 10 else "0",
                    "lead_chg": vals[11] if len(vals) > 11 else "0",
                    "lead_code": lead_code,
                }
            except (ValueError, IndexError):
                continue
    return list(result.values())


def collect_northbound():
    """同花顺 hsgtApi 分钟级累计净买入 (HGT+SGT), 收盘值"""
    hsgt_headers = {
        "User-Agent": UA,
        "Host": "data.hexin.cn",
        "Referer": "https://data.hexin.cn/",
    }
    try:
        r = requests.get("https://data.hexin.cn/market/hsgtApi/method/dayChart/",
                         headers=hsgt_headers, timeout=15)
        d = r.json()
        times = d.get("time", [])
        hgt = d.get("hgt", [])
        sgt = d.get("sgt", [])
        if not times:
            print("  北向: 无实时数据(非交易时段或节假日)")
            return []
        hgt_close = float(hgt[-1]) if hgt else 0.0
        sgt_close = float(sgt[-1]) if sgt else 0.0
        today = datetime.now().strftime("%Y-%m-%d")
        row = {
            "date": today,
            "total_net": round(hgt_close + sgt_close, 2),
            "buy": round(hgt_close, 2),
            "sell": round(sgt_close, 2),
            "source": "hsgtApi",
        }
        print(f"  北向 {today}: HGT={hgt_close:.2f} SGT={sgt_close:.2f} 合计={row['total_net']:.2f}亿")
        return [row]
    except Exception as e:
        print(f"  北向采集失败: {e}")
        return []


def main(dry_run=False):
    today = datetime.now().strftime("%Y-%m-%d")
    print(f"===== 远程辅助行情采集 {today} =====")

    with LgdbClient() as client:
        # 1. 行业板块
        print("[1/4] 行业板块 (同花顺)...")
        sectors = get_sector_data_paged()
        print(f"  获取 {len(sectors)} 个行业板块")
        s_rows = []
        for i, s in enumerate(sectors):
            vol = s.get('volume_wan', 0) or 0
            s_rows.append({
                "date": today,
                "sector_code": s.get('code', f"THSY{i:03d}"),
                "sector_name": s.get('name', ''),
                "change_pct": s.get('chg', 0),
                "amount": float(s.get('amount_yi', 0) or 0),
                "source": "10jqka",
            })
        write_rows(client, spec_for("daily_sectors"), s_rows, dry_run=dry_run)

        # 2. 概念板块
        print("[2/4] 概念板块 (同花顺)...")
        concepts = dr.get_concept_data()
        print(f"  获取 {len(concepts)} 个概念板块")
        c_rows = []
        for i, c in enumerate(concepts):
            c_rows.append({
                "date": today,
                "concept_code": c.get('code', f"GN{i:03d}"),
                "concept_name": c.get('name', ''),
                "change_pct": float(c.get('pct', 0) or 0),
                "amount": float(c.get('amount', 0) or 0),
                "source": "10jqka",
            })
        write_rows(client, spec_for("daily_concepts"), c_rows, dry_run=dry_run)

        # 3. 大盘指数
        print("[3/4] 大盘指数 (腾讯)...")
        indices = dr.get_market_breadth()
        print(f"  获取 {len(indices)} 个指数")
        index_map = {"上证指数": "sh000001", "深证成指": "sz399001", "创业板指": "sz399006"}
        # 从腾讯行情拿真实成交量/成交额（qt.gtimg.cn: 6=成交量手, 37=成交额万）
        qt_text = ""
        try:
            qt_text = _retry_get("http://qt.gtimg.cn/q=sh000001,sz399001,sz399006", timeout=10, retries=3)
        except Exception as e:
            print(f"  腾讯指数行情获取失败: {e}")
        qt_map = {}  # name -> (volume_hand, amount_wan)
        if qt_text:
            for part in qt_text.split(";"):
                f = part.split("~")
                if len(f) > 40:
                    try:
                        qt_map[f[1]] = (float(f[6]), float(f[37]))
                    except: pass
        m_rows = []
        for name, idx in indices.items():
            code = index_map.get(name, name)
            vol_hand, amount_wan = qt_map.get(name, (0, 0))
            m_rows.append({
                "date": today,
                "index_code": code,
                "close": float(idx.get('price', 0) or 0),
                "change_pct": float(idx.get('chg_pct', 0) or 0),
                "volume": float(vol_hand or 0),
                "amount": float(amount_wan or 0) * 1e4,  # 万元 → 元
                "source": "qt.gtimg.cn",
            })
        write_rows(client, spec_for("daily_market"), m_rows, dry_run=dry_run)

        # 4. 北向资金（2026-08-11 停用：2024-08-19 起交易所停发北向盘中实时，
        #    hsgtApi 返回固定缓存值，LGDB schema 也未定义 north_bound，保持不写）
        # nb_rows = collect_northbound()
        # remote_insert("north_bound", nb_rows)

        for name in ("每日板块", "每日概念", "每日大盘"):
            print(f"  LGDB len {name}: {lgdb_len(client, name)}")
        print(f"\n✅ 采集完成 {today}")


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="辅助行情采集写到 LGDB")
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印，不写 LGDB")
    args = parser.parse_args()
    main(dry_run=args.dry_run)
