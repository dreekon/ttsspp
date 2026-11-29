"""minute_adjust 复权投影 / 基准标记 / 存量迁移 测试。

固定因子样本数值断言 (CONTRIBUTING §9): 除权日前后 ratio、VWAP 一致性、
标记门控 (未迁移行为逐字节不变)、迁移幂等与混合基准收敛。
"""

from datetime import date, datetime
from pathlib import Path

import polars as pl

from app.services import minute_adjust
from app.tickflow.repository import DataStore, KlineRepository

# 样本: AA 除权日 2026-07-01, ex_factor=1.25 (10送2.5量级);
#       BB 无除权事件。分钟窗口 06-30 (除权前) / 07-01 (除权日)。
AA, BB = "600001.SH", "600002.SH"
EX_DATE = date(2026, 7, 1)
EX_FACTOR = 1.25
RATIO_BEFORE = 1.0 / EX_FACTOR  # 前复权: 除权日前一日价格 * 1/1.25


def _minute_frame(symbol: str, day: date, price: float, rows: int = 3) -> pl.DataFrame:
    base = datetime(day.year, day.month, day.day, 9, 30)
    return pl.DataFrame({
        "symbol": [symbol] * rows,
        "datetime": [base.replace(minute=30 + i) for i in range(rows)],
        "open": [price] * rows,
        "high": [price * 1.01] * rows,
        "low": [price * 0.99] * rows,
        "close": [price] * rows,
        "volume": [100.0] * rows,
        "amount": [price * 100 * 100] * rows,  # volume(手)*100*price → VWAP=price
    })


def _write_factor_table(data_dir: Path, rows: list[tuple[str, date, float]]) -> None:
    d = data_dir / "adj_factor"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [r[0] for r in rows], "trade_date": [r[1] for r in rows], "ex_factor": [r[2] for r in rows]},
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(d / "all.parquet")


def _write_minute_partition(data_dir: Path, day: date, df: pl.DataFrame, etf: bool = False) -> None:
    root = data_dir / ("kline_etf_minute" if etf else "kline_minute")
    part = root / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part / "part.parquet")


def _write_daily_partition(data_dir: Path, day: date, closes: dict[str, float], etf: bool = False) -> None:
    root = data_dir / ("kline_etf_daily" if etf else "kline_daily")
    part = root / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": list(closes.keys()),
        "close": list(closes.values()),
    }).write_parquet(part / "part.parquet")


# ================================================================
# 复权投影数学
# ================================================================

def test_apply_adjustment_factor_math(tmp_path):
    """除权日前的价格与 amount * ratio, 除权日起不动; volume 不变。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    df = pl.concat([_minute_frame(AA, date(2026, 6, 30), 10.0), _minute_frame(AA, EX_DATE, 8.0)])
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")

    before = out.filter(pl.col("datetime").dt.date() == date(2026, 6, 30))
    after = out.filter(pl.col("datetime").dt.date() == EX_DATE)
    assert abs(before["close"][0] - 10.0 * RATIO_BEFORE) < 1e-9
    assert abs(before["high"][0] - 10.0 * 1.01 * RATIO_BEFORE) < 1e-9
    assert abs(before["amount"][0] - 10.0 * 100 * 100 * RATIO_BEFORE) < 1e-6
    assert before["volume"][0] == 100.0
    assert abs(after["close"][0] - 8.0) < 1e-12
    assert abs(after["amount"][0] - 8.0 * 100 * 100) < 1e-6


def test_apply_adjustment_vwap_consistency(tmp_path):
    """复权后 amount/(volume*100) 与复权 close 同口径 (均价线契约)。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    df = _minute_frame(AA, date(2026, 6, 30), 10.0)
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    vwap = out["amount"][0] / (out["volume"][0] * 100)
    assert abs(vwap - out["close"][0]) < 1e-9


