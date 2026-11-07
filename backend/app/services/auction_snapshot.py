"""09:25 竞价快照采集与核验 — 全市场竞价异动扫描。

## 为什么需要

盘前竞价是当天唯一一个「信息已经出完、成交还没开始」的时点: 9:25 集合竞价
终态确定后, 谁高开、高开多少、竞价量有多异常, 全部已成事实, 但连续竞价
一分钟都还没走。TSP 的异动监控此前只覆盖连续竞价时段
(`intraday_buffer` 明确拒绝非连续竞价快照), 竞价这一格是空的。

本模块补两件事:

1. **09:25 竞价快照落盘** —— 每交易日一张, 记录全市场高开幅度与竞价量比,
   按日落 JSON 积累历史 (竞价明细无历史接口, 只能自采)。
2. **竞价异动筛选** —— 从快照里筛出高开幅度 + 竞价量比双达标的标的。

## 为什么不能事后补采

竞价快照抓的是**当时的开盘价**, 一旦错过 9:25 就永远补不回来:

- 盘中任意时刻的 `open` 字段仍是真实开盘价, 但竞价量比 (竞价成交量 /
  过去 N 日均量) 已无法还原 —— `kline_daily` 只存当日累计成交量。
- 收盘后 `volume` 是全天总量, 拿它冒充竞价量会得出完全错误的量比。

所以本模块与 vibe-stock 的 `duanxian/intraday.py::capture` 采取同一立场:
**历史日绝不现抓**。抓取窗口之外调用一律返回 `ok=False` 并说明原因,
绝不用当前盘面冒充竞价快照。

## 六层防伪 (对齐 vibe-stock 口径)

1. `date != 今天` → 拒。历史日补不回来, 拿当前行情冒充历史是永久污染。
2. 非交易日 → 拒。节假日 `open` 会等于上一交易日收盘价, 数字完全合理,
   肉眼看不出来, 只能靠交易日历挡。
3. `now < 09:25` → 拒。集合竞价还没结束, 拿到的是试撮合指示价。
4. `now >= 09:30` → 拒。已进连续竞价, `open` 虽是真实开盘价, 但量比口径
   已经污染 (累计成交量含连续竞价部分)。
5. 漂移超限 (`_MAX_DRIFT_MIN`) → 拒。防 10:30 抓一张标着 "09:25" 的快照。
6. 取数后再校验一次 —— 抓取过程可能跨过 09:30 时点。

## 数据来源 (全部本地, 零新增外部依赖)

- 今日开盘价: `data/kline_daily/date=<今日>/part.parquet` 的 `open` 列。
  该分区由 `quote_service` 在 `preopen` 阶段 (9:15-9:30) 每轮覆写,
  实测 9:25 之后 `open` 已是集合竞价成交价, 且 `open==close` 仅 1.5%
  (证明不是被 close 填充的占位值)。
- 昨日收盘价: 上一交易日 `kline_daily` 分区的 `close`。
- 竞价量: 今日分区 `volume` (9:25 时点 = 竞价成交量, 单位「手」)。
- 均量基准: 过去 `_VOLUME_BASELINE_DAYS` 个交易日 `volume` 均值。
- 名称/类型: `data/instruments/instruments.parquet`。

## 输出契约

`build_snapshot(data_dir, ...)` 返回:

    {
      "schema": 1,
      "state": "ok" | "not_ready" | "no_data" | "unavailable",
      "date": "2026-11-03",
      "slot": "09:25",
      "captured_at": "2026-11-03 09:25:12 CST",
      "basis_key": "open_vs_prev_close",
      "price_basis": "当日开盘价 / 昨收",
      "drift_minutes": 0,
      "prev_date": "2026-11-02",
      "sample": 5568,              # 有效样本数 (有开盘价且昨收>0)
      "expected_sample": 5890,     # 维表股票数 (覆盖率分母)
      "coverage_rate": 0.945,
      "avg": 0.42,                 # 全市场平均高开幅度 (%)
      "median": 0.18,
      "up_count": 3210,
      "down_count": 1980,
      "flat_count": 378,
      "up_rate": 0.576,            # 高开家数占比 (小数)
      "deep_gap_5": 87,            # 高开 >= 5% 家数
      "deep_loss_5": 12,           # 低开 <= -5% 家数
      "top": [ {...}, ... ],       # 高开幅度前 N (客观读数, 不排序不评分)
      "hits": [ {...}, ... ],      # 异动筛选命中 (高开>=阈值 且 量比>=阈值)
      "by_industry": [ ... ],      # 按行业聚合的高开强度
      "warnings": [ ... ],
    }

## 合规

只产出市场层面聚合与个股客观读数 (开盘幅度、竞价量比), **不排序、不评分、
不给参与倾向**。「竞价后告诉你今天能打哪只」属于品种选择 + 买卖时机, 明确不做。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import datetime, time as dt_time
from pathlib import Path
from statistics import mean, median
from typing import Any

import polars as pl

from app.market_time import CN_TZ, cn_now, cn_today
from app.services import trading_day

logger = logging.getLogger(__name__)

# 快照结构版本, 改字段就 +1
SCHEMA = 1

# 竞价终态时点与连续竞价起点
AUCTION_SLOT = "09:25"
CONTINUOUS_START = "09:30"

# slot 与真实抓取时刻允许的最大偏差 (分钟)。竞价快照尤其敏感:
# 09:25 的「高开占比」和 10:30 的实时涨幅完全是两回事。
MAX_DRIFT_MIN = 8

# 竞价量比基准窗口 (交易日)
VOLUME_BASELINE_DAYS = 5

# 异动筛选默认阈值
DEFAULT_GAP_PCT = 5.0        # 高开 >= 5%
DEFAULT_VOL_RATIO = 10.0     # 竞价量比 >= 10
DEFAULT_TOP_N = 50

_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")
_HHMM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


# ── 防伪校验 (对齐 vibe-stock duanxian/intraday.py 口径) ──────────────


def _drift_minutes(slot: str, now_hhmm: str) -> int | None:
    """now 距 slot 过了多少分钟 (负数=还没到, 也算不合法)。格式坏了返回 None。"""
    try:
        sh, sm = int(slot[:2]), int(slot[3:5])
        nh, nm = int(now_hhmm[:2]), int(now_hhmm[3:5])
    except (ValueError, IndexError):
        return None
    d = (nh * 60 + nm) - (sh * 60 + sm)
    return d if d >= 0 else None


def _valid_auction_window(captured: str) -> bool:
    """竞价快照只接纳 [09:25, 09:30) 的抓取时刻。"""
    if not _HHMM_RE.fullmatch(captured):
        return False
    drift = _drift_minutes(AUCTION_SLOT, captured)
    if drift is None or drift > MAX_DRIFT_MIN:
        return False
    return AUCTION_SLOT <= captured < CONTINUOUS_START


def check_capture_window(now: datetime | None = None) -> tuple[bool, str]:
    """抓取窗口校验 (纯时间判断, 不读盘)。返回 (是否可抓, 拒绝原因)。

    这是最外层守卫: 只要不在 [09:25, 09:30) 内, 一律不抓 —— 无论是提前
    (集合竞价未结束, 拿到试撮合指示价) 还是延后 (已进连续竞价, 量比口径污染)。
    """
    now = now or cn_now()
    clock = now.strftime("%H:%M")
    if not _valid_auction_window(clock):
        if clock < AUCTION_SLOT:
            return False, f"未到竞价终态 ({clock} < {AUCTION_SLOT}), 集合竞价仍在试撮合"
        return False, (
            f"已过竞价窗口 ({clock} >= {CONTINUOUS_START}), "
            "累计成交量已含连续竞价部分, 量比口径污染"
        )
    return True, ""


# ── 本地数据读取 ──────────────────────────────────────────────


def _local_trading_days(data_dir: Path) -> list[date_cls]:
    """本地日K分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    root = data_dir / "kline_daily"
    out: list[date_cls] = []
    try:
        for d in root.iterdir():
            m = _DATE_DIR_RE.match(d.name)
            if d.is_dir() and m:
                try:
                    out.append(date_cls.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)


