"""指数类别 (bond / equity) 判定 —— AxData bond 名单的唯一读取点。

为什么单独一层
--------------
`instruments_index.asset_type` 过去一律写 "index"（见 `index_sync` 的
`pl.lit("index")`），无法回答「这是债券指数还是股票指数」。数据完整性校验
需要这个信息：axdata 的债券指数 `vol_unit` 为 null，`norm_vol` 退化成 null，
成交量恒判缺失，会让 `compute_regime` 永远卡在 2026-11-20。

因此约定 `asset_type` 落 `bond` / `equity` 真值，这里集中读取 axdata
`index_basic_exchange` 的 bond 代码集合：

- `for_probe=True` 短超时（2s），本机 127.0.0.1:8666 不可达时立即失败；
- **软失败**：任何异常只记 warning、返回空集（下限行为 = 全按 equity，校验
  退回严格），绝不向调用方抛异常；
- 进程内 TTL 缓存（默认 1h），避免自检/管道热路径反复探测；
- `invalidate_cache()` 供测试与显式刷新使用。

本模块不 import `app.api`，只依赖 `app.plugins.axdata.client`。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable

import polars as pl

logger = logging.getLogger(__name__)

__all__ = ["bond_symbols", "invalidate_cache", "apply_asset_type"]

# 缓存 TTL: 指数类别不常变，1h 足以摊薄自检/管道的探测开销。
TTL_S = 3600.0

# (fetched_at, symbols)；fetched_at 为 time.monotonic() 时间点。
_CACHE: tuple[float, frozenset[str]] = (0.0, frozenset())


def _fetch_bond_symbols() -> frozenset[str]:
    """从 axdata 读 asset_type=bond 的 instrument_id 集合；异常软失败返回空集。"""
    from app.plugins.axdata.client import build_client

    client = None
    try:
        client = build_client(for_probe=True)
        rows, _count = client.query(
            "index_basic_exchange",
            fields=["instrument_id"],
            filters={"asset_type": "bond"},
            limit=None,
        )
        symbols = {
            str(row.get("instrument_id")).strip()
            for row in rows
            if row.get("instrument_id") and str(row.get("instrument_id")).strip()
        }
        return frozenset(symbols)
    except Exception as exc:  # noqa: BLE001 — 软失败, 不能阻断自检/管道
        logger.warning("读取 AxData 指数 bond 名单失败, 本轮按全 equity 处理: %s", exc)
        return frozenset()
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass


def bond_symbols(force: bool = False) -> frozenset[str]:
    """返回 axdata 判为 bond 的指数代码集合（TTL 缓存，软失败为空集）。"""
    global _CACHE
    fetched_at, symbols = _CACHE
    if not force and fetched_at and (time.monotonic() - fetched_at) < TTL_S:
        return symbols
    symbols = _fetch_bond_symbols()
    _CACHE = (time.monotonic(), symbols)
    return symbols


def invalidate_cache() -> None:
    """清空缓存，下次 `bond_symbols()` 强制重查。"""
    global _CACHE
    _CACHE = (0.0, frozenset())


def apply_asset_type(
    frame: pl.DataFrame,
    bonds: Iterable[str] | None = None,
) -> pl.DataFrame:
    """按 bond 名单把 asset_type 统一写成 bond / equity（不增删行）。

    `bonds` 为 None 时走 `bond_symbols()`；名单为空（含软失败）时整列 equity，
    保持保守方向（校验不豁免）。
    """
    if frame.is_empty() or "symbol" not in frame.columns:
        return frame
    names = frozenset(bonds if bonds is not None else bond_symbols())
    if not names:
        return frame.with_columns(pl.lit("equity").alias("asset_type"))
    return frame.with_columns(
        pl.when(pl.col("symbol").cast(pl.String).is_in(sorted(names)))
        .then(pl.lit("bond"))
        .otherwise(pl.lit("equity"))
        .alias("asset_type")
    )
