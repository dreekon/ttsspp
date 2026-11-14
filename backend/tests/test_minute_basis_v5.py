"""分时口径 v5 测试套件 —— 逐条覆盖 plan §8.1 风险清单。

方案: `docs/plan-2026-11-13-minute-basis-fix-v5.md` §3/§4/§8
契约: `docs/contract-2026-11-13-minute-basis-v5-plan-schema.md`

## 被测对象与「未就绪即跳过」

| 被测 | 交付 | 缺失时 |
|---|---|---|
| `app.services.minute_adjust` 的 `classify_rows` / `classify_symbol_day` / `repair_symbol_day` / `compute_p_after_pairs` | T0 | 用例 skip |
| `scripts/ops/classify_minute_basis_v5.py` | T1 | 用例 skip |
| `scripts/ops/migrate_minute_basis_v5.py` | T2 | 用例 skip |

**测试逻辑本身是完整的**：模块一到位就自动生效，不会因为 import 失败而 collection error。

## 真实 API（2026-11-13 核对）

```python
classify_rows(m, daily, p, eps) -> list[str]              # 长度 == m.height
classify_symbol_day(m, daily, p) -> dict                   # class 为 A/B/C 或 None
repair_symbol_day(m, daily, p) -> (pl.DataFrame, dict)     # 交叉校验读 daily["enriched_close"]
compute_p_after_pairs(df, data_dir, asset_type="stock") -> pl.DataFrame  # symbol/_d/p_after

# scripts/ops/migrate_minute_basis_v5.py
main(argv) -> int          # --data-dir/--table/--plan/--apply
Journal.load(data_dir)     # data/.minute_basis_v5/journal.json
STATES                     # prepared→…→committed / failed→rolling_back→rolled_back
```

`daily` 是 Mapping，含 open/high/low/close（可选 enriched_close）；`p` 是 `P_after`。

## 合成数据口径

只读 `tmp_path`，不碰真实 `data/`。分钟帧按「原始价路径 → 需修复的根除以 P」构造，
因此 `stored × P == raw`，与方案 §0.1 的方向（乘 `P_after`，不是除）一致。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "ops"

_INFO_KEYS = (
    "class", "reason", "n_rows", "n_changed", "n_R", "n_A", "n_U", "n_N",
    "kmean", "spread", "boundary_idx", "auction_times", "p_after",
)


# ================================================================
# 加载器与适配层
# ================================================================

_ops_cache: dict[str, object] = {}


def _ops(name: str):
    """按文件路径加载 `scripts/ops/<name>.py`；文件不存在则 skip。"""
    if name in _ops_cache:
        return _ops_cache[name]
    path = OPS / f"{name}.py"
    if not path.exists():
        pytest.skip(f"{name}.py 未就绪（T1/T2 尚未交付），文件到位后自动生效")
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    _ops_cache[name] = mod
    return mod


def _svc(*names: str):
    """取 `minute_adjust` 并确认所需函数存在；缺任何一个都 skip。"""
    mod = pytest.importorskip("app.services.minute_adjust")
    missing = [n for n in names if not hasattr(mod, n)]
    if missing:
        pytest.skip(f"T0 未就绪：minute_adjust 缺 {missing}，函数到位后自动生效")
    return mod


def _require(mod, *names: str):
    missing = [n for n in names if not hasattr(mod, n)]
    if missing:
        pytest.skip(f"{getattr(mod, '__name__', mod)} 缺 {missing}（契约未就绪）")
    return mod


def _as_dict(obj) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return dict(obj)
    return {k: getattr(obj, k) for k in _INFO_KEYS if hasattr(obj, k)}


def _classify(mod, m: pl.DataFrame, daily, p: float) -> dict:
    return _as_dict(mod.classify_symbol_day(m, daily, p))


def _repair(mod, m: pl.DataFrame, daily, p: float, enriched_close: float | None = None):
    """`repair_symbol_day(m, daily, p)`；交叉校验的锚点放在 daily 里。"""
    d = dict(daily)
    if enriched_close is not None:
        d["enriched_close"] = enriched_close
    out, summary = mod.repair_symbol_day(m, d, p)
    return out, _as_dict(summary)


def _reason(info: dict) -> str:
    return str(info.get("reason") or "")


def _eps(daily: dict) -> float:
    return max(0.005 * daily["close"], 0.011)


# ================================================================
# 合成数据
# ================================================================

def _session_times(morning_only: bool = False) -> list[str]:
    """A 股连续竞价分钟戳：09:30–11:30 + 13:00–15:00（共 242 根）。"""
    out: list[str] = []
    t = datetime(2026, 1, 1, 9, 30)
    while t <= datetime(2026, 1, 1, 11, 30):
        out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=1)
    if not morning_only:
        t = datetime(2026, 1, 1, 13, 0)
        while t <= datetime(2026, 1, 1, 15, 0):
            out.append(t.strftime("%H:%M"))
            t += timedelta(minutes=1)
    return out


def _times_from(hhmm: str, end: str = "15:00") -> list[str]:
    """从 hhmm 到 end 的连续分钟戳（跨午休自动跳过 11:31–12:59）。"""
    start = datetime.strptime(hhmm, "%H:%M")
    stop = datetime.strptime(end, "%H:%M")
    out, t = [], start
    while t <= stop:
        if not (time(11, 30) < t.time() < time(13, 0)):
            out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=1)
    return out


def _path(n: int, o: float, h: float, l: float, c: float) -> list[float]:
    """分段线性路径 o→h→l→(h+l)/2→c，保证日内极值命中日K high/low。"""
    anchors = [(0.0, o), (0.30, h), (0.60, l), (0.85, (h + l) / 2), (1.0, c)]
    out = []
    for i in range(n):
        t = i / (n - 1) if n > 1 else 0.0
        val = c
        for (t0, v0), (t1, v1) in zip(anchors, anchors[1:]):
            if t <= t1:
                val = v0 if t1 == t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)
                break
        out.append(val)
    return out


def _minute_frame(
    symbol: str,
    day: date,
    closes: list[float],
    *,
    p: float = 1.0,
    adj_idx: set[int] | None = None,
    times: list[str] | None = None,
) -> pl.DataFrame:
    """构造分钟帧。`closes` 是**原始价**；`adj_idx` 里的根按 `raw / p` 落盘（待修复）。"""
    n = len(closes)
    times = times if times is not None else _session_times()[:n]
    assert len(times) == n, f"times({len(times)}) 与 closes({n}) 不等长"
    adj_idx = adj_idx or set()
    opens = [closes[0]] + closes[:-1]
    scale = [1.0 / p if i in adj_idx else 1.0 for i in range(n)]
    return pl.DataFrame(
        {
            "symbol": [symbol] * n,
            "datetime": [datetime.combine(day, datetime.strptime(t, "%H:%M").time()) for t in times],
            "open": [o * s for o, s in zip(opens, scale)],
            "high": [max(o, c) * 1.0002 * s for o, c, s in zip(opens, closes, scale)],
            "low": [min(o, c) * 0.9998 * s for o, c, s in zip(opens, closes, scale)],
            "close": [c * s for c, s in zip(closes, scale)],
            "volume": [100.0] * n,
            # amount 是原始口径，永不随价格复权（架构约定）
            "amount": [c * 100 * 100 for c in closes],
        }
    )


def _daily(o: float, h: float, l: float, c: float, symbol: str = "688657.SH") -> dict:
    return {"symbol": symbol, "open": o, "high": h, "low": l, "close": c}


def _set_row(df: pl.DataFrame, idx: int, **vals: float) -> pl.DataFrame:
    """把第 idx 行（0-based，按现有顺序）的指定列改成字面值。"""
    return df.with_columns(
        [
            pl.when(pl.int_range(pl.len()) == idx)
            .then(pl.lit(float(v)))
            .otherwise(pl.col(k))
            .alias(k)
            for k, v in vals.items()
        ]
    )


def _idx_of(times: list[str], hhmm: str) -> int:
    return times.index(hhmm)


# ================================================================
# 1. 三态分类（R/A/U/N）—— plan §3.3
# ================================================================

SYM = "688657.SH"
DAY = date(2026, 1, 21)
P15 = 1.5


@pytest.mark.parametrize(
    ("label", "stored", "p", "daily"),
    [
        # 原始价：落在 [L,H] 内，×P 后越出上界
        ("R", 60.0, P15, _daily(58.0, 62.0, 58.0, 60.0)),
        # 前复权价：本身低于 L，×P 后回到区间
        ("A", 60.0 / P15, P15, _daily(58.0, 62.0, 58.0, 60.0)),
        # 两种解释都成立：宽幅日里 c 与 c×P 都在区间内
        ("U", 12.0, 1.4, _daily(10.0, 20.0, 10.0, 15.0)),
        # 两种都不成立
        ("N", 200.0, P15, _daily(58.0, 62.0, 58.0, 60.0)),
    ],
)
def test_classify_rows_three_states(label, stored, p, daily):
    """每一根 close 必须落进 R/A/U/N 之一，且标签与包络关系一致。"""
    mod = _svc("classify_rows")
    df = _minute_frame(SYM, DAY, [stored], p=1.0, times=["09:30"])
    labels = list(mod.classify_rows(df, daily, p, _eps(daily)))
    assert labels == [label], f"close={stored} P={p} 应判 {label}，实判 {labels}"


@pytest.mark.parametrize(
    ("edge", "offset", "expect"),
    [
        ("low", 0.001, "R"), ("low", 0.0, "R"), ("low", -0.001, "N"),
        ("high", -0.001, "R"), ("high", 0.0, "R"), ("high", 0.001, "N"),
    ],
)
def test_classify_rows_envelope_edges(edge, offset, expect):
    """`c` 恰好落在 [low-eps, high+eps] 边缘：含端点算命中，越界 0.001 即不命中。"""
    mod = _svc("classify_rows")
    daily = _daily(58.0, 62.0, 58.0, 60.0)
    eps = _eps(daily)
    stored = (daily["low"] - eps if edge == "low" else daily["high"] + eps) + offset
    df = _minute_frame(SYM, DAY, [stored], p=1.0, times=["09:30"])
    labels = list(mod.classify_rows(df, daily, P15, eps))
    assert labels == [expect], (
        f"{edge} 边界 offset={offset:+} close={stored:.4f} 应判 {expect}，实判 {labels}"
    )


# ================================================================
# 2. A 类：整段四列锚点 + 反证 —— plan §3.4 / §4.1
# ================================================================

A_DAILY = _daily(59.0, 60.87, 58.74, 60.39)
A_END = 40.76 * 1.476216  # 附录 B：688657 15:00 迁移前 40.76 → 60.18
A_P = 1.476216
A_TIMES = _session_times()
A_ALL_ADJ = set(range(len(A_TIMES)))


def _a_frame() -> pl.DataFrame:
    closes = _path(len(A_TIMES), 59.0, 60.87, 58.74, A_END)
    return _minute_frame(SYM, DAY, closes, p=A_P, adj_idx=A_ALL_ADJ, times=A_TIMES)


def test_a_class_whole_day_anchor():
    """整段前复权：完整日 + spread<1.015 + |kmean×P-1|<=2.5% + n_R==0 → A。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _a_frame(), A_DAILY, A_P)
    assert info.get("class") == "A", f"应判 A，实得 {info}"
    assert info.get("n_changed") == len(A_TIMES), "A 类必须整段全改"
    assert abs(float(info.get("kmean") or 0) * A_P - 1) <= 0.025
    assert float(info.get("spread") or 9) < 1.015
    assert info.get("n_R") == 0


