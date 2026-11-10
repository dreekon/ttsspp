"""gtimg mkline 成交量口径 (2026-11-08)。

回归背景: `fetch_mkline_ohlc` 曾直接取 `bar[5]` 当「手」, 但 gtimg mkline
对 688/689 科创板返回的是**股**。结果 2026-10-16 起科创板分钟量被放大 100 倍
(688001 全天 8,630,559 而日K 为 86,305 手), 而同分区其它板块正常。

对账依据 (2026-11-08, 2026-11-06 收盘全天量 vs kline_daily):
    688001 / 688698 / 689009  → mkline / 日K = 100
    600519 / 000001 / 300750 / 301097 / 603629 / 605128 → 1
    510300 / 159915 / 588000 / 501050 等 ETF → 1
"""
from __future__ import annotations

import pytest

from app.services import gtimg_minute


def _fake_payload(gt: str, volumes: list[float]) -> dict:
    """构造 mkline 响应: [datetime, open, close, high, low, volume, {}, chg]。"""
    bars = [
        [f"2026110609{30 + i:02d}", 10.0, 10.0, 10.0, 10.0, vol, {}, 0.0]
        for i, vol in enumerate(volumes)
    ]
    return {"code": 0, "data": {gt: {"m1": bars}}}


@pytest.mark.parametrize(
    ("symbol", "volumes", "expected"),
    [
        ("688001.SH", [100000.0, 50000.0], [1000.0, 500.0]),
        ("689009.SH", [200000.0, 0.0], [2000.0, 0.0]),
    ],
)
def test_star_market_mkline_volume_converted_shares_to_lots(
    monkeypatch, symbol, volumes, expected,
):
    """科创板 mkline 是股 → 落库前必须 ÷100 转手。"""
    gt = gtimg_minute.tsp_symbol_to_gtimg(symbol)
    monkeypatch.setattr(
        gtimg_minute, "_get_json",
        lambda url, params=None: _fake_payload(gt, volumes)
        if url == gtimg_minute._MKLINE_URL else None,
    )

    rows = gtimg_minute.fetch_mkline_ohlc(symbol)

    assert rows is not None
    assert [row["volume"] for row in rows] == expected


@pytest.mark.parametrize("symbol", ["600519.SH", "000001.SZ", "300750.SZ", "603629.SH"])
def test_other_boards_mkline_volume_kept_as_lots(monkeypatch, symbol):
    """非科创板 mkline 已是手, 不得再除 100。"""
    gt = gtimg_minute.tsp_symbol_to_gtimg(symbol)
    monkeypatch.setattr(
        gtimg_minute, "_get_json",
        lambda url, params=None: _fake_payload(gt, [1234.0])
        if url == gtimg_minute._MKLINE_URL else None,
    )

    rows = gtimg_minute.fetch_mkline_ohlc(symbol)

    assert rows is not None
    assert rows[0]["volume"] == 1234.0


def test_minute_amount_merge_keeps_lot_contract(monkeypatch):
    """额差分合并不得改动 volume 口径 (仍为手)。"""
    gt = gtimg_minute.tsp_symbol_to_gtimg("688001.SH")
    monkeypatch.setattr(
        gtimg_minute, "_get_json",
        lambda url, params=None: _fake_payload(gt, [100000.0])
        if url == gtimg_minute._MKLINE_URL else None,
    )
    monkeypatch.setattr(
        gtimg_minute, "fetch_minute_amounts",
        lambda symbol: {"2026-11-06 09:30:00": 1_000_000.0},
    )

    rows = gtimg_minute.fetch_minute_bars_with_amount("688001.SH")

    assert rows is not None
    assert rows[0]["volume"] == 1000.0
    assert rows[0]["amount"] == 1_000_000.0


def _fake_minute_payload(gt: str, rows: list[str], day: str = "20261110") -> dict:
    """构造 minute/query 响应: ["HHMM close 累计量 累计额"]。"""
    return {
        "code": 0,
        "data": {gt: {"data": {"date": day, "data": rows}}},
    }


def test_minute_amount_cumulative_rollback_is_zero_not_full_day(monkeypatch):
    """累计额回退时该分钟额记 0, 不得把整日累计额当单分钟额 (2026-11-10 事故)。

    实测样本 562970.SH @ 2026-11-10:
        11:29 累计 32,554,930.30 → 11:30 累计 32,554,913.00 (回退 17.3 元)
    旧实现把回退当跨日重置, 11:30 那根额 = 32,554,913, 日K 金额放大两个数量级。
    """
    gt = gtimg_minute.tsp_symbol_to_gtimg("562970.SH")
    monkeypatch.setattr(
        gtimg_minute, "_get_json",
        lambda url, params=None: _fake_minute_payload(gt, [
            "1128 1.100 100 1000000.00",
            "1129 1.100 200 32554930.30",
            "1130 1.100 200 32554913.00",   # 末位回退
        ]),
    )

    amounts = gtimg_minute.fetch_minute_amounts("562970.SH")

    assert amounts is not None
    assert amounts["2026-11-10 11:29:00"] == pytest.approx(31_554_930.30)
    assert amounts["2026-11-10 11:30:00"] == 0.0, "回退分钟不得落整日累计额"


def test_minute_amount_cumulative_rollback_resets_baseline(monkeypatch):
    """回退后以新累计值为基准继续差分, 误差不得累积到后续分钟。"""
    gt = gtimg_minute.tsp_symbol_to_gtimg("562970.SH")
    monkeypatch.setattr(
        gtimg_minute, "_get_json",
        lambda url, params=None: _fake_minute_payload(gt, [
            "1129 1.100 200 32554930.30",
            "1130 1.100 200 32554913.00",   # 回退 → 记 0, 基准 32,554,913
            "1301 1.100 260 32555513.00",   # 比新基准多 600
        ]),
    )

    amounts = gtimg_minute.fetch_minute_amounts("562970.SH")

    assert amounts is not None
    assert amounts["2026-11-10 11:30:00"] == 0.0
    assert amounts["2026-11-10 13:01:00"] == pytest.approx(600.0)
