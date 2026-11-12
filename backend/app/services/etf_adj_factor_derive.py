#!/usr/bin/env python3
"""ETF/LOF 复权因子反推（事件型）—— 补 `adj_factor_etf` 的覆盖缺口。

## 为什么需要它

`data/adj_factor_etf/all.parquet` 实测只有 **212 行 / 189 只 / 2026-07-01 起**，
而 ETF 日K 从 2004 年就有、维表 2269 只 —— 覆盖率 8.3%，ETF 前复权价在
除权日前后系统性错。日志里每天都打
`adj_factor 同步部分失败: 1819/2269 标的未获取复权因子`。

## 原理（2026-11-05 修订：必须用 pre_close，不能用 pct_chg 反推）

`kline_etf_daily_ext.pre_close` 存的是**除权参考价**（除权日的"理论昨收"），
因此

    ex_factor_t = close_{t-1} / pre_close_t

非除权日 `pre_close == close_{t-1}`（差 0），`ex_factor == 1`；
只在 `|ex_factor - 1| > 0.1%` 的日子落一行事件。
数据全部来自本地 `kline_etf_daily`（close）+ `kline_etf_daily_ext`（pre_close），
不额外依赖任何数据源。

**⛔ 不要再用 `ref = close/(1+pct_chg/100)` 反推**：`pct_chg` 只有 2 位小数，
1 元面值的 ETF 一个价位就是 0.5%，反推出的 0.1%~0.5% 因子**全部是价格取整噪声**。
实测代价：83 行里有 **29 行 `pre_close` 与真实昨收完全相等**（根本不存在除权），
按这种口径落库会给 52 只 ETF 的全历史前复权价注入 0.1%~0.5% 的假偏移。

## 两种口径的实测对照（212 行权威基准，2026-07-01 起）

| 反推方式 | 命中 | 相对误差中位 | 最大 | 误差 >0.1% |
| :--- | ---: | ---: | ---: | ---: |
| `close/(1+pct_chg)` | 190/212 | 0.0029% | 0.07% | — |
| **`close_{t-1}/pre_close`** | **193/212** | **0.000%** | **0.07%** | **0 行** |

选后者：它直接取源字段，不放大 2 位小数的量化误差。

## 口径陷阱：同名列在股票表里含义相反

`kline_daily_ext.pre_close`（股票）是**原始昨收**（除权日 ≠ pct_chg 分母），
而 `kline_etf_daily_ext.pre_close`（ETF）是**除权参考价**。同一列名、两种语义，
跨表直接复用必错 —— 这是 R9（schema registry 登记列语义）的直接动因。

## 精度与边界（2026-11-05 实测）

* 与现有 212 行事件表对打：命中 190/212，命中行相对误差**中位 0.0029%**；
* 阈值取 `|ex_factor-1| >= 0.1%`：基准 212 行里最小的真实事件就是 0.1%（中位 1.68%），
  再小的多是 3 位小数价格离散化噪声（1 元面值 ±0.0005 = 0.05%）；
* 未命中 22 行**全部是 ext 当天缺该标的**（丢品种问题，不是公式问题）；
* `pct_chg` 只有 2 位小数 → 因子精度约 ±0.005%；
* 份额折算日可能出现 >5% 的跳变（实测 `159332`/`159355`），这类**不自动落库**，
  写入复核清单由人判断。

## 昨收必须取「完整日K」，不能取 join 后的行

2026-11-05 踩过的坑：`kline_etf_daily_ext` 缺 `2026-10-22 / 10-23 / 11-02` 三个分区，
若在 `daily join ext` 的结果上 `shift(1)`，10-26 的「昨收」会退回到 10-21，
于是 1718 只 ETF 同时"除权"（占全部反推事件 96.8%），完全是分区缺口造的伪信号。
现在昨收取自**未 join 的 `kline_etf_daily`**，并要求「上一根K线就是上一个交易日」，
否则整行跳过（写入 `prev_gap` 统计，不参与事件判定）。

* 覆盖范围取决于 `kline_etf_daily_ext`：实测该表 join 得上日K 的行数
  2024=2 / 2025=183 / **2026=160078**，所以本模块当前的现实增益是「2026 年全市场」，
  不是 2014 起的全历史。历史段要补，必须先补 ETF ext 的历史分区。

## 用法

    python -m app.services.etf_adj_factor_derive            # dry-run，只出报告
    python -m app.services.etf_adj_factor_derive --apply    # 合并写入（保留原行）
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import polars as pl

from app.services import adj_factor_store

TOL = 1e-3
REVIEW_JUMP = 0.05          # 单日跳变 >5% → 人工复核
SPLIT_RATIO_TOL = 0.01      # 因子接近整数倍且误差 <1% → 份额折算
SANITY_MIN, SANITY_MAX = 0.5, 2.0
# 同一日期出现「过多标的除权」必是系统性偏移（口径切换/昨收错位），不是分红。
# 实测：基准 212 行事件表里单日最多 16 只；而 2026-10-26 反推出 1718 只、
# 2026-11-03 反推出 1683 只（占全部反推事件的 96.8%）→ 这两天必须整体剔除。
SYSTEMIC_DAY_MIN = 50


def resolve_data_dir(start: Path | None = None) -> Path:
    here = (start or Path(__file__).resolve())
    for up in here.parents:
        if (up / "data" / "kline_etf_daily").is_dir():
            return up / "data"
    return Path("data")


def _load(data_dir: Path, sub: str, columns: list[str]) -> pl.DataFrame:
    parts = sorted((data_dir / sub).glob("date=*/part*.parquet"))
    if not parts:
        return pl.DataFrame()
    frames = []
    for p in parts:
        try:
            frames.append(pl.read_parquet(p, columns=columns))
        except Exception:  # noqa: BLE001 — 历史分区 schema 漂移时跳过，不阻断全量
            continue
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames, how="diagonal_relaxed").unique(["symbol", "date"])


def ext_missing_dates(data_dir: Path | None = None) -> list[str]:
    """日K有、ext 缺的分区日期（升序）。这是反推覆盖不了的缺口，需先补分区。"""
    data_dir = data_dir or resolve_data_dir()
    daily = {p.parent.name for p in (data_dir / "kline_etf_daily").glob("date=*/part*.parquet")}
    ext = {p.parent.name for p in (data_dir / "kline_etf_daily_ext").glob("date=*/part*.parquet")}
    return sorted(d.rsplit("=", 1)[-1] for d in daily - ext)


def first_daily_date(data_dir: Path, symbols: list[str]) -> date:
    """受影响标的在日K里的最早一根K线。

    **重算必须从这里开始，不能从事件日开始。** 前复权是
    `adjusted = raw × cumprod_at_D / cumprod_total`：新增一个 D 日事件，
    改变的是 **D 之前所有行**的比例（除以 ex_factor），D 当天及之后的比例不变。
    若只从事件日重算，事件之前的历史保留旧比例、之后换成新比例，
    除权日当天就凭空多出一根 `ex_factor` 的假跳空 —— 实测 560020.SH
    2026-07-09 前复权价 1.051 → 0.9999（-4.9%），而真实跌幅是 -1.5%。

    取「最早一根K线」而不是「日历上最早的一天」：新上市标的没有更早历史，
    多算的部分只是重复写同样的值，代价是分区数，不是正确性。
    """
    parts = sorted((data_dir / "kline_etf_daily").glob("date=*/part*.parquet"))
    if not parts:
        raise ValueError(f"找不到日K分区: {data_dir / 'kline_etf_daily'}")
    try:
        first = (
            pl.scan_parquet([str(p) for p in parts], extra_columns="ignore")
            .select("symbol", "date")
            .filter(pl.col("symbol").is_in(symbols))
            .group_by("symbol")
            .agg(pl.col("date").min())
            .collect(engine="streaming")
        )
    except Exception:  # noqa: BLE001 — 历史分区 schema 漂移时退化为日历起点
        first = pl.DataFrame()
    if first.is_empty():
        return date(1990, 1, 1)
    return first["date"].min()


def _expected_prev(data_dir: Path, daily: pl.DataFrame) -> pl.DataFrame:
    """每个日期 → 上一个交易日（`date`, `_expected_prev`）。

    权威源是 `data/trading_calendar/all.parquet`：只靠日K分区反推日历无法发现
    **全市场缺日**（缺的那天根本不在分区里）。日历缺失时退化为分区日期并集，
    此时仍能识别「单只标的缺日」。
    """
    days = daily.select(pl.col("date").cast(pl.Date)).unique()
    cal_path = data_dir / "trading_calendar" / "all.parquet"
    if cal_path.exists():
        try:
            c = pl.read_parquet(cal_path)
            if "is_open" in c.columns:
                c = c.filter(pl.col("is_open").fill_null(True))
            days = pl.concat(
                [days, c.select(pl.col("date").cast(pl.Date)).unique()],
                how="vertical_relaxed",
            ).unique()
        except Exception:  # noqa: BLE001 — 日历损坏不能阻断反推，退化即可
            pass
    return days.sort("date").with_columns(
        pl.col("date").shift(1).alias("_expected_prev")
    )


def derive_events(
    data_dir: Path | None = None, stats: dict | None = None
) -> pl.DataFrame:
    """返回事件表 (symbol, trade_date, ex_factor)，按 symbol/date 排序。

    `_prev`（昨收）取自**未 join 的完整日K**，并要求上一根K线就是上一个交易日；
    否则该行跳过并计入 `stats["prev_gap"]`。在 join 结果上 shift 会把 ext 缺日
    放大成全市场假除权（2026-10-26 / 11-03 各 1700 只的伪信号即由此而来）。
    """
    data_dir = data_dir or resolve_data_dir()
    daily = _load(data_dir, "kline_etf_daily", ["symbol", "date", "close"])
    ext = _load(data_dir, "kline_etf_daily_ext", ["symbol", "date", "pre_close"])
    if daily.is_empty() or ext.is_empty():
        return pl.DataFrame()

    cal = _expected_prev(data_dir, daily)

    base = (
        daily.filter(pl.col("close") > 0)
        .sort(["symbol", "date"])
        .with_columns(
            pl.col("close").shift(1).over("symbol").alias("_prev"),
            pl.col("date").shift(1).over("symbol").alias("_prev_day"),
        )
    )
    df = (
        base.join(ext, on=["symbol", "date"], how="inner")
        .join(cal, on="date", how="left")
        .filter(pl.col("pre_close").is_not_null() & (pl.col("pre_close") > 0))
    )
    aligned = pl.col("_prev_day").is_not_null() & (
        pl.col("_prev_day") == pl.col("_expected_prev")
    )
    stale = df.filter(~aligned)
    if stats is not None:
        stats["prev_gap"] = stale.height
        stats["joined"] = df.height
    df = df.filter(aligned)
    out = (
        df.with_columns(
            (pl.col("_prev") / pl.col("pre_close").cast(pl.Float64)).alias("ex_factor"),
        )
        .filter(
            pl.col("ex_factor").is_not_null()
            & ((pl.col("ex_factor") - 1).abs() > TOL)
        )
        .select(
            pl.col("symbol"),
            pl.col("date").alias("trade_date"),
            pl.col("ex_factor").round(6),
        )
        .sort(["symbol", "trade_date"])
    )
    return out


def split_review(events: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """把事件分成「可自动落库」与「需人工复核」两部分。

    复核条件：因子越界 [0.5, 2]，或相对上一事件跳变 > 5%（份额折算嫌疑）。
    """
    if events.is_empty():
        return events, events
    e = events.sort(["symbol", "trade_date"]).with_columns(
        pl.col("ex_factor").shift(1).over("symbol").alias("_prev_factor")
    )
    suspicious = (pl.col("ex_factor") < SANITY_MIN) | (pl.col("ex_factor") > SANITY_MAX)
    jump = (
        pl.col("_prev_factor").is_not_null()
        & ((pl.col("ex_factor") / pl.col("_prev_factor") - 1).abs() > REVIEW_JUMP)
    )
    review = e.filter(suspicious | jump)
    clean = e.filter(~(suspicious | jump))
    return clean.drop("_prev_factor"), review.drop("_prev_factor")


def is_split_factor(value: float | None, *, tol: float = SPLIT_RATIO_TOL) -> bool:
    """因子是否接近整数倍（份额折算）。

    实测 17 行复核事件全部是 3x/4x/5x 份额折算，偏离整数倍最多 0.052%。
    ETF 现金分红通常远小于 5%，不会触发 `REVIEW_JUMP`；能用 >5% 单日跳变
    解释且接近整数倍的，只剩份额折算。真正的异常（单位错位/脏昨收）不会
    恰好落在整数倍上，仍留在复核清单。
    """
    if value is None:
        return False
    factor = abs(float(value))
    nearest = round(factor)
    return nearest >= 2 and abs(factor / nearest - 1.0) <= tol


def classify_review(review: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame]:
    """把复核事件拆成「份额折算，可自动落库」与「仍需人工判断」。"""
    if review.is_empty():
        return review, review
    split = review.filter(
        pl.col("ex_factor").map_elements(is_split_factor, return_dtype=pl.Boolean)
    )
    remaining = review.filter(
        ~pl.col("ex_factor").map_elements(is_split_factor, return_dtype=pl.Boolean)
    )
    return split, remaining


def drop_systemic_dates(
    events: pl.DataFrame, threshold: int = SYSTEMIC_DAY_MIN
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """剔除「单日事件数 > threshold」的整段日期。

    正常分红日只有个位数到十几只标的；同一日期上千只同时"除权"，只能是
    当日 `close` 与 `pct_chg` 的分母口径错位（例如 ETF 日K换了写入源）。
    这类日期必须整体剔除 —— 它们会把几乎每只 ETF 的前复权价整体平移。
    """
    if events.is_empty():
        return events, events
    counts = events.group_by("trade_date").len().filter(pl.col("len") > threshold)
    if counts.is_empty():
        return events, events.head(0)
    bad_days = counts["trade_date"]
    systemic = events.filter(pl.col("trade_date").is_in(bad_days))
    kept = events.filter(~pl.col("trade_date").is_in(bad_days))
    return kept, systemic


def merge_with_existing(existing: pl.DataFrame, clean: pl.DataFrame) -> pl.DataFrame:
    """把反推事件并入存量；provider 值优先，只补缺失的 (symbol, date)。

    合并本体交给 `adj_factor_store.merge`（唯一实现）：去重按 `source` 信任序，
    不按到达顺序。旧实现 `keep="first"` 只在「存量先到」时成立，与每日流水线的
    `keep="last"` 相反 —— 审核 P0-4 的原始缺陷。

    存量行 `source` 为 null 时补 `"legacy"`：那是升级前 provider 写入的行，
    标记成 `legacy` 让它在信任序里保持最低，将来被同键 provider 行覆盖时不留疑。
    """
    if not existing.is_empty():
        if "source" in existing.columns:
            existing = existing.with_columns(pl.col("source").fill_null("legacy"))
        else:
            existing = existing.with_columns(pl.lit("legacy").alias("source"))
    clean = clean.with_columns(pl.col("source").fill_null("derived"))
    return adj_factor_store.merge(existing, clean, prefer="existing")


def _event_rows(data_dir: Path) -> tuple[pl.DataFrame, dict]:
    """读 AxData 事件表并换算成 `(symbol, trade_date, ex_factor)`。

    失败**不**阻断 ext 反推：事件源只是补历史的一条旁路，它挂了不该让当日
    全市场因子一起停摆。错误写进 `stats["error"]` 由调用方打印，而不是静默
    吞掉 —— 「源不可用」和「没有除权」是两件事。

    惰性 import：`app.plugins.axdata.client` 会拉起 httpx，而本模块要能在
    trading venv（无 httpx）里被导入。
    """
    try:
        from app.services import etf_adj_factor_from_events as from_events

        rows = from_events.derive(data_dir)
        return rows, {}
    except Exception as exc:  # noqa: BLE001 — 旁路失败不阻断主链路，但要可见
        return pl.DataFrame(), {"error": f"{type(exc).__name__}: {exc}"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ETF 复权因子反推")
    ap.add_argument("--apply", action="store_true", help="写入 adj_factor_etf（默认 dry-run）")
    ap.add_argument("--data-dir", type=Path, default=None)
    ap.add_argument(
        "--recompute", action=argparse.BooleanOptionalAction, default=True,
        help="写盘后按受影响标的重算 enriched（默认开；--no-recompute 关闭）",
    )
    ap.add_argument(
        "--recompute-start", default=None,
        help="重算起点 ISO 日期；缺省取受影响标的在日K里的最早一根K线",
    )
    ap.add_argument(
        "--no-events", action="store_true",
        help="只跑 ext 反推，不读 AxData 事件表（离线/排障用）",
    )
    args = ap.parse_args(argv)

    data_dir = args.data_dir or resolve_data_dir()
    target = data_dir / "adj_factor_etf" / "all.parquet"
    existing = pl.read_parquet(target) if target.exists() else pl.DataFrame()

    stats: dict = {}
    events = derive_events(data_dir, stats=stats)
    if events.is_empty():
        print("没有可反推的事件（检查 kline_etf_daily / _ext 是否为空）")
        return 1
    kept, systemic = drop_systemic_dates(events)
    clean, review = split_review(kept)
    splits, review = classify_review(review)
    if splits.height:
        splits = splits.with_columns(pl.lit("derived_split").alias("source"))
        clean = pl.concat([clean.with_columns(pl.lit("derived").alias("source")), splits])

    # 第三条来源：AxData `fund_etf_dividend` 事件表。ext 反推只能覆盖 ext 有
    # pre_close 的年份（2026 起），事件表能一直落到 2005 —— 2014–2025 的缺口
    # 只有它能补。两者都标 `derived`，同键冲突由 `prefer="existing"` 保留 ext 值
    # （ext 用的是交易所除权参考价，比事件换算更贴近原始口径）。
    event_stats: dict = {}
    event_rows = pl.DataFrame()
    if not args.no_events:
        event_rows, event_stats = _event_rows(data_dir)
        if event_rows.height:
            clean = pl.concat(
                [clean, event_rows.with_columns(pl.lit("derived").alias("source"))],
                how="diagonal_relaxed",
            )

    merged = merge_with_existing(existing, clean)

    missing = ext_missing_dates(data_dir)
    print(f"ext 缺日（日K有、ext 无）: {len(missing)} 天"
          + (f" → {missing[:5]}" if missing else ""))
    print(f"可参与判定的行           : {stats.get('joined', 0) - stats.get('prev_gap', 0)}"
          f"（跳过昨收错位 {stats.get('prev_gap', 0)} 行）")
    print(f"现有  adj_factor_etf : {existing.height} 行 / "
          f"{existing['symbol'].n_unique() if existing.height else 0} 只")
    print(f"反推  事件           : {events.height} 行 / {events['symbol'].n_unique()} 只 "
          f"({events['trade_date'].min()} → {events['trade_date'].max()})")
    per_day = events.group_by("trade_date").len().sort("len", descending=True)
    if per_day.height:
        top = per_day.head(3).rows()
        print("  单日事件数最多       : " + "、".join(f"{d}={n}" for d, n in top))
    if systemic.height:
        days = systemic.group_by("trade_date").len().sort("len", descending=True)
        print(f"  系统性偏移日（剔除）: {days.height} 天 / {systemic.height} 行 "
              f"→ {days['trade_date'].to_list()[:5]}")
    print(f"  可自动落库         : {clean.height} 行")
    print(f"  其中份额折算       : {splits.height} 行（整数倍，自动落库）")
    print(f"  需人工复核         : {review.height} 行")
    if not args.no_events:
        if event_stats.get("error"):
            print(f"  事件源（AxData）  : 不可用 —— {event_stats['error']}")
        elif event_rows.height:
            print(
                f"  事件源（AxData）  : {event_rows.height} 行 / "
                f"{event_rows['symbol'].n_unique()} 只 "
                f"({event_rows['trade_date'].min()} → {event_rows['trade_date'].max()})"
            )
        else:
            print("  事件源（AxData）  : 无事件（表为空或未同步）")
    print(f"合并后               : {merged.height} 行 / {merged['symbol'].n_unique()} 只")

    review_path = data_dir / "adj_factor_etf" / "review_needed.json"
    if args.apply:
        review_path.write_text(
            json.dumps(review.to_dicts(), ensure_ascii=False, default=str, indent=1),
            encoding="utf-8",
        )
        print(f"复核清单已写: {review_path}（{review.height} 行）")

    if not args.apply:
        print("\n[dry-run] 未写盘。确认后加 --apply")
        return 0

    # 走唯一写入口（读→合并→守卫→原子写）。这里必须重读存量：上面的 `merged`
    # 是「合并预览」，写盘要的是**当前**盘上内容 —— 预览与写盘之间可能已有
    # 流水线写入，直接落预览会把那些行丢掉。
    _, _, changed = adj_factor_store.write(
        target, clean, writer="etf_adj_factor_derive", prefer="existing",
    )
    print(f"已写入 {target}（{merged.height} 行，{len(changed)} 只因子变化）")

    if changed and args.recompute:
        # 写因子不重算 enriched = 前复权价仍是旧口径，等于没修。默认重算，
        # `--no-recompute` 留给「先攒几轮再统一重算」的场合。
        from app.indicators.pipeline import recompute_daily_symbols
        from app.tickflow.repository import DataStore, KlineRepository

        start = date.fromisoformat(args.recompute_start) if args.recompute_start \
            else first_daily_date(data_dir, changed)
        repo = KlineRepository(DataStore(data_dir))
        print(f"重算 {len(changed)} 只 ETF 的 enriched，起点 {start} ...")
        rows = recompute_daily_symbols(repo, "etf", start=start, symbols=changed)
        print(f"重算完成，{rows} 行")
    elif changed:
        print(f"⚠ {len(changed)} 只因子变化但未重算 enriched（--no-recompute）—— 前复权价仍是旧口径")
    return 0


if __name__ == "__main__":
    sys.exit(main())
