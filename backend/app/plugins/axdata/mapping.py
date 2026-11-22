"""AxData → TSP 口径映射层: **唯一出口**, 纯函数, 无网络无 IO。

红线 (CONTRIBUTING §3 + 本设计 §D-3)
------------------------------------
- 只有本文件允许出现单位换算、代码归一、日期/时间解析;
  `provider.py` **只允许调用本文件**, 不许内联任何换算。
- 代码归一**必须**复用 `app/services/symbol_codec.py` (`bare_code` +
  `symbol_from_bare`), 不许在本文件之外拼 `.SH/.SZ/.BJ`。
- 单位换算只在**有实测依据**的方向上做; 没有依据的方向一律**抛错**而不是猜
  (`norm_vol` 只接受 `vol_unit='lot'`, 见下)。

实测校准 (2026-11-06 / 2026-11-08, 三条都会静默污染数据)
----------------------------------------------------------
1. `amount` 单位 = **元**。`510050.SH` 20261106: vol=6,231,907(手) × 100 × 2.902
   ≈ 18.05 亿 = `amount`=1,805,510,000。`/v1/tables/daily` 的
   `"unit":"thousand CNY"` 是**错的元数据**, 绝不 ×1000。
2. `pct_chg` 是**百分数**(1.46 = +1.46%), `change` 是**元**; 两个名字极易搞反,
   本文件按列名逐个取用, 不做任何推断。
3. `daily.pre_close` 的真实语义是**交易所除权参考价**(= pct_chg 的分母),
   不是 TSP `kline_daily_ext.pre_close` 的「原始昨收」。实测 `688610.SH`
   20261019: AxData `pre_close`=80.57 / `ref_close`=80.5717, 而 TSP 侧原始昨收
   是 113.00 (前一交易日收盘)。因此**daily 出参不含 pre_close/ref_close**:
   canonical `kline_daily` 本就没有这两列, 透传只会把 26 列灌进分区。
4. `vol_unit` 全库实测 **100% 是 `lot`** (daily 20,016,039 行 / minute 最新分区
   1,752,564 行)。因此 `vol` **不需要也不允许**任何换算: 非 `lot` 一律拒绝
   (抛 `AxDataUnitError`), 把「上游悄悄换源/换口径」变成显式失败, 而不是
   静默 ÷100 让它看起来是对的。

代码归一的两个陷阱
------------------
- 源端会把北交所标成 `.SH` (`eastmoney_stock_realtime_snapshot` 返回
  `920085.SH`), 而 `920/43/83/87/88` 段的**规则判定优先于源端后缀** ——
  这就是 2026-10-29 `kline_etf_daily` 事故的根因;
- 反过来, **指数**的裸码本身不可判定交易所 (`000001.SH` 上证指数 vs
  `000001.SZ` 平安银行; `899050.BJ` 北证50 的裸码在规则里会落到 `.SZ`),
  这类码只能沿用源端后缀 —— 前提是它**不是**北交所 (前者已由规则兜住)。
"""
from __future__ import annotations

import logging
import time
from bisect import bisect_left
from datetime import date, datetime
from typing import Any, Literal

import polars as pl

from app.core_rules import schema as core_schema
from app.core_rules import units as core_units
from app.core_rules.ref_price import ex_rights_ref_price
from app.data_providers.base import ProviderRequestError
from app.market_time import CN_TZ
from app.services import symbol_codec

logger = logging.getLogger(__name__)


class AxDataUnitError(ProviderRequestError):
    """AxData 单位契约被打破 (`vol_unit` 不再是 `lot`)。

    继承 `ProviderRequestError` 而不是自定义基类, 是为了让上层既有的
    「明确失败必须抛」通路统一接管: 日K/分钟同步任务落 `failed` 且原因可见,
    绝不会被转成「成功的空表」(AC-8)。provider 层不得捕获后返回空 DataFrame。

    判定逻辑本身在 `app.core_rules.units.norm_vol`（唯一实现）；本类只负责
    「抛哪个异常」，让上层按 provider 语义识别。
    """

# canonical 出参列 —— 唯一权威在 `app/core_rules/schema.py`，这里只做别名。
# DAILY: 去掉 quote_ts (历史日K不带行情时刻, 多一列都会被 _persist_daily_chunks
#         原样写进新分区)。
# MINUTE: **含 source**。AxData 自己就知道这一行来自哪条链路 (`source=self.name`)，
#         出参不带就等于让落盘层补 null —— 那正是 2026-11-09 全分区 source 为空的根因。
DAILY_OUT_COLS: tuple[str, ...] = core_schema.DAILY_PROVIDER_COLS
MINUTE_OUT_COLS: tuple[str, ...] = core_schema.MINUTE_COLS
# minute 原始入参列 (源端字段名)。显式列出而不是取 `rows[0].keys()`:
# 源端个别行可能缺键, 按首行推断会整列消失。
_MINUTE_IN_COLS: tuple[str, ...] = (
    "ts_code", "trade_date", "minute_time",
    "open", "high", "low", "close", "vol", "amount", "vol_unit",
)

# 交易所后缀取值 (与 symbol_codec.exchange_of 的返回集合一致); 只做比较, 不做拼接
_BJ_EXCHANGE = "BJ"

# 成交额量级自检的合理区间: amount / (close × volume × 100)
_AMOUNT_RATIO_MIN = 0.5
_AMOUNT_RATIO_MAX = 2.0
_AMOUNT_SAMPLE_ROWS = 2000


def to_symbol(vendor_code: str | None) -> str | None:
    """AxData `ts_code` / `instrument_id` → TSP `symbol`。无法判定返回 None (不猜)。

    - 北交所优先: 裸码命中 `920/43/83/87/88` → `.BJ`, **覆盖源端后缀**
      (源端把 920xxx 标成 `.SH` 的已知缺陷);
    - 其余情况裸码规则与源端后缀一致 → 用规则结果;
    - 裸码规则与源端后缀冲突且非北交所 → 采用源端后缀 (指数码段:
      `000688.SH` 科创50 / `899050.BJ` 北证50 的裸码不可判定, 规则会误判成 `.SZ`)。
    """
    if not vendor_code:
        return None
    bare = symbol_codec.bare_code(vendor_code)
    rule = symbol_codec.symbol_from_bare(bare)
    if rule is None:
        return None
    if symbol_codec.exchange_of(rule) == _BJ_EXCHANGE:
        return rule
    vendor_exchange = symbol_codec.exchange_of(vendor_code)
    if vendor_exchange and vendor_exchange != symbol_codec.exchange_of(rule):
        # 源端后缀优先 (指数码段): 原样返回清理后的源端写法, 不自己拼后缀
        return str(vendor_code).strip().upper()
    return rule