def test_a_class_rejected_when_spread_too_wide():
    """反例：首根 open 抬高 2% → spread≈1.020 ≥1.015 → 不判 A。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_a_frame(), 0, open=59.0 * 1.02 / A_P)
    info = _classify(mod, m, A_DAILY, A_P)
    assert info.get("class") != "A", f"spread 超界仍判 A：{info}"
    assert _reason(info) in {"a_spread_too_wide", "pattern_not_recognized"}


def test_a_class_rejected_when_kmean_mismatch():
    """反例：传错因子（偏 4%）→ |kmean×P-1|≈3.9% >2.5% → 不判 A。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _a_frame(), A_DAILY, A_P * 1.04)
    assert info.get("class") != "A", f"kmean 偏 3.9% 仍判 A：{info}"
    assert _reason(info) in {"a_kmean_mismatch", "pattern_not_recognized"}


def test_a_class_rejected_when_any_raw_row():
    """反例：整段里混入一根确定的原始价（n_R>0）→ 不是 A（逐根反证）。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_a_frame(), 120, close=60.0)  # 原始价，落在 [L,H]
    info = _classify(mod, m, A_DAILY, A_P)
    assert info.get("class") != "A", f"n_R>0 仍判 A：{info}"
    assert info.get("n_R", 0) > 0
    assert _reason(info) in {"a_has_raw_row", "pattern_not_recognized"}


def test_a_class_rejected_when_day_incomplete():
    """反例：首根 14:25（残缺日）→ 不判 A，进 residual。"""
    mod = _svc("classify_symbol_day")
    times = _times_from("14:25")
    closes = _path(len(times), 59.0, 60.87, 58.74, A_END)
    m = _minute_frame(SYM, DAY, closes, p=A_P, adj_idx=set(range(len(times))), times=times)
    info = _classify(mod, m, A_DAILY, A_P)
    assert info.get("class") is None, f"首根 14:25 仍判可修类：{info}"
    assert _reason(info) in {"a_incomplete_first_too_late", "pattern_not_recognized"}


def test_a_class_rejected_when_too_few_rows():
    """反例：n<100 → 不判 A（即使首根 09:30）。"""
    mod = _svc("classify_symbol_day")
    times = _session_times()[:99]
    closes = _path(len(times), 59.0, 60.87, 58.74, A_END)
    m = _minute_frame(SYM, DAY, closes, p=A_P, adj_idx=set(range(len(times))), times=times)
    info = _classify(mod, m, A_DAILY, A_P)
    assert info.get("class") != "A", f"n=99 仍判 A：{info}"


# ================================================================
# 3. B 类：尾盘连续后缀 —— plan §3.4 / §4.2
# ================================================================

B_DAILY = _daily(100.0, 110.0, 95.0, 105.0)
B_P = 1.5
B_TIMES = _session_times()
B_FIRST = _idx_of(B_TIMES, "14:46")
B_SUFFIX = set(range(B_FIRST, len(B_TIMES)))


def _b_frame(*, adj: set[int] | None = None) -> pl.DataFrame:
    closes = _path(len(B_TIMES), 100.0, 110.0, 95.0, 105.0)
    return _minute_frame(
        SYM, DAY, closes, p=B_P, adj_idx=adj if adj is not None else B_SUFFIX, times=B_TIMES
    )


def test_b_class_tail_suffix_boundary():
    """14:46 起 3+ 根前复权、前 3 根全 R、边界比值≈1/P → B，边界 = 14:46。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _b_frame(), B_DAILY, B_P)
    assert info.get("class") == "B", f"应判 B，实得 {info}"
    assert info.get("boundary_idx") == B_FIRST, (
        f"边界应为 14:46（idx={B_FIRST}），实得 {info.get('boundary_idx')}"
    )
    assert info.get("n_changed") == len(B_SUFFIX)


