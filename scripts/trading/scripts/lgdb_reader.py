#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 消费脚本统一读库层。

把原 DuckDB/StockDB 的 SELECT 聚合改为 LGDB KV 本地等价实现：
- 读集合用 vals_prefix；精确值用 get；count 用 len_table。
- 日k/基金净值/每日大盘等两层 key 使用前缀通配读取后本地过滤。
- 资金流水按原 v_user_holdings 口径恢复当前持仓：每 code 先取最新一笔流水，再按 position_balance>0 过滤。

本模块不创建本地数据库，不写敏感凭据。
"""
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from lgdb_client import LgdbClient


TABLE_KLINE = "日k"
TABLE_ADJUST = "复权"
TABLE_MARKET = "每日大盘"
TABLE_SECTOR = "每日板块"
TABLE_CONCEPT = "每日概念"
TABLE_SENTIMENT = "每日情绪"
TABLE_MARGIN = "每日两融"
TABLE_LHB = "每日龙虎榜"
TABLE_NAV = "基金净值"
TABLE_LEDGER = "资金流水"
TABLE_KLINE_MINUTE = "分钟k"
TABLE_ETF_INDEX_MAP = "ETF指数映射"
TABLE_M3_TRACKING = "M3跟踪"


_CLIENT: Optional[LgdbClient] = None
_KLINE_CACHE: Dict[str, List[Dict[str, Any]]] = {}
_ADJUST_CACHE: Dict[str, List[Dict[str, Any]]] = {}
_NAV_CACHE: Dict[str, List[Dict[str, Any]]] = {}
_LEDGER_CACHE: Optional[List[Dict[str, Any]]] = None
_MARKET_CACHE: Optional[List[Dict[str, Any]]] = None
_SENTIMENT_CACHE: Optional[List[Dict[str, Any]]] = None
_MARGIN_CACHE: Optional[List[Dict[str, Any]]] = None
_ETF_INDEX_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_DATE_CACHE: Dict[Tuple[str, str, int], List[str]] = {}


def get_client() -> LgdbClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = LgdbClient()
    return _CLIENT


def vals(table: str, *keys: str) -> List[Any]:
    return get_client().vals_prefix(table, *keys)


def keys(table: str, prefix: str = "*") -> List[str]:
    return get_client().keys(table, prefix)


def len_table(table: str) -> int:
    return get_client().len_table(table)


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _norm_date(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if len(text) == 8 and text.isdigit():
        return text
    return text.replace("-", "")


def _filter_dates(
    rows: Sequence[Dict[str, Any]],
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> List[Dict[str, Any]]:
    s = None
    e = None
    if start:
        s = _norm_date(start)
    if end:
        e = _norm_date(end)
    out = []
    for row in rows:
        d = _norm_date(row.get("date"))
        if s is not None and d < s:
            continue
        if e is not None and d > e:
            continue
        out.append(row)
    return out


def _kline_rows(code: str) -> List[Dict[str, Any]]:
    if code not in _KLINE_CACHE:
        data = vals(TABLE_KLINE, code)
        if not isinstance(data, list):
            _KLINE_CACHE[code] = []
        else:
            _KLINE_CACHE[code] = [r for r in data if isinstance(r, dict)]
    return _KLINE_CACHE[code]


def _adjust_rows(code: str) -> List[Dict[str, Any]]:
    if code not in _ADJUST_CACHE:
        rows = []
        for key in keys(TABLE_ADJUST, f"{code}:*"):
            date_key = str(key).rsplit(":", 1)[-1]
            row = get_client().get(TABLE_ADJUST, code, date_key)
            if isinstance(row, dict):
                row = dict(row)
                row["code"] = code
                row["date"] = date_key
                rows.append(row)
        rows.sort(key=lambda r: _norm_date(r.get("date")))
        _ADJUST_CACHE[code] = rows
    return _ADJUST_CACHE[code]


def fetch_klines(
    code: str,
    limit: int = 60,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """读取最近 N 条日K（LGDB 日k，字段与 daily_kline 同构）。"""
    rows = _filter_dates(_kline_rows(code), start, end)
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    rows = rows[-limit:]
    if len(rows) < 2:
        return None
    latest = rows[-1]
    return {
        "dates": [_norm_date(r.get("date")) for r in rows],
        "closes": [_num(r.get("close")) for r in rows],
        "highs": [_num(r.get("high")) for r in rows],
        "lows": [_num(r.get("low")) for r in rows],
        "pctChgs": [_num(r.get("pct_chg")) for r in rows],
        "volumes": [_num(r.get("volume")) for r in rows],
        "latest_close": _num(latest.get("close")),
        "latest_high": _num(latest.get("high")),
        "latest_date": _norm_date(latest.get("date")),
        "name": str(latest.get("name") or code),
    }


def fetch_kline_rows(
    code: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """返回排序后的完整日K dict 列表，market_scan/复盘可直接本地构造 DataFrame。"""
    rows = _filter_dates(_kline_rows(code), start, end)
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    return rows


def fetch_kline_name(code: str) -> str:
    rows = _kline_rows(code)
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    if not rows:
        return code
    for row in reversed(rows):
        name = row.get("name")
        if name:
            return str(name)
    return code


def fetch_adjust_factors(code: str) -> List[Dict[str, Any]]:
    """读取 LGDB 复权因子，按日期升序返回 code/date/div/give/trans/mult/cum。"""
    return _adjust_rows(code)


def _nav_rows(code: str) -> List[Dict[str, Any]]:
    if code not in _NAV_CACHE:
        data = vals(TABLE_NAV, code)
        _NAV_CACHE[code] = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return _NAV_CACHE[code]


def fetch_latest_nav(code: str) -> Optional[Tuple[str, float]]:
    """读取基金净值最新一条，返回 (date, nav)。"""
    rows = [r for r in _nav_rows(code) if r.get("nav") is not None]
    if not rows:
        return None
    rows.sort(key=lambda r: str(r.get("date") or ""))
    latest = rows[-1]
    raw_nav = latest.get("nav")
    if raw_nav is None:
        return None
    nav = _num(raw_nav)
    return str(latest.get("date")), nav


def _market_rows() -> List[Dict[str, Any]]:
    global _MARKET_CACHE
    if _MARKET_CACHE is None:
        data = vals(TABLE_MARKET)
        _MARKET_CACHE = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return _MARKET_CACHE


def fetch_market_amounts(days: int = 6) -> Optional[Tuple[List[str], List[float]]]:
    """等价 SQL：daily_market 按 date SUM(amount)/1e8，取最近 N 天。"""
    totals: Dict[str, float] = defaultdict(float)
    for row in _market_rows():
        idx = str(row.get("index_code") or "")
        amount = _num(row.get("amount"))
        if idx in ("sh000001", "sz399001") and amount > 0:
            totals[str(row.get("date") or "")] += amount / 1e8
    if not totals:
        return None
    dates = sorted(totals)[-days:]
    return dates, [totals[d] for d in dates]


def fetch_market_latest_index_rows() -> List[Dict[str, Any]]:
    rows = _market_rows()
    if not rows:
        return []
    latest = max(str(r.get("date") or "") for r in rows)
    return [r for r in rows if str(r.get("date") or "") == latest]


def fetch_sentiment_rows() -> List[Dict[str, Any]]:
    global _SENTIMENT_CACHE
    if _SENTIMENT_CACHE is None:
        data = vals(TABLE_SENTIMENT)
        _SENTIMENT_CACHE = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return _SENTIMENT_CACHE


def fetch_sentiment_latest() -> Optional[Dict[str, Any]]:
    rows = fetch_sentiment_rows()
    if not rows:
        return None
    rows = sorted(rows, key=lambda r: str(r.get("date") or ""))
    return rows[-1]


def fetch_margin_rows() -> List[Dict[str, Any]]:
    global _MARGIN_CACHE
    if _MARGIN_CACHE is None:
        data = vals(TABLE_MARGIN)
        _MARGIN_CACHE = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return _MARGIN_CACHE


def fetch_margin_latest() -> Optional[Dict[str, Any]]:
    rows = fetch_margin_rows()
    if not rows:
        return None
    return sorted(rows, key=lambda r: str(r.get("date") or ""))[-1]


def fetch_etf_index_map(
    available_only: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """读取 LGDB ETF指数映射表，返回 {etf_code: row}。"""
    global _ETF_INDEX_CACHE
    if _ETF_INDEX_CACHE is None:
        data = vals(TABLE_ETF_INDEX_MAP)
        items = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        _ETF_INDEX_CACHE = {
            str(item.get("etf_code") or ""): dict(item)
            for item in items
            if item.get("etf_code") is not None
        }
    if not available_only:
        return dict(_ETF_INDEX_CACHE)
    return {
        code: dict(row)
        for code, row in _ETF_INDEX_CACHE.items()
        if _num(row.get("data_available")) > 0
    }


def fetch_m3_tracking(on_date: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """按日期读取 M3跟踪，未指定时返回最近一条。"""
    data = vals(TABLE_M3_TRACKING)
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    if on_date is not None:
        target = _norm_date(on_date)
        rows = [r for r in rows if _norm_date(r.get("date")) == target]
    if not rows:
        return None
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    return dict(rows[-1])


def fetch_latest_m3_tracking(before_date: str) -> Optional[Dict[str, Any]]:
    """读取指定日期之前最近一条 M3跟踪状态。"""
    data = vals(TABLE_M3_TRACKING)
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    before = _norm_date(before_date)
    rows = [r for r in rows if before and _norm_date(r.get("date")) < before]
    if not rows:
        return None
    rows.sort(key=lambda r: _norm_date(r.get("date")))
    return dict(rows[-1])


def fetch_latest_cash_balance() -> float:
    """读取资金流水最新一笔现金余额，seq 越小越新。"""
    rows = _ledger_rows()
    if not rows:
        return 0.0
    latest = min(rows, key=lambda r: int(r.get("seq") or r.get("rowid") or 0))
    return _num(latest.get("cash_balance"))


def fetch_holdings_asof(vdate: str) -> Dict[str, Dict[str, Any]]:
    """按 v_user_holdings 语义读取截至某日期的最新持仓快照。"""
    asof = _norm_date(vdate)
    best: Dict[str, Dict[str, Any]] = {}
    for row in _ledger_rows():
        d = _norm_date(row.get("date"))
        code = str(row.get("code") or "")
        if not d or not asof or d > asof:
            continue
        seq = int(row.get("seq") or row.get("rowid") or 0)
        cur = best.get(code)
        if cur is None or seq < int(cur.get("seq") or 0):
            best[code] = row
    result: Dict[str, Dict[str, Any]] = {}
    for code, row in best.items():
        qty = _num(row.get("position_balance"), 0)
        if qty <= 0:
            continue
        buy_rows = [
            r for r in _ledger_rows()
            if str(r.get("code") or "") == code
            and "买入" in str(r.get("action") or "")
            and _norm_date(r.get("date")) <= asof
        ]
        buy_qty = sum(_num(r.get("qty")) for r in buy_rows)
        buy_cost = sum(
            _num(r.get("qty")) * _num(r.get("price"))
            for r in buy_rows
        )
        avg_cost = (buy_cost / buy_qty) if buy_qty > 0 else _num(row.get("price"))
        result[code] = {
            "code": code,
            "name": str(row.get("name") or code),
            "qty": int(qty),
            "date": str(row.get("date") or ""),
            "price": _num(row.get("price")),
            "avg_cost": avg_cost,
            "seq": int(row.get("seq") or row.get("rowid") or 0),
        }
    return result


def fetch_rows_by_date(table: str, dates: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
    result: Dict[str, List[Dict[str, Any]]] = {}
    for d in dates:
        data = vals(table, str(d))
        result[str(d)] = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return result


def _recent_calendar_dates(
    table: str,
    date_fmt: str,
    limit: int,
    lookback_days: int,
) -> List[str]:
    cache_key = (table, date_fmt, limit)
    if cache_key in _DATE_CACHE:
        return _DATE_CACHE[cache_key]
    found: List[str] = []
    today = date.today()
    for offset in range(lookback_days):
        d = (today - timedelta(days=offset)).strftime(date_fmt)
        try:
            paths = keys(table, d + "*")
        except Exception:
            paths = []
        if paths:
            found.append(d)
            if len(found) >= limit:
                break
    _DATE_CACHE[cache_key] = found
    return found


def fetch_recent_dates(
    table: str,
    date_fmt: str = "%Y-%m-%d",
    limit: int = 5,
    lookback_days: int = 45,
) -> List[str]:
    return _recent_calendar_dates(table, date_fmt, limit, lookback_days)


def fetch_lhb_recent_dates(
    limit: int = 5,
    lookback_days: int = 45,
) -> List[str]:
    """每日龙虎榜 key 首位为 YYYYMMDD，直接复用 fetch_recent_dates 前缀扫描。"""
    return fetch_recent_dates(TABLE_LHB, "%Y%m%d", limit, lookback_days)


def fetch_latest_nav_date(
    lookback_days: int = 14,
    control_codes: Sequence[str] = (
        "159915",
        "510300",
        "588000",
        "513100",
        "513030",
        "513520",
        "513310",
        "501225",
        "513290",
        "518880",
        "159985",
        "160723",
        "512890",
        "161716",
        "511880",
    ),
) -> Optional[str]:
    """基金净值 key 为 code,date，按控制代码探测最近日期 YYYY-MM-DD。"""
    today = datetime.now()
    for offset in range(lookback_days):
        d = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
        for code in control_codes:
            try:
                paths = keys(TABLE_NAV, f"{code}:{d}*")
            except Exception:
                paths = []
            if paths:
                return d
    return None


def _ledger_rows() -> List[Dict[str, Any]]:
    global _LEDGER_CACHE
    if _LEDGER_CACHE is None:
        data = vals(TABLE_LEDGER)
        _LEDGER_CACHE = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    return _LEDGER_CACHE


def fetch_current_holdings(codes: Optional[Iterable[str]] = None) -> Dict[str, Dict[str, Any]]:
    """按原 v_user_holdings 口径：每 code 先取最新一笔流水，再检查 position_balance>0。

    当前源表 rowid/seq 数值越小对应流水越新（已与远程 v_user_holdings 的
    MIN(rowid) 对齐），所以不能先按正持仓过滤再选 seq，否则会保留已清仓票。
    """
    wanted = set(codes) if codes is not None else None
    best: Dict[str, Dict[str, Any]] = {}
    for row in _ledger_rows():
        code = str(row.get("code") or "")
        if wanted is not None and code not in wanted:
            continue
        seq = int(row.get("seq") or row.get("rowid") or 0)
        cur = best.get(code)
        if cur is None or seq < int(cur.get("seq") or 0):
            best[code] = row
    result: Dict[str, Dict[str, Any]] = {}
    for code, row in best.items():
        qty = _num(row.get("position_balance"), 0)
        if qty <= 0:
            continue
        result[code] = {
            "code": code,
            "name": str(row.get("name") or code),
            "qty": int(qty),
            "date": str(row.get("date") or ""),
            "price": _num(row.get("price")),
            "seq": int(row.get("seq") or row.get("rowid") or 0),
        }
    return result


def fetch_holdings_for_report(
    vdate: Optional[str] = None,
) -> List[Tuple[str, str, int, float, float, float, float, float]]:
    """返回 (code, name, qty, avg_cost, peak, drawdown, stop_loss, original_cost)。

    缺省 vdate 时按当前持仓行的 date 过滤买入流水，恢复原
    v_user_holdings + v_user_trades 的 date<=? 时点语义。
    """
    holdings = fetch_current_holdings()
    ledger = _ledger_rows()
    as_of = _norm_date(vdate) if vdate else None
    result = []
    for code, h in holdings.items():
        vdate_norm = as_of or _norm_date(h.get("date"))
        buy_rows = [
            r for r in ledger
            if str(r.get("code") or "") == code
            and "买入" in str(r.get("action") or "")
            and _norm_date(r.get("date")) <= vdate_norm
        ]
        qty_sum = sum(_num(r.get("qty")) for r in buy_rows)
        cost_sum = sum(_num(r.get("qty")) * _num(r.get("price")) for r in buy_rows)
        avg_cost = (cost_sum / qty_sum) if qty_sum > 0 else h["price"]
        original_cost = avg_cost
        peak = avg_cost
        drawdown = 0.0
        stop_loss = avg_cost * 0.92
        result.append((
            h["code"], h["name"], h["qty"], avg_cost, peak, drawdown, stop_loss, original_cost,
        ))
    return result


def fetch_north_bound() -> Optional[Dict[str, Any]]:
    """LGDB 无 north_bound 表；hsgt 已停发，统一返回 None（调用方回退删除北向行）。"""
    return None


def minute_latest_path(control_code: str = "000001") -> Optional[str]:
    """分钟k 全量 keys 不可行；用控制标的按日前缀枚举，返回最新完整路径。"""
    today = datetime.now()
    for offset in range(8):
        d = (today - timedelta(days=offset)).strftime("%Y%m%d")
        try:
            paths = keys(TABLE_KLINE_MINUTE, control_code + ":" + d + "*")
        except Exception:
            paths = []
        if paths:
            return max(paths)
    return None


def fetch_latest_kline_date(
    lookback_days: int = 14,
    control_codes: Sequence[str] = ("000001", "510300", "159915", "588000"),
) -> Optional[str]:
    """日k 全量 keys 不可行；用控制代码按 code:date* 探测最新交易日 YYYYMMDD。"""
    today = datetime.now()
    for offset in range(lookback_days):
        d = (today - timedelta(days=offset)).strftime("%Y%m%d")
        for code in control_codes:
            try:
                paths = keys(TABLE_KLINE, str(code) + ":" + d + "*")
            except Exception:
                paths = []
            if paths:
                return d
    return None


def close_all() -> None:
    global _CLIENT
    if _CLIENT is not None:
        _CLIENT.close()
        _CLIENT = None