def to_date(trade_date: str | None) -> date | None:
    """`"20261106"` / `"2026-11-06"` → `date`。无法解析返回 None。"""
    if not trade_date:
        return None
    text = str(trade_date).strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # 兼容带时间的写法 ("2026-11-06 00:00:00" / ISO)
    try:
        return datetime.fromisoformat(text[:19]).date()
    except ValueError:
        return None


def date_to_vendor(value: date | datetime | None) -> str:
    """`date` → AxData 入参口径 `"YYYYMMDD"` (分页切窗用)。"""
    if value is None:
        raise ValueError("date_to_vendor 需要具体日期")
    if isinstance(value, datetime):
        value = value.date()
    return value.strftime("%Y%m%d")


def to_datetime(trade_date: str | None, minute_time: str | None) -> datetime | None:
    """`trade_date` + `minute_time` → 北京墙钟 **naive** datetime (TSP 分钟契约)。

    AxData 的 `minute_time` 只给 `HH:MM:SS` (刻意不含日期), 组合后按北京时区
    解释再剥离 tzinfo —— 与 `kline_sync._enforce_minute_beijing_wallclock` 同口径。
    """
    day = to_date(trade_date)
    if day is None or not minute_time:
        return None
    text = str(minute_time).strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            clock = datetime.strptime(text, fmt).time()
        except ValueError:
            continue
        return datetime.combine(day, clock, tzinfo=CN_TZ).replace(tzinfo=None)
    return None


def norm_vol(vol: Any, vol_unit: str | None, *, symbol: str | None = None) -> float | None:
    """成交量 → **手**。判定逻辑唯一实现在 `app.core_rules.units.norm_vol`。

    本函数只做两件事: 转发, 以及把异常类型换成本模块的 `AxDataUnitError`
    （它继承 `ProviderRequestError`，上层据此把任务标成 `failed` 而不是
    「成功的空表」）。**不要在这里复制一份判定** —— 那正是三份副本的起点。

    行为表（详细理由见 core_rules.units）：

    | `vol_unit` | 行为 |
    | --- | --- |
    | `"lot"` (严格相等) | 原值 → float |
    | `None` / 空白 | 返回 `None` (未声明单位, 不猜) |
    | `"share"` | 抛 `AxDataUnitError` |
    | 任何其它值 (含 `"LOT"` / `"LOT "` / `"手"`) | 抛 `AxDataUnitError` |
    """
    try:
        return core_units.norm_vol(
            vol, vol_unit, symbol=symbol, unit_error=AxDataUnitError
        )
    except AxDataUnitError as exc:
        # 消息前缀改成 AxData 侧口径，便于日志里一眼看出是哪个源。
        raise AxDataUnitError(f"AxData {exc}") from None


def norm_pct(pct: Any, *, source_unit: Literal["percent", "decimal"]) -> float | None:
    """比例值 → **小数制** (0.0146 = 1.46%)。转发 `core_rules.units.norm_pct`。"""
    return core_units.norm_pct(pct, source_unit=source_unit)


def norm_amount(amount: Any) -> float | None:
    """成交额 → **元**。转发 `core_rules.units.norm_amount`（恒等映射，绝不 ×1000）。"""
    return core_units.norm_amount(amount)


def derive_bps(pb_mrq: Any, last_price: Any) -> float | None:
    """市净率 + 最新价 → 每股净资产 (元)。`bps = price / pb`。

    与 fuyao `_derive_bps` 同口径: 两份快照同源同刻, 相除即得。

    **不能用 `norm_amount` 处理 `pb_mrq`**: 那是「元」的换算点, 而 `pb_mrq` 是
    无量纲倍数。直接透传会让 `metrics.bps` 装进市净率, 下游 `pb_latest` 因子
    (`close / bps`) 于是输出「元」而不是「倍」—— 静默错数, 排序被股价主导。

    任一侧缺失/非正数返回 None (宁可留空, 不造 0 或 inf)。
    """
    pb = _to_float(pb_mrq)
    price = _to_float(last_price)
    if pb is None or price is None or pb <= 0 or price <= 0:
        return None
    return price / pb


def check_amount_scale(df: pl.DataFrame | None) -> float | None:
    """成交额量级自检: median(amount / (close × volume × 100)) 应落在 [0.5, 2]。

    用于防「amount 被误判千元 ×1000」这类**静默**污染 (偏差 1000 倍但表格照样渲染)。
    返回实测中位数 (无有效样本返回 None); 越界时打 ERROR 日志但**不抛异常** ——
    单日个别标的数据异常不该让全市场同步中断, 而 ERROR 足以让运维发现。
    """
    if df is None or df.is_empty():
        return None
    needed = {"close", "volume", "amount"}
    if not needed.issubset(set(df.columns)):
        return None
    sample = df.select(
        pl.col("close").cast(pl.Float64, strict=False),
        pl.col("volume").cast(pl.Float64, strict=False),
        pl.col("amount").cast(pl.Float64, strict=False),
    ).drop_nulls()
    if sample.is_empty():
        return None
    if sample.height > _AMOUNT_SAMPLE_ROWS:
        # 均匀抽样即可, 无需全量算 (2000 行的中位数已足够稳定)
        step = max(1, sample.height // _AMOUNT_SAMPLE_ROWS)
        sample = sample.gather_every(step)
    ratio = sample.select(
        (pl.col("amount") / (pl.col("close") * pl.col("volume") * 100.0)).median().alias("ratio")
    )["ratio"][0]
    if ratio is None:
        return None
    value = float(ratio)
    if not (_AMOUNT_RATIO_MIN <= value <= _AMOUNT_RATIO_MAX):
        logger.error(
            "AxData 成交额量级异常: median(amount/(close*volume*100))=%.4f 不在 [%.1f, %.1f], "
            "疑似 amount 单位被误判 (AxData 实测单位为元, 不得 ×1000/%s)",
            value, _AMOUNT_RATIO_MIN, _AMOUNT_RATIO_MAX, 1000,
        )
    return value


def daily_from_rows(
    rows: list[dict[str, Any]],
    *,
    asset_type: str = "stock",
    source: str = "axdata",
) -> pl.DataFrame:
    """`daily` 原始行 → canonical 8 列 (symbol/date/OHLC/volume/amount)。

    严格只出 8 列: `kline_sync._persist_daily_chunks` 在「目标分区不存在」时
    **直接写 provider 原始列**, 顺手透传 pre_close/pct_chg 会把 26 列灌进
    `kline_daily`。`asset_type` 只用于「指数不支持」的显式短路 (AxData `daily`
    表无指数行, 实测 `000001.SH` 返 0 行), 不进输出列。
    """
    if asset_type == "index":
        return pl.DataFrame(schema=_daily_schema())
    out: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("ts_code"))
        day = to_date(row.get("trade_date"))
        if symbol is None or day is None:
            dropped += 1
            continue
        out.append({
            "symbol": symbol,
            "date": day,
            "open": _to_float(row.get("open")),
            "high": _to_float(row.get("high")),
            "low": _to_float(row.get("low")),
            "close": _to_float(row.get("close")),
            "volume": norm_vol(row.get("vol"), row.get("vol_unit"), symbol=symbol),
            "amount": norm_amount(row.get("amount")),
        })
    if dropped:
        logger.warning("AxData daily: %d 行缺 ts_code/trade_date 已丢弃 (共 %d 行)", dropped, len(rows))
    if not out:
        return pl.DataFrame(schema=_daily_schema())
    return (
        pl.DataFrame(out, schema=_daily_schema())
        .select(list(DAILY_OUT_COLS))
        .sort(["symbol", "date"])
    )