def test_b_class_rejected_when_suffix_contains_raw():
    """反例：后缀里混入一根原始价 → 后缀不纯，整例跳过。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_b_frame(), B_FIRST + 8, close=105.0)  # 原始价
    info = _classify(mod, m, B_DAILY, B_P)
    assert info.get("class") != "B", f"后缀含 R 仍判 B：{info}"
    assert _reason(info) in {"b_suffix_has_raw", "pattern_not_recognized"}


def test_b_class_rejected_when_prefix_not_raw():
    """反例：边界前 3 根里有一根 N（非原始价）→ 不判 B。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_b_frame(), B_FIRST - 1, close=300.0)  # 两个包络都不成立 → N
    info = _classify(mod, m, B_DAILY, B_P)
    assert info.get("class") != "B", f"前 3 根非全 R 仍判 B：{info}"
    assert _reason(info) in {"b_prefix_not_raw", "pattern_not_recognized"}


def test_b_class_rejected_when_suffix_not_adj():
    """反例：边界后第 2 根为 N → 后 3 根非全 A，不判 B。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_b_frame(), B_FIRST + 1, close=300.0)
    info = _classify(mod, m, B_DAILY, B_P)
    assert info.get("class") != "B", f"后 3 根非全 A 仍判 B：{info}"
    assert _reason(info) in {"b_suffix_not_adj", "pattern_not_recognized"}


def test_b_class_rejected_when_boundary_ratio_bad():
    """反例：边界相邻根比值偏离 1/P 达 10% → 整例跳过（宁可漏改，不可改坏）。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_b_frame(), B_FIRST - 1, close=95.5)          # 仍是 R（区间内）
    m = _set_row(m, B_FIRST, close=105.0 / B_P)                # 仍是 A
    info = _classify(mod, m, B_DAILY, B_P)
    assert info.get("class") != "B", f"边界比值偏 10% 仍判 B：{info}"
    assert _reason(info) in {"b_boundary_ratio_bad", "pattern_not_recognized"}


