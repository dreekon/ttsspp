"""`kline_etf_daily` 只能装 ETF/LOF —— 钉死 2026-10-29 污染事故的防线。

事故经过（2026-10-29 19:47 跑当时的 LGDB 回补脚本时发生）
------------------------------------------------------------
4 个分区（2026-10-20 ~ 10-23）被写进全市场股票数据，行数从 ~2100 涨到 7600+：

  * 5216 行普通股票（如 600519.SH 贵州茅台）；
  * 308 行北交所股票，后缀被写成 `.SH`（维表里是 `.BJ`）。

三个独立缺陷叠加：

  A. **后缀判定顺序错**：`f"{c}.{'SH' if c[0] in '569' else (...)}"`
     —— 920xxx 首位是 "9"，先命中 "569" 分支，北交所全被判成 `.SH`。
  B. **标的来源只信 ext 表**：把已废弃的 `kline_fund_daily_ext` 里 308 只
     误分类股票当成基金，纳入待补清单。
  C. **回报不校验**：取回的第一行就用，没校验代码是否就是请求的那只 ——
     接口回了整个市场，于是全市场帧被写进 ETF 表。

AxData 版对应的防线（2026-11-14 切换后）
----------------------------------------
  A'. 后缀不再由回补脚本拼：AxData 直接返回 `ts_code`，归一唯一入口是
      `plugins.axdata.mapping.to_symbol`（底层 `symbol_codec`）。这里用
      `to_symbol` 钉住 920xxx → `.BJ`，防止有人再写一套前缀判定。
  B'. 标的池**只来自 `instruments_etf` 维表**（`load_universe`），不看代码前缀、
      不看 ext 表 —— ext 表里混入的股票连进池子的机会都没有。
  C'. 落盘白名单 + 表域删除：`write_into` 的 `allowed` 只过滤新行，
      `keep_symbols`（维表）才是删除域。

全部离线（tmp_path + 假维表），不触网、不碰 data/。
"""

from __future__ import annotations

import polars as pl
import pytest

from app.plugins.axdata.mapping import to_symbol
from app.services.axdata_backfill_lof_etf import (
    SCHEMA,
    load_universe,
    write_into,
)

# ── 防线 A'：后缀判定走唯一入口 ─────────────────────────────────


@pytest.mark.parametrize(
    ("vendor_code", "expected"),
    [
        # 北交所：920 段首位是 "9"，必须优先于 "569" 沪市判断
        ("920000.BJ", "920000.BJ"),
        ("920837.BJ", "920837.BJ"),
        ("430047.BJ", "430047.BJ"),
        ("830799.BJ", "830799.BJ"),
        ("870204.BJ", "870204.BJ"),
        # 沪市（含 9 开头的 B 股）
        ("600519.SH", "600519.SH"),
        ("510300.SH", "510300.SH"),
        ("900901.SH", "900901.SH"),
        # 深市
        ("000001.SZ", "000001.SZ"),
        ("159915.SZ", "159915.SZ"),
    ],
)
def test_axdata_ts_code_keeps_exchange_suffix(vendor_code: str, expected: str) -> None:
    """AxData 已带交易所后缀：归一不得改写，尤其 920xxx 不能被判成 .SH。"""
    assert to_symbol(vendor_code) == expected


def test_beijing_suffix_wins_over_nine_prefix() -> None:
    """回归断言：920xxx 不能因首位是 9 被写成 .SH（事故本体）。"""
    for code in ("920000", "920001", "920978", "920992"):
        assert to_symbol(code).endswith(".BJ"), f"{code} 被判成了非 BJ"


# ── 防线 B'：标的池只来自 ETF 维表 ──────────────────────────────


def _write_etf_dim(symbols: list[str], data_dir, asset_type: str = "etf") -> None:
    p = data_dir / "instruments_etf"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": symbols, "asset_type": [asset_type] * len(symbols)}
    ).write_parquet(p / "instruments_etf.parquet")


def test_load_universe_only_returns_etf_rows(tmp_path) -> None:
    """维表里 `asset_type != "etf"` 的行一律不进标的池。"""
    p = tmp_path / "instruments_etf"
    p.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": ["510300.SH", "159915.SZ", "600519.SH"],
            "asset_type": ["etf", "etf", "stock"],
        }
    ).write_parquet(p / "instruments_etf.parquet")

    assert load_universe(tmp_path) == ["159915.SZ", "510300.SH"]


def test_load_universe_empty_when_dim_missing(tmp_path) -> None:
    """维表缺失时直接失败 —— 静默空手会让人误以为「已经补完了」。"""
    with pytest.raises(RuntimeError, match="维表"):
        load_universe(tmp_path)


def test_load_universe_rejects_empty_etf_rows(tmp_path) -> None:
    _write_etf_dim(["600519.SH"], tmp_path, asset_type="stock")

    with pytest.raises(RuntimeError, match="拒绝空跑"):
        load_universe(tmp_path)


# ── 防线 C'：write_into 白名单 + 清除既有污染 ────────────────────


def _rows(symbols: list[str], day: str = "2026-10-23") -> list[dict]:
    return [
        {
            "symbol": s,
            "date": day,
            "open": 1.0,
            "high": 1.0,
            "low": 1.0,
            "close": 1.0,
            "volume": 1.0,
            "amount": 1.0,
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