def test_apply_adjustment_identity_cases(tmp_path):
    """指数恒等 / 无因子表恒等 / 无事件恒等 (fail-open 语义)。"""
    df = _minute_frame(AA, date(2026, 6, 30), 10.0)

    out_index = minute_adjust.apply_minute_adjustment(df, tmp_path, "index")
    assert out_index.equals(df)

    out_no_factors = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    assert out_no_factors.equals(df)

    _write_factor_table(tmp_path, [(BB, EX_DATE, EX_FACTOR)])
    out_no_events = minute_adjust.apply_minute_adjustment(df, tmp_path, "stock")
    assert out_no_events.equals(df)


def test_apply_adjustment_etf_routing(tmp_path):
    """ETF 用 adj_factor_etf 表路由。"""
    etf = "159001.SZ"
    (tmp_path / "adj_factor_etf").mkdir(parents=True)
    pl.DataFrame({
        "symbol": [etf], "trade_date": [EX_DATE], "ex_factor": [EX_FACTOR],
    }, schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(tmp_path / "adj_factor_etf" / "all.parquet")

    df = _minute_frame(etf, date(2026, 6, 30), 10.0)
    out = minute_adjust.apply_minute_adjustment(df, tmp_path, "etf")
    assert abs(out["close"][0] - 10.0 * RATIO_BEFORE) < 1e-9


# ================================================================
# 基准标记与读取门控
# ================================================================

def test_fetch_adjust_param_gated_by_marker(tmp_path):
    assert minute_adjust.minute_fetch_adjust(tmp_path) == "forward"
    minute_adjust.mark_minute_basis_raw(tmp_path)
    assert minute_adjust.minute_fetch_adjust(tmp_path) == "none"
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True


def test_repository_marker_gate(tmp_path):
    """标记未开启 → 读取原样; 开启 (分区已是原始口径) → 仍原样, 不投影。

    决策 docs/decision-2026-11-13-intraday-price-basis.md: 分时价格序列对外
    返回原始价, 读取不投影。前复权投影只由显式 `price_basis="adjusted"` 触发。
    """
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    raw_day = date(2026, 6, 30)
    _write_minute_partition(tmp_path, raw_day, _minute_frame(AA, raw_day, 10.0))
    repo = KlineRepository(DataStore(tmp_path))

    legacy = repo.get_minute(AA, raw_day)
    assert abs(legacy["close"][0] - 10.0) < 1e-12  # 未迁移: 原始值原样返回

    minute_adjust.mark_minute_basis_raw(tmp_path)
    adjusted = repo.get_minute(AA, raw_day)
    assert abs(adjusted["close"][0] - 10.0) < 1e-12  # 已迁移: 原始价原样返回

    # 当日 (因子事件之后) 恒等短路
    today_day = EX_DATE
    _write_minute_partition(tmp_path, today_day, _minute_frame(AA, today_day, 8.0))
    same = repo.get_minute(AA, today_day)
    assert abs(same["close"][0] - 8.0) < 1e-12


# ================================================================
# 存量迁移
# ================================================================

def test_migration_mixed_basis_partitions(tmp_path):
    """前复权存量 → 原始; 原始存量 no-op; 全部成功建标记; 幂等。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    raw_price = 10.0
    # AA: 旧架构落盘形态 — 价格为"拉取时前复权"(*1/1.25), amount 保持原始 (复权只动价格)
    adjusted_stored = _minute_frame(AA, day, raw_price).with_columns(
        [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
    )
    raw_stored = _minute_frame(BB, day, raw_price)
    _write_minute_partition(tmp_path, day, pl.concat([adjusted_stored, raw_stored]))
    _write_daily_partition(tmp_path, day, {AA: raw_price, BB: raw_price})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["failed"] == 0
    assert stats["marked"] is True
    assert stats["converted_symbols"] == 1  # 仅 AA
    assert minute_adjust.minute_basis_is_raw(tmp_path) is True

    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet")
    aa = stored.filter(pl.col("symbol") == AA)
    bb = stored.filter(pl.col("symbol") == BB)
    assert abs(aa["close"][0] - raw_price) < 1e-9          # 前复权被还原为原始
    assert abs(bb["close"][0] - raw_price) < 1e-12         # 原始 no-op
    assert abs(aa["amount"][0] - raw_price * 100 * 100) < 1e-6  # amount 本就原始, 不动

    # 幂等: 二次运行为 no-op
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True
    assert stats2["converted_symbols"] == 0


def test_migration_missing_daily_anchor_skipped(tmp_path):
    """无日K锚点的分区跳过且不建标记 (未收敛), 日K补齐后可续跑。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    _write_minute_partition(tmp_path, day, _minute_frame(AA, day, 10.0))  # 无日K分区

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["skipped_no_daily"] == 1
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False

    # 补齐日K锚点后续跑 → 收敛并标记
    _write_daily_partition(tmp_path, day, {AA: 10.0})
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True


def test_migration_partial_missing_anchor_not_marked(tmp_path):
    """部分分区缺日K锚点: 其余分区照常换算, 但不建标记; 日K补齐后续跑换算剩余分区并收敛。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day1, day2 = date(2026, 6, 29), date(2026, 6, 30)
    raw_price = 10.0
    # 两个分区都是旧架构落盘形态 (拉取时前复权), 日K锚点只有 day1
    for day in (day1, day2):
        _write_minute_partition(
            tmp_path, day,
            _minute_frame(AA, day, raw_price).with_columns(
                [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
            ),
        )
    _write_daily_partition(tmp_path, day1, {AA: raw_price})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["skipped_no_daily"] == 1
    assert stats["converted_symbols"] == 1
    assert stats["marked"] is False
    assert minute_adjust.minute_basis_is_raw(tmp_path) is False

    # 补齐 day2 日K锚点后续跑 → day2 换算为原始价并建标记
    _write_daily_partition(tmp_path, day2, {AA: raw_price})
    stats2 = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats2["marked"] is True
    assert stats2["converted_symbols"] == 1
    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day2.isoformat()}" / "part.parquet")
    assert abs(stored["close"][0] - raw_price) < 1e-9
    # 标记存在 = 分区已是原始口径: 读取默认不投影, 原样返回原始价
    shown = minute_adjust.apply_minute_adjustment(stored, tmp_path)
    assert abs(shown["close"][0] - raw_price) < 1e-9
    # 显式要求前复权时才投影: 除权日前 = 原始价 * 1/1.25
    adjusted = minute_adjust.apply_minute_adjustment(stored, tmp_path, price_basis="adjusted")
    assert abs(adjusted["close"][0] - raw_price * RATIO_BEFORE) < 1e-9


def test_migration_anchor_out_of_sane_range_rejected(tmp_path):
    """锚点偏离合理界 (数据异常) 不换算, 不产生破坏性写入。"""
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    day = date(2026, 6, 30)
    # 日K锚点 0.001 vs 分钟 10 → k=10000 超界: 视为异常, 原样保留
    _write_minute_partition(tmp_path, day, _minute_frame(AA, day, 10.0))
    _write_daily_partition(tmp_path, day, {AA: 0.001})

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)
    assert stats["marked"] is True  # 分区处理完成 (仅未换算), 仍可收敛
    stored = pl.read_parquet(tmp_path / "kline_minute" / f"date={day.isoformat()}" / "part.parquet")
    assert abs(stored["close"][0] - 10.0) < 1e-12


def test_migration_reads_stream_named_minute_and_daily_partitions(tmp_path):
    """分钟分区与日K锚点都可能是 `part-stream-0.parquet`，两侧都必须读到。

    旧实现两侧都只拼 `part.parquet`：分钟侧漏迁移、日K侧报「分区缺失」→
    `skipped_no_daily`，整个分区静默不换算。
    """
    day = date(2026, 6, 29)
    raw_price = 10.0
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])

    daily_dir = tmp_path / "kline_daily" / f"date={day.isoformat()}"
    daily_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": [AA], "close": [raw_price]}).write_parquet(
        daily_dir / "part-stream-0.parquet"
    )

    minute_dir = tmp_path / "kline_minute" / f"date={day.isoformat()}"
    minute_dir.mkdir(parents=True, exist_ok=True)
    _minute_frame(AA, day, raw_price).with_columns(
        [pl.col(c) * RATIO_BEFORE for c in ("open", "high", "low", "close")]
    ).write_parquet(minute_dir / "part-stream-0.parquet")

    stats = minute_adjust.migrate_minute_to_raw(tmp_path)

    assert stats["failed"] == 0
    assert stats["skipped_no_daily"] == 0
    assert stats["converted_symbols"] == 1
    stored = pl.read_parquet(minute_dir / "part.parquet")
    assert abs(stored["close"][0] - raw_price) < 1e-9
    # 换算后合并成单文件，旧的 stream 文件被清掉（同分区不混两种口径）
    assert not (minute_dir / "part-stream-0.parquet").exists()


# =========================================================

# v5 定性 / 修复 (plan §3–§5)
# ================================================================

def _day_rows(symbol: str, day: date, prices: list[float], start_hhmm=(9, 30)) -> list[dict]:
    """构造连续分钟行 (逐分钟, 跳过午休), close 取 prices。"""
    rows: list[dict] = []
    h, m = start_hhmm
    for price in prices:
        rows.append({
            "symbol": symbol, "datetime": datetime(day.year, day.month, day.day, h, m),
            "open": price, "high": price, "low": price, "close": price,
            "volume": 100.0, "amount": price * 100 * 100,
        })
        m += 1
        if m == 60:
            h, m = h + 1, 0
        if (h, m) == (11, 31):
            h, m = 13, 0
    return rows


def _daily(open_, high, low, close, enriched_close=None) -> dict:
    d = {"open": open_, "high": high, "low": low, "close": close}
    if enriched_close is not None:
        d["enriched_close"] = enriched_close
    return d


def test_compute_p_after_pairs_direction_and_asof(tmp_path):
    """P_after = total / cum(day): 事件日之后才含该事件, 事件当日不含。"""
    _write_factor_table(tmp_path, [
        (AA, date(2026, 6, 15), 2.0),   # 6/15 除权
        (AA, date(2026, 7, 15), 1.5),   # 7/15 再除权
    ])
    df = pl.DataFrame({
        "symbol": [AA, AA, AA, BB],
        "datetime": [
            datetime(2026, 6, 10, 9, 30), datetime(2026, 6, 15, 9, 30),
            datetime(2026, 7, 20, 9, 30), datetime(2026, 6, 10, 9, 30),
        ],
    })
    out = dict(
        ((r["symbol"], r["_d"]), r["p_after"])
        for r in minute_adjust.compute_p_after_pairs(df, tmp_path).iter_rows(named=True)
    )
    assert abs(out[(AA, date(2026, 6, 10))] - 3.0) < 1e-12    # 两个事件都在之后
    assert abs(out[(AA, date(2026, 6, 15))] - 1.5) < 1e-12    # 只含 7/15
    assert abs(out[(AA, date(2026, 7, 20))] - 1.0) < 1e-12    # 之后无事件
    assert abs(out[(BB, date(2026, 6, 10))] - 1.0) < 1e-12    # 无事件标的恒 1


def test_compute_p_after_pairs_no_factor_table(tmp_path):
    df = pl.DataFrame({"symbol": [AA], "datetime": [datetime(2026, 6, 10, 9, 30)]})
    out = minute_adjust.compute_p_after_pairs(df, tmp_path)
    assert out.height == 1 and out["p_after"][0] == 1.0


def test_classify_rows_three_states():
    """R/A/U/N 四态与包络边界。"""
    daily = _daily(100.0, 110.0, 90.0, 100.0)
    p = 2.0
    rows = [
        {"close": 100.0},   # raw_ok; 100*2=200 越界 → R
        {"close": 50.0},    # 50*2=100 raw 区间内 → A (raw_ok 也成立? 50 不在 [89.5,110.5] → A)
        {"close": 100.0},   # R
        {"close": 400.0},   # 两都不成立 → N
    ]
    labels = minute_adjust.classify_rows(rows, daily, p, eps=0.5)
    assert labels == ["R", "A", "R", "N"]

    # U: 价格在 [low, high] 内且乘 p 后仍在区间内
    labels_u = minute_adjust.classify_rows(
        [{"close": 100.0}], _daily(100.0, 300.0, 50.0, 100.0), 1.5, eps=0.5,
    )
    assert labels_u == ["U"]


def test_classify_a_class_whole_day():
    """整段前复权: kmean×P≈1、spread 小、n_R==0 → A。"""
    p = 1.4
    raw = [100.0 + i * 0.05 for i in range(240)]
    rows = _day_rows(AA, date(2026, 1, 21), [round(x / p, 2) for x in raw])
    daily = _daily(raw[0], max(raw) * 1.001, min(raw) * 0.999, raw[-1])
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] == "A"
    assert rec["n_R"] == 0 and rec["n_changed"] == 240
    assert abs(rec["kmean"] * p - 1.0) < 0.005


def test_classify_a_rejects_incomplete_day():
    """A 类要求完整交易日: 首根晚于 09:35 记 residual, 不整段乘。"""
    p = 1.4
    raw = [100.0 + i * 0.05 for i in range(36)]
    rows = _day_rows(AA, date(2026, 6, 9), [round(x / p, 2) for x in raw], start_hhmm=(14, 25))
    daily = _daily(raw[0], max(raw) * 1.001, min(raw) * 0.999, raw[-1])
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] is None
    assert rec["reason"] == "a_incomplete_first_too_late"
    fixed, summary = minute_adjust.repair_symbol_day(
        pl.DataFrame(rows), daily, p,
    )
    assert summary["n_changed"] == 0
    assert fixed["close"].to_list() == [r["close"] for r in rows]


def test_classify_b_class_tail_suffix_and_repair():
    """B 类: 尾盘后缀 × P, 前缀原始价不动, volume/amount 不变。"""
    p = 1.5
    raw = [20.0 + i * 0.01 for i in range(240)]
    adjusted = [round(x / p, 2) for x in raw]
    prices = raw[:236] + adjusted[236:]
    rows = _day_rows(AA, date(2026, 7, 16), prices)
    daily = _daily(raw[0], max(raw) * 1.001, min(raw) * 0.999, raw[-1])
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] == "B"
    assert rec["boundary_idx"] == 236
    assert rec["n_changed"] == 4

    fixed, _summary = minute_adjust.repair_symbol_day(pl.DataFrame(rows), daily, p)
    closes = fixed["close"].to_list()
    assert abs(closes[235] - prices[235]) < 1e-12       # 边界前不动
    assert abs(closes[236] - raw[236]) < 0.01           # 边界后 × P 回到原始 (2 位小数舍入)
    assert abs(closes[239] - raw[239]) < 0.01
    assert fixed["volume"].to_list() == [100.0] * 240
    assert fixed["amount"].to_list() == [r["amount"] for r in rows]


def test_classify_b_rejects_bad_boundary_ratio():
    """边界比值守卫: 后缀 A 根与前一根原始价不成 1/P 关系 → 整例跳过。

    "宁可漏改, 不可改坏": 边界比值守卫失败时不进入修复。
    """
    p = 1.5
    # 日K 宽区间 16–24: c>16 判 R, c<16 判 A (c×1.5 落回区间)
    daily = _daily(20.0, 24.0, 16.0, 20.0)
    prices = [20.0] * 236 + [15.0] * 4
    rows = _day_rows(AA, date(2026, 7, 16), prices)
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] is None
    assert rec["reason"] == "b_boundary_ratio_bad"
    fixed, summary = minute_adjust.repair_symbol_day(pl.DataFrame(rows), daily, p)
    assert summary["n_changed"] == 0
    assert fixed["close"].to_list() == prices


def test_classify_c_class_auction_rows():
    """C 类: 只改 09:30 / 13:00 两根; 其余原始价不动。"""
    p = 1.5
    raw = [20.0 + i * 0.01 for i in range(240)]
    prices = list(raw)
    prices[0] = round(raw[0] / p, 2)      # 09:30
    prices[121] = round(raw[121] / p, 2)  # 13:00 (11:30 之后的下一根)
    rows = _day_rows(AA, date(2026, 7, 16), prices)
    assert rows[0]["datetime"].strftime("%H:%M") == "09:30"
    assert rows[121]["datetime"].strftime("%H:%M") == "13:00"
    daily = _daily(raw[0], max(raw) * 1.001, min(raw) * 0.999, raw[-1])
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] == "C"
    assert rec["auction_times"] == ["09:30", "13:00"]
    assert rec["n_changed"] == 2

    fixed, _summary = minute_adjust.repair_symbol_day(pl.DataFrame(rows), daily, p)
    closes = fixed["close"].to_list()
    assert abs(closes[0] - raw[0]) < 0.01
    assert abs(closes[121] - raw[121]) < 0.01
    assert abs(closes[1] - raw[1]) < 1e-12


def test_repair_skips_when_factor_too_small():
    """|P-1| < 2% 无判别力 → residual, 一行不改。"""
    rows = _day_rows(AA, date(2026, 7, 16), [10.0] * 240)
    daily = _daily(10.0, 10.5, 9.5, 10.0)
    rec = minute_adjust.classify_symbol_day(rows, daily, 1.01)
    assert rec["class"] is None and rec["reason"] == "factor_too_small"
    _fixed, summary = minute_adjust.repair_symbol_day(pl.DataFrame(rows), daily, 1.01)
    assert summary["n_changed"] == 0


def test_repair_requires_no_hard_hit():
    """无 5% 硬越界根 → 不进修复 (召回门槛)。"""
    rows = _day_rows(AA, date(2026, 7, 16), [10.0] * 240)
    daily = _daily(10.0, 10.2, 9.8, 10.0)
    rec = minute_adjust.classify_symbol_day(rows, daily, 1.5)
    assert rec["class"] is None and rec["reason"] == "no_hard_hit"


def test_factor_cross_check_rejects_mismatched_enriched():
    """enriched 交叉校验: P 与 daily.close/enriched.close 偏差 > 0.5% → residual。"""
    p = 1.5
    raw = [100.0 + i * 0.05 for i in range(240)]
    rows = _day_rows(AA, date(2026, 1, 21), [round(x / p, 2) for x in raw])
    daily = _daily(raw[0], max(raw) * 1.001, min(raw) * 0.999, raw[-1],
                   enriched_close=raw[-1] / 1.6)  # implied P=1.6, 与 1.5 差 6%
    rec = minute_adjust.classify_symbol_day(rows, daily, p)
    assert rec["class"] is None
    assert rec["reason"] == "factor_cross_check_failed"

def test_backtest_legacy_anchor_and_raw_partitions_use_exchange_prices(tmp_path):
    import pytest

    day = date(2026, 6, 30)
    minute = _minute_frame(AA, day, 8.).with_columns(
        pl.Series("datetime", [datetime(2026, 6, 30, 9, 31), datetime(2026, 6, 30, 14, 59),
                               datetime(2026, 6, 30, 15, 0)]))
    _write_minute_partition(tmp_path, day, minute)
    _write_factor_table(tmp_path, [(AA, EX_DATE, EX_FACTOR)])
    _write_daily_partition(tmp_path, day, {AA: 10.})
    repo = KlineRepository(DataStore(tmp_path))
    decoded = repo.get_minute_for_backtest([AA], [day])
    assert decoded["close"].to_list() == [10.]*3
    assert decoded["amount"].to_list() == minute["amount"].to_list()
    _write_minute_partition(tmp_path, day, minute.head(1))
    with pytest.raises(minute_adjust.MinutePriceBasisError, match="收盘锚点"):
        repo.get_minute_for_backtest([AA], [day])
    minute_adjust.mark_minute_basis_raw(tmp_path)
    _write_minute_partition(tmp_path, day, decoded)
    assert repo.get_minute_for_backtest([AA], [day])["close"].to_list() == [10.]*3
    # 本地口径: 分时对外返回原始价 (marker 存在时读取不投影, 见 minute_adjust 模块文档),
    # 故 get_minute_by_dates 读到的是落盘原始价 10 而非前复权 8 (官方默认投影为 8)。
    assert repo.get_minute_by_dates([AA], [day])["close"].to_list() == [10.]*3
