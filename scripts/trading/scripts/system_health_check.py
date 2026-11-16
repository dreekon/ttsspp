#!/usr/bin/env python3
"""TSP 系统健康检查 v2（v0.3.30 现役链路）。

设计约束：
- 主进程解释器是 /usr/bin/python3 3.9（.venv-apple），没有 polars/pyarrow/duckdb。
- 所有 parquet 事实通过 backend/.venv/bin/python 子进程一次性读出，主进程只解析 JSON。
- 交易日历优先读 trading_calendar.csv（stdlib csv）；CSV 导出会滞后，因此再并上
  同一张表 all.parquet 的交易日（由 parquet 探针返回），避免拿过期日历判新鲜度。
- 只读：不写数据、不触发采集、不重启服务。
"""
from __future__ import annotations

import argparse
import ast
import copy
import csv
import http.server
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
    from config import setup_logging
except ImportError as exc:  # 裸 python3 缺少依赖时，在 __main__ 给出解释器提示
    requests = None  # type: ignore
    setup_logging = None  # type: ignore
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")
DEFAULT_TSP_HOME = os.environ.get("TSP_HOME", "/Users/admin/projects/tsp")
DEFAULT_AXDATA_ROOT = os.environ.get("AXDATA_ROOT", "/Users/admin/projects/axdata")

# 仍被 hermes_scripts/*.sh、holdings_manager.py、daily_board_review_v4.py 调用的现役脚本。
LEGACY_SCRIPTS = (
    "preclose_decision.py",
    "rebuild_holdings.py",
    "holdings_manager.py",
    "daily_board_report.py",
)

# 净值 T+1 的跨境标的，来源 docs/data-structure.md §五。
CROSS_BORDER_CODES = frozenset({"160723", "501225", "513030", "513100", "513290"})

CHECKS: List[Tuple[str, Any]] = []


def check(name: str):
    def decorator(fn):
        CHECKS.append((name, fn))
        return fn

    return decorator


# ---------------------------------------------------------------------------
# 子进程 parquet 探针：一次调用返回全部 parquet 事实
# ---------------------------------------------------------------------------
PROBE_SCRIPT = r'''
import json
import os
import sys
import traceback

import polars as pl
import pyarrow.parquet as pq

root = sys.argv[1]
data = os.path.join(root, "data")


def part_files(day_dir):
    """单日分区内的数据文件（兼容 part.parquet 与上游流式落盘的 part-stream-*.parquet）。

    只认 `part.parquet` 会把「当天只同步一次」的交易日算成缺失, 体检就此误报。
    """
    if not os.path.isdir(day_dir):
        return []
    try:
        names = sorted(n for n in os.listdir(day_dir) if n.startswith("part") and n.endswith(".parquet"))
    except OSError:
        return []
    return [os.path.join(day_dir, n) for n in names]


def part_rows(path):
    """单文件或文件列表的总行数。"""
    if isinstance(path, (list, tuple)):
        rows = [part_rows(p) for p in path]
        return -1 if any(r < 0 for r in rows) else sum(rows)
    try:
        return int(pq.ParquetFile(path).metadata.num_rows)
    except Exception:
        return -1


def parts(rel, limit=8):
    d = os.path.join(data, rel)
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not name.startswith("date="):
            continue
        files = part_files(os.path.join(d, name))
        if files:
            out.append({"date": name[5:], "rows": part_rows(files)})
    out.sort(key=lambda x: x["date"])
    return out[-limit:]


def latest_part(rel):
    xs = parts(rel, limit=9999)
    return xs[-1] if xs else None


def symbols(rel, d):
    files = part_files(os.path.join(data, rel, "date=" + d))
    if not files:
        return []
    try:
        return sorted(
            pl.read_parquet(files, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list()
        )
    except Exception:
        return []


def fund_nav():
    p = os.path.join(data, "fund_nav", "part.parquet")
    if not os.path.isfile(p):
        return {"rows": -1, "code_count": 0, "codes": {}, "error": "missing"}
    df = pl.read_parquet(p, columns=["code", "date"])
    df = df.with_columns(pl.col("date").cast(pl.Utf8))
    g = df.group_by("code").agg(pl.col("date").max().alias("max_date")).sort("code")
    codes = {str(r["code"]): str(r["max_date"]) for r in g.iter_rows(named=True)}
    return {"rows": int(df.height), "code_count": len(codes), "codes": codes}


def rows_of(rel):
    p = os.path.join(data, rel)
    if not os.path.isfile(p):
        return {"rows": -1, "error": "missing"}
    return {"rows": part_rows(p)}


def calendar():
    p = os.path.join(data, "trading_calendar", "all.parquet")
    if not os.path.isfile(p):
        return []
    df = pl.read_parquet(p, columns=["date", "is_open"])
    opens = sorted(
        df.filter(pl.col("is_open"))
        .select(pl.col("date").cast(pl.Utf8))
        .to_series()
        .to_list()
    )
    return opens[-400:]


def schema_contract():
    """H1~H4 的事实：全部复用 schema_audit / data_health，不另写扫描逻辑。"""
    sys.path.insert(0, os.path.join(root, "backend"))
    from pathlib import Path

    from app.services import data_health
    from app.services.schema_audit import audit_tables
    from app.services.schema_registry import TABLES

    data_dir = Path(data)

    def has_parquet(rel):
        base = os.path.join(data, rel)
        for _dirpath, _dirnames, filenames in os.walk(base):
            if any(f.endswith(".parquet") for f in filenames):
                return True
        return False

    # H1: registry 登记的表必须在磁盘上有 parquet；反向只汇报不判错
    #     （registry 有意只登记核心表，depth5/paper 等不在其中）。
    # 备份/缓存/隐藏目录不是「表」，不参与反查。
    ignored = {
        "cache", "backup-staging", "user_data", "data_sources",
        "pipeline_state", "job_store", "logs", "archive",
        "ext_data",  # 容器目录，6 张 ext 表各自在内层
    }
    # live 表盘中才存在、盘后可能为空，不参与「契约表必须在盘上有 parquet」判定。
    registry = sorted(t for t, schema in TABLES.items() if schema.layer != "live")
    registry_missing = [t for t in registry if not has_parquet(t)]
    disk_tables = [
        n for n in sorted(os.listdir(data))
        if not n.startswith(".") and n not in ignored and has_parquet(n)
    ]
    # live 表由 canonical 派生、盘中才落盘，不参与「已登记 canonical 契约」比对。
    unregistered = [
        t for t in disk_tables
        if t not in set(registry) and not t.endswith("_live")
    ]

    # H2: 最近 5 个分区是否含契约必需列（顺序漂移只算告警）。
    audit = audit_tables(data_dir, registry, last=5, scan_all=False)
    h2_missing, h2_order = {}, {}
    for table, item in audit["tables"].items():
        recent = item.get("recent") or {}
        missing, order = set(), False
        for variant in recent.get("drift") or []:
            missing.update(variant.get("missing") or [])
            if not variant.get("order_ok", True):
                order = True
        if missing:
            h2_missing[table] = sorted(missing)
        if order:
            h2_order[table] = True

    # H3: 最新分区不得比上一分区少列（列被裁掉是写路径回归的典型症状）。
    h3_lost = {}
    for table in registry:
        base = os.path.join(data, table)
        if not os.path.isdir(base):
            continue
        days = sorted(
            d for d in os.listdir(base)
            if d.startswith("date=")
            and os.path.isfile(os.path.join(base, d, "part.parquet"))
        )
        if len(days) < 2:
            continue

        def cols(day):
            path = os.path.join(base, day, "part.parquet")
            return [f.name for f in pq.ParquetFile(path).schema_arrow]

        prev, last = days[-2], days[-1]
        lost = sorted(set(cols(prev)) - set(cols(last)))
        if lost:
            h3_lost[table] = {"prev": prev[5:], "last": last[5:], "lost": lost}

    # H4: 跨表 symbol 覆盖差集（日K vs enriched / ext，日K vs 维表）。
    snap = data_health.health_snapshot(data_dir)
    interesting = {"symbol_boundary", "ext_symbol_boundary", "outside_dimension",
                   "ext_coverage", "no_common_date"}
    families = {}
    for name, item in (snap.get("families") or {}).items():
        issues = []
        for issue in (item.get("consistency") or {}).get("issues") or []:
            if issue.get("kind") not in interesting:
                continue
            issues.append({
                k: issue[k]
                for k in ("kind", "table", "date", "left", "right",
                          "left_only", "right_only", "count", "ratio")
                if k in issue
            })
        families[name] = {"status": item.get("status"), "issues": issues}

    return {
        "ok": True,
        "h1": {
            "registry": len(registry),
            "registry_missing": registry_missing,
            "unregistered_count": len(unregistered),
            "unregistered": unregistered[:20],
        },
        "h2": {"missing": h2_missing, "order_drift": sorted(h2_order)},
        "h3": h3_lost,
        "h4": {"status": snap.get("status"), "coverage_ratio": snap.get("coverage_ratio"),
               "families": families},
    }


def axdata_core(root):
    """AxData core 表事实（v3，2026-11-14）。

    只读：不触发采集、不写盘。覆盖两类表形态：
    - `date=` 分区表（daily / minute / adj_factor）：报最新 6 个分区与行数；
      注意 minute 是 `trade_date=YYYYMMDD`，要按「有 part 文件」过滤空壳目录。
    - 单文件表（龙虎榜/涨停/情绪/风向标等）：报总行数 + 日期列 distinct 值与最近日期。

    `stock_basic_exchange` 在 AxData 里是「列了表但没 ingest」，单独返回
    missing=True，由检查项决定算失败还是只汇报。
    """
    if not root:
        return {"ok": False, "tables": {}, "error": "axdata root not provided"}
    core = os.path.join(root, "data", "core")
    if not os.path.isdir(core):
        return {"ok": False, "tables": {}, "error": "no data/core under %s" % root}

    def _files(d):
        if not os.path.isdir(d):
            return []
        return sorted(
            os.path.join(d, n) for n in os.listdir(d)
            if n.endswith(".parquet")
        )

    def _partitioned(rel, limit=6):
        base = os.path.join(core, rel)
        if not os.path.isdir(base):
            return {"error": "missing %s" % rel}
        parts = []
        for name in sorted(os.listdir(base)):
            if not (name.startswith("date=") or name.startswith("trade_date=")):
                continue
            files = _files(os.path.join(base, name))
            if not files:
                continue
            parts.append({
                "key": name.split("=", 1)[1],
                "rows": part_rows(files),
            })
        return {"kind": "partitioned", "partition_count": len(parts),
                "recent": parts[-limit:]}

    def _single(rel, date_col, files=None):
        paths = list(files) if files else [os.path.join(core, rel)]
        paths = [p for p in paths if os.path.isfile(p)]
        if not paths:
            return {"error": "missing %s" % rel}
        out = {"kind": "single", "rows": part_rows(paths)}
        if date_col:
            try:
                df = pl.read_parquet(paths, columns=[date_col])
                vals = (
                    df.select(pl.col(date_col).cast(pl.Utf8))
                    .to_series().drop_nulls().unique().sort()
                )
                out["date_column"] = date_col
                out["distinct_dates"] = len(vals)
                out["latest"] = vals.to_list()[-1] if len(vals) else None
                out["dates"] = vals.to_list()[-10:]
            except Exception as exc:
                out["date_error"] = "%s: %s" % (type(exc).__name__, exc)
        return out

    def _table(rel, date_col):
        """`data/core/<rel>` 可能是单文件、也可能是 `part.parquet` 或散装文件目录。"""
        out = _single(rel, date_col)
        if not out.get("error"):
            return out
        base = os.path.join(core, rel)
        if not os.path.isdir(base):
            return out
        files = _files(base)
        if not files and os.path.isdir(os.path.join(base, "parquet")):
            files = _files(os.path.join(base, "parquet"))
        if not files:
            return out
        return _single(rel, date_col, files)

    def _daily():
        """daily 按年份目录存放：`table=daily/parquet/<year>/part.parquet`。"""
        base = os.path.join(core, "table=daily", "parquet")
        years = sorted(
            n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n))
        ) if os.path.isdir(base) else []
        if not years:
            return {"error": "missing table=daily/parquet"}
        files = _files(os.path.join(base, years[-1]))
        if not files:
            return {"error": "missing part under year %s" % years[-1]}
        out = _single("table=daily/%s" % years[-1], "trade_date", files)
        out["kind"] = "year-partitioned"
        out["year"] = years[-1]
        out["years"] = len(years)
        try:
            df = pl.read_parquet(files, columns=["ts_code", "trade_date", "amount"])
            last = str(df["trade_date"].cast(pl.Utf8).max())
            today = df.filter(pl.col("trade_date").cast(pl.Utf8) == last)
            # 停牌/退市码会带一行「只有估值、价格为 null」的记录（fuyao 源），
            # amount 为 null 不是量级问题，先剔掉再取 top5，null 行数单独回报。
            priced = today.filter(pl.col("amount").is_not_null())
            out["amount_top5"] = (
                priced.sort("amount", descending=True)
                .head(5)
                .select(["ts_code", "amount"])
                .to_dicts()
            )
            out["amount_null"] = int(today.height - priced.height)
            out["latest"] = last
        except Exception as exc:
            out["amount_error"] = "%s: %s" % (type(exc).__name__, exc)
        return out

    tables = {
        "daily": _daily(),
        "minute": _partitioned("table=minute/parquet"),
        "adj_factor": _table("table=adj_factor/parquet", "trade_date"),
        "dragon_tiger_stock": _table("dragon_tiger_stock.parquet", "trade_date"),
        "dragon_tiger_seat": _table("dragon_tiger_seat.parquet", "trade_date"),
        "limit_board": _table("limit_board.parquet", "trade_date"),
        "market_mood": _table("market_mood.parquet", "date"),
        "short_term_benchmark": _table("short_term_benchmark.parquet", "trade_date"),
        "fund_nav": _table("fund_nav.parquet", "date"),
        "moneyflow": _table("moneyflow.parquet", "trade_date"),
    }

    sbe = os.path.join(core, "table=stock_basic_exchange")
    tables["stock_basic_exchange"] = {"missing": not os.path.isdir(sbe)}

    def _parity():
        """最新交易日的「分钟收盘 vs 日K收盘」对拍。

        为什么拿最新一天：前复权价只有在该日之后还有除权事件时才偏离原始价，
        最近一天 P_after 恒为 1，所以两者必须相等。803 那类混口径脏数据
        （分钟被错乘/错除因子）在这一列上会直接露头。
        """
        mbase = os.path.join(core, "table=minute", "parquet")
        if not os.path.isdir(mbase):
            return {"error": "missing table=minute/parquet"}
        days = sorted(
            n for n in os.listdir(mbase)
            if n.startswith("trade_date=") and _files(os.path.join(mbase, n))
        )
        if not days:
            return {"error": "minute 没有非空分区"}
        day = days[-1].split("=", 1)[1]
        mfiles = _files(os.path.join(mbase, days[-1]))
        try:
            minute = pl.read_parquet(mfiles, columns=["ts_code", "minute_time", "close"])
            minute = (
                minute.sort("minute_time")
                .group_by("ts_code")
                .agg(pl.col("close").last().alias("m_close"))
            )
        except Exception as exc:
            return {"error": "read minute: %s: %s" % (type(exc).__name__, exc)}

        base = os.path.join(core, "table=daily", "parquet")
        years = sorted(
            n for n in os.listdir(base) if os.path.isdir(os.path.join(base, n))
        ) if os.path.isdir(base) else []
        if not years:
            return {"error": "missing table=daily/parquet"}
        try:
            daily = pl.read_parquet(
                _files(os.path.join(base, years[-1])),
                columns=["ts_code", "trade_date", "close"],
            )
            daily = daily.filter(pl.col("trade_date").cast(pl.Utf8) == day)
        except Exception as exc:
            return {"error": "read daily: %s: %s" % (type(exc).__name__, exc)}
        if daily.is_empty():
            return {"date": day, "compared": 0, "bad": 0, "samples": [],
                    "error": "daily 没有 %s 的行" % day}

        joined = minute.join(
            daily.select(["ts_code", "close"]).rename({"close": "d_close"}),
            on="ts_code", how="inner",
        ).filter((pl.col("d_close") > 0) & (pl.col("m_close") > 0))
        joined = joined.with_columns(
            (pl.col("m_close") / pl.col("d_close")).alias("ratio")
        )
        bad = joined.filter((pl.col("ratio") - 1).abs() > 0.02)
        samples = (
            bad.sort("ratio").head(5).select(["ts_code", "ratio"]).to_dicts()
        )
        return {
            "date": day,
            "compared": int(joined.height),
            "bad": int(bad.height),
            "max_dev": float((joined["ratio"] - 1).abs().max() or 0.0),
            "samples": samples,
        }

    try:
        parity = _parity()
    except Exception:
        parity = {"error": traceback.format_exc(limit=3)}
    return {"ok": True, "root": root, "tables": tables, "minute_parity": parity}


def main():
    facts = {"ok": True, "partitions": {}, "errors": {}}
    for key, rel in (
        ("kline_daily", "kline_daily"),
        ("kline_etf_daily", "kline_etf_daily"),
        ("kline_etf_enriched", "kline_etf_enriched"),
        ("kline_minute", "kline_minute"),
        ("kline_etf_minute", "kline_etf_minute"),
        ("ext_limit_board", "ext_data/ext_limit_board/timeseries"),
        ("ext_market_mood", "ext_data/ext_market_mood/timeseries"),
    ):
        facts["partitions"][key] = parts(rel, limit=8)

    facts["fund_nav"] = fund_nav()
    facts["etf_instruments"] = rows_of("instruments_etf/instruments_etf.parquet")
    facts["user_trades"] = rows_of("user_trades/part.parquet")

    raw = latest_part("kline_etf_daily")
    if raw:
        d = raw["date"]
        enr = os.path.join(data, "kline_etf_enriched", "date=" + d, "part.parquet")
        facts["etf_latest"] = {
            "date": d,
            "raw_symbols": symbols("kline_etf_daily", d),
            "enriched_exists": os.path.isfile(enr),
            "enriched_symbols": symbols("kline_etf_enriched", d),
        }
    else:
        facts["etf_latest"] = {"date": None, "raw_symbols": [], "enriched_exists": False,
                               "enriched_symbols": []}

    facts["calendar_open_dates"] = calendar()
    try:
        facts["schema_contract"] = schema_contract()
    except Exception:
        facts["schema_contract"] = {"ok": False, "error": traceback.format_exc(limit=3)}
    try:
        facts["axdata_core"] = axdata_core(sys.argv[2] if len(sys.argv) > 2 else "")
    except Exception:
        facts["axdata_core"] = {"ok": False, "tables": {},
                                "error": traceback.format_exc(limit=3)}
    print(json.dumps(facts, ensure_ascii=False))


try:
    main()
except Exception:
    print(json.dumps({"ok": False, "error": traceback.format_exc(limit=3)}, ensure_ascii=False))
    sys.exit(1)
'''


