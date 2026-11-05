"""裸 6 位代码 → symbol 的**单一入口**（`app.services.symbol_codec`）。

背景：成交/持仓是裸 6 位代码，`kline_daily` / `kline_etf_daily` / `instruments*`
存的是带后缀 symbol。这条转换过去在至少 10 处各写一遍，分叉造成的真实事故：

  * 2026-10-29：`kline_etf_daily` 4 个分区被写进全市场帧，其中 308 只北交所
    `920xxx` 后缀被写成 `.SH` —— 起因就是「569 沪市」判在北交所之前；
  * `dragon_tiger.derive_thscode` 漏 920 段 → 北交所券商上榜记录被静默丢弃；
  * `ext_data.normalize_symbol` 只查股票维表、回退规则写死「6→SH 其余→SZ」
    → 沪市基金（50x/58x）被写成 `.SZ`。

本测试钉死三件事：
  1. 纯规则判据（维表缺失时的兜底）与维表口径完全一致；
  2. 维表优先：两张维表命中即确定，`asset_type` 也来自同一张表；
  3. 所有调用方走同一入口后，历史分叉点不再复现。

全程离线（tmp_path 造假维表 + 真维表只读比对），不触网。
"""

from __future__ import annotations

import types
import unittest.mock
from pathlib import Path

import polars as pl
import pytest

from app.services.symbol_codec import (
    SymbolCodec,
    bare_code,
    build_code_lookup,
    codec_for,
    data_dir_from_repo,
    exchange_of,
    external_vendor_code,
    symbol_from_bare,
)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


# ── 1. 纯规则：北交所必须最先判 ───────────────────────────────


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
        ("501211", "501211.SH"),
        ("588000", "588000.SH"),
        ("900901", "900901.SH"),
        # 深市
        ("000001", "000001.SZ"),
        ("159915", "159915.SZ"),
        ("160723", "160723.SZ"),
        ("300750", "300750.SZ"),
        ("200011", "200011.SZ"),
    ],
)
def test_symbol_from_bare_suffix(bare: str, expected: str) -> None:
    assert symbol_from_bare(bare) == expected


@pytest.mark.parametrize("bad", [None, "", "60051", "6005190", "abc123", "6005A9"])
def test_symbol_from_bare_rejects_non_code(bad) -> None:
    """判不了就返回 None，绝不瞎猜一个后缀。"""
    assert symbol_from_bare(bad) is None


def test_symbol_from_bare_accepts_already_suffixed() -> None:
    """调用方混传带后缀 symbol 时不能被二次拼接。"""
    assert symbol_from_bare("600519.SH") == "600519.SH"
    assert symbol_from_bare("sh600519") == "600519.SH"


def test_bare_code_and_exchange_of() -> None:
    assert bare_code("600519.SH") == "600519"
    assert bare_code("sh600519") == "600519"
    assert bare_code("600519") == "600519"
    assert exchange_of("600519.SH") == "SH"
    assert exchange_of("600519") is None


# ── 2. 维表优先 + asset_type 同源 ─────────────────────────────


def _write_dim(root: Path, sub: str, rows: list[tuple[str, str]]) -> None:
    d = root / sub
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"code": [r[0] for r in rows], "symbol": [r[1] for r in rows]}, schema={"code": pl.Utf8, "symbol": pl.Utf8}
    ).write_parquet(d / f"{sub}.parquet")


@pytest.fixture()
def fake_data(tmp_path: Path) -> Path:
    _write_dim(tmp_path, "instruments", [("600519", "600519.SH"), ("920178", "920178.BJ")])
    # 维表把一只几乎不可能按码段规则猜对的代码标成 ETF
    _write_dim(tmp_path, "instruments_etf", [("501211", "501211.SH"), ("999999", "999999.SH")])
    return tmp_path


def test_resolve_prefers_dim_table(fake_data: Path) -> None:
    cx = SymbolCodec(fake_data)
    assert cx.resolve("999999") == "999999.SH"        # 规则会给 .SZ，维表优先
    assert cx.asset_type("999999") == "etf"
    assert cx.asset_type("999999.SH") == "etf"        # 带后缀也能判
    assert cx.asset_type("600519") == "stock"
    assert cx.asset_type("920178") == "stock"


def test_resolve_falls_back_to_rule_when_absent(fake_data: Path) -> None:
    cx = SymbolCodec(fake_data)
    # 维表里没有的新上市标的 → 规则兜底
    assert cx.resolve("301999") == "301999.SZ"
    assert cx.asset_type("301999") is None   # 查不到就是 None，不冒充 stock
    assert cx.in_dim("301999") is False
    assert cx.in_dim("600519") is True