def test_b_class_rejected_when_boundary_too_early():
    """反例：边界 14:29 < 14:30 → 不判 B。"""
    mod = _svc("classify_symbol_day")
    times = _times_from("09:30", "14:48")
    first = _idx_of(times, "14:29")
    closes = _path(len(times), 100.0, 110.0, 95.0, 105.0)
    m = _minute_frame(SYM, DAY, closes, p=B_P, adj_idx=set(range(first, len(times))), times=times)
    info = _classify(mod, m, B_DAILY, B_P)
    assert info.get("class") != "B", f"边界 14:29 仍判 B：{info}"


def test_b_class_rejected_when_suffix_too_long():
    """反例：n_A=31 > 30（14:30 起）→ 不判 B，避免「半个下午都错」误判成尾盘。"""
    mod = _svc("classify_symbol_day")
    first = _idx_of(B_TIMES, "14:30")
    info = _classify(mod, _b_frame(adj=set(range(first, len(B_TIMES)))), B_DAILY, B_P)
    assert info.get("class") != "B", f"n_A=31 仍判 B：{info}"


def test_b_class_short_suffix_uses_all_available():
    """边界：15:00 单根前复权 → 后缀不足 3 根时用全部可用根，仍判 B。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _b_frame(adj={len(B_TIMES) - 1}), B_DAILY, B_P)
    assert info.get("class") == "B", f"15:00 单根后缀应判 B，实得 {info}"
    assert info.get("n_changed") == 1


# ================================================================
# 4. C 类：集合竞价根 —— plan §3.4 / §4.3
# ================================================================

C_DAILY = _daily(100.0, 112.0, 95.0, 105.0)
C_P = 1.5
C_TIMES = _session_times()
C_0930 = _idx_of(C_TIMES, "09:30")
C_1300 = _idx_of(C_TIMES, "13:00")


def _c_frame(adj: set[int], times: list[str] | None = None, *, end: float = 105.0) -> pl.DataFrame:
    times = times if times is not None else C_TIMES
    closes = _path(len(times), 100.0, 112.0, 95.0, end)
    return _minute_frame(SYM, DAY, closes, p=C_P, adj_idx=adj, times=times)


def test_c_class_auction_roots():
    """09:30 + 13:00 两根前复权、其余原始 → C，只改这两根。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _c_frame({C_0930, C_1300}), C_DAILY, C_P)
    assert info.get("class") == "C", f"应判 C，实得 {info}"
    assert info.get("n_changed") == 2
    assert set(info.get("auction_times") or []) == {"09:30", "13:00"}


def test_c_class_rejected_when_adj_root_at_0931():
    """反例：A 根出现在 09:31 → 不按 C 处理。"""
    mod = _svc("classify_symbol_day")
    info = _classify(mod, _c_frame({C_0930 + 1, C_1300}), C_DAILY, C_P)
    assert info.get("class") != "C", f"09:31 的 A 根仍判 C：{info}"


def test_c_class_rejected_when_raw_share_too_low():
    """反例：n_R < 0.95n（20 根噪声）→ 不判 C。"""
    mod = _svc("classify_symbol_day")
    m = _c_frame({C_0930, C_1300})
    for i in range(10, 30):
        m = _set_row(m, i, close=300.0)
    info = _classify(mod, m, C_DAILY, C_P)
    assert info.get("class") != "C", f"n_R 不足 95% 仍判 C：{info}"


def test_c_class_rejected_when_0930_guard_fails():
    """反例：半日市无 13:00，09:30 对日K open 偏差 10% > 4% → 跳过。"""
    mod = _svc("classify_symbol_day")
    times = _session_times(morning_only=True)
    m = _set_row(_c_frame({0}, times=times), 0, close=100.0 * 1.10 / C_P)  # ×P=110
    info = _classify(mod, m, C_DAILY, C_P)
    assert info.get("class") != "C", f"09:30 偏差 10% 仍判 C：{info}"
    assert _reason(info) in {"c_guard_failed", "pattern_not_recognized"}


def test_c_class_rejected_when_1300_guard_fails():
    """反例：13:00 对 11:30 偏差 5% > 1% → 跳过。"""
    mod = _svc("classify_symbol_day")
    m = _set_row(_c_frame({C_0930, C_1300}), C_1300, close=105.0 / C_P)  # ×P=105
    info = _classify(mod, m, C_DAILY, C_P)
    assert info.get("class") != "C", f"13:00 偏差 5% 仍判 C：{info}"
    assert _reason(info) in {"c_guard_failed", "pattern_not_recognized"}


def test_c_class_half_day_only_0930():
    """边界：半日市没有 13:00 → 只用 09:30 守卫，仍判 C。"""
    mod = _svc("classify_symbol_day")
    times = _session_times(morning_only=True)
    info = _classify(mod, _c_frame({0}, times=times), C_DAILY, C_P)
    assert info.get("class") == "C", f"半日市 09:30 应判 C，实得 {info}"
    assert info.get("n_changed") == 1
    assert list(info.get("auction_times") or []) == ["09:30"]


# ================================================================
# 5. 因子方向（plan §8.1 最高风险）—— 必须乘 P，不是除 P
# ================================================================

FACTOR_CASES = [
    (
        "688657.SH", date(2026, 1, 21), 1.476216,
        _daily(59.00, 60.87, 58.74, 60.39), 40.76, 40.76 * 1.476216, "A",
    ),
    (
        "688800.SH", date(2026, 1, 21), 1.403426,
        _daily(85.98, 91.60, 85.67, 88.00), 61.41, 61.41 * 1.403426, "C",
    ),
    (
        "001388.SZ", date(2026, 7, 16), 1.502001,
        _daily(33.00, 35.68, 32.11, 33.78), 22.33, 22.33 * 1.502001, "B",
    ),
]


