#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""板块情绪采集（thsdk 游客通道）→ LGDB 每日板块情绪。

数据源:
    ths.block(0xCE5F)   90 行业板块
    ths.block(0xCE5E)   ~390 概念板块
    ths.market_data_block(codes)  批量板块行情，列:
        ['成交量','总金额','领涨股','涨停家数','跌停家数','上涨家数','下跌家数',
         '代码','名称','板块流通市值','板块总市值']

用法:
    python3 collect_sector_sentiment.py            # 采集并写 LGDB
    python3 collect_sector_sentiment.py --dry-run  # 只采集打印，不写 LGDB

风控说明:
    thsdk 游客通道有风控，连续失败会冷却 5-10 分钟。单次进程最多重试 2 轮
    （轮间 sleep 90s），仍失败则 ERROR 日志并 exit 1，绝不无限硬重试。
    已知冷却期错误: '资讯行情连接失败,检查账户密码' / '尝试 5 次后连接失败'。
    注意 THS() 连接失败不抛异常，而是返回空 df —— 空结果同样按失败计。

字段口径:
    sector_code = 板块代码 URFI881165 的后 6 位（881165，与 daily_sectors join 兼容）
    board_type  = industry / concept
    date        = 当日 %Y-%m-%d（与 daily_sectors 同口径，仅当日快照，不可回补）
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
import argparse
import logging
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import setup_logging
from lgdb_client import LgdbClient
from lgdb_writer import spec_for, write_rows

LOG_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/logs")
setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="sector_sentiment.log")
log = logging.getLogger("sector_sentiment")

# thsdk 返回的 Response：失败时 .df 是空 DataFrame（不抛异常）
MAX_RETRY_ROUNDS = 2
RETRY_SLEEP_SECONDS = 90

BOARD_TYPE_IND = "industry"
BOARD_TYPE_CON = "concept"

CODE_RE = re.compile(r"^URFI(\d{6})$")


def _looks_like_risk_control(text: str) -> bool:
    return ("资讯行情连接失败" in text) or ("尝试 5 次后连接失败" in text)


def fetch_block_codes(ths, block_id: int, label: str):
    """拉板块列表（URFI... 代码 list），空结果视为失败。"""
    resp = ths.block(block_id)
    df = getattr(resp, "df", None)
    if df is None or df.empty or "代码" not in df.columns:
        log.error("%s (block=0x%X) 返回空结果，疑似 thsdk 风控/连接失败", label, block_id)
        return None
    codes = [c for c in df["代码"].tolist() if isinstance(c, str) and CODE_RE.match(c)]
    if not codes:
        log.error("%s (block=0x%X) 无有效 URFI 代码", label, block_id)
        return None
    log.info("%s: 拉到 %d 个板块代码", label, len(codes))
    return codes


def fetch_market_data(ths, codes):
    """批量板块行情，失败（异常或空 df）返回 None。"""
    try:
        resp = ths.market_data_block(codes)
    except Exception as exc:  # thsdk 内部异常兜底
        log.error("market_data_block 调用异常: %s", exc)
        return None
    df = getattr(resp, "df", None)
    if df is None or df.empty or "代码" not in df.columns:
        log.error("market_data_block 返回空结果，疑似 thsdk 风控/连接失败")
        return None
    return df


def rows_from_df(df, board_type: str, date: str):
    """把 market_data_block 的 df 转成 LGDB 行 dict list。"""
    rows = []
    has_chg = "涨跌幅" in df.columns  # 游客通道实测无此列，缺失时写 None 不伪造 0.0
    for _, r in df.iterrows():
        raw_code = str(r["代码"])
        m = CODE_RE.match(raw_code)
        if not m:
            log.warning("跳过异常板块代码: %r", raw_code)
            continue
        rows.append({
            "date": date,
            "sector_code": m.group(1),
            "sector_name": str(r.get("名称", "")),
            "board_type": board_type,
            "up_count": int(r.get("上涨家数", 0)),
            "down_count": int(r.get("下跌家数", 0)),
            "limit_up_count": int(r.get("涨停家数", 0)),
            "limit_down_count": int(r.get("跌停家数", 0)),
            "lead_stock_code": str(r.get("领涨股", "")),
            "change_pct": float(r["涨跌幅"]) if has_chg else None,
            "source": "thsdk",
        })
    return rows


def collect_board(ths, block_id: int, board_type: str, date: str):
    """采集单个 board_type，返回 rows list；失败返回 None。"""
    label = BOARD_TYPE_IND if board_type == BOARD_TYPE_IND else "概念板块"
    codes = fetch_block_codes(ths, block_id, label)
    if codes is None:
        return None
    df = fetch_market_data(ths, codes)
    if df is None:
        return None
    rows = rows_from_df(df, board_type, date)
    log.info("%s: 解析出 %d 行情绪数据", label, len(rows))
    return rows


def print_sample(board_type: str, rows):
    tag = "行业" if board_type == BOARD_TYPE_IND else "概念"
    print("  [{0}] 条数={1}".format(tag, len(rows)))
    for row in rows[:3]:
        print("    {0}".format(row))


def run(dry_run: bool) -> int:
    date = datetime.now().strftime("%Y-%m-%d")
    spec = spec_for("daily_sector_sentiment")  # schema 缺定义会直接抛错
    log.info("板块情绪采集开始 date=%s dry_run=%s", date, dry_run)

    from thsdk import THS

    results = {}
    last_error = None
    for attempt in range(1, MAX_RETRY_ROUNDS + 1):
        try:
            with THS() as ths:
                ind_rows = collect_board(ths, 0xCE5F, BOARD_TYPE_IND, date)
                con_rows = collect_board(ths, 0xCE5E, BOARD_TYPE_CON, date)
        except Exception as exc:
            ind_rows = con_rows = None
            last_error = str(exc)
            log.error("thsdk 会话异常: %s", exc)

        if ind_rows and con_rows:
            results = {"industry": ind_rows, "concept": con_rows}
            break
        last_error = last_error or "thsdk 返回空结果（风控冷却或非交易日）"
        if attempt < MAX_RETRY_ROUNDS:
            log.warning(
                "第 %d/%d 轮采集失败，%ds 后重试", attempt, MAX_RETRY_ROUNDS,
                RETRY_SLEEP_SECONDS,
            )
            time.sleep(RETRY_SLEEP_SECONDS)
        else:
            log.error("已重试 %d 轮仍失败: %s", MAX_RETRY_ROUNDS, last_error)

    if not results:
        log.error("采集失败（可能为 thsdk 游客风控冷却 5-10 分钟 / 非交易日），本次退出")
        return 1

    print("=" * 60)
    print("板块情绪采集结果 date={0} dry_run={1}".format(date, dry_run))
    for board_type, rows in results.items():
        print_sample(board_type, rows)

    if dry_run:
        print("DRY-RUN: 不写 LGDB")
        return 0

    client = LgdbClient()
    total = 0
    for board_type, rows in results.items():
        total += write_rows(client, spec, rows)
    log.info("写入 LGDB 完成，共 %d 行（表 daily_sector_sentiment / 每日板块情绪）", total)
    return 0


def main():
    ap = argparse.ArgumentParser(description="板块情绪采集（thsdk → LGDB）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只采集打印，不写 LGDB")
    args = ap.parse_args()
    sys.exit(run(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