class Ctx:
    """检查上下文：所有可变输入都从这里取，self-test 用 overrides 注入坏输入。"""

    def __init__(self, overrides: Optional[Dict[str, Any]] = None,
                 parquet_facts: Optional[Dict[str, Any]] = None) -> None:
        self.overrides = dict(overrides or {})
        self.parquet_facts = parquet_facts
        self.axdata_facts: Optional[Dict[str, Any]] = overrides.get("axdata_facts") \
            if overrides else None
        self.warnings: List[str] = []
        self.details: List[str] = []

    def get(self, key: str, default: Any = None) -> Any:
        return self.overrides.get(key, default)

    def warn(self, msg: str) -> None:
        self.warnings.append(str(msg))

    def note(self, msg: str) -> None:
        self.details.append(str(msg))

    @property
    def tsp_home(self) -> str:
        return str(self.get("tsp_home", DEFAULT_TSP_HOME))

    @property
    def data_dir(self) -> str:
        return str(self.get("data_dir", os.path.join(self.tsp_home, "data")))

    @property
    def scripts_dir(self) -> str:
        return str(self.get("scripts_dir", os.path.join(self.tsp_home, "scripts/trading")))

    @property
    def python_scripts_dir(self) -> str:
        return str(self.get("python_scripts_dir", os.path.join(self.scripts_dir, "scripts")))

    @property
    def log_path(self) -> str:
        return str(self.get("log_path", os.path.join(self.data_dir, "tsp-stderr.log")))

    @property
    def prefs_path(self) -> str:
        return str(self.get(
            "prefs_path",
            os.path.join(self.data_dir, "user_data", "preferences.json"),
        ))

    @property
    def facts_path(self) -> str:
        return str(self.get("facts_path", os.path.join(self.tsp_home, "docs", "agent-facts.yaml")))

    @property
    def hermes_jobs_path(self) -> str:
        return str(self.get("hermes_jobs_path", os.path.expanduser("~/.hermes/cron/jobs.json")))

    @property
    def url_8888(self) -> str:
        return str(self.get("url_8888", "http://10.10.10.3:8888")).rstrip("/")

    @property
    def url_axdata(self) -> str:
        return str(self.get("url_axdata", "http://127.0.0.1:8666")).rstrip("/")

    @property
    def axdata_root(self) -> str:
        return str(self.get("axdata_root", DEFAULT_AXDATA_ROOT))

    @property
    def rotated_log_paths(self) -> List[str]:
        """轮转后的历史日志（老日志），F2 只用来判断「是否持续在报」。"""
        paths = self.get("rotated_log_paths")
        if paths is not None:
            return [str(p) for p in paths]
        return [
            os.path.join(self.data_dir, "tsp-stderr.log.%s" % i)
            for i in range(1, 5)
        ]

    @property
    def url_eltdx(self) -> str:
        return str(self.get("url_eltdx", "http://127.0.0.1:8775/health"))

    @property
    def today(self) -> date:
        value = self.get("today", date.today())
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value)[:10])

    @property
    def now(self) -> datetime:
        value = self.get("now", datetime.now())
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime.combine(value, datetime.min.time())
        return datetime.fromisoformat(str(value))

    @property
    def now_hour(self) -> int:
        return int(self.get("now_hour", self.now.hour))