def minute_from_rows(
    rows: list[dict[str, Any]],
    *,
    asset_type: str = "stock",
    source: str = "axdata",
) -> pl.DataFrame:
    """`minute` 原始行 → canonical (symbol/datetime/OHLC/volume/amount/**source**), 北京墙钟 naive。

    `asset_type` 仅为与 `daily_from_rows` 保持同一契约签名（调用方按统一方式传参），
    不进输出列 —— canonical 分钟表没有资产类型列。

    `source` **进输出列**：它是「这一行由哪条链路写入」的唯一凭据，健康检查判分钟线
    缺口靠它。provider 自己就知道来源（`source=self.name`），出口就该带上；此前
    出参不带、落盘层补 null、`intraday_persist` 再手工补一次，是 source 恒为 null 的根因。

    `amount` 允许为 null (源端个别分钟无成交额)。`datetime` 解析失败的行丢弃并告警,
    绝不落 null datetime —— 那会在落盘时产生 `date=None` 垃圾分区。

    为什么不是逐行 `for row in rows`
    --------------------------------
    全市场单日 150 万行, 逐行 Python 转换实测 182s CPU (2026-11-10), 且受 GIL
    限制无法靠线程摊掉 —— 盘中 300s 一轮直接被这一层吃掉。但**不能**为此放宽口径:

    - 代码归一只对**去重后的 ts_code** 做 (单块 ≤300 个), 结果用 `replace_strict`
      映射回全表, 与逐行调用 `to_symbol` 完全等价;
    - 时间归一只对**去重后的 (trade_date, minute_time)** 做 (单日 ≤241 组),
      同理等价, 且 `to_datetime` 的多格式容错行为原样保留;
    - `vol_unit` 仍按 `norm_vol` 的规则校验: 非空且不等于 `"lot"` 一律抛
      `AxDataUnitError`; 空/缺失 → volume 为 null。

    也就是说: 加速只发生在「同一份逻辑少调用 1.25 万倍」, 判定规则一条没改。
    """
    if not rows:
        return pl.DataFrame(schema=_minute_schema())

    raw = pl.DataFrame(
        {name: [row.get(name) for row in rows] for name in _MINUTE_IN_COLS},
        infer_schema_length=None,
    )

    # ── 单位校验: 先于取值, 与 norm_vol 的「schema 级契约」语义一致 ──────────
    # 判定本身在 core_rules.units.check_vol_unit（与 norm_vol 同一份实现），
    # 这里只对去重后的值逐个调 —— 批量路径与标量路径不可能漂移。
    for unit in raw["vol_unit"].unique().to_list():
        if unit is None:
            continue
        sample = (
            raw.filter(pl.col("vol_unit") == unit)["ts_code"].head(3).to_list()
            if str(unit).strip()
            else None
        )
        try:
            core_units.check_vol_unit(unit, detail=f"样本代码={sample}" if sample else "")
        except core_units.UnitError as exc:
            raise AxDataUnitError(f"AxData {exc}") from None

    # ── 代码归一: 只算去重后的 ts_code ───────────────────────────────────────
    codes = [c for c in raw["ts_code"].unique().to_list() if c is not None]
    symbol_map = {code: to_symbol(code) for code in codes}

    # ── 时间归一: 只算去重后的 (trade_date, minute_time) ─────────────────────
    stamps = raw.select(["trade_date", "minute_time"]).unique()
    stamp_map: dict[str, datetime | None] = {}
    for day, clock in zip(stamps["trade_date"].to_list(), stamps["minute_time"].to_list()):
        if day is None or clock is None:
            continue
        key = f"{day}|{clock}"
        stamp_map[key] = to_datetime(day, clock)
    stamp_keys = pl.format("{}|{}", pl.col("trade_date"), pl.col("minute_time"))

    frame = raw.with_columns(
        pl.col("ts_code").replace_strict(symbol_map, default=None).alias("symbol"),
        stamp_keys.replace_strict(stamp_map, default=None).alias("datetime"),
        pl.col("open").cast(pl.Float64, strict=False),
        pl.col("high").cast(pl.Float64, strict=False),
        pl.col("low").cast(pl.Float64, strict=False),
        pl.col("close").cast(pl.Float64, strict=False),
        pl.col("amount").cast(pl.Float64, strict=False),
        # 按行判定, 不能用一个全局 has_unit 标志: 同一批里既有 lot 也有空单位时,
        # 空单位那几行的 volume 必须是 null (与逐行 norm_vol 一致)。
        pl.when(
            pl.col("vol_unit").is_not_null()
            & (pl.col("vol_unit").cast(pl.Utf8).str.strip_chars() != "")
        )
        .then(pl.col("vol").cast(pl.Float64, strict=False))
        .otherwise(pl.lit(None, dtype=pl.Float64))
        .alias("volume"),
        # `source` 是**本 provider 自己就知道的事实**（入参），不是上游帧的列。
        # 在出口落成实体列，下游落盘层与 intraday_persist 都不必再补一次 ——
        # 手工补列是 2026-11-09 全分区 source 为空的直接原因。
        pl.lit(source, dtype=pl.String).alias("source"),
    )

    total = frame.height
    frame = frame.filter(
        pl.col("symbol").is_not_null() & pl.col("datetime").is_not_null()
    )
    dropped = total - frame.height
    if dropped:
        logger.warning(
            "AxData minute: %d 行缺 ts_code/minute_time 已丢弃 (共 %d 行)", dropped, total
        )
    if frame.is_empty():
        return pl.DataFrame(schema=_minute_schema())
    return frame.select(list(MINUTE_OUT_COLS)).sort(["symbol", "datetime"])


