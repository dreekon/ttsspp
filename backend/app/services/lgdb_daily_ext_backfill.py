#!/usr/bin/env python3
"""LGDB 日K 扩展字段回补 -> TSP kline_daily_ext (新表, 不改动 kline_daily)。

背景
----
TSP 的 kline_daily 只有 symbol/date/open/high/low/close/volume/amount/quote_ts，
而 LGDB 日k 有 20 个字段。本脚本把 TSP **原本没有** 的 12 个字段单独落到新表
`kline_daily_ext`，关联键 (symbol, date)，与 kline_daily 完全一致：
    SELECT ... FROM kline_daily d
    LEFT JOIN kline_daily_ext e USING (symbol, date)
原表结构零改动，官方升级不会冲突。

单位契约 (实测确认, 2026-10-21)
-------------------------------
LGDB volume 单位=股, TSP kline_daily/kline_minute 单位=手, 恒定相差 100x。
LGDB amount 与 TSP amount 一致。
本表额外给出 volume_hand = LGDB volume/100，与 kline_daily.volume 同口径，
避免使用者误用。

用法
----
    python lgdb_daily_ext_backfill.py 2026-10-21                # 单日
    python lgdb_daily_ext_backfill.py 2000-01-04 2026-10-21     # 区间
    python lgdb_daily_ext_backfill.py --dates 2026-10-20,2026-10-21
    python lgdb_daily_ext_backfill.py 2026-10-21 --limit 50     # 冒烟
    python lgdb_daily_ext_backfill.py 2026-10-21 --dry-run

幂等: 按 (symbol, date) 去重，重跑覆盖同分区，不会产生重复行。
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import httpx
import polars as pl

from app.price_limits import exchange_ref_close
from app.services.lgdb_date_index import load_date_index
from app.services.lgdb_endpoint import LGDB_URL

logger = logging.getLogger(__name__)

TABLE = "kline_daily_ext"          # 股票（与 kline_daily 对齐）
ETF_TABLE = "kline_etf_daily_ext"  # ETF（与 kline_etf_daily 对齐）
# 2026-10-23: kline_fund_daily_ext 已废弃, LOF/封闭基金并入 kline_etf_daily_ext
FUND_TABLE = "kline_etf_daily_ext"  # 保留别名兼容旧调用, 实为 ETF 表
WORKERS = 12

# LGDB 有、TSP kline_daily 没有的字段（date/code/name/open/high/low/close/
# volume/amount 原表已有；name 走 instruments 维表不重复存）
EXT_FIELDS = [
    "pre_close",
    "turnover",
    "pct_chg",
    "amplitude",
    "is_st",
    "vol_ratio",
    "total_share",
    "float_share",
    "total_mv",
    "float_mv",
    "pe_ttm",
    "pb",
]

SCHEMA = {
    "symbol": pl.Utf8,        # 与 kline_daily.symbol 完全一致 (000001.SZ)
    "date": pl.Date,          # 与 kline_daily.date 一致
    "pre_close": pl.Float64,  # 昨收(元)
    "ref_close": pl.Float64,  # 交易所除权参考价(= pct_chg 分母; 股票由 close/pct_chg 计算)
    "turnover": pl.Float64,   # 换手率(%)
    "pct_chg": pl.Float64,    # 涨跌幅(%)
    "amplitude": pl.Float64,  # 振幅(%)
    "is_st": pl.Boolean,      # 是否 ST
    "vol_ratio": pl.Float64,  # 量比
    "total_share": pl.Int64,  # 总股本(股)
    "float_share": pl.Int64,  # 流通股本(股)
    "total_mv": pl.Int64,     # 总市值(元)
    "float_mv": pl.Int64,     # 流通市值(元)
    "pe_ttm": pl.Float64,     # 市盈率TTM
    "pb": pl.Float64,         # 市净率
    "volume_hand": pl.Float64,  # = LGDB volume/100，与 kline_daily.volume 同口径
    "source": pl.Utf8,        # 来源标记 lgdb
}

INT_FIELDS = ("total_share", "float_share", "total_mv", "float_mv")

_TLS = threading.local()


def _client() -> httpx.Client:
    """线程本地 httpx client。

    httpx.Client 的连接池不是线程安全的：多线程共用同一个 Client 会抛
    `[Errno 9] Bad file descriptor`（本脚本实测踩到）。每个线程持有自己的
    Client，避免竞争。
    """
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(15.0, read=120.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )
        _TLS.client = c
    return c


def resolve_data_dir() -> Path:
    """定位 TSP data 目录。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings  # type: ignore

        return Path(settings.data_dir)
    except Exception:  # noqa: BLE001
        here = Path(__file__).resolve()
        for up in here.parents:
            cand = up / "data"
            if (cand / "kline_daily").is_dir():
                return cand
        raise SystemExit("找不到 TSP data 目录，请检查运行位置") from None