def _read_partition(
    data_dir: Path, table: str, d: date_cls, columns: list[str]
) -> pl.DataFrame | None:
    """读某日分区 (合并多 parquet)。分区不存在或读失败返回 None。"""
    root = data_dir / table / f"date={d.isoformat()}"
    try:
        files = sorted(root.glob("*.parquet"))
        if not files:
            return None
        frames = []
        for f in files:
            try:
                frames.append(pl.read_parquet(f, columns=columns))
            except (OSError, pl.exceptions.PolarsError):
                continue
        if not frames:
            return None
        return pl.concat(frames)
    except (OSError, pl.exceptions.PolarsError):
        return None


def _instrument_meta(data_dir: Path) -> dict[str, dict[str, Any]]:
    """{symbol: {name, type}} — 维表缺失时返回空映射 (名称退化为代码)。"""
    path = data_dir / "instruments" / "instruments.parquet"
    try:
        df = pl.read_parquet(path, columns=["symbol", "name", "type"])
        return {
            str(s): {"name": n, "type": t}
            for s, n, t in zip(
                df["symbol"].to_list(), df["name"].to_list(), df["type"].to_list()
            )
        }
    except (OSError, pl.exceptions.PolarsError):
        return {}


# ── 快照落盘 ──────────────────────────────────────────────