def _as_iso(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value or "").strip()
    if len(text) == 8 and text.isdigit():
        return "%s-%s-%s" % (text[:4], text[4:6], text[6:])
    return text[:10]


def _safe_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _http_timeout(ctx: Ctx) -> float:
    return float(ctx.get("http_timeout", 8))


def load_parquet_facts(ctx: Ctx) -> Dict[str, Any]:
    """唯一一次 parquet 子进程调用，结果缓存在 ctx 上。"""
    if ctx.parquet_facts is not None:
        return ctx.parquet_facts

    py = str(ctx.get(
        "parquet_python",
        os.path.join(ctx.tsp_home, "backend", ".venv", "bin", "python"),
    ))
    cmd = ctx.get("parquet_probe_cmd")
    if cmd is None:
        # v3：第 2 个参数是 AxData 仓库根，探针据此读 core 表事实
        cmd = [py, "-c", PROBE_SCRIPT, ctx.tsp_home, ctx.axdata_root]
    elif isinstance(cmd, str):
        cmd = shlex.split(cmd)
    else:
        cmd = list(cmd)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=float(ctx.get("probe_timeout", 180)),
        )
    except subprocess.TimeoutExpired:
        # str(TimeoutExpired) 会把整段 -c 脚本拼进消息，报告里会糊成一团；
        # 这里只报「超时多久、超时后该查什么」。
        facts = {"ok": False, "error": "parquet 探针超时（>%.0fs）" % float(
            ctx.get("probe_timeout", 180)
        )}
    except Exception as exc:
        facts = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    else:
        text = (proc.stdout or "").strip()
        try:
            facts = json.loads(text.splitlines()[-1]) if text else {}
        except Exception as exc:
            facts = {
                "ok": False,
                "error": "bad probe JSON: %s; stderr=%s" % (
                    exc, (proc.stderr or "")[:300],
                ),
            }
        if proc.returncode != 0 and facts.get("ok"):
            facts["ok"] = False
            facts["error"] = "probe exit=%s stderr=%s" % (
                proc.returncode, (proc.stderr or "")[:300],
            )

    ctx.parquet_facts = facts
    return facts


def _facts(ctx: Ctx) -> Dict[str, Any]:
    facts = load_parquet_facts(ctx)
    if not facts.get("ok"):
        raise AssertionError("parquet 探测失败: %s" % (facts.get("error") or "unknown"))
    return facts


def _partitions(ctx: Ctx, key: str) -> List[Dict[str, Any]]:
    return list((_facts(ctx).get("partitions") or {}).get(key) or [])


def _latest_partition(ctx: Ctx, key: str) -> str:
    parts = _partitions(ctx, key)
    if not parts:
        raise AssertionError("%s 没有 date= 分区" % key)
    return str(parts[-1].get("date"))


def _configure_axdata(ctx: Ctx) -> None:
    """v3（2026-11-14）：TSP 运行时已零 LGDB，历史库检查统一改看 AxData core 表。

    AxData 是本地常驻数据平台（与 TSP 同机），core 表落 parquet。主进程没有
    pyarrow，所以这里只拼路径、不做解析；真正的行数读取放在 parquet 探针里
    （axdata_core()），保证一次子进程拿全。
    """


def _axdata_core(ctx: Ctx) -> Dict[str, Any]:
    facts = _facts(ctx).get("axdata_core")
    if facts is None:
        facts = ctx.get("axdata_facts")
    if not facts:
        raise AssertionError("axdata_core 事实缺失（parquet 探针未返回该段）")
    if not facts.get("ok"):
        raise AssertionError("AxData core 表探测失败: %s" % (
            str(facts.get("error") or "missing")[:300]
        ))
    return facts


def _axdata_tables(ctx: Ctx) -> Dict[str, Any]:
    return dict(_axdata_core(ctx).get("tables") or {})


def _axdata_check(ctx: Ctx, key: str) -> Dict[str, Any]:
    table = _axdata_tables(ctx).get(key)
    if not table:
        raise AssertionError("AxData core 表 %s 不在探测结果里" % key)
    if table.get("error"):
        raise AssertionError("AxData %s 读取失败: %s" % (key, str(table["error"])[:200]))
    return table


# ---------------------------------------------------------------------------
# A 服务存活
# ---------------------------------------------------------------------------
@check("A1 TSP 面板")
def check_a1(ctx: Ctx) -> None:
    # v0.3.30 的 SPA catch-all 会把 /api/health 回成 index.html，只探 /health。
    url = ctx.url_8888 + "/health"
    try:
        resp = requests.get(url, timeout=_http_timeout(ctx))
    except Exception as exc:
        raise AssertionError("%s 不可达: %s" % (url, exc))
    content_type = resp.headers.get("content-type", "")
    if resp.status_code != 200:
        raise AssertionError("%s HTTP %s（content-type=%s, body=%r）" % (
            url, resp.status_code, content_type, (resp.text or "")[:80],
        ))
    try:
        body = resp.json()
    except ValueError:
        raise AssertionError("%s 返回非 JSON（content-type=%s, body=%r）" % (
            url, content_type, (resp.text or "")[:80],
        ))
    if not isinstance(body, dict) or ("status" not in body or "version" not in body):
        raise AssertionError("%s JSON 缺 status/version（content-type=%s, body=%r）" % (
            url, content_type, (resp.text or "")[:80],
        ))
    ctx.note("/health HTTP 200 status=%r version=%r" % (
        body.get("status"), body.get("version"),
    ))


@check("A2 AxData API")
def check_a2(ctx: Ctx) -> None:
    """v3（2026-11-14）：TSP 的 7 个 provider 全部指向 AxData，AxData API 是新的单点。

    旧检查探的是 LGDB 桥（`10.10.10.10:3021/health` 的 `lgdb_connected`）——
    TSP 运行时已零 LGDB，那条永远看不到真实链路。
    """
    url = ctx.url_axdata + "/health"
    try:
        resp = requests.get(url, timeout=_http_timeout(ctx))
    except Exception as exc:
        raise AssertionError("%s 不可达: %s" % (url, exc))
    if resp.status_code != 200:
        raise AssertionError("%s HTTP %s" % (url, resp.status_code))
    try:
        body = resp.json()
    except ValueError:
        raise AssertionError("%s 返回非 JSON: %s" % (url, (resp.text or "")[:120]))
    if not isinstance(body, dict):
        raise AssertionError("响应不是 JSON 对象: %s" % (str(body)[:120],))
    if body.get("status") != "ok":
        raise AssertionError("status=%r" % (body.get("status"),))
    core = body.get("core") or {}
    bad = [name for name in ("schema", "query") if not core.get(name)]
    if bad:
        raise AssertionError("AxData core 模块不可用: %s" % ", ".join(bad))
    ctx.note("status=ok service=%r version=%r" % (
        body.get("service"), body.get("version"),
    ))


@check("A3 eltdx 网关")
def check_a3(ctx: Ctx) -> None:
    try:
        resp = requests.get(ctx.url_eltdx, timeout=_http_timeout(ctx))
    except Exception as exc:
        raise AssertionError("%s 不可达: %s" % (ctx.url_eltdx, exc))
    if resp.status_code != 200:
        raise AssertionError("%s HTTP %s" % (ctx.url_eltdx, resp.status_code))
    try:
        body = resp.json()
    except ValueError:
        raise AssertionError("%s 返回非 JSON" % ctx.url_eltdx)
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise AssertionError("ok=%r" % (body.get("ok") if isinstance(body, dict) else body,))
    ctx.note("ok=true")


@check("A4 TSP 服务进程")
def check_a4(ctx: Ctx) -> None:
    label = str(ctx.get("launchd_label", "com.tickflow.tsp"))
    uid = int(ctx.get("uid", os.getuid()))
    try:
        proc = subprocess.run(
            ["launchctl", "print", "gui/%s/%s" % (uid, label)],
            capture_output=True,
            text=True,
            timeout=float(ctx.get("launchctl_timeout", 10)),
        )
    except Exception as exc:
        raise AssertionError("launchctl 调用失败: %s" % exc)
    if proc.returncode != 0:
        raise AssertionError("launchctl print gui/%s/%s 退出码 %s: %s" % (
            uid, label, proc.returncode, (proc.stderr or proc.stdout)[:200],
        ))
    out = proc.stdout or ""
    if "state = running" not in out and "pid = " not in out:
        raise AssertionError("%s 未处于 running（无 state = running / pid =）" % label)
    ctx.note("%s running" % label)


# ---------------------------------------------------------------------------
# B 调度
# ---------------------------------------------------------------------------
def _trading_scripts_path(ctx: Ctx) -> str:
    return str(ctx.get(
        "trading_scripts_path",
        os.path.join(ctx.tsp_home, "backend", "app", "jobs", "trading_scripts.py"),
    ))


def _expected_jobs(ctx: Ctx) -> int:
    path = _trading_scripts_path(ctx)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
    except Exception as exc:
        raise AssertionError("解析 %s 失败: %s" % (path, exc))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "register_trading_jobs":
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Assign):
                    continue
                for target in sub.targets:
                    if (isinstance(target, ast.Name) and target.id == "jobs"
                            and isinstance(sub.value, ast.List)):
                        return len(sub.value.elts)
    raise AssertionError("%s 未找到 register_trading_jobs 内的 jobs = [...]" % path)


@check("B1 APScheduler 注册任务数")
def check_b1(ctx: Ctx) -> None:
    expected = int(ctx.get("expect_jobs", _expected_jobs(ctx)))
    actual = None
    path = ctx.log_path
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                match = re.search(r"trading scripts jobs registered:\s*(\d+)", line)
                if match:
                    actual = int(match.group(1))
    except OSError as exc:
        raise AssertionError("读日志 %s 失败: %s" % (path, exc))
    if actual is None:
        raise AssertionError("%s 中未找到 'trading scripts jobs registered'" % path)
    if actual != expected:
        raise AssertionError("日志注册 %d 个，代码 jobs 列表 %d 个" % (actual, expected))
    ctx.note("注册 %d 个 = 代码 %d 个" % (actual, expected))