def load_symbol_sets(data_dir: Path) -> tuple[set[str], set[str]]:
    """读 TSP 股票/ETF 的权威 symbol 集合，用于把 LGDB 的记录分流。

    LGDB 的 `日k` 表把股票、ETF、LOF 混在一起（同一天 7584 条里，
    股票仅 ~5567），必须按 TSP 维表归类，不能凭代码段猜。

    2026-11-06: 之前用 `kline_daily` 历史并集当股票域，导致曾出现在股票表里的
    LOF 被永久判成股票，扩展行持续写进 `kline_daily_ext`。现改为维表优先：
    `instruments_etf` 是 ETF 权威，`instruments` 是股票权威，两者重叠时以 ETF
    为准（与 `resolve_asset_type` 的判定顺序一致）。维表缺失时才退回历史并集。
    """

    def _dimension_symbols(name: str) -> set[str]:
        base = data_dir / name
        for path in (base / f"{name}.parquet", base / "part.parquet"):
            if not path.exists():
                continue
            try:
                return set(
                    pl.read_parquet(path, columns=["symbol"])["symbol"]
                    .cast(pl.Utf8)
                    .to_list()
                )
            except Exception as exc:  # noqa: BLE001 — 维表坏时退回历史并集
                logger.warning("读取维表 %s 失败, 退回历史日K并集: %s", path, exc)
        return set()

    def _historical_symbols(sub: str) -> set[str]:
        root = data_dir / sub
        out: set[str] = set()
        if not root.is_dir():
            return out
        for part in root.glob("date=*/part.parquet"):
            try:
                out.update(
                    pl.read_parquet(part, columns=["symbol"])["symbol"].to_list()
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    stocks = _dimension_symbols("instruments")
    etfs = _dimension_symbols("instruments_etf")
    if stocks and etfs:
        return stocks - etfs, etfs

    logger.warning("股票/ETF 维表不完整, 分类退回历史日K并集")
    stocks = stocks or _historical_symbols("kline_daily")
    etfs = etfs or _historical_symbols("kline_etf_daily")
    return stocks - etfs, etfs


def classify(symbol: str, stocks: set[str], etfs: set[str]) -> str:
    """返回 'stock' / 'etf'。

    2026-10-23: 原来还有第三类 'fund'（LOF/封闭基金 → kline_fund_daily_ext）。
    该表已废弃 —— LOF 并入 instruments_etf 后, 主体日K 在 kline_etf_daily,
    扩展字段也随之统一到 kline_etf_daily_ext。故 'fund' 类现在并入 'etf'。
    """
    if symbol in etfs:
        return "etf"
    if symbol in stocks:
        return "stock"
    # 维表都没有的基金/退市品种统一进 ETF 扩展表，避免再次污染股票 ext。
    return "etf"


def bare_to_symbol(code: str) -> str:
    """裸码 -> TSP symbol。北交所 920*/43*/83*/87*/88* -> BJ。"""
    c = str(code).strip()
    if "." in c:
        return c
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"{c}.BJ"
    if c.startswith(("6", "5", "9")):
        return f"{c}.SH"
    if c.startswith(("0", "1", "2", "3")):
        return f"{c}.SZ"
    return f"{c}.SZ"


def lgdb_vals(key: str) -> list[dict]:
    r = _client().get(LGDB_URL, params={"cmd": "vals", "t": key, "json": "1"})
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else [data]


def fetch_symbol_day(symbol_bare: str, ymd: str) -> list[dict]:
    """取某股某日(LGDB 键为 yyyymmdd)的扩展字段。"""
    try:
        rows = lgdb_vals(f"日k:{symbol_bare}:{ymd}")
    except Exception:  # noqa: BLE001
        return []
    out = []
    sym = bare_to_symbol(symbol_bare)
    for v in rows:
        if not isinstance(v, dict):
            continue
        d = str(v.get("date") or "")
        if len(d) != 8:
            continue
        rec: dict = {
            "symbol": sym,
            "date": f"{d[0:4]}-{d[4:6]}-{d[6:8]}",
            # LGDB volume 单位=股；TSP 用"手"且为整数。用 round 而非截断，
            # 避免 151781 股 -> 151780 手 这类 ±1 手误差。
            "volume_hand": round(float(v.get("volume") or 0) / 100.0),
            "source": "lgdb",
        }
        close = v.get("close")
        pct_chg = v.get("pct_chg")
        rec["ref_close"] = (
            exchange_ref_close(float(close), float(pct_chg))
            if close is not None and pct_chg is not None
            else None
        )
        for f in EXT_FIELDS:
            val = v.get(f)
            if f in INT_FIELDS:
                rec[f] = int(val) if val is not None else None
            elif f == "is_st":
                rec[f] = bool(val) if val is not None else None
            else:
                rec[f] = float(val) if val is not None else None
        out.append(rec)
    return out


def symbols_for_day(ymd: str, limit: int | None = None) -> list[str]:
    """从 LGDB 日k 全表 keys 解析某日所有代码（单次请求，约 2000 万键）。

    全表 keys 拉一次约 14s，因此结果按项目根缓存到 data/.cache 下，
    批量回补时只付一次代价。
    """
    idx = _load_daily_index()
    codes = idx.get(ymd, [])
    return codes[:limit] if limit else codes


def _local_codes_for_day(data_dir: Path, d: str) -> list[str]:
    """当日本地日K分区里的裸码 (YYYY-MM-DD -> [code, ...])。

    本地 `kline_daily` / `kline_etf_daily` 是 merge-upsert 写入的, 盘中就被实时
    行情逐步撑满, 19:00 主管道再 upsert 一次即收盘完整版 —— 所以「当日清单」
    完全可以先从本地拿, 不必等 LGDB 全表 keys。
    """
    codes: set[str] = set()
    for sub in ("kline_daily", "kline_etf_daily"):
        part = Path(data_dir) / sub / f"date={d}" / "part.parquet"
        if not part.exists():
            continue
        try:
            col = pl.read_parquet(part, columns=["symbol"])["symbol"]
        except Exception:  # noqa: BLE001 — 单表读不动不影响另一侧
            continue
        codes.update(str(s).split(".")[0] for s in col.to_list())
    return sorted(codes)


def symbols_for_day_plus(
    d: str,
    *,
    data_dir: Path,
    limit: int | None = None,
    log=print,
) -> list[str]:
    """当日要补的裸码清单 (YYYY-MM-DD 入参)；索引缺当日键时的完整兜底链。

    2026-11-04 修 —— 「索引永远缺当日键」导致每日 12 次空转
    ---------------------------------------------------
    索引缓存的 mtime 判据允许最多 1 天旧: 每晚 23:00 那次重试重建索引时, LGDB
    只有到「昨天」的日K, 重建结果必然缺「今天」; 次日 19:00 主管道复用一个仅差
    1 天、判为「未过期」的缓存 → `symbols_for_day` 返回 [] → 每天 0 只空转
    (11-03 试 4 次 / 11-04 试 8 次, 全部 `0 行, 失败 0`)。

    四级兜底, 每级都留可观测的日志:
      ① 索引当日有键 → 直接用 (与原行为一致);
      ② 索引缺 + 本地当日日K有 → 取 **并集**。为什么是并集而不是「只信本地」:
         实测 2026-11-03 本地 7745 只 / LGDB 索引 7592 只, 其中本地独有 155 只
         (抽样探测 LGDB 全返 0, 是本地有而 LGDB 无), 而 **索引独有 2 只**
         (002731 / 164902, LGDB 有而本地无) —— 只用本地清单会永久漏掉这两只。
      ③ 索引缺 + 本地也没有 → 单键探测 LGDB (`日k:<标杆>:<ymd>`, 实测 22ms):
            present     → 重建全表 keys 拿完整清单 (绝不只补探测的那一只);
            absent      → 当日确实未入库, 本轮不写, 交给下一轮重试;
            unreachable → LGDB 链路本身有问题, 告警。
      ④ 全部落空 → 返回 [], 由调用方按「本日 0 只可补」告警 (不是静默)。

    limit 只作用于最终结果 (冒烟场景)。
    """
    from app.services.lgdb_date_index import probe_day

    ymd = d.replace("-", "")
    idx_codes = _load_daily_index().get(ymd, [])
    local_codes = _local_codes_for_day(data_dir, d)

    if idx_codes and local_codes:
        merged = sorted(set(idx_codes) | set(local_codes))
        if len(idx_codes) < len(merged):
            log(
                f"  {d}: 索引 {len(idx_codes)} 只 + 本地 {len(local_codes)} 只 → 并集 {len(merged)} 只"
            )
        return merged[:limit] if limit else merged
    if idx_codes:
        return idx_codes[:limit] if limit else idx_codes

    # ---- 索引缺当日键: 本地日K能救就先救 ----
    if local_codes:
        log(
            f"  {d}: 索引无当日键, 已用本地日K清单兜底 {len(local_codes)} 只 (未含 LGDB 独有)"
        )
        return local_codes[:limit] if limit else local_codes

    # ---- 本地也没有: 单键探测 LGDB 到底有没有这天 ----
    verdict = probe_day(ymd, get_client=_client, lgdb_url=LGDB_URL)
    if verdict == "present":
        log(f"  {d}: 本地亦无当日分区, 单键探测 LGDB 有该日 → 重建全表日期索引")
        global _DAILY_INDEX
        _DAILY_INDEX = None  # 强制丢弃内存缓存, 触发一次真重建
        idx = load_date_index(
            0,  # max_age_days=0: 即使缓存 mtime 很新也重建
            get_client=_client,
            lgdb_url=LGDB_URL,
            cache_path=_index_cache_path(),
            log=log,
        )
        if idx:
            _DAILY_INDEX = idx
        codes = idx.get(ymd, [])
        if codes:
            log(f"  {d}: 索引重建后取到 {len(codes)} 只")
        return codes[:limit] if limit else codes
    if verdict == "absent":
        msg = f"  {d}: 单键探测判定 LGDB 当日尚未入库 —— 本轮不写, 留待下一轮重试"
        logger.info(msg)
        log(msg)
        return []
    msg = f"  {d}: 单键探测失败 (标杆代码连历史日K都取不到) —— LGDB 读取链路疑似异常"
    logger.warning(msg)
    log(msg)
    return []


_DAILY_INDEX: dict[str, list[str]] | None = None


def _load_daily_index(max_age_days: int = 1) -> dict[str, list[str]]:
    """date(YYYYMMDD) -> [code, ...]；缓存过期则重建 (实现在 `lgdb_date_index`)。

    2026-11-01 修 —— ext 表断更 4 个交易日却毫无告警
    ----------------------------------------------
    原实现「缓存文件存在就 json.load 直接返回」, **从不看 mtime**。实测缓存
    mtime 停在 2026-10-26 18:44, 内容最新日期键只到 20261026, 而 `kline_daily`
    已到 2026-10-30 —— kline_daily_ext 静默断更 4 个交易日。

    为什么毫无告警: `daily_pipeline` 每天 19:00 调 `backfill_dates([today])`
    → `symbols_for_day('20261029')` 在索引里查不到该日期键 → 返回 `[]`
    → `_process_day` 直接 return, **既不报错也不写分区**, 于是管道日志只看得到
        ext 回补: 1 天, 股票 5991 只 / ETF 7725 只
        ext 回补完成: 0 行, 失败 0, 写入 {'stock': 0, 'etf': 0}
    两条日志仅隔 0.002 秒 —— 一个请求都没发, 却长得像「今天没数据」。故同时在
    `backfill_dates()` 里对「0 只 / 0 行」打 WARNING, 补齐这条观测缺口。

    过期判据 (mtime, 而非「缓存最新日 < 本地最新分区」) 与降级策略见
    `lgdb_date_index.load_date_index` 的模块 docstring —— 同一份逻辑现由
    ext / ohlcv / quality_audit 三处共用, 避免再次各改各的漏。

    空索引 (无缓存且重建失败) **不写 `_DAILY_INDEX` 全局缓存**, 让后续日期还能再试。
    """
    global _DAILY_INDEX
    if _DAILY_INDEX is not None:
        return _DAILY_INDEX

    idx = load_date_index(
        max_age_days,
        get_client=_client,
        lgdb_url=LGDB_URL,
        cache_path=_index_cache_path(),
    )
    if idx:
        _DAILY_INDEX = idx
    return idx


def _index_cache_path() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data").is_dir():
            return up / "data" / ".cache" / "lgdb_daily_index.json"
    return Path("/tmp/lgdb_daily_index.json")


def write_partition(df: pl.DataFrame, out_dir: Path, d: str) -> int:
    """写 date=YYYY-MM-DD/part.parquet；已存在则合并并按 (symbol,date) 去重。"""
    part = out_dir / f"date={d}"
    part.mkdir(parents=True, exist_ok=True)
    target = part / "part.parquet"
    df = df.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))

    def _normalize(frame: pl.DataFrame) -> pl.DataFrame:
        """强制列集合与顺序对齐 SCHEMA，缺失列补 null。"""
        for col, dtype in SCHEMA.items():
            if col not in frame.columns:
                frame = frame.with_columns(pl.lit(None, dtype=dtype).alias(col))
        frame = frame.select(list(SCHEMA.keys()))
        return frame.cast(SCHEMA)

    # ETF ext 的 pre_close 本身就是除权参考价（股票 ext 才是原始昨收）；
    # 用 pre_close 覆盖 close/pct_chg 反推值，避免 2 位小数涨跌幅的量化噪声。
    if out_dir.name == ETF_TABLE and "pre_close" in df.columns:
        if "ref_close" not in df.columns:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("ref_close"))
        df = df.with_columns(
            pl.coalesce([pl.col("pre_close"), pl.col("ref_close")]).alias("ref_close")
        )
    df = _normalize(df)
    if target.exists():
        old = _normalize(pl.read_parquet(target))
        df = pl.concat([old, df], how="vertical_relaxed")
    df = df.unique(subset=["symbol", "date"], keep="last")
    df = df.sort("symbol")
    from app.tickflow.repository import assert_canonical_write_path

    assert_canonical_write_path(target, "lgdb_ext_backfill")
    df.write_parquet(target)
    return df.height