def _snapshot_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / "auction_snapshot" / f"date={d.isoformat()}.json"


def _atomic_write_json(path: Path, value: Any) -> None:
    """原子写 JSON (写临时文件 + fsync + replace)。"""
    import os
    import uuid

    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def load_snapshot(data_dir: Path, d: date_cls) -> dict | None:
    """读某日已落盘快照; 不存在/损坏返回 None。"""
    path = _snapshot_path(data_dir, d)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_snapshots(data_dir: Path) -> list[date_cls]:
    """已落盘的快照日期 (升序)。"""
    root = data_dir / "auction_snapshot"
    out: list[date_cls] = []
    try:
        for p in root.glob("date=*.json"):
            m = re.fullmatch(r"date=(\d{4}-\d{2}-\d{2})\.json", p.name)
            if m:
                try:
                    out.append(date_cls.fromisoformat(m.group(1)))
                except ValueError:
                    continue
    except OSError:
        return []
    return sorted(out)


# ── 快照构建 ──────────────────────────────────────────────


@dataclass
class _GapRow:
    symbol: str
    name: str | None
    open: float
    prev_close: float
    volume: float
    gap_pct: float


def _build_rows(
    today_df: pl.DataFrame, prev_df: pl.DataFrame, meta: dict[str, dict[str, Any]]
) -> list[_GapRow]:
    """今日 open + 昨日 close → 高开幅度行。open/prev_close 非正的剔除。"""
    if today_df.is_empty() or prev_df.is_empty():
        return []
    need_today = {"symbol", "open"}
    need_prev = {"symbol", "close"}
    if not need_today.issubset(today_df.columns) or not need_prev.issubset(prev_df.columns):
        return []
    cols = ["symbol", "open"]
    if "volume" in today_df.columns:
        cols.append("volume")
    t = today_df.select(cols).rename({"open": "_open"})
    if "volume" not in t.columns:
        t = t.with_columns(pl.lit(0.0).alias("volume"))
    p = prev_df.select(["symbol", "close"]).rename({"close": "_prev"})
    j = t.join(p, on="symbol", how="inner")
    j = j.filter(
        (pl.col("_open") > 0) & (pl.col("_prev") > 0)
    )
    rows: list[_GapRow] = []
    for sym, o, pc, vol in zip(
        j["symbol"].to_list(),
        j["_open"].to_list(),
        j["_prev"].to_list(),
        j["volume"].to_list(),
    ):
        try:
            gap = (float(o) - float(pc)) / float(pc) * 100.0
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        m = meta.get(str(sym)) or {}
        rows.append(
            _GapRow(
                symbol=str(sym),
                name=m.get("name"),
                open=float(o),
                prev_close=float(pc),
                volume=float(vol or 0.0),
                gap_pct=gap,
            )
        )
    return rows


def _volume_baseline(
    data_dir: Path, days: list[date_cls], n: int = VOLUME_BASELINE_DAYS
) -> dict[str, float]:
    """过去 n 个交易日各标的全天成交量均值 (单位「手」)。缺失日跳过。"""
    acc: dict[str, list[float]] = {}
    for d in days[-n:]:
        df = _read_partition(data_dir, "kline_daily", d, ["symbol", "volume"])
        if df is None or df.is_empty():
            continue
        for sym, vol in zip(df["symbol"].to_list(), df["volume"].to_list()):
            try:
                v = float(vol)
            except (TypeError, ValueError):
                continue
            if v > 0:
                acc.setdefault(str(sym), []).append(v)
    return {s: mean(vs) for s, vs in acc.items() if vs}


def _aggregate_by_industry(
    rows: list[_GapRow], industry_map: dict[str, Any]
) -> list[dict[str, Any]]:
    """按行业聚合高开强度 (样本 < 3 只的行业不参与, 避免单只噪音)。

    行业归属来自扩展数据 (ext_hy_ths), 由调用方注入 —— 本模块不直接依赖
    repo/API 层, 保持服务层可独立测试。
    """
    if not industry_map:
        return []
    buckets: dict[str, list[float]] = {}
    for r in rows:
        ind = industry_map.get(r.symbol)
        if ind:
            buckets.setdefault(str(ind), []).append(r.gap_pct)
    return sorted(
        (
            {
                "industry": k,
                "sample": len(v),
                "avg": round(mean(v), 2),
                "median": round(median(v), 2),
                "up_rate": round(sum(1 for x in v if x > 0) / len(v), 3),
            }
            for k, v in buckets.items()
            if len(v) >= 3
        ),
        key=lambda d: -d["avg"],
    )[:30]


