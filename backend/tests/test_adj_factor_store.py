"""`adj_factor_etf` 单写者契约（阶段 0 的 0-5 / 审核 P0-4）。

三个写者各写各的列宽和去重方向，导致同一个 (symbol, trade_date) 的取值取决于
**谁最后跑**。这里的断言全部围绕「结果与执行顺序无关」和「窄写者不得删列」：

1. 去重方向 —— `prefer` 之外，来源信任序说了算；两种到达顺序结果逐行相同；
2. 不窄化 —— 3 列输入写盘后，存量明细列与 `source` 必须还在；
3. 守卫 —— 非 owner 写入被拒，匿名写入同样被拒。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import adj_factor_store as store
from app.services.schema_registry import TABLES, owner_of

ETF = "510300.SH"
D = date(2026, 7, 15)


def _rows(*, symbol=ETF, td=D, ex_factor=1.5, source=None, **detail) -> pl.DataFrame:
    row = {"symbol": symbol, "trade_date": td, "ex_factor": ex_factor, "source": source}
    row.update(detail)
    return pl.DataFrame([row])


# ── 去重方向：与执行顺序无关 ─────────────────────────────────────────


def test_provider_beats_derived_regardless_of_arrival_order():
    """provider 值永远赢，即使 derived 后到。

    旧实现 keep="last" 下 derived 后到会盖掉 provider 值 —— 这正是审核说的
    「同一个文件，谁最后跑谁说话」。
    """
    provider = _rows(ex_factor=1.5, source="provider")
    derived = _rows(ex_factor=9.9, source="derived")

    provider_first = store.merge(provider, derived, prefer="new")
    derived_first = store.merge(derived, provider, prefer="new")

    assert provider_first["ex_factor"][0] == 1.5
    assert derived_first["ex_factor"][0] == 1.5
    assert provider_first["source"][0] == "provider"


def test_same_source_conflict_follows_prefer():
    """同信任级才轮到 prefer：provider 侧重跑取新值，推导侧补缺口留旧值。"""
    old = _rows(ex_factor=1.5, source="provider")
    new = _rows(ex_factor=1.6, source="provider")
    assert store.merge(old, new, prefer="new")["ex_factor"][0] == 1.6
    assert store.merge(old, new, prefer="existing")["ex_factor"][0] == 1.5


def test_two_writers_produce_identical_output_in_both_orders():
    """核心验收判据：两个写者的写入顺序交换后，盘上内容必须一致。

    用真实的三写者形状造数（provider 带明细 8 列 / derived 带 source 4 列 /
    lgdb 采集 3 列），两两交换顺序，断言合并结果逐行相同。
    """
    provider = pl.DataFrame([{
        "symbol": ETF, "trade_date": D, "ex_factor": 1.5,
        "dividend": 0.12, "bonus": 0.0, "allot": 0.0,
        "allot_price": 0.0, "prev_close": 4.0,
    }])
    derived = _rows(ex_factor=9.9, source="derived")
    lgdb = _rows(symbol="159915.SZ", ex_factor=3.0)  # 无 source → 视为 provider

    forward = store.merge(store.merge(provider, derived), lgdb)
    backward = store.merge(store.merge(lgdb, derived), provider)

    cols = ["symbol", "trade_date", "ex_factor", "source"]
    assert forward.select(cols).sort("symbol").equals(
        backward.select(cols).sort("symbol")
    )


def test_unknown_source_is_least_trusted():
    """陌生 source 不许盖掉 provider 值（宁可能被覆盖，不可反向污染）。"""
    provider = _rows(ex_factor=1.5, source="provider")
    mystery = _rows(ex_factor=7.7, source="some_future_source")
    assert store.merge(provider, mystery)["ex_factor"][0] == 1.5


# ── 不窄化：3 列写者不得删明细列 ─────────────────────────────────────


def test_three_column_writer_preserves_existing_detail_columns():
    """0-5 的实际缺陷：采集脚本按 3 列取存量，一次写盘把 5 个明细列删光。

    2026-11-06 19:46 盘上文件正是这样变成 3 列的。
    """
    existing = pl.DataFrame([{
        "symbol": ETF, "trade_date": D, "ex_factor": 1.5,
        "dividend": 0.12, "bonus": 0.05, "allot": 0.0,
        "allot_price": 0.0, "prev_close": 4.0, "source": "provider",
    }])
    narrow = _rows(symbol="159915.SZ", ex_factor=3.0)  # 采集脚本的形状：3 列

    merged = store.merge(existing, narrow)

    assert set(store.ADJ_DETAIL_COLS) <= set(merged.columns)
    assert "source" in merged.columns
    # 老行的明细值必须原样保留
    old = merged.filter(pl.col("symbol") == ETF)
    assert old["dividend"][0] == 0.12
    assert old["prev_close"][0] == 4.0


def test_align_fills_missing_columns_without_dropping_extras():
    frame = pl.DataFrame([{"symbol": ETF, "trade_date": D, "ex_factor": 1.5,
                           "repair_source": "manual"}])
    out = store.align(frame)
    assert out.columns[:3] == list(store.ADJ_BASE_COLS)
    assert "repair_source" in out.columns  # 额外列保留在末尾
    assert out["dividend"][0] is None


def test_align_empty_frame_keeps_zero_rows():
    out = store.align(pl.DataFrame())
    assert out.height == 0
    assert out.columns == list(store._DTYPES)


# ── 写盘与守卫 ───────────────────────────────────────────────────────


def test_write_persists_merged_frame(tmp_path):
    path = tmp_path / "adj_factor_etf" / "all.parquet"
    merged, added, changed = store.write(
        path, _rows(ex_factor=1.5), writer="etf_adj_factor_derive",
    )
    assert added == 1
    assert changed == [ETF]
    assert pl.read_parquet(path).height == 1
    # 再写一条已存在的键、值不变 → 不算新增、不算变化
    _, added2, changed2 = store.write(
        path, _rows(ex_factor=1.5), writer="etf_adj_factor_derive",
    )
    assert added2 == 0
    assert changed2 == []


def test_write_rejects_non_owner(tmp_path):
    path = tmp_path / "adj_factor_etf" / "all.parquet"
    owner = owner_of("adj_factor_etf")
    assert owner == "etf_adj_factor_derive"
    with pytest.raises(Exception) as exc:
        store.write(path, _rows(), writer="kline_sync")
    assert owner in str(exc.value)
    assert not path.exists()  # 守卫先于写盘


def test_write_rejects_anonymous_writer(tmp_path):
    """匿名写入不能被当成 owner —— 否则新写入口忘传 writer 就绕过守卫。"""
    with pytest.raises(Exception):
        store.write(tmp_path / "adj_factor_etf" / "all.parquet", _rows(), writer=None)


def test_write_to_non_canonical_path_is_allowed(tmp_path):
    """路径推断不到 canonical 表时放行（临时/测试目录不受单写者约束）。"""
    path = tmp_path / "scratch" / "all.parquet"
    store.write(path, _rows(), writer="anything")
    assert path.exists()


# ── 与既有实现的契约一致性 ───────────────────────────────────────────


def test_detail_cols_match_kline_sync():
    """`kline_sync.ADJ_DETAIL_COLS` 是上游文件，本模块不能 import 它（会拉进
    httpx/pydantic），只能各存一份。这份测试守住两边不许漂移。
    """
    from app.services.kline_sync import ADJ_DETAIL_COLS as upstream

    assert tuple(upstream) == store.ADJ_DETAIL_COLS


def test_table_for_path_matches_repository():
    """本模块的路径推断必须与 repository 的权威实现同结论。"""
    from app.tickflow.repository import canonical_table_for_path

    for p in (
        "/x/data/adj_factor_etf/all.parquet",
        "/x/data/adj_factor/all.parquet",
        "/x/data/kline_daily/date=2026-01-01/part.parquet",
        "/x/data/scratch/all.parquet",
    ):
        assert store._table_for_path(p) == canonical_table_for_path(p)


def test_etf_schema_declares_source_column():
    """盘上文件当前缺 `source`（3 列），但契约要求 4 列 —— 修复后写盘必须补回。"""
    assert "source" in TABLES["adj_factor_etf"].names


def test_only_adj_factor_store_writes_the_etf_table():
    """结构守卫：除 `adj_factor_store` 外，任何模块不得直接写 `adj_factor_etf`。

    审核 P0-4 的深层问题不是「两个写者去重方向相反」，而是**守卫看不出有两个
    写者** —— 两者都声明 owner 身份，校验自然都过。现在写实现只剩一份，
    这里直接扫源码：再出现绕过 `adj_factor_store.write` 的直写就转红。

    允许的例外只有两类：本模块自身，以及读取后另存（测试夹具 / 备份工具）。
    """
    import re

    backend = Path(__file__).resolve().parents[1]
    repo = backend.parent
    pattern = re.compile(
        r"(?:write_parquet|write_ipc|sink_parquet)\s*\([^)]*"
        r"|adj_factor_etf[^\n]*\.write_parquet"
    )
    offenders: list[str] = []
    for base in (backend / "app", repo / "scripts"):
        for path in base.rglob("*.py"):
            if path.name == "adj_factor_store.py":
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "adj_factor_etf" not in text:
                continue
            for line in text.splitlines():
                if not re.search(r"write_parquet|sink_parquet", line):
                    continue
                # 只关心指向 adj_factor_etf 的写；同一行/邻行带该表名才算
                window = text[max(0, text.find(line) - 400): text.find(line) + 400]
                if "adj_factor_etf" in window:
                    offenders.append(f"{path.relative_to(repo)}: {line.strip()}")
    assert not offenders, "发现绕过 adj_factor_store 的直写:\n" + "\n".join(offenders)
