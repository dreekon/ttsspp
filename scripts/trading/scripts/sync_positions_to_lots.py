#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把当前持仓同步进 TSP「批次登记」(lots)，用于止盈止损监控。

## 为什么需要

`import_trades.py` 把同花顺历史成交写进 LGDB `资金流水` 后，
`/api/trades/positions` 能算出当前持仓。但 TSP 的**止盈止损提醒**挂在
`data/user_data/lots/*.json` 的批次上（每个批次派生两条监控规则
`{id}_p` 价格 / `{id}_d` 日期）。本脚本把持仓写成批次，让提醒生效。

## 幂等

批次 id 用 `pos_<symbol>`（符号里的 `.` 换成 `_`），重复运行只更新不新建。
已经手工建过的同名批次会被覆盖 —— 这是设计意图（以持仓为真源）。

## 用法

    # 用默认参数（止盈 10%、止损 8%）把当前持仓全部写入
    python sync_positions_to_lots.py

    # 自定义
    python sync_positions_to_lots.py --target-pct 15 --stop-pct 6

    # 只看会做什么，不写
    python sync_positions_to_lots.py --dry-run

    # 清掉本脚本建的所有批次
    python sync_positions_to_lots.py --remove
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

TSP_BASE = os.environ.get("TSP_BASE", "http://127.0.0.1:8888")
# 必须与 backend/app/strategy/lots.py 的存储匹配模式 lot_*.json 一致。
# 上游 v0.3.19 把 lots 收口到 JsonDefinitionStore 并固定 glob="lot_*.json"，
# 而 save_one 写的是 {id}.json —— 即「写用 id、读只认 lot_ 前缀」。
# 因此 id 必须以 lot_ 开头，否则文件写进去了但 load_all 永远读不到。
LOT_ID_PREFIX = "lot_pos_"


def bare_code_to_symbol(code: str) -> str:
    """6 位裸码 → 带交易所后缀的 symbol。

    与后端 `backend/app/services/symbol_codec.py` 同一判据：**北交所必须最先判**
    （920xxx 首位是 "9"，若按 `c[0] in "569"` 先判沪市就会写成 `.SH`）。
    """
    c = str(code).strip()
    if not c or len(c) != 6 or not c.isdigit():
        raise SystemExit(f"持仓代码不是 6 位裸码: {code!r}")
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"{c}.BJ"
    if c[0] in "569":
        return f"{c}.SH"
    return f"{c}.SZ"


def _token() -> str | None:
    """从 data/user_data/auth.json 取一个可用 session token。"""
    for root in (Path(__file__).resolve().parents[3], Path.cwd()):
        p = root / "data" / "user_data" / "auth.json"
        if p.is_file():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                sessions = d.get("sessions") or {}
                if sessions:
                    return next(iter(sessions))
            except Exception:  # noqa: BLE001
                pass
    return None


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"{TSP_BASE}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    tok = _token()
    if tok:
        req.add_header("Cookie", f"tf_session={tok}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:300]
        raise SystemExit(f"{method} {path} → HTTP {e.code}: {body}") from e


def lot_id(symbol: str) -> str:
    """symbol → 批次 id。`.` 换 `_`，保证满足 monitor_rules.ID_RE。"""
    return LOT_ID_PREFIX + symbol.replace(".", "_").lower()


def fetch_positions() -> list[dict]:
    d = _request("GET", "/api/trades/positions")
    return d.get("items") or []


def fetch_lots() -> list[dict]:
    d = _request("GET", "/api/lots")
    return d.get("lots") or []


def main() -> int:
    ap = argparse.ArgumentParser(description="把当前持仓同步为 TSP 批次（止盈止损监控）")
    # argparse 的 help 走 %-格式化，字面百分号必须写成 %%
    ap.add_argument("--target-pct", type=float, default=10.0, help="止盈 %%（默认 10）")
    ap.add_argument("--stop-pct", type=float, default=8.0, help="止损 %%（默认 8）")
    ap.add_argument("--dry-run", action="store_true", help="只打印不写入")
    ap.add_argument("--remove", action="store_true", help="删除本脚本建的批次")
    ap.add_argument("--leverage-ok", action="store_true",
                    help="允许持仓 qty 与流水推算不一致（默认拒写）")
    args = ap.parse_args()

    existing = {l.get("id"): l for l in fetch_lots()}

    if args.remove:
        removed = 0
        for lid in existing:
            if lid and lid.startswith(LOT_ID_PREFIX):
                if args.dry_run:
                    print(f"[dry-run] 删除 {lid}")
                else:
                    _request("DELETE", f"/api/lots/{lid}")
                    print(f"删除 {lid}")
                removed += 1
        print(f"\n{'[dry-run] ' if args.dry_run else ''}共 {removed} 个批次")
        return 0

    positions = fetch_positions()
    if not positions:
        print("当前无持仓，无需同步")
        return 0

    print(f"当前持仓 {len(positions)} 只:\n")
    ok = skip = 0
    for p in positions:
        sym_raw = str(p.get("code") or "")
        name = p.get("name") or ""
        qty = float(p.get("qty") or 0)
        cost = float(p.get("cost_price") or 0)
        last = p.get("last_date")

        if not sym_raw or qty <= 0:
            print(f"  跳过 {sym_raw} {name}: 数量无效 ({qty})")
            skip += 1
            continue

        # code 是 6 位裸码，lot 需要带后缀的 symbol（判据见 bare_code_to_symbol）
        symbol = bare_code_to_symbol(sym_raw)
        lid = lot_id(symbol)

        payload = {
            "id": lid,
            "symbol": symbol,
            "qty": qty,
            "cost_price": cost,
            "buy_date": last,
            "target_pct": args.target_pct,
            "stop_pct": args.stop_pct,
            "lead_days": 1,
        }
        action = "更新" if lid in existing else "新建"
        tag = f"{symbol} {name}"
        print(f"  {action} {tag:22s} {qty:>8.0f} 股 @ {cost:>8.2f}"
              f"  止盈 {args.target_pct:g}% / 止损 {args.stop_pct:g}%  (id={lid})")
        if not args.dry_run:
            try:
                _request("POST", "/api/lots", payload)
                ok += 1
            except SystemExit as e:
                print(f"    ✗ 失败: {e}")
                skip += 1
        else:
            ok += 1

    print(f"\n{'[dry-run] ' if args.dry_run else ''}成功 {ok} 个，跳过 {skip} 个")
    if not args.dry_run and ok:
        print("可在 TSP「监控 → 规则」看到派生的价格/日期提醒规则")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
