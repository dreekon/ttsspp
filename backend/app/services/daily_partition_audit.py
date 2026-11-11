"""日K 分区「静默丢品种」审计 + 写后自检。

## 为什么需要这个

2026-11-04 的真实事故: `kline_etf_daily/date=2026-11-04` 最终只有 2109 行、**没有
`source` 列**, 而上一个交易日 2176 行、带 `source`。逐只比对, 该日少了 87 只 ——
全是 REITs(50x SH) 与 LOF/老封基(16x/18x SZ) —— 同时又多出 20 只上一日没有的。
多出来的 20 只在更早的任何分区里都查不到, 所以既不是换源也不是复权改写, 是
**当日分区被一份残缺帧整块替换**了(写出时 `来源列消失` 正是"整分区覆写"的指纹:
merge-upsert 会把 schema 对角合并, 不会丢列)。

缺陷的实质不是"哪个源覆盖了哪个源", 而是 **写入路径没有容量守卫**:
`append_*_daily` 走 merge-upsert (只增不减, 安全); 但任何整分区替换
(`_write_daily_partition` 的原子写) 只要进来的帧比现存分区少, 就直接把更全的
版本换掉了, 而且**不留任何痕迹** —— `pipeline_state` 的 `core_ready` 只看
股票 `kline_daily_enriched` 的行数覆盖率, 不看 ETF 分区、不看品种差集、不看 source 列,
所以 11-04 那份 2109 行的分区至今仍被判为「就绪」。

## 本模块提供什么

- `audit_daily_partitions()`: 只读扫描, 逐日比对「当日品种 ⊂ 前一交易日品种」,
  输出丢失/新增品种与 source 列状态。可离线跑、可当测试基线。
- `partition_regression()`: 写前守卫用的纯函数 —— 拿"现存分区"与"即将写入的帧"
  比对, 缺品种超过容差就返回问题描述, 调用方据此拒绝整分区替换。

判定为「停牌/退市等正常缺席」的口径必须显式写出来, 否则守卫会误报:
按**市值/规模筛不出**这些表没有的字段, 因此这里只用「相对前一交易日的品种差集」
+ 容差(绝对 3 只与盘子 1% 取大), 超过才报。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from app.tickflow.repository import partition_parquets

logger = logging.getLogger(__name__)

# 允许的"品种减少"绝对数量。同一交易日两源并存时, 极少数标的可能因停牌/退市
# 只在其中一个源里出现, 3 只以内视为噪声; 11-04 事故是 87 只, 远超此值。
SYMBOL_LOSS_TOLERANCE = 3
# 大盘子下绝对容差太紧: 5570 只股票里 4 只停牌(0.07%)就会误报"丢品种"。
# 自动检查用 max(绝对容差, 前一日品种数 × 1%)；11-04 的 87/2176≈4% 仍能抓到。
SYMBOL_LOSS_RATIO_TOLERANCE = 0.01


def symbol_loss_tolerance(prev_rows: int) -> int:
    """允许的品种减少量: 绝对 3 只与前一交易日 1% 取大。"""
    return max(SYMBOL_LOSS_TOLERANCE, int(prev_rows * SYMBOL_LOSS_RATIO_TOLERANCE))


def _effective_tolerance(prev_rows: int, tolerance: int | None) -> int:
    return tolerance if tolerance is not None else symbol_loss_tolerance(prev_rows)

# 表 → 该表按日分区所在目录名
# 只有这几张表的设计里带 source 列(区分官方源与兜底源); kline_daily / kline_index_daily
# 本来就没有 —— 对它们报"缺 source 列"是噪音, 会把真问题淹掉。
SOURCE_TRACKED_TABLES = frozenset({"kline_etf_daily"})

DAILY_TABLES = ("kline_daily", "kline_etf_daily", "kline_index_daily")


@dataclass
class DayDiff:
    """单日分区相对前一交易日的品种差集。"""

    table: str
    day: str
    rows: int
    prev_day: str | None
    prev_rows: int
    lost: list[str] = field(default_factory=list)
    gained: list[str] = field(default_factory=list)
    has_source_col: bool = True

    @property
    def lost_ratio(self) -> float:
        base = self.prev_rows or 0
        return (len(self.lost) / base) if base else 0.0

    def as_dict(self) -> dict:
        return {
            "table": self.table,
            "day": self.day,
            "rows": self.rows,
            "prev_day": self.prev_day,
            "prev_rows": self.prev_rows,
            "lost": len(self.lost),
            "lost_symbols": self.lost[:20],
            "gained": len(self.gained),
            "has_source_col": self.has_source_col,
        }


def _partition_files(data_dir: Path, table: str, day: str) -> list[Path]:
    """单日分区的全部数据文件 (兼容流式落盘命名)。

    只认 `part.parquet` 会把「首次写入仍是 part-stream-{i}.parquet」的分区
    当成空分区: 2026-11-10 的 `kline_daily` 正是这种布局, 审计读到 0 行后
    误报「较前一交易日少 5573 只」, 进而把 enriched 缓存整晚钉在 fail-closed
    (接口 409)。仓库其余读取点已统一走 `partition_parquets`, 审计侧同口径。
    """
    return partition_parquets(Path(data_dir) / table / f"date={day}")


def list_partition_days(data_dir: Path, table: str) -> list[str]:
    """某表已落盘分区的日期列表(升序)。"""
    base = Path(data_dir) / table
    if not base.exists():
        return []
    return sorted(p.name.split("=", 1)[1] for p in base.glob("date=*") if p.is_dir())


def partition_symbols(path: Path | list[Path]) -> tuple[list[str], bool]:
    """读单个分区的 (symbol 列表, 是否有 source 列)。

    path 可以是分区目录内的单个文件, 也可以是多文件列表 (流式落盘)。
    分区不存在或读不动 → ([], False)。只读 symbol 列, 大分区也很快。
    """
    files = [path] if isinstance(path, Path) else list(path)
    files = [p for p in files if p.exists()]
    if not files:
        return [], False
    try:
        df = pl.read_parquet(files)
    except Exception as e:  # noqa: BLE001 — 审计不能因为单个坏分区中断
        logger.warning("审计读取失败 %s: %s", files, e)
        return [], False
    if "symbol" not in df.columns:
        return [], "source" in df.columns
    return df["symbol"].cast(pl.Utf8).to_list(), "source" in df.columns


def diff_day(data_dir: Path, table: str, day: str, prev_day: str | None) -> DayDiff:
    """当日分区 vs 前一交易日分区的品种差集。"""
    cur, cur_has_src = partition_symbols(_partition_files(data_dir, table, day))
    if prev_day is None:
        return DayDiff(table=table, day=day, rows=len(cur), prev_day=None,
                       prev_rows=0, has_source_col=cur_has_src)
    prev, _ = partition_symbols(_partition_files(data_dir, table, prev_day))
    cur_set, prev_set = set(cur), set(prev)
    return DayDiff(
        table=table,
        day=day,
        rows=len(cur),
        prev_day=prev_day,
        prev_rows=len(prev),
        lost=sorted(prev_set - cur_set),
        gained=sorted(cur_set - prev_set),
        has_source_col=cur_has_src,
    )


def audit_daily_partitions(
    data_dir: Path,
    tables: tuple[str, ...] = DAILY_TABLES,
    *,
    last: int | None = None,
    tolerance: int | None = None,
) -> list[DayDiff]:
    """逐日审计各日K表的品种丢失情况。

    `last` 非空时只审最近 N 个交易日。返回**所有**日期的差集(不只问题日),
    由调用方按 `is_regression()` 过滤 —— 这样调用方还能拿到"正常缩水"作对照。
    """
    out: list[DayDiff] = []
    for table in tables:
        days = list_partition_days(data_dir, table)
        if last is not None:
            days = days[-last:]
        prev_day: str | None = None
        # 最近 N 天时, 第一天的前一交易日也要取到, 否则首日永远是"无对比"
        if last is not None:
            all_days = list_partition_days(data_dir, table)
            if len(all_days) > len(days):
                prev_day = all_days[-len(days) - 1]
        for day in days:
            d = diff_day(data_dir, table, day, prev_day)
            d.prev_day = prev_day
            out.append(d)
            prev_day = day
    return out


def is_regression(diff: DayDiff, tolerance: int | None = None) -> bool:
    """这份差集算不算"静默丢品种"。"""
    return len(diff.lost) > _effective_tolerance(diff.prev_rows, tolerance)


def partition_regression(
    existing: pl.DataFrame,
    incoming: pl.DataFrame,
    *,
    tolerance: int | None = None,
) -> str | None:
    """写前守卫: 整分区替换是否会让该分区丢掉品种。

    只在"整分区替换"路径上调用 —— merge-upsert 天然不会丢品种, 不需要守。
    返回 None 表示安全; 返回字符串表示描述问题(调用方据此跳过覆写并告警)。
    """
    if existing.is_empty():
        return None
    if incoming.is_empty():
        # 空帧替整个分区 = 全丢, 这是最坏的一种覆盖, 不能当"没变化"放行。
        return f"待写入帧为空, 若执行将清空 {existing.height} 行分区"
    if "symbol" not in existing.columns or "symbol" not in incoming.columns:
        return None
    kept = set(incoming["symbol"].cast(pl.Utf8).to_list())
    lost = sorted(set(existing["symbol"].cast(pl.Utf8).to_list()) - kept)
    limit = _effective_tolerance(existing.height, tolerance)
    if len(lost) > limit:
        return (
            f"整分区替换将丢失 {len(lost)} 只品种 (现有 {existing.height} 行 → "
            f"新帧 {incoming.height} 行, 容差 {limit}; 样例 {lost[:10]})"
        )
    return None


def format_audit(diffs: list[DayDiff], tolerance: int | None = None) -> str:
    """把审计结果格式化成可贴日志/终端的多行文本。

    每个异常日单独起一行写**原因**(丢了多少只 / source 列在不在), 只打一行
    汇总表的话, 看日志的人还得回去数数才知道哪条判据挂了。
    """
    lines = [
        f"{'table':22} {'day':12} {'rows':>6} {'prev':>6} {'lost':>5} {'gained':>6} {'src':>6}  verdict"
    ]
    notes: list[str] = []
    for d in diffs:
        limit = _effective_tolerance(d.prev_rows, tolerance)
        regression = is_regression(d, limit)
        lines.append(
            f"{d.table:22} {d.day:12} {d.rows:6} {d.prev_rows:6} "
            f"{len(d.lost):5} {len(d.gained):6} {str(d.has_source_col):>6}  "
            f"{'REGRESSION' if regression else 'ok'}"
        )
        if regression:
            notes.append(
                f"  {d.table} {d.day}: 较 {d.prev_day} 减少 {len(d.lost)} 只品种 "
                f"({d.prev_rows} → {d.rows} 行, 容差 {limit}); "
                f"样例 {', '.join(d.lost[:8])}"
            )
        expect_src = d.table in SOURCE_TRACKED_TABLES
        if expect_src and not d.has_source_col:
            notes.append(
                f"  {d.table} {d.day}: 分区没有 source 列 —— 该日只有官方源写过, "
                "兜底源(gtimg)的品种不在里面"
            )
    return "\n".join(lines + notes)
