"""扩展数据「读取侧」原语 — 目录布局 / 分区日期 / DataFrame 装载 / ext value_map 缓存。

本模块承接原先散落在 API 层 (``app.api.ext_data`` / ``app.api.screener``) 的扩展表
读取辅助函数群, 上移到服务层, 以消除 service→api 的层次倒挂 (quote_service / kline
等服务与 API 曾反向 ``from app.api.screener import _load_ext_value_maps``)。

读取侧原语以 HTTPException 承载 400 语义: 非法日期等入参错误直接
``raise HTTPException(400, ...)``, 与搬迁前的行为逐字一致 (测试零改)。

机械搬运, 不重命名: 保留原函数名 (含前导下划线), api 侧以一行式 re-export 兼容。
"""
from __future__ import annotations

import glob
import logging
import math
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import polars as pl
from fastapi import HTTPException

from app.db_safe import is_valid_ext_ident, quote_ident
from app.market_time import CN_TZ
from app.services.ext_data import ExtConfig, ExtConfigStore

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 目录布局 / 分区路径 (原 app.api.ext_data)
# ---------------------------------------------------------------------------

def _ext_data_dir(config: ExtConfig, data_dir: Path) -> Path:
    """返回扩展数据的数据目录。

    - snapshot: data/ext_data/{id}/（part.parquet 与 config.json 同级）
    - timeseries: data/ext_data/{id}/timeseries/
    """
    cfg_dir = data_dir / "ext_data" / config.id
    if config.mode == "timeseries":
        return cfg_dir / "timeseries"
    return cfg_dir


def _parquet_glob(config: ExtConfig, data_dir: Path) -> str:
    """返回该扩展配置下所有 parquet 文件的 glob 模式。

    snapshot: 'data/ext_data/{id}/*.parquet'（只有 part.parquet）
    timeseries: 'data/ext_data/{id}/timeseries/**/*.parquet'
    """
    cfg_dir = data_dir / "ext_data" / config.id
    if config.mode == "snapshot":
        return str(cfg_dir / "*.parquet")
    return str(cfg_dir / "timeseries" / "**" / "*.parquet")


def _partition_date(raw: str) -> str:
    """把 `date` 入参规范成 `YYYY-MM-DD` 分区名。

    这个值直接拼进分区目录名 (`timeseries/date=<value>`), 所以非法值不只是格式问题:
    `date=x/../../../../kline_daily` 会让读取路径离开 `ext_data/<id>/timeseries/`。
    同一文件的 `/sync`、`/ingest`、`/backfill` 都先 `date.fromisoformat` 再用, 只有
    `/rows` 和 `/dimension-members` 走的这条路把原始字符串直接拼进了路径。
    """
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as e:
        raise HTTPException(400, f"日期格式错误: {raw}") from e


