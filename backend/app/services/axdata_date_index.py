#!/usr/bin/env python3
"""AxData 日期索引 (date -> [ts_code]) —— 旧 LGDB 日期索引的替代实现。

为什么可以直接读、不需要缓存
----------------------------
LGDB 侧要拿「全表有哪些 (code, date)」只能拉 `cmd=keys&t=日k`（1998 万 key /
约 200MB JSON / 14~36s），所以旧实现必须落一份 `data/.cache/lgdb_daily_index.json`
快照，再用 mtime 判过期。而 AxData 的 `daily` 本来就是**按年分区**的 parquet：

    {data_root}/core/table=daily/parquet/{YYYY}/part.parquet

只读 `ts_code` / `trade_date` 两列做一次聚合就是索引本身，单分区毫秒级、全量
秒级。因此本模块**刻意不写任何缓存文件** —— 缓存不会更快，只会引入「缓存比
分区旧」的一致性问题（旧实现 2026-10-26~10-30 的 4 天断更、11-03/11-04 的
「索引永远缺当日键」都是缓存过期判据造成的）。

与旧实现的口径差异（切换消费者时必须知道）
------------------------------------------
1. **值带交易所后缀**：本模块返回 AxData 的 `ts_code`（`000001.SZ`），而
   旧 LGDB 实现返回键里的裸码（`000001`）。下游若按裸码请求，先过
   `symbol_codec.bare_code()`；若按 symbol 使用则直接可用。
2. 日期键同为 `YYYYMMDD` 字符串（源端分区内就是该格式，这里只做防御性归一）。
3. **没有过期判定**：每次调用都读分区，天然与磁盘一致。
4. **不抛异常**：分区缺失/读取失败一律返回空 dict + WARNING。这与旧实现
   「不炸管道」的约定一致 —— ext 回补属 Step 2.4，明确不允许阻断管道。
"""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

# 索引只需两列；`daily` 宽表有 25 列，显式投影能把单分区读取压到 10ms 量级。
INDEX_COLUMNS: tuple[str, ...] = ("ts_code", "trade_date")


def partition_path(data_root: Path | str, year: int) -> Path:
    """`daily` 某年分区路径。`data_root` 是 AxData 数据根（含 `core/` 的那一层）。"""
    return Path(data_root) / "core" / "table=daily" / "parquet" / str(year) / "part.parquet"


def _normalize_trade_date(value: str | None) -> str | None:
    """`"20261113"` / `"2026-11-13"` → `"20261113"`；无法判定返回 None（不猜）。"""
    if value is None:
        return None
    digits = str(value).strip().replace("-", "")
    return digits if len(digits) == 8 and digits.isdigit() else None


def _scan_partition(path: Path, trade_date: str | None) -> pl.LazyFrame | None:
    """惰性打开单年分区。缺失返回 None 并告警 —— 调用方决定是跳过还是空手。

    `trade_date` 交给 polars 下推：单日查询只解出命中的 row group。实测
    2026 分区（156 万行）单日取数端到端 8~17ms，年分区全量约 250ms。
    """
    if not path.is_file():
        logger.warning("axdata 日期索引: 分区不存在 %s", path)
        return None
    lf = pl.scan_parquet(path).select(list(INDEX_COLUMNS))
    if trade_date is not None:
        lf = lf.filter(pl.col("trade_date") == trade_date)
    return lf


def _aggregate(lf: pl.LazyFrame) -> dict[str, list[str]]:
    """`(ts_code, trade_date)` → `{trade_date: [ts_code, ...]}`（日期升序、代码升序）。"""
    try:
        grouped = (
            lf.drop_nulls()
            .with_columns(pl.col("trade_date").cast(pl.String).str.replace_all("-", ""))
            .group_by("trade_date")
            .agg(pl.col("ts_code").unique().sort())
            .sort("trade_date")
            .collect()
        )
    except Exception as e:  # noqa: BLE001 — 索引失败一律降级, 不向上抛
        logger.warning("axdata 日期索引: 聚合失败: %r", e)
        return {}
    return {row[0]: row[1] for row in grouped.iter_rows()}