@check("B2 Hermes cron 启用数")
def check_b2(ctx: Ctx) -> None:
    path = ctx.hermes_jobs_path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        raise AssertionError("读 %s 失败: %s" % (path, exc))
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    if not isinstance(jobs, list):
        raise AssertionError("%s 结构不是 jobs 数组" % path)
    enabled = sum(1 for job in jobs if isinstance(job, dict) and bool(job.get("enabled")))
    paused = [
        str(job.get("id") or job.get("name") or "?")
        for job in jobs
        if isinstance(job, dict) and str(job.get("state") or "").lower() == "paused"
    ]
    if enabled == 0:
        raise AssertionError("启用 job 数 0（要求 >0），总数 %d" % len(jobs))
    if paused:
        raise AssertionError("%d 个 job 处于 paused: %s" % (len(paused), ", ".join(paused[:5])))
    if enabled < len(jobs):
        disabled = [
            str(job.get("id") or job.get("name") or "?")
            for job in jobs
            if isinstance(job, dict) and not job.get("enabled")
        ]
        ctx.warn("%d/%d 启用，未启用: %s" % (
            enabled, len(jobs), ", ".join(disabled[:10]),
        ))
    else:
        ctx.note("启用 %d/%d，无 paused" % (enabled, len(jobs)))


# ---------------------------------------------------------------------------
# 交易日历 / C 数据新鲜度
# ---------------------------------------------------------------------------
def _calendar_open_dates(ctx: Ctx) -> List[str]:
    dates = set()
    csv_path = str(ctx.get(
        "calendar_csv",
        os.path.join(ctx.data_dir, "trading_calendar", "trading_calendar.csv"),
    ))
    if os.path.isfile(csv_path):
        try:
            with open(csv_path, "r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    if str(row.get("is_open", "")).strip().lower() in ("true", "1", "yes"):
                        value = str(row.get("date", "")).strip()
                        if value:
                            dates.add(_as_iso(value))
        except Exception as exc:
            log.warning("读交易日历 CSV 失败: %s", exc)

    try:
        facts = _facts(ctx)
    except AssertionError:
        facts = {}
    for value in facts.get("calendar_open_dates") or []:
        dates.add(_as_iso(value))

    if not dates:
        raise AssertionError("交易日历为空（CSV 与 all.parquet 都没有可用日期）")
    return sorted(dates)


def _prev_dates(ctx: Ctx) -> Tuple[str, str, List[str]]:
    opens = _calendar_open_dates(ctx)
    today = ctx.today.isoformat()
    before = [d for d in opens if d < today]
    if not before:
        raise AssertionError("交易日历没有早于 %s 的交易日" % today)
    calc_prev = before[-1]
    calc_prev2 = before[-2] if len(before) >= 2 else calc_prev
    prev = _as_iso(ctx.get("expect_prev_td", calc_prev))
    prev2 = _as_iso(ctx.get("expect_prev_td2", calc_prev2))
    return prev, prev2, opens


@check("C1 股票日K")
def check_c1(ctx: Ctx) -> None:
    parts = _partitions(ctx, "kline_daily")
    if not parts:
        raise AssertionError("kline_daily 没有 date= 分区")
    rows = {str(p.get("date")): int(p.get("rows", -1)) for p in parts}
    latest = str(parts[-1].get("date"))
    prev, _prev2, opens = _prev_dates(ctx)
    today = ctx.today.isoformat()
    if latest == prev:
        if rows.get(latest, -1) <= 0:
            raise AssertionError("最新分区 %s 行数 %s <= 0" % (latest, rows.get(latest)))
        ctx.note("最新分区 %s = %s" % (latest, prev))
        return
    # v0.3.30 的 quote_service 盘中就会写 kline_daily/date=今天（live 快照），
    # 因此今天分区存在是正常链路；此时仍要求上一交易日分区在，避免跳空。
    if latest == today and today in set(opens):
        if prev not in rows:
            raise AssertionError("最新分区 %s，但缺少上一交易日 %s 分区" % (latest, prev))
        if rows[prev] <= 0:
            raise AssertionError("上一交易日分区 %s 行数 %s <= 0" % (prev, rows[prev]))
        if rows[latest] <= 0:
            raise AssertionError("今天分区 %s 行数 %s <= 0" % (latest, rows[latest]))
        ctx.note("最新分区 %s（盘中 live），上一交易日 %s 在" % (latest, prev))
        return
    raise AssertionError("最新分区 %s 既不是 %s，也不是今天 %s 的盘中分区" % (
        latest, prev, today,
    ))


@check("C2 ETF 日K")
def check_c2(ctx: Ctx) -> None:
    parts = _partitions(ctx, "kline_etf_daily")
    if not parts:
        raise AssertionError("kline_etf_daily 没有 date= 分区")
    rows = {str(p.get("date")): int(p.get("rows", -1)) for p in parts}
    latest = str(parts[-1].get("date"))
    prev, _prev2, opens = _prev_dates(ctx)
    today = ctx.today.isoformat()
    if latest == today:
        if today not in set(opens):
            raise AssertionError("非交易日 %s 出现当日分区" % today)
        if prev not in rows:
            raise AssertionError("最新分区 %s，但缺少上一交易日 %s 分区（跳空）" % (latest, prev))
        if rows[prev] <= 0:
            raise AssertionError("上一交易日分区 %s 行数 %s <= 0" % (prev, rows[prev]))
        if rows[latest] <= 0:
            raise AssertionError("今天分区 %s 行数 %s <= 0" % (latest, rows[latest]))
        ctx.note("最新分区 %s（今日），上一交易日 %s 在" % (latest, prev))
        return
    if latest != prev:
        raise AssertionError("最新分区 %s != 上一交易日 %s" % (latest, prev))
    if rows[latest] <= 0:
        raise AssertionError("最新分区 %s 行数 %s <= 0" % (latest, rows[latest]))
    ctx.note("最新分区 %s = %s" % (latest, prev))


def _check_ext_freshness(ctx: Ctx, key: str, label: str) -> None:
    parts = _partitions(ctx, key)
    if not parts:
        raise AssertionError("%s 没有 date= 分区" % key)
    latest = str(parts[-1].get("date"))
    rows = int(parts[-1].get("rows", -1))
    prev, _prev2, opens = _prev_dates(ctx)
    today = ctx.today.isoformat()
    if ctx.now_hour < 19:
        if latest < prev:
            raise AssertionError("%s 最新分区 %s < 最近交易日 %s" % (label, latest, prev))
        if rows <= 0:
            raise AssertionError("%s 最新分区 %s 行数 %s <= 0" % (label, latest, rows))
        ctx.note("%s 最新 %s（19:00 前要求 >= %s）" % (label, latest, prev))
        return
    target = today if today in set(opens) else prev
    if latest != target:
        raise AssertionError("%s 最新分区 %s != 19:00 后目标 %s" % (label, latest, target))
    if rows <= 0:
        raise AssertionError("%s 最新分区 %s 行数 %s <= 0" % (label, latest, rows))
    ctx.note("%s 最新 %s（19:00 后要求 = %s）" % (label, latest, target))


@check("C3 涨停明细")
def check_c3(ctx: Ctx) -> None:
    _check_ext_freshness(ctx, "ext_limit_board", "涨停明细")


@check("C4 市场情绪汇总")
def check_c4(ctx: Ctx) -> None:
    _check_ext_freshness(ctx, "ext_market_mood", "市场情绪汇总")


@check("C5 分钟K")
def check_c5(ctx: Ctx) -> None:
    prev, _prev2, _opens = _prev_dates(ctx)
    for label, key in (("股票", "kline_minute"), ("ETF", "kline_etf_minute")):
        parts = _partitions(ctx, key)
        if not parts:
            raise AssertionError("%s分钟K 没有 date= 分区" % label)
        latest = str(parts[-1].get("date"))
        rows = int(parts[-1].get("rows", -1))
        if latest < prev:
            raise AssertionError("%s分钟K 最新分区 %s < %s" % (label, latest, prev))
        if rows <= 0:
            raise AssertionError("%s分钟K 最新分区 %s 行数 %s <= 0" % (label, latest, rows))
        ctx.note("%s分钟K 最新 %s" % (label, latest))


def _s8_codes(ctx: Ctx) -> Optional[List[str]]:
    path = str(ctx.get(
        "nav_script_path",
        os.path.join(ctx.python_scripts_dir, "collect_nav_morning.py"),
    ))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), path)
    except OSError:
        return None
    except Exception:
        return None
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "S8_CODES" for t in node.targets):
            continue
        if not isinstance(node.value, ast.List):
            return None
        codes = []
        for elt in node.value.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                codes.append(elt.value)
        return codes
    return None


@check("C6 基金净值")
def check_c6(ctx: Ctx) -> None:
    facts = _facts(ctx)
    nav = facts.get("fund_nav") or {}
    codes = dict(nav.get("codes") or {})
    count = int(nav.get("code_count") or len(codes))
    if count != 15 or len(codes) != 15:
        raise AssertionError("基金净值 code 数 %d（codes=%d），要求 15" % (count, len(codes)))

    s8 = _s8_codes(ctx)
    if s8 is None:
        ctx.warn("S8_CODES 解析失败，跳过净值 code 集合比对")
    elif set(codes) != set(s8):
        raise AssertionError("净值 code 与 S8_CODES 不一致: 多 %s，少 %s" % (
            sorted(set(codes) - set(s8))[:5],
            sorted(set(s8) - set(codes))[:5],
        ))

    prev, prev2, _opens = _prev_dates(ctx)
    failed = []
    domestic_lagging = []
    cross_border_lagging = []
    for code in sorted(codes):
        latest = _as_iso(codes[code])
        if latest < prev2:
            failed.append("%s=%s" % (code, latest))
        elif latest < prev:
            if code in CROSS_BORDER_CODES:
                cross_border_lagging.append("%s=%s" % (code, latest))
            else:
                domestic_lagging.append("%s=%s" % (code, latest))
    if failed:
        raise AssertionError("%d 个 code 最新净值 < %s: %s" % (
            len(failed), prev2, ", ".join(failed[:8]),
        ))
    if domestic_lagging:
        raise AssertionError("%d 个境内 code 最新净值 < %s: %s" % (
            len(domestic_lagging), prev, ", ".join(domestic_lagging[:8]),
        ))
    if cross_border_lagging:
        ctx.warn("%d 个跨境 code 净值停在 prev=%s 之前（跨境 T+1 常态）: %s" % (
            len(cross_border_lagging), prev, ", ".join(cross_border_lagging[:8]),
        ))
    ctx.note("15 个 code，最新 >= %s" % prev)


