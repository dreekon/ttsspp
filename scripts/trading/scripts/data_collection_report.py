#!/usr/bin/env python3
"""数据采集日报 - 每天18:50运行，汇报当天数据完整性（LGDB 版）"""
from datetime import date, timedelta
import subprocess

import lgdb_reader as lgdb


def get_db_latest(table):
    """查表最新日期（LGDB 前缀扫描，不用全表 keys）"""
    try:
        if table == "daily_sectors":
            dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, "%Y-%m-%d", limit=1)
            return dates[0] if dates else None
        if table == "daily_concepts":
            dates = lgdb.fetch_recent_dates(lgdb.TABLE_CONCEPT, "%Y-%m-%d", limit=1)
            return dates[0] if dates else None
        if table == "daily_sentiment":
            dates = lgdb.fetch_recent_dates(lgdb.TABLE_SENTIMENT, "%Y%m%d", limit=1)
            return dates[0] if dates else None
        if table == "daily_margin":
            dates = lgdb.fetch_recent_dates(lgdb.TABLE_MARGIN, "%Y-%m-%d", limit=1)
            return dates[0] if dates else None
        if table == "daily_lhb":
            dates = lgdb.fetch_lhb_recent_dates(limit=1)
            return dates[0] if dates else None
        if table == "daily_nav":
            return lgdb.fetch_latest_nav_date(lookback_days=14)
        if table == "daily_market":
            dates = lgdb.fetch_recent_dates(lgdb.TABLE_MARKET, "%Y-%m-%d", limit=1)
            return dates[0] if dates else None
        if table == "daily_kline":
            return lgdb.fetch_latest_kline_date(lookback_days=14)
        if table == "minute_kline":
            path = lgdb.minute_latest_path()
            if not path:
                return None
            parts = str(path).split(":")
            return parts[-1][:8] if len(parts) >= 3 else None
    except Exception:
        return None
    return None


def same_day(db_date, today_str):
    if not db_date:
        return False
    # 兼容 INT (20260811) 与 TEXT ('2026-08-11') 日期
    return str(db_date) == today_str or str(db_date) == today_str.replace("-", "")


def get_db_count(table, d):
    """查某天记录数，兼容两种日期格式"""
    try:
        if table == "daily_sectors":
            return len(lgdb.keys(lgdb.TABLE_SECTOR, d + "*"))
        if table == "daily_concepts":
            return len(lgdb.keys(lgdb.TABLE_CONCEPT, d + "*"))
    except Exception:
        pass
    return 0


def check_stockdb_update_service():
    """只读远程查询 stockdb-update timer/service 激活状态；失败返回 None。"""
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
        "root@10.10.10.10",
        "systemctl is-active stockdb-update.timer; systemctl is-active stockdb-update.service",
    ]
    valid_states = {"active", "inactive", "activating", "deactivating", "reloading", "failed"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        states = [line.strip().lower() for line in proc.stdout.splitlines() if line.strip()]
        if len(states) < 2 or any(state not in valid_states for state in states[:2]):
            return None
        return states[0], states[1]
    except Exception:
        return None


def main():
    today = date.today().isoformat()
    lines = []
    lines.append(f"📊 数据采集日报 · {today}")
    lines.append("")

    # 1. 板块/概念 (15:10)
    sector_date = get_db_latest("daily_sectors")
    sector_ok = same_day(sector_date, today)
    sector_cnt = get_db_count("daily_sectors", today) if sector_ok else 0
    concept_cnt = get_db_count("daily_concepts", today) if sector_ok else 0
    lines.append(f"🏭 板块概念: {'✅' if sector_ok else '❌'}")
    lines.append(f"   最新日期: {sector_date or '无'}")
    if sector_ok:
        lines.append(f"   行业{sector_cnt}个 · 概念{concept_cnt}个")
    lines.append("")

    # 2. 5分钟K线（采集 cron 已停，LGDB 自维护）
    k5_date = get_db_latest("minute_kline")
    k5_ok = same_day(k5_date, today)
    lines.append(f"⏱ 5分钟K线(LGDB): {'✅' if k5_ok else '❌'}")
    lines.append(f"   最新日期: {k5_date or '无'}")
    lines.append("")

    # 3. 情绪数据 (15:35)
    sent_date = get_db_latest("daily_sentiment")
    sent_ok = same_day(sent_date, today)
    lines.append(f"📈 情绪数据: {'✅' if sent_ok else '❌'}")
    lines.append(f"   最新日期: {sent_date or '无'}")
    lines.append("")

    # 4. 日K线（采集 cron 已停，LGDB 自维护）
    etf_date = get_db_latest("daily_kline")
    etf_ok = same_day(etf_date, today)
    lines.append(f"📉 日K线(LGDB): {'✅' if etf_ok else '❌'}")
    lines.append(f"   最新日期: {etf_date or '无'}")
    if not etf_ok:
        service_states = check_stockdb_update_service()
        if service_states is None:
            lines.append("   ❌ 数据未更新，请检查 stockdb-update 服务")
        else:
            timer_state, service_state = service_states
            lines.append(f"   诊断: stockdb-update.timer={timer_state} · service={service_state}")
            if timer_state != "active" or service_state != "active":
                lines.append("   [修复] 数据更新未运行，可 ssh root@10.10.10.10 执行: systemctl start stockdb-update.service")
    lines.append("")

    # 5. 两融数据 (18:10) — 官方 T+1 发布，近三天正常
    margin_date = get_db_latest("daily_margin")
    margin_ok = any(
        same_day(margin_date, str((date.today() - timedelta(days=n)).isoformat()))
        for n in range(3)
    )
    lines.append(f"💰 两融余额: {'✅' if margin_ok else '❌'}")
    lines.append(f"   最新日期: {margin_date or '无'}")
    lines.append("")

    # 6. 龙虎榜 (15:35) — 当天数据发布较晚，近三天正常
    lhb_date = get_db_latest("daily_lhb")
    lhb_ok = any(
        same_day(lhb_date, str((date.today() - timedelta(days=n)).isoformat()))
        for n in range(3)
    )
    lines.append(f"🔥 龙虎榜: {'✅' if lhb_ok else '❌'}")
    lines.append(f"   最新日期: {lhb_date or '无'}")
    lines.append("")

    # 7. 基金净值 (09:10) — T+1 更新，QDII 延迟 1-2 天，近三天正常
    nav_date = get_db_latest("daily_nav")
    nav_ok = any(
        same_day(nav_date, str((date.today() - timedelta(days=n)).isoformat()))
        for n in range(3)
    )
    lines.append(f"📦 基金净值: {'✅' if nav_ok else '❌'}")
    lines.append(f"   最新日期: {nav_date or '无'}")
    lines.append("")

    # 8. 大盘数据 (15:35)
    market_date = get_db_latest("daily_market")
    market_ok = same_day(market_date, today)
    lines.append(f"🌐 大盘数据: {'✅' if market_ok else '❌'}")
    lines.append(f"   最新日期: {market_date or '无'}")
    lines.append("")

    # 9. 汇总
    ok_count = sum([sector_ok, k5_ok, sent_ok, etf_ok, margin_ok, lhb_ok, nav_ok, market_ok])
    total = 8
    lines.append("=" * 30)
    if ok_count == total:
        lines.append(f"🟢 全部 {total}/{total} 项正常")
    elif ok_count > 0:
        lines.append(f"🟡 {ok_count}/{total} 项正常，{total-ok_count} 项异常")
    else:
        lines.append(f"🔴 全部 {total} 项异常，请检查")

    return "\n".join(lines)

if __name__ == "__main__":
    print(main())
