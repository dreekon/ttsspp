"""数据覆盖 / 新鲜度 / 一致性快照（只读）。

与 `daily_health` 的区别：
- `daily_health` 记录**待修补状态**（某日某标的有未完成重算）；
- 本模块回答「今天磁盘上到底有什么、缺多少、跨表是否对齐、schema 是否漂移」。

所有函数只读数据目录，不写入 parquet，也不触发修复。
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.services.known_gaps import load_known_gaps
from app.services.schema_audit import audit_tables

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


def _partition_days(data_dir: Path, table: str) -> list[str]:
    base = Path(data_dir) / table
    if not base.is_dir():
        return []
    return sorted(p.name[5:] for p in base.glob("date=*") if p.is_dir())


def _partition_symbols(data_dir: Path, table: str, day: str) -> set[str]:
    path = Path(data_dir) / table / f"date={day}" / "part.parquet"
    if not path.exists():
        return set()
    try:
        return set(pl.read_parquet(path, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())
    except Exception as exc:  # noqa: BLE001 — 健康检查不能因单表坏分区整体失败
        logger.warning("读取 %s date=%s symbol 失败: %s", table, day, exc)
        return set()


def _latest_day(data_dir: Path, table: str) -> date | None:
    days = _partition_days(data_dir, table)
    if not days:
        return None
    try:
        return date.fromisoformat(days[-1])
    except ValueError:
        return None


def _common_day(data_dir: Path, tables: list[str]) -> str | None:
    if not tables:
        return None
    sets = [set(_partition_days(data_dir, table)) for table in tables]
    if any(not value for value in sets):
        return None
    common = set.intersection(*sets)
    return max(common) if common else None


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
    freshness = freshness_health(daily_day, target)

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