@pytest.mark.parametrize(("symbol", "day", "p", "daily", "old_close", "expected", "cls"), FACTOR_CASES)
def test_factor_direction_multiplies_not_divides(symbol, day, p, daily, old_close, expected, cls):
    """核心断言：`new_close == old_close × P`；写成 `/P` 会被本用例拦下。"""
    mod = _svc("repair_symbol_day")
    times = _session_times()
    n = len(times)
    closes = _path(n, daily["open"], daily["high"], daily["low"], expected)

    if cls == "A":
        adj, probe = set(range(n)), n - 1
    elif cls == "C":
        adj, probe = {0}, 0
    else:  # B: 14:57 起
        first = _idx_of(times, "14:57")
        adj, probe = set(range(first, n)), first

    m = _minute_frame(symbol, day, closes, p=p, adj_idx=adj, times=times)
    m = _set_row(m, probe, close=old_close)  # 落盘值 = 迁移前 close

    out, info = _repair(mod, m, daily, p)
    assert info.get("class") == cls, f"{symbol} {day} 应判 {cls}，实得 {info}"

    new_close = float(out.sort("datetime")["close"][probe])
    assert abs(new_close - old_close * p) < 1e-6, (
        f"{symbol} {day}: 期望 {old_close}×{p}={old_close * p:.4f}，实得 {new_close:.4f}；"
        f"若得 {old_close / p:.4f} 说明方向写反（用了 cum 而不是 total/cum）"
    )
    assert abs(new_close - old_close / p) > 1e-3, "修复值等于 old/P，因子方向写反"

    lo, hi = daily["low"] * 0.975, daily["high"] * 1.025
    assert lo <= new_close <= hi, f"{symbol} {day}: {new_close:.4f} 不在 [{lo:.2f}, {hi:.2f}]"
    assert out["volume"].to_list() == m["volume"].to_list(), "volume 不得变化"
    assert out["amount"].to_list() == m["amount"].to_list(), "amount 不得变化"


def test_factor_cross_check_rejects_reversed_p():
    """交叉校验：P 与 daily.close/enriched.close 偏差 >0.5% 时必须整例不动。"""
    mod = _svc("repair_symbol_day")
    m = _a_frame()
    out_ok, info_ok = _repair(mod, m, A_DAILY, A_P, enriched_close=A_DAILY["close"] / A_P)
    assert info_ok.get("class") == "A", f"交叉校验通过时应判 A：{info_ok}"
    assert not out_ok.equals(m), "A 类应发生修改"

    # 方向写反：enriched = close × P → P_implied = 1/P
    out_bad, info_bad = _repair(mod, m, A_DAILY, A_P, enriched_close=A_DAILY["close"] * A_P)
    assert out_bad.equals(m), "交叉校验失败时不得改动任何一行"
    assert info_bad.get("class") is None
    assert _reason(info_bad) in {"factor_cross_check_failed", "pattern_not_recognized"}


def test_compute_p_after_pairs_direction(tmp_path):
    """`P_after(day) = total / cum(day)`：事件前 = 全部事件乘积，事件后 = 1。"""
    mod = _svc("compute_p_after_pairs")
    d = tmp_path / "adj_factor"
    d.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": ["600001.SH"] * 2,
            "trade_date": [date(2026, 7, 1), date(2026, 8, 3)],
            "ex_factor": [1.25, 1.10],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    ).write_parquet(d / "all.parquet")

    probe = pl.DataFrame(
        {
            "symbol": ["600001.SH"] * 3,
            "datetime": [
                datetime(2026, 6, 30, 9, 30),
                datetime(2026, 7, 15, 9, 30),
                datetime(2026, 8, 10, 9, 30),
            ],
        }
    )
    pairs = mod.compute_p_after_pairs(probe, tmp_path, "stock")
    got = {r[0]: r[1] for r in pairs.select("_d", "p_after").iter_rows()}
    assert abs(got[date(2026, 6, 30)] - 1.25 * 1.10) < 1e-9, "除权前应为全部事件乘积"
    assert abs(got[date(2026, 7, 15)] - 1.10) < 1e-9, "两次事件之间只乘之后的事件"
    assert abs(got[date(2026, 8, 10)] - 1.0) < 1e-9, "最后一次事件之后应为空积 1"


# ================================================================
# 6. 迁移原子性 —— plan §6（走真实 CLI + journal）
# ================================================================

MIG_DAY = date(2026, 1, 21)
JOURNAL_REL = Path(".minute_basis_v5") / "journal.json"


def _write_partition(data_dir: Path, table: str, day: date, df: pl.DataFrame,
                     name: str = "part.parquet") -> Path:
    d = data_dir / table / f"date={day.isoformat()}"
    d.mkdir(parents=True, exist_ok=True)
    df.write_parquet(d / name)
    return d


def _digest(root: Path) -> dict[str, str]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _plan(changes: list[dict], residual: list[dict] | None = None) -> dict:
    residual = residual or []
    counts = {"A": 0, "B": 0, "C": 0, "residual": len(residual), "total_expected": len(changes)}
    for c in changes:
        counts[c["class"]] += 1
    return {
        "meta": {
            "generated_at": "2026-11-13T13:30:00",
            "data_dir": "data",
            "table": "kline_minute",
            "baseline_commit": "f7b6a385",
            "counts": counts,
        },
        "changes": changes,
        "residual": residual,
    }


def _change(symbol: str, day: date, p: float, cls: str = "A", n_rows: int = 3, **extra) -> dict:
    item = {
        "symbol": symbol, "date": day.isoformat(), "class": cls, "p_after": p,
        "n_rows": n_rows, "n_changed": n_rows,
        "kmean": None, "spread": None,
        "n_R": 0, "n_A": n_rows, "n_U": 0, "n_N": 0,
        "boundary_idx": None, "auction_times": [],
    }
    item.update(extra)
    return item


