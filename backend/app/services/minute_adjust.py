"""分钟K复权投影与原始基准迁移 (与日K复权架构同构, 见 CONTRIBUTING §3.2)。

三层架构:
- 事实层: kline_minute / kline_etf_minute 存原始价 + 原始 amount (拉取 adjust='none',
  落盘后不可变)。原始价与成交额天然同口径, 均价线在存储层即正确。
- 因子层: 共享日K的 adj_factor (股票) / adj_factor_etf (ETF), 只追加。
- 投影层: 读取时复权 ratio = 截至 D 日累积因子 / 全部累积因子, 价格与 amount 同乘,
  volume 不变。amount 同乘保证 VWAP 与复权价严格同口径。当日 ratio 恒为 1
  (今天不可能有未来事件), 盘中实时路径整体短路。

价格基准决策 (docs/decision-2026-11-13-intraday-price-basis.md):
分时价格序列对外返回**原始价**, 读取不投影; 涨跌幅分母仍走 `kline_daily_enriched`
的除权参考价。因此标记存在时 `apply_minute_adjustment` 默认原样返回,
只有显式 `price_basis="adjusted"` 才做投影。

基准标记 data/kline_minute/.raw_basis:
- 存在 → 分区已是原始口径: TickFlow 拉取 adjust='none', 读取默认不投影 (原始价对外)。
- 不存在 → 旧基准 (拉取时前复权, 混合口径): 读取原样返回, 拉取维持 adjust='forward'。
- 迁移任务把全部分区换算为原始口径后创建标记; 失败不标记, 幂等可续跑。

性能 (2026-09 本机实测, 133 万行/日真实分区):
- 单股单日 240 根: 复权 +6~9ms; 当日全市场: ratio 全 1 短路, 开销为零。
- 实现为「去重 (symbol,date) 小表 asof → hash join 贴回 → ratio=1 短路」三层。
"""

from __future__ import annotations

import logging
import math
import threading
from datetime import date
from datetime import time as wall_time
from pathlib import Path

import polars as pl
from tivelo_data.legacy.minute_prices import (
    MAX_ANCHOR_RATIO,
    MIN_ANCHOR_RATIO,
    marker_path,
    minute_basis_is_raw,
)
from tivelo_data.legacy.minute_prices import (
    minute_dir as minute_dir,
)

from app.services.table_reader import partition_parquets, read_table

logger = logging.getLogger(__name__)

PRICE_COLS = ("open", "high", "low", "close")
ADJUSTED_COLS = ("open", "high", "low", "close", "amount")

# 因子表内存缓存: (data_dir, 表名, 是否忽略无效因子) -> (mtime, fs帧, total帧)。
# 因子表仅数千行 (全市场一年 ~5000 事件), 读盘 ~10ms, 按 mtime 失效。
_factor_cache: dict[tuple[str, str, bool], tuple[float, pl.DataFrame, pl.DataFrame]] = {}
_factor_cache_lock = threading.Lock()


def mark_minute_basis_raw(data_dir: Path | str) -> None:
    """迁移完成后创建标记。目录不存在时一并创建 (空库直接切新基准)。"""
    p = marker_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()


def minute_fetch_adjust(data_dir: Path | str) -> str:
    """TickFlow 分钟拉取的 adjust 参数: 已迁移 → 'none' (原始), 否则 'forward' (旧行为)。"""
    return "none" if minute_basis_is_raw(data_dir) else "forward"


def _factor_table_dir(data_dir: Path, asset_type: str) -> Path:
    return data_dir / ("adj_factor_etf" if asset_type == "etf" else "adj_factor")


