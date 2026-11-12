"""AxData `_derive_bps` 生产方契约测试 (审计 P0-1 / 阶段 0 的 0-3)。

为什么单独测这里
----------------
`metrics.bps` 是 `pb_latest` 因子的唯一输入 (`backtest/fundamentals.py`:
`{"pb_latest": {"column": "bps", "price_ratio": True}}`, 因子值 = `close / bps`)。
此前 `_derive_bps` 直接返回 `pb_mrq` 本身, 于是 `pb_latest` 实际输出「元」而不是
「倍」, 排序被股价主导 —— 静默错数。旧测试只覆盖消费方 (`test_fundamental_factors`
手工构造 `{"bps": 4.0}`), 从不经过生产方, 所以这个错误一直没被发现。

三个验收点
----------
1. **真做除法**: `pb_mrq=2.0` + `last_price=20.0` → `bps=10.0` (不是 2.0);
2. **不截断**: 超过单请求上限 (100 码) 时仍覆盖全部标的 (旧实现 `symbols[:100]`);
3. **不造数**: 缺估值或缺行情、`pb_mrq<=0` 的标的留空, 不写 0 也不写 inf。
"""
from __future__ import annotations

import pytest

from app.data_providers.base import ProviderRequestError
from app.plugins.axdata import mapping
from app.plugins.axdata.provider import _VALUATION_BATCH, AxDataProvider


class FakeSnapshotClient:
    """假客户端: 按接口名返回估值/行情快照, 记录每批请求的代码。"""

    def __init__(
        self,
        *,
        pb_by_symbol: dict[str, float],
        price_by_symbol: dict[str, float],
        fail: set[str] | None = None,
    ) -> None:
        self.pb = pb_by_symbol
        self.price = price_by_symbol
        self.fail = fail or set()
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def request_interface(self, name, *, params, fields=None):
        codes = tuple(params["code"])
        self.calls.append((name, codes))
        if name in self.fail:
            raise ProviderRequestError(f"fake failure for {name}")
        source = self.pb if name == "stock_valuations_fuyao" else self.price
        field = "pb_mrq" if name == "stock_valuations_fuyao" else "last_price"
        return [
            {"instrument_id": symbol, field: source[symbol]}
            for symbol in codes
            if symbol in source
        ]


def _provider(client: FakeSnapshotClient) -> AxDataProvider:
    return AxDataProvider(client=client)  # type: ignore[arg-type]


def test_bps_is_price_divided_by_pb_not_pb_itself() -> None:
    """核心断言: bps = 最新价 / pb_mrq。旧实现返回 2.0, 正确值是 10.0。"""
    client = FakeSnapshotClient(
        pb_by_symbol={"600519.SH": 2.0},
        price_by_symbol={"600519.SH": 20.0},
    )
    assert _provider(client)._derive_bps(["600519.SH"]) == {"600519.SH": 10.0}


def test_bps_uses_same_units_as_metrics_bps_for_maotai() -> None:
    """交叉验证: 茅台 pb_mrq≈5.8、股价≈1258 → bps≈217 (不是 5.8)。

    用真实量级而非 2.0/20.0, 防止「碰巧差一个数量级」的写法蒙混过关。
    """
    client = FakeSnapshotClient(
        pb_by_symbol={"600519.SH": 5.8017},
        price_by_symbol={"600519.SH": 1258.62},
    )
    bps = _provider(client)._derive_bps(["600519.SH"])["600519.SH"]
    assert bps == pytest.approx(216.94, abs=0.02)
    # 旧缺陷的特征: 输出会落在 5.8 附近。显式挡一道。
    assert bps > 100


def test_bps_covers_more_than_one_request_batch() -> None:
    """超过 100 码必须分批。旧实现 `symbols[:100]` 只覆盖 1.7% 的标的。"""
    symbols = [f"{i:06d}.SZ" for i in range(1, 251)]
    client = FakeSnapshotClient(
        pb_by_symbol={s: 2.0 for s in symbols},
        price_by_symbol={s: 20.0 for s in symbols},
    )
    result = _provider(client)._derive_bps(symbols)
    assert len(result) == len(symbols)
    assert all(v == pytest.approx(10.0) for v in result.values())
    # 每个接口都按 100 码一批 → 3 批 × 2 接口 = 6 次请求, 且没有超限批次
    assert len(client.calls) == 6
    assert all(len(codes) <= _VALUATION_BATCH for _, codes in client.calls)


def test_bps_skips_symbols_missing_either_snapshot() -> None:
    """只有估值没有行情 / 只有行情没有估值 → 留空, 绝不造 0。"""
    client = FakeSnapshotClient(
        pb_by_symbol={"600519.SH": 2.0, "000001.SZ": 1.5},
        price_by_symbol={"600519.SH": 20.0, "300750.SZ": 200.0},
    )
    result = _provider(client)._derive_bps(["600519.SH", "000001.SZ", "300750.SZ"])
    assert result == {"600519.SH": 10.0}


@pytest.mark.parametrize("bad_pb", [0.0, -1.5, None])
def test_bps_rejects_non_positive_pb(bad_pb) -> None:
    """pb<=0 或缺失时不做除法 (否则 0 除或负净资产会被当成有效因子)。"""
    client = FakeSnapshotClient(
        pb_by_symbol={"600519.SH": bad_pb} if bad_pb is not None else {},
        price_by_symbol={"600519.SH": 20.0},
    )
    assert _provider(client)._derive_bps(["600519.SH"]) == {}


def test_bps_survives_one_interface_failing() -> None:
    """估值端点整体失败时 bps 全空, 但不抛错 (财务同步不能因此整轮失败)。"""
    client = FakeSnapshotClient(
        pb_by_symbol={"600519.SH": 2.0},
        price_by_symbol={"600519.SH": 20.0},
        fail={"stock_valuations_fuyao"},
    )
    assert _provider(client)._derive_bps(["600519.SH"]) == {}


def test_mapping_derive_bps_never_emits_zero_or_inf() -> None:
    """映射层的兜底: 非数值、0、负数一律 None。"""
    assert mapping.derive_bps(2.0, 20.0) == 10.0
    assert mapping.derive_bps(0.0, 20.0) is None
    assert mapping.derive_bps(-2.0, 20.0) is None
    assert mapping.derive_bps(2.0, 0.0) is None
    assert mapping.derive_bps(None, 20.0) is None
    assert mapping.derive_bps(2.0, None) is None
    assert mapping.derive_bps("abc", 20.0) is None