def _read_ext_dataframe(
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[pl.DataFrame, str | None]:
    """读取扩展表数据。

    - snapshot: 当前快照 (不支持日期范围)。
    - timeseries + snapshot_date: 单日分区 (历史行为)。
    - timeseries + start_date/end_date (可只给一端): 范围内全部分区 concat,
      active_date 返回 "首..末"。date 与范围同时给出时 date 优先。
    """
    cfg_dir = data_dir / "ext_data" / config.id

    if config.mode == "snapshot":
        if start_date or end_date:
            raise HTTPException(400, "快照模式无历史分区, 不支持日期范围查询")
        path = cfg_dir / "part.parquet"
        if not path.exists():
            return pl.DataFrame(), None
        return pl.read_parquet(path), _latest_sync_date(config, data_dir)

    base = cfg_dir / "timeseries"
    if not base.exists():
        return pl.DataFrame(), None

    if snapshot_date:
        day = _partition_date(snapshot_date)
        path = base / f"date={day}" / "part.parquet"
        if not path.exists():
            return pl.DataFrame(), day
        return pl.read_parquet(path), day

    partitions = sorted(
        d for d in base.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").exists()
    )
    if not partitions:
        return pl.DataFrame(), None

    if start_date or end_date:
        lo = _partition_date(start_date) if start_date else None
        hi = _partition_date(end_date) if end_date else None
        if lo and hi and lo > hi:
            raise HTTPException(400, f"start_date {lo} 晚于 end_date {hi}")
        # ISO 日期字符串字典序 == 时间序, 分区名直接比较
        selected = [
            d for d in partitions
            if (not lo or d.name[5:] >= lo) and (not hi or d.name[5:] <= hi)
        ]
        if not selected:
            return pl.DataFrame(), None
        # 每分区补行级日期列 (分区名): 表自带 date 列则用 data_date, 两者都有不再加。
        # 没有它, 范围合并后消费方无法区分行来自哪一天。
        frames = []
        for d in selected:
            f = pl.read_parquet(d / "part.parquet")
            day = d.name[5:]
            if "date" not in f.columns:
                f = f.with_columns(pl.lit(day).alias("date"))
            elif "data_date" not in f.columns:
                f = f.with_columns(pl.lit(day).alias("data_date"))
            frames.append(f)
        # diagonal: 各分区 schema 可能不一致 (配置中途加字段 → 早期分区少列),
        # 缺列自动补 null 并取超类型; 单分区时无需 concat
        df = pl.concat(frames, how="diagonal") if len(frames) > 1 else frames[0]
        return df, f"{selected[0].name[5:]}..{selected[-1].name[5:]}"

    latest = partitions[-1]
    latest_date = latest.name[5:]
    return pl.read_parquet(latest / "part.parquet"), latest_date


def _latest_sync_date(config: ExtConfig, data_dir: Path) -> str | None:
    """扫描数据文件，返回该扩展配置的最新同步时间（北京墙钟, 含时分秒）。

    - snapshot: 直接取 ext_data/{id}/part.parquet 的 mtime
    - timeseries: 扫描 ext_data/{id}/timeseries/date=xxx 分区目录

    用北京时间而非宿主机时钟: 前端 ExtDataStatCard 原样展示这串裸时间,
    容器默认 UTC 时会比同一页拉取面板里的 pull.last_run(带时区 ISO,
    浏览器按本地时区渲染)整整差一个时区。
    """
    from datetime import datetime

    if config.mode == "snapshot":
        # 快照: part.parquet 与 config.json 同级
        p = data_dir / "ext_data" / config.id / "part.parquet"
        if p.exists():
            ts = datetime.fromtimestamp(p.stat().st_mtime, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
            return ts
        # 兼容旧路径
        old = data_dir / "instruments_ext"
        if old.exists():
            return _latest_sync_from_partitions(old)
        return None

    # 时序: 扫描 timeseries/date=xxx
    base = _ext_data_dir(config, data_dir)
    if not base.exists():
        # 兼容旧路径
        base = data_dir / "kline_ext"
    if not base.exists():
        return None
    return _latest_sync_from_partitions(base)


def _latest_sync_from_partitions(base: Path) -> str | None:
    """从 date=xxx 分区目录中找到最新分区的修改时间 (北京墙钟)。"""
    from datetime import datetime
    latest_ts: float = 0
    latest_date: str | None = None
    for d in base.iterdir():
        if d.is_dir() and d.name.startswith("date="):
            for f in d.glob("*.parquet"):
                mtime = f.stat().st_mtime
                if mtime > latest_ts:
                    latest_ts = mtime
                    latest_date = d.name[5:]
    if latest_date and latest_ts > 0:
        ts = datetime.fromtimestamp(latest_ts, tz=CN_TZ).strftime("%H:%M:%S")
        return f"{latest_date} {ts}"
    return latest_date


def _date_range(config: ExtConfig, data_dir: Path) -> list[str] | None:
    """返回时序型扩展数据的日期范围 [最早, 最新]。"""
    if config.mode != "timeseries":
        return None
    base = _ext_data_dir(config, data_dir)
    if not base.exists():
        # 兼容旧路径
        base = data_dir / "kline_ext"
    if not base.exists():
        return None
    dates: list[str] = []
    for d in base.iterdir():
        if d.is_dir() and d.name.startswith("date="):
            dates.append(d.name[5:])
    if len(dates) < 1:
        return None
    dates.sort()
    return [dates[0], dates[-1]]


# ---------------------------------------------------------------------------
# ext 列 value_map 缓存 / 解析 (原 app.api.screener)
# ---------------------------------------------------------------------------

def _safe_ext_value(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


# ── 扩展列 value_map 缓存 ────────────────────────────────────────────
# 每次请求 _load_ext_value_maps 都会重新从磁盘读 ext parquet 并重建 {symbol: value}。
# 用底层 parquet 文件的 (路径, mtime) 签名做 memoize: 文件未变则复用上次的 map,
# parquet 被重写 (mtime 变化) 时自动失效重算。仅缓存基于 config 的快照/时序路径,
# 无 config 的 DuckDB view 回退路径不缓存 (少见)。
_ext_value_map_cache: dict[tuple[str, str, str], tuple[Any, dict[str, Any]]] = {}


def _ext_parquet_signature(cfg, data_dir) -> Optional[tuple]:
    """该扩展配置底层 parquet 文件的 (路径, mtime) 签名; 出错返回 None (禁用缓存)。"""
    try:
        pattern = _parquet_glob(cfg, data_dir)
        files = sorted(glob.glob(pattern, recursive=True))
        if not files:
            return None
        return tuple((f, os.path.getmtime(f)) for f in files)
    except Exception:  # noqa: BLE001
        return None


def _load_ext_value_maps(
    repo, ext_columns: Optional[str], as_of: Optional[str] = None
) -> dict[str, dict[str, Any]]:
    """按请求加载扩展列，返回 {输出列名: {symbol: value}}。

    策略结果缓存是共享文件，不能被不同 ext_columns 组合污染；因此扩展列只在
    返回前通过该投影映射追加到结果副本中。

    as_of 给定时, timeseries 扩展表按该日期的分区取值 —— 与策略结果同日,
    保证「结果里展示的扩展值(如人气)」与「策略过滤时实际使用的值」同一口径;
    该日期无分区 (扩展表上线前的历史日期等) 时回退最新分区。
    as_of=None 维持"当前值"语义 (自选/个股详情/告警等实时场景), 取最新分区。

    基于 config 的路径按 parquet 文件 mtime 签名 memoize, 文件未变时跳过磁盘重读。
    """
    ext_specs = _parse_ext_columns(ext_columns) if ext_columns else []
    if not ext_specs:
        return {}

    db = repo.store.db
    data_dir = repo.store.data_dir
    ext_store = ExtConfigStore(data_dir)
    configs = {c.id: c for c in ext_store.load_all()}
    value_maps: dict[str, dict[str, Any]] = {}
    want_date = str(as_of) if as_of else None

    for config_id, field_name in ext_specs:
        out_col = f"{config_id}__{field_name}"
        cfg = configs.get(config_id)
        cache_key = (config_id, field_name, want_date or "")
        sig = _ext_parquet_signature(cfg, data_dir) if cfg else None
        try:
            if cfg:
                # 命中缓存 (文件签名一致) → 复用, 免去磁盘重读
                cached = _ext_value_map_cache.get(cache_key)
                if cached is not None and sig is not None and cached[0] == sig:
                    value_maps[out_col] = cached[1]
                    continue
                if want_date and cfg.mode == "timeseries":
                    # 与结果同日的历史分区: 展示口径 == 过滤口径
                    ext_df, _ = _read_ext_dataframe(cfg, data_dir, snapshot_date=want_date)
                    if ext_df.is_empty():
                        # 该日期无分区 → 回退最新, 避免整列空白
                        ext_df, _ = _read_ext_dataframe(cfg, data_dir)
                else:
                    # 时序扩展表默认只取最新分区，避免历史分区把同一 symbol JOIN 放大。
                    ext_df, _ = _read_ext_dataframe(cfg, data_dir)
            else:
                view_name = f"ext_{config_id}"
                ext_df = pl.from_arrow(db.query(
                    f"SELECT symbol, {quote_ident(field_name)} FROM {view_name}"
                ).arrow())

            if (
                ext_df.is_empty()
                or "symbol" not in ext_df.columns
                or field_name not in ext_df.columns
            ):
                continue

            ext_df = ext_df.select(["symbol", field_name]).unique(subset=["symbol"], keep="last")
            vmap = {
                str(row["symbol"]): _safe_ext_value(row.get(field_name))
                for row in ext_df.to_dicts()
                if row.get("symbol")
            }
            value_maps[out_col] = vmap
            if cfg and sig is not None:
                _ext_value_map_cache[cache_key] = (sig, vmap)
        except Exception as e:  # noqa: BLE001
            logger.debug("screener ext column join skipped for %s.%s: %s", config_id, field_name, e)

    return value_maps


def _parse_ext_columns(ext_columns: str) -> list[tuple[str, str]]:
    """解析 'config_id1.field1,config_id2.field2' 为 [(config_id, field_name), ...]。"""
    result = []
    for part in ext_columns.split(","):
        part = part.strip()
        if "." not in part:
            continue
        config_id, field_name = part.split(".", 1)
        config_id = config_id.strip()
        field_name = field_name.strip()
        if not config_id or not field_name:
            continue
        if not is_valid_ext_ident(config_id) or "\x00" in field_name:
            continue
        result.append((config_id, field_name))
    return result
