"""当日分时定期落盘 — AxData 盘中分钟表为主源, gtimg 补缺, intraday_buffer 兜底。

数据源优先级 (source 列标记):
1. AxData `minute_live` (盘中分钟表, 上游同为腾讯 mkline, 手口径, 原始价)
   → source="axdata"; 股票池 5891 只按 300 只/块 5 线程并发, 实测 ≈25s/轮
     (ETF 池 2250 只另算 ≈10s; 整轮端到端含落盘/聚合实测 ≈52s)
2. AxData 未覆盖的标的 (新上市 LOF/REIT/停牌边缘) → gtimg mkline 逐只补
   → source="gtimg"; 今天实测约 54 只股票 + 123 只 ETF
3. gtimg 也失败的股票 → intraday_buffer 快照合成 (近似口径) → source="intraday_buffer"
4. 都没有 → 不写

取数源由偏好 `intraday_minute_source` 决定 (`axdata` 默认 / `gtimg` 回退旧行为),
见 `services/preferences.get_intraday_minute_source()`。切换只影响**取数**:
落盘表、写入函数、ETF 日K聚合链路与读取端语义完全不变。

历史沿革: 2026-11-10 之前主源是直连 gtimg (7330 只 40 线程 ≈ 4~5 分钟/轮,
几乎跑满 300s 落盘间隔)。换成 AxData 后请求数从 7330 降到 ~21, 单轮耗时降到
~40s; 代价是新鲜度受 AxData 自己的采集节奏约束 (其 minute_live 也是 300s 一轮),
且多了一个本地依赖 —— 故 gtimg 必须保留为补缺/兜底路径。

**按资产分表 (2026-10-23 对齐上游原生口径)**
------------------------------------------
`kline_minute` / `kline_etf_minute` 的分离是**上游原生设计** (v0.1.60 引入，
`d832d8ed`；v0.1.70 `1086e839` 补全)，不是二开：
  - `repository.py::_minute_glob_for(asset_type)` — "ETF 分钟数据独立存储于 kline_etf_minute"
  - `repository.py::latest_minute_date` — `"kline_etf_minute" if asset_type == "etf" else ...`
  - 读取端点 `/api/kline/minute` 用 `resolve_asset_type()` 分流
故本模块必须分表写入，否则 ETF 分钟写进 stock 表后，读侧按 asset_type 查不到。

标的池来源不同:
  - 股票: `repo.get_instruments()` 全量维表（2026-10-26 起；**不依赖实时行情**）
  - ETF/LOF: `repo.get_etf_instruments()` 全量维表
ETF 无 buffer 兜底（buffer 不跟踪 ETF），gtimg 失败即跳过。

⚠️ 标的池与实时行情解耦（2026-10-26 事故）：
  原股票池取 `quote_service.intraday_buffer._bars`，而 buffer 由实时轮询喂数据 →
  实时行情一关，池子变空列表，股票段整段被跳过（当天 13:00 后 ETF 更新到 13:54，
  股票却停在 11:30）。取数链路 gtimg mkline 与实时行情无关，纯属实现耦合，已改。
  buffer 现在**只作 gtimg 失败时的兜底源**，不再决定拉哪些标的。

幂等: `_write_minute_partition` unique(symbol,datetime,keep="last") — 同一 5min tick 内
gtimg 数据自然覆盖上一轮 buffer 数据; source 列随行更新。
当日分区定稿原则: gtimg 落定后当日分区不再被 buffer 覆盖 (keep="last" 顺序保证)。

复权口径: gtimg 原始价落盘; 读取端走既有 minute_adjust 机制 (forward 投影)。
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import polars as pl

from app.market_time import cn_today, in_continuous_session

logger = logging.getLogger(__name__)

# 落盘间隔 (秒): 用户定稿 5 分钟
PERSIST_INTERVAL_SECONDS = 300

# gtimg 并发: 2026-10-23 由 20 提升到 40 —— ETF 并入后单轮标的从 5570 增至 7330 只。
# 实测 300 只/请求无异常、无限频；40 线程下 7330 只约 4~5 分钟/轮。
_GTIMG_WORKERS = 40

# AxData 取数参数 (2026-11-10 实测):
#   300 只/块 × 5 线程 → 股票池 5891 只 125 万行, 实测 22s/轮
#   (ETF 池另算, 2250 只 8 块 ≈ 6s)。
# 块大小由**行数上限**倒推, 不是随手取的:
#   `minute_live` 单标的单日 ≤242 根, 300 只 × 242 = 72,600 行,
#   相对源端上限 100,000 留 27% 余量。400 只/块会到 96,800 行 (余量仅 3%),
#   一旦上游多出一根 (如补 09:25 竞价根) 就会触顶截断。
# ⚠️ 必须显式传 `limit`, 不能省略: 源端 Pydantic 默认 `limit=1000`, 省略字段
# 会静默只回 1000 行 —— 2026-11-10 端到端实测到过 (每股只剩 2.7 根, 表面成功)。
# 因此这里既传上限, 又用 `count >= limit` 判截断, 触顶即整块回落 gtimg。
#
# 并发度实测 (同一份 20 块 / 5891 只):
#   2 线程 55s / 3 线程 45s / 4 线程 24s / 5 线程 22s / 6 线程 23s。
#   AxData 是单进程 FastAPI + DuckDB, 再往上加线程只会互相争 CPU, 5 是拐点。
#   注意: AxData 自己的 300s 采集任务在跑时, 单块会从 2s 涨到 7~10s, 整轮
#   随之到 60s 上下 —— 那是外部争抢, 不是本模块的问题。
_AXDATA_CHUNK = 300
_AXDATA_LIMIT = 100_000
_AXDATA_WORKERS = 5
# 单块 300 只 × 242 根 ≈ 7.3 万行, 实测 1~8s (取决于 AxData 采集任务是否在跑);
# 留 120s 上限防大块/慢盘拖死整轮。
_AXDATA_TIMEOUT_S = 120.0
_AXDATA_FIELDS = [
    "ts_code", "trade_date", "minute_time",
    "open", "high", "low", "close", "vol", "amount", "vol_unit",
]

_SOURCE_AXDATA = "axdata"
_SOURCE_GTIMG = "gtimg"
_SOURCE_BUFFER = "intraday_buffer"
# 当日日K 由分钟聚合而来, 次日由 daily_pipeline 的官方数据覆盖。
# 加 source 列是为了可追溯: 读取端 scan_parquet_compat 已设 extra_columns="ignore",
# 历史分区无此列时补 null, 不影响任何读取路径。
_SOURCE_GTIMG_AGG = "gtimg_agg"

# 分钟K 分表名:
#   canonical (`kline_minute` / `kline_etf_minute`) 是上游原生设计 (v0.1.60),
#   `*_live` 后缀的两张表是**本仓 2026-11-07 `d319ece8` 自建**的盘中层, 非上游。
#   repository._minute_glob_for / latest_minute_date 按 asset_type 选表,
#   读取端点 /api/kline/minute 用 resolve_asset_type() 分流 (canonical 优先, live 补缺)。
# ETF 分钟若写进 kline_minute, 读侧按 asset_type="etf" 去 kline_etf_minute 查不到。
#
# 2026-11-07 起盘中只写 live 表：canonical 由盘后 LGDB 回补/官方同步发布，
# canonical 一旦有该日分区，读取端自动忽略 live，避免盘中快照覆盖正式数据。
_MINUTE_TABLE_STOCK = "kline_minute_live"
_MINUTE_TABLE_ETF = "kline_etf_minute_live"


def _persist_schema_frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )


def _aggregate_minute_to_daily(df: pl.DataFrame, trade_date) -> pl.DataFrame:
    """当日分钟K → 当日日K (8 列, 与 kline_etf_daily 既有 schema 严格一致)。

    为什么需要 (2026-10-23): ETF 当日日K 原本没有任何写入路径 ——
    `quote_service` 的 `flush_live_daily_asset("etf", ...)` 是死代码,
    因为 `etf_records` 从 fuyao 快照里筛 ETF, 而 fuyao 快照只含股票 (交集恒 0)。
    结果 `kline_etf_daily` 当日分区始终缺失, 页面上 ETF 日K 要等次日 LGDB 回补。

    口径 (实测 2026-10-22 与官方日K 对照, 1699 只):
      close  100% 完全一致
      open   99.3% / high 98.6% / low 99.9% / volume 99.9% 在 0.5% 误差内
    差异来源: 官方日K 含 09:25 集合竞价极值, 而分钟根从 09:30 起。

    覆盖策略: 次日 15:35 `daily_pipeline` 的 sync_and_persist_etf_daily 会重拉
    一年窗口并以 keep="last" 覆盖为官方口径 (见 _optimistic_upsert_partition)。
    故本函数产出的是"盘中可用、收盘近似、次日转正"的值。

    source 列: 标 `gtimg_agg`, 与官方数据区分。历史分区无此列时读取端补 null ——
    `parquet.py::scan_parquet_compat` 已设 `extra_columns="ignore"` /
    `missing_columns="insert"`, 且 DuckDB 视图用 `union_by_name=true`, 两者都容忍列差异。

    amount 只累加 volume>0 的行 (2026-11-10 修)。
    根因在 `gtimg_minute.fetch_minute_amounts` 的累计额差分 (回退被当成重置,
    整日累计额落到单根); 该处已修, 这里是第二道防线: 分钟行若出现
    `volume=0 且 amount>0`, 该 amount 必然不是这一分钟的成交额
    (2026-11-06 实测 120 条 / 86 只 / 合计 21.1 亿元), 累加进来会把日K
    金额放大到两个数量级。过滤后日K amount 与 TDX 独立源差 <1%。
    """
    if df.is_empty():
        return pl.DataFrame()
    agg = df.group_by("symbol").agg([
        pl.col("open").sort_by("datetime").first().alias("open"),
        pl.col("high").max().alias("high"),
        pl.col("low").min().alias("low"),
        pl.col("close").sort_by("datetime").last().alias("close"),
        pl.col("volume").sum().alias("volume"),
        # 只累加有成交量的分钟: volume=0 的行 amount 不可信 (见 docstring)。
        pl.when(pl.col("volume") > 0)
        .then(pl.col("amount"))
        .otherwise(0.0)
        .sum()
        .alias("amount"),
    ])
    return agg.with_columns(
        pl.lit(trade_date).cast(pl.Date).alias("date"),
        pl.lit(_SOURCE_GTIMG_AGG).alias("source"),
    ).select(
        ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "source"]
    ).sort("symbol")


# ETF enriched 存储列 (12 列; 不含 turnover_rate/consecutive_*,
# 因为 ETF 走 instruments=None 路径, 那三列在 ETF 上恒为 null/0, 已于 2026-10-23 删除)
_ETF_ENRICHED_COLS = [
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low", "quote_ts",
]

# enriched 计算所需的 warmup 自然日 (与 index_sync 的 150 天一致, 覆盖 ma60 等长周期)
_ENRICHED_WARMUP_DAYS = 150


def _build_etf_enriched_daily(
    repo, trade_date, today_daily: pl.DataFrame | None = None,
) -> pl.DataFrame | None:
    """当日 ETF 日K → enriched 当日分区 (12 列, 与 kline_etf_enriched 既有 schema 一致)。

    为什么需要: 读取端点 `/api/kline/daily` 对 ETF 走 `get_etf_daily`,
    而它实际扫的是 **kline_etf_enriched** (见 `_scan_etf_daily_symbol` →
    `_etf_enriched_glob`), 不是 kline_etf_daily。只写 raw 日K 页面依然读不到。

    口径: 与 index_sync 的 ETF 分支一致 —— `compute_enriched(hist, factors=None,
    instruments=None)`。不传 instruments 是刻意的: 避免给 ETF 套用 A股涨跌停/连板逻辑。
    factors=None 表示不复权 (ETF 无独立复权表; 读取端走 minute_adjust/daily adjust 投影)。

    成本: 全量 2062 只 × 151 分区 ≈ 0.6s, 5 分钟 tick 一次可接受。
    """
    from app.indicators.pipeline import compute_enriched

    base = repo.store.data_dir / "kline_etf_daily"
    live_base = repo.store.data_dir / "kline_etf_daily_live"
    # 取最近 _ENRICHED_WARMUP_DAYS 个分区做 warmup (ma60 等长周期指标需要)
    frames: list[pl.DataFrame] = []
    # live 先、当日聚其次、canonical 最后；keep="last" 让 canonical 同日胜出。
    for root in (live_base,):
        if not root.is_dir():
            continue
        dirs = sorted(p for p in root.glob("date=*") if p.is_dir())[-_ENRICHED_WARMUP_DAYS:]
        for d in dirs:
            part = d / "part.parquet"
            if not part.exists():
                continue
            try:
                frames.append(pl.read_parquet(part))
            except Exception:  # noqa: BLE001 — 单个坏分区不阻断
                continue
    if today_daily is not None and not today_daily.is_empty():
        frames.append(today_daily)
    if base.is_dir():
        dirs = sorted(p for p in base.glob("date=*") if p.is_dir())[-_ENRICHED_WARMUP_DAYS:]
        for d in dirs:
            part = d / "part.parquet"
            if not part.exists():
                continue
            try:
                frames.append(pl.read_parquet(part))
            except Exception:  # noqa: BLE001 — 单个坏分区不阻断
                continue
    if not frames:
        return None
    hist = pl.concat(frames, how="diagonal_relaxed").unique(
        subset=["symbol", "date"], keep="last",
    )
    enr = compute_enriched(hist, factors=None, instruments=None)
    # quote_ts: 盘中快照时间戳(ms)。compute_enriched 不产出该列, 由写入方补。
    import time as _time
    enr = enr.with_columns(pl.lit(int(_time.time() * 1000)).cast(pl.Int64).alias("quote_ts"))
    out = enr.filter(pl.col("date") == trade_date)
    if out.is_empty():
        return None
    keep = [c for c in _ETF_ENRICHED_COLS if c in out.columns]
    return out.select(keep).sort("symbol")


def _fetch_gtimg_rows(symbols: list[str]) -> tuple[dict[str, list[dict]], list[str]]:
    """并发拉 gtimg 分钟K。返回 (成功 {symbol: rows}, 失败 symbols)。"""
    from app.services.gtimg_minute import fetch_minute_bars_with_amount

    ok: dict[str, list[dict]] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=_GTIMG_WORKERS) as pool:
        futs = {pool.submit(fetch_minute_bars_with_amount, s): s for s in symbols}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                rows = fut.result()
            except Exception as e:  # noqa: BLE001
                logger.debug("gtimg fetch %s error: %s", sym, e)
                failed.append(sym)
                continue
            if rows:
                ok[sym] = rows
            else:
                failed.append(sym)
    return ok, failed


def _fetch_axdata_rows(
    symbols: list[str], trade_date: date,
) -> tuple[dict[str, list[dict]], list[str]]:
    """从 AxData `minute_live` 读当日分钟K。返回 (成功 {symbol: rows}, 缺失 symbols)。

    为什么读 `minute_live` 而不是 `minute`
    -------------------------------------
    `minute` 是盘后 ingest 的正式表, 盘中恒空 (TSP 的 minute_refresh 现在就是
    撞在这上面, 每轮 `intraday full returned no data`)。`minute_live` 是 AxData
    自己按分钟聚合的盘中表, 与本模块要写的内容语义完全一致。

    口径与容错
    ----------
    - 行转换走 `mapping.minute_from_rows`: 复用 symbol 归一 (含 920xxx 北交所
      覆盖源端后缀)、`vol_unit` 严格校验 (非 lot 直接抛错)、amount 恒等。
    - 单块异常只让该块 (300 只) 回落到 gtimg, 不拖垮整轮。
    - 只保留 `trade_date` 当日的根: AxData 会同时保留昨天, 落错日会污染分区。

    分块与限流: 300 只/块 × 5 线程, 显式 `limit=_AXDATA_LIMIT` (10 万行)。
    300 × 242 ≈ 7.3 万行, 留 27% 余量; 返回行数触顶即判截断, 整块回落 gtimg,
    绝不静默用半份数据落盘 (详见 `_AXDATA_CHUNK` 注释)。
    """
    from app.plugins.axdata import mapping
    from app.plugins.axdata.client import AxDataClient

    if not symbols:
        return {}, []

    client = AxDataClient(timeout=_AXDATA_TIMEOUT_S)
    day = trade_date.strftime("%Y%m%d")
    chunks = [symbols[i:i + _AXDATA_CHUNK] for i in range(0, len(symbols), _AXDATA_CHUNK)]
    ok: dict[str, list[dict]] = {}
    failed: list[str] = []
    lock = threading.Lock()

    def _one(chunk: list[str]) -> None:
        try:
            rows, count = client.query(
                "minute_live",
                fields=_AXDATA_FIELDS,
                filters={"ts_code": chunk},
                start_date=day,
                end_date=day,
                limit=_AXDATA_LIMIT,
            )
            if count >= _AXDATA_LIMIT:
                raise RuntimeError(
                    f"返回 {count} 行触顶 {_AXDATA_LIMIT}, 疑似截断"
                )
            frame = mapping.minute_from_rows(rows, asset_type="stock", source=_SOURCE_AXDATA)
        except Exception as e:  # noqa: BLE001 — 单块失败只回落该块
            logger.warning("axdata minute_live 块失败 (%d 只), 回落 gtimg: %s", len(chunk), e)
            with lock:
                failed.extend(chunk)
            return
        if frame.is_empty():
            with lock:
                failed.extend(chunk)
            return
        # `source` 由 `mapping.minute_from_rows` 在出口落成实体列，这里不再手工补 ——
        # 补列会掩盖「出口丢列」，正是 2026-11-09 全分区 source 为空的成因。
        # 只需把 datetime 转成 gtimg 侧的行内字符串口径。
        frame = frame.with_columns(
            pl.col("datetime").dt.strftime("%Y-%m-%d %H:%M:%S").alias("datetime"),
        )
        got: dict[str, list[dict]] = {}
        for row in frame.rows(named=True):
            got.setdefault(row["symbol"], []).append(row)
        with lock:
            ok.update(got)
            failed.extend(s for s in chunk if s not in got)

    try:
        with ThreadPoolExecutor(max_workers=_AXDATA_WORKERS) as pool:
            list(pool.map(_one, chunks))
    finally:
        client.close()
    return ok, failed


def persist_buffer_snapshot(repo, quote_service, *, force: bool = False) -> dict:
    """当日分钟K落盘: 股票 + ETF 双池, AxData 主源 (可回退 gtimg), 按资产分表写。

    - 股票   → `kline_minute`      (标的池取 instruments 维表; buffer 仅作 gtimg 失败兜底)
    - ETF/LOF → `kline_etf_minute`  (上游原生分表; buffer 不跟踪 ETF, 无兜底)

    取数源由偏好 `intraday_minute_source` 决定: `axdata`(默认) 读 AxData `minute_live`,
    其未覆盖的标的回落 gtimg; `gtimg` 保持 2026-11-10 之前的旧行为。

    repo: KlineRepository (取 store.data_dir 定位两表, 取 stock/ETF 维表)
    quote_service: 含 intraday_buffer 实例 (dump_all 导出, 仅股票兜底源;
                   实时行情关闭时该缓冲为空, 兜底段自动跳过)
    force: True 时跳过连续竞价时段检查 (收盘收尾/手动触发用)。

    返回 {ok, date, source_stat, written, symbols, reclassified, skipped_reason,
          fetch_source, fetch_stat}。
    """
    from app.services.kline_sync import _write_minute_partition
    from app.services import preferences

    buffer = getattr(quote_service, "intraday_buffer", None)

    if not force and not in_continuous_session():
        return {"ok": False, "skipped_reason": "not_in_session"}

    trade_date: date = cn_today()
    today_prefix = trade_date.isoformat()
    stock_dir = repo.store.data_dir / _MINUTE_TABLE_STOCK
    etf_dir = repo.store.data_dir / _MINUTE_TABLE_ETF
    fetch_source = preferences.get_intraday_minute_source()

    # ── 标的池 ────────────────────────────────────────────────────
    # 股票: **全量 instruments 维表**, 不依赖 intraday_buffer。
    #
    # 2026-10-26 修: 原实现取 `buffer._bars.keys()`, 而 buffer 由 quote_service
    # 实时轮询喂数据 —— 实时行情一关, 池子就是空列表, 股票段整段被跳过
    # (当天 13:00 后 ETF 正常更新到 13:54, 股票却停在 11:30, 就是这个原因)。
    # 但取数链路 (gtimg mkline) 与实时行情毫无关系, 纯属实现耦合, 故改为
    # 与 ETF 段同口径: 直接从维表取全量。代价是多拉少量停牌标的 (~353 只 /
    # 5568 ≈ 6%), 换来「落盘不随实时开关变化」的可预测行为。
    stock_symbols: list[str] = []
    try:
        stock_inst = repo.get_instruments()
        if not stock_inst.is_empty() and "symbol" in stock_inst.columns:
            stock_symbols = stock_inst["symbol"].cast(pl.Utf8).to_list()
    except Exception as e:  # noqa: BLE001 — 维表异常不阻断 ETF 落盘
        logger.warning("股票维表读取失败, 本轮跳过股票分钟: %s", e)

    # ETF/LOF: 全量维表 (同样不依赖 buffer)
    etf_symbols: list[str] = []
    etf_set: set[str] = set()
    try:
        etf_inst = repo.get_etf_instruments()
        if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
            etf_symbols = etf_inst["symbol"].cast(pl.Utf8).to_list()
            etf_set = set(etf_symbols)
    except Exception as e:  # noqa: BLE001 — ETF 维表异常不阻断股票落盘
        logger.warning("ETF 维表读取失败, 本轮跳过 ETF 分钟: %s", e)

    # 防重: 维表间若出现重叠 (理论上 instruments 不含 ETF), 剔除以避免写错表
    reclassified = [s for s in stock_symbols if s in etf_set]
    if reclassified:
        logger.warning("股票池中出现 %d 只 ETF, 已剔除 (避免写错表)", len(reclassified))
        stock_symbols = [s for s in stock_symbols if s not in etf_set]

    fetch_stat: dict[str, int] = {}

    def _fetch(symbols: list[str], label: str) -> tuple[list[dict], list[str]]:
        """拉取并只保留当日根。返回 (当日行, 失败标的)。

        主源按偏好选择; axdata 模式下主源未覆盖的标的自动回落 gtimg,
        所以「失败标的」只包含两条路都没拿到的代码。
        """
        if not symbols:
            return [], []

        ok_map: dict[str, list[dict]] = {}
        failed: list[str] = list(symbols)
        if fetch_source == _SOURCE_AXDATA:
            try:
                ax_ok, ax_missing = _fetch_axdata_rows(symbols, trade_date)
            except Exception as e:  # noqa: BLE001 — AxData 整体不可用 → 全量回落 gtimg
                logger.warning("axdata %s 分钟取数失败, 整轮回落 gtimg: %s", label, e)
                ax_ok, ax_missing = {}, list(symbols)
            ok_map.update(ax_ok)
            fetch_stat[f"{label}:{_SOURCE_AXDATA}"] = sum(len(v) for v in ax_ok.values())
            fetch_stat[f"{label}:{_SOURCE_AXDATA}:symbols"] = len(ax_ok)
            failed = list(ax_missing)
            if ax_missing:
                logger.info(
                    "axdata %s 未覆盖 %d 只, 回落 gtimg 补缺", label, len(ax_missing),
                )

        if failed:
            gt_ok, gt_failed = _fetch_gtimg_rows(failed)
            ok_map.update(gt_ok)
            fetch_stat[f"{label}:{_SOURCE_GTIMG}"] = sum(len(v) for v in gt_ok.values())
            fetch_stat[f"{label}:{_SOURCE_GTIMG}:symbols"] = len(gt_ok)
            failed = gt_failed

        rows: list[dict] = []
        # 只落当日根: mkline 320 根窗口会溢出到昨日午后, 昨日部分交由 LGDB 盘后官方数据
        for _sym, rs in ok_map.items():
            rows.extend(r for r in rs if r["datetime"].startswith(today_prefix))
        logger.info("%s %s 分钟拉取: ok=%d failed=%d 当日根=%d",
                    fetch_source, label, len(ok_map), len(failed), len(rows))
        # 失败清单必须落日志：日K由分钟聚合而来，失败标的当天就没有行，
        # 只记计数的话事后无法回答「缺哪几只」，也就无法定向重试。
        # 见 docs/archive/data-remediation-plan-2026-11-05.md R3。
        if failed:
            preview = ", ".join(failed[:50])
            logger.warning("%s %s 失败标的 %d 只: %s%s", fetch_source, label, len(failed), preview,
                           " …" if len(failed) > 50 else "")
        return rows, failed

    total_written = 0
    source_stat: dict[str, int] = {}

    # ── ① 股票: 主源 (axdata/gtimg) → kline_minute ────────────────
    stock_rows, stock_failed = _fetch(stock_symbols, "股票")
    if stock_rows:
        df = _persist_schema_frame(stock_rows)
        written = _write_minute_partition(df, stock_dir, writer="minute_pipeline")
        total_written += written
        # source 列随行落盘 (axdata / gtimg), 这里按实际来源分桶统计
        for src, cnt in df.group_by("source").len().rows():
            source_stat[str(src)] = int(cnt)
        logger.info("股票 %s 落盘: rows=%d symbols=%d written=%d sources=%s",
                    fetch_source, df.height, df["symbol"].n_unique(), written, source_stat)

    # ── ② 股票兜底: buffer 快照合成 → kline_minute ────────────────
    # 仅在实时行情开启 (buffer 有数据) 时生效; 实时关闭时 buffer 为空,
    # dump_all() 返回空表, 本段自然跳过 (不再依赖缓冲池是否被喂过)。
    if buffer is not None and stock_failed:
        buf_all = buffer.dump_all()
        if not buf_all.is_empty():
            buf_df = buf_all.filter(pl.col("symbol").is_in(stock_failed))
            if not buf_df.is_empty():
                df = buf_df.with_columns(
                    pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
                )
                written = _write_minute_partition(
                    df, stock_dir, writer="minute_pipeline"
                )
                total_written += written
                source_stat[_SOURCE_BUFFER] = int(df.height)
                logger.info("股票 buffer 兜底落盘: rows=%d symbols=%d written=%d",
                            df.height, buf_df["symbol"].n_unique(), written)

    # ── ③ ETF/LOF: 主源 (axdata/gtimg) → kline_etf_minute ────────
    # 无 buffer 兜底: intraday_buffer 只累积股票, ETF 失败即跳过本轮, 不清空旧分区。
    etf_rows, etf_failed = _fetch(etf_symbols, "ETF")
    if etf_rows:
        df = _persist_schema_frame(etf_rows)
        written = _write_minute_partition(df, etf_dir, writer="minute_pipeline")
        total_written += written
        for src, cnt in df.group_by("source").len().rows():
            source_stat[f"etf:{src}"] = int(cnt)
        logger.info("ETF %s 落盘: rows=%d symbols=%d written=%d failed=%d",
                    fetch_source, df.height, df["symbol"].n_unique(), written, len(etf_failed))

        # ── ④ 当日分钟聚合 → kline_etf_daily_live 当日分区 ─────────
        # ETF 当日日K 原本无写入路径 (quote_service 的 etf 分支是死代码, 见
        # _aggregate_minute_to_daily docstring)。这里用已落盘的分钟数据聚合,
        # 让交易期间的 ETF 日K 与股票一样实时可用; 次日被 daily_pipeline 覆盖为官方口径。
        try:
            daily_df = _aggregate_minute_to_daily(df, trade_date)
            if not daily_df.is_empty():
                repo.append_live_daily_asset("etf", daily_df)
                source_stat["etf_daily_agg"] = int(daily_df.height)
                logger.info("ETF 当日日K聚合落 live: rows=%d symbols=%d (盘后由 daily_pipeline 发布 canonical)",
                            daily_df.height, daily_df["symbol"].n_unique())
                # 同步生成 enriched —— 读取端点扫的是 kline_etf_enriched, 只写 raw 页面读不到
                enr_df = _build_etf_enriched_daily(repo, trade_date, daily_df)
                if enr_df is not None and not enr_df.is_empty():
                    repo.append_live_enriched_asset("etf", enr_df)
                    source_stat["etf_enriched_agg"] = int(enr_df.height)
                    logger.info("ETF 当日 enriched 聚合落 live: rows=%d symbols=%d",
                                enr_df.height, enr_df["symbol"].n_unique())
        except Exception as e:  # noqa: BLE001 — 聚合失败不影响分钟主链路
            logger.warning("ETF 当日日K/enriched 聚合失败: %s", e)

    if not source_stat:
        return {
            "ok": False, "skipped_reason": "no_data", "date": today_prefix,
            "symbols": {"stock": len(stock_symbols), "etf": len(etf_symbols)},
            "reclassified": len(reclassified),
            "fetch_source": fetch_source, "fetch_stat": fetch_stat,
        }

    return {
        "ok": True,
        "date": today_prefix,
        "source_stat": source_stat,
        "written": total_written,
        "symbols": {"stock": len(stock_symbols), "etf": len(etf_symbols)},
        "reclassified": len(reclassified),
        "fetch_source": fetch_source,
        "fetch_stat": fetch_stat,
    }