def realtime_from_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`tencent_realtime_snapshot` 原始行 → `get_realtime` 行契约。

    输出字段 (与 fuyao 插件同契约, `quote_service` 直接消费):
      symbol, name, last_price, prev_close, open, high, low, volume(手), amount(元),
      change_pct(小数制), change_amount(元), amplitude(小数制), timestamp(ms), session

    刻意**不填** `turnover_rate`: 源端给的是百分数, 而 realtime 入口契约是小数制,
    且 `quote_service._build_quote_extra` 对「整列 null」会丢弃该列 → 由 enriched
    用股本口径回算 (与 fuyao 现状一致)。宁缺勿错。
    """
    out: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("ts_code"))
        if symbol is None:
            dropped += 1
            continue
        out.append({
            "symbol": symbol,
            "name": row.get("name"),
            "last_price": _to_float(row.get("last_price")),
            "prev_close": _to_float(row.get("pre_close")),
            "open": _to_float(row.get("open")),
            "high": _to_float(row.get("high")),
            "low": _to_float(row.get("low")),
            "volume": _to_float(row.get("volume")),
            "amount": norm_amount(row.get("amount")),
            "change_pct": norm_pct(row.get("change_pct"), source_unit="percent"),
            "change_amount": _to_float(row.get("change")),
            "amplitude": norm_pct(row.get("amplitude_pct"), source_unit="percent"),
            "timestamp": quote_time_to_ms(row.get("quote_time")),
            "turnover_rate": None,
            "session": None,
        })
    if dropped:
        logger.warning("AxData realtime: %d 行无法归一代码已丢弃 (共 %d 行)", dropped, len(rows))
    return out


def quote_time_to_ms(quote_time: Any) -> int | None:
    """源端快照时间 `"YYYYMMDDHHMMSS"` (北京墙钟) → epoch 毫秒。

    `quote_service._build_daily` 用该时间戳做「停牌股回归」过滤 (判北京日期),
    因此必须按北京时区解释; 解析失败返回 None (下游按「无法判断」保留该行)。
    """
    if quote_time is None:
        return None
    text = str(quote_time).strip()
    if not text:
        return None
    for fmt in ("%Y%m%d%H%M%S", "%Y-%m-%d %H:%M:%S", "%Y%m%d%H%M"):
        try:
            moment = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return int(moment.replace(tzinfo=CN_TZ).timestamp() * 1000)
    return None


# ====================================================================
# adj_factor: 除权除息事件 → 单事件因子 (与 fuyao 插件同一口径)
# ====================================================================
#
# 为什么不用 AxData 现成的两个复权接口 (2026-11-09 全量实测):
# - `stock_adj_factor_lgdb`: `event_multiplier` 只有 **3 位小数**, 且 LGDB 复权表
#   对配股事件写 `mult=1.0` (99 条配股事件里 98 条被漏掉) → 92 只股票的复权价会错;
# - `stock_adj_factor_tdx`: 日频前复权因子, 反推单事件倍数与 TSP 差 1e-4~1e-2,
#   超过 `_merge_adj_factor_store` 的 1e-9 变化阈值 → 每次同步误判「因子变了」
#   而触发全市场 enriched 重算。
#
# 可用的第三条路正是 fuyao 插件自己的口径: 交易所除权除息**事件** + 除权日前
# 收盘价 + 交易所参考价公式。全量对拍 41,145 条事件, **41,120 条 (99.94%) 与
# TSP 现有 fuyao 因子差异 < 1e-12** —— 同源同口径, 不是近似。

# 事件字段单位: TDX 0x000f 除权除息事件按「每 10 股」计, TSP 契约按「每股」。
_PER_TEN_SHARES = 10.0

# 巨潮股本接口单位是**万股**, TSP 契约是**股** (实测 600519.SH 125008.1601 → 1250081601)
_WAN_SHARES = 10_000.0

# 因子自检容差: 复权后除权日涨跌幅超出板限 + 该容差 → 视为因子错误, 剔除该事件。
_PRICE_LIMIT_TOLERANCE = 0.02

ADJ_OUT_COLS: tuple[str, ...] = (
    "symbol", "trade_date", "ex_factor",
    "dividend", "bonus", "allot", "allot_price", "prev_close",
)


def price_limit(symbol: str) -> float:
    """按板块给涨跌停幅度 (因子自检容差用)。转发 `core_rules.price_limits`。

    判据是**后缀 `.BJ`**，不是「裸码以 8/4/92 开头」：`920xxx` 段在源端会被
    错标成 `.SH`，靠裸码判断会把北交所股票当成主板。旧实现在当前 instruments
    上与后缀判据等价（实测 0 只不一致），但等价是今天的巧合，不是契约。
    """
    from app.core_rules.price_limits import board_limit_pct

    return board_limit_pct(symbol)


def ref_price(
    prev_close: float, dividend: float, bonus: float, allot: float, allot_price: float
) -> float | None:
    """交易所除权参考价: `(P - D + AR·AP) / (1 + S + AR)`, half-up 保留 2 位。

    转发 `core_rules.ref_price.ex_rights_ref_price`（唯一实现）。
    """
    return ex_rights_ref_price(prev_close, dividend, bonus, allot, allot_price)


def adj_events_from_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_capital_changes_tdx` 的除权除息事件 → 每股口径事件表。

    字段单位 (2026-11-09 逐条核对 601012.SH 全部 14 个事件):
    `c1`=每 10 股派息, `c2`=配股价 (元/股), `c3`=每 10 股送转, `c4`=每 10 股配股。
    例: 601012 2012-06-26 方案「10 转增 8 股派 1.5 元」→ c1=1.5, c3=8.0,
    对应 TSP `dividend=0.15 / bonus=0.8`。

    全零事件 (无分红送配, 如纯股本变动被归到除权除息类) 直接丢弃 —— 它们没有
    可推导的因子, 保留只会让下游误以为「有事件但因子为 1」。

    注意: TDX 事件表**漏配股** (99 条配股事件里 98 条 `c4` 为 0), 所以它只在
    `stock_adj_factor_fuyao` 不可用时作回退, 不能当主源。
    """
    out: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("ts_code"))
        day = to_date(row.get("event_date"))
        if symbol is None or day is None:
            dropped += 1
            continue
        dividend = (_to_float(row.get("c1")) or 0.0) / _PER_TEN_SHARES
        allot_price = _to_float(row.get("c2")) or 0.0
        bonus = (_to_float(row.get("c3")) or 0.0) / _PER_TEN_SHARES
        allot = (_to_float(row.get("c4")) or 0.0) / _PER_TEN_SHARES
        if dividend == 0.0 and bonus == 0.0 and allot == 0.0:
            continue
        out.append({
            "symbol": symbol,
            "trade_date": day,
            "dividend": dividend,
            "bonus": bonus,
            "allot": allot,
            "allot_price": allot_price,
        })
    if dropped:
        logger.warning("AxData 除权事件: %d 行缺 instrument_id/event_date 已丢弃 (共 %d 行)", dropped, len(rows))
    if not out:
        return pl.DataFrame(schema=_adj_event_schema())
    # 同日多行 (如分红与送转分两条) 合并成一条, 与 fuyao `_load_adj_events` 同语义
    return (
        pl.DataFrame(out, schema=_adj_event_schema())
        .group_by("symbol", "trade_date")
        .agg(
            pl.col("dividend").sum(),
            pl.col("bonus").sum(),
            pl.col("allot").sum(),
            pl.col("allot_price").max(),  # 同日拆行共享配股价
        )
        .sort(["symbol", "trade_date"])
    )


