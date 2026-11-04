#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 日期索引 (date -> [code]) 的唯一实现。

为什么单独抽出这个模块
----------------------
`data/.cache/lgdb_daily_index.json` 是「LGDB `日k` 全表 keys 按日期聚合」的一次性
快照, 有三处消费者各自复写了一段几乎逐字相同的读取逻辑:

    lgdb_daily_ext_backfill._load_daily_index()     -> kline_daily_ext / kline_etf_daily_ext
    lgdb_daily_ohlcv_backfill._load_daily_index()   -> kline_daily / kline_etf_daily
    lgdb_quality_audit.load_index()                 -> 全量数据质量审计

三份拷贝的共同缺陷: **只看文件是否存在, 从不看 mtime**。缓存一旦被某次运行 dump 下
来就永不刷新, 索引里缺的日期一律被判为「不需要补」, 于是静默漏补 —— 2026-10-22
ETF/LOF 漏补 366 只、2026-10-26~10-30 ext 表断更 4 个交易日都是这么来的。

抽成一份实现, 让「过期判定」只有一处可改。**注意 `lgdb_backfill_lof_etf.load_index`
是第一个独立的修复版且正在跑, 刻意不收编到本模块**(避免动它在跑的回补链路)。

过期判据: mtime, 不是「缓存最新日 < 本地最新分区」
--------------------------------------------------
沿用 `lgdb_backfill_lof_etf.load_index` 的既有决策, 勿推翻: `kline_etf_daily` 的
**当日分区是盘中**由分钟聚合写入的 (`intraday_persist._aggregate_minute_to_daily`),
而 LGDB 当日日K 要盘后才入库 —— 两者天然差一天。若用本地分区当判据, 每次运行都会
重建 (1998 万 key, 14~36s)。mtime 判定已足够: 回补是盘后/手动任务, 隔天缓存必然过期。

失败一律降级, 不向上抛
----------------------
重建失败 (LGDB 不可达/超时) 且手上还有过期缓存 → 用过期缓存继续 + WARNING。
既无缓存又重建失败 → 返回空 dict, 让调用方按「本日无标的可补」处理并告警,
而不是把整条管道炸掉 (ext 回补属 Step 2.4, 明确不允许阻断管道)。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

# 缓存超过该天数即视为过期。回补是盘后/手动任务, 隔天缓存必然过期。
DEFAULT_MAX_AGE_DAYS = 1

# 全表 keys 是单次大请求 (1998 万 key / 约 200MB JSON), 必须给足超时。
KEYS_TIMEOUT = 600.0

# 单键探测 (cmd=len) 的判活标杆: 贵州茅台。它都没数据说明 LGDB 读取链路本身有问题,
# 不能据此断言「当日尚未入库」—— 两种情况的处置完全不同。
PROBE_CALIBRATION_CODE = "600519"

# 单键探测超时。实测 22ms 返回, 给 10s 只是防御 LGDB 抖动。
PROBE_TIMEOUT = 10.0


def index_cache_path() -> Path:
    """缓存路径: 项目根 data/.cache/lgdb_daily_index.json；找不到 data 目录回落 /tmp。"""
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data").is_dir():
            return up / "data" / ".cache" / "lgdb_daily_index.json"
    return Path("/tmp/lgdb_daily_index.json")


def read_index_cache(cache: Path | None) -> tuple[dict[str, list[str]] | None, str]:
    """读索引缓存。返回 (idx, 不可用原因)；idx=None 表示缓存不可用。

    半个文件 / JSON 损坏 / 空 dict 都当作不可用 —— 让调用方走重建, 而不是带着
    残缺索引静默跑完。
    """
    if cache is None or not cache.is_file():
        return None, "缓存不存在"
    try:
        with cache.open(encoding="utf-8") as f:
            idx = json.load(f)
    except Exception as e:  # noqa: BLE001 — 损坏文件必须能自愈
        return None, f"缓存解析失败: {e}"
    if not isinstance(idx, dict) or not idx:
        return None, "缓存内容为空或格式不符 (期望 date -> [code])"
    return idx, ""


def build_index_from_keys(keys: Any) -> dict[str, list[str]]:
    """把 LGDB `cmd=keys&t=日k` 的响应聚成 {date: [code]}。

    键格式为 `日k:<code>:<yyyymmdd>` —— 取 parts[1] 为代码、parts[2] 为日期。
    """
    idx: dict[str, list[str]] = {}
    for k in keys or ():
        if not isinstance(k, str):
            continue
        parts = k.split(":")
        if len(parts) >= 3:
            idx.setdefault(parts[2], []).append(parts[1])
    return idx


def rebuild_index(
    get_client: Callable[[], Any],
    cache: Path | None,
    *,
    lgdb_url: str,
    log: Callable[[str], None] = print,
) -> dict[str, list[str]]:
    """走 LGDB 全表 keys 重建索引, 成功后原子写回缓存。

    原子写回: 先写 `<cache>.tmp` 再 `os.replace`, 避免并发进程读到半个文件。
    写缓存失败不影响本次运行 (只在内存里用)。
    """
    resp = get_client().get(
        lgdb_url, params={"cmd": "keys", "t": "日k", "json": "1"}, timeout=KEYS_TIMEOUT
    )
    resp.raise_for_status()
    idx = build_index_from_keys(resp.json())
    if not idx:
        raise RuntimeError("LGDB 日k keys 解析结果为空")

    if cache is not None:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.parent / (cache.name + ".tmp")
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(idx, f)
            os.replace(tmp, cache)      # 原子替换
        except Exception as e:  # noqa: BLE001 — 写缓存失败不影响本次运行
            msg = f"索引缓存写回失败(不影响本次运行): {e}"
            logger.warning(msg)
            log(msg)
    return idx