@check("C7 管道就绪状态")
def check_c7(ctx: Ctx) -> None:
    """C1~C6 只报「分区停在哪天」，看不出是源端晚到、管道没跑、还是自己熔断。

    v3（2026-11-14）：直接读 `data/pipeline_state/<交易日>.json`——它是管道自己
    留下的运行记录（attempts / missing / retry_escalated_at）。11-13 那天就是
    这里写着 `已熔断`，而 C1 只说「最新分区 11-12 ≠ 11-13」。
    """
    prev, _prev2, _opens = _prev_dates(ctx)
    base = str(ctx.get(
        "pipeline_state_dir",
        os.path.join(ctx.data_dir, "pipeline_state"),
    ))
    path = os.path.join(base, "%s.json" % prev)
    if not os.path.isfile(path):
        raise AssertionError("%s 没有管道运行记录（%s）" % (prev, path))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError) as exc:
        raise AssertionError("读 %s 失败: %s" % (path, exc))
    if not isinstance(state, dict):
        raise AssertionError("%s 不是 JSON 对象" % path)

    missing = [str(x) for x in (state.get("missing") or [])]
    attempts = state.get("attempts") or []
    last = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
    if state.get("core_ready") is True and state.get("ext_ready") is True:
        ctx.note("%s 就绪（%d 轮，最后一轮 %s）" % (
            prev, len(attempts), last.get("at"),
        ))
        return
    escalated = str(state.get("retry_escalated_at") or "")
    if escalated:
        raise AssertionError("%s 管道已熔断（%s 触发），缺口: %s" % (
            prev, escalated, "; ".join(missing) or "未记录",
        ))
    raise AssertionError("%s 管道未就绪（%d 轮，最后一轮 %s%s），缺口: %s" % (
        prev, len(attempts), last.get("at"),
        "，trigger=%s" % last.get("trigger") if last.get("trigger") else "",
        "; ".join(missing) or "未记录",
    ))


# ---------------------------------------------------------------------------
# D 数据质量
# ---------------------------------------------------------------------------
@check("D1 ETF 日K 污染守卫")
def check_d1(ctx: Ctx) -> None:
    parts = _partitions(ctx, "kline_etf_daily")[-5:]
    if not parts:
        raise AssertionError("kline_etf_daily 没有 date= 分区")
    if len(parts) < 5:
        ctx.warn("仅有 %d 个分区" % len(parts))
    limit = int(ctx.get("pollution_limit", 5000))
    missing = [p for p in parts if int(p.get("rows", -1)) < 0]
    if missing:
        raise AssertionError("分区读不出行数: %s" % ", ".join(str(p.get("date")) for p in missing))
    bad = ["%s=%s" % (p.get("date"), p.get("rows")) for p in parts
           if int(p.get("rows", 0)) > limit]
    if bad:
        raise AssertionError("最近 5 个分区行数 > %d: %s" % (limit, ", ".join(bad)))
    ctx.note("最近 5 分区: %s" % ", ".join("%s=%s" % (p.get("date"), p.get("rows"))
                                          for p in parts))


@check("D2 ETF 日K raw/enriched 一致")
def check_d2(ctx: Ctx) -> None:
    raw_dir = str(ctx.get("kline_etf_daily_dir", os.path.join(ctx.data_dir, "kline_etf_daily")))
    enr_dir = str(ctx.get(
        "kline_etf_enriched_dir",
        os.path.join(ctx.data_dir, "kline_etf_enriched"),
    ))
    if not os.path.isdir(raw_dir):
        raise AssertionError("raw 目录不存在: %s" % raw_dir)
    if not os.path.isdir(enr_dir):
        raise AssertionError("enriched 目录不存在: %s" % enr_dir)

    facts = _facts(ctx)
    etf = facts.get("etf_latest") or {}
    latest = etf.get("date")
    if not latest:
        raise AssertionError("未找到 ETF 日K 最新分区")
    if not etf.get("enriched_exists"):
        raise AssertionError("enriched 缺少最新分区 date=%s" % latest)
    raw = set(etf.get("raw_symbols") or [])
    enriched = set(etf.get("enriched_symbols") or [])
    if not raw:
        raise AssertionError("raw 最新分区 %s 无 symbol" % latest)
    diff = raw ^ enriched
    if diff:
        raise AssertionError("symbol 差集 %d（raw 独有 %d，enriched 独有 %d）" % (
            len(diff), len(raw - enriched), len(enriched - raw),
        ))
    ctx.note("%s raw/enriched 各 %d 个 symbol，完全一致" % (latest, len(raw)))


@check("D3 AxData 日K amount")
def check_d3(ctx: Ctx) -> None:
    """v3：旧版读 LGDB `每日板块` 的 amount；LGDB 已退出 TSP 运行时。

    改为在 AxData `daily` 最新分区上验 amount 口径（单位=元，非千元）：
    取 amount 最大的 5 行，必须全部为正且量级合理（> 1e6 元）。
    """
    daily = _axdata_check(ctx, "daily")
    if daily.get("rows", -1) <= 0:
        raise AssertionError("AxData daily 最新年份分区 rows=%s" % daily.get("rows"))
    top = daily.get("amount_top5")
    if not top:
        raise AssertionError("AxData daily 最新分区没有 amount top5 事实")
    bad = [
        "%s=%s" % (item.get("ts_code") or "?", item.get("amount"))
        for item in top
        if _safe_float(item.get("amount")) <= 1e6
    ]
    if bad:
        raise AssertionError("amount top5 存在非正/量级异常: %s" % ", ".join(bad))
    nulls = int(daily.get("amount_null") or 0)
    ctx.note("最新 %s，amount top5 均 > 1e6 元（单位=元）%s" % (
        daily.get("latest"),
        "，另有 %d 行无价格（停牌/估值行）已剔除" % nulls if nulls else "",
    ))


# ---------------------------------------------------------------------------
# E AxData core 表（v3：原 LGDB 历史库检查）
# ---------------------------------------------------------------------------
AXDATA_REQUIRED_TABLES = (
    "daily", "minute", "adj_factor", "fund_nav",
    "dragon_tiger_stock", "limit_board", "market_mood", "short_term_benchmark",
)


@check("E1 AxData core 表可读")
def check_e1(ctx: Ctx) -> None:
    """旧版验 LGDB 可达；v3 验 AxData core 表「有数据、读得动」。"""
    empty = []
    counts = []
    for name in ctx.get("axdata_required_tables", AXDATA_REQUIRED_TABLES):
        try:
            table = _axdata_check(ctx, name)
        except AssertionError as exc:
            empty.append(str(exc))
            continue
        # minute 是逐日分区表，探针只报 partition_count 不数行（一天 126 万行
        # ×451 分区太贵）；所以「非空」判据对它是「有非空分区」。
        if table.get("kind") == "partitioned":
            parts = int(table.get("partition_count") or 0)
            rows = parts
            counts.append("%s=%d 个非空分区" % (name, parts))
            if parts <= 0:
                empty.append("%s: 无非空分区" % name)
            continue
        rows = int(table.get("rows", -1))
        counts.append("%s=%d" % (name, rows))
        if rows <= 0:
            empty.append("%s: rows=%d" % (name, rows))
    if empty:
        raise AssertionError("AxData core 表为空/不可读: %s" % "; ".join(empty))

    trades_path = str(ctx.get(
        "user_trades_path",
        os.path.join(ctx.data_dir, "user_trades", "part.parquet"),
    ))
    rows = ctx.get("user_trades_rows")
    if rows is None:
        try:
            rows = int((_facts(ctx).get("user_trades") or {}).get("rows", -1))
        except AssertionError:
            rows = -1
    if not os.path.isfile(trades_path) or int(rows) <= 0:
        ctx.warn("资金流水降级检查：本地 %s 不存在或为空（rows=%s）" % (trades_path, rows))
    else:
        ctx.note("资金流水本地 user_trades rows=%s" % rows)
    ctx.note(", ".join(counts))


@check("E2 AxData 核心表新鲜")
def check_e2(ctx: Ctx) -> None:
    """日K / 分钟 / 复权因子 的最新日期必须追上上一交易日。

    index 不在这里：指数按用户 2026-11-14 的决定「保留官方功能」，
    继续走 TickFlow 回退，是唯一登记在案的永久例外。
    """
    prev, _prev2, _opens = _prev_dates(ctx)
    items = []

    daily = _axdata_check(ctx, "daily")
    items.append(("daily", daily.get("latest"), prev))

    minute = _axdata_check(ctx, "minute")
    recent = minute.get("recent") or []
    items.append(("minute", recent[-1].get("key") if recent else None, prev))

    adj = _axdata_check(ctx, "adj_factor")
    if int(adj.get("rows", -1)) <= 0:
        raise AssertionError("adj_factor rows=%s" % adj.get("rows"))

    nav = _axdata_check(ctx, "fund_nav")
    items.append(("fund_nav", nav.get("latest"), _prev2))

    bad = []
    good = []
    for label, latest, need in items:
        value = _as_iso(latest)
        if not value:
            bad.append("%s: 无数据" % label)
        elif value < need:
            bad.append("%s: %s < %s" % (label, value, need))
        else:
            good.append("%s=%s" % (label, value))
    if bad:
        raise AssertionError("; ".join(bad))
    ctx.note(", ".join(good) + ", adj_factor=%d 行" % int(adj.get("rows", -1)))


@check("E3 AxData 专题表沉淀")
def check_e3(ctx: Ctx) -> None:
    """盯住 N7「专题表逐日沉淀」是否真在发生（旧检查完全没有这一项）。

    这些表的上游接口忽略 trade_date（传哪天都返回最新一天），
    所以历史只能靠每天采集攒；一旦某天没跑，就永久缺一天。
    """
    prev, prev2, _opens = _prev_dates(ctx)
    min_days = int(ctx.get("topic_min_days", 3))
    bad = []
    lags = []
    good = []
    for name, label in (
        ("dragon_tiger_stock", "龙虎榜"),
        ("limit_board", "涨停板"),
        ("market_mood", "市场情绪"),
        ("short_term_benchmark", "短线风向标"),
    ):
        table = _axdata_check(ctx, name)
        latest = _as_iso(table.get("latest"))
        days = int(table.get("distinct_dates") or 0)
        if not latest:
            bad.append("%s: 无数据" % label)
        elif latest < prev2:
            bad.append("%s: %s < %s" % (label, latest, prev2))
        else:
            good.append("%s=%s(%d 天)" % (label, latest, days))
            if days < min_days:
                lags.append("%s 仅 %d 天历史（目标 >= %d）" % (label, days, min_days))
    if bad:
        raise AssertionError("; ".join(bad))
    if lags:
        ctx.warn("；".join(lags))
    ctx.note(", ".join(good))