def test_require_raises_instead_of_guessing(fake_data: Path) -> None:
    cx = SymbolCodec(fake_data)
    with pytest.raises(ValueError):
        cx.require("not-a-code")


def test_resolve_many_omits_unresolvable(fake_data: Path) -> None:
    out = SymbolCodec(fake_data).resolve_many(["600519", "999999", "bad"])
    assert out == {"600519": "600519.SH", "999999": "999999.SH"}


def test_codec_for_repo() -> None:
    class _Repo:
        class store:  # noqa: N801 - 复刻 DataStore 结构
            data_dir = "/tmp/nonexistent-data"

    class _MockRepo:
        """MagicMock 形态：`store.data_dir` 不是路径（曾让仓库根长出
        `backend/MagicMock/mock.app.state.repo.store.data_dir/` 垃圾目录）。"""
        store = types.SimpleNamespace(data_dir=unittest.mock.MagicMock())

    assert codec_for(_Repo()).resolve("600519") == "600519.SH"
    assert codec_for(_MockRepo()) is None
    assert data_dir_from_repo(_MockRepo()) is None
    assert codec_for(None) is None


def test_build_code_lookup_merges_both_tables(fake_data: Path) -> None:
    lookup = build_code_lookup(fake_data)
    assert lookup["600519"] == "600519.SH"
    assert lookup["501211"] == "501211.SH"


# ── 3. 历史分叉点：走同一入口后不再复现 ───────────────────────


def test_dragon_tiger_keeps_beijing_listings() -> None:
    """修复前 920xxx 返回 None，北交所券商上榜记录被 `normalize_stock_items` 丢弃。"""
    from app.services.dragon_tiger import derive_thscode

    assert derive_thscode("920178") == "920178.BJ"
    assert derive_thscode("430047") == "430047.BJ"
    assert derive_thscode("002731") == "002731.SZ"
    assert derive_thscode("900901") == "900901.SH"
    assert derive_thscode("002731.SZ") == "002731.SZ"
    assert derive_thscode(None) is None
    assert derive_thscode("abc") is None


def test_s10_momentum_symbol_matches_codec() -> None:
    from app.services.s10_momentum import _symbol_of

    for code in ("501211", "588000", "159915", "920178", "160723"):
        assert _symbol_of(code) == symbol_from_bare(code)


def test_ext_data_normalize_symbol_handles_etf(tmp_path: Path) -> None:
    """修复前：ETF/LOF 裸码在股票维表里查不到 → 落进「6→SH 其余→SZ」分支。"""
    from app.services.ext_data import normalize_symbol

    series = pl.Series(["501211", "588000", "159915", "920837", "600519"])
    # 只给股票维表 lookup（旧调用方式）也不能把 ETF 判错
    got = normalize_symbol(series, {"600519": "600519.SH"}).to_list()
    assert got == ["501211.SH", "588000.SH", "159915.SZ", "920837.BJ", "600519.SH"]
    # 已有后缀原样保留
    assert normalize_symbol(pl.Series(["000001.SZ"])).to_list() == ["000001.SZ"]


def test_external_vendor_code() -> None:
    """gtimg/通达信取行情用的前缀，不是存储 symbol。"""
    assert external_vendor_code("920178") == "bj920178"
    assert external_vendor_code("600519") == "sh600519"
    assert external_vendor_code("900901") == "sh900901"
    assert external_vendor_code("159915") == "sz159915"
    assert external_vendor_code("600519.SH") == "sh600519"
    assert external_vendor_code("bad") is None


# ── 4. 与生产维表全量对账（只读；数据目录缺失则跳过）─────────


@pytest.mark.parametrize("sub", ["instruments", "instruments_etf"])
def test_rule_matches_dimension_table(sub: str) -> None:
    """纯规则必须在维表全量上零不符 —— 否则规则兜底会写出第二种口径。"""
    path = DATA_DIR / sub / f"{sub}.parquet"
    if not path.exists():
        pytest.skip(f"{path} 不存在")
    df = pl.read_parquet(path, columns=["code", "symbol"])
    bad = [
        (c, s, symbol_from_bare(c))
        for c, s in zip(df["code"].to_list(), df["symbol"].to_list())
        if symbol_from_bare(c) != s
    ]
    assert bad == [], f"{sub} 有 {len(bad)} 只与规则不符，样例 {bad[:5]}"