def backfill_dates(
    dates: list[str],
    *,
    workers: int = WORKERS,
    day_workers: int = 6,
    limit: int | None = None,
    log=print,
) -> dict:
    """可编程入口: 回补指定日期列表的 ext 数据 (供 daily_pipeline 调用)。

    与 CLI 的 main() 共用同一套取数/分流/写盘逻辑, 区别只是参数来自入参而非 argparse。

    返回 {"days": 处理天数, "rows": 总行数, "fails": 取数失败数, "written": {stock,etf}}
    """
    data_dir = resolve_data_dir()
    stock_set, etf_set = load_symbol_sets(data_dir)
    log(f"ext 回补: {len(dates)} 天, 股票 {len(stock_set)} 只 / ETF {len(etf_set)} 只")

    # 逐日「缺多少」明细, 供汇总告警使用 (2026-11-04 加)。
    # 只统计总量会把「某天缺 2 只」彻底吞掉: 只要别的天补成功, total_rows>0,
    # 汇总级判据就永远不会告警。
    partial: list[dict] = []

    def _process_day(d: str) -> tuple[str, int, int, dict, int]:
        ymd = d.replace("-", "")
        codes = symbols_for_day_plus(d, data_dir=data_dir, limit=limit, log=log)
        if not codes:
            # 索引缺当日键 → 返回 [] → 静默 return 是 10-26~10-30 断更 4 天却
            # 无人发现的直接原因。此时必须显式告警 (若已达到「LGDB 当日尚未
            # 入库」的确定性结论, symbols_for_day_plus 会先打一条 INFO, 这里
            # 就不再重复 WARNING)。
            msg = (
                f"ext 回补 {d}: 可用标的清单为空 (ymd={ymd}), "
                f"本日 0 只可补, 未写入任何分区"
            )
            logger.warning(msg)
            log(msg)
            return d, 0, 0, {}, 0
        rows: list[dict] = []
        fails = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(fetch_symbol_day, c, ymd) for c in codes]
            for fut in as_completed(futs):
                try:
                    rows.extend(fut.result())
                except Exception:  # noqa: BLE001
                    fails += 1
        if not rows:
            # 有代码却一行没拿到: 要么 LGDB 不可达, 要么该日数据尚未入库。
            # 同样必须告警 —— 「0 行」绝不等于「已是最新」。
            msg = (
                f"ext 回补 {d}: {len(codes)} 只标的全部取数失败或无数据 "
                f"(失败 {fails}), 未写入任何分区"
            )
            logger.warning(msg)
            log(msg)
            return d, 0, fails, {}, len(codes)
        df = pl.DataFrame(rows)
        cls_map = {s: classify(s, stock_set, etf_set) for s in df["symbol"].unique()}
        written = {"stock": 0, "etf": 0}
        for kind, tbl in (("stock", TABLE), ("etf", ETF_TABLE)):
            syms = [s for s, k in cls_map.items() if k == kind]
            if not syms:
                continue
            sub = df.filter(pl.col("symbol").is_in(syms))
            written[kind] = write_partition(sub, data_dir / tbl, d)
        return d, df.height, fails, written, len(codes)

    total_rows = total_fails = 0
    agg = {"stock": 0, "etf": 0}
    with ThreadPoolExecutor(max_workers=max(1, min(8, day_workers))) as dpool:
        futs = {dpool.submit(_process_day, d): d for d in dates}
        for fut in as_completed(futs):
            d = futs[fut]
            try:
                _d, n, fails, info, want = fut.result()
            except Exception as e:  # noqa: BLE001 — 单日失败不阻断其余
                log(f"ext 回补 {d} 失败: {e!r}")
                total_fails += 1
                continue
            total_rows += n
            total_fails += fails
            for k, v in info.items():
                agg[k] = agg.get(k, 0) + v
            if want:
                partial.append({"date": d, "want": want, "got": n})
    log(f"ext 回补完成: {total_rows} 行, 失败 {total_fails}, 写入 {agg}")
    if total_rows == 0 and dates:
        # 「0 行」不是「已是最新」的同义词。把结论钉在汇总行之后, 避免又出现
        # 「0 行 0 失败」被当成正常而断更 4 个交易日无人发现。
        msg = (
            f"ext 回补 {len(dates)} 天全部 0 行 —— 请检查上方的逐日 WARNING。"
            f"常见原因: 日期索引过期 / LGDB 不可达 / 该日数据尚未入库"
        )
        logger.warning(msg)
        log(msg)
    # 逐日缺口感官: 应补 N 只、实得 M 只, 不足 90% 即告警。
    # 典型来源是「LGDB 有该日但部分代码没有该日记录」(实测 002731/164902 这类
    # 本地日K缺、LGDB 索引有的标的), 一旦不再静默就能被追查。
    thinned = [p for p in partial if p["got"] < p["want"] * 0.9]
    for p in thinned:
        msg = (
            f"ext 回补 {p['date']}: 应补 {p['want']} 只, 实得 {p['got']} 行 "
            f"({p['got'] / p['want']:.1%}) —— 疑似 LGDB 部分代码缺该日记录"
        )
        logger.warning(msg)
        log(msg)
    return {
        "days": len(dates),
        "rows": total_rows,
        "fails": total_fails,
        "written": agg,
        "thin_days": thinned,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("start", nargs="?", help="起始日期 YYYY-MM-DD")
    ap.add_argument("end", nargs="?", help="结束日期 YYYY-MM-DD")
    ap.add_argument("--dates", help="逗号分隔的具体日期")
    ap.add_argument("--limit", type=int, default=None, help="每期只取前 N 只(冒烟)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--workers", type=int, default=WORKERS, help="每天内 symbol 并发")
    ap.add_argument("--day-workers", type=int, default=6, help="日期级并发数")
    args = ap.parse_args()

    data_dir = resolve_data_dir()
    out_dir = data_dir / TABLE
    stock_set, etf_set = load_symbol_sets(data_dir)
    print(f"data_dir = {data_dir}")
    print(f"out      = {out_dir} (股票) / {ETF_TABLE} (ETF+LOF)")
    print(f"TSP 股票 {len(stock_set)} 只, ETF {len(etf_set)} 只")

    dates: list[str] = []
    if args.dates:
        dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    elif args.start:
        d0 = date.fromisoformat(args.start)
        d1 = date.fromisoformat(args.end) if args.end else d0
        cur = d0
        while cur <= d1:
            if cur.weekday() < 5:
                dates.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=1)
    else:
        dates = [date.today().strftime("%Y-%m-%d")]

    print(f"dates = {len(dates)} 个: {dates[:3]}{'...' if len(dates) > 3 else ''}")

    grand = 0

    def _process_day(d: str) -> tuple[str, int, int, dict]:
        """处理一天，返回 (day, total, fails, {kind: written})。"""
        ymd = d.replace("-", "")
        # 与 backfill_dates 共用同一套兜底链, 避免 CLI 与管道行为分叉。
        codes = symbols_for_day_plus(d, data_dir=data_dir, limit=args.limit, log=print)
        if not codes:
            return d, 0, 0, {}
        rows: list[dict] = []
        fails = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(fetch_symbol_day, c, ymd) for c in codes]
            for fut in as_completed(futs):
                try:
                    rows.extend(fut.result())
                except Exception:  # noqa: BLE001
                    fails += 1
        if not rows:
            return d, 0, fails, {}

        df = pl.DataFrame(rows)
        if args.dry_run:
            cls = [classify(s, stock_set, etf_set) for s in df["symbol"].to_list()]
            dist = {k: cls.count(k) for k in ("stock", "etf")}
            return d, df.height, fails, dist

        cls_map = {s: classify(s, stock_set, etf_set) for s in df["symbol"].unique()}
        written = {"stock": 0, "etf": 0}
        for kind, tbl in (("stock", TABLE), ("etf", ETF_TABLE)):
            syms = [s for s, k in cls_map.items() if k == kind]
            if not syms:
                continue
            sub = df.filter(pl.col("symbol").is_in(syms))
            written[kind] = write_partition(sub, data_dir / tbl, d)
        return d, df.height, fails, written

    # 日期级并发：每天内部仍是 symbol 级并发，两者相乘可打满 LGDB。
    # 写盘按天独立分区，互不冲突，因此可以安全并发。
    day_workers = max(1, min(8, args.day_workers))
    print(f"并发: {day_workers} 天 x {args.workers} 只")
    t_start = time.time()
    n_done = 0
    with ThreadPoolExecutor(max_workers=day_workers) as dpool:
        futs = {dpool.submit(_process_day, d): d for d in dates}
        for fut in as_completed(futs):
            d = futs[fut]
            try:
                _d, total, fails, info = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"{d}: FAILED {e!r}")
                continue
            n_done += 1
            if total == 0:
                print(f"{d}: 无数据", flush=True)
                continue
            grand += info.get("stock", 0)
            elapsed = time.time() - t_start
            eta = (len(dates) - n_done) / max(n_done / elapsed, 1e-9) / 60
            print(
                f"[{n_done}/{len(dates)}] {d}: total={total} fails={fails} "
                f"{info} | {elapsed/60:.1f}min ETA {eta:.0f}min",
                flush=True,
            )

    if not args.dry_run:
        print(f"完成，股票扩展表累计写入 {grand} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
