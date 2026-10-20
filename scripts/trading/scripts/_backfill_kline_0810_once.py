#!/usr/bin/env python3
"""一次性补采 2026-08-10（周一）日K线缺口 → 远程 StockDB。复用 daily_kline_incremental 函数。"""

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
import sys, time, random
sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
import daily_kline_incremental as dk
from db import get_conn
import baostock as bs

DATE = "2026-08-10"

_CONN_CMS = []  # 保活 _GeneratorContextManager，防止 GC 触发 finally: conn.close()

def fresh_conn():
    """⚠️ 不能写 get_conn().__enter__()：临时 contextmanager 被 GC 时 finally: conn.close() 立即关连接。
    必须保存 _cm 引用（daily_kline_incremental.main 同款写法）。"""
    from db import get_conn
    _cm = get_conn()
    _CONN_CMS.append(_cm)  # 保活
    return _cm.__enter__()

conn = fresh_conn()

def with_retry_conn(code, rows):
    """写入失败(连接被断)时重建连接重试一次"""
    global conn
    for attempt in (1, 2):
        try:
            return dk._bs_save(conn, code, rows)
        except Exception as e:
            if getattr(conn, "_closed", False) and attempt == 1:
                print(f"  {code} 连接重建重试", flush=True)
                conn = fresh_conn()
            else:
                raise e
    return 0

# ── 个股 (Baostock) ──
codes = dk.load_pool(conn, "stock")
print(f"stock pool: {len(codes)}", flush=True)
lg = bs.login()
assert lg.error_code == "0", lg.error_msg
ok = empty = fail = 0
t0 = time.time()
for idx, code in enumerate(codes, 1):
    try:
        rs = bs.query_history_k_data_plus(
            dk.to_bs_code(code), dk.BS_FIELDS,
            start_date=DATE, end_date=DATE, frequency="d", adjustflag="2")
        rows = []
        while rs.next():
            row = rs.get_row_data()
            if row and row[0]:
                rows.append(row)
        if rows:
            with_retry_conn(code, rows); ok += 1
        else:
            empty += 1
    except Exception as e:
        print(f"ERR {code}: {e}", flush=True); fail += 1
    time.sleep(0.08 + random.uniform(0, 0.03))
    if idx % 500 == 0:
        rate = idx / ((time.time() - t0) / 60)
        print(f"[stock {idx}/{len(codes)}] ok={ok} empty={empty} fail={fail} {rate:.0f}/分", flush=True)
bs.logout(); conn.commit()
print(f"stocks done ok={ok} empty={empty} fail={fail}", flush=True)

# ── ETF (新浪, datalen=2000 覆盖 8/10) ──
etfs = dk.load_pool(conn, "fund")
print(f"etf pool: {len(etfs)}", flush=True)
etf_ok = 0
for idx, code in enumerate(etfs, 1):
    try:
        data = dk.sina_fetch(code, datalen=2000)
        rows = [r for r in data if r.get("day", "") == DATE]
        if rows:
            dk.sina_save(conn, code, rows); etf_ok += 1
    except Exception as e:
        print(f"ERR etf {code}: {e}", flush=True)
    time.sleep(0.1)
    if idx % 500 == 0:
        print(f"[etf {idx}/{len(etfs)}] ok={etf_ok}", flush=True)
conn.commit()
print(f"etfs done ok={etf_ok}/{len(etfs)}", flush=True)
print("BACKFILL_0810 COMPLETE", flush=True)
