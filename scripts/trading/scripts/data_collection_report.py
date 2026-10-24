#!/usr/bin/env python3
"""数据采集日报 - 每天18:50运行，汇报当天数据完整性（LGDB 版）。

2026-10-20 修订：① 诊断改直连 LGDB 主源 .15（原来 ssh 到退役镜像 .10 查 systemd，
永远报 inactive）；② 两融/龙虎榜/净值的窗口改按交易日（原来按自然日，周一/节后必误报）；
③ 日K/5分钟K 改为带滞后天数的三态（0 天 ✅ / 1 天 ⚠️ / ≥2 天 ❌）。
"""
from datetime import date, timedelta
import json
import os
import subprocess
import urllib.request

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


LGDB_HOST = os.environ.get("LGDB_HOST", "10.10.10.15:7899")


def recent_trading_days(n=3, end=None):
    """最近 n 个交易日（跳过周末）。无节假日日历，但足以兜住周一/节后的误报。"""
    out = []
    d = end or date.today()
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out


def lag_in_trading_days(db_date):
    """最新数据日期落后今天几个交易日；无法解析返回 None。"""
    raw = str(db_date or "").strip().replace("-", "")
    if not raw:
        return None
    if not raw[:8].isdigit():
        return 0  # 分钟级时间戳（HH:MM:SS）等，视为当日
    if len(raw) != 8:
        return None
    try:
        d = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None
    t = date.today()
    if d >= t:
        return 0
    lag, cur = 0, t
    while cur > d:
        cur -= timedelta(days=1)
        if cur.weekday() < 5:
            lag += 1
    return lag


def _mark(lag):
    if lag is None:
        return "❌"
    return "✅" if lag == 0 else ("⚠️" if lag <= 1 else "❌")


def _lag_note(lag):
    if lag is None:
        return "（日期无法解析）"
    return "" if lag == 0 else f"（落后 {lag} 个交易日）"


def probe_lgdb(timeout=6):
    """直接探 LGDB 主源端点是否可达。返回 (reachable, detail)。

    取代原先 ssh 到 .10 查 systemctl 的做法：LGDB 主源 2026-10-14 已迁到 .15，
    .10 只剩退役镜像，查它只会永远报 inactive。
    """
    url = ("http://" + LGDB_HOST + "/?cmd=keys&t="
           "%E6%AF%8F%E6%97%A5%E4%B8%A4%E8%9E%8D&json=1")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tsp-collect-report"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(160).decode("utf-8", "ignore").strip()
        return True, "LGDB " + LGDB_HOST + " 可达" + ("（" + body[:40] + "…）" if body else "")
    except Exception as e:  # noqa: BLE001
        return False, "LGDB " + LGDB_HOST + " 不可达: " + type(e).__name__ + ": " + str(e)


def fetch_sync_status(timeout=8):
    """从 15 的 7898 端点拉同步/服务状态。失败返回 None。

    为什么需要（2026-10-24 立）: 原有日报只核 8 张表最新日期, 看不出「服务挂了」
    和「同步跑了但没跑完」。2026-10-23 实测 stockdb 服务 17:05 启动失败退出,
    7899 断连 5.5 小时, 而日报当天仍显示「日K ✅」(数据停在当天, 日期比对无感)。
    7898 端点由 Windows 计划任务常驻 (lgdb-status-endpoint + keepalive 每5分钟)。
    """
    url = "http://10.10.10.15:7898/status"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tsp-collect-report"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001 — 端点不可用不阻断日报
        return None