# ---------------------------------------------------------------------------
# F 脚本与日志
# ---------------------------------------------------------------------------
@check("F1 现役脚本语法")
def check_f1(ctx: Ctx) -> None:
    targets = ctx.get("script_targets")
    if targets is None:
        path = _trading_scripts_path(ctx)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                source = fh.read()
        except OSError as exc:
            raise AssertionError("读 %s 失败: %s" % (path, exc))
        targets = sorted(set(
            re.findall(r'_venv_py\("([^"]+)"\)', source)
            + re.findall(r'_bash\("([^"]+)"\)', source)
        ))
    scheduled = list(targets)
    if not scheduled:
        raise AssertionError("未提取到任何 _venv_py/_bash 目标")
    legacy = [name for name in LEGACY_SCRIPTS if name not in set(scheduled)]
    targets = list(dict.fromkeys(scheduled + legacy))

    problems = []
    for target in targets:
        path = os.path.join(ctx.scripts_dir, target)
        if not os.path.isfile(path):
            path = os.path.join(ctx.scripts_dir, "scripts", target)
        if not os.path.isfile(path):
            problems.append("%s: 不存在" % target)
            continue
        try:
            if target.endswith(".py"):
                with open(path, "r", encoding="utf-8") as fh:
                    compile(fh.read(), path, "exec")
            elif target.endswith(".sh"):
                proc = subprocess.run(
                    ["bash", "-n", path], capture_output=True, text=True, timeout=10,
                )
                if proc.returncode != 0:
                    problems.append("%s: bash -n: %s" % (
                        target, (proc.stderr or proc.stdout).strip()[:160],
                    ))
            else:
                problems.append("%s: 未知脚本类型" % target)
        except Exception as exc:
            problems.append("%s: %s: %s" % (target, type(exc).__name__, exc))
    if problems:
        raise AssertionError("; ".join(problems))
    ctx.note("调度目标 %d 个 + 遗留 %d 个，语法通过" % (len(scheduled), len(legacy)))


@check("F2 TSP 日志错误")
def check_f2(ctx: Ctx) -> None:
    path = ctx.log_path
    threshold = int(ctx.get("error_threshold", 5))
    cutoff = ctx.now - timedelta(hours=24)
    count = 0
    samples = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                match = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3})", line)
                if not match:
                    continue
                try:
                    stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S,%f")
                except ValueError:
                    continue
                if stamp < cutoff:
                    continue
                if ("[ERROR]" in line or "[CRITICAL]" in line
                        or re.search(r"\b(ERROR|CRITICAL)\b", line)):
                    count += 1
                    if len(samples) < 3:
                        samples.append(line.strip()[:160])
    except OSError as exc:
        raise AssertionError("读日志 %s 失败: %s" % (path, exc))
    # v3：tsp-stderr.log 是累积文件，旧版只看当前文件会让「历史里一次故障」
    # 永久留在 24h 窗口里。这里对轮转后的老日志做「是否持续在报」的补充判断：
    # 只有老日志也有报错、且当前仍超阈值时，才把「持续」写进结论里（不改变失败/通过）。
    persisted = 0
    for old in ctx.rotated_log_paths:
        if not os.path.isfile(old):
            continue
        try:
            with open(old, "r", encoding="utf-8", errors="replace") as fh:
                cut = ctx.now - timedelta(hours=24)
                for line in fh:
                    m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3})", line)
                    if not m:
                        continue
                    try:
                        if datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S,%f") < cut:
                            continue
                    except ValueError:
                        continue
                    if "[ERROR]" in line or "[CRITICAL]" in line:
                        persisted += 1
        except OSError:
            continue
    if count > threshold:
        extra = "；轮转老日志同期还有 %d 条" % persisted if persisted else ""
        raise AssertionError("最近 24h %d 条 ERROR/CRITICAL > 阈值 %d%s: %s" % (
            count, threshold, extra, " | ".join(samples),
        ))
    if count:
        ctx.warn("最近 24h %d 条 ERROR/CRITICAL（阈值 %d）: %s" % (
            count, threshold, " | ".join(samples),
        ))
    else:
        ctx.note("最近 24h 0 条 ERROR/CRITICAL")


@check("F3 日志与磁盘")
def check_f3(ctx: Ctx) -> None:
    path = ctx.log_path
    size_mb = 0.0
    try:
        size_mb = os.path.getsize(path) / (1024.0 ** 2)
    except OSError:
        ctx.warn("日志 %s 不存在" % path)
    if size_mb > 200:
        ctx.warn("tsp-stderr.log %.1fMB > 200MB" % size_mb)

    audit_dir = str(ctx.get("audit_dir", LOG_DIR))
    audit_mb = 0.0
    if os.path.isdir(audit_dir):
        for root, _dirs, files in os.walk(audit_dir):
            for name in files:
                try:
                    audit_mb += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
        audit_mb /= 1024.0 ** 2
    if audit_mb > 500:
        ctx.warn("日志目录 %s %.1fMB > 500MB" % (audit_dir, audit_mb))

    disk_min = float(ctx.get("disk_min_gb", 20))
    disk_path = str(ctx.get("disk_path", "/"))
    usage = shutil.disk_usage(disk_path)
    free_gb = usage.free / (1024.0 ** 3)
    if free_gb < disk_min:
        raise AssertionError("根分区剩余 %.2fGB < %.2fGB" % (free_gb, disk_min))
    ctx.note("日志 %.1fMB，日志目录 %.1fMB，磁盘剩余 %.1fGB" % (
        size_mb, audit_mb, free_gb,
    ))


@check("F4 持仓读取")
def check_f4(ctx: Ctx) -> None:
    func = str(ctx.get("holdings_func", "get_holdings_status"))
    code = (
        "import sys; sys.path.insert(0, %r); "
        "from trading_common import %s; hs = %s(); "
        "print(type(hs).__name__, len(hs.get('items', [])))"
    ) % (ctx.python_scripts_dir, func, func)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=float(ctx.get("holdings_timeout", 30)),
        )
    except Exception as exc:
        raise AssertionError("调用 %s 失败: %s" % (func, exc))
    if proc.returncode != 0:
        raise AssertionError("%s 返回码 %s: %s" % (
            func, proc.returncode, (proc.stderr or "")[:300],
        ))
    if not (proc.stdout or "").strip():
        raise AssertionError("%s 无输出" % func)
    ctx.note(proc.stdout.strip())