def _load_factor_frames(
    data_dir: Path, asset_type: str, *, positive_only: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    """读因子表并构建 (symbol, trade_date, cum) 与 (symbol, total) 两帧, 按 mtime 缓存。

    返回空帧表示该资产类型无因子数据 (调用方按恒等处理)。
    """
    table_dir = _factor_table_dir(data_dir, asset_type)
    files = sorted(table_dir.glob("*.parquet")) if table_dir.exists() else []
    if not files:
        return (pl.DataFrame(), pl.DataFrame())
    newest = max(f.stat().st_mtime for f in files)
    key = (str(data_dir), table_dir.name, positive_only)
    with _factor_cache_lock:
        cached = _factor_cache.get(key)
        if cached is not None and cached[0] == newest:
            return cached[1], cached[2]

    factors = pl.read_parquet([str(f) for f in files], glob=False)
    if factors.is_empty() or not {"symbol", "trade_date", "ex_factor"}.issubset(factors.columns):
        frames = (pl.DataFrame(), pl.DataFrame())
    else:
        fs = (
            factors.with_columns(
                pl.col("trade_date").cast(pl.Date, strict=False),
                pl.col("ex_factor").cast(pl.Float64, strict=False),
            )
            .select("symbol", "trade_date", "ex_factor")
            .drop_nulls()
        )
        if positive_only:
            valid = fs.filter(pl.col("ex_factor").is_finite() & (pl.col("ex_factor") > 0))
            if valid.height != fs.height:
                logger.warning("后复权忽略 %s 条非正或非有限除权因子", fs.height - valid.height)
            fs = valid
        fs = (
            fs.unique(subset=["symbol", "trade_date"])
            .sort(["symbol", "trade_date"])
            .with_columns(pl.col("ex_factor").cum_prod().over("symbol").alias("cum"))
        )
        total = fs.group_by("symbol").agg(pl.col("cum").last().alias("total"))
        frames = (fs.select("symbol", "trade_date", "cum"), total)
    with _factor_cache_lock:
        _factor_cache[key] = (newest, frames[0], frames[1])
    return frames


def compute_ratio_pairs(
    df: pl.DataFrame,
    data_dir: Path | str,
    asset_type: str = "stock",
) -> pl.DataFrame:
    """为 df 中出现的去重 (symbol, 交易日) 对计算复权 ratio。

    返回 schema: symbol, _d (Date), _ratio。无因子/无事件时 _ratio 恒为 1。
    """
    if asset_type == "index" or df.is_empty() or "datetime" not in df.columns:
        return pl.DataFrame(schema={"symbol": pl.String, "_d": pl.Date, "_ratio": pl.Float64})
    fs, total = _load_factor_frames(Path(data_dir), asset_type)
    pairs = df.select(pl.col("symbol"), pl.col("datetime").dt.date().alias("_d")).unique()
    if fs.is_empty():
        return pairs.with_columns(pl.lit(1.0).alias("_ratio"))
    pairs = (
        pairs.sort(["symbol", "_d"])
        .join_asof(fs, left_on="_d", right_on="trade_date", by="symbol", strategy="backward", check_sortedness=False)
        .join(total, on="symbol", how="left")
        .with_columns(
            (pl.col("cum").fill_null(1.0) / pl.col("total").fill_null(1.0)).alias("_ratio")
        )
        .select("symbol", "_d", "_ratio")
    )
    return pairs


def apply_minute_adjustment(
    df: pl.DataFrame,
    data_dir: Path | str,
    asset_type: str = "stock",
    price_basis: str | None = None,
) -> pl.DataFrame:
    """读取时价格基准投影, 纯函数无副作用。

    `price_basis` 三态 (缺省 `None` 等价 `"auto"`):

    - `"raw"`   → 原样返回 (分时价格对外口径, 见决策文档);
    - `"adjusted"` → 强制投影成前复权价 (价格与 amount 乘 ratio, volume 不变);
    - `"auto"` / `None` → 看 `data/kline_minute/.raw_basis`: 标记存在说明分区已是
      原始口径, 原样返回; 标记不存在 (存量未迁移) 维持旧行为做投影。

    投影侧约束不变: 指数无复权概念; 因子表为空 → ratio 恒 1 原样返回 (fail-open);
    当日/无事件 ratio 全 1 短路返回原帧 (零拷贝)。
    """
    basis = "auto" if price_basis is None else price_basis
    if basis not in ("auto", "raw", "adjusted"):
        raise ValueError(f"未知 price_basis: {price_basis!r}")
    if basis == "raw" or (basis == "auto" and minute_basis_is_raw(data_dir)):
        return df
    if df.is_empty() or asset_type == "index":
        return df
    cols = [c for c in ADJUSTED_COLS if c in df.columns]
    # 无 symbol 的单标的帧 (部分实时源返回) 无法按 (symbol, date) 贴因子, 原样返回。
    if not cols or "datetime" not in df.columns or "symbol" not in df.columns:
        return df
    pairs = compute_ratio_pairs(df, data_dir, asset_type)
    if pairs.is_empty() or pairs["_ratio"].min() >= 1.0 - 1e-12:
        return df
    out = (
        df.with_columns(pl.col("datetime").dt.date().alias("_d"))
        .join(pairs, on=["symbol", "_d"], how="left")
        .with_columns([pl.col(c) * pl.col("_ratio").fill_null(1.0) for c in cols])
        .drop(["_d", "_ratio"])
    )
    return out


# ================================================================
# 存量迁移: 拉取时前复权的旧分区 → 原始口径 (日K原始收盘价锚点换算)
# ================================================================

def _daily_close_lookup(daily_dir: Path, trade_day: date) -> dict[str, float] | None:
    """读某交易日日K分区的原始收盘价 {symbol: close}。分区缺失返回 None。

    `daily_dir` 是数据根下的 `kline_daily` 目录，所以 data_dir 是它的父目录。
    走 `read_table` 而不是拼 `part.parquet`：首写落 `part-stream-{i}.parquet`
    的分区以前会被当成「分区缺失」，锚点换算整段跳过（静默，不报错）。
    """
    table = daily_dir.name
    try:
        df = read_table(
            table, trade_day, trade_day, phase="canonical",
            columns=["symbol", "close"], data_dir=daily_dir.parent,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("迁移读日K分区失败 %s date=%s: %s", table, trade_day, e)
        return None
    if df.is_empty():
        return None
    return dict(zip(df["symbol"].to_list(), df["close"].to_list(), strict=True))


def _partition_anchor_ratio(minute_df: pl.DataFrame, daily_close: dict[str, float]) -> pl.DataFrame:
    """按 (symbol) 计算锚点 k = 当日最后一根分钟 close / 日K原始 close。

    该分区单日, (symbol, date) 即 symbol。返回 schema: symbol, _k。
    k≈1 → 已是原始价; k 偏离 1 → 该 symbol 为拉取时前复权数据, 价格需除以 k。
    """
    last_close = (
        minute_df.sort("datetime")
        .group_by("symbol")
        .agg(pl.col("close").last().alias("_last"))
    )
    anchors = (
        pl.DataFrame({"symbol": list(daily_close.keys()), "_raw": list(daily_close.values())})
        .join(last_close, on="symbol", how="inner")
        .with_columns((pl.col("_last") / pl.col("_raw")).alias("_k"))
        .filter(
            pl.col("_k").is_finite()
            & (pl.col("_k") > MIN_ANCHOR_RATIO)
            & (pl.col("_k") < MAX_ANCHOR_RATIO)
        )
        .select("symbol", "_k")
    )
    return anchors


def migrate_minute_to_raw(
    data_dir: Path | str,
    write_lock: threading.Lock | None = None,
    progress_cb=None,
) -> dict:
    """把 kline_minute / kline_etf_minute 全部分区换算为原始口径, 成功后创建基准标记。

    换算法: 每 (symbol, 分区日) 的锚点 k = 最后一根分钟 close ÷ 日K原始 close;
    已是原始价的行 k≈1 不动, 前复权价除以 k 还原为原始价。amount 本就是原始值, 不动。
    幂等: 已换算分区二次运行 k≈1 全程 no-op; 全部成功才写标记, 失败可续跑。

    返回统计: partitions / converted_symbols / skipped_no_daily / failed / marked。
    """
    data_dir = Path(data_dir)
    stats = {"partitions": 0, "converted_symbols": 0, "skipped_no_daily": 0, "failed": 0, "marked": False}
    if minute_basis_is_raw(data_dir):
        stats["marked"] = True
        return stats

    jobs: list[tuple[Path, Path]] = [
        (data_dir / "kline_minute", data_dir / "kline_daily"),
        (data_dir / "kline_etf_minute", data_dir / "kline_etf_daily"),
    ]
    for minute_root, daily_root in jobs:
        if not minute_root.exists():
            continue
        # 枚举用 partition_parquets：分钟分区首写同样落 part-stream-{i}.parquet，
        # 只认 part.parquet 会让这些分区整段漏迁移（静默跳过，无日志）。
        partitions = sorted(p for p in minute_root.glob("date=*") if partition_parquets(p))
        for part_dir in partitions:
            trade_day = date.fromisoformat(part_dir.name[5:])
            stats["partitions"] += 1
            try:
                daily_close = _daily_close_lookup(daily_root, trade_day)
                if not daily_close:
                    # 无日K锚点的分区无法换算, 不算失败: 留待日K补齐后续跑
                    stats["skipped_no_daily"] += 1
                    continue
                files = partition_parquets(part_dir)
                df = pl.read_parquet(files)
                if df.is_empty() or "close" not in df.columns:
                    continue
                anchors = _partition_anchor_ratio(df, daily_close)
                conv = anchors.filter((pl.col("_k") - 1.0).abs() > 1e-9)
                if not conv.is_empty():
                    fixed = (
                        df.join(conv, on="symbol", how="left")
                        .with_columns(
                            [pl.col(c) / pl.col("_k").fill_null(1.0) for c in PRICE_COLS if c in df.columns]
                        )
                        .drop("_k")
                        .sort(["symbol", "datetime"])
                    )
                    # 多文件分区（流式落盘）换算后合并成单个 part.parquet：
                    # 写 part.parquet 再把其余 part-stream-* 删掉，语义与仓库
                    # 的「合并回 part.parquet」一致，避免同一分区里新旧口径混存。
                    part = part_dir / "part.parquet"
                    stale = [f for f in files if f != part]
                    tmp = part.with_suffix(".parquet.tmp")
                    fixed.write_parquet(tmp)
                    # 与 _write_minute_partition 共用同一把分钟分区锁；锁顺序
                    # 保持「仓库写锁 → 分钟锁」，避免与流式落盘互相等待。
                    from app.services.kline_sync import _assert_writer, _minute_write_lock

                    table = minute_root.name
                    _assert_writer(table, "minute_pipeline")

                    def _replace() -> None:
                        with _minute_write_lock(table, minute_root):
                            tmp.replace(part)
                            for extra in stale:
                                extra.unlink(missing_ok=True)

                    if write_lock is not None:
                        with write_lock:
                            _replace()
                    else:
                        _replace()
                    stats["converted_symbols"] += conv.height
            except Exception as e:
                stats["failed"] += 1
                logger.warning("分钟分区迁移失败 %s: %s", part_dir.name, e)
            if progress_cb is not None:
                progress_cb(stats)

    if stats["failed"] == 0:
        # 任一分区缺日K锚点即不下标记 (数据未真正收敛): 标记一旦存在本函数即短路,
        # 被跳过的分区 (仍是拉取时前复权) 再也换算不到, 读取时却会被复权投影第二次。
        # 空库 (无分区) 可直接切换。
        if stats["skipped_no_daily"] > 0:
            return stats
        mark_minute_basis_raw(data_dir)
        stats["marked"] = True
        logger.info(
            "分钟K已迁移为原始口径: %d 分区, 换算 %d symbol·日, 跳过 %d",
            stats["partitions"], stats["converted_symbols"], stats["skipped_no_daily"],
        )
    return stats


# =========================================================

# v5 混存定性 / 修复 (docs/plan-2026-11-13-minute-basis-fix-v5.md §3–§5)
# ================================================================
#
# 方向: 分钟存储值若为前复权价, 修复动作是**乘** P_after 回到原始价。
#   P_after(day) = ∏_{t > day} ex_factor(t) = total / cum(day)
#   daily(原始价) = minute(前复权价) × P_after
# 阈值与 `scripts/ops/classify_minute_basis_v5.py` 保持同一口径, 改这里须同步方案附录 A。

HARD_HIT_REL = 0.05        # 召回: close 偏离日K [low, high] 的相对幅度
ENVELOPE_REL = 0.005       # 逐根包络: 0.5% × daily.close
ENVELOPE_ABS = 0.011       # 逐根包络绝对下限 (低价股一个价位)
FACTOR_MIN = 0.02          # 因子显著下限 |P-1|
FACTOR_CROSS_TOL = 0.005   # P 与 daily.close/enriched.close 的交叉校验
A_MIN_ROWS = 100
A_FIRST_TIME = "09:35"
A_LAST_TIME = "14:55"
A_SPREAD_MAX = 1.015
A_ANCHOR_TOL = 0.025
B_START_TIME = "14:30"
B_MAX_ROWS = 30
B_EDGE_ROWS = 3
B_EDGE_TOL = 0.03
C_TIMES = ("09:30", "13:00")
C_MAX_ROWS = 2
C_RAW_RATIO = 0.95
C_0930_TOL = 0.04
C_1300_TOL = 0.01

_PRICE_OHLC = ("open", "high", "low", "close")


def compute_p_after_pairs(
    df: pl.DataFrame,
    data_dir: Path | str,
    asset_type: str = "stock",
) -> pl.DataFrame:
    """为 df 中出现的去重 (symbol, 交易日) 对计算 P_after。

    P_after(day) = total_factor / cum_factor(day) = ∏_{t > day} ex_factor(t),
    语义是「当日原始价 = 当日前复权价 × P_after」。返回 schema: symbol, _d, p_after。

    复用 `_load_factor_frames` (已处理路径、mtime 缓存、重复键、空表); 无因子/指数
    时 p_after 恒 1.0。`_d` 为分钟行 datetime 的日期。
    """
    empty = pl.DataFrame(schema={"symbol": pl.String, "_d": pl.Date, "p_after": pl.Float64})
    if df.is_empty() or "datetime" not in df.columns or "symbol" not in df.columns:
        return empty
    pairs = (
        df.select(pl.col("symbol"), pl.col("datetime").dt.date().alias("_d"))
        .unique()
        .sort(["symbol", "_d"])
    )
    if asset_type == "index":
        return pairs.with_columns(pl.lit(1.0).alias("p_after"))
    fs, total = _load_factor_frames(Path(data_dir), asset_type)
    if fs.is_empty():
        return pairs.with_columns(pl.lit(1.0).alias("p_after"))
    return (
        pairs.join_asof(
            fs, left_on="_d", right_on="trade_date", by="symbol",
            strategy="backward", check_sortedness=False,
        )
        .join(total, on="symbol", how="left")
        .with_columns(
            (pl.col("total").fill_null(1.0) / pl.col("cum").fill_null(1.0)).alias("p_after")
        )
        .select("symbol", "_d", "p_after")
    )


def _daily_value(daily, name: str):
    """从 Mapping / 单行 DataFrame / 行对象取日K字段; 缺失返回 None。"""
    if daily is None:
        return None
    if isinstance(daily, pl.DataFrame):
        if daily.is_empty() or name not in daily.columns:
            return None
        return daily[name][0]
    if hasattr(daily, "get"):
        try:
            return daily.get(name)
        except TypeError:  # 非 Mapping 的 get
            return None
    return getattr(daily, name, None)


def _as_float(value) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _row_dicts(m) -> list[dict]:
    """把分钟帧 / 行序列归一为按 datetime 升序的 dict 列表。"""
    if isinstance(m, pl.DataFrame):
        if m.is_empty():
            return []
        frame = m.sort("datetime") if "datetime" in m.columns else m
        return frame.to_dicts()
    rows = [dict(r) for r in m]
    if rows and all("datetime" in r for r in rows):
        rows.sort(key=lambda r: r["datetime"])
    return rows


def _time_of(row: dict) -> str:
    dt = row["datetime"]
    return dt.strftime("%H:%M") if hasattr(dt, "strftime") else str(dt)[11:16]


def classify_rows(m, daily, p: float, eps: float) -> list[str]:
    """逐根三态分类, 返回与输入同序的标签列表。

    raw_ok = low - eps <= close <= high + eps
    adj_ok = low - eps <= close * p <= high + eps
    R = raw_ok and not adj_ok   (确定原始价)
    A = adj_ok and not raw_ok   (确定前复权价, 需乘 p)
    U = raw_ok and adj_ok       (不可分辨)
    N = neither                 (噪声)
    """
    low = _as_float(_daily_value(daily, "low"))
    high = _as_float(_daily_value(daily, "high"))
    if low is None or high is None:
        return ["N"] * len(_row_dicts(m))
    labels: list[str] = []
    for row in _row_dicts(m):
        c = _as_float(row.get("close"))
        if c is None:
            labels.append("N")
            continue
        raw_ok = (low - eps) <= c <= (high + eps)
        adj_ok = (low - eps) <= (c * p) <= (high + eps)
        if raw_ok and not adj_ok:
            labels.append("R")
        elif adj_ok and not raw_ok:
            labels.append("A")
        elif raw_ok and adj_ok:
            labels.append("U")
        else:
            labels.append("N")
    return labels


def _whole_day_anchor(rows: list[dict], daily) -> tuple[float | None, float | None]:
    """整段四列锚点: kmean = mean(mo/O, mh/H, ml/L, mc/C), spread = max/min。"""
    if not rows:
        return None, None
    o = _as_float(_daily_value(daily, "open"))
    h = _as_float(_daily_value(daily, "high"))
    lo = _as_float(_daily_value(daily, "low"))
    c = _as_float(_daily_value(daily, "close"))
    if not o or not h or not lo or not c:
        return None, None
    mo = _as_float(rows[0].get("open"))
    mc = _as_float(rows[-1].get("close"))
    mh = max((_as_float(r.get("high")) or -math.inf) for r in rows)
    ml = min((_as_float(r.get("low")) or math.inf) for r in rows)
    if None in (mo, mc) or not math.isfinite(mh) or not math.isfinite(ml):
        return None, None
    ratios = [mo / o, mh / h, ml / lo, mc / c]
    if min(ratios) <= 0:
        return None, None
    return sum(ratios) / 4.0, max(ratios) / min(ratios)


def _analyze(m, daily, p) -> tuple[dict, list[dict], list[str], list[str]]:
    """内部分析: 返回 (判定记录, 升序行, 标签, 时间串)。

    判定顺序严格照 plan §4.5: 日K/因子有效性 → 因子显著 → enriched 交叉校验
    → 硬越界 → 逐根三态 → A(整段锚点) → B(尾盘后缀) → C(集合竞价)。
    """
    rows = _row_dicts(m)
    n = len(rows)
    rec: dict = {
        "class": None, "reason": None, "detail": None,
        "n_rows": n, "n_changed": 0,
        "n_R": 0, "n_A": 0, "n_U": 0, "n_N": 0,
        "kmean": None, "spread": None, "boundary_idx": None, "auction_times": [],
    }
    if n == 0:
        rec.update(reason="invalid_daily", detail="无分钟行")
        return rec, rows, [], []
    ohlc = [_as_float(_daily_value(daily, k)) for k in _PRICE_OHLC]
    if any(v is None or v <= 0 for v in ohlc):
        rec.update(reason="invalid_daily", detail="日K OHLC 缺失/非正/非有限")
        return rec, rows, [], []
    pf = _as_float(p)
    if pf is None or pf <= 0:
        rec.update(reason="invalid_factor", detail="P_after 缺失/非有限/<=0")
        return rec, rows, [], []
    if abs(pf - 1.0) < FACTOR_MIN:
        rec.update(reason="factor_too_small", detail=f"|P-1|={abs(pf - 1.0):.4f} < {FACTOR_MIN}")
        return rec, rows, [], []

    enriched_close = _as_float(_daily_value(daily, "enriched_close"))
    if enriched_close is not None:
        if enriched_close <= 0:
            rec.update(reason="factor_cross_check_failed", detail="enriched close 非正")
            return rec, rows, [], []
        p_implied = ohlc[3] / enriched_close
        if abs(pf / p_implied - 1.0) > FACTOR_CROSS_TOL:
            rec.update(
                reason="factor_cross_check_failed",
                detail=f"P={pf:.6f} 与 daily.close/enriched.close={p_implied:.6f} 偏差 > {FACTOR_CROSS_TOL}",
            )
            return rec, rows, [], []

    low, high = ohlc[2], ohlc[1]
    hard_hit = any(
        (c := _as_float(r.get("close"))) is not None
        and (c < low * (1 - HARD_HIT_REL) or c > high * (1 + HARD_HIT_REL))
        for r in rows
    )
    if not hard_hit:
        rec.update(reason="no_hard_hit", detail="无 5% 硬越界根")
        return rec, rows, [], []

    eps = max(ENVELOPE_REL * ohlc[3], ENVELOPE_ABS)
    labels = classify_rows(rows, daily, pf, eps)
    times = [_time_of(r) for r in rows]
    n_r, n_a = labels.count("R"), labels.count("A")
    rec.update(
        n_R=n_r, n_A=n_a, n_U=labels.count("U"), n_N=labels.count("N"),
        first_time=times[0], last_time=times[-1], eps=eps,
    )

    # ---- A: 整段四列锚点 + 逐根反证 ----
    kmean, spread = _whole_day_anchor(rows, daily)
    reason_a: tuple[str, str] | None = None
    if times[0] > A_FIRST_TIME:
        reason_a = ("a_incomplete_first_too_late", f"首根 {times[0]} 晚于 {A_FIRST_TIME}")
    elif times[-1] < A_LAST_TIME:
        reason_a = ("a_incomplete_last_too_early", f"末根 {times[-1]} 早于 {A_LAST_TIME}")
    elif n < A_MIN_ROWS:
        reason_a = ("pattern_not_recognized", f"整段仅 {n} 根, 不足 {A_MIN_ROWS}")
    elif spread is None or spread >= A_SPREAD_MAX:
        reason_a = ("a_spread_too_wide", f"四列 spread={spread} >= {A_SPREAD_MAX}")
    elif kmean is None or abs(kmean * pf - 1.0) > A_ANCHOR_TOL:
        reason_a = (
            "a_kmean_mismatch",
            f"kmean×P={None if kmean is None else round(kmean * pf, 4)} 偏离 1 超过 {A_ANCHOR_TOL}",
        )
    elif n_r > 0:
        reason_a = ("a_has_raw_row", f"整段含 {n_r} 根确定的原始价")
    if reason_a is None:
        rec.update(
            **{"class": "A"}, kmean=kmean, spread=spread, n_changed=n,
        )
        return rec, rows, labels, times

    # ---- B: 尾盘连续后缀, first_A 即边界 ----
    reason_b: tuple[str, str] | None = None
    first_a = labels.index("A") if n_a > 0 else None
    if first_a is not None:
        suffix = labels[first_a:]
        prefix = labels[max(0, first_a - B_EDGE_ROWS):first_a]
        if times[first_a] < B_START_TIME:
            reason_b = ("pattern_not_recognized", f"首根 A 在 {times[first_a]}, 早于 {B_START_TIME}")
        elif first_a < B_EDGE_ROWS:
            reason_b = ("b_prefix_not_raw", "边界前不足 3 根")
        elif n_a > B_MAX_ROWS:
            reason_b = ("pattern_not_recognized", f"后缀 {n_a} 根, 超过 {B_MAX_ROWS}")
        elif "R" in suffix:
            reason_b = ("b_suffix_has_raw", "边界后含确定的原始价根")
        elif not all(x == "R" for x in prefix):
            reason_b = ("b_prefix_not_raw", "边界前 3 根不全是原始价")
        elif not all(x == "A" for x in suffix[:B_EDGE_ROWS]):
            reason_b = ("b_suffix_not_adj", "边界后 3 根不全是前复权价")
        else:
            prev_close = _as_float(rows[first_a - 1].get("close"))
            cur_close = _as_float(rows[first_a].get("close"))
            if not prev_close or cur_close is None:
                reason_b = ("b_boundary_ratio_bad", "边界相邻根 close 缺失")
            elif abs((cur_close / prev_close) * pf - 1.0) > B_EDGE_TOL:
                reason_b = (
                    "b_boundary_ratio_bad",
                    f"边界比值×P={(cur_close / prev_close) * pf:.4f} 偏离 1 超过 {B_EDGE_TOL}",
                )
        if reason_b is None:
            rec.update(
                **{"class": "B"}, boundary_idx=first_a,
                boundary_time=times[first_a], n_changed=n_a,
            )
            return rec, rows, labels, times

    # ---- C: 集合竞价根 (只认 09:30 / 13:00) ----
    auction = [i for i, x in enumerate(labels) if x == "A"]
    reason_c: tuple[str, str] | None = None
    auction_times = [times[i] for i in auction]
    if auction:
        close_1130 = next(
            (_as_float(r.get("close")) for r, t in zip(rows, times, strict=True) if t == "11:30"),
            None,
        )
        if any(t not in C_TIMES for t in auction_times):
            reason_c = ("c_bad_time", "A 根不在 09:30 / 13:00")
        elif len(auction) > C_MAX_ROWS:
            reason_c = ("c_too_many", f"竞价 A 根 {len(auction)} 根, 超过 {C_MAX_ROWS}")
        elif n_r < C_RAW_RATIO * n:
            reason_c = ("pattern_not_recognized", "确定的原始价根不足 95%")
        elif rec["n_N"] > 0:
            reason_c = ("pattern_not_recognized", f"含 {rec['n_N']} 根噪声")
        elif "13:00" in auction_times and close_1130 is not None:
            c_1300 = _as_float(rows[next(i for i in auction if times[i] == "13:00")].get("close"))
            if c_1300 is None or abs(c_1300 * pf - close_1130) > max(C_1300_TOL * close_1130, 0.02):
                reason_c = ("c_guard_failed", "13:00×P 偏离 11:30 超过 1%")
        elif "09:30" in auction_times:
            c_0930 = _as_float(rows[next(i for i in auction if times[i] == "09:30")].get("close"))
            ref = ohlc[0]
            if c_0930 is None or abs(c_0930 * pf - ref) > max(C_0930_TOL * ref, 0.05):
                reason_c = ("c_guard_failed", "09:30×P 偏离日K open 超过 4%")
        if reason_c is None:
            rec.update(
                **{"class": "C"}, auction_times=auction_times, n_changed=len(auction),
            )
            return rec, rows, labels, times

    # 判不准: 按骨架成立的证据选最能解释数据的原因码 (与检测器一致)。
    c_shape = bool(auction) and all(t in C_TIMES for t in auction_times) and 1 <= len(auction) <= C_MAX_ROWS
    b_shape = first_a is not None and first_a >= B_EDGE_ROWS and times[first_a] >= B_START_TIME
    a_shape = n_a > 0 and n_r == 0
    if c_shape and reason_c is not None:
        reason, detail = reason_c
    elif b_shape and reason_b is not None:
        reason, detail = reason_b
    elif a_shape:
        reason, detail = reason_a
    else:
        reason, detail = ("pattern_not_recognized", "不满足 A/B/C 任一形态")
    rec.update(reason=reason, detail=detail, auction_times=auction_times)
    return rec, rows, labels, times


def classify_symbol_day(m, daily, p) -> dict:
    """单个 symbol·日三态定性, 返回判定记录 (契约 ChangeItem / ResidualItem 同构)。

    `class` 为 "A"/"B"/"C" 或 None; 失败时带机器可读 `reason` 与人类可读 `detail`
    (原因码枚举见 docs/contract-2026-11-13-minute-basis-v5-plan-schema.md)。

    `daily` 支持 Mapping / 单行 DataFrame / 行对象, 需含 open/high/low/close;
    可选 `enriched_close` (前复权日K close) 用于因子交叉校验, 缺省跳过该校验。

    `m` 支持 DataFrame 或行 Mapping 序列, 内部按 datetime 升序处理。
    """
    rec, rows, _labels, _times = _analyze(m, daily, p)
    if rec.get("class") is None:
        rec.pop("n_changed", None)
        rec["n_changed"] = 0
    if rec.get("class") != "A":
        rec["kmean"] = None
        rec["spread"] = None
    rec["p_after"] = _as_float(p)
    if rows:
        symbol = rows[0].get("symbol")
        if symbol is not None:
            rec["symbol"] = str(symbol)
        rec["date"] = rows[0]["datetime"].date().isoformat() if hasattr(
            rows[0]["datetime"], "date"
        ) else None
    return rec


def repair_symbol_day(m: pl.DataFrame, daily, p) -> tuple[pl.DataFrame, dict]:
    """按定性结果修复单个 symbol·日, 返回 (修复后的帧, 变更摘要)。

    - A 类: 整段 OHLC × p;
    - B 类: 从 boundary_idx 起, 仅 A 标签行 × p (U/N 不碰);
    - C 类: 仅集合竞价行 × p;
    - volume / amount 不动。

    判不准时原样返回输入帧 (不复制), 摘要 `class=None` 并带 `reason`。
    输入按 datetime 升序输出 (与迁移写盘顺序一致), 列与 dtype 保持不变。
    """
    if not isinstance(m, pl.DataFrame):
        raise TypeError("repair_symbol_day 需要 polars DataFrame")
    if m.is_empty() or "datetime" not in m.columns:
        rec, _, _, _ = _analyze(m, daily, p)
        return m, {**rec, "n_unresolved": 0}
    frame = m.sort("datetime")
    rec, rows, labels, _times = _analyze(frame, daily, p)
    pf = _as_float(p)
    cls = rec.get("class")
    summary = {**rec, "n_unresolved": 0}

    if cls is None or pf is None:
        summary["n_changed"] = 0
        return frame, summary

    cols = [c for c in _PRICE_OHLC if c in frame.columns]
    if not cols:
        summary["n_changed"] = 0
        return frame, summary

    if cls == "A":
        mask = [True] * len(rows)
    elif cls == "B":
        boundary = rec["boundary_idx"]
        mask = [i >= boundary and labels[i] == "A" for i in range(len(rows))]
        summary["n_unresolved"] = sum(
            1 for i in range(boundary, len(rows)) if labels[i] in ("U", "N")
        )
    else:  # C
        auction = {i for i, x in enumerate(labels) if x == "A"}
        mask = [i in auction for i in range(len(rows))]

    n_changed = sum(mask)
    summary["n_changed"] = n_changed
    if n_changed == 0:
        return frame, summary
    # 用行内索引列做掩码, 避免 pl.Series 与 DataFrame 的行序对齐假设。
    out = (
        frame.with_row_index("_i")
        .with_columns(
            [
                pl.when(pl.col("_i").is_in([i for i, hit in enumerate(mask) if hit]))
                .then(pl.col(c) * pf)
                .otherwise(pl.col(c))
                .alias(c)
                for c in cols
            ]
        )
        .drop("_i")
    )
    return out, summary


class MinutePriceBasisError(ValueError):
    """A saved legacy minute partition cannot be converted to exchange prices."""


def legacy_minutes_at_trade_price(df: pl.DataFrame, data_dir: Path, asset_type: str) -> pl.DataFrame:
    """Decode the old download-time basis from the completed session's close.

    Old partitions have no per-row basis stamp. Use the same independent raw
    daily close anchor as migration. A partial session has no reliable anchor.
    The original turnover amount was already in exchange yuan.
    """
    if df.is_empty() or asset_type == "index":
        return df
    daily = data_dir / ("kline_etf_daily" if asset_type == "etf" else "kline_daily")
    parts = []
    for (day,), part in df.with_columns(pl.col("datetime").dt.date().alias("_day")).partition_by(
        "_day", as_dict=True, maintain_order=True,
    ).items():
        raw_close = _daily_close_lookup(daily, day)
        if not raw_close:
            raise MinutePriceBasisError(f"{day} 缺少原始日 K，无法还原旧分钟 K 的成交价格")
        last = part.group_by("symbol").agg(pl.col("datetime").max().alias("_end"))
        if last.filter(pl.col("_end").dt.time() < wall_time(14, 59)).height:
            raise MinutePriceBasisError(f"{day} 的旧分钟 K 缺收盘锚点，请补齐该日分钟数据")
        ratios = _partition_anchor_ratio(part, raw_close)
        if ratios.height != last.height:
            raise MinutePriceBasisError(f"{day} 的旧分钟 K 缺少可靠原始价格锚点，请补齐行情")
        parts.append(part.join(ratios, on="symbol", how="left", maintain_order="left").with_columns(
            (pl.col(c) / pl.col("_k")).alias(c) for c in PRICE_COLS if c in part.columns
        ).drop("_day", "_k"))
    return pl.concat(parts)