def load_date_index(
    data_root: Path,
    *,
    year: int | None = None,
    trade_date: str | None = None,
) -> dict[str, list[str]]:
    """返回 `{trade_date: [ts_code, ...]}`。

    参数
    ----
    data_root  : AxData 数据根，形如 `/Users/admin/projects/axdata/data`。
    year       : 只读该年份分区；None = 读全部年份（20M 行，秒级，慎用）。
    trade_date : 只返回该日（`YYYYMMDD` 或 `YYYY-MM-DD`）。给了它而没给 `year`
                 时，按日期自动推出年份，只读一个分区 —— 最快路径。

    返回
    ----
    空 dict 表示「没有可用数据」（分区缺失 / 读取失败 / 该日无行），**不抛异常**。
    调用方应把它当作「本日无标的可补」处理并自行告警，而不是当成错误吞掉。
    """
    if trade_date is not None:
        wanted = _normalize_trade_date(trade_date)
        if wanted is None:
            logger.warning("axdata 日期索引: 无法解析 trade_date=%r, 返回空索引", trade_date)
            return {}
        # 给了具体日期却没给年份时按日期推年，只读一个分区 —— 最快路径。
        if year is None:
            year = int(wanted[:4])

    if year is not None:
        years: list[int] = [year]
    else:
        # 全量：目录名即年份。不用 glob 拼字符串，避免把非年份目录读进来。
        root = Path(data_root) / "core" / "table=daily" / "parquet"
        try:
            years = sorted(
                int(child.name) for child in root.iterdir() if child.is_dir() and child.name.isdigit()
            )
        except OSError as e:  # 目录不可读同样降级
            logger.warning("axdata 日期索引: 无法列出分区目录 %s: %r", root, e)
            return {}
        if not years:
            logger.warning("axdata 日期索引: %s 下没有任何年份分区", root)
            return {}

    wanted = _normalize_trade_date(trade_date) if trade_date is not None else None
    frames: list[pl.LazyFrame] = []
    for y in years:
        lf = _scan_partition(partition_path(data_root, y), wanted)
        if lf is not None:
            frames.append(lf)

    if not frames:
        logger.warning("axdata 日期索引: 年份 %s 无可用分区数据, 返回空索引", years)
        return {}

    index = _aggregate(pl.concat(frames, how="vertical_relaxed"))
    if wanted is not None:
        codes = index.get(wanted, [])
        return {wanted: codes} if codes else {}
    return index


def resolve_data_root() -> Path:
    """AxData 数据根（含 `core/` 的那一层）。

    AxData 与 TSP 同机部署（`plugins.axdata.client` 默认打 `127.0.0.1:8666`），
    数据根默认 `~/projects/axdata/data`，可用 `AXDATA_DATA_ROOT` 覆盖。
    """
    env = os.environ.get("AXDATA_DATA_ROOT")
    return Path(env) if env else Path.home() / "projects" / "axdata" / "data"


def main(argv: list[str] | None = None) -> int:
    """CLI：打印索引概况，供运维核对分区与日期覆盖。

        python -m app.services.axdata_date_index                    # 全量概况
        python -m app.services.axdata_date_index --year 2026
        python -m app.services.axdata_date_index --trade-date 20261113
    """
    parser = argparse.ArgumentParser(description="AxData 日期索引（date -> [ts_code]）")
    parser.add_argument("--data-root", type=Path, default=None, help="AxData 数据根（默认 ~/projects/axdata/data）")
    parser.add_argument("--year", type=int, default=None, help="只读该年份分区")
    parser.add_argument("--trade-date", default=None, help="只取该日（YYYYMMDD 或 YYYY-MM-DD）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")

    root = args.data_root or resolve_data_root()
    print(f"data_root = {root}")
    index = load_date_index(root, year=args.year, trade_date=args.trade_date)
    if not index:
        print("索引为空（分区缺失 / 读取失败 / 该日无行）")
        return 1
    total = sum(len(codes) for codes in index.values())
    print(f"{len(index):,} 天 / {total:,} 条 (代码按日去重), 范围 {min(index)} ~ {max(index)}")
    for day in sorted(index)[-3:]:
        print(f"  {day}: {len(index[day]):,} 只  样例 {index[day][:5]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
