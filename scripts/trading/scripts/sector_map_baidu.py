#!/usr/bin/env python3
"""
行业映射补全（百度备用源）— 补同花顺被封的行业
用 Baidu PAE 的 get_concept_blocks 查 申万行业，写入 stock_sector_map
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
import time
import random
import logging
from datetime import datetime
from typing import Optional

sys.path.insert(0, TSP_HOME + "/scripts/trading-agents")
from tradingagents.dataflows.a_stock import get_concept_blocks
from db import get_conn
from config import setup_logging

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "sector-map-baidu.log")

log = logging.getLogger(__name__)

MIN_INTERVAL = 1.0
JITTER = (0.3, 0.8)

def extract_industry(result: str) -> Optional[str]:
    """从get_concept_blocks返回文本中提取申万二级行业（只取二级，不fallback到一级）"""
    for line in result.split("\n"):
        line = line.strip()
        if "申万二级" in line:
            name = line.split("(")[0].strip()
            return name
    return None  # 没有申万二级就跳过，不fallback

def main():
    log.info("=" * 60)
    log.info("行业映射补全（百度源）· 启动")
    
    with get_conn() as conn:
    
    # 获取K线有但stock_sector_map无的股票
        missing = conn.execute("""
            SELECT DISTINCT code FROM stock_klines
            WHERE code NOT IN (SELECT DISTINCT code FROM stock_sector_map)
            ORDER BY code
        """).fetchall()
        total = len(missing)
        log.info(f"待补全: {total} 只股票")
    
        if total == 0:
            log.info("已全部覆盖，退出")

        return
    
    t_start = time.time()
    ok = 0
    fail = 0
    skip = 0
    
    for idx, (code,) in enumerate(missing, 1):
        try:
            # 限流
            wait = MIN_INTERVAL - (time.time() - _last_call[0])
            if wait > 0:
                time.sleep(wait + random.uniform(*JITTER))
            
            result = get_concept_blocks(code)
            _last_call[0] = time.time()
            
            industry = extract_industry(result)
            if industry:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_sector_map (code, name, sector) VALUES (?, '', ?)",
                    (code, industry),
                )
                conn.commit()
                ok += 1
            else:
                skip += 1
        except Exception as e:
            fail += 1
            time.sleep(2)  # 失败后多等
        
        if idx % 50 == 0:
            elapsed = time.time() - t_start
            log.info(f"[{idx}/{total}] ok={ok} fail={fail} skip={skip} 耗时{elapsed:.0f}s ETA={(total-idx)*(elapsed/idx)/60:.0f}分")
    
    # 统计
    total_now = conn.execute("SELECT COUNT(*) FROM stock_sector_map").fetchone()[0]
    still_missing = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT DISTINCT code FROM stock_klines
            WHERE code NOT IN (SELECT DISTINCT code FROM stock_sector_map)
        )
    """).fetchone()[0]
    
    elapsed = time.time() - t_start
    log.info("=" * 60)
    log.info(f"完成！耗时 {elapsed/60:.1f} 分钟")
    log.info(f"成功: {ok} 失败: {fail} 跳过(无行业): {skip}")
    log.info(f"stock_sector_map: {total_now} 只")
    log.info(f"仍有缺: {still_missing} 只")
    conn.close()

_last_call = [0.0]

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="sector-map-baidu.log")
    main()
