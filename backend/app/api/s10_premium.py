"""S10 ETF 溢价监控 API — 现价(fuyao实时快照) vs T-1净值(AxData `fund_nav` 表)。

净值读取路径由偏好 `fund_nav_source` 决定 (axdata/local/lgdb, 默认 axdata);
LGDB「基金净值」仅保留为回退, 见 `_load_navs()`。

规则口径 (2026-08-07 用户定稿, 搬自 trading/scripts/s10_live_signal.py):
- 160723 / 513100: 溢价 >10% → ⚠️提示 + 历史胜率 (回测: 160723 后20日胜率23%/均值-6.1%,
  513100 胜率30%/均值-2.9%), 不硬跳过, 人工决策
- 513310 / 501225: 高溢价=强势表现, 不告警 (2026-08-05 回测: 过度过滤 CAGR 反跌 5.2%)
- 其余: 天然低溢价, 仅展示
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import json
import httpx
import polars as pl
from fastapi import APIRouter, Request

from app.services import lgdb_fetch, s10_events, s10_momentum
from app.services.table_reader import read_table, recent_available_days

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/s10", tags=["s10"])

# S10 池默认值 (硬编码; 用户可在 /s10 页面 ⚙️ 覆盖, 存 preferences.s10_config)
S10_POOL_DEFAULT = ["159915", "588000", "513100", "513310", "501225",
                    "513290", "518880", "159985", "160723", "511880"]
PREMIUM_WARN_DEFAULT = {"160723", "513100"}   # >阈值 → ⚠️ + 胜率
STRONG_POOL_DEFAULT = {"513310", "501225"}    # 高溢价=强势, 不告警
WARN_THRESHOLD_DEFAULT = 10.0


def _s10_config() -> dict:
    """读用户池配置 (preferences.s10_config), 缺省回退硬编码。"""
    try:
        from app.services import preferences
        cfg = preferences.load().get("s10_config") or {}
        return {
            "pool": cfg.get("pool") or S10_POOL_DEFAULT,
            "warn": set(cfg.get("warn") or PREMIUM_WARN_DEFAULT),
            "strong": set(cfg.get("strong") or STRONG_POOL_DEFAULT),
            "threshold": float(cfg.get("threshold") or WARN_THRESHOLD_DEFAULT),
        }
    except Exception:  # noqa: BLE001
        return {"pool": S10_POOL_DEFAULT, "warn": PREMIUM_WARN_DEFAULT,
                "strong": STRONG_POOL_DEFAULT, "threshold": WARN_THRESHOLD_DEFAULT}

# 胜率文案 (2026-08-07 两轮 swarm 回测 gate=PASS)
WIN_RATE_NOTE = {
    "160723": "溢价>10%后20日胜率23%/均值-6.1% (2026-08-07回测)",
    "513100": "溢价>10%后20日胜率30%/均值-2.9% (2026-08-07回测)",
}

_NAV_TABLE = "基金净值"
# 本地净值表 (首选数据源, 由采集脚本双写维护; LGDB 仅作回退)
_NAV_LOCAL_PATH = Path(__file__).resolve().parents[3] / "data" / "fund_nav" / "part.parquet"
_NAV_CACHE: dict[str, dict] = {}   # {code: {date, nav, acc_nav, src}}
_NAV_CACHE_TS = 0.0
_NAV_TTL = 600.0  # 净值日内不变, 10 分钟缓存足够

# ── gtimg 实时行情 (ETF/LOF 盘中价) ─────────────────────────────
# 背景 (2026-10-23 实测): fuyao snapshot_all 只返股票 (5578 条全是
# 300/002/600/688/920 段), TickFlow 为 Free 档不支持实时行情 —
# 两者都拿不到 ETF/LOF 盘中价。gtimg (qt.gtimg.cn) 可批量按代码返回
# ETF/LOF 实时快照, 且自带交易所口径昨收, 正好补齐 S10 的现价与涨跌幅。
_GTIMG_URL = "https://qt.gtimg.cn/q="
_GTIMG_TTL = 3.0   # 盘中 3s 缓存: 页面轮询 30s, 多标签页共享一次请求
_GTIMG_CACHE: dict[str, tuple[float, dict]] = {}   # {gtcode: (ts, {...})}


def _gtimg_fetch(gtcodes: list[str]) -> dict[str, dict]:
    """批量拉 gtimg 实时快照 → {gtcode: {name,last,prev_close,change_pct,quote_ts,volume}}。

    gtimg 响应用 GBK 编码 (中文名), 字段以 ~ 分隔; 关键下标:
      [1]=名称 [3]=现价 [4]=昨收 [6]=成交量(手) [30]=时间戳(YYYYMMDDHHMMSS)
      [31]=涨跌额 [32]=涨跌幅%。
    失败返回 {} — 调用方据此保留其他数据源的现价, 不静默污染。
    """
    now = time.time()
    out: dict[str, dict] = {}
    need: list[str] = []
    for g in gtcodes:
        hit = _GTIMG_CACHE.get(g)
        if hit and now - hit[0] < _GTIMG_TTL:
            out[g] = hit[1]
        else:
            need.append(g)
    if not need:
        return out
    try:
        r = httpx.get(f"{_GTIMG_URL}{','.join(need)}", timeout=6.0,
                      headers={"User-Agent": "Mozilla/5.0 (tsp-addon)"})
        r.raise_for_status()
        text = r.content.decode("gbk", errors="replace")
    except Exception as e:  # noqa: BLE001
        logger.warning("gtimg 实时行情拉取失败: %s", e)
        return out
    for line in text.splitlines():
        if '="' not in line:
            continue
        try:
            head, body = line.split('="', 1)
            g = head.split("v_")[-1].strip()
            f = body.rstrip('";').split("~")
            if len(f) < 33:
                continue
            last = float(f[3]) if f[3] else None
            prev = float(f[4]) if f[4] else None
            # 停牌/未开盘时 gtimg 现价可能为 0 或等于昨收且成交量为 0 —
            # 仍返回真实值, 由调用方决定是否采信 (不在此处猜)
            rec = {
                "name": f[1] or None,
                "last": last,
                "prev_close": prev,
                "change_pct": float(f[32]) if f[32] else None,
                "quote_ts": f[30] or None,
                "volume": float(f[6]) if f[6] else 0.0,
            }
            _GTIMG_CACHE[g] = (now, rec)
            out[g] = rec
        except Exception:  # noqa: BLE001
            continue
    return out


def _gtimg_code_for(code: str) -> str | None:
    """6 位基金代码 → gtimg 代码。S10 全是场内 ETF/LOF。

    交易所推断沿用本文件既有规则 (前导 5/6→沪, 0/1/2/3→深), 与页面其余口径一致。
    """
    from app.services.gtimg_minute import tsp_symbol_to_gtimg

    return tsp_symbol_to_gtimg(code)


def _lgdb_keys(client: httpx.Client, table: str, *, attempts: int = 3) -> list | None:
    """LGDB keys 查询（统一重试口径见 `services/lgdb_fetch.py`）。

    LGDB 直连 (桥接服务) 会**间歇性返回空 body** (同一请求连发几次, 结果
    在 68KB 正常 JSON 与 0 字节之间随机跳)。单次失败曾导致 S10 溢价页部分标的
    拿不到昨收 → 「今日涨跌」列整列 null (10 只里 4 只), 且每轮轮询缺的还不是
    同一批, 表现为涨跌幅忽有忽无。
    """
    return lgdb_fetch.keys(client, table, attempts=attempts)


def _load_navs_local() -> dict[str, dict]:
    """本地净值表 data/fund_nav/part.parquet → {code: {date, nav, acc_nav, src}}。

    只取每只代码的最新一条。文件不存在/为空返回 {} (调用方据此回退 LGDB)。
    """
    import polars as pl

    p = _NAV_LOCAL_PATH
    if not p.exists():
        return {}
    try:
        df = pl.read_parquet(p)
        if df.is_empty() or "code" not in df.columns:
            return {}
        df = (df.filter(pl.col("nav").is_not_null())
                .sort(["code", "date"])
                .unique(subset=["code"], keep="last"))
        out: dict[str, dict] = {}
        for r in df.to_dicts():
            out[str(r["code"])] = {
                "date": str(r["date"]),
                "nav": float(r["nav"]),
                "acc_nav": r.get("acc_nav"),
                "src": r.get("source"),
            }
        return out
    except Exception as e:  # noqa: BLE001
        logger.warning("读取本地净值表失败 (%s): %s", p, e)
        return {}


def _load_navs_lgdb() -> dict[str, dict]:
    """LGDB 基金净值表 → {code: {date, nav, acc_nav, src}} (回退路径)。"""
    out: dict[str, dict] = {}
    try:
        with httpx.Client() as c:
            keys = _lgdb_keys(c, _NAV_TABLE)
            if not isinstance(keys, list):
                return out
            # keys: ["基金净值:159915:2026-10-15", ...] — 每只取最新
            latest: dict[str, str] = {}
            for k in keys:
                parts = k.split(":")
                if len(parts) < 3:
                    continue
                sym, day = parts[1], parts[2]
                if sym not in latest or day > latest[sym]:
                    latest[sym] = day
            for sym, day in latest.items():
                # 净值是全池依赖 (缺一只整行溢价就空), 必须扛住桥的间歇返空
                v = _lgdb_get(c, f"{_NAV_TABLE}:{sym}:{day}")
                if isinstance(v, dict) and v.get("nav") is not None:
                    out[sym] = {"date": day, "nav": float(v["nav"]), "acc_nav": v.get("acc_nav"), "src": v.get("source")}
    except Exception as e:  # noqa: BLE001
        logger.warning("load NAVs from LGDB failed: %s", e)
    return out


def _load_navs_axdata() -> dict[str, dict]:
    """AxData `fund_nav` → {code: {date, nav, acc_nav, src}} (默认路径)。

    只取每只代码最新一条。AxData 不可达/表为空时返回 {} (调用方回退 local/lgdb),
    但**不吞异常细节** —— 失败原因必须落日志, 否则页面悄悄退回旧表无人察觉。

    必须按池代码过滤: `fund_nav` 是历史全表, 每次同步都在增长。不带过滤的
    全表查询一旦超过 `/v1/query` 单页上限 (10 万行) 且无日期窗口可分页,
    客户端会直接报错 —— 表现为「AxData 不可用」而实际只是查询方式不对。
    """
    from app.services import axdata_fund_nav

    try:
        return axdata_fund_nav.load_latest(sorted(set(S10_POOL_DEFAULT) | set(_s10_config()["pool"])))
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 AxData fund_nav 失败 (回退旧净值路径): %s", e)
        return {}


def _load_navs() -> dict[str, dict]:
    """净值表 → {code: {date, nav, acc_nav, src}}。

    取数路径由偏好 `fund_nav_source` 决定 (2026-11-10):
      axdata — AxData `fund_nav` 表 (默认, 替代 LGDB 直连);
      local  — data/fund_nav/part.parquet (旧本地表, 采集脚本 09:13 双写);
      lgdb   — 直连 LGDB「基金净值」表 (旧回退路径)。
    `axdata` 失败时**回退 local**, 再回退 lgdb: 净值缺一只整行溢价就空, 宁可用旧表
    也不能让页面整列 null。进程内缓存 _NAV_TTL (净值日内不变)。
    """
    global _NAV_CACHE, _NAV_CACHE_TS
    now = time.time()
    if _NAV_CACHE and now - _NAV_CACHE_TS < _NAV_TTL:
        return _NAV_CACHE

    try:
        from app.services import preferences
        source = preferences.get_fund_nav_source()
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 fund_nav_source 失败, 回退 axdata: %s", e)
        source = "axdata"

    out: dict[str, dict] = {}
    src = source
    if source == "axdata":
        out = _load_navs_axdata()
        if not out:
            logger.warning("AxData fund_nav 为空, 回退本地净值表")
            out = _load_navs_local()
            src = "local"
    elif source == "local":
        out = _load_navs_local()
    if source == "lgdb":
        out = _load_navs_lgdb()
    elif not out:
        out = _load_navs_lgdb()
        src = "lgdb"
        if out:
            logger.warning("本地净值表缺失/为空, 已回退 LGDB (共 %d 只)", len(out))
    if out:
        _NAV_CACHE = out
        _NAV_CACHE_TS = now
        logger.debug("净值表加载完成 (source=%s, %d 只)", src, len(out))
    return _NAV_CACHE


def _lgdb_get(client: httpx.Client, table: str, *, attempts: int = 3) -> dict | None:
    """LGDB get 单键（空 body 按 2s/5s/10s 退避，见 `lgdb_fetch`）。"""
    return lgdb_fetch.get(client, table, attempts=attempts)


def _lgdb_latest_row(client: httpx.Client, code: str) -> dict | None:
    """LGDB「日k:{code}」字典序最后一根 = 最新交易日整行。取不到返回 None。

    单独抽出共用: 名称回填只关心 name, 昨收回填关心 close/pre_close, 但两者都需要
    「最新一根」这个动作 (先 keys 再取末键), 避免各自重复实现踩同一坑。
    """
    ks = _lgdb_keys(client, f"日k:{code}")
    if not isinstance(ks, list) or not ks:
        return None
    v = _lgdb_get(client, sorted(ks)[-1])
    return v if isinstance(v, dict) else None


def _lgdb_latest_daily(client: httpx.Client, code: str) -> dict | None:
    """LGDB 日k 最新一根 → {date, close, prev_close}。取不到返回 None。

    用途: ①LOF 兜底现价时一并带上昨收; ②ETF enriched 缺 prev_close 时补昨收。
    LGDB 同一根日K自带的 pre_close 即交易所口径, 优先于本地推导。
    """
    v = _lgdb_latest_row(client, code)
    if not isinstance(v, dict) or v.get("close") is None:
        return None
    day = str(v.get("date") or "")
    if len(day) == 8:  # LGDB 日期是 20261019 形态
        day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    return {
        "date": day,
        "close": float(v["close"]),
        "prev_close": float(v["pre_close"]) if v.get("pre_close") is not None else None,
    }


def _pick_nav(info: dict | None, today: date) -> tuple[dict | None, str | None]:
    """校验单只 ETF 的最新净值 (_load_navs 已按 symbol 取最新)。
    返回 (nav_info, stale_reason)。"""
    if not info:
        return None, "净值缺失"
    day = info.get("date")
    try:
        age = (today - date.fromisoformat(day)).days if day else 99
    except ValueError:
        age = 99
    if age > 5:
        return info, f"净值日期 {day} 已过期"
    return info, None


@router.get("/premium")
def s10_premium(request: Request):
    """S10 全池溢价快照 (页面与 dashboard 卡共用)。"""
    qs = getattr(request.app.state, "quote_service", None)
    if qs is None:
        return {"items": [], "warn_count": 0, "error": "quote_service not ready"}

    all_navs = _load_navs()

    # 现价: S10 全是 ETF → 走 ETF enriched 通道 (get_quotes_compat 只含股票)
    quote_by_symbol: dict = {}
    try:
        quotes = qs.get_quotes_compat()
        if not quotes.is_empty():
            for r in quotes.to_dicts():
                quote_by_symbol[r["symbol"]] = r
    except Exception as e:  # noqa: BLE001
        logger.warning("get_quotes_compat failed: %s", e)
    try:
        etf_df, _ = qs._repo.get_enriched_latest_asset("etf") if getattr(qs, "_repo", None) else (pl.DataFrame(), None)
        # 最新日可能只含部分标的 (盘前/管道未跑), 合并近 3 日取每 symbol 最新一根
        if etf_df is None or etf_df.is_empty() or etf_df.height < 3000:
            data_dir = getattr(getattr(getattr(qs, "_repo", None), "store", None), "data_dir", None)
            if data_dir:
                days = recent_available_days("kline_etf_enriched", 3, data_dir=data_dir)
                if days:
                    parts = [
                        read_table(
                            "kline_etf_enriched", d, d, phase="canonical", data_dir=data_dir
                        )
                        for d in days
                    ]
                    etf_df = pl.concat(parts).sort("date").unique(subset=["symbol"], keep="last")
                    # 注意: 不与 stock enriched (64列) concat — 列宽不同; ETF 单独覆盖同 symbol 键
        if etf_df is not None and not etf_df.is_empty():
            for r in etf_df.to_dicts():
                sym = r.get("symbol")
                if sym and "close" in r:
                    prev = quote_by_symbol.get(sym)
                    # 实时价优先 (盘中), 否则用 ETF enriched close
                    if not prev or prev.get("last_price") is None:
                        r2 = dict(r)
                        r2["last_price"] = r.get("close")
                        quote_by_symbol[sym] = r2
                    # 今日涨跌: 实时通道未给昨收时, 用 ETF enriched 的 prev_close/change_pct 补
                    elif sym in quote_by_symbol:
                        cur = quote_by_symbol[sym]
                        if cur.get("prev_close") is None and r.get("prev_close") is not None:
                            cur["prev_close"] = r.get("prev_close")
                        if cur.get("change_pct") is None and r.get("change_pct") is not None:
                            cur["change_pct"] = r.get("change_pct")
    except Exception as e:  # noqa: BLE001
        logger.warning("etf enriched quotes failed: %s", e)

    cfg = _s10_config()

    # ── gtimg 实时快照: S10 唯一的 ETF/LOF 盘中价来源 ──────────────
    # 必须放在 LOF 兜底与 LGDB 回填之前: gtimg 给的是盘中真价 + 交易所口径昨收,
    # 优先级高于「昨日 enriched 收盘价」。拿不到的标的保持原状, 由后续 LGDB 兜底。
    _gtimg_map: dict[str, dict] = {}
    try:
        _pool_codes = sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"]))
        _code_to_gt = {c: _gtimg_code_for(c) for c in _pool_codes}
        _gt_codes = [g for g in _code_to_gt.values() if g]
        if _gt_codes:
            _gtimg_map = _gtimg_fetch(_gt_codes)
    except Exception as e:  # noqa: BLE001
        logger.warning("gtimg 快照整合失败 (保留其他源现价): %s", e)

    for _code in sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])):
        _gt = _gtimg_code_for(_code) or None
        _rec = _gtimg_map.get(_gt) if _gt else None
        if not _rec or _rec.get("last") is None:
            continue
        _ex = "sh" if _code[0] in "569" else ("bj" if _code.startswith(("920", "43", "83", "87")) else "sz")
        _sym = f"{_code}.{_ex.upper()}"
        _q = quote_by_symbol.setdefault(_sym, {"symbol": _sym})
        if isinstance(_q, dict):
            # gtimg 覆盖现价/昨收/涨跌幅 — 这是盘中真实口径, 优先级最高
            _q["last_price"] = _rec["last"]
            _q["close"] = _rec["last"]
            if _rec.get("prev_close"):
                _q["prev_close"] = _rec["prev_close"]
            if _rec.get("change_pct") is not None:
                # gtimg 的 pct 已是百分数 (如 -1.12), 但下游按「小数制×100」处理,
                # 故这里转成小数制, 与 fuyao 通道口径保持一致。
                _q["change_pct"] = _rec["change_pct"] / 100.0
            if _rec.get("name") and not _q.get("name"):
                _q["name"] = _rec["name"]
            # quote_date 标记为今天: 让下游 fresh 判定成立, 否则「今日涨跌」会被判过期而置空
            _ts = str(_rec.get("quote_ts") or "")
            if len(_ts) >= 8:
                _q["quote_date"] = f"{_ts[:4]}-{_ts[4:6]}-{_ts[6:8]}"

    # LOF 兜底 (160723/501225 等场外 ETF-enriched 覆盖不到的): LGDB 日k 最新 close
    # 放在 items 计算前, 保证循环内可取到。昨收同表带出, 供「今日涨跌」列使用。
    try:
        with httpx.Client() as c:
            for code in sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])):
                ex = "sh" if code[0] in "569" else ("bj" if code.startswith(("920", "43", "83", "87")) else "sz")
                symbol = f"{code}.{ex.upper()}"
                if symbol in quote_by_symbol:
                    continue
                d = _lgdb_latest_daily(c, code)
                if d:
                    quote_by_symbol.setdefault(symbol, {
                        "symbol": symbol, "last_price": d["close"], "close": d["close"],
                        "prev_close": d["prev_close"], "quote_date": d["date"],
                        "src": "lgdb_daily",
                    })
    except Exception as e:  # noqa: BLE001
        logger.warning("LOF lgdb fallback failed: %s", e)

    # ── LGDB 日k「最新一根」按代码取一次, 名称与昨收回填共用 ──────────
    # 两处都需要最新一根, 却曾各自查一遍 keys (日k 表每只 3600+ 键 ≈ 200KB),
    # 且名称回填曾用 f"日k:{code}:{今天}" 硬拼当日键 —— LGDB 是历史库, 当日键
    # 必然不存在, 返回 [] 被 _lgdb_get 判失败并重试 3 次(含退避), 单只白烧 ~0.5s。
    # 这里一次取齐, 两边都从 _latest_rows 里读。
    _latest_rows: dict[str, dict] = {}
    _need_codes: set[str] = set()
    for code in sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])):
        ex = "sh" if code[0] in "569" else ("bj" if code.startswith(("920", "43", "83", "87")) else "sz")
        q = quote_by_symbol.get(f"{code}.{ex.upper()}")
        if not isinstance(q, dict):
            continue
        # 只补真正缺的: 名称或昨收任一为空才去查 (多数标的 enriched 已齐, 不该白查)
        if not q.get("name") or (code in cfg["pool"] and q.get("prev_close") is None):
            _need_codes.add(code)
    if _need_codes:
        try:
            with httpx.Client() as c:
                for code in sorted(_need_codes):
                    row = _lgdb_latest_row(c, code)
                    if isinstance(row, dict):
                        _latest_rows[code] = row
        except Exception as e:  # noqa: BLE001
            logger.debug("LGDB latest row batch skipped: %s", e)

    # LOF 名称回填 (LGDB 日k 行自带 name)
    for code, row in _latest_rows.items():
        ex = "sh" if code[0] in "569" else ("bj" if code.startswith(("920", "43", "83", "87")) else "sz")
        q = quote_by_symbol.get(f"{code}.{ex.upper()}")
        if isinstance(q, dict) and not q.get("name") and row.get("name"):
            q["name"] = row["name"]

    # 昨收回填 (ETF enriched 窄表可能缺 prev_close; LGDB 同一根的 pre_close 即交易所口径)
    for code in cfg["pool"]:
        sym = f"{code}.SZ" if code[0] in "0123" else f"{code}.SH"
        q = quote_by_symbol.get(sym)
        row = _latest_rows.get(code)
        if isinstance(q, dict) and q.get("prev_close") is None and isinstance(row, dict):
            if row.get("pre_close") is not None:
                q["prev_close"] = float(row["pre_close"])
                day = str(row.get("date") or "")
                if len(day) == 8:
                    day = f"{day[:4]}-{day[4:6]}-{day[6:]}"
                q.setdefault("quote_date", day)

    threshold = cfg["threshold"]
    items = []
    # ── 动量口径 (15 日加权斜率 / ATR14 / 候选池排名) ──────────────
    # 与 14:50 实盘信号脚本 s10_live_signal.py 同一套公式 (原语在 services.s10_momentum)。
    # 数据源优先本地 kline_etf_daily (已完整覆盖 LOF 501225/160723), LGDB 日k 仅作兜底,
    # 避免 LGDB 数十秒级断连时整块动量面板不可用。
    # 只做只读展示, 不参与溢价告警判定; 取不到日k的标的 slope/rank 为 null (fail-closed)。
    repo = getattr(request.app.state, "repo", None)
    _mom: dict[str, dict] = {}
    try:
        _mom_prices = {}
        for _c in sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])):
            _ex = "sh" if _c[0] in "569" else ("bj" if _c.startswith(("920", "43", "83", "87")) else "sz")
            _q = quote_by_symbol.get(f"{_c}.{_ex.upper()}")
            if isinstance(_q, dict) and _q.get("last_price") is not None:
                _mom_prices[_c] = _q["last_price"]
        _mom = s10_momentum.compute(sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])), _mom_prices,
                                    repo=repo)
    except Exception as e:  # noqa: BLE001
        logger.warning("S10 动量计算失败 (slope/rank 置空): %s", e)

    # 名称解析: 统一走 repo.get_name_map (股票/ETF/指数维表, 进程内 memo)
    symbols_need = sorted({(f"{c}.SZ" if c[0] in "0123" else f"{c}.SH") for c in cfg["pool"]})
    try:
        name_by_symbol = repo.get_name_map(symbols_need) if repo is not None else {}
    except Exception as e:  # noqa: BLE001
        logger.warning("get_name_map failed: %s", e)
        name_by_symbol = {}
    for code in cfg["pool"]:
        symbol = f"{code}.SZ" if code[0] in "0123" else f"{code}.SH"
        q = quote_by_symbol.get(symbol) or quote_by_symbol.get(code)
        nav_info, stale = _pick_nav(all_navs.get(code, {}), date.today())

        if q is not None and not isinstance(q, dict):
            logger.warning("quote entry unexpected type for %s: %s", symbol, type(q).__name__)
            q = None
        last = q.get("last_price") if q else None
        # 盘外兜底: 无实时价时用当日收盘价 (enriched close, 即最后成交价), 溢价仍可算
        if last is None and q and q.get("close") is not None:
            last = q.get("close")
        nav = nav_info["nav"] if nav_info else None
        premium_pct = None
        if last is not None and nav:
            premium_pct = round((last - nav) / nav * 100, 2)

        # 今日涨跌: 现价 vs 昨收。口径 = 交易所 pct_chg (LGDB 日k 的 pre_close),
        # 因此 LOF 的现价已是当日价、昨收是前一日收, 比例对得上。
        # 优先级: 实时通道给的 prev_close > LGDB 补的 prev_close;
        # 只有「日线日期≠今天」时才算 (避免把旧收盘当今日涨跌幅)。
        prev_close = q.get("prev_close") if isinstance(q, dict) else None
        change_pct = None
        today_str = date.today().isoformat()
        quote_date = q.get("quote_date") if isinstance(q, dict) else None
        fresh = quote_date is None or quote_date == today_str
        raw_cp = q.get("change_pct") if isinstance(q, dict) else None
        if fresh and raw_cp is not None:
            # 行情通道口径是小数制 (0.0366 = 3.66%), 统一成百分数
            change_pct = round(float(raw_cp) * 100, 2)
        elif fresh and last is not None and prev_close:
            change_pct = round((last / float(prev_close) - 1) * 100, 2)
        if prev_close is not None:
            prev_close = float(prev_close)

        if premium_pct is None:
            status = "stale" if stale else "no_data"
        elif code in cfg["warn"] and premium_pct > threshold:
            status = "warn"
        elif code in cfg["strong"] and premium_pct > threshold:
            status = "strong"
        else:
            status = "ok"

        items.append({
            "symbol": symbol,
            "code": code,
            "name": name_by_symbol.get(symbol) or (q.get("name") if isinstance(q, dict) and q.get("name") else None),
            "last": last,
            "prev_close": prev_close,
            "change_pct": change_pct,
            "quote_date": q.get("quote_date") if isinstance(q, dict) else None,
            "nav": nav,
            "nav_date": nav_info["date"] if nav_info else None,
            "premium_pct": premium_pct,
            "status": status,
            "note": WIN_RATE_NOTE.get(code) if status == "warn" else (stale if status == "stale" else None),
            "strong": code in cfg["strong"],
            # 动量字段 (只读展示, 与 14:50 实盘信号同口径)
            "slope": (_mom.get(code) or {}).get("slope"),
            "rank": (_mom.get(code) or {}).get("rank"),
            "in_pool": bool((_mom.get(code) or {}).get("in_pool")),
            "atr14": (_mom.get(code) or {}).get("atr14"),
            "kline_date": (_mom.get(code) or {}).get("kline_date"),
            "slope_basis": (_mom.get(code) or {}).get("basis"),
        })


    # 二期A: 跨阈值事件检测 (盘中 30s 轮询天然成为检测点; 事件仅在状态翻转时落盘)
    try:
        _detect_premium_events(items)
    except Exception as e:  # noqa: BLE001
        logger.warning("premium event detect failed: %s", e)

    warn_count = sum(1 for i in items if i["status"] == "warn")
    premiums = [i["premium_pct"] for i in items if i["premium_pct"] is not None]
    return {
        "items": sorted(items, key=lambda x: (x["premium_pct"] is None, -(x["premium_pct"] or 0))),
        "warn_count": warn_count,
        "pool_avg_premium": round(sum(premiums) / len(premiums), 2) if premiums else None,
        "nav_date": next((i["nav_date"] for i in items if i["nav_date"]), None),
        # 动量侧摘要: 候选池 (slope≥门槛) 按斜率降序, 第 1 名即脚本的「建议买入」标的
        "momentum_pool": [
            {"code": i["code"], "name": i["name"], "slope": i["slope"], "rank": i["rank"]}
            for i in sorted((x for x in items if x["in_pool"]),
                            key=lambda x: x["rank"] or 999)
        ],
        "strategy_params": s10_momentum.strategy_params(),
        "server_time": datetime.now().isoformat(timespec="seconds"),
    }

# ── 溢价触发历史 (二期A) ─────────────────────────────────────
# data/s10_premium_events.jsonl: 每行一个跨阈值事件 (越过 10% 进入/退出 warn 状态时记录)
# 结构: {ts, symbol, code, event: "enter_warn"|"exit_warn", premium_pct, last, nav}
# 路径由 services.s10_events 单点给出 (服务层不得反向 import api 层, 见 layering 测试)。
_EVENTS_FILE = s10_events.events_path()
# 进程内状态: {symbol: bool} — 当前是否处于 warn 态 (重启后从文件重建, 仅回放当日事件)
_WARN_STATE: dict[str, bool] = {}
_STATE_LOADED = False
# 状态所属交易日 (YYYY-MM-DD); 跨日即作废重建, 避免昨日 warn 态抑制今日提醒
_STATE_DAY: str | None = None


def _events_path() -> Path:
    return s10_events.events_path()


def _load_warn_state() -> None:
    """进程启动后首次调用: 从事件文件重建当前 warn 态 (每 symbol 最后一条事件方向)。

    只回放「今日」的事件 (读原语在 services.s10_events): 昨日及更早的 enter_warn
    不能抑制今日又一次越阈提醒, 否则进程重启/跨日后, 仍在阈值上的标的永远不会
    再触发推送 (2026-10-19 修复)。
    """
    global _WARN_STATE, _STATE_LOADED
    if _STATE_LOADED:
        return
    _STATE_LOADED = True
    try:
        _WARN_STATE.update(s10_events.load_warn_state(today_only=True))
    except Exception as e:  # noqa: BLE001
        logger.warning("load warn state failed: %s", e)


def _detect_premium_events(items: list[dict]) -> list[dict]:
    """跨阈值检测: 进入/退出 warn 态时落事件行。返回新写入的事件。"""
    global _WARN_STATE, _STATE_DAY, _STATE_LOADED
    today = date.today().isoformat()
    # 常驻进程跨日 (或首次调用): 昨日的 warn 态必须清零并只回放今日事件,
    # 否则新交易日不会重新提醒今日越阈。
    if _STATE_DAY != today:
        _WARN_STATE = {}
        _STATE_LOADED = False
        _STATE_DAY = today
    _load_warn_state()
    new_events: list[dict] = []
    now = datetime.now().isoformat(timespec="seconds")
    for it in items:
        sym = it["symbol"]
        is_warn = it.get("status") == "warn"
        was = _WARN_STATE.get(sym, False)
        if is_warn and not was:
            ev = {"ts": now, "symbol": sym, "code": it["code"], "event": "enter_warn",
                  "premium_pct": it.get("premium_pct"), "last": it.get("last"), "nav": it.get("nav")}
            new_events.append(ev)
            _WARN_STATE[sym] = True
        elif not is_warn and was:
            ev = {"ts": now, "symbol": sym, "code": it["code"], "event": "exit_warn",
                  "premium_pct": it.get("premium_pct"), "last": it.get("last"), "nav": it.get("nav")}
            new_events.append(ev)
            _WARN_STATE[sym] = False
    if new_events:
        try:
            _EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with _EVENTS_FILE.open("a", encoding="utf-8") as f:
                for ev in new_events:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            logger.info("溢价事件: %s", [(e['code'], e['event']) for e in new_events])
        except Exception as e:  # noqa: BLE001
            logger.warning("写溢价事件失败: %s", e)
    return new_events


@router.get("/history")
def s10_history(limit: int = 200):
    """溢价触发历史 (最近的跨阈值事件, 倒序)。"""
    try:
        if not _EVENTS_FILE.exists():
            return {"events": [], "total": 0}
        lines = _EVENTS_FILE.read_text(encoding="utf-8").splitlines()
        events = []
        for line in reversed(lines):
            try:
                events.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
            if len(events) >= limit:
                break
        return {"events": events, "total": len(lines)}
    except Exception as e:  # noqa: BLE001
        return {"events": [], "total": 0, "error": str(e)}


@router.get("/nav-history")
def s10_nav_history(
    code: str,
    start_date: str | None = None,
    end_date: str | None = None,
):
    """单只基金的历史净值序列（AxData `fund_nav`，按日期升序）。

    与溢价快照同源：净值永远来自 `fund_nav`，不受 `fund_nav_source` 之外的
    路径影响；非 axdata 偏好下仍可查历史（历史回补只在 AxData 侧做过）。
    日期接受 `YYYYMMDD` / `YYYY-MM-DD`，不传即全历史。
    """
    from app.services import axdata_fund_nav

    bare = str(code).split(".")[0].strip()
    if not bare:
        return {"code": code, "rows": [], "count": 0, "error": "code is required"}
    try:
        rows = axdata_fund_nav.load_series(bare, start_date=start_date, end_date=end_date)
    except ValueError as e:
        return {"code": bare, "rows": [], "count": 0, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        logger.warning("读取 AxData fund_nav 历史序列失败 (%s): %s", bare, e)
        return {"code": bare, "rows": [], "count": 0, "error": str(e)}
    return {"code": bare, "rows": rows, "count": len(rows), "source": "axdata"}

# ── 池配置 (二期C) ───────────────────────────────────────────
@router.get("/config")
def s10_config_get():
    """当前池配置 (页面 ⚙️ Dialog 回显)。"""
    cfg = _s10_config()
    return {
        "pool": sorted(cfg["pool"]),
        "warn": sorted(cfg["warn"]),
        "strong": sorted(cfg["strong"]),
        "threshold": cfg["threshold"],
        "defaults": {"pool": sorted(S10_POOL_DEFAULT), "warn": sorted(PREMIUM_WARN_DEFAULT),
                      "strong": sorted(STRONG_POOL_DEFAULT), "threshold": WARN_THRESHOLD_DEFAULT},
        "available_etfs": sorted({k.split(":")[1] for k in (all_navs_keys() or [])}),
    }


def all_navs_keys() -> list | None:
    try:
        with httpx.Client() as c:
            return _lgdb_keys(c, _NAV_TABLE)
    except Exception:  # noqa: BLE001
        return None


@router.post("/config")
def s10_config_post(req: dict):
    """保存池配置 → preferences.s10_config。body: {pool[], warn[], strong[], threshold}"""
    from app.services import preferences
    pool = [str(c).strip() for c in req.get("pool", []) if str(c).strip()]
    if not pool:
        return {"ok": False, "error": "pool 不能为空"}
    cfg = {
        "pool": pool,
        "warn": [str(c).strip() for c in req.get("warn", [])],
        "strong": [str(c).strip() for c in req.get("strong", [])],
        "threshold": float(req.get("threshold") or 10.0),
    }
    try:
        prefs = preferences.load()
        prefs["s10_config"] = cfg
        preferences.save(prefs)
        return {"ok": True, "config": cfg}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}
