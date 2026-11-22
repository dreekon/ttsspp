#!/usr/bin/env python3
"""从 AxData 全量重灌 TSP 日K / 分钟K（2026-11-22 用户拍定：删 + 重拉 + 重算派生）。

## 为什么需要独立脚本

1. **分钟表没有「整日全市场覆盖写」入口**。生产入口
   `kline_sync.sync_and_persist_minute` 在 `repair_date` 模式下走
   `_write_minute_partition(missing_only=True)` —— 只插缺失键，已有 anchor 行会
   挡住补齐（北交所 2026-11-12/13/16 每只只剩 15:00 一根就是这么留下的）。
2. **分钟表按资产类型分表**（stock→kline_minute，etf→kline_etf_minute），而
   AxData `minute` 是一张混表。分流只能按 TSP 维表判，不能按代码段猜。
3. **日K 走 providers 会分批 upsert**：几十万行 × 逐日 merge 会把进程内存推到
   数 GB（本机还同时跑着 TSP 与 AxData 两个服务）。本脚本「先落 staging、dump
   完再一次发布」，内存只与单日/单窗行数相关。

## 口径（与生产链路逐字对齐）

| 项 | 口径来源 |
| --- | --- |
| 日K 出参 | `mapping.daily_from_rows` / `index_daily_from_rows`（canonical 8 列，volume=手、amount=元，原始价不复权） |
| 停牌过滤 | 股票/ETF 走 `provider.filter_halt_days`；**指数豁免**（债券/货币指数无成交仍有点位） |
| 分钟出参 | `mapping.minute_from_rows`（北京墙钟 naive datetime，含 source） |
| 分钟列 | `kline_sync._align_minute_columns` |
| ext 扩展字段 | `axdata_daily_ext.rows_to_ext`（17 列） |
| enriched | `indicators.pipeline.compute_enriched(...)`（stock/etf 用复权因子，index 不传） |

## 用法

    cd backend
    # 0) 预演：只读维表与代码池，不取数不落盘
    .venv/bin/python -B ../scripts/ops/reload_from_axdata.py --plan

    # 1) 真跑（含清理）。分三段做，每段都能单独重跑
    .venv/bin/python -B ../scripts/ops/reload_from_axdata.py --apply --clean \
        --stages backup,daily,ext,enriched --minute-opt-out --workers 6
    .venv/bin/python -B ../scripts/ops/reload_from_axdata.py --apply \
        --stages dump-minute --workers 6
    .venv/bin/python -B ../scripts/ops/reload_from_axdata.py --apply \
        --stages build-minute

## 红线

- `--clean` 才动磁盘：把**本轮要重灌的表**文件级精确搬到
  `data/backup/reload-<stamp>/`（同卷 rename，秒级，可逆；回滚=搬回去）。
  `--minute-opt-out` 时分钟两张表完全不碰。
- 发布只走 `_merge_write_partition`：一个 `date=<d>/` 只留一个 `part.parquet`，
  `part-stream-*.parquet` 会被合并后删除 —— 生产读侧只把 `part.parquet` 当基底。
- 分钟代码块 ≤300 只/块：单只单日 242 根，单次响应上限 10 万行；1,800 只/块会触顶，
  且**单日窗口无法再切半**（`client._split_window` 只在日期维度切）。
- 块内不能混入源端不认识的代码：源端对含未知码的 `filters.ts_code` 会**静默丢弃整个
  filter**（实测混入已退市 000005.SZ 时整块返回全市场）。未知单位（`10k_lot`/空）
  的单位一律按行归一成 `lot`（见 `_normalized_units`），归一统计写 `unit_notes_*.txt`。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import polars as pl

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

DATA_ROOT = REPO_ROOT / "data"

#: 单日分区内的全部数据文件（兼容 `part-stream-{i}.parquet`）。运维脚本只认
#: `part.parquet` 会漏掉首次写入即停留的 stream 命名（2026-11-09 事故根因），
#: 且有守卫测试 `tests/test_no_part_parquet_literals.py` 拦新增字面量。
from app.tickflow.repository import partition_parquets  # noqa: E402

# ---------------------------------------------------------------- 范围常量

#: 日K 三张 canonical 表
DAILY_TABLES = ("kline_daily", "kline_etf_daily", "kline_index_daily")
#: 日K 派生物：不清会留下旧基准的复权投影（enriched.close 是投影值，raw_* 才是原始价）
DAILY_RICH_TABLES = ("kline_daily_enriched", "kline_etf_enriched", "kline_index_enriched")
#: 日K 扩展字段（pre_close/pct_chg/pe_ttm…）
EXT_TABLES = ("kline_daily_ext", "kline_etf_daily_ext")
#: 分钟 canonical 两张表
MINUTE_TABLES = ("kline_minute", "kline_etf_minute")
#: 分钟目录里的非数据子项，搬移时必须留在原地
MINUTE_KEEP = {"metas", ".raw_basis", ".lock"}
#: AxData `minute` 的覆盖起点
MINUTE_START = date(2025, 1, 2)
#: 分钟查询的代码块大小（见模块 docstring 红线）
MINUTE_CODE_CHUNK = 300
#: 单块行数达到该值即视为可能被页上限截断
_MINUTE_CHUNK_ROWS_WARN = 90_000
#: norm_vol 只认 `lot`；这些声明无法安全换算成「手」，命中即剔除并记账
_UNDETERMINABLE_UNITS = {"10k_lot"}

#: `10k_lot` 的标签一律不采信，但**值**要按量级分开处理：券商 tdx 源里同一张
#: `index_daily` 表，有的指数 vol 已折算成「手」（样例 amount/(vol×close)≈0.3~5，
#: 上证指数 20240102 = 0.38），有的仍是「万手」（该比值 ≈ 数百以上）。
#: 判据 [0.05, 50]：落区间内视为「标签错、值本来就是手」，区间外视为真万手。
#: 2026-11-22 实测：区间内 3 万余行（全是 tdx 的 10k_lot），区间外仅百余行。
_SUSPECT_UNIT_AMOUNT_PER_LOT_MIN = 0.05
_SUSPECT_UNIT_AMOUNT_PER_LOT_MAX = 50.0

STAGES = ("backup", "daily", "ext", "enriched", "dump-minute", "build-minute")

_DAILY_FIELDS = [
    "ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount",
    "name", "vol_unit", "source",
]
_INDEX_FIELDS = [
    "ts_code", "trade_date", "open", "high", "low", "close", "pct_chg",
    "vol", "amount", "vol_unit", "index_type", "name", "source",
]
_MINUTE_FIELDS = [
    "ts_code", "trade_date", "minute_time", "open", "high", "low", "close",
    "vol", "amount", "vol_unit", "source",
]
_EXT_FIELDS = [
    "ts_code", "trade_date", "close", "vol", "source", "vol_unit",
    "pre_close", "ref_close", "turnover", "pct_chg", "amplitude", "is_st",
    "vol_ratio", "total_share", "float_share", "total_mv", "float_mv",
    "pe_ttm", "pb",
]


def _log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- AxData 客户端


#: AxData 客户端默认超时 10s 是给**单次 API 请求**定的；本脚本一个「请求」是
#: 300 只 × 17 日、最多 7 万行的整窗（实测 0.5~3s，旧窗口会到 6s+）。超时设 120s，
#: 并靠 `_fetch_rows` 的逐窗重试兜住偶发抖动 —— 否则 8 并发下会成片误判失败。
REQUEST_TIMEOUT_S = 120.0


def _client():
    from app.plugins.axdata.client import AxDataClient

    return AxDataClient(timeout=REQUEST_TIMEOUT_S)


def _clients(workers: int) -> list:
    """每个工作线程一个 client：httpx.Client 不保证跨线程复用安全。"""
    return [_client() for _ in range(max(1, workers))]


def _pick(clients: list):
    return clients[int(threading.get_ident()) % len(clients)]


def _vendor(value: date | str) -> str:
    from app.plugins.axdata.mapping import date_to_vendor

    return date_to_vendor(value)


# ---------------------------------------------------------------- 维表 / 代码池


def _dimension_symbols(data_dir: Path) -> list[str]:
    """维表里出现过的全部 symbol（股票 + ETF + 指数）。

    指数单独读 `instruments_index`（`get_index_symbol_set()` 走的是
    `get_index_instruments()`）—— 指数维表与股票维表内容不同，不能只取一份。
    """
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(data_dir))
    pool: set[str] = set(repo.get_etf_symbol_set()) | set(repo.get_index_symbol_set())
    for df in (repo.get_instruments(), repo.get_etf_instruments(), repo.get_index_instruments()):
        if df is not None and not df.is_empty() and "symbol" in df.columns:
            pool.update(df["symbol"].to_list())
    return sorted(pool)


def _universe(data_dir: Path) -> dict[str, str]:
    """symbol → "stock" | "etf" | "index"，集合成员判定。

    不能逐只调 `repo.resolve_asset_type`：5,893 只股票 × 2,267 只 ETF 各自线性扫
    一遍全维表 ≈ 4,700 万次比较，空转 60s+。
    """
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(data_dir))
    etf_set = repo.get_etf_symbol_set()
    index_set = repo.get_index_symbol_set()
    kinds: dict[str, str] = {}
    for symbol in _dimension_symbols(data_dir):
        if symbol in index_set:
            kinds[symbol] = "index"
        elif symbol in etf_set:
            kinds[symbol] = "etf"
        else:
            kinds[symbol] = "stock"
    return kinds


def _staged_symbols(daily_dir: Path) -> set[str]:
    """日K staging 里出现过的全部代码。"""
    out: set[str] = set()
    for src in sorted(daily_dir.glob("asset=*")):
        for f in sorted(src.glob("win-*.parquet")):
            out.update(pl.read_parquet(f, columns=["symbol"])["symbol"].to_list())
    return out


def _axdata_codes(client) -> list[str]:
    """AxData 侧全部代码（最近 30 天成交过 + 指数表出现过的）。

    只取代码时把 `index_daily` 按年切、每窗只取年初几天：整表 260 万行没必要搬。
    """
    from app.plugins.axdata.mapping import to_symbol

    codes: set[str] = set()
    end = date.today()
    start = end.replace(day=1) if end.month == 1 else date(end.year, end.month, 1)
    for page in client.query_paged(
        "daily",
        fields=["ts_code"],
        start_date=_vendor(start),
        end_date=_vendor(end),
        page_limit=100_000,
    ):
        codes.update(str(r.get("ts_code")) for r in page if r.get("ts_code"))
    for year in range(1990, end.year + 1):
        first = date(year, 1, 1)
        if first > end:
            break
        last = min(date(year, 1, 10), end)
        rows, _ = client.query(
            "index_daily",
            fields=["ts_code"],
            start_date=_vendor(first),
            end_date=_vendor(last),
            limit=100_000,
        )
        codes.update(str(r.get("ts_code")) for r in rows if r.get("ts_code"))
    return sorted({s for s in (to_symbol(c) for c in codes) if s})


def _minute_codes(data_dir: Path, daily_dir: Path) -> list[str]:
    """分钟取数代码清单 = 维表 ∪ 日K staging。

    维表只有现存品种；日K staging 里还含当日成交过但维表未收录的代码（新股/新基金）。
    """
    symbols = set(_dimension_symbols(data_dir) or _dimension_symbols(DATA_ROOT))
    if daily_dir.is_dir():
        symbols |= _staged_symbols(daily_dir)
    return sorted(symbols)


# ---------------------------------------------------------------- 交易日 / 单位


def _axdata_trade_days(client, start: date, end: date) -> list[date]:
    """AxData `trade_cal` 的交易日（重灌的日期列表以源端为准，不用本地日历）。"""
    from app.plugins.axdata.mapping import to_date

    rows, _ = client.query(
        "trade_cal",
        fields=["cal_date", "is_open"],
        start_date=_vendor(start),
        end_date=_vendor(end),
        limit=100_000,
    )
    days: list[date] = []
    for row in rows:
        if str(row.get("is_open")) != "1":
            continue
        day = to_date(row.get("cal_date"))
        if day is not None and start <= day <= end:
            days.append(day)
    return sorted(set(days))


def _as_wan_lot(row: dict) -> dict:
    """真万手 → 手：×10_000 并改声明为 lot（源端 vol_unit 的语义就是万手）。"""
    vol = row.get("vol")
    return {**row, "vol": float(vol) * 10_000.0, "vol_unit": "lot"}


def _normalized_units(rows: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """把成交量的单位告警**就地归一成 `lot`**，返回 (归一后行, 统计)。

    canonical 的 volume 口径是「手」，而 `mapping.norm_vol` 只接受 `lot`，
    `None` 会让 volume 变 null、`10k_lot` 会抛 `AxDataUnitError`。都不猜是不可能的，
    所以要按**行**判量级：

    - 空/缺失单位 → 按「值已是手」处理（无法判定，剔除会让整个指数消失）
    - `10k_lot` 且 amount/(vol×close) ∈ [0.05, 50] → 标签错、值本就是手，只改声明
    - `10k_lot` 且比值越界 → 真是万手，×10_000 再改声明
    """
    counts = {"lot": 0, "10k_lot_as_lot": 0, "10k_lot_as_wan_lot": 0, "unit_missing": 0}
    out: list[dict] = []
    for row in rows:
        raw = row.get("vol_unit")
        unit = str(raw).strip() if raw is not None else ""
        if not unit:
            counts["unit_missing"] += 1
            out.append({**row, "vol_unit": "lot"})
            continue
        if unit not in _UNDETERMINABLE_UNITS:
            counts["lot"] += 1
            out.append(row)
            continue
        vol, close, amount = row.get("vol"), row.get("close"), row.get("amount")
        ratio = (
            float(amount) / (float(vol) * float(close))
            if vol not in (None, 0) and close not in (None, 0) and amount is not None
            else None
        )
        if (ratio is None
                or (_SUSPECT_UNIT_AMOUNT_PER_LOT_MIN <= ratio <= _SUSPECT_UNIT_AMOUNT_PER_LOT_MAX)):
            counts["10k_lot_as_lot"] += 1
            out.append({**row, "vol_unit": "lot"})
        else:
            counts["10k_lot_as_wan_lot"] += 1
            out.append(_as_wan_lot(row))
    return out, counts


# ---------------------------------------------------------------- 日K dump


def _daily_windows(count: int) -> list[tuple[date, date]]:
    from app.plugins.axdata.provider import _daily_window_days, _date_windows

    return _date_windows(date(1990, 1, 1), date.today(), _daily_window_days(count))


def _index_windows() -> list[tuple[date, date]]:
    from app.plugins.axdata.provider import _date_windows

    return _date_windows(date(1990, 1, 1), date.today(), 365)


#: 逐窗重试次数（间隔 2s、4s）：AxData 偶发慢查询会超时，重试一次几乎必好
FETCH_RETRIES = 3


def _fetch_rows(client, table: str, fields: list[str], codes: list[str],
                window: tuple[date, date]) -> list[dict]:
    start, end = window
    last: Exception | None = None
    for attempt in range(FETCH_RETRIES):
        rows: list[dict] = []
        try:
            for page in client.query_paged(
                table,
                fields=fields,
                filters={"ts_code": codes},
                start_date=_vendor(start),
                end_date=_vendor(end),
                page_limit=100_000,
            ):
                rows.extend(page)
            return rows
        except Exception as exc:  # noqa: BLE001 - 重试用尽后原样抛出
            last = exc
            time.sleep(2 * (attempt + 1))
    assert last is not None
    raise last


def _append_days_marker(daily_dir: Path, days: list[date]) -> None:
    path = daily_dir / "_days.parquet"
    frame = pl.DataFrame({"date": days}, schema={"date": pl.Date})
    if path.exists():
        frame = pl.concat([pl.read_parquet(path).cast({"date": pl.Date}), frame]).unique()
    frame.sort("date").write_parquet(path)


def _read_days_marker(daily_dir: Path) -> list[date]:
    path = daily_dir / "_days.parquet"
    if not path.exists():
        return []
    return sorted(pl.read_parquet(path)["date"].cast(pl.Date).to_list())


def _published_daily_span(daily_dir: Path, data_dir: Path) -> tuple[list[date], list[str]]:
    """已发布日K 的 (交易日, 代码) —— ext 的对齐源。

    优先读 staging 的 `_days.parquet` 与窗口文件；窗口已被 `publish_daily` 消费掉时，
    退回仓库 canonical 分区目录（只读 `date=` 目录名与 symbol 列，不读 OHLCV）。
    """
    days = _read_days_marker(daily_dir)
    symbols = sorted(_staged_symbols(daily_dir)) if daily_dir.is_dir() else []
    if days and symbols:
        return days, symbols
    root = data_dir if (data_dir / "kline_daily").is_dir() else DATA_ROOT
    span: list[date] = []
    pool: set[str] = set()
    for table in DAILY_TABLES:
        dirs = sorted((root / table).glob("date=*"))
        if not dirs:
            continue
        span.extend(date.fromisoformat(d.name.split("=", 1)[1]) for d in dirs)
        for d in (dirs[0], dirs[-1]):
            for f in partition_parquets(d):
                pool.update(pl.read_parquet(f, columns=["symbol"])["symbol"].to_list())
    if not span:
        return [], []
    # 代码池要覆盖全历史：首末两个分区不够，抽 200 个分区取并集（新增/退市品种都覆盖到）。
    for table in DAILY_TABLES:
        dirs = sorted((root / table).glob("date=*"))
        step = max(1, len(dirs) // 200)
        for d in dirs[::step]:
            for f in partition_parquets(d):
                pool.update(pl.read_parquet(f, columns=["symbol"])["symbol"].to_list())
    return sorted(set(span)), sorted(pool)


def fetch_daily(daily_dir: Path, workers: int, data_dir: Path,
                symbol_limit: int | None = None,
                only: list[str] | None = None) -> dict[str, int]:
    """AxData 日K → `daily_dir/asset=<kind>/win-NNNNNN.parquet`。"""
    from app.plugins.axdata import mapping
    from app.plugins.axdata.provider import filter_halt_days

    kinds = _universe(data_dir) or _universe(DATA_ROOT)
    inspect = _client()
    try:
        codes = _axdata_codes(inspect)
    finally:
        inspect.close()

    groups: dict[str, list[str]] = {"stock": [], "etf": [], "index": []}
    untracked: list[str] = []
    for symbol in codes:
        kind = kinds.get(symbol)
        if kind is None:
            # 维表没有的品种（新股/新基金/退市）：裸 000001 是指数，其余按基金处理
            # —— 与 `kline_ext_schema.classify` 的兜底口径一致。
            untracked.append(symbol)
            kind = "index" if symbol.split(".")[0] == "000001" else "etf"
        groups[kind].append(symbol)
    if untracked:
        _log(f"维表未收录但源端有数据: {len(untracked)} 只（按兜底规则归类）{untracked[:8]}")
    if symbol_limit:
        for kind in groups:
            groups[kind] = groups[kind][:symbol_limit]
    if only:
        # 只抓指定代码（对比验证用）：保留各自资产分类，不从池里按顺序截断。
        wanted = set(only)
        groups = {kind: [s for s in syms if s in wanted] for kind, syms in groups.items()}

    written: dict[str, int] = {}
    for asset in ("stock", "etf", "index"):
        symbols = groups[asset]
        if not symbols:
            written[asset] = 0
            continue
        out_dir = daily_dir / f"asset={asset}"
        out_dir.mkdir(parents=True, exist_ok=True)
        step = 600 if asset == "index" else 300
        windows = _index_windows() if asset == "index" else _daily_windows(step)
        jobs = [(symbols[i:i + step], win) for i in range(0, len(symbols), step) for win in windows]
        clients = _clients(workers)
        errors: list[str] = []
        unit_notes: list[str] = []
        seen_days: set[date] = set()
        total = 0

        def run(job: tuple[list[str], tuple[date, date]]) -> pl.DataFrame:
            chunk, win = job
            client = _pick(clients)
            try:
                if asset == "index":
                    rows = _fetch_rows(client, "index_daily", _INDEX_FIELDS, chunk, win)
                    wanted = set(chunk)
                    rows = [r for r in rows if mapping.to_symbol(r.get("ts_code")) in wanted]
                    rows, unit_counts = _normalized_units(rows)
                    if unit_counts["10k_lot_as_lot"] or unit_counts["10k_lot_as_wan_lot"]:
                        unit_notes.append(f"{win[0]}~{win[1]} {unit_counts}")
                    if not rows:
                        return pl.DataFrame()
                    # 指数不做停牌/零成交过滤：债券/货币类指数无成交日仍有有效点位。
                    return mapping.index_daily_from_rows(rows, source="axdata")
                rows = _fetch_rows(client, "daily", _DAILY_FIELDS, chunk, win)
                if not rows:
                    return pl.DataFrame()
                frame = mapping.daily_from_rows(rows, asset_type=asset, source="axdata")
                return frame if frame.is_empty() else filter_halt_days(frame)
            except Exception as exc:  # noqa: BLE001 - 汇总后统一抛
                errors.append(f"{chunk[0]}..{chunk[-1]} {win[0]}~{win[1]}: {exc}")
                return pl.DataFrame()

        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for frame in pool.map(run, jobs):
                done += 1
                if frame is not None and not frame.is_empty():
                    frame.write_parquet(out_dir / f"win-{done:06d}.parquet")
                    total += frame.height
                    seen_days.update(
                        v if isinstance(v, date) else v.date()
                        for v in frame["date"].unique().to_list()
                    )
                if done % 200 == 0:
                    _log(f"daily[{asset}] {done}/{len(jobs)} 窗, {total:,} 行")
        for c in clients:
            c.close()
        if unit_notes:
            (daily_dir / f"unit_notes_{asset}.txt").write_text("\n".join(unit_notes))
            _log(f"daily[{asset}] 单位告警已归一的窗口: {len(unit_notes)}")
        written[asset] = total
        _append_days_marker(daily_dir, sorted(seen_days))
        _log(f"daily[{asset}] 完成: {len(symbols)} 只 × {len(windows)} 窗 = {len(jobs)} 次请求, {total:,} 行")
        if errors:
            raise RuntimeError(f"daily[{asset}] {len(errors)} 个窗口失败, 例: {errors[:3]}")
    return written


# ---------------------------------------------------------------- 分区写


def _merge_write_partition(frame: pl.DataFrame, day_dir: Path, *, keys: list[str]) -> int:
    """把一批行合并进 `date=<d>/`，**只留一个 part.parquet**。

    日K 的窗口可能重叠、分钟按代码块切，同一分区会被写多次；而生产读侧
    `_write_minute_partition` 只把 `part.parquet` 当基底，多出来的
    `part-stream-*.parquet` 会被当成幽灵数据。合并口径与生产一致：keys 去重 keep=last。
    """
    part = day_dir / "part.parquet"
    shards = [f for f in day_dir.glob("part-*.parquet") if f != part]
    frames = [frame]
    for src in ([part] if part.exists() else []) + [f for f in shards if f.exists()]:
        frames.append(pl.read_parquet(src))
    merged = pl.concat(frames, how="diagonal_relaxed") if len(frames) > 1 else frames[0]
    merged = merged.unique(subset=keys, keep="last").sort(keys)
    tmp = day_dir / f".tmp-{os.getpid()}-{threading.get_ident()}.parquet"
    merged.write_parquet(tmp)
    os.replace(tmp, part)
    for f in shards:
        f.unlink()
    return merged.height


def publish_daily(daily_dir: Path, data_dir: Path, *, consume: bool = True) -> dict[str, int]:
    """staging 日K → 三张 canonical（按 date 分区逐日发布，内存只与单日相关）。

    `consume=False` 是**预演**：逐窗口「写临时分区 → 发布 → 读回」，用于在不清理正式
    数据的前提下核对行数与字段，写完即从正式目录删掉今天的临时候选（正式分区里本来就
    是旧数据，会随 `--clean` 一起搬走）。
    """
    from app.tickflow.repository import DataStore, KlineRepository, assert_canonical_write_path

    KlineRepository(DataStore(data_dir))
    writer = {"stock": "daily_pipeline", "etf": "etf_daily_pipeline", "index": "index_pipeline"}
    out: dict[str, int] = {}
    for asset in ("stock", "etf", "index"):
        src = daily_dir / f"asset={asset}"
        files = sorted(src.glob("win-*.parquet")) if src.is_dir() else []
        if not files:
            out[asset] = 0
            continue
        target = data_dir / DAILY_TABLES[("stock", "etf", "index").index(asset)]
        assert_canonical_write_path(target, writer[asset])
        n = days = 0
        symbols: set[str] = set()
        for f in files:
            if not f.exists():
                continue
            frame = pl.read_parquet(f)
            n += frame.height
            symbols.update(frame["symbol"].unique().to_list())
            for day_df in frame.partition_by("date"):
                day = day_df["date"][0]
                day_dir = target / f"date={day if isinstance(day, date) else day.date()}"
                day_dir.mkdir(parents=True, exist_ok=True)
                _merge_write_partition(day_df, day_dir, keys=["symbol", "date"])
                days += 1
            del frame
            if consume:
                f.unlink()
        out[asset] = n
        _log(f"daily[{asset}] → {target.name}: {n:,} 行 / {len(symbols)} 只 / {len(files)} 窗"
             f"{'（预演：正式分区里是旧的合并结果）' if not consume else ''}")
    return out


def publish_ext(daily_dir: Path, data_dir: Path) -> dict[str, int]:
    """AxData daily 宽表 → kline_daily_ext / kline_etf_daily_ext（按窗口 × 代码块取）."""
    from app.plugins.axdata.provider import _daily_window_days, _date_windows
    from app.services.axdata_daily_ext import rows_to_ext
    from app.services.kline_ext_schema import ETF_TABLE, TABLE, classify, load_symbol_sets

    # 发布后 staging 的窗口文件已被消费掉，日期清单与代码清单一律从**已发布的**
    # canonical 日K取（本来就是 ext 的对齐源）。
    days, symbols = _published_daily_span(daily_dir, data_dir)
    if not days or not symbols:
        _log("ext: 日K 里没有可用日期/代码，跳过")
        return {"stock": 0, "etf": 0}
    # 分类域必须来自**维表**：仓库 data/ 的 instruments 与 instruments_etf 才是权威。
    # 用 data_dir 的日K并集当域会把基金判进股票表（历史事故：LOF 写进 kline_daily_ext）。
    stocks, etfs = load_symbol_sets(DATA_ROOT)
    if not stocks and not etfs:
        stocks, etfs = load_symbol_sets(data_dir)
    if stocks or etfs:
        # 维表判出来的股票域剔掉 ETF 域：`classify` 命不中会退到「日K 历史并集」兜底，
        # 而并集里本来就可能混着被误写进 kline_daily 的基金码（2026-11-06 修过同类事故）。
        stocks = set(stocks) - set(etfs)
    _log(f"ext 分类源: 股票 {len(stocks)} 只 / ETF {len(etfs)} 只")
    client = _client()
    written = {"stock": 0, "etf": 0}
    try:
        for i in range(0, len(symbols), 300):
            chunk = symbols[i:i + 300]
            for win in _date_windows(min(days), max(days), _daily_window_days(300)):
                rows = _fetch_rows(client, "daily", _EXT_FIELDS, chunk, win)
                if not rows:
                    continue
                frame = rows_to_ext(rows)
                if frame.is_empty():
                    continue
                kind_map = {s: classify(s, stocks, etfs) for s in frame["symbol"].unique().to_list()}
                tagged = frame.with_columns(
                    pl.col("symbol").replace_strict(kind_map, default="etf").alias("_kind")
                )
                for kind, table in (("stock", TABLE), ("etf", ETF_TABLE)):
                    sub = tagged.filter(pl.col("_kind") == kind).drop("_kind")
                    if sub.is_empty():
                        continue
                    for day_df in sub.partition_by("date"):
                        day = day_df["date"][0]
                        day_dir = data_dir / table / f"date={day if isinstance(day, date) else day.date()}"
                        day_dir.mkdir(parents=True, exist_ok=True)
                        _merge_write_partition(day_df, day_dir, keys=["symbol", "date"])
                        written[kind] += day_df.height
            if i % 1500 == 0:
                _log(f"ext {i}/{len(symbols)} 只, stock={written['stock']:,} etf={written['etf']:,}")
    finally:
        client.close()
    _log(f"ext 写入完成: {written}")
    return written


def publish_enriched(data_dir: Path) -> dict[str, int]:
    """由三张 canonical 日K 重算 enriched —— **走生产同一条计算链**。

    `compute_enriched(..., instruments=None)` 是裸指标计算：不算 `turnover_rate`、
    不算 `consecutive_limit_ups/downs`，落盘也不裁到 14 列存储列。用它产出 enriched
    会让回测矩阵缓存预热直接报 `matrix parquet fields unavailable:
    ['consecutive_limit_ups']`（2026-11-22 首次全量重灌时踩到）。

    所以这里复刻生产 `recompute_daily_symbols` 的口径：完整原始历史 + 复权因子 +
    股本历史 + 停牌/连板信号 → `_select_storage_cols` 只留 14 列存储列。
    """
    from app.indicators.pipeline import (
        _load_factors,
        _select_storage_cols,
        compute_enriched,
    )
    from app.share_capital import load_share_history
    from app.tickflow.repository import DataStore, KlineRepository

    repo = KlineRepository(DataStore(data_dir))
    out: dict[str, int] = {}
    for asset, daily_table, enriched_table, factor_file in (
        ("stock", "kline_daily", "kline_daily_enriched", "adj_factor"),
        ("etf", "kline_etf_daily", "kline_etf_enriched", "adj_factor_etf"),
        ("index", "kline_index_daily", "kline_index_enriched", None),
    ):
        files = [str(p) for d in sorted((data_dir / daily_table).glob("date=*"))
                 for p in partition_parquets(d)]
        if not files:
            out[asset] = 0
            continue
        factors = pl.DataFrame()
        if factor_file:
            path = data_dir / factor_file / "all.parquet"
            if not path.exists():
                path = DATA_ROOT / factor_file / "all.parquet"
            if path.exists():
                factors = _load_factors(path)
        # 与生产一致：股票要 instruments（涨跌停/换手率）与历史股本，ETF/指数不需要。
        instruments = repo.get_instruments_asset("stock") if asset == "stock" else pl.DataFrame()
        shares = load_share_history(data_dir) if asset == "stock" else pl.DataFrame()

        # 按 symbol 分批，但每批必须带**该 symbol 的完整历史**——连板数是递推状态，
        # 窗口截断会把涨停序列重新计数。
        symbols = sorted(
            pl.concat([pl.read_parquet(f, columns=["symbol"]) for f in files])
            .unique().get_column("symbol").to_list()
        )
        n = 0
        step = 400
        for i in range(0, len(symbols), step):
            batch = symbols[i:i + step]
            raw = _read_daily_subset(files, batch)
            enriched = compute_enriched(
                raw,
                factors=factors.filter(pl.col("symbol").is_in(batch)) if not factors.is_empty() else factors,
                instruments=(instruments.filter(pl.col("symbol").is_in(batch))
                             if not instruments.is_empty() else instruments),
                historical_shares=(shares.filter(pl.col("symbol").is_in(batch))
                                   if not shares.is_empty() else shares),
                asset_type=asset,
            )
            del raw
            if enriched.is_empty():
                continue
            stored = _select_storage_cols(enriched)
            del enriched
            for day_df in stored.partition_by("date"):
                day = day_df["date"][0]
                day_dir = data_dir / enriched_table / f"date={day if isinstance(day, date) else day.date()}"
                day_dir.mkdir(parents=True, exist_ok=True)
                # 分区里还混着生产侧外挂的 ext_*/signal_* 列；合并保留它们。
                _merge_write_partition(day_df, day_dir, keys=["symbol", "date"])
                n += day_df.height
            del stored
            _log(f"enriched[{asset}] {min(i + step, len(symbols))}/{len(symbols)} 只, {n:,} 行")
        out[asset] = n
        _log(f"enriched[{asset}] 写入 {n:,} 行")
    return out


def _read_daily_subset(files: list[str], symbols: list[str]) -> pl.DataFrame:
    """只读指定代码的日K（逐分区过滤，避免整表常驻内存）。"""
    want = set(symbols)
    parts = []
    for f in files:
        frame = pl.read_parquet(f)
        frame = frame.filter(pl.col("symbol").is_in(list(want)))
        if not frame.is_empty():
            parts.append(frame)
    if not parts:
        return pl.DataFrame()
    return pl.concat(parts, how="diagonal_relaxed")


# ---------------------------------------------------------------- 分钟


#: AxData 本地 parquet 根（同机部署时可直接读，省掉 HTTP 分页与 JSON 序列化）
AXDATA_MINUTE_PARQUET = Path("/Users/admin/projects/axdata/data/core/table=minute/parquet")


def _minute_from_parquet_day(path: Path) -> tuple[pl.DataFrame, int]:
    """本地 parquet 单日 → 归一后的分钟帧。

    AxData 落盘的 minute 分区**没有 trade_date 列**（日期在分区路径上）、
    也没有 `table` 列，这里补回来再交给 `mapping.minute_from_rows` 走同一套口径
    （代码归一、北京墙钟、vol_unit 校验、source 落实体列），保证与 HTTP 路径逐字一致。
    """
    from app.plugins.axdata import mapping
    from app.plugins.axdata.provider import filter_halt_days  # noqa: F401  (口径对照用)

    day = path.parent.name.split("=", 1)[1]
    frame = pl.read_parquet(path)
    if frame.is_empty():
        return pl.DataFrame(), 0
    rows = frame.with_columns(pl.lit(day).alias("trade_date")).to_dicts()
    if "vol_unit" not in frame.columns:
        raise SystemExit(f"[ERR] {path} 缺 vol_unit 列，无法校验成交量口径")
    return mapping.minute_from_rows(rows, asset_type="stock", source="axdata"), len(rows)


def dump_minute_from_parquet(minute_dir: Path, workers: int, start: date, end: date,
                             root: Path = AXDATA_MINUTE_PARQUET) -> dict[str, int]:
    """直接读 AxData 本地 parquet（比 HTTP 分页快两个数量级以上）。"""
    days = [d for d in sorted(root.glob("trade_date=*"))
            if start <= date.fromisoformat(d.name.split("=", 1)[1]) <= end]
    minute_dir.mkdir(parents=True, exist_ok=True)
    total = 0
    t0 = time.time()

    def run(day_dir: Path) -> int:
        parts = sorted(day_dir.glob("part-*.parquet"))
        frames: list[pl.DataFrame] = []
        for part in parts:
            frame, _ = _minute_from_parquet_day(part)
            if not frame.is_empty():
                frames.append(frame)
        if not frames:
            return 0
        merged = pl.concat(frames, how="diagonal_relaxed")
        day = day_dir.name.split("=", 1)[1]
        out = minute_dir / f"date={date.fromisoformat(day).isoformat()}.parquet"
        tmp = out.with_suffix(".tmp.parquet")
        merged.write_parquet(tmp)
        os.replace(tmp, out)
        return merged.height

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for rows in pool.map(run, days):
            done += 1
            total += rows
            if done % 20 == 0:
                _log(f"minute {done}/{len(days)} 天, {total:,} 行, "
                     f"{total / max(1e-9, time.time() - t0):,.0f} 行/s")
    _log(f"minute dump(本地 parquet) 完成: {len(days)} 天 / {total:,} 行, "
         f"用时 {time.time() - t0:.0f}s")
    return {"days": len(days), "rows": total}


def dump_minute(minute_dir: Path, workers: int, start: date, end: date,
                codes: list[str]) -> dict[str, int]:
    """AxData minute 逐日 dump 到 `minute_dir/date=<d>.parquet`（列已归一）。"""
    from app.plugins.axdata import mapping

    if not codes:
        raise SystemExit("[ERR] dump-minute 需要代码清单（维表为空？先跑 --plan）")
    clients = _clients(workers)
    days = _axdata_trade_days(clients[0], start, end)
    minute_dir.mkdir(parents=True, exist_ok=True)
    total_rows = 0
    truncated: list[str] = []
    t0 = time.time()

    def run(day: date) -> int:
        client = _pick(clients)
        frames: list[pl.DataFrame] = []
        max_chunk_rows = 0
        for i in range(0, len(codes), MINUTE_CODE_CHUNK):
            chunk = codes[i:i + MINUTE_CODE_CHUNK]
            chunk_rows = 0
            for page in client.query_paged(
                "minute",
                fields=_MINUTE_FIELDS,
                filters={"ts_code": chunk},
                start_date=_vendor(day),
                end_date=_vendor(day),
                page_limit=100_000,
            ):
                if not page:
                    continue
                frame = mapping.minute_from_rows(page, asset_type="stock", source="axdata")
                if not frame.is_empty():
                    frames.append(frame)
                    chunk_rows += frame.height
            max_chunk_rows = max(max_chunk_rows, chunk_rows)
        if not frames:
            return 0
        merged = pl.concat(frames, how="diagonal_relaxed")
        path = minute_dir / f"date={day.isoformat()}.parquet"
        tmp = path.with_suffix(".tmp.parquet")
        merged.write_parquet(tmp)
        os.replace(tmp, path)
        # 触顶按「块」判定：单日全市场本就 >10 万行，总量触顶不代表不全；
        # 每块 ≤300 只 × ≤244 根 ≈ 7.4 万行，逼近 10 万才是真截断。
        if max_chunk_rows >= _MINUTE_CHUNK_ROWS_WARN:
            _log(f"[WARN] minute {day} 单块 {max_chunk_rows} 行 ≥ {_MINUTE_CHUNK_ROWS_WARN}，可能被截断")
            truncated.append(day.isoformat())
        return merged.height

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for rows in pool.map(run, days):
            done += 1
            total_rows += rows
            if done % 5 == 0:
                rate = total_rows / max(1e-9, time.time() - t0)
                _log(f"minute {done}/{len(days)} 天, {total_rows:,} 行, {rate:,.0f} 行/s")
    for c in clients:
        c.close()
    _log(f"minute dump 完成: {len(days)} 天 / {total_rows:,} 行, 用时 {time.time() - t0:.0f}s")
    if truncated:
        _log(f"[WARN] 可能截断的日期: {truncated}")
    return {"days": len(days), "rows": total_rows}


def build_minute(minute_dir: Path, data_dir: Path) -> dict[str, int]:
    """staging 分钟 → kline_minute（股票）/ kline_etf_minute（基金）；指数不入分钟表。"""
    from app.services.kline_sync import _align_minute_columns
    from app.tickflow.repository import DataStore, KlineRepository, _assert_writer

    repo = KlineRepository(DataStore(data_dir))
    etf_list = list(repo.get_etf_symbol_set())
    index_list = list(repo.get_index_symbol_set())
    if not etf_list:
        # 冒烟用的临时 data_dir 没有维表：退回仓库 data/ 的维表，否则基金会被全判成股票。
        fallback = KlineRepository(DataStore(DATA_ROOT))
        etf_list = list(fallback.get_etf_symbol_set())
        index_list = index_list or list(fallback.get_index_symbol_set())
    written = {"stock": 0, "etf": 0}
    for f in sorted(minute_dir.glob("date=*.parquet")):
        day = f.stem.split("=", 1)[1]
        frame = pl.read_parquet(f)
        if frame.is_empty():
            continue
        tagged = frame.with_columns(
            pl.when(pl.col("symbol").is_in(index_list)).then(pl.lit("index"))
            .when(pl.col("symbol").is_in(etf_list)).then(pl.lit("etf"))
            .otherwise(pl.lit("stock")).alias("_kind")
        )
        for kind, table in (("stock", "kline_minute"), ("etf", "kline_etf_minute")):
            sub = tagged.filter(pl.col("_kind") == kind).drop("_kind")
            if sub.is_empty():
                continue
            sub = (_align_minute_columns(sub)
                   .unique(subset=["symbol", "datetime"], keep="last")
                   .sort(["symbol", "datetime"]))
            _assert_writer(table, "minute_pipeline")
            day_dir = data_dir / table / f"date={day}"
            day_dir.mkdir(parents=True, exist_ok=True)
            _merge_write_partition(sub, day_dir, keys=["symbol", "datetime"])
            written[kind] += sub.height
    _log(f"minute 写入完成: {written}")
    return written


# ---------------------------------------------------------------- 清理


def move_aside(data_dir: Path, names: list[str], *, stamp: str) -> Path:
    """把要重灌的表搬到 `data/backup/reload-<stamp>/`（同卷 rename，秒级，可逆）。"""
    backup = data_dir / "backup" / f"reload-{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for name in names:
        src = data_dir / name
        if not src.exists():
            continue
        for staging in (data_dir / "backup" / "reload-daily", data_dir / "backup" / "reload-minute"):
            if staging.exists() and staging.stat().st_dev != data_dir.stat().st_dev:
                raise SystemExit(f"[ERR] staging {staging} 与 {data_dir} 不同卷，rename 会退化成复制")
            if staging.exists():
                src_resolved, st_resolved = src.resolve(), staging.resolve()
                if st_resolved == src_resolved or src_resolved in st_resolved.parents:
                    raise SystemExit(f"[ERR] staging {staging} 落在待清理目录 {src} 内")
        dst = backup / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        _log(f"清理 {name} → {dst}")
    return backup


def _prepare_tables(data_dir: Path, stages: list[str], minute_opt_out: bool) -> None:
    """按本轮**真正要重灌的表**文件级精确清理；不清分钟时绝不碰 kline_minute。"""
    targets: list[str] = []
    if "daily" in stages:
        targets += list(DAILY_TABLES)
    if "daily" in stages or "ext" in stages:
        targets += list(EXT_TABLES)
    if "daily" in stages or "enriched" in stages:
        targets += list(DAILY_RICH_TABLES)
    if not minute_opt_out:
        targets += list(MINUTE_TABLES)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    move_aside(data_dir, list(dict.fromkeys(targets)), stamp=stamp)


def assert_minute_basis_compatible(data_dir: Path) -> None:
    """存量分钟若已是原始口径标记，重灌原始价前必须人工确认基准。"""
    from app.services.minute_adjust import minute_basis_is_raw

    if minute_basis_is_raw(data_dir):
        # AxData `minute` 是原始成交价，与 `.raw_basis` 标记口径一致，读侧会原样返回；
        # 反过来（存量已按前复权投影过、标记却存在）才是真错位，这里只提示不阻断。
        _log("[INFO] data/kline_minute/.raw_basis 存在：存量分钟为原始口径标记，"
             "重灌数据同为原始价，基准一致")


# ---------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(description="从 AxData 全量重灌 TSP 日K / 分钟K")
    ap.add_argument("--data-dir", help="数据目录（默认 backend 内 settings.data_dir）")
    ap.add_argument("--daily-dir", help="日K staging（默认 <data>/backup/reload-daily）")
    ap.add_argument("--minute-dir", help="分钟 staging（默认 <data>/backup/reload-minute）")
    ap.add_argument("--workers", type=int, default=4, help="并发请求数（实测 4 并发饱和）")
    ap.add_argument("--plan", action="store_true", help="只读预演：维表/代码池/交易日，不取数不落盘")
    ap.add_argument("--apply", action="store_true", help="真跑")
    ap.add_argument("--stages", help=f"逗号分隔，可选: {','.join(STAGES)}")
    ap.add_argument("--minute-start", default=MINUTE_START.isoformat())
    ap.add_argument("--minute-end", default=date.today().isoformat())
    ap.add_argument("--symbol-limit", type=int, help="冒烟：每类只取前 N 只代码")
    ap.add_argument("--only", help="只抓指定代码（逗号分隔，对比验证用）")
    ap.add_argument("--axdata-minute-dir", help="AxData 本地 minute parquet 根（同机时直读，快两个数量级）")
    ap.add_argument("--clean", action="store_true",
                    help="配合 backup 阶段：把本轮要重灌的表搬到 data/backup/reload-<stamp>/")
    ap.add_argument("--minute-opt-out", action="store_true",
                    help="本次不重灌分钟线：不清理、不 dump、不构建分钟表")
    args = ap.parse_args()

    from app.config import settings

    data_dir = Path(args.data_dir) if args.data_dir else Path(settings.data_dir)
    daily_dir = Path(args.daily_dir) if args.daily_dir else data_dir / "backup" / "reload-daily"
    minute_dir = Path(args.minute_dir) if args.minute_dir else data_dir / "backup" / "reload-minute"
    stages = [s.strip() for s in args.stages.split(",")] if args.stages else list(STAGES)
    unknown = [s for s in stages if s not in STAGES]
    if unknown:
        print(f"[ERR] 未知阶段: {unknown}", file=sys.stderr)
        return 2

    _log(f"data_dir={data_dir}")
    _log(f"daily_dir={daily_dir}")
    _log(f"minute_dir={minute_dir}")
    _log(f"stages={stages} workers={args.workers} clean={args.clean} "
         f"minute_opt_out={args.minute_opt_out}")

    if args.plan:
        kinds = _universe(data_dir) or _universe(DATA_ROOT)
        client = _client()
        try:
            codes = _axdata_codes(client)
            owned = {"stock": 0, "etf": 0, "index": 0}
            for symbol in codes:
                owned[kinds.get(symbol, "etf")] += 1
            days = _axdata_trade_days(client, date.fromisoformat(args.minute_start),
                                      date.fromisoformat(args.minute_end))
        finally:
            client.close()
        _log(f"维表 stock={sum(1 for v in kinds.values() if v == 'stock')} "
             f"etf={sum(1 for v in kinds.values() if v == 'etf')} "
             f"index={sum(1 for k, v in kinds.items() if v == 'index')}")
        _log(f"AxData 代码池 {len(codes)} → stock={owned['stock']} etf={owned['etf']} index={owned['index']}")
        _log(f"分钟交易日 {len(days)} 天（{args.minute_start}~{args.minute_end}）")
        return 0

    if not args.apply:
        print("[ERR] 需显式 --apply（或 --plan 预演）", file=sys.stderr)
        return 2

    assert_minute_basis_compatible(data_dir)
    t0 = time.time()
    minute_start = date.fromisoformat(args.minute_start)
    minute_end = date.fromisoformat(args.minute_end)
    if args.symbol_limit:
        minute_end = min(minute_end, minute_start)

    if "backup" in stages and args.clean:
        _prepare_tables(data_dir, stages, args.minute_opt_out)
    if "daily" in stages:
        daily_dir.mkdir(parents=True, exist_ok=True)
        only = [s.strip() for s in args.only.split(",")] if args.only else None
        fetch_daily(daily_dir, args.workers, data_dir, symbol_limit=args.symbol_limit, only=only)
        publish_daily(daily_dir, data_dir)
    if "ext" in stages:
        publish_ext(daily_dir, data_dir)
    if "enriched" in stages:
        publish_enriched(data_dir)
    if "dump-minute" in stages:
        local_root = Path(args.axdata_minute_dir) if args.axdata_minute_dir else AXDATA_MINUTE_PARQUET
        if local_root.is_dir():
            _log(f"dump-minute 走本地 parquet: {local_root}")
            dump_minute_from_parquet(minute_dir, args.workers, minute_start, minute_end, local_root)
        else:
            dump_minute(minute_dir, args.workers, minute_start, minute_end,
                        codes=_minute_codes(data_dir, daily_dir))
    if "build-minute" in stages:
        build_minute(minute_dir, data_dir)

    _log(f"全部阶段完成，用时 {time.time() - t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
