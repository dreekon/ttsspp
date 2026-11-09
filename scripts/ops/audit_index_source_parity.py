#!/usr/bin/env python3
"""指数日K双源一致性审计 (TSP 本地 vs AxData `stock_zh_index_daily_tx`)。

解决的问题
----------
把指数日K切到 AxData 之前, 必须确认两边的 `close` / `volume` / `amount`
在同一口径下逐日一致。单日抽样会漏掉"只在某些日期漂移"的源端口径差异
(实测 `399006.SZ` 的 volume 比值从 2024 年的 1.003 漂到 2026 年的 1.040,
单日样本完全看不出来)。

判定口径
--------
- `close`: 绝对差 <= 0.01 视为一致 (源端保留 2 位小数, 本地 3 位)。
- `volume`: 同一指数的 volume 比值在整段时间内必须**恒定**; 恒定但非 1 的
  倍数 (如债券指数的 100 倍) 属于可换算的单位差, 恒定漂移或比值随日期变化
  属于源端口径差异, 不可换算。
- `amount`: 同上, 但容忍度按比值计算。

输出
----
按指数逐个分类:
  `exact`      三项全部一致 (可直接切)
  `unit_scale` 比值恒定且非 1, 换算后一致 (可切, 但必须写死换算系数)
  `drift`      比值随日期变化 (不可切, 源端口径不同)
  `mismatch`   存在个别日期不一致 (不可切)
  `missing`    AxData 取不到该指数

用法
----
  backend/.venv/bin/python scripts/ops/audit_index_source_parity.py
  backend/.venv/bin/python scripts/ops/audit_index_source_parity.py --json out.json
  backend/.venv/bin/python scripts/ops/audit_index_source_parity.py --symbols 399006.SZ,399002.SZ

只读: 不写 data/ 下任何文件, 只请求 AxData 的只读 source_request 端点。
退出码: 0 全部可切; 1 存在不可切指数; 2 环境/数据不可用。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import polars as pl

AXDATA_BASE = os.environ.get("AXDATA_API_BASE", "http://127.0.0.1:8666")

# 源名 -> (接口名, 参数风格, 是否需要 fuyao key)
# tx: 腾讯源, 返回 volume/amount, 且 limit 上限 640 会**静默截断**, 必须分片
# fuyao: 同花顺源, 返回 vol/amount, 与 TSP 本地同源, 单次可取全区间
SOURCES: dict[str, dict] = {
    "tx": {
        "interface": "stock_zh_index_daily_tx",
        "vol_field": "volume",
        "paged": True,
    },
    "fuyao": {
        "interface": "index_kline_daily_fuyao",
        "vol_field": "vol",
        "paged": False,
    },
}

# close 绝对差容忍 (源端 2 位小数)
CLOSE_ABS_TOL = 0.01
# 比值恒定性判定: 全段 max/min 相对偏离 <= 该值视为"恒定"
RATIO_STABLE_TOL = 0.002
# 比值偏离 1 超过该值才认为是单位差 (而非浮点噪声)
RATIO_UNIT_MIN = 0.01


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_fuyao_key(data_dir: Path) -> str | None:
    """按 TSP 的取值顺序拿 fuyao key: 环境变量优先, 再读 secrets.json。

    不 import app.* —— 本脚本要能在 backend venv 之外单独跑。
    """
    env_key = os.environ.get("FUYAO_API_KEY")
    if env_key:
        return env_key.strip()
    path = data_dir / "user_data" / "secrets.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = payload.get("fuyao_api_key")
    return value.strip() if isinstance(value, str) and value.strip() else None


def load_local_index(data_dir: Path, start: str | None, end: str | None) -> pl.DataFrame:
    files = sorted((data_dir / "kline_index_daily").glob("date=*"))
    if not files:
        raise SystemExit(f"本地指数日K目录为空: {data_dir / 'kline_index_daily'}")
    frames = []
    for f in files:
        day = f.name.split("=", 1)[1]
        if start and day < start:
            continue
        if end and day > end:
            continue
        frames.append(
            pl.read_parquet(f, columns=["symbol", "date", "close", "volume", "amount"])
        )
    if not frames:
        raise SystemExit("本地指数日K在指定区间内无分区")
    return pl.concat(frames, how="diagonal_relaxed")


PAGE_LIMIT = 640


def _post(client: httpx.Client, interface: str, body: dict) -> list[dict]:
    resp = client.post(f"{AXDATA_BASE}/v1/request/{interface}", json=body)
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("success") is not True:
        raise RuntimeError(str(payload.get("error") or "unknown error"))
    return payload.get("data") or []


def _fetch_window(
    client: httpx.Client, interface: str, symbol: str, start: str, end: str, api_key: str | None
) -> list[dict]:
    """单窗口取数 (YYYYMMDD)。"""
    body: dict = {
        "params": {
            "code": symbol,
            "start_date": start,
            "end_date": end,
            "limit": PAGE_LIMIT,
        }
    }
    if interface == "stock_zh_index_daily_tx":
        body["params"]["adjust"] = "none"
    if api_key:
        body["options"] = {"api_key": api_key}
    return _post(client, interface, body)


def fetch_axdata_index(
    client: httpx.Client,
    source: str,
    symbol: str,
    start: str,
    end: str,
    api_key: str | None = None,
) -> list[dict]:
    """单只指数全区间取数。

    tx 源: `limit` 硬上限 640 且**静默截断** (不报错、不提示)。实测
    2024-07-05~2026-11-06 单次请求只返回前 640 行 (止于 2025-05-26), 后半段
    完全丢失 —— 不分片会把"缺数据"误判成"比值一致"。这里按自然年切窗,
    单年交易日 <= 250 < 640, 不会有二次截断。

    fuyao 源: 实测单次请求返回全区间 567 行 (不受 640 限制), 无需分片。
    """
    cfg = SOURCES[source]
    interface = cfg["interface"]
    start_d = start.replace("-", "")
    end_d = end.replace("-", "")
    if start_d > end_d:
        raise ValueError(f"start {start} > end {end}")

    if not cfg["paged"]:
        return _fetch_window(client, interface, symbol, start_d, end_d, api_key)

    rows: list[dict] = []
    for year in range(int(start_d[:4]), int(end_d[:4]) + 1):
        win_start = max(start_d, f"{year}0101")
        win_end = min(end_d, f"{year}1231")
        if win_start > win_end:
            continue
        page = _fetch_window(client, interface, symbol, win_start, win_end, api_key)
        if len(page) >= PAGE_LIMIT:
            raise RuntimeError(
                f"{symbol} {win_start}~{win_end} 返回 {len(page)} 行已达上限, "
                f"单年窗口异常, 拒绝静默截断"
            )
        rows.extend(page)
    return rows


def fetch_all(
    symbols: list[str],
    start: str,
    end: str,
    *,
    source: str,
    api_key: str | None,
    workers: int = 8,
) -> dict[str, list[dict] | str]:
    out: dict[str, list[dict] | str] = {}
    with httpx.Client(timeout=30.0, trust_env=False) as client:
        def one(sym: str):
            try:
                return sym, fetch_axdata_index(client, source, sym, start, end, api_key)
            except Exception as e:  # noqa: BLE001
                return sym, f"{type(e).__name__}: {e}"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for sym, rows in pool.map(one, symbols):
                out[sym] = rows
    return out


def classify(sym: str, local: pl.DataFrame, ax_rows: list[dict], *, vol_field: str) -> dict:
    """对单只指数做全区间逐日比对并归类。"""
    if not ax_rows:
        return {"symbol": sym, "kind": "missing", "n": 0, "reason": "AxData 无数据"}

    ax = pl.DataFrame(ax_rows).select(
        pl.col("trade_date").str.to_date("%Y%m%d").alias("date"),
        pl.col("close").cast(pl.Float64).alias("ax_close"),
        pl.col(vol_field).cast(pl.Float64).alias("ax_volume"),
        pl.col("amount").cast(pl.Float64).alias("ax_amount"),
    )
    local_sym = local.filter(pl.col("symbol") == sym)
    if local_sym.is_empty():
        return {"symbol": sym, "kind": "missing", "n": 0, "reason": "本地无该指数"}

    j = (
        local_sym.join(ax, on="date", how="inner").sort("date")
    )
    if j.is_empty():
        return {"symbol": sym, "kind": "missing", "n": 0, "reason": "无重叠日期"}

    # 覆盖率: AxData 必须覆盖本地该指数的全部交易日, 否则"一致"只是样本一致。
    # 缺日按 missing 处理, 不能当成 exact。
    local_days = local_sym["date"].n_unique()
    missing_days = local_days - j.height

    j = j.with_columns(
        (pl.col("close") - pl.col("ax_close")).abs().alias("d_close"),
        (pl.col("volume") / pl.col("ax_volume").clip(1e-9)).alias("r_volume"),
        (pl.col("amount") / pl.col("ax_amount").clip(1e-9)).alias("r_amount"),
    )

    close_bad = j.filter(pl.col("d_close") > CLOSE_ABS_TOL).height

    def ratio_stats(col: str) -> tuple[float, float, float]:
        s = j[col].drop_nulls()
        if s.is_empty():
            return (float("nan"), float("nan"), float("nan"))
        return (float(s.min()), float(s.median()), float(s.max()))

    vmin, vmed, vmax = ratio_stats("r_volume")
    amin, amed, amax = ratio_stats("r_amount")

    def spread(lo: float, hi: float) -> float:
        if lo != lo or hi != hi or lo == 0:
            return float("inf")
        return abs(hi / lo - 1.0)

    v_spread = spread(vmin, vmax)
    a_spread = spread(amin, amax)

    def verdict(lo: float, hi: float, med: float, sp: float) -> str:
        if med != med:
            return "missing"
        if abs(med - 1.0) <= RATIO_UNIT_MIN and sp <= RATIO_STABLE_TOL:
            return "exact"
        if sp <= RATIO_STABLE_TOL:
            return "unit_scale"
        return "drift"

    v_kind = verdict(vmin, vmax, vmed, v_spread)
    a_kind = verdict(amin, amax, amed, a_spread)

    if close_bad:
        kind = "mismatch"
    elif missing_days > 0:
        kind = "missing"
    elif v_kind == "exact" and a_kind == "exact":
        kind = "exact"
    elif "drift" in (v_kind, a_kind):
        kind = "drift"
    elif "unit_scale" in (v_kind, a_kind):
        kind = "unit_scale"
    else:
        kind = "mismatch"

    return {
        "symbol": sym,
        "kind": kind,
        "n": j.height,
        "local_days": local_days,
        "missing_days": missing_days,
        "close_bad": close_bad,
        "volume": {"min": vmin, "median": vmed, "max": vmax, "spread": v_spread, "verdict": v_kind},
        "amount": {"min": amin, "median": amed, "max": amax, "spread": a_spread, "verdict": a_kind},
        "first": str(j["date"][0]),
        "last": str(j["date"][-1]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="指数日K双源一致性审计")
    ap.add_argument("--data-dir", default=None, help="TSP data 目录 (默认仓库根 data/)")
    ap.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD")
    ap.add_argument("--symbols", default=None, help="只审计指定代码, 逗号分隔")
    ap.add_argument("--source", choices=sorted(SOURCES), default="fuyao",
                    help="AxData 侧数据源: fuyao(同花顺, 默认) / tx(腾讯)")
    ap.add_argument("--api-key", default=None,
                    help="fuyao key; 缺省读 FUYAO_API_KEY 或 data/user_data/secrets.json")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--json", default=None, help="把完整结果写入该 JSON 文件")
    args = ap.parse_args()

    data_dir = Path(args.data_dir) if args.data_dir else _repo_root() / "data"
    cfg = SOURCES[args.source]
    api_key = args.api_key
    if args.source == "fuyao" and not api_key:
        api_key = _load_fuyao_key(data_dir)
        if not api_key:
            print("ERROR: fuyao 源需要 key (--api-key / FUYAO_API_KEY / secrets.json)", file=sys.stderr)
            return 2

    local = load_local_index(data_dir, args.start, args.end)
    if local.is_empty():
        raise SystemExit("本地指数日K为空")

    start = args.start or str(local["date"].min())
    end = args.end or str(local["date"].max())

    if args.symbols:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    else:
        symbols = sorted(local["symbol"].unique().to_list())

    print(
        f"区间 {start} ~ {end}, 指数 {len(symbols)} 只, 本地行 {local.height}, "
        f"源 {args.source}({cfg['interface']})",
        flush=True,
    )
    fetched = fetch_all(
        symbols, start, end, source=args.source, api_key=api_key, workers=args.workers
    )

    results = []
    for sym in symbols:
        rows = fetched.get(sym)
        if isinstance(rows, str):
            results.append({"symbol": sym, "kind": "missing", "n": 0, "reason": rows})
            continue
        results.append(classify(sym, local, rows or [], vol_field=cfg["vol_field"]))

    buckets: dict[str, list[dict]] = {}
    for r in results:
        buckets.setdefault(r["kind"], []).append(r)

    print("\n=== 分类汇总 ===")
    for kind in ("exact", "unit_scale", "drift", "mismatch", "missing"):
        items = buckets.get(kind, [])
        if not items:
            continue
        print(f"{kind:11} {len(items):>4} 只")

    if buckets.get("unit_scale"):
        print("\n--- unit_scale (比值恒定, 需写死换算系数) ---")
        for r in sorted(buckets["unit_scale"], key=lambda x: x["symbol"]):
            print(
                f"  {r['symbol']:12} vol x{r['volume']['median']:.6g} "
                f"amt x{r['amount']['median']:.6g} n={r['n']}"
            )

    for kind in ("drift", "mismatch", "missing"):
        items = buckets.get(kind, [])
        if not items:
            continue
        print(f"\n--- {kind} (不可切换) ---")
        for r in sorted(items, key=lambda x: x["symbol"]):
            if kind == "missing":
                print(f"  {r['symbol']:12} {r.get('reason', '')}")
            elif kind == "mismatch":
                print(
                    f"  {r['symbol']:12} close_bad={r['close_bad']}/{r['n']} "
                    f"vol x{r['volume']['median']:.4g} amt x{r['amount']['median']:.4g}"
                )
            else:
                print(
                    f"  {r['symbol']:12} vol x{r['volume']['min']:.4g}~{r['volume']['max']:.4g} "
                    f"amt x{r['amount']['min']:.4g}~{r['amount']['max']:.4g} n={r['n']}"
                )

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "range": {"start": start, "end": end},
                    "counts": {k: len(v) for k, v in buckets.items()},
                    "results": results,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"\n完整结果已写入 {args.json}")

    return 0 if not (buckets.get("drift") or buckets.get("mismatch") or buckets.get("missing")) else 1


if __name__ == "__main__":
    sys.exit(main())
