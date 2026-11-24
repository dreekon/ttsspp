#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日数据更新检查 —— 同步完成后巡检全链路数据, 把说明推到 TSP 任务报告看板。

背景:
    盘后链路是「.15 stockdb 同步 (16:30) + TSP 盘后管道」两段, 谁先谁后不固定,
    且每轮 data* 目录数量不固定。本脚本不猜进度, 只等「数据本身可验证就绪」:
    日K 定版 (quote_ts ≥ 15:00) 且 分钟K 收满 (≥14:57) 才出报告。

产出:
    一份 Markdown 说明 POST 到 /api/wb/tasks (看板: 「定时任务报告看板」页),
    与财经早报/新闻分析等其他任务报告并列归档。

用法:
    daily_data_report.py             # 立即巡检并推送 (数据未就绪也照实标注)
    daily_data_report.py --wait      # 轮询等到就绪再推送 (systemd timer 用)
    daily_data_report.py --dry-run   # 只打印报告, 不推送
    daily_data_report.py --force     # 忽略「当日已推送」去重

退出码: 0 = 已推送或已跳过; 1 = 推送失败; 2 = 非交易日跳过。
"""
from __future__ import annotations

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
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("TSP_DATA_DIR", TSP_HOME + "/data"))
BACKEND_DIR = Path(os.environ.get("TSP_BACKEND_DIR", TSP_HOME + "/backend"))
BASE_URL = os.environ.get("TSP_BASE_URL", "http://127.0.0.1:8888")
TASK_NAME = "每日数据更新检查"
# 上报方简称: 看板按此区分来源 (workbuddy / tsp / hermes / dsh ...)
REPORTER = os.environ.get("REPORT_AUTHOR", "tsp-cron")
CN = ZoneInfo("Asia/Shanghai")

# .15 stockdb (LGDB 兼容接口) —— 分钟线与分时图的上游
# 读服务已迁到 NAS 本地（2026-11-01），.15 的 7899 不再常驻
STOCKDB = os.environ.get("STOCKDB_URL", "http://10.10.10.10:7899")

# 就绪门槛: 低于此认为当日尚未落完 (留足停牌/新股余量, 不必取满 5567)
MIN_DAILY_ROWS = 4000
MIN_MINUTE_SYMBOLS = 4000
DAILY_FINAL_AT = dtime(15, 0)   # 与 quote_service._FINAL_BOUNDARY["close_final"] 对齐
MINUTE_FINAL_AT = dtime(14, 57)

# .15 Windows 侧 HTTP 镜像 (8000) —— 数据更新的源头与就绪信号发布点
WIN_MIRROR = os.environ.get("WIN_MIRROR_URL", "http://10.10.10.15:8000")
# 交易日闭市后超过这个小时数仍无当日 ready 信号 → 判当日未更新
READY_GRACE_HOURS = int(os.environ.get("READY_GRACE_HOURS", "12"))
MARKET_CLOSE_AT = dtime(15, 0)

# --wait 的最晚等待时刻。日K 实测落盘 19:00~19:38（主流水线 19:00 启动），
# 原 18:00 比数据到达早近 2 小时，导致每天报告必然显示「日K 缺口」。
WAIT_DEADLINE = os.environ.get("REPORT_DEADLINE", "19:50")
POLL_SECONDS = int(os.environ.get("REPORT_POLL_SECONDS", "300"))

WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


# ────────────────────────────── 基础工具 ──────────────────────────────

def now() -> datetime:
    return datetime.now(CN)


def partition_files(day_dir: Path) -> list[Path]:
    """单日分区内的数据文件（兼容 part.parquet 与上游流式落盘的 part-stream-*.parquet）。"""
    if not day_dir.is_dir():
        return []
    return sorted(p for p in day_dir.glob("part*.parquet") if p.is_file())


def part_path(table: str, day: date | None) -> Path | None:
    """目标分区的数据文件列表（取首个）；无数据返回 None。

    分区内可能是多个文件（流式落盘 + 合并残留），仍按单一路径返回会让日报漏行,
    因此只作为「该日是否有数据」的判定与首文件入口, 读取请用 partition_files()。
    """
    base = DATA_DIR / table
    if day is not None:
        files = partition_files(base / f"date={day.isoformat()}")
        return files[0] if files else None
    parts = sorted(base.glob("date=*"))
    for entry in reversed(parts):
        files = partition_files(entry)
        if files:
            return files[0]
    return None


def part_days(table: str) -> list[date]:
    """有数据文件的分区日期（任一命名都算, 只看目录名会把空分区算成有数据）。"""
    base = DATA_DIR / table
    out: list[date] = []
    if not base.is_dir():
        return out
    for p in base.glob("date=*"):
        if not partition_files(p):
            continue
        try:
            out.append(date.fromisoformat(p.name[5:]))
        except ValueError:
            continue
    return sorted(out)


_con = None


def q(sql: str):
    """跑一条 duckdb 查询; 出错返回 None (缺表/缺列都不该让报告失败)。"""
    global _con
    try:
        import duckdb
        if _con is None:
            _con = duckdb.connect()
        return _con.execute(sql).fetchall()
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] query failed: {exc}", file=sys.stderr)
        return None


def pp(path: Path) -> str:
    return str(path)


def pp_glob(path: Path) -> str:
    """分区内全部数据文件的 duckdb 读取参数（兼容 part-stream-*.parquet）。

    返回 `read_parquet` 可直接用的字面量：单文件 `'...'`，多文件 `['...', ...]`。
    """
    files = partition_files(path.parent)
    if not files:
        return f"'{pp(path)}'"
    if len(files) == 1:
        return f"'{pp(files[0])}'"
    return "[" + ", ".join(f"'{pp(p)}'" for p in files) + "]"


def fmt_int(n) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "—"


def ts_to_dt(ms) -> datetime | None:
    try:
        v = int(ms or 0)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    # 兼容秒/毫秒
    return datetime.fromtimestamp(v / 1000 if v > 10**11 else v, tz=CN)


# ────────────────────────────── 数据采集 ──────────────────────────────

def _load_calendar_is_trading_day():
    """取后端权威日历判定；后端包不可用时返回 None（调用方退回分区判据）。"""
    try:
        from app.services.trading_calendar import is_trading_day as _cal
        return _cal
    except Exception:  # noqa: BLE001 — 缺后端包不该让报表脚本挂掉
        pass
    try:
        sys.path.insert(0, str(BACKEND_DIR))
        from app.services.trading_calendar import is_trading_day as _cal
        return _cal
    except Exception:  # noqa: BLE001
        return None


_CAL_IS_TRADING_DAY = _load_calendar_is_trading_day()


def is_trading_day(day: date) -> bool:
    """`day` 是否交易日。

    日历优先（`data/trading_calendar/all.parquet`，198 天前已废除按周几近似）；
    只有日历没资格回答（表缺失 / 该日超出日历范围）时才退回「指数日K 当日有分区」。

    **为什么不能拿分区当主判据**：指数日K 由盘后管道 19:00 之后才写。日报 16:30
    触发时当日分区必然不存在，于是每个工作日都被判成「非交易日」直接 rc=2 退出
    —— 2026-11-06 起连续 13 个工作日空跑（11-06/09~13/16~20/23），直到 11-24
    才发现。分区判据还会把「同步失败」和「休市」混成同一个现象。
    """
    if _CAL_IS_TRADING_DAY is not None:
        try:
            verdict = _CAL_IS_TRADING_DAY(day, DATA_DIR)
        except Exception:  # noqa: BLE001 — 日历坏了退回分区判据
            verdict = None
        if verdict is not None:
            return verdict
    return part_path("kline_index_daily", day) is not None


def trading_day_refs(today: date, *, lookback: int = 15) -> list[date]:
    """最近 `lookback` 个交易日（日历优先，缺失时退回指数日K 分区）。

    用于「ETF 日K 缺哪几天」这类需要交易日基准的场景：分区口径会漏掉当日
    （分区尚未写入时的正常状态），日历口径不会。
    """
    if _CAL_IS_TRADING_DAY is not None:
        try:
            from app.services.trading_calendar import trading_days as _cal_days
            start = today - timedelta(days=lookback * 3 + 20)
            days = [d for d in _cal_days(start, today, DATA_DIR) if d <= today]
            if days:
                return days[-lookback:]
        except Exception:  # noqa: BLE001
            pass
    return [d for d in part_days("kline_index_daily") if d <= today][-lookback:]


def daily_stats(day: date) -> dict:
    p = part_path("kline_daily", day)
    if p is None:
        return {"exists": False}
    out = {"exists": True}
    r = q(f"select count(*), count(distinct symbol) from read_parquet({pp_glob(p)})")
    if r:
        out["rows"], out["symbols"] = int(r[0][0]), int(r[0][1])
    r = q(f"select max(quote_ts), min(quote_ts) from read_parquet({pp_glob(p)})")
    if r:
        out["quote_ts_max"] = ts_to_dt(r[0][0])
        out["quote_ts_min"] = ts_to_dt(r[0][1])
    return out


def minute_stats(day: date) -> dict:
    p = part_path("kline_minute", day)
    if p is None:
        return {"exists": False}
    out = {"exists": True}
    r = q(
        f"select count(*), count(distinct symbol), min(datetime), max(datetime) "
        f"from read_parquet({pp_glob(p)})"
    )
    if r:
        out["rows"] = int(r[0][0])
        out["symbols"] = int(r[0][1])
        out["dt_min"], out["dt_max"] = r[0][2], r[0][3]
    r = q(f"select source, count(*) from read_parquet({pp_glob(p)}) group by 1 order by 2 desc")
    if r:
        out["sources"] = [(str(a), int(b)) for a, b in r[:4]]
    if out.get("symbols"):
        out["bars_per_symbol"] = round(out["rows"] / out["symbols"], 1)
    return out


def table_quick(table: str, day: date) -> dict:
    p = part_path(table, day)
    if p is None:
        return {"exists": False}
    r = q(f"select count(*), count(distinct symbol) from read_parquet({pp_glob(p)})")
    if not r:
        return {"exists": True}
    return {"exists": True, "rows": int(r[0][0]), "symbols": int(r[0][1])}


def etf_gap(today: date) -> dict:
    etf_days = set(part_days("kline_etf_daily"))
    latest = max(etf_days) if etf_days else None
    # 交易日基准取权威日历（分区口径会漏掉当日：分区 19:00 后才写，日报 16:30 就跑）
    ref = trading_day_refs(today)
    missing = [d for d in ref if d not in etf_days]
    syms = None
    if latest:
        st = table_quick("kline_etf_daily", latest)
        syms = st.get("symbols")
    return {"latest": latest, "missing": missing, "symbols": syms}


def sync_jobs(today: date) -> list[dict]:
    out = []
    base = DATA_DIR / "job_store"
    if not base.is_dir():
        return out
    files = sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime)[-40:]
    for f in files:
        try:
            j = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        started = j.get("started_at") or ""
        try:
            st = datetime.fromisoformat(started.replace("Z", "+00:00")).astimezone(CN)
        except Exception:  # noqa: BLE001
            continue
        if st.date() != today:
            continue
        out.append(
            {
                "status": j.get("status"),
                "stage": j.get("stage"),
                "error": j.get("error"),
                "duration": j.get("duration_s"),
                "started": st,
                "result": j.get("result"),
                "progress": j.get("progress"),
            }
        )
    out.sort(key=lambda r: r["started"])
    return out


def integrity_issue_list() -> list[str]:
    """复用后端既有完整性扫描 (缺依赖/异常时降级为 None)。"""
    try:
        sys.path.insert(0, str(BACKEND_DIR))
        from app.services import data_integrity  # noqa: PLC0415

        issues = data_integrity.scan_recent_integrity(DATA_DIR)
        return [f"{i.day.isoformat()} {i.table} {i.kind}" for i in issues]
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] integrity scan unavailable: {exc}", file=sys.stderr)
        return []


def s10_today(today: date) -> dict:
    f = DATA_DIR / "s10_premium_events.jsonl"
    if not f.exists():
        return {"exists": False, "count": 0}
    cnt, last = 0, None
    try:
        with f.open(encoding="utf-8") as fh:
            for line in fh:
                if today.isoformat() in line:
                    cnt += 1
                    last = line.strip()
    except Exception:  # noqa: BLE001
        pass
    return {"exists": True, "count": cnt, "last": last}


NEWS_TABLES = (("news_feed", "新闻入库"), ("news_count", "新闻热度聚合"))


def news_pipeline_probe(today: date) -> dict:
    """新闻链路体检：seg 采集 → ext 表 news_feed/news_count 是否跟上了当日。

    背景 (2026-11-23 复盘改造时发现): 采集 (22:21 news_collect_seg) 一直正常,
    但入库 (22:24 import_news_to_ext) / 聚合 (22:30 build_news_count) 因鉴权
    (sessions 401) 静默失败, 表停在 2026-11-18 断 2 个交易日, 报告里此前没有任何
    新闻项 —— AI 复盘照样生成, 只是新闻节被降级, 无人察觉。

    返回 {"seg_today": int, "tables": {名: {"last": str|None, "gap": bool}},
          "missing": [说明...], "latest_seg": str|None}
    """
    seg_dir = Path(TSP_HOME) / "scripts" / "trading" / "news" / "raw" / "seg"
    segs = sorted(seg_dir.glob(f"{today.isoformat()}_*.json")) if seg_dir.is_dir() else []
    latest_seg = segs[-1].name if segs else None

    # 交易日历是权威 (指数日K 分区可能含非交易日残留, 不能当交易日依据)
    try:
        from app.services.trading_calendar import is_trading_day as _cal_is_trading_day
        _fallback = lambda d: part_path("kline_index_daily", d) is not None  # noqa: E731

        def is_td(d: date) -> bool:
            """日历答不了 (None) 时退回分区判据。"""
            r = _cal_is_trading_day(d, DATA_DIR)
            return _fallback(d) if r is None else r
    except Exception:  # noqa: BLE001 — 报表脚本不依赖后端包, 缺依赖时退回分区判据
        is_td = lambda d: part_path("kline_index_daily", d) is not None  # noqa: E731
    trading_days = [d for d in part_days("kline_index_daily") if d <= today and is_td(d)]
    # 巡检日尚未写入分区时(盘前/盘中), 市场最新交易日以本地最近的指数日K分区为准
    latest_day = trading_days[-1] if trading_days else today
    out: dict = {"seg_today": len(segs), "latest_seg": latest_seg, "tables": {}, "missing": []}
    _last_seen: dict[str, date | None] = {}
    for table, label in NEWS_TABLES:
        base = DATA_DIR / "ext_data" / table / "timeseries"
        days = sorted(d for d in part_days(f"ext_data/{table}/timeseries") if d <= today)
        last = days[-1] if days else None
        _last_seen[table] = last
        # news_count 是 news_feed 的下游聚合, 只跟 news_feed 比
        upstream = latest_day if table == "news_feed" else _last_seen.get("news_feed")
        if table != "news_feed" and upstream is None:
            upstream = latest_day
        out["tables"][table] = {"last": last.isoformat() if last else None,
                                "gap": last != upstream}
        if last == upstream:
            continue
        # 落后了：只有「表里缺掉的交易日，恰好有 seg 文件可补」才判可补，避免误报
        start = last or (trading_days[0] if trading_days else today)
        lag_days = [d for d in trading_days if d > start and (upstream is None or d <= upstream)]
        backfillable = [d for d in lag_days
                        if seg_dir.is_dir() and list(seg_dir.glob(f"{d.isoformat()}_*.json"))]
        last_txt = last.isoformat() if last else "无分区"
        expect_txt = latest_day.isoformat() if table == "news_feed" else (
            upstream.isoformat() if upstream else "无")
        up_txt = (f"，落后 {len(lag_days)} 个交易日(应有到 {expect_txt})" if lag_days
                  else f"，差 {expect_txt}(有数据但非交易日/上游未更新)")
        if table != "news_feed" and upstream is not None:
            up_txt += f"，上游 news_feed 最新 {upstream.isoformat()}"
        out["missing"].append(
            f"{label}({table}) 最新 {last_txt}{up_txt}"
            + (f"（其中 {len(backfillable)} 天有 seg 文件可直接补）" if backfillable else "")
        )
    return out


def sync_ready_probe(today: date) -> dict:
    """探 .15:8000 的 sync_ready.json —— 数据更新是否完成。

    .15 的每日流程跑完（云端下载 + 生成 manifest）后才写这个文件，
    所以它是「源头已就绪」的唯一可信信号：下载失败或 manifest 生成失败都不会写。
    返回 {"ok": bool, "iso": str|None, "age_hours": float|None, "error": str|None}
    """
    url = f"{WIN_MIRROR}/sync_ready.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tsp-data-report"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
        import json as _json

        info = _json.loads(raw)
        iso = str(info.get("iso") or "")
        ts = int(info.get("ts") or 0)
        if not iso:
            return {"ok": False, "iso": None, "age_hours": None, "error": "sync_ready.json 缺少 iso"}
        ready_dt = datetime.fromtimestamp(ts, CN) if ts else None
        age = (now() - ready_dt).total_seconds() / 3600.0 if ready_dt else None
        same_day = bool(ready_dt and ready_dt.date() == today)
        return {"ok": same_day, "iso": iso, "age_hours": age, "error": None, "dt": ready_dt}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "iso": None, "age_hours": None, "error": str(exc)[:120]}


def stockdb_probe() -> dict:
    """探 .15:7899 日K/分钟K 两个端点 (只判可达与体量, 不解析私有二进制)。"""
    out = {}
    for label, target in (("daily", "日k:600702"), ("minute", "分钟k:600702")):
        url = f"{STOCKDB}/?cmd=get&t={urllib.parse.quote(target)}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "tsp-data-report"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read()
                out[label] = {"status": resp.status, "bytes": len(body)}
        except Exception as exc:  # noqa: BLE001
            out[label] = {"status": None, "error": str(exc)[:120], "bytes": 0}
    return out


def readiness(today: date) -> tuple[bool, dict, dict]:
    d = daily_stats(today)
    m = minute_stats(today)
    d_ok = bool(
        d.get("exists")
        and d.get("rows", 0) >= MIN_DAILY_ROWS
        and d.get("quote_ts_max")
        and d["quote_ts_max"].date() == today
        and d["quote_ts_max"].time() >= DAILY_FINAL_AT
    )
    m_ok = bool(
        m.get("exists")
        and m.get("symbols", 0) >= MIN_MINUTE_SYMBOLS
        and m.get("dt_max")
        and m["dt_max"].date() == today
        and m["dt_max"].time() >= MINUTE_FINAL_AT
    )
    return (d_ok and m_ok), d, m


# ────────────────────────────── 报告生成 ──────────────────────────────

def build_report(today: date, ready: bool, d: dict, m: dict) -> tuple[str, str]:
    nowdt = now()
    core: list[str] = []   # 核心表缺口 → 判 fail
    side: list[str] = []   # 非核心 (ETF/任务/完整性/上游探针) → 只提示
    lines: list[str] = []

    idx = table_quick("kline_index_daily", today)
    enr = table_quick("kline_daily_enriched", today)
    etf = etf_gap(today)
    jobs = sync_jobs(today)
    integ = integrity_issue_list()
    news = news_pipeline_probe(today)
    s10 = s10_today(today)
    sb = stockdb_probe()
    rd = sync_ready_probe(today)

    # ---- 状态判定 ----
    if not d.get("exists"):
        core.append("日K 当日无分区: 盘后同步还没写盘")
    elif d.get("quote_ts_max") and d["quote_ts_max"].time() < DAILY_FINAL_AT:
        core.append(
            f"日K 停留在盘中快照 ({d['quote_ts_max']:%H:%M}), 未定版到 15:00 收盘价"
        )
    elif d.get("rows", 0) < MIN_DAILY_ROWS:
        core.append(f"日K 覆盖只有 {fmt_int(d.get('rows'))} 只, 低于全市场量级")

    if not m.get("exists"):
        core.append("分钟K 当日无分区")
    elif m.get("dt_max") and m["dt_max"].time() < MINUTE_FINAL_AT:
        core.append(f"分钟K 只到 {m['dt_max']:%H:%M}, 尾盘未收满")
    elif m.get("symbols", 0) < MIN_MINUTE_SYMBOLS:
        core.append(f"分钟K 覆盖仅 {fmt_int(m.get('symbols'))} 只")

    if etf["missing"]:
        gap_txt = "、".join(x.strftime("%m-%d") for x in etf["missing"][-5:])
        side.append(f"ETF 日K 缺 {len(etf['missing'])} 个交易日 ({gap_txt})")

    if enr.get("exists") and d.get("rows") and enr.get("rows", 0) < d["rows"] * 0.98:
        core.append(
            f"日K衍生表(enriched) {fmt_int(enr.get('rows'))} 行 < 日K {fmt_int(d.get('rows'))} 行, 衍生计算未跟上"
        )

    if not (idx.get("exists") and idx.get("rows", 0) >= 5):
        core.append(f"指数日K 当日缺失或覆盖不足 ({fmt_int(idx.get('rows'))} 条)")

    failed_jobs = [j for j in jobs if j["status"] == "failed"]
    if failed_jobs:
        reasons = {str(j.get("error") or "未知"): 0 for j in failed_jobs}
        for j in failed_jobs:
            k = str(j.get("error") or "未知")
            reasons[k] += 1
        txt = ", ".join(f"{k}×{v}" for k, v in reasons.items())
        side.append(f"今日同步任务失败 {len(failed_jobs)} 次 ({txt})")

    # 数据更新就绪信号：.15 每日流程跑完才写，是「源头已就绪」的唯一可信凭据
    close_dt = datetime.combine(today, MARKET_CLOSE_AT, tzinfo=CN)
    grace_dt = close_dt + timedelta(hours=READY_GRACE_HOURS)
    # 只有当巡检日就是今天时，才有「闭市后超时」的概念；补跑历史日不做超时判定
    deadline_applies = nowdt.date() == today
    if rd.get("error"):
        if deadline_applies and nowdt >= grace_dt:
            core.append(
                f"数据更新就绪信号读取失败（{rd['error']}），闭市后已超 {READY_GRACE_HOURS}h"
            )
        else:
            side.append(f"数据更新就绪信号读取失败（{rd['error']}）")
    elif rd.get("ok"):
        side.append(f"数据更新已就绪（sync_ready {rd['iso']}）")
    else:
        last = rd.get("iso") or "无"
        hours = rd.get("age_hours")
        age_txt = f"，距上次 {hours:.1f}h" if hours is not None else ""
        if deadline_applies and nowdt >= grace_dt:
            core.append(
                f"今日数据未更新：sync_ready 仍是 {last}{age_txt}，"
                f"闭市后已超 {READY_GRACE_HOURS}h"
            )
        elif deadline_applies:
            side.append(
                f"今日数据尚未更新（sync_ready={last}{age_txt}），{READY_GRACE_HOURS}h 宽限期内"
            )
        else:
            side.append(f"{today} 非当日巡检，跳过就绪超时判定（sync_ready={last}）")

    if sb["daily"].get("status") != 200:
        core.append("stockdb NAS:7899 日K 端点不可达")
    elif sb["minute"].get("status") != 200:
        side.append("stockdb NAS:7899 分钟K 端点不可达 (日K 端点正常)")

    if integ:
        side.append(f"完整性扫描发现 {len(integ)} 个问题分区 (见下)")

    # 新闻链路：采集有产物但表没跟上 = 入库环节静默失败（2026-11-19 起断 2 天是这么漏的）
    for msg in news["missing"]:
        side.append(msg)

    problems = core + side

    # ---- 一句话结论 ----
    intraday = nowdt.time() < dtime(15, 30)
    if not ready and intraday:
        verdict = "**盘中中间态**：日K 仍为快照、分钟K 未收满属正常，收盘定版后本报告会自动重出。"
        status = "ok"
    elif not ready:
        verdict = "**未就绪**：当日数据未在预期时间内落完，下列缺口需人工确认。"
        status = "fail"
    elif core:
        verdict = f"**核心数据有缺口**：{len(core)} 项核心问题、{len(side)} 项非核心提示，需关注。"
        status = "fail"
    elif side:
        verdict = f"**核心正常，{len(side)} 项非核心缺口待跟进**（日K 已定版、分钟K 收满）。"
        status = "ok"
    else:
        verdict = "**全链路正常**：日K 已定版、分钟K 收满、ETF 无新增缺口。"
        status = "ok"

    # ---- 正文 ----
    lines.append(f"# 每日数据更新检查｜{today.isoformat()}（{WEEK[today.weekday()]}）")
    lines.append("")
    lines.append(f"**结论**：{verdict}")
    lines.append("")
    lines.append(
        f"> 巡检时间 {nowdt:%Y-%m-%d %H:%M} · 数据盘 `data/` · "
        f"上游 stockdb {STOCKDB.replace('http://', '')} · 门户 {BASE_URL.replace('http://', '')}"
    )
    lines.append("")

    # 一、核心表
    lines.append("## 一、核心表当日更新")
    lines.append("")
    lines.append("| 表 | 当日/最新 | 记录数 | 覆盖标的 | 状态 |")
    lines.append("|---|---|---|---|---|")

    def mark(ok: bool, warn: bool = False) -> str:
        return "正常" if ok else ("待观察" if warn else "缺口")

    if d.get("exists"):
        d_final = bool(d.get("quote_ts_max") and d["quote_ts_max"].time() >= DAILY_FINAL_AT)
        d_ok = d_final and d.get("rows", 0) >= MIN_DAILY_ROWS
        when = f"{today:%m-%d} {d['quote_ts_max']:%H:%M}" if d.get("quote_ts_max") else f"{today:%m-%d}"
        lines.append(
            f"| 日K（个股） | {when}{' 定版' if d_final else ' 盘中快照'} | "
            f"{fmt_int(d.get('rows'))} | {fmt_int(d.get('symbols'))} | {mark(d_ok)} |"
        )
    else:
        lines.append(f"| 日K（个股） | 无 | — | — | 缺口 |")

    if m.get("exists"):
        m_final = bool(m.get("dt_max") and m["dt_max"].time() >= MINUTE_FINAL_AT)
        m_ok = m_final and m.get("symbols", 0) >= MIN_MINUTE_SYMBOLS
        span = f"{m['dt_min']:%H:%M}–{m['dt_max']:%H:%M}" if m.get("dt_max") else "—"
        lines.append(
            f"| 分钟K | {today:%m-%d} {span} | {fmt_int(m.get('rows'))} | "
            f"{fmt_int(m.get('symbols'))} | {mark(m_ok)} |"
        )
    else:
        lines.append("| 分钟K | 无 | — | — | 缺口 |")

    if enr.get("exists"):
        enr_ok = bool(d.get("rows")) and enr.get("rows", 0) >= d["rows"] * 0.98
        lines.append(
            f"| 日K 衍生（enriched） | {today:%m-%d} | {fmt_int(enr.get('rows'))} | "
            f"{fmt_int(enr.get('symbols'))} | {mark(enr_ok)} |"
        )
    else:
        lines.append("| 日K 衍生（enriched） | 无 | — | — | 缺口 |")

    etf_ok = etf["latest"] == today
    lines.append(
        f"| ETF 日K | {etf['latest'].isoformat() if etf['latest'] else '无'} | — | "
        f"{fmt_int(etf['symbols'])} | {mark(etf_ok)} |"
    )

    idx_ok = idx.get("exists") and idx.get("rows", 0) >= 5
    lines.append(
        f"| 指数日K | {today:%m-%d} | {fmt_int(idx.get('rows'))} | "
        f"{fmt_int(idx.get('symbols'))} | {mark(bool(idx_ok))} |"
    )
    lines.append("")

    # 一(补)、数据更新就绪信号
    lines.append("## 数据更新就绪信号（.15 → NAS）")
    lines.append("")
    if rd.get("error"):
        lines.append(f"- **读取失败**：{rd['error']}")
    elif rd.get("ok"):
        lines.append(f"- **今日已就绪**：sync_ready = `{rd['iso']}`")
    else:
        lines.append(f"- **今日未就绪**：sync_ready = `{rd.get('iso') or '无'}`")
    if rd.get("age_hours") is not None:
        lines.append(f"- 距上次就绪信号：{rd['age_hours']:.1f} 小时")
    lines.append(
        f"- 判定口径：交易日闭市（{MARKET_CLOSE_AT:%H:%M}）后 {READY_GRACE_HOURS} 小时内视为宽限期，"
        f"超时未见当日信号判为「数据未更新」"
    )
    lines.append("")

    # 二、链路探针
    lines.append("## 二、数据链路探针")
    lines.append("")
    lines.append("| 链路 | 探针 | 结果 | 状态 |")
    lines.append("|---|---|---|---|")
    # 数据更新就绪信号优先展示（源头是否把数据准备好了）
    if rd.get("error"):
        lines.append(f"| 数据更新就绪（.15:8000） | GET sync_ready.json | {rd['error']} | 缺口 |")
    elif rd.get("ok"):
        lines.append(f"| 数据更新就绪（.15:8000） | GET sync_ready.json | `{rd['iso']}` | 正常 |")
    else:
        lines.append(
            f"| 数据更新就绪（.15:8000） | GET sync_ready.json | 未更新（`{rd.get('iso') or '无'}`） | 缺口 |"
        )
    for label, key, name in (
        ("stockdb 日K（NAS:7899）", "daily", "GET 日k:600702"),
        ("stockdb 分钟K（NAS:7899）", "minute", "GET 分钟k:600702"),
    ):
        r = sb[key]
        if r.get("status") == 200:
            lines.append(f"| {label} | {name} | HTTP 200 · {r['bytes'] / 1024 / 1024:.1f}MB | 正常 |")
        else:
            lines.append(f"| {label} | {name} | {r.get('error') or '不可达'} | 缺口 |")
    src_txt = "、".join(f"{s}({fmt_int(n)})" for s, n in (m.get("sources") or [])) or "—"
    lines.append(f"| 分钟K 写入源 | kline_minute.source | {src_txt} | 参考 |")
    if m.get("bars_per_symbol"):
        lines.append(
            f"| 分钟K 密度 | 行数/标的 | {m['bars_per_symbol']} 根/只（满档 240） | 参考 |"
        )
    lines.append("")

    # 三、今日同步任务
    lines.append("## 三、今日同步任务")
    lines.append("")
    if not jobs:
        lines.append("今日无同步任务记录。")
    else:
        ok_n = sum(1 for j in jobs if j["status"] == "succeeded")
        fail_n = sum(1 for j in jobs if j["status"] == "failed")
        run_n = sum(1 for j in jobs if j["status"] == "running")
        lines.append(f"共 {len(jobs)} 次：成功 {ok_n}、失败 {fail_n}" + (f"、进行中 {run_n}" if run_n else "") + "。")
        lines.append("")
        lines.append("| 开始 | 状态 | 阶段 | 进度 | 耗时 | 错误/结果 |")
        lines.append("|---|---|---|---|---|---|")
        for j in jobs[-8:]:
            dur = f"{j['duration']:.0f}s" if j.get("duration") else "—"
            note = j.get("error") or ""
            if not note and j.get("result"):
                note = json.dumps(j["result"], ensure_ascii=False)[:60]
            st = {"succeeded": "成功", "failed": "失败", "running": "进行中"}.get(
                str(j.get("status")), str(j.get("status"))
            )
            lines.append(
                f"| {j['started']:%H:%M} | {st} | {j.get('stage') or '—'} | "
                f"{j.get('progress') if j.get('progress') is not None else '—'} | {dur} | {note[:50] or '—'} |"
            )
    lines.append("")

    # 四、异常与建议
    lines.append("## 四、异常与建议")
    lines.append("")
    if not problems:
        lines.append("今日未发现缺口。")
    else:
        for i, p in enumerate(problems, 1):
            lines.append(f"{i}. {p}")
        lines.append("")
        lines.append("**建议**：")
        for p in problems:
            if "ETF 日K" in p:
                lines.append(
                    "- ETF 日K 走 TickFlow Free 档（盘中不更新），要么换付费 key，要么把 ETF 日K 切到 fuyao，"
                    "否则缺口会一直累积。"
                )
            elif "stockdb" in p:
                lines.append(
                    "- stockdb 端点不可达先查 .15 是否在跑：`schtasks /query /tn stockdb-service`，"
                    "再看 `D:\\stockdb\\stockdb_sync.log` 最近一轮是否收尾。"
                )
            elif "同步任务失败" in p:
                lines.append(
                    "- 失败任务看具体原因：`后端重启` 属被动中断，`用户手动取消` 属主动终止；"
                    "核心表若仍正常则无需重跑。"
                )
            elif "分钟K" in p:
                lines.append("- 分钟K 缺口先确认 7899 上游当日是否有数据，再决定是否单独补拉分钟线。")
            elif "日K" in p:
                lines.append("- 日K 未定版时不要跑衍生计算，等盘后批次收尾后重跑 enriched。")
            elif "新闻" in p:
                lines.append(
                    "- 新闻断更先看 `scripts/trading/logs/import_news_to_ext_*.log` 是否 401："
                    "入库脚本用 `data/user_data/auth.json` 的会话调用 `/api/ext-data/*`，"
                    "会话失效就会静默失败；seg 文件仍在 `scripts/trading/news/raw/seg/`，"
                    "重新登录后再跑 `import_news_to_ext.py --days N` 与 `build_news_count.py` 即可补齐。"
                )
    if integ:
        lines.append("")
        lines.append("完整性扫描明细：")
        for it in integ[:10]:
            lines.append(f"- `{it}`")
    lines.append("")

    # 五、其他
    lines.append("## 五、其他数据面")
    lines.append("")
    lines.append(
        f"- S10 溢价事件：今日 {s10['count']} 条" + ("（无触发）" if s10["count"] == 0 else "")
    )
    news_last = news["tables"].get("news_feed", {}).get("last") or "未同步"
    cnt_last = news["tables"].get("news_count", {}).get("last") or "未同步"
    lines.append(
        f"- 新闻：seg 今日 {news['seg_today']} 份"
        + (f"（最新 {news['latest_seg']}）" if news["latest_seg"] else "")
        + f" · news_feed 最新 {news_last} · news_count 最新 {cnt_last}"
    )
    fin_days = part_days("financials/income") if (DATA_DIR / "financials" / "income").is_dir() else []
    lines.append(f"- 财务（income 分区）：{'最新 ' + fin_days[-1].isoformat() if fin_days else '未同步'}")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(
        "**口径**：日K「定版」= `quote_ts ≥ 15:00` 且覆盖 ≥ "
        f"{MIN_DAILY_ROWS} 只；分钟K「收满」= 覆盖 ≥ {MIN_MINUTE_SYMBOLS} 只且末根 ≥ 14:57。"
        "ETF 缺口以交易日历（`data/trading_calendar/all.parquet`）为交易日基准计算。"
        "本报告由 `scripts/daily_data_report.py` 自动生成。"
    )

    return "\n".join(lines), status


# ────────────────────────────── 推送 ──────────────────────────────

def read_token() -> str | None:
    f = DATA_DIR / "user_data" / ".wb_push_token"
    try:
        tok = f.read_text(encoding="utf-8").strip()
        return tok or None
    except Exception:  # noqa: BLE001
        return None


def already_reported(today: date, *, require_final: bool = True) -> bool:
    f = DATA_DIR / "user_data" / "wb_tasks.jsonl"
    if not f.exists():
        return False
    try:
        with f.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or TASK_NAME not in line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if r.get("task") != TASK_NAME:
                    continue
                ts = datetime.fromtimestamp(r.get("ts", 0) / 1000, tz=CN)
                if ts.date() != today:
                    continue
                # 只有「收盘后推送的版本」才算已出报告; 盘中手工推的可以被收盘版覆盖
                if not require_final or ts.time() >= dtime(15, 30):
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


def post_report(task: str, status: str, content: str) -> bool:
    token = read_token()
    payload = json.dumps(
        {"task": task, "status": status, "author": REPORTER, "content": content},
        ensure_ascii=False,
    ).encode()
    url = f"{BASE_URL}/api/wb/tasks"
    if token:
        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                "User-Agent": f"{REPORTER}/1.0",
                "X-Reporter": REPORTER,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8", "replace")
                print(f"[ok] pushed to tsp: {body}")
                return True
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            print(f"[warn] HTTP {exc.code} from tsp: {detail}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] push failed: {exc}", file=sys.stderr)

    # 兜底: 后端不可用 (重启/未起) 时直写存储, 保证记录不丢
    try:
        sys.path.insert(0, str(BACKEND_DIR))
        from app.services import wb_task_store  # noqa: PLC0415

        rec = wb_task_store.append(
            DATA_DIR, task=task, status=status, content=content, author=REPORTER
        )
        print(f"[ok] wrote directly to store, ts={rec['ts']}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[error] fallback append failed: {exc}", file=sys.stderr)
        return False


# ────────────────────────────── 主流程 ──────────────────────────────

def deadline_dt(today: date) -> datetime:
    hh, mm = (int(x) for x in WAIT_DEADLINE.split(":"))
    return datetime.combine(today, dtime(hh, mm), tzinfo=CN)


def main() -> int:
    ap = argparse.ArgumentParser(description="TSP 每日数据更新检查")
    ap.add_argument("--wait", action="store_true", help="轮询等到数据就绪再推送")
    ap.add_argument("--dry-run", action="store_true", help="只打印不推送")
    ap.add_argument("--force", action="store_true", help="忽略当日已推送去重")
    args = ap.parse_args()

    today = now().date()
    if not is_trading_day(today):
        print(f"[skip] {today} 非交易日 (交易日历判定)")
        return 2

    if args.wait:
        deadline = deadline_dt(today)
        while True:
            ready, d, m = readiness(today)
            if ready:
                print(f"[ok] 数据就绪 @ {now():%H:%M:%S}")
                break
            if now() >= deadline:
                print(f"[warn] 等到 {WAIT_DEADLINE} 仍未就绪, 按实况出报告")
                break
            print(
                f"[wait] {now():%H:%M} 未就绪 "
                f"(日K rows={d.get('rows')} ts={d.get('quote_ts_max')}, "
                f"分钟K syms={m.get('symbols')} dt={m.get('dt_max')}), "
                f"{POLL_SECONDS}s 后重试"
            )
            time.sleep(POLL_SECONDS)
    else:
        ready, d, m = readiness(today)

    content, status = build_report(today, ready, d, m)

    if args.dry_run:
        print(content)
        print(f"\n[status={status} ready={ready}] (dry-run, 未推送)")
        return 0

    if already_reported(today) and not args.force:
        print(f"[skip] {today} 已推送过「{TASK_NAME}」, 用 --force 覆盖")
        return 0

    ok = post_report(TASK_NAME, status, content)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