def build_snapshot(
    data_dir: Path,
    *,
    now: datetime | None = None,
    force: bool = False,
    gap_pct: float = DEFAULT_GAP_PCT,
    vol_ratio: float = DEFAULT_VOL_RATIO,
    top_n: int = DEFAULT_TOP_N,
    industry_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建当前时点的竞价快照 (不落盘)。`now` 缺省取北京时间当前时刻。

    返回 state:
    - `ok`          快照已生成
    - `not_ready`   不在 [09:25, 09:30) 窗口内 (含历史日请求)
    - `no_data`     窗口内但本地分区还没写出来 (quote_service 尚未轮询到)
    - `unavailable` 非交易日

    `force=True` 跳过时间窗口校验 (仅供测试/补数工具使用, 生产路径不要传)。
    """
    now = now or cn_now()
    today = now.date()
    clock = now.strftime("%H:%M")

    # 第 1 层: 历史日绝不现抓
    if today != cn_today() and not force:
        return {
            "state": "not_ready",
            "date": today.isoformat(),
            "reason": f"{today} 不是今天; 竞价快照拿的是当时盘面, 历史日补不回来",
        }

    # 第 2 层: 非交易日 (节假日 open 会等于上一交易日收盘, 数字合理但全是假的)
    if not force:
        verdict = trading_day.is_trading_day(now)
        if verdict is False:
            return {
                "state": "unavailable",
                "date": today.isoformat(),
                "reason": f"{today} 非交易日",
            }

    # 第 3~5 层: 时间窗口
    if not force:
        ok, reason = check_capture_window(now)
        if not ok:
            return {"state": "not_ready", "date": today.isoformat(), "reason": reason}

    # 读今日分区：canonical 优先；盘中 quote_service 只写 live，需回退 live。
    today_df = _read_partition(data_dir, "kline_daily", today, ["symbol", "open", "volume"])
    if today_df is None or today_df.is_empty():
        today_df = _read_partition(data_dir, "kline_daily_live", today, ["symbol", "open", "volume"])
    if today_df is None or today_df.is_empty():
        return {
            "state": "no_data",
            "date": today.isoformat(),
            "reason": "今日 kline_daily / kline_daily_live 分区均未写出 (quote_service 可能未运行)",
        }

    # 上一交易日
    all_days = _local_trading_days(data_dir)
    earlier = [d for d in all_days if d < today]
    if not earlier:
        return {"state": "no_data", "date": today.isoformat(), "reason": "无上一交易日分区"}
    prev_day = max(earlier)
    prev_df = _read_partition(data_dir, "kline_daily", prev_day, ["symbol", "close"])
    if prev_df is None or prev_df.is_empty():
        return {"state": "no_data", "date": today.isoformat(), "reason": "上一交易日分区为空"}

    meta = _instrument_meta(data_dir)
    rows = _build_rows(today_df, prev_df, meta)
    if not rows:
        return {"state": "no_data", "date": today.isoformat(), "reason": "无可配对标的"}

    # 第 6 层: 取数后再校验一次 (抓取可能跨过 09:30)
    recheck = cn_now().strftime("%H:%M")
    if not force and not _valid_auction_window(recheck):
        return {
            "state": "not_ready",
            "date": today.isoformat(),
            "reason": f"抓取跨过竞价窗口 ({recheck}), 本次不保存为竞价快照",
        }

    # 竞价量比基准
    baseline = _volume_baseline(data_dir, earlier)

    gaps = [r.gap_pct for r in rows]
    up = sum(1 for g in gaps if g > 0)
    down = sum(1 for g in gaps if g < 0)
    flat = len(gaps) - up - down

    stock_count = sum(1 for m in meta.values() if m.get("type") == "stock") or len(meta)

    # 量比口径: 只有窗口内抓取 (force=False 且时间合法) 时 volume 才是竞价量;
    # force=True 用于测试/补数, 此时 volume 是当日累计量, 量比无意义 → 置 null。
    vol_is_auction = bool(force is False and _valid_auction_window(clock))

    def _row_dict(r: _GapRow) -> dict[str, Any]:
        base = baseline.get(r.symbol)
        ratio = (r.volume / base) if (vol_is_auction and base and base > 0) else None
        return {
            "symbol": r.symbol,
            "name": r.name,
            "open": round(r.open, 3),
            "prev_close": round(r.prev_close, 3),
            "gap_pct": round(r.gap_pct, 2),
            "auction_volume": round(r.volume, 0) if vol_is_auction else None,
            "vol_baseline": round(base, 0) if base else None,
            "vol_ratio": round(ratio, 2) if ratio is not None else None,
        }

    top_rows = sorted(rows, key=lambda r: -r.gap_pct)[:top_n]
    top = [_row_dict(r) for r in top_rows]

    hits = []
    for r in rows:
        if r.gap_pct < gap_pct:
            continue
        base = baseline.get(r.symbol)
        if not base or base <= 0:
            continue
        ratio = r.volume / base
        if ratio < vol_ratio:
            continue
        d = _row_dict(r)
        d["vol_ratio"] = round(ratio, 2)
        hits.append(d)
    hits.sort(key=lambda d: (-(d["gap_pct"] or 0), -(d["vol_ratio"] or 0)))
    if not vol_is_auction:
        # 窗口外 (force) 抓取: 成交量是当日累计量, 量比口径失效 → 不做异动筛选,
        # 只保留高开幅度读数。宁可给空列表也不给错误的量比。
        hits = []

    by_industry = _aggregate_by_industry(rows, industry_map or {})

    return {
        "schema": SCHEMA,
        "state": "ok",
        "date": today.isoformat(),
        "slot": AUCTION_SLOT,
        "captured_at": now.strftime("%Y-%m-%d %H:%M:%S") + " CST",
        "basis_key": "open_vs_prev_close",
        "price_basis": "当日开盘价 / 昨收",
        "drift_minutes": _drift_minutes(AUCTION_SLOT, clock),
        "prev_date": prev_day.isoformat(),
        "sample": len(rows),
        "expected_sample": stock_count,
        "coverage_rate": round(len(rows) / stock_count, 3) if stock_count else None,
        "avg": round(mean(gaps), 2),
        "median": round(median(gaps), 2),
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
        "up_rate": round(up / len(gaps), 3),
        "deep_gap_5": sum(1 for g in gaps if g >= 5.0),
        "deep_loss_5": sum(1 for g in gaps if g <= -5.0),
        "top": top,
        "hits": hits[:top_n],
        "hit_count": len(hits),
        "thresholds": {"gap_pct": gap_pct, "vol_ratio": vol_ratio},
        "by_industry": by_industry[:30],
        "warnings": (
            []
            if vol_is_auction
            else ["窗口外抓取: 成交量为当日累计量, 量比与异动筛选已停用"]
        ),
    }


def capture(
    data_dir: Path,
    *,
    now: datetime | None = None,
    gap_pct: float = DEFAULT_GAP_PCT,
    vol_ratio: float = DEFAULT_VOL_RATIO,
    industry_map: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """抓取并落盘当前竞价快照。窗口外/非交易日一律拒绝, 不写任何文件。

    同一天重复抓取会覆盖 (竞价阶段快照以最后一次为准, 因为 09:25 后
    quote_service 仍可能在 9:26-9:29 继续覆写分区)。
    """
    payload = build_snapshot(
        data_dir,
        now=now,
        gap_pct=gap_pct,
        vol_ratio=vol_ratio,
        industry_map=industry_map,
    )
    if payload.get("state") != "ok":
        return payload
    d = date_cls.fromisoformat(payload["date"])
    path = _snapshot_path(data_dir, d)
    try:
        _atomic_write_json(path, payload)
    except OSError as e:
        logger.warning("竞价快照写盘失败 %s: %s", path, e)
        return {**payload, "state": "no_data", "reason": f"写盘失败: {e}"}
    logger.info(
        "竞价快照已落盘 %s: 样本 %d, 平均高开 %+.2f%%, 高开家数 %d, 异动命中 %d",
        d.isoformat(),
        payload["sample"],
        payload["avg"],
        payload["up_count"],
        payload.get("hit_count", 0),
    )
    return payload


def get_latest(data_dir: Path, target: date_cls | None = None) -> dict[str, Any]:
    """读取最近一张已落盘快照 (供前端展示); 无任何快照时返回 state=no_data。"""
    days = list_snapshots(data_dir)
    if not days:
        return {
            "state": "no_data",
            "reason": "尚无竞价快照, 数据从采集启用之日起积累 (竞价明细无历史接口)",
            "available_dates": [],
        }
    want = target or days[-1]
    snap = load_snapshot(data_dir, want)
    if snap is None:
        # 目标日没有 → 回退最近一张
        snap = load_snapshot(data_dir, days[-1])
        if snap is None:
            return {"state": "no_data", "reason": "快照文件损坏", "available_dates": []}
    return {**snap, "available_dates": [d.isoformat() for d in days[-30:]]}