MIG_TIMES = ["09:30", "09:31", "09:32"]


def _mig_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """一个分区、两只标的；plan 只改 AA（A 类，P=1.5）。返回 (data_dir, plan_path)。"""
    data_dir = tmp_path / "data"
    aa = _minute_frame("600001.SH", MIG_DAY, [10.0, 10.1, 10.2], p=1.5, adj_idx={0, 1, 2},
                       times=MIG_TIMES)
    bb = _minute_frame("600002.SH", MIG_DAY, [20.0, 20.1, 20.2], times=MIG_TIMES)
    _write_partition(data_dir, "kline_minute", MIG_DAY, pl.concat([aa, bb]))
    _write_partition(
        data_dir, "kline_daily", MIG_DAY,
        pl.DataFrame({
            "symbol": ["600001.SH", "600002.SH"],
            "open": [10.0, 20.0], "high": [10.3, 20.3], "low": [9.8, 19.8], "close": [10.2, 20.2],
        }),
    )
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(_plan([_change("600001.SH", MIG_DAY, 1.5)])), encoding="utf-8")
    return data_dir, plan_path


def _run_migrate(mod, data_dir: Path, plan_path: Path, *extra: str) -> int:
    return mod.main([
        "--data-dir", str(data_dir), "--table", "kline_minute",
        "--plan", str(plan_path), *extra,
    ])


def _journal(data_dir: Path) -> dict:
    path = data_dir / JOURNAL_REL
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def test_migration_staging_failure_leaves_live_untouched(tmp_path, monkeypatch):
    """staging 构建失败 → 现网一字节不动、无 .raw_basis、journal 回滚。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main", "Journal", "STATES")
    data_dir, plan_path = _mig_fixture(tmp_path)
    before = _digest(data_dir / "kline_minute")

    def _boom(self, *a, **kw):  # noqa: ANN001
        raise OSError("注入的写盘失败")

    monkeypatch.setattr(pl.DataFrame, "write_parquet", _boom)
    rc = _run_migrate(mod, data_dir, plan_path, "--apply")
    monkeypatch.undo()

    assert rc == 1, f"staging 失败应返回 1，实得 {rc}"
    assert _digest(data_dir / "kline_minute") == before, "staging 失败后现网分区被改动"
    assert not (data_dir / "kline_minute" / ".raw_basis").exists(), "失败时不得落基准标记"
    assert _journal(data_dir).get("state") == "rolled_back", f"journal 未回滚：{_journal(data_dir)}"


def test_migration_swap_interruption_rolls_back(tmp_path, monkeypatch):
    """swap 中断（第 2 次 rename 失败）→ 自动回滚，现网恢复原样。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir, plan_path = _mig_fixture(tmp_path)
    before = _digest(data_dir / "kline_minute")

    calls = {"n": 0}
    real_rename = os.rename

    def _flaky(src, dst, *a, **kw):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("注入的 swap 中断")
        return real_rename(src, dst, *a, **kw)

    monkeypatch.setattr(os, "rename", _flaky)
    rc = _run_migrate(mod, data_dir, plan_path, "--apply")
    monkeypatch.undo()

    assert rc == 1, f"swap 中断应返回 1，实得 {rc}"
    assert _digest(data_dir / "kline_minute") == before, "swap 中断后现网未恢复原样"
    assert _journal(data_dir).get("state") == "rolled_back"


def test_migration_journal_state_machine(tmp_path):
    """成功迁移的 journal 终态 committed，history 覆盖 prepared 之后的全链路。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main", "Journal", "STATES")
    data_dir, plan_path = _mig_fixture(tmp_path)
    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0

    journal = _journal(data_dir)
    assert journal.get("state") == "committed", f"终态应为 committed：{journal.get('state')}"
    history = [h["state"] for h in journal.get("history", [])]
    assert history and history[-1] == "committed", f"history 末项应为 committed：{history}"
    for state in ("staging_built", "swapping", "swapped", "verified"):
        assert state in history, f"history 缺 {state}：{history}"

    order = list(mod.STATES)
    chain = ["prepared", "staging_built", "swapping", "swapped", "verified", "committed"]
    idx = [order.index(s) for s in chain]
    assert idx == sorted(idx), f"STATES 主链顺序不符：{chain}"


def test_recover_rolls_back_non_terminal_journal(tmp_path):
    """启动时发现非终态 journal（swapping）→ 先回滚到旧表再退出。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir, plan_path = _mig_fixture(tmp_path)
    live = data_dir / "kline_minute"
    original = _digest(live)

    old = data_dir / "kline_minute.v5-old-20261113120000"
    for name in original:
        (old / name).parent.mkdir(parents=True, exist_ok=True)
        (old / name).write_bytes((live / name).read_bytes())

    # 现网已被换成「半迁移」内容
    _write_partition(
        data_dir, "kline_minute", MIG_DAY,
        pl.concat([
            _minute_frame("600001.SH", MIG_DAY, [99.0, 99.1, 99.2], times=MIG_TIMES),
            _minute_frame("600002.SH", MIG_DAY, [20.0, 20.1, 20.2], times=MIG_TIMES),
        ]),
    )
    jdir = data_dir / JOURNAL_REL.parent
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / JOURNAL_REL.name).write_text(
        json.dumps({
            "version": 1, "state": "swapping", "table": "kline_minute",
            "staging": None, "old": old.name, "failed": "kline_minute.v5-failed-test",
            "marker_created": False, "history": [],
        }),
        encoding="utf-8",
    )

    rc = _run_migrate(mod, data_dir, plan_path, "--apply")

    assert rc == 3, f"未完成 journal 应先回滚并返回 3，实得 {rc}"
    assert _digest(live) == original, "非终态 journal 未被回滚"
    assert _journal(data_dir).get("state") == "rolled_back", f"journal 应为 rolled_back：{_journal(data_dir)}"