def load_date_index(
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
    *,
    get_client: Callable[[], Any],
    lgdb_url: str,
    cache_path: Path | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, list[str]]:
    """读 LGDB 日期索引 (date -> [code])，过期/缺失/损坏则重建。

    参数
    ----
    max_age_days : 缓存 mtime 超过该天数即重建。
    get_client   : 返回 httpx.Client 的无参可调用 —— 各调用方有自己的超时/连接池
                   配置 (线程本地 client), 故由调用方注入而不是本模块自建。
    lgdb_url     : LGDB 端点 (统一来自 `lgdb_endpoint.LGDB_URL`)。
    cache_path   : 缓存路径, 默认 `index_cache_path()`;
                   显式传 None 且不重建时表示「只读内存/不做磁盘缓存」。
    log          : 日志 sink, CLI 场景是 print, 管道场景可传 logger.info。

    返回
    ----
    dict[str, list[str]]。**本函数不抛异常**: 无缓存且重建失败时返回空 dict,
    由调用方判定「本日无标的可补」并自行告警。
    """
    cache = index_cache_path() if cache_path is None else cache_path

    idx, why = read_index_cache(cache)

    # 缓存可读但可能已过期 —— 先留一份引用, 重建失败时用来降级。
    stale = idx
    if idx is not None and cache is not None:
        try:
            mtime = datetime.fromtimestamp(cache.stat().st_mtime)
        except OSError as e:  # noqa: BLE001 — 刚被删/无权限, 当作缓存不可用
            idx = None
            why = f"缓存 stat 失败: {e}"
        else:
            age_days = (datetime.now() - mtime).total_seconds() / 86400
            if age_days > max_age_days:
                idx = None
                why = f"{age_days:.1f} 天未更新 (mtime {mtime:%Y-%m-%d %H:%M})"

    if idx is not None:
        log(f"  复用日期索引缓存 ({len(idx):,} 天, 最新 {max(idx)})")
        return idx

    log(f"  日期索引{why} → 重建 (LGDB 日k 全表 keys, 约 14~36s)...")
    try:
        idx = rebuild_index(get_client, cache, lgdb_url=lgdb_url, log=log)
    except Exception as e:  # noqa: BLE001 — 重建失败一律降级, 不向上抛
        if stale:
            msg = (
                f"日期索引重建失败 ({e!r}), 降级使用过期缓存: {cache} "
                f"({len(stale):,} 天, 最新 {max(stale)}) —— "
                f"最新日之后的日期将无法回补"
            )
            logger.warning(msg)
            log(f"  ⚠ {msg}")
            return stale
        msg = f"日期索引缓存不存在且重建失败 ({e!r}) —— 本次无任何日期可回补"
        logger.warning(msg)
        log(f"  ⚠ {msg}")
        return {}

    log(
        f"  索引重建完成: {sum(len(v) for v in idx.values()):,} 条 / {len(idx):,} 天 "
        f"({min(idx)} ~ {max(idx)})"
    )
    return idx


def _len_of(get_client: Callable[[], Any], lgdb_url: str, key: str) -> int:
    """`cmd=len` 探测单个 key 的记录数。任何异常/非数字都当 0 (探测不能抛)。"""
    try:
        resp = get_client().get(
            lgdb_url, params={"cmd": "len", "t": key, "json": "1"}, timeout=PROBE_TIMEOUT
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception:  # noqa: BLE001 — 探测失败按「没有」处理, 由调用方走告警
        return 0
    try:
        return int(payload)
    except (TypeError, ValueError):
        return 0


def probe_day(
    ymd: str,
    *,
    get_client: Callable[[], Any],
    lgdb_url: str,
    calibration_code: str = PROBE_CALIBRATION_CODE,
) -> str:
    """用一次单键探测判断 LGDB `日k` 有没有 ymd 这天的数据。

    为什么需要它
    ------------
    2026-11-04 查明的 ext 断更: `daily_pipeline` 的 Step 2.4 只回补「今天」,
    而日期索引缓存的 mtime 判据允许它最多 1 天旧 —— 每晚 23:00 那次重试重建
    索引时 LGDB 只有到「昨天」的日K, 重建出来就必然缺「今天」; 次日 19:00
    主管道复用一个仅差 1 天、判为「未过期」的缓存, **永远缺当日键**, 于是
    每天 0 只空转 (11-03 试 4 次 / 11-04 试 8 次)。

    要打破这个循环, 必须先知道「LGDB 到底有没有今天」。拉全表 keys (22s,
    460MB JSON) 太贵, 而单个精确键 `日k:<code>:<ymd>` 实测 **22ms** 返回,
    拿它问一次就能定性。

    返回值分三档 —— **不要合并成一档**
    --------------------------------
    - ``"present"``: LGDB 确实有这天的数据。调用方应据此前移索引 (重建全表
      keys), **而不是**只补探测用的那一只 —— 单只补进去会写出一个只有 1 行
      的残缺分区。
    - ``"absent"``: 标杆代码今天都没有 → LGDB 该日确实尚未入库。正确处置是
      「今天不写, 留待下一轮重试」, 不是报错。
    - ``"unreachable"``: 标杆代码连历史某日都探测不到 → LGDB 读取链路有问题,
      与「今天没数据」是两回事, 必须走告警分支。
    """
    if _len_of(get_client, lgdb_url, f"日k:{calibration_code}:{ymd}") > 0:
        return "present"
    # 当日没有时再确认一次链路是否活着: 标杆代码至少要有历史日K。
    # 不传 ymd 的 `日k:<code>` 是部分索引, 实测 600519 返 6035 条。
    if _len_of(get_client, lgdb_url, f"日k:{calibration_code}") > 0:
        return "absent"
    return "unreachable"
