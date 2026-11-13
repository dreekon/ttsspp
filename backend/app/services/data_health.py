"""数据覆盖 / 新鲜度 / 一致性快照（只读）。

与 `daily_health` 的区别：
- `daily_health` 记录**待修补状态**（某日某标的有未完成重算）；
- 本模块回答「今天磁盘上到底有什么、缺多少、跨表是否对齐、schema 是否漂移」。

所有函数只读数据目录，不写入 parquet，也不触发修复。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.services.known_gaps import load_known_gaps
from app.services.schema_audit import audit_tables
from app.services.table_reader import (
    has_data,
    latest_available_day,
    partition_day_names,
    read_table,
)

logger = logging.getLogger(__name__)

DEFAULT_TOLERANCE = 3
GREEN_COVERAGE = 0.99
YELLOW_COVERAGE = 0.95

FAMILY_TABLES: dict[str, dict[str, str]] = {
    "stock": {
        "daily": "kline_daily",
        "enriched": "kline_daily_enriched",
        "ext": "kline_daily_ext",
        "instruments": "instruments",
    },
    "etf": {
        "daily": "kline_etf_daily",
        "enriched": "kline_etf_enriched",
        "ext": "kline_etf_daily_ext",
        "instruments": "instruments_etf",
    },
    "index": {
        "daily": "kline_index_daily",
        "enriched": "kline_index_enriched",
        "instruments": "instruments_index",
    },
}

SCHEMA_TABLES = (
    "kline_daily",
    "kline_daily_enriched",
    "kline_daily_ext",
    "kline_etf_daily",
    "kline_etf_enriched",
    "kline_etf_daily_ext",
    "kline_index_daily",
    "kline_index_enriched",
)


def coverage_health(
    covered: int,
    expected: int,
    *,
    green: float = GREEN_COVERAGE,
    yellow: float = YELLOW_COVERAGE,
) -> dict:
    """覆盖率分级。expected=0 时返回 unknown，而不是伪造 100%。"""
    if expected <= 0:
        return {"covered": covered, "expected": expected, "ratio": None, "status": "unknown"}
    ratio = max(0.0, min(1.0, covered / expected))
    status = "green" if ratio >= green else "yellow" if ratio >= yellow else "red"
    return {"covered": covered, "expected": expected, "ratio": round(ratio, 4), "status": status}


def freshness_health(latest: date | None, target: date) -> dict:
    """最新分区相对目标日的新鲜度（自然日差，不把周末误判成数据事故）。"""
    if latest is None:
        return {"latest_date": None, "lag_days": None, "status": "red"}
    lag = (target - latest).days
    status = "green" if lag <= 0 else "yellow" if lag <= 1 else "red"
    return {"latest_date": latest.isoformat(), "lag_days": lag, "status": status}


def freshness_state(
    latest: date | None,
    target: date,
    *,
    data_dir: Path | None = None,
    cadence: str = "daily",
) -> dict:
    """按交易日历区分 fresh/late/stale/no_update_expected。

    `no_update_expected` 只在「目标日本身不是交易日」时出现，避免周末/节假日
    把正常停更误报成数据事故。日历不可用时退化为自然日判断。
    """
    from app.services import trading_calendar

    if latest is None:
        return {"latest_date": None, "lag_days": None, "state": "stale", "status": "red"}
    if latest >= target:
        return {"latest_date": latest.isoformat(), "lag_days": 0, "state": "fresh", "status": "green"}

    if data_dir is not None and cadence == "daily":
        try:
            is_open = trading_calendar.is_trading_day(target, Path(data_dir))
            if is_open is not None:
                reference = target
                if is_open is False:
                    reference = (
                        trading_calendar.previous_trading_day(
                            target, Path(data_dir), include_self=True,
                        )
                        or target
                    )
                if latest >= reference:
                    state = "fresh" if reference == target else "no_update_expected"
                    return {
                        "latest_date": latest.isoformat(),
                        "lag_days": (target - latest).days,
                        "state": state,
                        "status": "green",
                    }
                # 用缺失的交易日数判断 late/stale，避免周末/长假把滞后自然日放大。
                missing = trading_calendar.trading_days(
                    latest + timedelta(days=1), reference, Path(data_dir),
                )
                if missing:
                    lag = len(missing)
                    state = "late" if lag <= 1 else "stale"
                    status = "yellow" if state == "late" else "red"
                    return {
                        "latest_date": latest.isoformat(),
                        "lag_days": (target - latest).days,
                        "state": state,
                        "status": status,
                    }
        except Exception:  # noqa: BLE001 — 日历异常不能把健康检查整体打挂
            pass

    lag = (target - latest).days
    state = "late" if lag <= 1 else "stale"
    status = "yellow" if state == "late" else "red"
    return {"latest_date": latest.isoformat(), "lag_days": lag, "state": state, "status": status}


def symbol_boundary_health(
    left_name: str,
    left: set[str],
    right_name: str,
    right: set[str],
    *,
    tolerance: int = DEFAULT_TOLERANCE,
) -> dict:
    """两张表 symbol 集合差集；超过容差即不通过。"""
    only_left = sorted(left - right)
    only_right = sorted(right - left)
    ok = len(only_left) <= tolerance and len(only_right) <= tolerance
    return {
        "left": left_name,
        "right": right_name,
        "left_only": len(only_left),
        "right_only": len(only_right),
        "left_only_symbols": only_left[:20],
        "right_only_symbols": only_right[:20],
        "ok": ok,
    }


def daily_minute_cross_check(
    daily: pl.DataFrame,
    minute: pl.DataFrame,
    *,
    tolerance: float = 0.02,
    limit: int = 20,
) -> dict:
    """日K 与分钟K 的勾稽检查（纯函数，不做 IO）。

    - 分钟末根 close 应等于日K close；
    - 分钟 volume/amount 汇总应等于日K 同口径字段。

    只对两侧都存在的 `(symbol, date)` 做比较；单位疑似差 100 倍时单独标记，
    方便定位「股/手」混用，而不是简单判成数值错误。
    """
    minute_columns = {"symbol", "datetime", "close", "volume", "amount"}
    if daily.is_empty() or minute.is_empty() or not minute_columns.issubset(minute.columns):
        return {"ok": True, "checked": 0, "mismatches": [], "unit_suspects": []}
    if not {"symbol", "date", "close"}.issubset(daily.columns):
        return {"ok": True, "checked": 0, "mismatches": [], "unit_suspects": []}

    minute_day = minute.with_columns(pl.col("datetime").dt.date().alias("date"))
    agg = minute_day.group_by(["symbol", "date"]).agg(
        pl.col("close").sort_by(pl.col("datetime")).last().alias("minute_close"),
        pl.col("volume").sum().alias("minute_volume"),
        pl.col("amount").sum().alias("minute_amount"),
        pl.len().alias("minute_bars"),
    )
    daily_cols = [
        name for name in ("symbol", "date", "close", "volume", "amount")
        if name in daily.columns
    ]
    joined = daily.select(daily_cols).join(agg, on=["symbol", "date"], how="inner")
    if joined.is_empty():
        return {"ok": True, "checked": 0, "mismatches": [], "unit_suspects": []}

    def _relative(actual: str, expected: str) -> pl.Expr:
        denominator = pl.col(expected).abs().clip(lower_bound=1e-9)
        return ((pl.col(actual) - pl.col(expected)).abs() / denominator)

    def _ratio(actual: str, expected: str) -> pl.Expr:
        return pl.col(actual) / pl.col(expected).abs().clip(lower_bound=1e-9)

    checked = joined.with_columns(
        _relative("minute_close", "close").alias("close_diff"),
    )
    if "volume" in joined.columns:
        checked = checked.with_columns(
            _relative("minute_volume", "volume").alias("volume_diff"),
            _ratio("minute_volume", "volume").alias("volume_ratio"),
        )
    else:
        checked = checked.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("volume_diff"),
            pl.lit(None, dtype=pl.Float64).alias("volume_ratio"),
        )
    if "amount" in joined.columns:
        checked = checked.with_columns(
            _relative("minute_amount", "amount").alias("amount_diff"),
            _ratio("minute_amount", "amount").alias("amount_ratio"),
        )
    else:
        checked = checked.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("amount_diff"),
            pl.lit(None, dtype=pl.Float64).alias("amount_ratio"),
        )

    def _unit_suspect(ratio: float | None) -> bool:
        if ratio is None:
            return False
        return 0.009 <= ratio <= 0.011 or 90.0 <= ratio <= 110.0

    rows = checked.sort(["symbol", "date"]).to_dicts()
    mismatches: list[dict] = []
    unit_suspects: list[dict] = []
    for row in rows:
        volume_bad = row["volume_diff"] is not None and row["volume_diff"] > tolerance
        amount_bad = row["amount_diff"] is not None and row["amount_diff"] > tolerance
        close_bad = row["close_diff"] is not None and row["close_diff"] > tolerance
        suspect = _unit_suspect(row.get("volume_ratio")) or _unit_suspect(
            row.get("amount_ratio")
        )
        item = {
            "symbol": row["symbol"],
            "date": str(row["date"]),
            "close_diff": round(row["close_diff"], 6),
            "volume_diff": (
                round(row["volume_diff"], 6) if row["volume_diff"] is not None else None
            ),
            "amount_diff": (
                round(row["amount_diff"], 6) if row["amount_diff"] is not None else None
            ),
            "minute_bars": row["minute_bars"],
        }
        if close_bad or volume_bad or amount_bad:
            mismatches.append(item)
            if suspect:
                unit_suspects.append(item)

    return {
        "ok": not mismatches,
        "checked": len(rows),
        "mismatch_count": len(mismatches),
        "unit_suspect_count": len(unit_suspects),
        "mismatches": mismatches[:limit],
        "unit_suspects": unit_suspects[:limit],
    }


def _partition_symbols(data_dir: Path, table: str, day: str) -> set[str]:
    try:
        frame = read_table(
            table, day, day, phase="canonical", columns=["symbol"], data_dir=data_dir
        )
        return set(frame["symbol"].cast(pl.Utf8).to_list())
    except Exception as exc:  # noqa: BLE001 — 健康检查不能因单表坏分区整体失败
        logger.warning("读取 %s date=%s symbol 失败: %s", table, day, exc)
        return set()


def _latest_day(data_dir: Path, table: str) -> date | None:
    """最近一个真的有数据的日子。

    从最新分区往回短扫，不做全量枚举 —— 全量口径在 6500 分区上要 7 秒，
    而这里每个请求都会走。
    """
    day = latest_available_day(table, data_dir=data_dir)
    return date.fromisoformat(day) if day else None


def _common_day(data_dir: Path, tables: list[str]) -> str | None:
    """这些表都真的有数据的最新一天。

    逐日往回试探：先用目录名并集取候选（降序），第一个所有表都 listdir 命中的
    日期就是答案。正常情况（各表同步）试探 1~2 次即命中。
    """
    if not tables:
        return None
    candidates: set[str] = set()
    for table in tables:
        days = set(partition_day_names(table, data_dir=data_dir))
        if not days:
            return None
        candidates = days if not candidates else (candidates & days)
        if not candidates:
            return None
    for raw in sorted(candidates, reverse=True)[:40]:
        if all(has_data(table, raw, data_dir=data_dir) for table in tables):
            return raw
    return None


def _dimension_frame(data_dir: Path, name: str) -> pl.DataFrame:
    base = Path(data_dir) / name
    candidates = [base / f"{name}.parquet", base / "part.parquet"]
    candidates.extend(sorted(base.glob("*.parquet")))
    for path in candidates:
        if path.exists():
            try:
                return pl.read_parquet(path)
            except Exception as exc:  # noqa: BLE001
                logger.warning("读取维表 %s 失败: %s", path, exc)
                return pl.DataFrame()
    return pl.DataFrame()


def expected_symbols(
    data_dir: Path,
    family: str,
    *,
    exclude_non_tradable_names: bool = True,
) -> tuple[set[str], dict]:
    """维表可交易品种；有 is_tradable 时以它为准，否则按明确名称降分母。"""
    name = FAMILY_TABLES[family]["instruments"]
    frame = _dimension_frame(data_dir, name)
    if frame.is_empty() or "symbol" not in frame.columns:
        return set(), {
            "raw": 0,
            "excluded": 0,
            "excluded_delisted": 0,
            "excluded_placeholder": 0,
            "source": "none",
        }
    raw_symbols = set(frame["symbol"].cast(pl.Utf8).to_list())
    symbols = set(raw_symbols)
    excluded_delisted = 0
    excluded_placeholder = 0

    if "is_tradable" in frame.columns:
        tradable = set(
            frame.filter(pl.col("is_tradable").fill_null(True))["symbol"]
            .cast(pl.Utf8)
            .to_list()
        )
        symbols &= tradable
        source = "is_tradable"
    else:
        source = "name"

    if exclude_non_tradable_names and "name" in frame.columns:
        names = frame.select(
            pl.col("symbol").cast(pl.Utf8),
            pl.col("name").cast(pl.Utf8).fill_null(""),
        )
        delisted = set(
            names.filter(pl.col("name").str.contains("退市", literal=True))["symbol"].to_list()
        )
        placeholder = set(
            names.filter(pl.col("name").str.contains("认购款", literal=True))["symbol"].to_list()
        )
        excluded_delisted = len(raw_symbols & delisted)
        excluded_placeholder = len(raw_symbols & placeholder)
        # is_tradable 存在时它是唯一权威，不再叠加名称规则。
        if source == "name":
            symbols -= delisted | placeholder
    return symbols, {
        # raw 用去重后的维表标的数，便于与 symbols_expected 直接相减。
        "raw": len(raw_symbols),
        "excluded": len(raw_symbols) - len(symbols),
        "excluded_delisted": excluded_delisted,
        "excluded_placeholder": excluded_placeholder,
        "source": source,
    }


def _family_health(data_dir: Path, family: str, target: date) -> dict:
    tables = FAMILY_TABLES[family]
    daily = tables["daily"]
    expected, denominator = expected_symbols(data_dir, family)
    day = _common_day(data_dir, [daily, tables["enriched"]])
    daily_day = _latest_day(data_dir, daily)
    symbols = _partition_symbols(data_dir, daily, day) if day else set()
    covered_symbols = symbols & expected
    coverage = coverage_health(len(covered_symbols), len(expected))
    freshness = freshness_state(daily_day, target, data_dir=data_dir)

    issues: list[dict] = []
    if day:
        enriched = _partition_symbols(data_dir, tables["enriched"], day)
        boundary = symbol_boundary_health(daily, symbols, tables["enriched"], enriched)
        if not boundary["ok"]:
            issues.append({"kind": "symbol_boundary", **boundary})

        ext = tables.get("ext")
        if ext:
            ext_day = _common_day(data_dir, [daily, ext])
            if ext_day:
                ext_symbols = _partition_symbols(data_dir, ext, ext_day)
                ext_coverage = coverage_health(len(ext_symbols & symbols), len(symbols))
                if ext_coverage["status"] != "green":
                    issues.append(
                        {
                            "kind": "ext_coverage",
                            "table": ext,
                            "date": ext_day,
                            **ext_coverage,
                        }
                    )
                ext_boundary = symbol_boundary_health(daily, symbols, ext, ext_symbols)
                if not ext_boundary["ok"]:
                    issues.append(
                        {
                            "kind": "ext_symbol_boundary",
                            "date": ext_day,
                            **ext_boundary,
                        }
                    )
            else:
                issues.append({"kind": "no_common_date", "table": ext})
    else:
        issues.append({"kind": "no_common_date", "table": tables["enriched"]})

    extra_symbols = symbols - expected
    if extra_symbols:
        issues.append(
            {
                "kind": "outside_dimension",
                "table": daily,
                "date": day,
                "count": len(extra_symbols),
                "symbols": sorted(extra_symbols)[:20],
            }
        )

    statuses = [coverage["status"], freshness["status"]]
    if any(item["kind"] == "symbol_boundary" for item in issues):
        statuses.append("red")
    elif any(
        item["kind"] in {"ext_coverage", "ext_symbol_boundary", "outside_dimension"}
        for item in issues
    ):
        statuses.append("yellow")
    status = "red" if "red" in statuses else "yellow" if "yellow" in statuses else "green"
    return {
        "date": day,
        "coverage": coverage,
        "freshness": freshness,
        "denominator": denominator,
        "extra_symbols": len(extra_symbols),
        "consistency": {
            "ok": not any(i["kind"] in {"symbol_boundary", "ext_symbol_boundary"} for i in issues),
            "issues": issues,
        },
        "status": status,
    }


def health_snapshot(
    data_dir: Path,
    *,
    target: date | None = None,
    known_gaps_path: Path | None = None,
    families: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """生成覆盖 / 新鲜度 / schema / 跨表一致性快照。"""
    target = target or cn_today()
    selected_families = list(families or FAMILY_TABLES)
    unknown = sorted(set(selected_families) - set(FAMILY_TABLES))
    if unknown:
        raise ValueError(f"未知资产族: {unknown}")
    families = {
        family: _family_health(Path(data_dir), family, target) for family in selected_families
    }
    schema_tables = [
        table
        for family in selected_families
        for table in FAMILY_TABLES[family].values()
        if table in SCHEMA_TABLES
    ]
    schema = audit_tables(
        Path(data_dir),
        list(dict.fromkeys(schema_tables)),
        last=1,
        scan_all=False,
    )
    schema_ok = not schema["summary"]["drifted"] and not schema["summary"]["errors"]
    consistency_ok = all(item["consistency"]["ok"] for item in families.values())

    covered = sum(item["coverage"]["covered"] for item in families.values())
    expected = sum(item["coverage"]["expected"] for item in families.values())
    overall = coverage_health(covered, expected)
    statuses = [item["status"] for item in families.values()]
    if not schema_ok:
        statuses.append("red")
    if not consistency_ok:
        statuses.append("yellow")
    status = "red" if "red" in statuses else "yellow" if "yellow" in statuses else "green"
    return {
        "status": status,
        "target_date": target.isoformat(),
        "coverage_ratio": overall["ratio"],
        "coverage": overall,
        "schema_ok": schema_ok,
        "consistency_ok": consistency_ok,
        "families": families,
        "schema": schema["summary"],
        "schema_drift": {
            table: item["recent"]["drift"]
            for table, item in schema["tables"].items()
            if item["recent"]["drift"] or item["errors"]
        },
        "known_gaps": load_known_gaps(known_gaps_path),
    }
