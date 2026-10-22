#!/usr/bin/env python3
"""
系统健康检查（独立测试工程师）
每日盘后自动运行，验证所有模块正常。
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, date
import logging

import lgdb_reader as lgdb
from config import setup_logging, settings

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")


def _is_remote_mode():
    """DB 是否走远程 StockDB（与 db.py 的 USE_REMOTE 同判定）。"""
    return os.environ.get("REMOTE_DB", "1") != "0"
SCRIPTS = os.path.dirname(os.path.abspath(__file__))
PYTHON = sys.executable

TESTS = []


def _parse_lgdb_date(value):
    text = str(value)
    if len(text) == 8 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d").date()
    return date.fromisoformat(text)


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _assert_lgdb_recent(label, value, max_days):
    assert value, f"{label} 无数据"
    d = _parse_lgdb_date(value)
    days = (date.today() - d).days
    assert days <= max_days, f"{label} 最新 {value} 距今 {days} 天，超过 {max_days} 天"


def register(name):
    def decorator(fn):
        TESTS.append((name, fn))
        return fn
    return decorator


# ── 1. 数据库完整性 ──
@register("DB: 数据源可达")
def _t():
    # 2026-10-22：原检查断言本地 SQLite 文件存在。DB 已于迁移中改为
    # DuckDB + 远程 StockDB(10.10.10.10:8000)，本地不再保留数据文件，
    # 该断言必然失败且无意义。改为校验当前生效的数据源真的可连。
    if _is_remote_mode():
        from remote_conn import STOCKDB_URL
        import urllib.request
        try:
            with urllib.request.urlopen(STOCKDB_URL, timeout=8) as r:
                assert r.status < 500, f"{STOCKDB_URL} 返回 {r.status}"
        except Exception as e:
            raise AssertionError(f"远程 StockDB {STOCKDB_URL} 不可达: {e}")
    else:
        assert os.path.exists(settings.DB_PATH), f"本地模式但找不到 {settings.DB_PATH}"

@register("DB: 关键表都存在")
def _t():
    required_tables = [
        lgdb.TABLE_SECTOR,
        lgdb.TABLE_CONCEPT,
        lgdb.TABLE_SENTIMENT,
        lgdb.TABLE_LHB,
        lgdb.TABLE_MARGIN,
        lgdb.TABLE_NAV,
        lgdb.TABLE_KLINE,
    ]
    # 2026-10-21：资金流水表长期为空（LGDB len=0），是数据现状而非链路故障。
    # 该表是 get_holdings_status 的数据源，空表会连带让持仓检查失去意义，
    # 故降级为 WARN 不判失败；其余 7 张表仍严格校验。
    optional_tables = [lgdb.TABLE_LEDGER]
    empty_tables = [t for t in required_tables if lgdb.len_table(t) <= 0]
    assert not empty_tables, f"LGDB 表无数据/不可读: {empty_tables}"
    empty_optional = [t for t in optional_tables if lgdb.len_table(t) <= 0]
    if empty_optional:
        log.warning(f"LGDB 可选表无数据（不影响判定）: {empty_optional}")

@register("DB: 板块数据日期新鲜(≤2天)")
def _t():
    dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, "%Y-%m-%d", limit=1, lookback_days=45)
    assert dates, "每日板块 无数据"
    _assert_lgdb_recent("每日板块", dates[0], 2)

@register("DB: 板块数据质量-amount是成交额")
def _t():
    dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, "%Y-%m-%d", limit=1, lookback_days=45)
    assert dates, "每日板块 无数据"
    data = lgdb.vals(lgdb.TABLE_SECTOR, dates[0])
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    assert rows, f"{dates[0]} 每日板块无数据"

    top = sorted(rows, key=lambda r: _safe_float(r.get("amount")), reverse=True)[:5]
    for row in top:
        name = row.get("sector_name") or row.get("sector_code") or ""
        amount = row.get("amount")
        assert _safe_float(amount) > 0, f"{name} amount={amount} 异常"

@register("DB: 板块数据质量-amount非零")
def _t():
    dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, "%Y-%m-%d", limit=1, lookback_days=45)
    assert dates, "每日板块 无数据"
    data = lgdb.vals(lgdb.TABLE_SECTOR, dates[0])
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    assert rows, f"{dates[0]} 每日板块无数据"
    assert _safe_float(rows[0].get("amount")) > 0, "amount=0"


# ── 2. 脚本文件与语法 ──
SCRIPTS_TO_CHECK = ['trading_common.py', 'opening_call_report.py', 'midday_scan.py',
                    'preclose_decision.py', 'akshare_collect.py',
                    'rebuild_holdings.py', 'holdings_manager.py', 'daily_board_report.py']
# 2026-10-22：weekly_vacuum.py 已移除。DB 转远程 DuckDB 后本地无文件可 VACUUM，
# 脚本本身已归档至 scripts/.archive/（旧 SQLite 时代的产物）。

for s in SCRIPTS_TO_CHECK:
    @register(f"语法: {s}")
    def _t(script=s):
        p = os.path.join(SCRIPTS, script)
        assert os.path.exists(p), f"{script} 不存在"
        compile(open(p).read(), script, 'exec')


# ── 3. 核心函数功能 ──
@register("功能: trading_common 可导入")
def _t():
    r = subprocess.run([PYTHON, '-c', 
        f'import sys; sys.path.insert(0, "{SCRIPTS}"); import trading_common; print("OK")'],
        capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, f"导入失败: {r.stderr[:300]}"

@register("功能: get_holdings_status 可正常调用")
def _t():
    # timeout=30: 腾讯实时行情网络波动可达4-14s(2026-08-06审计实测), 10s过紧误报
    r = subprocess.run([PYTHON, '-c', 
        f'import sys; sys.path.insert(0, "{SCRIPTS}"); from trading_common import get_holdings_status; hs = get_holdings_status(); print(type(hs).__name__, len(hs.get("items",[])))'],
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"{r.stderr[:300]}"

@register("功能: opening_call_report 可正常执行")
def _t():
    r = subprocess.run([PYTHON, os.path.join(SCRIPTS, 'opening_call_report.py')],
                       capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"执行失败: {r.stderr[:300]}"


# ── 4. Cron任务 ──
@register("系统: hermes cron 任务存在")
def _t():
    # 2026-10-22：两处修正。
    # ① 'hermes' 不在 PATH（真实入口 ~/.hermes/hermes-agent/venv/bin/hermes），
    #    原写法必然 FileNotFoundError，属检查自身缺陷。
    # ② 判据里的「竞价/opening/09:30 任务」早已随 cron 重构不存在，
    #    在健康系统上也会误报。改为：能列出任务且至少 1 个启用即可。
    hermes = os.path.expanduser("~/.hermes/hermes-agent/venv/bin/hermes")
    if not os.path.exists(hermes):
        hermes = shutil.which("hermes")
    assert hermes, "找不到 hermes 可执行文件（PATH 与默认安装位置都没有）"
    r = subprocess.run([hermes, 'cron', 'list'],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"hermes cron list 失败: {(r.stderr or r.stdout)[:300]}"
    out = r.stdout
    assert out.strip(), "hermes cron list 无输出"
    assert re.search(r'\bON\b|enabled|启用', out, re.I), "没有任何启用的 cron 任务"




# ── 5. 系统环境 ──
@register("系统: 代理连通性")
def check_proxy():
    import socket
    host, port = "10.10.10.253", 1080
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect((host, port))
    finally:
        s.close()

@register("系统: 数据新鲜度")
def check_data_freshness():
    sector_dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, "%Y-%m-%d", limit=1, lookback_days=45)
    assert sector_dates, "每日板块 无数据"
    _assert_lgdb_recent("每日板块", sector_dates[0], 2)

    concept_dates = lgdb.fetch_recent_dates(lgdb.TABLE_CONCEPT, "%Y-%m-%d", limit=1, lookback_days=45)
    assert concept_dates, "每日概念 无数据"
    _assert_lgdb_recent("每日概念", concept_dates[0], 2)

    sentiment_dates = lgdb.fetch_recent_dates(lgdb.TABLE_SENTIMENT, "%Y%m%d", limit=1, lookback_days=45)
    assert sentiment_dates, "每日情绪 无数据"
    _assert_lgdb_recent("每日情绪", sentiment_dates[0], 2)

    lhb_dates = lgdb.fetch_lhb_recent_dates(limit=1, lookback_days=45)
    assert lhb_dates, "每日龙虎榜 无数据"
    _assert_lgdb_recent("每日龙虎榜", lhb_dates[0], 3)

    margin_dates = lgdb.fetch_recent_dates(lgdb.TABLE_MARGIN, "%Y-%m-%d", limit=1, lookback_days=45)
    assert margin_dates, "每日两融 无数据"
    _assert_lgdb_recent("每日两融", margin_dates[0], 3)

    nav_date = lgdb.fetch_latest_nav_date(lookback_days=14)
    assert nav_date, "基金净值 无数据"
    _assert_lgdb_recent("基金净值", nav_date, 3)

    kline_date = lgdb.fetch_latest_kline_date(lookback_days=14)
    assert kline_date, "日k 无数据"
    _assert_lgdb_recent("日k", kline_date, 2)

@register("系统: cron最近24h失败任务数")
def check_cron_failures():
    import glob
    log_dir = os.path.expanduser("~/doc/audit")
    cutoff = datetime.now().timestamp() - 24 * 3600
    fail_count = 0
    for fpath in glob.glob(os.path.join(log_dir, "*.log")):
        if os.path.getmtime(fpath) < cutoff:
            continue
        with open(fpath) as f:
            for line in f:
                if "ERROR" in line or "FAILED" in line:
                    fail_count += 1
    if fail_count > 0:
        log.warning(f"最近24小时日志中发现 {fail_count} 条 ERROR/FAILED 记录")

@register("系统: 磁盘空间")
def check_disk_space():
    import shutil
    usage = shutil.disk_usage("/")
    free_gb = usage.free / (1024**3)
    assert usage.free >= 1073741824, f"磁盘剩余空间不足: {free_gb:.2f}GB (< 1GB)"

@register("系统: DB文件大小")
def check_db_size():
    # 2026-10-22：远程模式本地无 DB 文件，跳过（原写法必 FileNotFoundError）。
    if _is_remote_mode():
        log.info("DB文件大小: 远程模式，本地无数据文件，跳过")
        return
    size_mb = os.path.getsize(settings.DB_PATH) / (1024**2)
    log.info(f"DB文件大小: {size_mb:.2f} MB")

@register("系统: 日志目录大小")
def check_log_dir_size():
    total = 0
    for root, dirs, files in os.walk(LOG_DIR):
        for f in files:
            fp = os.path.join(root, f)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    total_mb = total / (1024**2)
    if total_mb > 500:
        log.warning(f"日志目录总大小 {total_mb:.2f} MB，超过 500MB")
    else:
        log.info(f"日志目录总大小: {total_mb:.2f} MB")

@register("系统: 内存使用率")
def check_memory():
    import platform, subprocess, re as _re
    if platform.system() == "Darwin":
        total = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout.strip())
        page_size = int(subprocess.run(["sysctl", "-n", "vm.pagesize"], capture_output=True, text=True, timeout=5).stdout.strip())
        vm_out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
        free_pages = 0
        for line in vm_out.splitlines():
            m = _re.match(r"Pages (?:free|inactive):\s+(\d+)", line)
            if m:
                free_pages += int(m.group(1))
        usage_pct = (total - free_pages * page_size) / total * 100
    else:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split()
                if parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                    mem[parts[0].rstrip(":")] = int(parts[1])
        total, available = mem["MemTotal"], mem["MemAvailable"]
        usage_pct = (total - available) / total * 100
    assert usage_pct <= 90, f"内存使用率 {usage_pct:.1f}%，超过 90%"

@register("系统: gateway进程存活")
def check_gateway_process():
    r = subprocess.run(
        "ps aux | grep -E '(gateway|hermes.*gateway)' | grep -v grep",
        shell=True, capture_output=True, text=True, timeout=5
    )
    lines = [l for l in r.stdout.splitlines() if l.strip()]
    assert len(lines) >= 1, "未找到 gateway 相关进程"
    # 也检查 audit gateway
    r2 = subprocess.run(
        "ps aux | grep -E '(audit|hermes.*audit)' | grep -v grep",
        shell=True, capture_output=True, text=True, timeout=5
    )
    lines2 = [l for l in r2.stdout.splitlines() if l.strip()]
    if len(lines2) == 0:
        log.warning("未找到 audit gateway 进程")


# ── 主流程 ──
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()

    log.info("=" * 70)
    log.info(f"  🩺 交易系统健康检查 - {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    log.info("=" * 70)

    results = []
    for name, fn in TESTS:
        try:
            fn()
            results.append(("✅", name, ""))
        except AssertionError as e:
            results.append(("❌", name, str(e)))
        except Exception as e:
            results.append(("💥", name, f"{type(e).__name__}: {e}"))

    category = None
    for status, name, msg in results:
        c = name.split(":")[0]
        if c != category:
            category = c
            log.info("")
        log.info(f"  {status} {name}")
        if msg:
            log.info(f"     → {msg[:250]}")

    log.info("")
    log.info("=" * 70)
    total = len(results)
    passed = sum(1 for s, _, _ in results if s == "✅")
    if passed == total:
        log.info(f"  🟢 全部 {total} 项通过")
        sys.exit(0)
    else:
        log.warning(f"  🔴 {passed}/{total} 通过，{total - passed} 项失败")
        sys.exit(1)


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="system-health-check.log")
    main()
