#!/usr/bin/env python3
"""数据采集日报 - 每天18:50运行。

2026-11-23 修订：主结论改由 data_quality_check 统一产出（AxData 源端 vs
TSP 本地 canonical），消除「日K 恒空 ❌」的误报；原 LGDB 8 项降级为
「附加观察」，不再参与结论。日报与 CLI 共享同一份判据，避免两套标准。
"""
from datetime import date, timedelta
import json
import os
import urllib.request

try:
    import data_quality_check as dqc
except ImportError:  # 同目录脚本由 /usr/bin/python3 运行时正常可导入
    dqc = None

try:
    import lgdb_reader as lgdb
except ImportError:  # /usr/bin/python3 环境缺依赖时不影响主结论
    lgdb = None


def get_db_latest(table):
    """查表最新日期（LGDB 前缀扫描，不用全表 keys）"""
    if lgdb is None:
        return None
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
    if lgdb is None:
        return 0
    try:
        if table == "daily_sectors":
            return len(lgdb.keys(lgdb.TABLE_SECTOR, d + "*"))
        if table == "daily_concepts":
            return len(lgdb.keys(lgdb.TABLE_CONCEPT, d + "*"))
    except Exception:
        pass
    return 0


LGDB_HOST = os.environ.get("LGDB_HOST", "10.10.10.10:7899")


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
    """直接探 LGDB 主源端点是否可达。返回 (reachable, detail)。"""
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
    """从 15 的 7898 端点拉同步/服务状态。失败返回 None。"""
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
    running = svc.get("process_running")
    port_ok = svc.get("port_7899")
    ok = bool(running and port_ok)
    lines.append(f"🔄 LGDB 服务: {'✅' if ok else '❌'}")
    lines.append(
        f"   进程{'在' if running else '不在'} · 7899{'监听中' if port_ok else '不通'}"
        f" · 任务{svc.get('task_state') or '未知'}"
    )
    rc = syn.get("last_rc")
    done = syn.get("done_shards") or []
    pend = syn.get("pending_shards") or []
    lines.append(f"   上次同步 rc={rc} · 完成[{','.join(done) or '-'}] · 未完成[{','.join(pend) or '-'}]")
    if syn.get("finished_at"):
        lines.append(f"   结束于 {syn.get('finished_at')}")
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


def _appendix_lines():
    """LGDB 附加观察（两融/龙虎榜/净值/板块/情绪/大盘），不参与主结论。"""
    today = date.today()
    today_str = today.isoformat()
    lines = ["", "── 附加观察：LGDB 存量项（不参与结论）──"]
    if lgdb is None:
        lines.append("  ⚠️ lgdb_reader 不可用，LGDB 附录跳过")
        return lines

    # 板块/概念
    sector_date = get_db_latest("daily_sectors")
    sector_ok = same_day(sector_date, today_str)
    lines.append(f"🏭 板块概念: {'✅' if sector_ok else '❌'} · 最新 {sector_date or '无'}")
    if sector_ok:
        lines.append(f"   行业{get_db_count('daily_sectors', today_str)}个"
                     f" · 概念{get_db_count('daily_concepts', today_str)}个")
    # 情绪 / 大盘
    sent_date = get_db_latest("daily_sentiment")
    lines.append(f"📈 情绪数据: {'✅' if same_day(sent_date, today_str) else '❌'}"
                 f" · 最新 {sent_date or '无'}")
    market_date = get_db_latest("daily_market")
    lines.append(f"🌐 大盘数据: {'✅' if same_day(market_date, today_str) else '❌'}"
                 f" · 最新 {market_date or '无'}")
    # 5 分钟 K
    k5_date = get_db_latest("minute_kline")
    k5_lag = lag_in_trading_days(k5_date)
    lines.append(f"⏱ 5分钟K线(LGDB): {_mark(k5_lag)} · 最新 {k5_date or '无'}{_lag_note(k5_lag)}")
    # T+1 类，近三天正常
    for label, table in (("💰 两融余额", "daily_margin"),
                         ("🔥 龙虎榜", "daily_lhb"),
                         ("📦 基金净值", "daily_nav")):
        d = get_db_latest(table)
        ok = any(same_day(d, x.isoformat()) for x in recent_trading_days(3))
        lines.append(f"{label}: {'✅' if ok else '❌'} · 最新 {d or '无'}")
    lines.extend(_sync_section(fetch_sync_status()))
    return lines


def main(argv=None):
    if dqc is None:
        return "❌ data_collection_report: 无法导入 data_quality_check（同目录脚本缺失）"
    import argparse

    parser = argparse.ArgumentParser(description="数据采集日报（结论由 data_quality_check 统一产出）")
    parser.add_argument("--date", help="运行日 YYYY-MM-DD，默认今天（用于复现历史日结论）")
    parser.add_argument("--axdata-url", default=None, help="覆盖 AxData URL")
    args = parser.parse_args(argv)
    day = dqc.resolve_day(args.date)
    cfg = dqc.Config(day=day, write=False,
                     axdata_url=args.axdata_url or dqc.DEFAULT_AXDATA_URL)
    findings = dqc.collect_findings(cfg, dqc.DATA_DIR, day)
    expected = dqc.latest_trading_day(
        dqc.DATA_DIR / "trading_calendar" / "trading_calendar.csv", day)
    report = dqc.render_report(findings, day, dqc.min_repro_text(cfg.axdata_url, expected))
    try:
        appendix = "\n".join(_appendix_lines())
    except Exception as exc:  # noqa: BLE001 — 附录失败不影响主结论
        appendix = f"\n（LGDB 附录异常: {type(exc).__name__}: {exc}）"
    return report + "\n" + appendix


if __name__ == "__main__":
    print(main())
