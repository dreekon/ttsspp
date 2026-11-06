"""`kline_etf_daily` 只能装 ETF/LOF —— 钉死 2026-10-29 污染事故的三道防线。

事故经过（2026-10-29 19:47 跑 `lgdb_backfill_lof_etf.py` 时发生）
--------------------------------------------------------------------
4 个分区（2026-10-20 ~ 10-23）被写进全市场股票数据，行数从 ~2100 涨到 7600+：

  * 5216 行普通股票（如 600519.SH 贵州茅台）；
  * 308 行北交所股票，后缀被写成 `.SH`（维表里是 `.BJ`）。

三个独立缺陷叠加：

  A. **后缀判定顺序错**：`f"{c}.{'SH' if c[0] in '569' else (...)}"`
     —— 920xxx 首位是 "9"，先命中 "569" 分支，北交所全被判成 `.SH`。
  B. **标的来源只信 ext 表**：`symbols_from_ext` 把已废弃的
     `kline_fund_daily_ext` 里 308 只误分类股票当成基金，纳入待补清单。
  C. **LGDB 回报不校验**：`fetch_day` 取 `d[0]` 就用，没校验回报的裸码
     是否就是请求的那只 —— 该接口会回整个市场，于是全市场帧被写进 ETF 表。

本测试对应三道防线，全部离线（tmp_path + 假 provider），不触网、不碰 data/。
"""

from __future__ import annotations

import polars as pl
import pytest

from app.services.lgdb_backfill_lof_etf import (
    SCHEMA,
    bare_code_to_symbol,
    symbols_from_ext,
    write_into,
)

# ── 防线 A：后缀判定 ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("bare", "expected"),
    [
        # 北交所：920 段首位是 "9"，必须优先于 "569" 沪市判断
        ("920000", "920000.BJ"),
        ("920837", "920837.BJ"),
        ("430047", "430047.BJ"),
        ("830799", "830799.BJ"),
        ("870204", "870204.BJ"),
        ("889999", "889999.BJ"),
        # 沪市（含 9 开头的 B 股）
        ("600519", "600519.SH"),
        ("688981", "688981.SH"),
        ("510300", "510300.SH"),
        ("501225", "501225.SH"),
        ("900901", "900901.SH"),
        # 深市
        ("000001", "000001.SZ"),
        ("159915", "159915.SZ"),
        ("160723", "160723.SZ"),
    ],
)
def test_bare_code_to_symbol_suffix(bare: str, expected: str) -> None:
    """裸码 → symbol：北交所后缀绝不能被 "569" 分支抢走。"""
    assert bare_code_to_symbol(bare) == expected


def test_beijing_suffix_wins_over_nine_prefix() -> None:
    """回归断言：920xxx 不能因首位是 9 被写成 .SH（事故本体）。"""
    for code in ("920000", "920001", "920978", "920992"):
        assert bare_code_to_symbol(code).endswith(".BJ"), f"{code} 被判成了非 BJ"


# ── 防线 B：标的来源以 ETF 维表为准 ──────────────────────────────


def _write_ext(tmp: pl.DataFrame, data_dir, table="kline_etf_daily_ext") -> None:
    part = data_dir / table / "date=2026-10-23"
    part.mkdir(parents=True, exist_ok=True)
    tmp.write_parquet(part / "part.parquet")


def _write_etf_dim(symbols: list[str], data_dir) -> None:
    p = data_dir / "instruments_etf"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols, "name": ["x"] * len(symbols)}).write_parquet(
        p / "instruments_etf.parquet"
    )


def test_symbols_from_ext_drops_non_etf(tmp_path) -> None:
    """ext 表里混入的股票必须被剔除（事故里的 308 只 920xxx）。"""
    _write_ext(
        pl.DataFrame({"symbol": ["510300.SH", "159915.SZ", "920000.BJ", "600519.SH"]}),
        tmp_path,
    )
    _write_etf_dim(["510300.SH", "159915.SZ"], tmp_path)

    got = symbols_from_ext(tmp_path, "kline_etf_daily_ext")
    assert got == ["159915.SZ", "510300.SH"]
    assert "920000.BJ" not in got
    assert "600519.SH" not in got