def adj_events_from_fuyao_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_adj_factor_fuyao` 事件明细 → 每股口径事件表。

    与 `adj_events_from_rows` 的区别只在源端单位: 同花顺 dump 的
    `dividend_per_share` / `per_share_bonus` / `allotment_ratio` **已经是每股口径**,
    不做 /10 换算 (TDX 的 `c1`/`c3`/`c4` 才是每 10 股)。

    同日拆行 (分红与送转各一行) 由 AxData 侧合并, 这里再合并一次是幂等的 ——
    保持与 TDX 路径同一出口, 避免两条通道行为分叉。
    """
    out: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("ts_code"))
        day = to_date(row.get("ex_date") or row.get("trade_date"))
        if symbol is None or day is None:
            dropped += 1
            continue
        dividend = _to_float(row.get("dividend_per_share")) or 0.0
        bonus = _to_float(row.get("per_share_bonus")) or 0.0
        allot = _to_float(row.get("allotment_ratio")) or 0.0
        allot_price = _to_float(row.get("allotment_price")) or 0.0
        if dividend == 0.0 and bonus == 0.0 and allot == 0.0:
            continue
        out.append({
            "symbol": symbol,
            "trade_date": day,
            "dividend": dividend,
            "bonus": bonus,
            "allot": allot,
            "allot_price": allot_price,
        })
    if dropped:
        logger.warning(
            "AxData 除权事件(fuyao): %d 行缺 instrument_id/ex_date 已丢弃 (共 %d 行)",
            dropped, len(rows),
        )
    if not out:
        return pl.DataFrame(schema=_adj_event_schema())
    return (
        pl.DataFrame(out, schema=_adj_event_schema())
        .group_by("symbol", "trade_date")
        .agg(
            pl.col("dividend").sum(),
            pl.col("bonus").sum(),
            pl.col("allot").sum(),
            pl.col("allot_price").max(),
        )
        .sort(["symbol", "trade_date"])
    )


def adj_factor_from_events(
    events: pl.DataFrame,
    closes: dict[str, dict[date, float]],
    *,
    self_check: bool = True,
) -> pl.DataFrame:
    """事件表 + 每标的日收盘 → canonical 因子帧 (symbol/trade_date/ex_factor + 明细列)。

    `ex_factor = prev_close / ref_close` (**单事件比值, 非累积**), `prev_close` 取
    除权日前最近一个交易日的收盘价。配股但配股价缺失的事件无法推导, 跳过并告警
    (与 fuyao 一致: 宁可少一行, 不产出错误因子)。

    `self_check=True` 时做涨跌停自检: 若按该因子复权后, 除权日相对前收盘的涨跌幅
    超出板限 + 2%, 说明事件成分或前收盘有误 → 剔除该事件。这条自检来自 fuyao
    插件 (对拍实证能拦住脏事件), 是「宁缺勿错」的最后一道闸。
    """
    schema = _adj_factor_schema()
    if events is None or events.is_empty():
        return pl.DataFrame(schema=schema)

    rows: list[dict[str, Any]] = []
    skipped_no_close = 0
    skipped_no_prev = 0
    skipped_bad_allot = 0
    rejected = 0
    # 预先排序 + 二分定位: 原实现对每个事件都重排整条序列 (O(n²)),
    # 全市场 5.7 万事件 × 单标的数千行时会把推导拖到分钟级。
    ordered: dict[str, list[date]] = {}
    for symbol, series in closes.items():
        if series:
            ordered[symbol] = sorted(series)
    for event in events.iter_rows(named=True):
        symbol = event["symbol"]
        ex_date: date = event["trade_date"]
        dividend = float(event["dividend"] or 0.0)
        bonus = float(event["bonus"] or 0.0)
        allot = float(event["allot"] or 0.0)
        allot_price = float(event["allot_price"] or 0.0)
        if allot > 0 and allot_price <= 0:
            skipped_bad_allot += 1
            continue

        series = closes.get(symbol)
        days = ordered.get(symbol)
        if not series or not days:
            skipped_no_close += 1
            continue
        prev_idx = bisect_left(days, ex_date) - 1
        if prev_idx < 0:
            skipped_no_prev += 1
            continue
        prev_close = series[days[prev_idx]]
        ref = ref_price(prev_close, dividend, bonus, allot, allot_price)
        if ref is None or ref <= 0:
            skipped_bad_allot += 1
            continue
        factor = prev_close / ref

        if self_check:
            ex_idx = prev_idx + 1
            if ex_idx < len(days):
                adjusted_prev = prev_close / factor
                ret = series[days[ex_idx]] / adjusted_prev - 1.0
                if abs(ret) > price_limit(symbol) + _PRICE_LIMIT_TOLERANCE:
                    rejected += 1
                    logger.debug(
                        "AxData 除权因子自检剔除 %s %s: 复权后涨跌幅 %.2f%% 超出板限",
                        symbol, ex_date, ret * 100,
                    )
                    continue

        rows.append({
            "symbol": symbol,
            "trade_date": ex_date,
            "ex_factor": factor,
            "dividend": dividend,
            "bonus": bonus,
            "allot": allot,
            "allot_price": allot_price,
            "prev_close": prev_close,
        })

    if skipped_no_close:
        logger.warning("AxData 除权因子: %d 个事件无原始日K (无法取前收盘), 已跳过", skipped_no_close)
    if skipped_no_prev:
        logger.warning("AxData 除权因子: %d 个事件的前收盘窗口未覆盖, 已跳过", skipped_no_prev)
    if skipped_bad_allot:
        logger.warning("AxData 除权因子: %d 个事件配股成分不完整 (配股价缺失), 已跳过", skipped_bad_allot)
    if rejected:
        logger.warning("AxData 除权因子: %d 个事件未通过涨跌停自检, 已剔除", rejected)
    if not rows:
        return pl.DataFrame(schema=schema)
    return (
        pl.DataFrame(rows, schema=schema)
        .unique(subset=["symbol", "trade_date"], keep="last")
        .sort(["symbol", "trade_date"])
    )


def empty_adj_factor() -> pl.DataFrame:
    """空因子帧 (canonical 列 + 正确 dtype)。"""
    return pl.DataFrame(schema=_adj_factor_schema())


def adj_factor_from_frame(events: pl.DataFrame, closes: pl.DataFrame) -> pl.DataFrame:
    """事件表 + 本地日K收盘帧 → 因子帧 (**join 定位 + 逐事件精算**)。

    `closes` 是 `symbol/date/close` 的 DataFrame (本地 `kline_daily` 投影)。
    全市场 5.7 万事件 + 1,570 万行收盘: 若把收盘装进 Python 嵌套 dict 再逐事件
    查找, 光 dict 构建就要 26s。这里用两次 `join_asof` 把「前收盘 / 除权日收盘」
    一次定位到事件行上, 只剩 5.7 万行需要逐条算参考价 —— 秒级完成。

    **参考价与比值仍用 Python 标量算** (`ref_price` + `/`), 不整体向量化:
    polars 的向量化除法和 Python 标量除法在 1 ULP 上会差 (实测 9/118 行差
    2e-16), 而下游 `_merge_adj_factor_store` 要拿它跟 fuyao 已有因子逐位比,
    1 ULP 差异会让这些标的被误判「因子变了」并触发 enriched 重算。

    口径与 `adj_factor_from_events` 严格一致:
    - `prev_close` = 除权日**之前**最近一根收盘 (`allow_exact_matches=False`);
    - `ref` = `(P - D + AR·AP) / (1 + S + AR)`, half-up 保留 2 位;
    - `ex_factor` = `P / ref`;
    - 自检用除权日**当天或之后**第一根收盘 (`allow_exact_matches=True`)。
    """
    schema = _adj_factor_schema()
    if events is None or events.is_empty() or closes is None or closes.is_empty():
        return pl.DataFrame(schema=schema)

    left = events.sort(["symbol", "trade_date"])
    right = (
        closes.select("symbol", "date", "close")
        .drop_nulls()
        .unique(subset=["symbol", "date"], keep="last")
        .sort(["symbol", "date"])  # unique 之后必须重排: asof 依赖分组内有序
    )
    # `by=` 分组时 polars 不校验组内有序性, 用 `check_sortedness=False` 显式声明
    # 我们已排序, 避免 1.25 的 UserWarning 噪音 (排序由上面的 .sort 保证)。
    located = left.join_asof(
        right.rename({"close": "prev_close"}),
        left_on="trade_date",
        right_on="date",
        by="symbol",
        strategy="backward",
        allow_exact_matches=False,
        check_sortedness=False,
    ).join_asof(
        right.rename({"close": "ex_close"}),
        left_on="trade_date",
        right_on="date",
        by="symbol",
        strategy="forward",
        allow_exact_matches=True,
        check_sortedness=False,
    )

    rows: list[dict[str, Any]] = []
    skipped_no_prev = 0
    skipped_bad_allot = 0
    rejected = 0
    for event in located.iter_rows(named=True):
        symbol = event["symbol"]
        ex_date: date = event["trade_date"]
        dividend = float(event["dividend"] or 0.0)
        bonus = float(event["bonus"] or 0.0)
        allot = float(event["allot"] or 0.0)
        allot_price = float(event["allot_price"] or 0.0)
        if allot > 0 and allot_price <= 0:
            skipped_bad_allot += 1
            continue
        prev_close = event["prev_close"]
        if prev_close is None:
            skipped_no_prev += 1
            continue
        ref = ref_price(prev_close, dividend, bonus, allot, allot_price)
        if ref is None or ref <= 0:
            skipped_bad_allot += 1
            continue
        factor = prev_close / ref
        ex_close = event["ex_close"]
        if ex_close is not None:
            ret = ex_close / (prev_close / factor) - 1.0
            if abs(ret) > price_limit(symbol) + _PRICE_LIMIT_TOLERANCE:
                rejected += 1
                continue
        rows.append({
            "symbol": symbol,
            "trade_date": ex_date,
            "ex_factor": factor,
            "dividend": dividend,
            "bonus": bonus,
            "allot": allot,
            "allot_price": allot_price,
            "prev_close": prev_close,
        })

    if skipped_no_prev:
        logger.warning("AxData 除权因子: %d 个事件的前收盘窗口未覆盖, 已跳过", skipped_no_prev)
    if skipped_bad_allot:
        logger.warning("AxData 除权因子: %d 个事件配股成分不完整 (配股价缺失), 已跳过", skipped_bad_allot)
    if rejected:
        logger.warning("AxData 除权因子: %d 个事件未通过涨跌停自检, 已剔除", rejected)
    if not rows:
        return pl.DataFrame(schema=schema)
    return (
        pl.DataFrame(rows, schema=schema)
        .unique(subset=["symbol", "trade_date"], keep="last")
        .sort(["symbol", "trade_date"])
    )


# ====================================================================
# depth5: 五档盘口
# ====================================================================

_DEPTH_LEVELS = 5


def depth_from_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """`stock_order_book_tdx` 长表 → `{symbol: 标准盘口字典}`。

    源端每标的每档一行 (`level` 1..5), 量单位**手** (实测 `000001.SZ` 买一 2177
    与 TSP 现有一致) → 直接透传, 不做任何换算。

    输出契约以 `depth_service._call_depth_batch` 为准:
    `bid_prices / bid_volumes / ask_prices / ask_volumes / timestamp`。
    (`custom` 包里的 `bids/asks` 是另一套写法, 不要照抄。)

    档位不全 (少于 5 档) 或整档价格为空 → 丢弃该标的: 五档缺档会让「涨停真封」
    判定 (`ask1 == 0`) 读到错的档位, 宁缺勿错。
    """
    grouped: dict[str, dict[int, dict[str, Any]]] = {}
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("ts_code"))
        level = _to_int(row.get("level"))
        if symbol is None or level is None or not (1 <= level <= _DEPTH_LEVELS):
            dropped += 1
            continue
        grouped.setdefault(symbol, {})[level] = row
    if dropped:
        logger.warning("AxData depth5: %d 行缺代码/档位非法已丢弃 (共 %d 行)", dropped, len(rows))

    stamp = int(time.time() * 1000)
    out: dict[str, dict[str, Any]] = {}
    incomplete = 0
    for symbol, levels in grouped.items():
        if len(levels) != _DEPTH_LEVELS:
            incomplete += 1
            continue
        ordered = [levels[i] for i in range(1, _DEPTH_LEVELS + 1)]
        bid_prices = [_to_float(r.get("bid_price")) for r in ordered]
        ask_prices = [_to_float(r.get("ask_price")) for r in ordered]
        if any(p is None for p in bid_prices) or any(p is None for p in ask_prices):
            incomplete += 1
            continue
        out[symbol] = {
            "bid_prices": bid_prices,
            "bid_volumes": [_to_int(r.get("bid_volume")) or 0 for r in ordered],
            "ask_prices": ask_prices,
            "ask_volumes": [_to_int(r.get("ask_volume")) or 0 for r in ordered],
            # 源端不返回逐档时间戳, 用取数时刻; 与 tdxquant 的 fallback 同语义
            "timestamp": stamp,
        }
    if incomplete:
        logger.debug("AxData depth5: %d 只标的档位不全, 已跳过", incomplete)
    return out


# ====================================================================
# financial: 三表 + 指标 (字段映射与 fuyao 插件保持同一 canonical)
# ====================================================================
#
# canonical 列名以 `fuyao/provider.py` 的 `_*_FIELD_MAP` 为唯一口径 —— 前端财务页
# 与回测 `FUNDAMENTAL_FACTORS` 按此消费。这里逐项对拍过 600519.SH 2026Q3:
# 利润表 / 资产负债表 / 现金流量表三表全部字段与原源一致。

INCOME_FIELD_MAP: dict[str, str] = {
    "operating_income": "revenue",
    "operating_costs": "operating_cost",
    "sales_fee": "selling_expense",
    "manage_fee": "admin_expense",
    "research_and_development_expenses": "rd_expense",
    "operating_profit": "operating_profit",
    "profit_total": "total_profit",
    "income_tax_expense": "income_tax",
    "net_profit": "net_income",
    "parent_holder_net_profit": "net_income_attributable",
    "basic_eps": "basic_eps",
}

BALANCE_FIELD_MAP: dict[str, str] = {
    "total_assets": "total_assets",
    "current_assets": "total_current_assets",
    "cash": "cash_and_equivalents",
    "accounts_receivable": "accounts_receivable",
    "total_liabilities": "total_liabilities",
    "total_equity": "total_equity",
}

# 新浪现金流量表是中文长表 (`item_name` → 值), 映射的是项目名而不是英文字段
CASHFLOW_ITEM_MAP: dict[str, str] = {
    "经营活动产生的现金流量净额": "net_operating_cash_flow",
    "投资活动产生的现金流量净额": "net_investing_cash_flow",
    "筹资活动产生的现金流量净额": "net_financing_cash_flow",
    "购建固定资产、无形资产和其他长期资产所支付的现金": "capex",
    "现金及现金等价物净增加额": "net_cash_change",
}

# 官方指标 index_id → canonical (与 fuyao `_METRICS_FIELD_MAP` 完全一致)
METRICS_FIELD_MAP: dict[str, str] = {
    "index_weighted_avg_roe": "roe",
    "total_assets_net_ratio": "roa",
    "sale_gross_margin": "gross_margin",
    "sale_net_interest_ratio": "net_margin",
    "assets_debt_ratio": "debt_to_asset_ratio",
    "calculate_operating_income_yoy_growth_ratio": "revenue_yoy",
    "calculate_parent_holder_net_profit_yoy_growth_ratio": "net_income_yoy",
    "operating_cash_flow_net_divide_income": "operating_cash_to_revenue",
    "inventory_turnover_ratio": "inventory_turnover",
}


def _iso_date(value: Any) -> str | None:
    """`"20260930"` / `"2026-09-30"` → `"2026-09-30"` (财务表 period_end 口径)。"""
    day = to_date(value)
    return day.isoformat() if day is not None else None


def income_from_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_financial_income_fuyao` → income canonical 表。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("symbol"))
        period_end = _iso_date(row.get("period_end"))
        if symbol is None or period_end is None:
            continue
        record: dict[str, Any] = {
            "symbol": symbol,
            "period_end": period_end,
            "announce_date": _iso_date(row.get("report_date")),
        }
        for src, dst in INCOME_FIELD_MAP.items():
            record[dst] = _to_float(row.get(src))
        record["fiscal_year"] = _to_int(row.get("fiscal_year"))
        # 扶摇侧另有 operating_expenses 扩展列, 保持同名透传
        record["operating_expenses"] = _to_float(row.get("operating_expenses"))
        out.append(record)
    return pl.DataFrame(out) if out else pl.DataFrame()


