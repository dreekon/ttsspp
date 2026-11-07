#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
早盘净值采集（QDII T+1 补采）
每天 09:10 开盘前跑，补采前一天 QDII/LOF 净值

QDII 产品净值 T+1 公布，18:00 跑采集时拿不到当天净值，
放到第二天早上跑就能拿到了。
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
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime

# ── 配置 ──
LOG_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/logs")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(TSP_HOME, "backend"))
from lgdb_client import LgdbClient
from lgdb_writer import get_present, spec_for, write_rows

# S8 池全部代码（含国内ETF，但已有净值会跳过）
S8_CODES = [
    '159915','510300','588000','513100','513030','513520',
    '513310','501225','513290','518880','159985','160723',
    '512890','161716','511880',
]

# ── 日志 ──
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "collect-nav-morning.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)


def collect_nav(client, dry_run=False):
    """从天天基金采集ETF/LOF净值，写入 LGDB 基金净值表"""
    today = date.today().strftime("%Y-%m-%d")
    n = 0
    rows = []
    for code in S8_CODES:
        if get_present(client, "基金净值", code, today):
            log.info(f"  {code}: 今日净值已存在，跳过")
            continue

        try:
            result = subprocess.run(
                ['curl', '-s',
                 f'https://fund.eastmoney.com/pingzhongdata/{code}.js',
                 '-H', 'Referer: https://fund.eastmoney.com/',
                 '--connect-timeout', '10', '--max-time', '20'],
                capture_output=True, text=True, timeout=25)
            m = re.search(r'Data_netWorthTrend = (\[.*?\]);', result.stdout, re.DOTALL)
            if not m:
                log.warning(f"  {code}: 净值解析失败")
                continue
            data = json.loads(m.group(1))
            if not data:
                continue
            latest = data[-1]
            ts = latest['x'] / 1000
            nav_date = datetime.fromtimestamp(ts).strftime('%Y-%m-%d')
            nav = latest['y']
            acc_nav = latest.get('equityReturn', None)
            rows.append({
                "code": code,
                "date": nav_date,
                "nav": nav,
                "acc_nav": acc_nav,
                "source": "eastmoney",
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            n += 1
            log.info(f"  {code}: {nav_date} 净值={nav}")
        except Exception as e:
            log.warning(f"  {code}: 异常 {e}")
        time.sleep(1)  # 礼貌间隔

    write_rows(client, spec_for("etf_nav"), rows, dry_run=dry_run)
    # 双写本地 parquet: S10 溢价页读本地 (读盘 ~2ms), LGDB 降级为回退 (2026-10-23)
    if rows and not dry_run:
        try:
            _write_local_nav(rows)
            log.info(f"本地净值表已更新: {len(rows)} 行")
        except Exception as e:
            log.warning(f"本地净值写入失败 (LGDB 已写, 回退可用): {e}")
    log.info(f"净值采集完成: {n}/{len(S8_CODES)} 只更新")
    return n


def _write_local_nav(rows: list[dict]) -> None:
    """把本次采集行并入本地 data/fund_nav/part.parquet (按 code+date 去重保最新)。

    与 LGDB 表保持同一份内容, 只是把唯一存储变成「本地主 + LGDB 备」。
    读侧 (app/api/s10_premium.py::_load_navs) 本地优先, 本地空才回退 LGDB。
    """
    import polars as pl
    from pathlib import Path

    p = Path(TSP_HOME) / "data" / "fund_nav" / "part.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    new = pl.DataFrame(rows, schema_overrides={
        "code": pl.Utf8, "date": pl.Utf8, "nav": pl.Float64,
        "acc_nav": pl.Float64, "source": pl.Utf8, "created_at": pl.Utf8,
    }).with_columns(pl.col("date").str.to_date("%Y-%m-%d"))

    if p.exists():
        old = pl.read_parquet(p)
        if "date" in old.columns and old.schema["date"] != pl.Date:
            old = old.with_columns(pl.col("date").cast(pl.Utf8).str.to_date("%Y-%m-%d"))
        merged = pl.concat([old, new], how="diagonal_relaxed")
    else:
        merged = new
    merged = merged.sort(["code", "date"]).unique(subset=["code", "date"], keep="last")

    from app.tickflow.repository import assert_canonical_write_path

    assert_canonical_write_path(p, "nav_collector")
    tmp = p.with_suffix(".parquet.tmp")
    merged.write_parquet(tmp)
    tmp.replace(p)  # 原子替换, 避免读侧读到半个文件


def main(dry_run=False):
    log.info("=" * 60)
    log.info("早盘净值采集开始...")
    with LgdbClient() as client:
        try:
            n = collect_nav(client, dry_run=dry_run)
            log.info(f"完成: {n} 只净值更新 (LGDB)")
        except Exception as e:
            log.error(f"异常: {e}", exc_info=True)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="早盘净值采集写到 LGDB")
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印，不写 LGDB")
    args = parser.parse_args()
    main(dry_run=args.dry_run)