def _memory_usage_pct(ctx: Ctx) -> float:
    override = ctx.get("mem_used_pct")
    if override is not None:
        return float(override)

    total_override = ctx.get("mem_total_bytes")
    free_override = ctx.get("mem_free_bytes")
    if total_override is not None and free_override is not None:
        total = float(total_override)
        return (total - float(free_override)) / total * 100.0

    if platform.system() == "Darwin":
        total = int(subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip())
        page_size = int(subprocess.run(
            ["sysctl", "-n", "vm.pagesize"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip())
        vm_out = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=5,
        ).stdout
        pages = {}
        for line in vm_out.splitlines():
            match = re.match(
                r"Pages (wired down|active|occupied by compressor):\s+(\d+)", line,
            )
            if match:
                pages[match.group(1)] = int(match.group(2))
        required = ("wired down", "active", "occupied by compressor")
        missing = [name for name in required if name not in pages]
        if missing:
            raise AssertionError("vm_stat 缺少计数: %s" % ", ".join(missing))
        used_pages = sum(pages[name] for name in required)
        return used_pages * page_size / total * 100.0

    mem = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split()
            if parts and parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                mem[parts[0].rstrip(":")] = int(parts[1])
    total = mem["MemTotal"]
    available = mem["MemAvailable"]
    return (total - available) / total * 100.0


@check("F5 内存")
def check_f5(ctx: Ctx) -> None:
    pct = _memory_usage_pct(ctx)
    if pct > 90:
        raise AssertionError("内存使用率 %.1f%%，超过 90%%" % pct)
    ctx.note("内存使用率 %.1f%%" % pct)


# ---------------------------------------------------------------------------
# G 配置漂移
# ---------------------------------------------------------------------------
@check("G1 数据源路由")
def check_g1(ctx: Ctx) -> None:
    try:
        with open(ctx.prefs_path, "r", encoding="utf-8") as fh:
            prefs = json.load(fh)
    except Exception as exc:
        raise AssertionError("读 %s 失败: %s" % (ctx.prefs_path, exc))
    try:
        with open(ctx.facts_path, "r", encoding="utf-8") as fh:
            facts_text = fh.read()
    except Exception as exc:
        raise AssertionError("读 %s 失败: %s" % (ctx.facts_path, exc))

    # 优先读机器可比对的 probe_values 行（`k=v;k=v`），它是路由的唯一可比口径；
    # note 是自然语言说明，2026-11-10 起不再要求 note 里出现 k=v（旧的 G1 因此曾
    # 只解析到 0/6 项而误判）。
    match = re.search(
        r"data_source\.routing\.probe_values:.*?value:\s*\"([^\"]*)\"", facts_text, re.S,
    )
    if match:
        raw = match.group(1)
        expected = dict(
            item.split("=", 1) for item in raw.split(";") if "=" in item
        )
    else:
        note_match = re.search(r'data_source\.routing:.*?note:\s*"([^"]*)"', facts_text, re.S)
        if not note_match:
            raise AssertionError("agent-facts.yaml 未找到 data_source.routing 路由声明")
        note = note_match.group(1)
        expected = {}
        for key in ("daily", "adj_factor", "realtime", "financial", "minute", "full_minute"):
            found = re.search(r"\b" + re.escape(key) + r"=([A-Za-z0-9_]+)", note)
            if found:
                expected[key] = found.group(1)
    if not expected:
        raise AssertionError("routing 声明解析到 0 项")

    mapping = {key: key + "_data_provider" for key in expected}
    diffs = []
    for key, pref_key in mapping.items():
        actual = prefs.get(pref_key)
        if actual != expected[key]:
            diffs.append("%s: preferences=%r facts=%r" % (key, actual, expected[key]))
    if diffs:
        raise AssertionError("; ".join(diffs))
    ctx.note("%d 项路由一致: %s" % (len(mapping), ", ".join(
        "%s=%s" % (key, expected[key]) for key in mapping
    )))


# ---------------------------------------------------------------------------
# I AxData 数据质量（v3 新增）
# ---------------------------------------------------------------------------
@check("I1 AxData 分钟口径对拍")
def check_i1(ctx: Ctx) -> None:
    """最新交易日：分钟最后一根收盘 必须等于 日K收盘（最新一天 P_after=1）。

    这是 803 symbol·日混口径脏数据的哨兵：错误乘/除因子会让比值偏离 1。
    阈值默认 2%，只判「有多少只、最大偏离多少」，不阻塞在个别残差上。
    """
    parity = _axdata_core(ctx).get("minute_parity") or {}
    if parity.get("error"):
        raise AssertionError("分钟对拍失败: %s" % str(parity["error"])[:300])
    compared = int(parity.get("compared") or 0)
    bad = int(parity.get("bad") or 0)
    if compared <= 0:
        raise AssertionError("分钟对拍 0 只可比较（date=%s）" % parity.get("date"))
    ratio = float(bad) / compared
    limit = float(ctx.get("minute_parity_bad_ratio", 0.01))
    msg = "%s 对拍 %d 只，偏离>2%% 共 %d 只（%.2f%%），最大偏离 %.1f%%" % (
        parity.get("date"), compared, bad, ratio * 100,
        float(parity.get("max_dev") or 0.0) * 100,
    )
    samples = parity.get("samples") or []
    if samples:
        msg += "；样例 " + ", ".join(
            "%s=%.3f" % (s.get("ts_code"), float(s.get("ratio") or 0)) for s in samples
        )
    if ratio > limit:
        raise AssertionError(msg)
    ctx.note(msg)


@check("G2 ETF 维表规模")
def check_g2(ctx: Ctx) -> None:
    try:
        with open(ctx.facts_path, "r", encoding="utf-8") as fh:
            facts_text = fh.read()
    except Exception as exc:
        raise AssertionError("读 %s 失败: %s" % (ctx.facts_path, exc))
    match = re.search(
        r"data_source\.etf_instruments_count:\s*\n\s*value:\s*(\d+)", facts_text,
    )
    if not match:
        raise AssertionError("agent-facts.yaml 未找到 data_source.etf_instruments_count")
    expected = int(ctx.get("etf_expected_count", match.group(1)))
    actual = int((_facts(ctx).get("etf_instruments") or {}).get("rows", -1))
    if actual < 0:
        raise AssertionError("instruments_etf.parquet 不存在或不可读")
    if actual != expected:
        ctx.warn("维表 %d 行 != agent-facts %d（维表正常增长）" % (actual, expected))
    else:
        ctx.note("维表 %d 行 = agent-facts" % actual)


# ---------------------------------------------------------------------------
# H 契约漂移四查（复用 schema_audit / data_health 的事实）
# ---------------------------------------------------------------------------
def _schema_contract(ctx: Ctx) -> Dict[str, Any]:
    contract = _facts(ctx).get("schema_contract") or {}
    if not contract.get("ok"):
        raise AssertionError("schema 探测失败: %s" % (
            str(contract.get("error") or "missing")[:300]
        ))
    return contract


@check("H1 契约表集合")
def check_h1(ctx: Ctx) -> None:
    """registry 登记的表必须在磁盘有 parquet；未登记表只汇报。"""
    h1 = _schema_contract(ctx)["h1"]
    if h1["registry_missing"]:
        raise AssertionError("registry 登记但磁盘无分区: %s" % (
            ", ".join(h1["registry_missing"])
        ))
    ctx.note("registry %d 张表齐全" % h1["registry"])
    if h1["unregistered_count"]:
        ctx.warn("%d 张磁盘表未登记 registry: %s" % (
            h1["unregistered_count"], ", ".join(h1["unregistered"]),
        ))


@check("H2 最近分区必需列")
def check_h2(ctx: Ctx) -> None:
    h2 = _schema_contract(ctx)["h2"]
    if h2["missing"]:
        raise AssertionError("最近 5 个分区缺必需列: %s" % (
            "; ".join("%s 缺 %s" % (t, ",".join(cols))
                      for t, cols in sorted(h2["missing"].items()))
        ))
    if h2["order_drift"]:
        ctx.warn("列序漂移（按名读取不影响功能）: %s" % ", ".join(h2["order_drift"]))
    else:
        ctx.note("最近 5 个分区列齐全")


@check("H3 列集合不倒退")
def check_h3(ctx: Ctx) -> None:
    h3 = _schema_contract(ctx)["h3"]
    if h3:
        raise AssertionError("最新分区比上一分区少列: %s" % (
            "; ".join("%s %s→%s 丢 %s" % (
                t, v["prev"], v["last"], ",".join(v["lost"]))
                for t, v in sorted(h3.items()))
        ))
    ctx.note("最新分区未丢列")


@check("H4 跨表 symbol 覆盖")
def check_h4(ctx: Ctx) -> None:
    h4 = _schema_contract(ctx)["h4"]
    hard, soft = [], []
    for family, item in sorted(h4["families"].items()):
        for issue in item["issues"]:
            kind = issue["kind"]
            text = "%s/%s" % (family, kind)
            if issue.get("left_only") is not None:
                text += "(左 %s / 右 %s)" % (issue["left_only"], issue["right_only"])
            if issue.get("count") is not None:
                text += "(%d 只)" % issue["count"]
            # daily 与 enriched 必须完全一致、日K不得出现维表外品种 → 硬失败。
            # daily 与 ext 的差集是**源覆盖缺口**（已在 known-gaps/待办登记），只告警。
            (hard if kind in {"symbol_boundary", "outside_dimension"} else soft).append(text)
    if soft:
        ctx.warn("覆盖类问题: %s" % " | ".join(soft))
    if hard:
        raise AssertionError("跨表 symbol 边界不一致: %s" % " | ".join(hard))
    ctx.note("三族覆盖 %.1f%%" % (float(h4.get("coverage_ratio") or 0) * 100))


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------
def _run_check(ctx: Ctx, fn) -> Tuple[str, str, List[str], List[str]]:
    ctx.warnings = []
    ctx.details = []
    try:
        fn(ctx)
    except AssertionError as exc:
        return "❌", str(exc), list(ctx.warnings), list(ctx.details)
    except Exception as exc:
        return "💥", "%s: %s" % (type(exc).__name__, exc), list(ctx.warnings), list(ctx.details)
    return "✅", "", list(ctx.warnings), list(ctx.details)


def _print_result(status: str, name: str, msg: str, warnings: List[str],
                  details: List[str]) -> None:
    parts = []
    if warnings:
        parts.append("⚠️ " + " | ".join(warnings))
    if details:
        parts.append("; ".join(details))
    if msg:
        parts.append(msg)
    line = "  %s %s" % (status, name)
    if parts:
        line += " → " + " | ".join(parts)
    log.info(line.replace("\n", " ")[:1000])


def run_all(ctx: Ctx) -> int:
    log.info("=" * 70)
    log.info("  🩺 交易系统健康检查 v2 - %s", datetime.now().strftime("%Y-%m-%d %H:%M"))
    log.info("=" * 70)

    _configure_axdata(ctx)
    load_parquet_facts(ctx)

    results = []
    category = None
    for name, fn in CHECKS:
        current = name[0]
        if current != category:
            category = current
            log.info("")
        status, msg, warnings, details = _run_check(ctx, fn)
        results.append((status, name, msg, warnings, details))
        _print_result(status, name, msg, warnings, details)

    total = len(results)
    passed = sum(1 for item in results if item[0] == "✅")
    warned = sum(1 for item in results if item[0] == "✅" and item[3])
    log.info("")
    log.info("=" * 70)
    if warned:
        log.info("  ⚠️ %d 项 WARN（不影响退出码）", warned)
    if passed == total:
        log.info("  🟢 全部 %d 项通过", total)
        return 0
    log.info("  🔴 %d/%d 通过，%d 项失败", passed, total, total - passed)
    return 1


def _shift_open(opens: List[str], value: str, offset: int) -> str:
    try:
        index = opens.index(value)
    except ValueError:
        index = len(opens) - 1
    index = max(0, min(len(opens) - 1, index + offset))
    return opens[index]


class _StubHttp:
    """self-test 用：本地临时 HTTP 服务，返回固定状态码与 body。"""

    def __init__(self, body: str, content_type: str, status: int = 200) -> None:
        self._body = body.encode("utf-8")
        self._content_type = content_type
        self._status = status
        self._server: Optional[Any] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> str:
        body = self._body
        content_type = self._content_type
        status = self._status

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return "http://127.0.0.1:%d" % self._server.server_address[1]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def run_self_test() -> int:
    log.info("=" * 70)
    log.info("  🧪 系统健康检查 v2 --self-test")
    log.info("=" * 70)

    base = Ctx()
    _configure_axdata(base)
    base_facts = load_parquet_facts(base)
    if not base_facts.get("ok"):
        log.info("  SELFTEST ❌ 基础 parquet 探测 → %s", base_facts.get("error"))
        return 1

    try:
        prev, prev2, opens = _prev_dates(base)
        expected_jobs = _expected_jobs(base)
    except Exception as exc:
        log.info("  SELFTEST ❌ 基础事实 → %s: %s", type(exc).__name__, exc)
        return 1

    shifted_prev = _shift_open(opens, prev, -5)
    shifted_prev2 = _shift_open(opens, prev2, -5)
    etf_actual = int((base_facts.get("etf_instruments") or {}).get("rows", -1))
    nav_codes = dict((base_facts.get("fund_nav") or {}).get("codes") or {})

    fake5 = copy.deepcopy(base_facts)
    fake5["partitions"]["kline_minute"] = [{"date": "2020-01-01", "rows": 1}]
    fake5["partitions"]["kline_etf_minute"] = [{"date": "2020-01-01", "rows": 1}]
    fake6 = copy.deepcopy(base_facts)
    fake6["fund_nav"] = {
        "rows": len(nav_codes),
        "code_count": len(nav_codes),
        "codes": {code: "2020-01-01" for code in nav_codes},
    }

    # C2：把最新分区放到一个非交易日，模拟「非交易日出现今日分区」。
    open_set = set(opens)
    non_trading = date.fromisoformat(prev) + timedelta(days=1)
    while non_trading.isoformat() in open_set:
        non_trading += timedelta(days=1)
    non_trading_iso = non_trading.isoformat()
    fake_c2 = copy.deepcopy(base_facts)
    fake_c2["partitions"]["kline_etf_daily"] = [
        {"date": non_trading_iso, "rows": 100},
    ]

    # H1~H4：分别注入「registry 缺表 / 分区缺列 / 丢列 / 跨表边界不一致」。
    def fake_contract(**patch):
        fake = copy.deepcopy(base_facts)
        contract = copy.deepcopy(fake.get("schema_contract") or {})
        contract["ok"] = True
        contract.update(patch)
        fake["schema_contract"] = contract
        return fake

    h_fail_h1 = fake_contract(h1={
        "registry": 19,
        "registry_missing": ["kline_fund_daily"],
        "unregistered_count": 0,
        "unregistered": [],
    })
    h_fail_h2 = fake_contract(h2={
        "missing": {"kline_daily": ["quote_ts"]},
        "order_drift": [],
    })
    h_fail_h3 = fake_contract(h3={
        "kline_daily": {"prev": "2026-11-05", "last": "2026-11-06", "lost": ["amount"]},
    })
    h_fail_h4 = fake_contract(h4={
        "status": "red",
        "coverage_ratio": 0.9,
        "families": {"stock": {"status": "red", "issues": [
            {"kind": "symbol_boundary", "left_only": 5, "right_only": 0},
        ]}},
    })

    # C6：境内 code 停在 prev2（< prev），跨境全部停在 prev（达标）。
    domestic = [code for code in nav_codes if code not in CROSS_BORDER_CODES]
    domestic_target = (
        "510300" if "510300" in nav_codes
        else (sorted(domestic)[0] if domestic else "510300")
    )
    domestic_codes = {code: prev for code in nav_codes}
    domestic_codes[domestic_target] = prev2
    fake6_domestic = copy.deepcopy(base_facts)
    fake6_domestic["fund_nav"] = {
        "rows": len(nav_codes),
        "code_count": len(nav_codes),
        "codes": domestic_codes,
    }

    tmp = tempfile.mkdtemp(prefix="hc2-selftest-")
    fake_jobs = os.path.join(tmp, "jobs.json")
    with open(fake_jobs, "w", encoding="utf-8") as fh:
        json.dump({"jobs": [{"id": "fake", "name": "fake", "enabled": True,
                             "state": "paused"}]}, fh)

    fake_log = os.path.join(tmp, "stderr.log")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    with open(fake_log, "w", encoding="utf-8") as fh:
        fh.write("%s [ERROR] injected self-test error\n" % stamp)

    # C7：模拟「管道跑过、但没就绪、已经熔断」——11-13 的真实形态。
    fake_pstate = os.path.join(tmp, "pipeline_state")
    os.makedirs(fake_pstate, exist_ok=True)
    with open(os.path.join(fake_pstate, "%s.json" % shifted_prev), "w",
              encoding="utf-8") as fh:
        json.dump({
            "date": shifted_prev,
            "attempts": [{"at": "%s 15:42:32" % shifted_prev, "trigger": "cron",
                          "core_ready": False, "ext_ready": False}],
            "core_ready": False,
            "ext_ready": False,
            "missing": ["日K (enriched 分区仅 0/5892 行, 覆盖率 0.0%)"],
            "retry_escalated_at": "%s 03:00:00" % shifted_prev,
        }, fh)

    fake_prefs = os.path.join(tmp, "preferences.json")
    try:
        with open(base.prefs_path, "r", encoding="utf-8") as fh:
            prefs = json.load(fh)
    except Exception:
        prefs = {}
    prefs["daily_data_provider"] = "__hc2_bad__"
    with open(fake_prefs, "w", encoding="utf-8") as fh:
        json.dump(prefs, fh, ensure_ascii=False)

    # v3：AxData core 事实的坏输入（E1 空表 / E2 不新鲜 / E3 专题不沉淀 / D3 amount 异常）
    ax_base = base_facts.get("axdata_core") or {}

    def fake_ax(**patch):
        fake = copy.deepcopy(base_facts)
        ax = copy.deepcopy(ax_base)
        ax["ok"] = True
        ax.setdefault("tables", {})
        ax["tables"].update(patch.get("tables") or {})
        if "minute_parity" in patch:
            ax["minute_parity"] = patch["minute_parity"]
        fake["axdata_core"] = ax
        return fake

    ax_empty = fake_ax(tables={"daily": {"rows": 0, "latest": None}})
    ax_stale = fake_ax(tables={
        "daily": {"rows": 100, "latest": "2020-01-01"},
        "minute": {"rows": 100, "recent": [{"key": "20200101", "rows": 100}]},
    })
    ax_topic_stale = fake_ax(tables={
        "dragon_tiger_stock": {"rows": 1, "distinct_dates": 1, "latest": "2020-01-01"},
        "limit_board": {"rows": 1, "distinct_dates": 1, "latest": "2020-01-01"},
        "market_mood": {"rows": 1, "distinct_dates": 1, "latest": "2020-01-01"},
        "short_term_benchmark": {"rows": 1, "distinct_dates": 1, "latest": "2020-01-01"},
    })
    ax_amount = fake_ax(tables={
        "daily": {"rows": 100, "latest": prev,
                  "amount_top5": [{"ts_code": "bad", "amount": 0.0}]},
    })

    html_stub = _StubHttp("<!doctype html><html><body>SPA</body></html>", "text/html")
    json_stub = _StubHttp('{"status": "ok"}', "application/json")
    html_url = html_stub.start()
    json_url = json_stub.start()

    cases = [
        ("A1 TSP 面板", {"url_8888": "http://127.0.0.1:9"}, "fail", base_facts),
        ("A2 AxData API", {"url_axdata": "http://127.0.0.1:9"}, "fail", base_facts),
        ("A3 eltdx 网关", {"url_eltdx": "http://127.0.0.1:9"}, "fail", base_facts),
        ("A4 TSP 服务进程", {"launchd_label": "com.tickflow.hc2_missing"}, "fail", base_facts),
        ("B1 APScheduler 注册任务数", {"expect_jobs": expected_jobs + 1}, "fail", base_facts),
        ("B2 Hermes cron 启用数", {"hermes_jobs_path": fake_jobs}, "fail", base_facts),
        ("C1 股票日K", {"expect_prev_td": shifted_prev, "today": shifted_prev},
         "fail", base_facts),
        ("C2 ETF 日K", {"expect_prev_td": shifted_prev, "today": shifted_prev}, "fail", base_facts),
        ("C3 涨停明细", {"expect_prev_td": shifted_prev, "now_hour": 20,
                        "today": shifted_prev}, "fail", base_facts),
        ("C4 市场情绪汇总", {"expect_prev_td": shifted_prev, "now_hour": 20,
                            "today": shifted_prev}, "fail", base_facts),
        ("C5 分钟K", {"expect_prev_td": shifted_prev}, "fail", fake5),
        ("C6 基金净值", {"expect_prev_td": shifted_prev,
                        "expect_prev_td2": shifted_prev2}, "fail", fake6),
        ("D1 ETF 日K 污染守卫", {"pollution_limit": 1000}, "fail", base_facts),
        ("D2 ETF 日K raw/enriched 一致",
         {"kline_etf_enriched_dir": os.path.join(tmp, "no-enriched")}, "fail", base_facts),
        ("D3 AxData 日K amount", {}, "fail", ax_amount),
        ("E1 AxData core 表可读", {}, "fail", ax_empty),
        ("E2 AxData 核心表新鲜",
         {"expect_prev_td": "2099-01-01", "expect_prev_td2": "2099-01-01"}, "fail", ax_stale),
        ("E3 AxData 专题表沉淀", {}, "fail", ax_topic_stale),
        ("I1 AxData 分钟口径对拍", {}, "fail", fake_ax(minute_parity={
            "date": "2020-01-01", "compared": 100, "bad": 50, "max_dev": 0.5,
            "samples": [{"ts_code": "bad", "ratio": 0.5}],
        })),
        ("F1 现役脚本语法", {"script_targets": ["__hc2_no_such_script__.py"]}, "fail", base_facts),
        ("F2 TSP 日志错误", {"log_path": fake_log, "error_threshold": 0}, "fail", base_facts),
        ("F3 日志与磁盘", {"disk_min_gb": 10 ** 9}, "fail", base_facts),
        ("F4 持仓读取", {"holdings_func": "__hc2_no_such_func__"}, "fail", base_facts),
        ("F5 内存", {"mem_used_pct": 95.0}, "fail", base_facts),
        ("G1 数据源路由", {"prefs_path": fake_prefs}, "fail", base_facts),
        ("G2 ETF 维表规模", {"etf_expected_count": etf_actual + 1}, "warn", base_facts),
        ("H1 契约表集合", {}, "fail", h_fail_h1),
        ("H2 最近分区必需列", {}, "fail", h_fail_h2),
        ("H3 列集合不倒退", {}, "fail", h_fail_h3),
        ("H4 跨表 symbol 覆盖", {}, "fail", h_fail_h4),
        ("A1 TSP 面板", {"url_8888": html_url}, "fail", base_facts),
        ("A1 TSP 面板", {"url_8888": json_url}, "fail", base_facts),
        # 这里返回 {"status":"ok"} 但缺 core → 必须判失败（真 AxData 一定带 core）
        ("A2 AxData API", {"url_axdata": json_url}, "fail", base_facts),
        ("C2 ETF 日K", {"today": non_trading_iso}, "fail", fake_c2),
        ("C6 基金净值", {"expect_prev_td": prev, "expect_prev_td2": prev2},
         "fail", fake6_domestic),
        ("C7 管道就绪状态", {"expect_prev_td": shifted_prev,
                             "pipeline_state_dir": fake_pstate}, "fail", base_facts),
    ]

    by_name = dict(CHECKS)
    case_names = {name for name, _o, _e, _f in cases}
    missing = [name for name, _fn in CHECKS if name not in case_names]
    if missing:
        log.info("  SELFTEST ❌ 用例覆盖 → 缺少: %s", ", ".join(missing))

    detected = 0
    failed = 0
    try:
        for name, overrides, expect, facts in cases:
            fn = by_name.get(name)
            if fn is None:
                log.info("  SELFTEST ❌ %s → 未注册检查", name)
                failed += 1
                continue
            ctx = Ctx(overrides, parquet_facts=facts)
            try:
                fn(ctx)
            except AssertionError as exc:
                if expect == "fail":
                    detected += 1
                    log.info("  SELFTEST ✅ %s → %s", name, str(exc).replace("\n", " ")[:220])
                else:
                    failed += 1
                    log.info("  SELFTEST ❌ %s → 预期 WARN 却 FAIL: %s", name, str(exc)[:180])
            except Exception as exc:
                failed += 1
                log.info("  SELFTEST ❌ %s → 非断言异常 %s: %s", name, type(exc).__name__,
                         str(exc).replace("\n", " ")[:180])
            else:
                if expect == "warn" and ctx.warnings:
                    detected += 1
                    log.info("  SELFTEST ✅ %s → WARN: %s", name, ctx.warnings[0][:220])
                else:
                    failed += 1
                    log.info("  SELFTEST ❌ %s → 注入后仍通过", name)
    finally:
        html_stub.stop()
        json_stub.stop()

    shutil.rmtree(tmp, ignore_errors=True)
    total = len(cases)
    log.info("")
    log.info("=" * 70)
    if detected == total and not missing:
        log.info("  SELFTEST 🟢 全部 %d 项坏输入均被检出", total)
        return 0
    log.info("  SELFTEST 🔴 %d/%d 检出，%d 项漏检", detected, total, failed + len(missing))
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--quick", action="store_true", help="兼容旧调用，忽略")
    args = parser.parse_args()
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="system-health-check.log")
    if args.self_test:
        return run_self_test()
    return run_all(Ctx())


if __name__ == "__main__":
    if _IMPORT_ERROR is not None:
        sys.stderr.write(
            "缺少依赖（%s）。请通过 scripts/trading/scripts/system_health_check.sh"
            "（.venv-apple）运行，而不是裸 python3。\n" % _IMPORT_ERROR
        )
        sys.exit(2)
    sys.exit(main())