def balance_from_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_financial_statement_tdx` → balance_sheet canonical 表。

    该接口**不含公告日** (`announce_date` 恒为 null); 下游 `_merge_report_history`
    把无公告日的行视为最旧, 因此同一报告期若同时有 fuyao 数据, fuyao 的公告日与
    数值会胜出 —— 与「多源并集共存」的设计一致, 不会用缺公告日的行覆盖旧值。
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("symbol"))
        period_end = _iso_date(row.get("report_period"))
        if symbol is None or period_end is None:
            continue
        record: dict[str, Any] = {
            "symbol": symbol,
            "period_end": period_end,
            "announce_date": None,
        }
        for src, dst in BALANCE_FIELD_MAP.items():
            record[dst] = _to_float(row.get(src))
        record["total_non_current_assets"] = _to_float(row.get("non_current_assets"))
        record["fiscal_year"] = to_date(period_end).year if to_date(period_end) else None
        out.append(record)
    return pl.DataFrame(out) if out else pl.DataFrame()


def cashflow_from_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_financial_report_sina` (现金流量表) 中文长表 → cash_flow canonical 表。

    源端一行一个报表项目 (`item_name` 中文 + `item_value`), 同一报告期多行。
    只取 `CASHFLOW_ITEM_MAP` 里声明的项目; 未声明的项目不进 canonical (它们是
    行业特有明细, 列会随标的漂移)。`publish_date` 即公告日。
    """
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("symbol"))
        period_end = _iso_date(row.get("report_date"))
        item_name = str(row.get("item_name") or "").strip()
        target = CASHFLOW_ITEM_MAP.get(item_name)
        if symbol is None or period_end is None or target is None:
            continue
        key = (symbol, period_end)
        record = grouped.setdefault(key, {
            "symbol": symbol,
            "period_end": period_end,
            "announce_date": _iso_date(row.get("publish_date")),
        })
        value = _to_float(row.get("item_value"))
        if value is not None:
            record[target] = value
    if not grouped:
        return pl.DataFrame()
    frame = pl.DataFrame(list(grouped.values()))
    if "fiscal_year" not in frame.columns:
        frame = frame.with_columns(
            pl.col("period_end").str.slice(0, 4).cast(pl.Int32, strict=False).alias("fiscal_year")
        )
    return frame


def metrics_from_rows(
    rows: list[dict[str, Any]],
    *,
    symbol: str,
    period_end: str | None,
    announce_date: str | None,
    eps_basic: float | None = None,
    bps: float | None = None,
) -> dict[str, Any] | None:
    """`stock_financial_indicators_fuyao` 长表 → metrics 单行 (宽表)。

    源端一行一个指标 (`index_id` + `value`), 百分比指标为百分数 (24.47 = 24.47%),
    与 TSP metrics 现有口径一致 (实测 600519.SH 2026Q3 roe=24.47 逐位吻合)。

    未在 `METRICS_FIELD_MAP` 里的指标**按原名透传** —— 与 fuyao 插件同策略:
    canonical 之外的增量指标不丢, 前端可按列名直接取用。
    """
    record: dict[str, Any] = {
        "symbol": symbol,
        "period_end": period_end,
        "announce_date": announce_date,
        "eps_basic": eps_basic,
        "bps": bps,
    }
    seen = False
    for row in rows:
        index_id = str(row.get("index_id") or "").strip()
        if not index_id:
            continue
        value = _to_float(row.get("value"))
        if value is None:
            continue
        record[METRICS_FIELD_MAP.get(index_id, index_id)] = value
        seen = True
    return record if seen else None


def shares_from_rows(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """`stock_share_change_cninfo` → shares canonical 表 (symbol/period_end/股本)。

    源端股本单位是**万股**, TSP `financials/shares` 与 `instruments` 都是**股**
    (实测 600519.SH: 源端 total_share=125008.1601 → instruments 1250081601)。
    """
    out: list[dict[str, Any]] = []
    for row in rows:
        symbol = to_symbol(row.get("instrument_id") or row.get("symbol"))
        period_end = _iso_date(row.get("change_date"))
        if symbol is None or period_end is None:
            continue
        total = _to_float(row.get("total_share"))
        float_share = _to_float(row.get("circulating_share"))
        if total is None and float_share is None:
            continue
        out.append({
            "symbol": symbol,
            "period_end": period_end,
            "announce_date": _iso_date(row.get("announcement_date")),
            "total_shares": total * _WAN_SHARES if total is not None else None,
            "float_shares": float_share * _WAN_SHARES if float_share is not None else None,
            "fiscal_year": to_date(period_end).year if to_date(period_end) else None,
        })
    if not out:
        return pl.DataFrame()
    return (
        pl.DataFrame(out)
        .unique(subset=["symbol", "period_end"], keep="last")
        .sort(["symbol", "period_end"])
    )


def _to_int(value: Any) -> int | None:
    number = _to_float(value)
    return None if number is None else int(number)


def _to_float(value: Any) -> float | None:
    return core_units.to_float(value)


def _daily_schema() -> dict[str, type[pl.DataType]]:
    return core_schema.daily_provider_schema()


def _minute_schema() -> dict[str, type[pl.DataType]]:
    return core_schema.minute_schema()


def _adj_event_schema() -> dict[str, type[pl.DataType]]:
    return {
        "symbol": pl.String,
        "trade_date": pl.Date,
        "dividend": pl.Float64,
        "bonus": pl.Float64,
        "allot": pl.Float64,
        "allot_price": pl.Float64,
    }


def _adj_factor_schema() -> dict[str, type[pl.DataType]]:
    return {
        "symbol": pl.String,
        "trade_date": pl.Date,
        "ex_factor": pl.Float64,
        "dividend": pl.Float64,
        "bonus": pl.Float64,
        "allot": pl.Float64,
        "allot_price": pl.Float64,
        "prev_close": pl.Float64,
    }


def index_daily_from_rows(
    rows: list[dict[str, Any]],
    *,
    source: str = "axdata",
) -> pl.DataFrame:
    """`index_daily` 原始行 → canonical 8 列 (symbol/date/OHLC/volume/amount)。

    与 `daily_from_rows` 的唯一实质差异: **不做停牌/零成交过滤**, 也不因
    `asset_type="index"` 短路返回空。指数点位是编制方发布的合成值, 债券/货币
    类指数无成交日仍有有效点位 (2026-11-13 399299.SZ volume=0 / close=253.089),
    过滤掉会让当日分区少品种且重拉补不回来。

    只出 8 列的原因同 `daily_from_rows`: `_persist_daily_chunks` 在目标分区
    不存在时直接写 provider 原始列, 多出的 name/index_type/source 会灌进
    `kline_index_daily`。
    """
    out: list[dict[str, Any]] = []
    dropped = 0
    for row in rows:
        symbol = to_symbol(row.get("ts_code"))
        day = to_date(row.get("trade_date"))
        if symbol is None or day is None:
            dropped += 1
            continue
        out.append({
            "symbol": symbol,
            "date": day,
            "open": _to_float(row.get("open")),
            "high": _to_float(row.get("high")),
            "low": _to_float(row.get("low")),
            "close": _to_float(row.get("close")),
            "volume": norm_vol(row.get("vol"), row.get("vol_unit"), symbol=symbol),
            "amount": norm_amount(row.get("amount")),
        })
    if dropped:
        logger.warning("AxData index_daily: %d 行缺 ts_code/trade_date 已丢弃 (共 %d 行)",
                       dropped, len(rows))
    if not out:
        return pl.DataFrame(schema=_daily_schema())
    return (
        pl.DataFrame(out, schema=_daily_schema())
        .select(list(DAILY_OUT_COLS))
        .sort(["symbol", "date"])
    )


def empty_daily() -> pl.DataFrame:
    """空日K帧 (canonical 8 列, 正确 dtype)。

    provider 的所有「如实返回空」都必须走这里: 空帧的 schema 一旦与
    `daily_from_rows` 各写一份, 就会在「无数据的窗口」悄悄产生 string/dtype
    漂移, 落盘后与其它分区拼不起来。
    """
    return pl.DataFrame(schema=_daily_schema())


def empty_minute() -> pl.DataFrame:
    """空分钟帧 (canonical 9 列含 `source`, `datetime` 为 naive `Datetime("us")`)。"""
    return pl.DataFrame(schema=_minute_schema())


__all__ = [
    "ADJ_OUT_COLS",
    "BALANCE_FIELD_MAP",
    "CASHFLOW_ITEM_MAP",
    "DAILY_OUT_COLS",
    "INCOME_FIELD_MAP",
    "METRICS_FIELD_MAP",
    "MINUTE_OUT_COLS",
    "AxDataUnitError",
    "adj_events_from_fuyao_rows",
    "adj_events_from_rows",
    "adj_factor_from_events",
    "adj_factor_from_frame",
    "balance_from_rows",
    "cashflow_from_rows",
    "check_amount_scale",
    "daily_from_rows",
    "date_to_vendor",
    "depth_from_rows",
    "empty_adj_factor",
    "empty_daily",
    "index_daily_from_rows",
    "empty_minute",
    "income_from_rows",
    "metrics_from_rows",
    "minute_from_rows",
    "norm_amount",
    "norm_pct",
    "norm_vol",
    "price_limit",
    "quote_time_to_ms",
    "realtime_from_rows",
    "ref_price",
    "shares_from_rows",
    "to_date",
    "to_datetime",
    "to_symbol",
]