def _sync_section(st):
    """把 7898 状态渲染成日报的几行。st=None 表示端点不可达。"""
    if st is None:
        return [
            "🔄 LGDB 同步: ❓",
            "   状态端点 7898 不可达（服务层未知）",
            "",
        ]
    svc = st.get("service") or {}
    syn = st.get("sync") or {}
    lines = []
    # 服务层: 进程 + 端口 + 任务状态
    running = svc.get("process_running")
    port_ok = svc.get("port_7899")
    ok = bool(running and port_ok)
    lines.append(f"🔄 LGDB 服务: {'✅' if ok else '❌'}")
    lines.append(
        f"   进程{'在' if running else '不在'} · 7899{'监听中' if port_ok else '不通'}"
        f" · 任务{svc.get('task_state') or '未知'}"
    )
    # 同步层: rc + 完成分片
    rc = syn.get("last_rc")
    done = syn.get("done_shards") or []
    pend = syn.get("pending_shards") or []
    lines.append(f"   上次同步 rc={rc} · 完成[{','.join(done) or '-'}] · 未完成[{','.join(pend) or '-'}]")
    if syn.get("finished_at"):
        lines.append(f"   结束于 {syn.get('finished_at')}")
    # 分片层: 每个分片是否 complete + 文件数/体积
    shards = st.get("shards") or {}
    if shards:
        parts = []
        for name, info in shards.items():
            if not info.get("exists"):
                continue
            parts.append(f"{name}={'✅' if info.get('complete') else '⏳'}{info.get('size_gb', 0)}G")
        if parts:
            lines.append("   分片: " + " · ".join(parts))
    lines.append("")
    return lines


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
    k5_lag = lag_in_trading_days(k5_date)
    k5_ok = k5_lag is not None and k5_lag <= 1
    lines.append(f"⏱ 5分钟K线(LGDB): {_mark(k5_lag)}")
    lines.append(f"   最新日期: {k5_date or '无'}{_lag_note(k5_lag)}")
    lines.append("")

    # 3. 情绪数据 (15:35)
    sent_date = get_db_latest("daily_sentiment")
    sent_ok = same_day(sent_date, today)
    lines.append(f"📈 情绪数据: {'✅' if sent_ok else '❌'}")
    lines.append(f"   最新日期: {sent_date or '无'}")
    lines.append("")

    # 4. 日K线（采集 cron 已停，LGDB 自维护）
    etf_date = get_db_latest("daily_kline")
    k_lag = lag_in_trading_days(etf_date)
    etf_ok = k_lag is not None and k_lag <= 1
    lines.append(f"📉 日K线(LGDB): {_mark(k_lag)}")
    lines.append(f"   最新日期: {etf_date or '无'}{_lag_note(k_lag)}")
    if not etf_ok:
        reachable, detail = probe_lgdb()
        lines.append("   诊断: " + detail)
        if not reachable:
            lines.append("   [修复] LGDB 端点不通，先查 10.10.10.15:7899 上的 stockdb 进程/端口")
        else:
            lines.append("   [说明] 端点可达但表未更新 = 上游同步未跑，不是查询侧问题")
    lines.append("")

    # 5. 两融数据 (18:10) — 官方 T+1 发布，近三天正常
    margin_date = get_db_latest("daily_margin")
    margin_ok = any(same_day(margin_date, d.isoformat())
                  for d in recent_trading_days(3))
    lines.append(f"💰 两融余额: {'✅' if margin_ok else '❌'}")
    lines.append(f"   最新日期: {margin_date or '无'}")
    lines.append("")

    # 6. 龙虎榜 (15:35) — 当天数据发布较晚，近三天正常
    lhb_date = get_db_latest("daily_lhb")
    lhb_ok = any(same_day(lhb_date, d.isoformat())
                  for d in recent_trading_days(3))
    lines.append(f"🔥 龙虎榜: {'✅' if lhb_ok else '❌'}")
    lines.append(f"   最新日期: {lhb_date or '无'}")
    lines.append("")

    # 7. 基金净值 (09:10) — T+1 更新，QDII 延迟 1-2 天，近三天正常
    nav_date = get_db_latest("daily_nav")
    nav_ok = any(same_day(nav_date, d.isoformat())
                  for d in recent_trading_days(3))
    lines.append(f"📦 基金净值: {'✅' if nav_ok else '❌'}")
    lines.append(f"   最新日期: {nav_date or '无'}")
    lines.append("")

    # 8. 大盘数据 (15:35)
    market_date = get_db_latest("daily_market")
    market_ok = same_day(market_date, today)
    lines.append(f"🌐 大盘数据: {'✅' if market_ok else '❌'}")
    lines.append(f"   最新日期: {market_date or '无'}")
    lines.append("")

    # 9. LGDB 服务与同步状态（7898 端点；端点不可达只提示，不计入 ok_count）
    lines.extend(_sync_section(fetch_sync_status()))

    # 10. 汇总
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