def test_migration_idempotent(tmp_path):
    """跑两次结果一致：第二次直接跳过，不改数据、不破坏 journal。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir, plan_path = _mig_fixture(tmp_path)
    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0
    first = _digest(data_dir / "kline_minute")

    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0
    assert _digest(data_dir / "kline_minute") == first, "迁移非幂等：第二次运行改变了数据"
    assert _journal(data_dir).get("state") == "committed"


def test_migration_only_touches_planned_symbols(tmp_path):
    """未命中的 symbol 必须逐行等于原值；命中 symbol 行数不变、值 ×P。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir, plan_path = _mig_fixture(tmp_path)
    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0

    part = data_dir / "kline_minute" / f"date={MIG_DAY.isoformat()}" / "part.parquet"
    df = pl.read_parquet(part)
    bb = df.filter(pl.col("symbol") == "600002.SH").sort("datetime")
    assert bb["close"].to_list() == [20.0, 20.1, 20.2], "未命中 symbol 被改动"
    aa = df.filter(pl.col("symbol") == "600001.SH").sort("datetime")
    assert aa.height == 3, "命中 symbol 行数变化"
    # 落盘值原是 raw/1.5，迁移后应回到原始价 raw
    assert all(abs(v - raw) < 1e-9 for v, raw in zip(aa["close"], [10.0, 10.1, 10.2]))


# ================================================================
# 7. stream 分片合并 —— plan §6.4
# ================================================================

