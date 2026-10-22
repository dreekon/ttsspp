"""S10 ETF 溢价监控 API — 现价(fuyao实时快照) vs T-1净值(LGDB 基金净值表)。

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

from app.services import s10_events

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

LGDB_URL = "http://10.10.10.15:7899"
_NAV_TABLE = "基金净值"
_NAV_CACHE: dict[str, dict] = {}   # {symbol(6位): {date, nav, acc_nav}}
_NAV_CACHE_TS = 0.0
_NAV_TTL = 600.0  # 净值日内不变, 10 分钟缓存足够


def _lgdb_keys(client: httpx.Client, table: str) -> list | None:
    try:
        r = client.get(LGDB_URL, params={"cmd": "keys", "t": table, "json": "1"}, timeout=10.0)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("LGDB keys %s failed: %s", table, e)
        return None


def _load_navs() -> dict[str, dict]:
    """LGDB 基金净值表 → {symbol(6位): {date, nav, acc_nav}}。进程内缓存 10min。"""
    global _NAV_CACHE, _NAV_CACHE_TS
    now = time.time()
    if _NAV_CACHE and now - _NAV_CACHE_TS < _NAV_TTL:
        return _NAV_CACHE
    out: dict[str, dict] = {}
    try:
        with httpx.Client() as c:
            keys = _lgdb_keys(c, _NAV_TABLE)
            if not isinstance(keys, list):
                return _NAV_CACHE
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
                r = c.get(LGDB_URL, params={"cmd": "get", "t": f"{_NAV_TABLE}:{sym}:{day}", "json": "1"}, timeout=10.0)
                v = r.json()
                if isinstance(v, dict) and v.get("nav") is not None:
                    out[sym] = {"date": day, "nav": float(v["nav"]), "acc_nav": v.get("acc_nav"), "src": v.get("source")}
    except Exception as e:  # noqa: BLE001
        logger.warning("load NAVs failed: %s", e)
    if out:
        _NAV_CACHE = out
        _NAV_CACHE_TS = now
    return _NAV_CACHE


def _lgdb_latest_daily(client: httpx.Client, code: str) -> dict | None:
    """LGDB 日k 最新一根 → {date, close, prev_close}。取不到返回 None。

    用途: ①LOF 兜底现价时一并带上昨收; ②ETF enriched 缺 prev_close 时补昨收。
    LGDB 同一根日K自带的 pre_close 即交易所口径, 优先于本地推导。
    """
    try:
        ks = _lgdb_keys(client, f"日k:{code}")
        if not isinstance(ks, list) or not ks:
            return None
        r = client.get(LGDB_URL, params={"cmd": "get", "t": sorted(ks)[-1], "json": "1"}, timeout=10.0)
        v = r.json()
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
    except Exception as e:  # noqa: BLE001
        logger.warning("LGDB 日k %s failed: %s", code, e)
        return None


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
                import glob as _glob
                files = sorted(_glob.glob(str(Path(data_dir) / "kline_etf_enriched" / "date=*" / "part.parquet")))[-3:]
                if files:
                    parts = [pl.read_parquet(f) for f in files]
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

    # LOF 名称: LGDB 行里有, 单独补 (下面 LOF 走一遍只取名称, 避免重复拉整根)
    try:
        with httpx.Client() as c:
            for code in sorted(set(S10_POOL_DEFAULT) | set(cfg["pool"])):
                ex = "sh" if code[0] in "569" else ("bj" if code.startswith(("920", "43", "83", "87")) else "sz")
                symbol = f"{code}.{ex.upper()}"
                q = quote_by_symbol.get(symbol)
                if isinstance(q, dict) and not q.get("name"):
                    r = c.get(LGDB_URL, params={"cmd": "get", "t": f"日k:{code}:{date.today().strftime('%Y%m%d')}", "json": "1"}, timeout=5.0)
                    v = r.json()
                    if isinstance(v, dict) and v.get("name"):
                        q["name"] = v["name"]
    except Exception as e:  # noqa: BLE001
        logger.debug("LOF name fill skipped: %s", e)

    # 昨收缺失的标的 (如 ETF enriched 窄表无 prev_close): 向 LGDB 日k 补
    try:
        missing = []
        for code in cfg["pool"]:
            sym = f"{code}.SZ" if code[0] in "0123" else f"{code}.SH"
            q = quote_by_symbol.get(sym)
            if isinstance(q, dict) and q.get("prev_close") is None:
                missing.append((code, sym))
        if missing:
            with httpx.Client() as c:
                for code, sym in missing:
                    d = _lgdb_latest_daily(c, code)
                    if d and d["prev_close"] is not None:
                        q = quote_by_symbol.get(sym)
                        q["prev_close"] = d["prev_close"]
                        q.setdefault("quote_date", d["date"])
    except Exception as e:  # noqa: BLE001
        logger.warning("prev_close lgdb fill failed: %s", e)

    threshold = cfg["threshold"]
    items = []
    # 名称解析: 统一走 repo.get_name_map (股票/ETF/指数维表, 进程内 memo)
    repo = getattr(request.app.state, "repo", None)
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
