"""标的维表同步服务。

盘前 9:10 调用 tf.exchanges.get_instruments("SH"/"SZ"/"BJ", type="stock")
获取全量标的元数据，flatten ext 字段，写入 instruments.parquet。

Starter+ 盘后可用 quotes.get(universes) 顺便补充 name。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet
from app.services.instrument_status import apply_instrument_status
from app.tickflow import client as tf_client
from app.tickflow.client import get_client

logger = logging.getLogger(__name__)

_EXCHANGES = ["SH", "SZ", "BJ"]

#: 源端标为 stock 但**从未上市交易**的代码，同步时一律丢弃。
#:
#: TickFlow 的 `exchanges.get_instruments` 会把 IPO 撤销/未上市的新股也列成
#: `type=cn_equity`，TSP 维表照收后标成 `listed` + `is_tradable=True`，于是
#: 它们进入了全量拉取的标的池、覆盖率分母和品种回归的「前一交易日成分」。
#: axdata 侧这些代码完全不存在，TickFlow 日K返回 0 行。
#:
#: 判据是**从未有过任何日K**（本地全部日K表 0 行 + 源端 0 行），不是「最近没
#: 数据」——正常停牌股不在这个清单里。新增条目必须有同样的证据，且注明来由。
#: 只影响 `sync_instruments` 写盘，不改历史分区。
_NEVER_LISTED_SYMBOLS: dict[str, str] = {
    "002525.SZ": "胜景山河, 2012 年 IPO 被撤销, 从未上市",
    "300060.SZ": "苏州恒久, 2010 年 IPO 被撤销, 从未上市",
    "301661.SZ": "猎奇智能, 新股未上市(listing_date 为 1970-01-01 占位符)",
}


def _drop_never_listed(rows: list[dict]) -> list[dict]:
    """丢弃 `_NEVER_LISTED_SYMBOLS` 中的标并记一次 warning。"""
    if not rows:
        return rows
    kept = [r for r in rows if r.get("symbol") not in _NEVER_LISTED_SYMBOLS]
    dropped = len(rows) - len(kept)
    if dropped:
        names = sorted({str(r.get("symbol")) for r in rows
                        if r.get("symbol") in _NEVER_LISTED_SYMBOLS})
        logger.warning("维表同步丢弃 %d 只从未上市标的: %s", dropped, names)
    return kept


def _flatten_instruments(items: list[dict], *, current_limits: bool = True) -> list[dict]:
    """把 SDK 返回的 Instrument 列表 flatten 成扁平行。"""
    rows = []
    for item in items:
        row = {
            "symbol": item.get("symbol"),
            "name": item.get("name"),
            "code": item.get("code"),
            "exchange": item.get("exchange"),
            "region": item.get("region"),
            "type": item.get("type"),
        }
        ext = item.get("ext") or {}
        row["listing_date"] = ext.get("listing_date")
        row["total_shares"] = ext.get("total_shares")
        row["float_shares"] = ext.get("float_shares")
        row["tick_size"] = ext.get("tick_size")
        row["limit_up"] = ext.get("limit_up") if current_limits else None
        row["limit_down"] = ext.get("limit_down") if current_limits else None
        rows.append(row)
    return rows


def _fetch_instruments_via_provider() -> list[dict] | None:
    """若当前日K数据源不是 tickflow 且该 provider 提供 get_instruments, 用它拉标的维表。

    返回 flatten 行列表; 未命中(仍应走 tickflow)时返回 None。
    标的维表跟随日K数据源(二者天然耦合, 无独立偏好项)。
    """
    from app.services import preferences

    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return None
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider(provider_name):
        return None
    provider = custom_sources.get_provider(provider_name)
    if not hasattr(provider, "get_instruments"):
        return None
    try:
        items = provider.get_instruments("stock") or []
    except Exception as e:  # noqa: BLE001
        logger.warning("provider %s get_instruments 失败: %s", provider_name, e)
        return None
    rows = _flatten_instruments(items)
    logger.info("instruments via %s: %d stocks", provider_name, len(rows))
    return rows


def sync_instruments(data_dir: Path) -> int:
    """全量同步标的维表 → data/instruments/instruments.parquet。

    返回写入的行数。

    部分交易所拉取失败时**不整表覆写**: 只更新成功的交易所, 失败交易所的
    标的沿用现有维表 (2026-10-26 事故: SZ 返 503 → 维表从 5889 掉到 2821,
    深市 3068 只全部消失, 前端列表大量股票无名称)。
    """
    all_rows = _fetch_instruments_via_provider()
    failed_exchanges: list[str] = []
    if all_rows is None:
        # 未命中非 tickflow provider → 走 tickflow 直连
        tf = get_client()
        # 免费接口的限价来自历史行情，不能盖上同步日期当作当日权威价。
        current_limits = tf_client.current_mode() == "api_key"
        all_rows = []
        for ex in _EXCHANGES:
            try:
                items = tf.exchanges.get_instruments(ex, instrument_type="stock")
                if items:
                    all_rows.extend(_flatten_instruments(items, current_limits=current_limits))
                    logger.info("instruments %s: %d stocks", ex, len(items))
                else:
                    failed_exchanges.append(ex)
                    logger.warning("get_instruments(%s) 返回空, 本轮该所标的沿用现有维表", ex)
            except Exception as e:
                failed_exchanges.append(ex)
                logger.warning("get_instruments(%s) failed: %s", ex, e)

    if not all_rows:
        return 0

    all_rows = _drop_never_listed(all_rows)
    if not all_rows:
        return 0

    df = pl.DataFrame(all_rows)
    if failed_exchanges:
        df = _merge_failed_exchanges(df, data_dir, failed_exchanges)
        # 补回的是旧维表行，可能带着已从源端剔除的代码，这里再滤一次
        df = df.filter(~pl.col("symbol").is_in(list(_NEVER_LISTED_SYMBOLS)))
    df = _preserve_instrument_fields(df, data_dir)
    df = _preserve_limit_prices(df, data_dir)
    df = apply_instrument_status(data_dir, "stock", df)
    df = df.with_columns(pl.lit(cn_today()).alias("as_of"))

    out = data_dir / "instruments" / "instruments.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_parquet(df, out)

    logger.info("instruments synced: %d rows → %s", df.height, out)
    return df.height


def _exchange_of(symbol: str) -> str:
    """symbol → 交易所代码 (SH/SZ/BJ), 与 _EXCHANGES 对齐。"""
    suffix = str(symbol).rsplit(".", 1)[-1].upper()
    return suffix if suffix in ("SH", "SZ", "BJ") else ""


def _merge_failed_exchanges(
    df: pl.DataFrame, data_dir: Path, failed: list[str]
) -> pl.DataFrame:
    """把拉取失败的交易所标的从现有维表补回, 避免整表覆写丢数据。

    只补失败交易所的行 —— 成功的交易所仍以本轮结果为准, 已退市标的正常消失。
    """
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists() or "symbol" not in df.columns:
        logger.warning(
            "交易所 %s 拉取失败且无历史维表可补, 本轮维表将缺少这些标的", failed
        )
        return df
    try:
        existing = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补回失败交易所: %s", e)
        return df
    if "symbol" not in existing.columns:
        return df

    failed_set = set(failed)
    keep = existing.filter(
        pl.col("symbol").map_elements(_exchange_of, return_dtype=pl.Utf8).is_in(list(failed_set))
    )
    if keep.is_empty():
        return df
    # 只取本轮没有的 symbol, 避免与成功交易所重复
    keep = keep.filter(~pl.col("symbol").is_in(df["symbol"].to_list()))
    if keep.is_empty():
        return df

    # 列对齐: 以本轮 df 的列为准, 缺失列补 null (历史维表可能有额外列)
    keep = keep.select([c for c in df.columns if c in keep.columns])
    for col in df.columns:
        if col not in keep.columns:
            keep = keep.with_columns(pl.lit(None).alias(col))
    merged = pl.concat([df, keep.select(df.columns)], how="vertical_relaxed")
    logger.info(
        "交易所 %s 拉取失败, 已从现有维表补回 %d 只 (本轮 %d 只 → 合并 %d 只)",
        failed, keep.height, df.height, merged.height,
    )
    return merged


# 股本与静态交易规则字段: 部分行情源的标的维表只有代码/名称/市场/类型。
# 这些字段缺失会让 enriched 的 turnover_rate / 市值为空, 进而使
# 依赖换手率与流通市值的策略筛不出任何标的 —— 因此绝不能用 null 覆盖已有值。
# 涨跌停价随交易日变化，不从历史维表继承。
_SHARE_FIELDS = (
    "listing_date", "total_shares", "float_shares", "tick_size",
)


def _preserve_instrument_fields(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """用现有维表补全 provider 未提供的名称、股本和交易规则字段。

    新增标的仍保留 null (没有历史值可用, 不伪造); 只在同一 symbol 上把
    provider 的空值替换为既有值, 并在日志里给出补全规模。
    """
    if "name" in df.columns:
        df = df.with_columns(pl.col("name").cast(pl.Utf8).str.strip_chars().replace("", None))
    available = [c for c in ("name", *_SHARE_FIELDS) if c in df.columns]
    if not available:
        return df
    if all(df[c].null_count() == 0 for c in available):
        return df  # provider 已提供全部字段, 无需补全

    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        logger.warning(
            "instruments provider 缺少标的信息且无历史维表可补全: %s",
            "/".join(c for c in available if df[c].null_count()),
        )
        return df
    try:
        existing = pl.read_parquet(path, glob=False)
    except Exception as e:  # noqa: BLE001
        logger.warning("instruments 历史维表读取失败, 无法补全股本字段: %s", e)
        return df
    if "symbol" not in existing.columns:
        return df

    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if len(keep) <= 1:
        return df
    merged = df.join(existing.select(keep), on="symbol", how="left", suffix="_prev")
    filled: list[str] = []
    for col in keep[1:]:
        prev = f"{col}_prev"
        if prev not in merged.columns:
            continue
        # 逐行 coalesce: provider 有值用 provider, 为空才回落历史值。这样
        # 「部分标的缺字段」也能补齐, 而不只处理整列为空的源。
        if merged[col].null_count() and merged[prev].is_not_null().any():
            merged = merged.with_columns(
                pl.coalesce(pl.col(col), pl.col(prev)).alias(col)
            )
            filled.append(col)
    merged = merged.drop([f"{c}_prev" for c in keep[1:] if f"{c}_prev" in merged.columns])
    if filled:
        restored = int(merged.select(
            [pl.col(c).is_not_null().sum() for c in filled]
        ).row(0)[0])
        logger.info(
            "instruments provider 缺 %s, 已逐行从历史维表补全 (首列非空 %d/%d)",
            "/".join(filled), restored, merged.height,
        )
    return merged


_LIMIT_FIELDS = ("limit_up", "limit_down")


def _preserve_limit_prices(df: pl.DataFrame, data_dir: Path) -> pl.DataFrame:
    """同一交易日内保留已落库的权威涨跌停价。

    免费档 `get_instruments` 的 limit_up/down 是历史值，`current_limits=False`
    时本轮会写 null；而 eltdx 权威价由独立回补脚本写入。若不做同日保留，
    次日盘前同步会把权威价整列冲掉。跨日不继承——涨跌停价每个交易日都会变。
    """
    available = [c for c in _LIMIT_FIELDS if c in df.columns]
    if not available:
        return df
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return df
    try:
        existing = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001 — 补全失败不能阻断维表同步
        logger.warning("instruments 历史维表读取失败, 无法保留同日涨跌停价: %s", e)
        return df
    if "symbol" not in existing.columns or "as_of" not in existing.columns:
        return df
    existing = existing.filter(
        pl.col("as_of").cast(pl.Utf8) == pl.lit(cn_today().isoformat())
    )
    keep = ["symbol", *[c for c in available if c in existing.columns]]
    if existing.is_empty() or len(keep) <= 1:
        return df
    merged = df.join(existing.select(keep), on="symbol", how="left", suffix="_prev")
    filled: list[str] = []
    for col in keep[1:]:
        prev = f"{col}_prev"
        if prev not in merged.columns:
            continue
        if merged[col].null_count() and merged[prev].is_not_null().any():
            merged = merged.with_columns(
                pl.coalesce(pl.col(col), pl.col(prev)).alias(col)
            )
            filled.append(col)
    merged = merged.drop([f"{c}_prev" for c in keep[1:] if f"{c}_prev" in merged.columns])
    if filled:
        logger.info("instruments 保留同日权威涨跌停价: %s", "/".join(filled))
    return merged


def enrich_names_from_quotes(
    data_dir: Path,
    quotes_data: list[dict],
) -> int:
    """从 quotes 响应中提取 name，更新 instruments 维表（兜底补充）。

    盘后 quotes.get(universes) 返回的数据中包含 ext.name，
    用来补充 instruments 中可能缺失的 name。
    """
    if not quotes_data:
        return 0

    # 构建 symbol → name 映射
    name_map: dict[str, str] = {}
    for q in quotes_data:
        symbol = q.get("symbol", "")
        ext = q.get("ext") or {}
        name = ext.get("name") or q.get("name", "")
        if symbol and name:
            name_map[symbol] = name

    if not name_map:
        return 0

    inst_path = data_dir / "instruments" / "instruments.parquet"
    if not inst_path.exists():
        return 0

    df = pl.read_parquet(inst_path, glob=False)

    # 只更新空 name 的行
    updates = pl.DataFrame({
        "symbol": list(name_map.keys()),
        "_new_name": list(name_map.values()),
    })
    df = df.join(updates, on="symbol", how="left")
    df = df.with_columns(
        pl.when(pl.col("name").is_null() | (pl.col("name") == ""))
        .then(pl.col("_new_name"))
        .otherwise(pl.col("name"))
        .alias("name"),
    ).drop("_new_name")

    atomic_write_parquet(df, inst_path)
    logger.info("instruments name enriched from quotes: %d names", len(name_map))
    return len(name_map)