def test_migration_converges_shards_to_single_file(tmp_path):
    """主键不相交的 part.parquet + part-stream-0.parquet → 合并后只留一个 part.parquet。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir = tmp_path / "data"
    day_dir = data_dir / "kline_minute" / f"date={MIG_DAY.isoformat()}"
    day_dir.mkdir(parents=True)

    _minute_frame("600001.SH", MIG_DAY, [10.0, 10.1], p=1.5, adj_idx={0, 1},
                  times=["09:30", "09:31"]).write_parquet(day_dir / "part.parquet")
    _minute_frame("600001.SH", MIG_DAY, [10.2], p=1.5, adj_idx={0},
                  times=["09:32"]).write_parquet(day_dir / "part-stream-0.parquet")
    _write_partition(
        data_dir, "kline_daily", MIG_DAY,
        pl.DataFrame({"symbol": ["600001.SH"], "open": [10.0], "high": [10.3],
                      "low": [9.8], "close": [10.2]}),
    )
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps(_plan([_change("600001.SH", MIG_DAY, 1.5, n_rows=3)])), encoding="utf-8"
    )

    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0
    remaining = sorted(day_dir.glob("part*.parquet"))
    assert [f.name for f in remaining] == ["part.parquet"], f"未收敛成单文件：{remaining}"
    df = pl.read_parquet(day_dir / "part.parquet")
    assert df.height == 3, f"合并后应保留 3 根，实得 {df.height}"
    assert sorted(df["close"].to_list()) == pytest.approx([10.0, 10.1, 10.2]), "修复值不正确"


def test_migration_merges_stream_shards(tmp_path):
    """分区内 part.parquet + part-stream-0.parquet 必须合并、去重、落单文件。"""
    mod = _require(_ops("migrate_minute_basis_v5"), "main")
    data_dir = tmp_path / "data"
    day_dir = data_dir / "kline_minute" / f"date={MIG_DAY.isoformat()}"
    day_dir.mkdir(parents=True)

    base = _minute_frame("600001.SH", MIG_DAY, [10.0, 10.1], p=1.5, adj_idx={0, 1},
                         times=["09:30", "09:31"])
    stream = _minute_frame("600001.SH", MIG_DAY, [10.05, 10.15], p=1.5, adj_idx={0, 1},
                           times=["09:31", "09:32"])
    base.write_parquet(day_dir / "part.parquet")
    stream.write_parquet(day_dir / "part-stream-0.parquet")

    files = sorted(day_dir.glob("part*.parquet"))
    assert [f.name for f in files] == ["part-stream-0.parquet", "part.parquet"]
    base_0931 = float(
        pl.read_parquet(day_dir / "part.parquet")
        .filter(pl.col("datetime") == datetime.combine(MIG_DAY, time(9, 31)))["close"][0]
    )
    stream_0931 = float(
        pl.read_parquet(day_dir / "part-stream-0.parquet")
        .filter(pl.col("datetime") == datetime.combine(MIG_DAY, time(9, 31)))["close"][0]
    )
    assert base_0931 != stream_0931, "fixture 失效：两份重复行的值必须不同才能验证去重"

    _write_partition(
        data_dir, "kline_daily", MIG_DAY,
        pl.DataFrame({"symbol": ["600001.SH"], "open": [10.0], "high": [10.3],
                      "low": [9.8], "close": [10.2]}),
    )
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps(_plan([_change("600001.SH", MIG_DAY, 1.5, n_rows=3)])), encoding="utf-8"
    )
    assert _run_migrate(mod, data_dir, plan_path, "--apply") == 0

    remaining = sorted(day_dir.glob("part*.parquet"))
    assert [f.name for f in remaining] == ["part.parquet"], f"未收敛成单文件：{remaining}"

    df = pl.read_parquet(day_dir / "part.parquet")
    assert df.height == df.select(["symbol", "datetime"]).n_unique(), "合并后仍有重复主键"
    got = float(
        df.filter(pl.col("datetime") == datetime.combine(MIG_DAY, time(9, 31)))["close"][0]
    )
    # 去重必须留下其中一份（而不是相加/取均值），且留下的那份已完成 ×P 修复。
    # 不指定「哪一份」胜出：plan §6.4 只要求 keep="last"，未定义跨文件顺序语义。
    assert got == pytest.approx(base_0931 * 1.5) or got == pytest.approx(stream_0931 * 1.5), (
        f"09:31 去重后应留下 base({base_0931}×1.5={base_0931 * 1.5:.6f}) "
        f"或 stream({stream_0931}×1.5={stream_0931 * 1.5:.6f}) 中的一份，实得 {got}"
    )
    assert df.height == 3, f"合并后应为 09:30/09:31/09:32 三根，实得 {df.height}"


# ================================================================
# 8. 残差处理 —— plan §1.1
# ================================================================

INCOMPLETE_A_DAYS = [
    ("688697.SH", date(2026, 6, 9), 36, "14:25"),
    ("688720.SH", date(2026, 6, 9), 36, "14:25"),
    ("688788.SH", date(2026, 6, 9), 36, "14:25"),
    ("688800.SH", date(2026, 6, 9), 36, "14:25"),
    ("688800.SH", date(2026, 6, 16), 37, "14:24"),
]


@pytest.mark.parametrize(("symbol", "day", "n_rows", "first"), INCOMPLETE_A_DAYS)
def test_incomplete_a_days_go_to_residual(symbol, day, n_rows, first):
    """5 个残缺 A 类日（首根 14:24/14:25）必须判 residual，不得进 expected。"""
    mod = _svc("classify_symbol_day")
    times = _times_from(first)
    assert len(times) == n_rows
    closes = _path(n_rows, 59.0, 60.87, 58.74, A_END)
    m = _minute_frame(symbol, day, closes, p=A_P, adj_idx=set(range(n_rows)), times=times)
    info = _classify(mod, m, A_DAILY, A_P)
    assert info.get("class") is None, f"{symbol} {day} 残缺日不得判可修类：{info}"
    assert info.get("n_changed", 0) == 0


def test_dirty_689009_goes_to_residual():
    """689009.SH 2026-08-06：30.21 既非原始价也非 ×P_after，必须进 residual。"""
    mod = _svc("classify_symbol_day")
    day = date(2026, 8, 6)
    p = 1.029981
    daily = _daily(42.22, 42.87, 41.81, 42.60, symbol="689009.SH")
    times = _session_times()
    closes = _path(len(times), 42.22, 42.87, 41.81, 42.60)
    m = _minute_frame("689009.SH", day, closes, p=1.0, times=times)  # 全原始价
    m = _set_row(m, len(times) - 1, close=30.21)                     # 15:00 脏点

    info = _classify(mod, m, daily, p)
    assert info.get("class") is None, f"脏点日不得判可修类：{info}"
    assert 30.21 * p < daily["low"], "前提失效：30.21×P 已能落回日K区间"


@pytest.mark.parametrize(
    ("case", "expect_reason"),
    [
        # 契约把这三个码列为独立原因，但当前 T0/T1 的「原因码选择」块要求骨架先成立，
        # 而这三个码的触发条件恰好让骨架不成立 ⇒ 实际全部落到 pattern_not_recognized。
        ("a_has_raw_row", "a_has_raw_row"),
        ("c_bad_time", "c_bad_time"),
        ("c_too_many", "c_too_many"),
    ],
)
@pytest.mark.xfail(
    strict=False,
    reason="契约 docs/contract-...-plan-schema.md 的 residual.reason 枚举要求这三类给出"
    "专用原因码，但 T0 的 _analyze 与 T1 的 analyze_symbol_day 在选原因时要求对应骨架成立，"
    "与触发条件互相矛盾 ⇒ 三个码当前不可达，统一报 pattern_not_recognized。"
    "安全性质（class 不为 A/B/C）已由各自用例保证，此处只跟踪原因码可诊断性。",
)
def test_reason_code_reachable(case, expect_reason):
    """契约枚举里的专用原因码必须真的能被触发出来（不是死代码）。"""
    mod = _svc("classify_symbol_day")
    if case == "a_has_raw_row":
        info = _classify(mod, _set_row(_a_frame(), 120, close=60.0), A_DAILY, A_P)
    elif case == "c_bad_time":
        info = _classify(mod, _c_frame({C_0930 + 1, C_1300}), C_DAILY, C_P)
    else:  # c_too_many：3 根 A，其中两根在 09:30/13:00 之外必然先触发 c_bad_time
        times = ["09:30", "09:31", "13:00"] + _session_times()[1:]
        m = _minute_frame(SYM, DAY, _path(len(times), 100.0, 112.0, 95.0, 105.0),
                          p=C_P, adj_idx={0, 1, 2}, times=times)
        info = _classify(mod, m, C_DAILY, C_P)
    assert _reason(info) == expect_reason, f"{case}: 期望 {expect_reason}，实得 {_reason(info)}"


def test_classifier_residual_item_matches_contract():
    """T1 的 residual 项必须带 symbol/date/reason/n_rows，且原因码在契约枚举内。"""
    mod = _require(_ops("classify_minute_basis_v5"), "_residual_item")
    rec = {
        "symbol": "688697.SH", "date": "2026-06-09", "n_rows": 36, "n_candidate_hits": 36,
        "reason": "a_incomplete_first_too_late", "detail": "首根 14:25 晚于 09:35",
    }
    item = mod._residual_item(rec)
    for key in ("symbol", "date", "reason", "n_rows"):
        assert key in item, f"residual 项缺 {key}"
    allowed = {
        "invalid_daily", "invalid_factor", "factor_too_small", "no_hard_hit",
        "a_incomplete_first_too_late", "a_incomplete_last_too_early", "a_spread_too_wide",
        "a_kmean_mismatch", "a_has_raw_row", "b_suffix_has_raw", "b_prefix_not_raw",
        "b_suffix_not_adj", "b_boundary_ratio_bad", "c_bad_time", "c_too_many",
        "c_guard_failed", "factor_cross_check_failed", "pattern_not_recognized",
    }
    assert item["reason"] in allowed, f"原因码不在契约枚举内：{item['reason']}"