def test_symbols_from_ext_empty_when_dim_missing(tmp_path) -> None:
    """维表缺失时宁可空手而归，也不要把 ext 的可疑标的当 ETF 写库。"""
    _write_ext(pl.DataFrame({"symbol": ["920000.BJ", "600519.SH"]}), tmp_path)
    assert symbols_from_ext(tmp_path, "kline_etf_daily_ext") == []


# ── 防线 C：write_into 白名单 + 清除既有污染 ────────────────────


def _rows(symbols: list[str], day: str = "2026-10-23") -> list[dict]:
    return [
        {
            "date": day,
            "symbol": s,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
            "amount": 1.0,
        }
        for s in []
    ] or [
        {
            "date": day,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
            "amount": 1.0,
            "symbol": s,
        }
        for s in symbols
    ]


def test_write_into_filters_non_allowed(tmp_path) -> None:
    """allowed 白名单之外的行一行都不许落盘。"""
    by_day = {"2026-10-23": _rows(["510300.SH", "600519.SH", "920000.SH"])}
    write_into(tmp_path, "kline_etf_daily", by_day, dry_run=False,
               allowed=["510300.SH"])

    df = pl.read_parquet(
        tmp_path / "kline_etf_daily" / "date=2026-10-23" / "part.parquet"
    )
    assert df["symbol"].to_list() == ["510300.SH"]


def test_write_into_purges_existing_pollution(tmp_path) -> None:
    """既有分区里已存在**表域外**的行要清掉 —— 否则污染永久留存。

    删除域由 `keep_symbols`（维表）决定，不是本次的 `allowed`（待补清单）：
    - 600519.SH / 920000.SH → 不在维表 → 污染 → 清
    - 508001.SH（REIT）     → 在维表   → 合法 → 留（2026-11-04 丢的就是它）
    """
    target = tmp_path / "kline_etf_daily" / "date=2026-10-23"
    target.mkdir(parents=True)
    polluted = pl.DataFrame(
        _rows(["510300.SH", "600519.SH", "920000.SH", "508001.SH"])
    ).select(
        list(SCHEMA.keys())
    ).cast(SCHEMA)
    polluted.write_parquet(target / "part.parquet")

    write_into(
        tmp_path, "kline_etf_daily",
        {"2026-10-23": _rows(["510300.SH"])},
        dry_run=False,
        allowed=["510300.SH"],
        keep_symbols=["510300.SH", "508001.SH"],
    )

    df = pl.read_parquet(target / "part.parquet")
    assert df["symbol"].to_list() == ["508001.SH", "510300.SH"], (
        "股票污染应被清除, 维表内的 REIT 必须保留"
    )


def test_write_into_without_allowed_keeps_rows(tmp_path) -> None:
    """不传 allowed 时保持原语义（不误伤其它调用方）。"""
    write_into(tmp_path, "kline_etf_daily", {"2026-10-23": _rows(["a.SH", "b.SZ"])},
               dry_run=False)
    df = pl.read_parquet(
        tmp_path / "kline_etf_daily" / "date=2026-10-23" / "part.parquet"
    )
    assert df.height == 2


# ── 生产数据守卫：可选执行，只在仓库有 data/ 时跑 ──────────────


def test_repo_etf_daily_partitions_have_no_stock_rows() -> None:
    """仓库真实 data/kline_etf_daily 的近期分区不得混入股票。

    这条是**结果守卫**：即使上面三道防线都失效，只要污染落盘就会变红。
    只扫近 30 个分区（成本可控），并用 `>5000 行` 作为快速判据 —— 正常
    分区上限约等于 ETF 维表规模（~2300），超过即为污染。
    """
    from pathlib import Path

    repo_data = Path(__file__).resolve().parents[2] / "data"
    etf_dir = repo_data / "kline_etf_daily"
    if not etf_dir.exists():
        pytest.skip(f"仓库无 {etf_dir}，跳过生产数据守卫")

    parts = sorted(p for p in etf_dir.glob("date=*") if p.is_dir())[-30:]
    offenders: list[tuple[str, int]] = []
    for part in parts:
        parquet = part / "part.parquet"
        if not parquet.exists():
            continue
        rows = pl.scan_parquet(parquet).select(pl.len()).collect().item()
        if rows > 5000:
            offenders.append((part.name[5:], rows))

    assert offenders == [], (
        "kline_etf_daily 近期分区行数异常（>5000），疑似混入股票数据："
        f"{offenders[:5]}"
    )
