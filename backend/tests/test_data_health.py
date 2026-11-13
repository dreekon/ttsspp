"""数据健康快照的纯读取逻辑。"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.services import data_health

DAY = date(2026, 11, 6)


def _daily(symbols: list[str]) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame(
        {
            "symbol": symbols,
            "date": [DAY] * n,
            "open": [1.0] * n,
            "high": [1.1] * n,
            "low": [0.9] * n,
            "close": [1.0] * n,
            "volume": [100.0] * n,
            "amount": [100.0] * n,
            "quote_ts": [1] * n,
        }
    )


def _enriched(symbols: list[str]) -> pl.DataFrame:
    return (
        _daily(symbols)
        .select(
            "symbol",
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
        )
        .with_columns(
            pl.lit(1.0).alias("raw_close"),
            pl.lit(1.1).alias("raw_high"),
            pl.lit(0.9).alias("raw_low"),
            pl.lit(1.0).alias("turnover_rate"),
            pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_ups"),
            pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_downs"),
            pl.lit(1, dtype=pl.Int64).alias("quote_ts"),
        )
    )


def _ext(symbols: list[str]) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame(
        {
            "symbol": symbols,
            "date": [DAY] * n,
            "pre_close": [1.0] * n,
            "ref_close": [1.0] * n,
            "turnover": [1.0] * n,
            "pct_chg": [0.0] * n,
            "amplitude": [1.0] * n,
            "is_st": [False] * n,
            "vol_ratio": [1.0] * n,
            "total_share": [100] * n,
            "float_share": [100] * n,
            "total_mv": [100] * n,
            "float_mv": [100] * n,
            "pe_ttm": [10.0] * n,
            "pb": [1.0] * n,
            "volume_hand": [1.0] * n,
            "source": ["lgdb"] * n,
        }
    )


def _write(data_dir, table: str, frame: pl.DataFrame) -> None:
    part = data_dir / table / f"date={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(part / "part.parquet")


def _write_instruments(data_dir, symbols: list[str], names: list[str]) -> None:
    base = data_dir / "instruments"
    base.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols, "name": names}).write_parquet(base / "instruments.parquet")


def test_coverage_health_thresholds():
    assert data_health.coverage_health(99, 100)["status"] == "green"
    assert data_health.coverage_health(96, 100)["status"] == "yellow"
    assert data_health.coverage_health(94, 100)["status"] == "red"
    assert data_health.coverage_health(0, 0)["status"] == "unknown"


def test_symbol_boundary_reports_differences():
    out = data_health.symbol_boundary_health(
        "daily", {"a", "b", "c"}, "enriched", {"b", "c", "d"}, tolerance=0
    )
    assert out["left_only"] == 1
    assert out["right_only"] == 1
    assert out["ok"] is False


def test_health_snapshot_detects_coverage_and_ext_gap(tmp_path):
    all_symbols = [f"60000{i}.SH" for i in range(8)]
    _write_instruments(
        tmp_path,
        [*all_symbols, "600099.SH", "600098.SH"],
        [*[f"股票{i}" for i in range(8)], "退市测试", "认购款"],
    )
    _write(tmp_path, "kline_daily", _daily(all_symbols))
    _write(tmp_path, "kline_daily_enriched", _enriched(all_symbols))
    _write(tmp_path, "kline_daily_ext", _ext(all_symbols[:4]))

    report = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])

    stock = report["families"]["stock"]
    assert stock["coverage"]["covered"] == 8
    assert stock["coverage"]["expected"] == 8
    assert stock["coverage"]["status"] == "green"
    assert stock["consistency"]["ok"] is False
    assert any(i["kind"] == "ext_coverage" for i in stock["consistency"]["issues"])
    assert any(i["kind"] == "ext_symbol_boundary" for i in stock["consistency"]["issues"])
    assert report["consistency_ok"] is False
    assert report["status"] == "yellow"


def test_health_snapshot_flags_schema_drift(tmp_path):
    symbol = "600000.SH"
    _write_instruments(tmp_path, [symbol], ["测试"])
    legacy = _daily([symbol]).select(
        "symbol", "close", "open", "high", "low", "volume", "amount", "date"
    )
    _write(tmp_path, "kline_daily", legacy)
    _write(tmp_path, "kline_daily_enriched", _enriched([symbol]))

    report = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])

    assert report["schema_ok"] is False
    assert "kline_daily" in report["schema_drift"]
    assert report["status"] == "red"


def test_freshness_state_distinguishes_fresh_late_stale(monkeypatch, tmp_path):
    from app.services import trading_calendar

    monkeypatch.setattr(trading_calendar, "is_trading_day", lambda _day, _path: True)
    monkeypatch.setattr(
        trading_calendar,
        "trading_days",
        lambda start, end, _path: [
            day for day in (date(2026, 11, 7), date(2026, 11, 8), date(2026, 11, 9))
            if start <= day <= end
        ],
    )

    fresh = data_health.freshness_state(DAY, DAY, data_dir=tmp_path)
    late = data_health.freshness_state(DAY, date(2026, 11, 7), data_dir=tmp_path)
    stale = data_health.freshness_state(DAY, date(2026, 11, 9), data_dir=tmp_path)

    assert fresh["state"] == "fresh" and fresh["status"] == "green"
    assert late["state"] == "late" and late["status"] == "yellow"
    assert stale["state"] == "stale" and stale["status"] == "red"


def test_freshness_state_skips_non_trading_target(monkeypatch, tmp_path):
    from app.services import trading_calendar

    monkeypatch.setattr(trading_calendar, "is_trading_day", lambda _day, _path: False)
    monkeypatch.setattr(
        trading_calendar,
        "previous_trading_day",
        lambda _day, _path, **_kwargs: DAY,
    )

    out = data_health.freshness_state(DAY, date(2026, 11, 7), data_dir=tmp_path)

    assert out["state"] == "no_update_expected"
    assert out["status"] == "green"


def test_freshness_state_flags_stale_even_when_target_is_weekend(monkeypatch, tmp_path):
    from app.services import trading_calendar

    monkeypatch.setattr(trading_calendar, "is_trading_day", lambda _day, _path: False)
    monkeypatch.setattr(
        trading_calendar,
        "previous_trading_day",
        lambda _day, _path, **_kwargs: date(2026, 11, 6),
    )
    monkeypatch.setattr(
        trading_calendar,
        "trading_days",
        lambda _start, _end, _path: [date(2026, 11, 6)],
    )

    out = data_health.freshness_state(
        date(2026, 11, 5), date(2026, 11, 7), data_dir=tmp_path
    )

    assert out["state"] == "late"
    assert out["status"] == "yellow"


def test_freshness_state_falls_back_when_calendar_raises(monkeypatch, tmp_path):
    from app.services import trading_calendar

    def _boom(_day, _path):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(trading_calendar, "is_trading_day", _boom)

    out = data_health.freshness_state(DAY, date(2026, 11, 8), data_dir=tmp_path)

    assert out["state"] == "stale"
    assert out["status"] == "red"


def _minute(symbol: str, closes: list[float], volumes: list[float]) -> pl.DataFrame:
    from datetime import datetime

    return pl.DataFrame(
        {
            "symbol": [symbol] * len(closes),
            "datetime": [
                datetime(2026, 11, 6, 9, 30 + index) for index in range(len(closes))
            ],
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": volumes,
            "amount": [
                close * volume for close, volume in zip(closes, volumes, strict=True)
            ],
            "source": ["gtimg"] * len(closes),
        }
    )


def test_daily_minute_cross_check_passes_on_matching_aggregate():
    daily = _daily(["600000.SH"]).with_columns(
        pl.lit(1.1).alias("close"),
        pl.lit(300.0).alias("volume"),
        pl.lit(320.0).alias("amount"),
    )
    minute = _minute("600000.SH", [1.0, 1.1], [100.0, 200.0])

    out = data_health.daily_minute_cross_check(daily, minute)

    assert out["ok"] is True
    assert out["checked"] == 1
    assert out["mismatch_count"] == 0


def test_daily_minute_cross_check_flags_unit_mismatch():
    daily = _daily(["600000.SH"]).with_columns(
        pl.lit(1.1).alias("close"),
        pl.lit(300.0).alias("volume"),
        pl.lit(320.0).alias("amount"),
    )
    minute = _minute("600000.SH", [1.0, 1.1], [10000.0, 20000.0])

    out = data_health.daily_minute_cross_check(daily, minute)

    assert out["ok"] is False
    assert out["mismatch_count"] == 1
    assert out["unit_suspect_count"] == 1
    assert out["unit_suspects"][0]["symbol"] == "600000.SH"


# ------------------------------------------------- 读侧收敛（阶段 2）回归


def test_health_snapshot_reads_stream_named_partition(tmp_path):
    """首写落 `part-stream-0.parquet` 的分区必须算「这天有数据」。

    旧实现 `_partition_symbols` 只拼 `part.parquet`，读到空集合 ⇒ 覆盖率 0 ⇒
    整表判红。2026-11-09 的静默缺日就是这一条。
    """
    symbols = ["600000.SH", "600001.SH"]
    _write_instruments(tmp_path, symbols, ["甲", "乙"])
    for table, frame in (
        ("kline_daily", _daily(symbols)),
        ("kline_daily_enriched", _enriched(symbols)),
    ):
        part = tmp_path / table / f"date={DAY}"
        part.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(part / "part-stream-0.parquet")

    report = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])

    stock = report["families"]["stock"]
    assert stock["coverage"]["covered"] == 2
    assert stock["coverage"]["status"] == "green"


def test_empty_partition_dir_is_not_counted_as_available(tmp_path):
    """目录建了但没落文件 ⇒ 不能算「今天的数据到了」。"""
    symbols = ["600000.SH"]
    _write_instruments(tmp_path, symbols, ["甲"])
    _write(tmp_path, "kline_daily_enriched", _enriched(symbols))
    _write(tmp_path, "kline_daily", _daily(symbols))
    (tmp_path / "kline_daily" / "date=2026-11-07").mkdir()  # 失败写入留下的空壳

    # 空壳目录不能算「这天有数据」；真实落盘的那天仍要认。
    assert data_health._latest_day(tmp_path, "kline_daily") == DAY
    assert data_health._common_day(tmp_path, ["kline_daily"]) == DAY.isoformat()
