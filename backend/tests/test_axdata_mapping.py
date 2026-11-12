"""AxData 口径映射层契约测试 (纯函数, 无网络无 IO)。

每个用例都对一条**实测校准项**, 因为这类错误不会抛异常, 只会安静地把数字变错:
- C-1 单位: `amount` = 元 (不是千元), `vol` = 手, `pct_chg` = 百分数;
- C-2 代码: 北交所裸码优先 (源端会把 920xxx 标成 .SH), 指数码段沿用源端后缀;
- C-3 时间: `minute_time` 不含日期, 必须按北京墙钟拼成 naive datetime。
"""
from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl
import pytest

from app.plugins.axdata import mapping

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"


def _rows(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


# ---------------------------------------------------------------- to_symbol
@pytest.mark.parametrize(
    ("vendor", "expected"),
    [
        # T-02 强制用例: 源端把北交所标成 .SH, 规则必须覆盖它 (2026-10-29 事故)
        ("920085.SH", "920085.BJ"),
        ("920109.SH", "920109.BJ"),
        ("920000.BJ", "920000.BJ"),
        ("430047.BJ", "430047.BJ"),
        ("830799.SH", "830799.BJ"),
        # 常规股票/ETF/LOF: 规则与源端一致
        ("000001.SZ", "000001.SZ"),
        ("600519.SH", "600519.SH"),
        ("510050.SH", "510050.SH"),
        ("159915.SZ", "159915.SZ"),
        ("161725.SZ", "161725.SZ"),
        ("588000.SH", "588000.SH"),
        # 指数码段: 裸码不可判定交易所, 必须沿用源端后缀 (否则 000688 → .SZ / 899050 → .SZ)
        ("000688.SH", "000688.SH"),
        ("000001.SH", "000001.SH"),
        ("899050.BJ", "899050.BJ"),
        ("399006.SZ", "399006.SZ"),
        # 裸码入参
        ("600519", "600519.SH"),
        ("000001", "000001.SZ"),
    ],
)
def test_to_symbol(vendor: str, expected: str) -> None:
    assert mapping.to_symbol(vendor) == expected


def test_to_symbol_returns_none_when_undecidable() -> None:
    assert mapping.to_symbol(None) is None
    assert mapping.to_symbol("") is None
    assert mapping.to_symbol("abc") is None
    assert mapping.to_symbol("12345") is None


# ---------------------------------------------------------------- 日期/时间
def test_to_date_accepts_both_formats() -> None:
    assert mapping.to_date("20261106") == date(2026, 11, 6)
    assert mapping.to_date("2026-11-06") == date(2026, 11, 6)
    assert mapping.to_date("2026-11-06 00:00:00") == date(2026, 11, 6)
    assert mapping.to_date("2026/11/06") is None
    assert mapping.to_date(None) is None


def test_date_to_vendor_roundtrip() -> None:
    assert mapping.date_to_vendor(date(2026, 11, 6)) == "20261106"
    assert mapping.to_date(mapping.date_to_vendor(date(2025, 1, 2))) == date(2025, 1, 2)


def test_to_datetime_is_beijing_wallclock_naive() -> None:
    moment = mapping.to_datetime("20261106", "09:30:00")
    assert moment == datetime(2026, 11, 6, 9, 30)
    assert moment is not None and moment.tzinfo is None
    assert mapping.to_datetime("20261106", "15:00:00") == datetime(2026, 11, 6, 15, 0)
    assert mapping.to_datetime("20261106", None) is None
    assert mapping.to_datetime("bad", "09:30:00") is None
    assert mapping.to_datetime("20261106", "25:00") is None


def test_quote_time_to_ms_is_beijing_epoch() -> None:

    from app.market_time import CN_TZ

    expected = int(datetime(2026, 11, 6, 16, 15, 0, tzinfo=CN_TZ).timestamp() * 1000)
    assert mapping.quote_time_to_ms("20261106161500") == expected
    assert mapping.quote_time_to_ms(None) is None
    assert mapping.quote_time_to_ms("nope") is None
    # 北京 16:15 与 UTC 08:15 同一时刻
    assert datetime.fromtimestamp(expected / 1000, tz=UTC).hour == 8


# ---------------------------------------------------------------- 单位
def test_norm_vol_lot_only() -> None:
    """T-02 验收②: 只放行 lot; 未声明单位 → None (不猜); 其余一律拒绝。"""
    assert mapping.norm_vol(1_640_276, "lot") == 1_640_276
    assert mapping.norm_vol("1640276", "lot") == 1_640_276
    assert mapping.norm_vol(None, "lot") is None
    assert mapping.norm_vol(1_640_276, None) is None
    assert mapping.norm_vol(1_640_276, "") is None
    assert mapping.norm_vol(1_640_276, "   ") is None


def test_norm_vol_share_raises_instead_of_converting() -> None:
    """口径变更必须显式失败: 静默 ÷100 会让 100 倍误差看起来完全正常。

    全库实测 `vol_unit` 100% 是 `lot` (daily 20,016,039 行 / minute 1,752,564 行),
    所以 `share` 永不触发; 一旦出现只能是上游口径变了, 必须让人看见。
    """
    with pytest.raises(mapping.AxDataUnitError) as excinfo:
        mapping.norm_vol(164_027_600, "share", symbol="000001.SZ")
    message = str(excinfo.value)
    assert "share" in message          # 实际拿到的 vol_unit 值
    assert "000001.SZ" in message      # 带上是哪只标的
    # 文案本体在 core_rules.units（唯一判定），插件只加 "AxData " 前缀
    assert message.startswith("AxData ")
    assert "口径可能已变更" in message
    assert "人工确认" in message
    # 未传 symbol 时也要给出占位而不是崩掉
    with pytest.raises(mapping.AxDataUnitError, match="未知"):
        mapping.norm_vol(164_027_600, "share")


@pytest.mark.parametrize("unit", ["LOT", "LOT ", "手", "unknown_unit", "lot/share", "股"])
def test_norm_vol_unknown_unit_raises(unit: str) -> None:
    """未知单位 (含大小写/空白变体) 一律抛错 —— 不做宽容, 宽容等于把信号抹掉。"""
    with pytest.raises(mapping.AxDataUnitError) as excinfo:
        mapping.norm_vol(1_640_276, unit)
    assert repr(unit) in str(excinfo.value)


def test_norm_vol_unit_checked_before_value() -> None:
    """单位是 schema 级契约: 该行 vol 为空也不能掩盖口径变更。"""
    with pytest.raises(mapping.AxDataUnitError):
        mapping.norm_vol(None, "share")


def test_norm_pct_percent_vs_decimal() -> None:
    assert mapping.norm_pct(1.46, source_unit="percent") == pytest.approx(0.0146)
    assert mapping.norm_pct(0.0146, source_unit="decimal") == pytest.approx(0.0146)
    assert mapping.norm_pct(None, source_unit="percent") is None
    with pytest.raises(ValueError, match="source_unit"):
        mapping.norm_pct(1.0, source_unit="permille")  # type: ignore[arg-type]


def test_norm_amount_is_identity_in_yuan() -> None:
    """amount 实测单位为元: 510050.SH 20261106 = 6,231,907 手 × 100 × 2.902 ≈ 18.05 亿。

    `/v1/tables/daily` 的 `unit: thousand CNY` 是错的元数据, 绝不 ×1000。
    """
    assert mapping.norm_amount(1_805_510_000.0) == 1_805_510_000.0
    assert mapping.norm_amount(None) is None


def test_check_amount_scale_on_real_fixture() -> None:
    """真实 5 行数据: amount/(close×volume×100) 的中位数应接近 1 (按均价成交)。"""
    frame = mapping.daily_from_rows(_rows("query_daily.json"), asset_type="stock")
    ratio = mapping.check_amount_scale(frame)
    assert ratio is not None
    assert 0.5 <= ratio <= 2.0
    assert mapping.check_amount_scale(None) is None
    assert mapping.check_amount_scale(pl.DataFrame()) is None


def test_check_amount_scale_detects_thousand_yuan_mistake() -> None:
    """若把 amount 当成千元 ×1000, 比值会偏到 ~1000 量级, 必须能被发现。"""
    frame = pl.DataFrame({
        "close": [10.0, 10.0], "volume": [100.0, 100.0], "amount": [1_000_000.0, 1_000_000.0],
    })
    ratio = mapping.check_amount_scale(frame)
    assert ratio is not None and ratio > 2.0


# ---------------------------------------------------------------- daily 行映射
def test_daily_from_rows_returns_canonical_8_columns_only() -> None:
    """多一列都会污染 canonical parquet (`_persist_daily_chunks` 首写分区不走归一)。"""
    frame = mapping.daily_from_rows(_rows("query_daily.json"), asset_type="stock")
    assert frame.height == 5
    assert frame.columns == list(mapping.DAILY_OUT_COLS)
    for forbidden in ("pre_close", "ref_close", "pct_chg", "change", "vol", "ts_code"):
        assert forbidden not in frame.columns
    assert frame.schema["date"] == pl.Date
    assert frame.schema["volume"] == pl.Float64


def test_daily_from_rows_units_match_measured_facts() -> None:
    """C-1/C-2 实测断言: 20261106 000001.SZ close=11.81, vol=1640276 手, amount=元。"""
    frame = mapping.daily_from_rows(_rows("query_daily.json"), asset_type="stock")
    row = frame.filter(pl.col("date") == date(2026, 11, 6)).to_dicts()[0]
    assert row["symbol"] == "000001.SZ"
    assert row["open"] == pytest.approx(11.62)
    assert row["high"] == pytest.approx(11.85)
    assert row["low"] == pytest.approx(11.57)
    assert row["close"] == pytest.approx(11.81)
    assert row["volume"] == pytest.approx(1_640_276)
    assert row["amount"] == pytest.approx(1_927_310_000)


def test_daily_from_rows_does_not_leak_pre_close() -> None:
    """AxData 的 pre_close 是除权参考价 (≠ TSP 的原始昨收), 绝不能透传进 pre_close 列。"""
    rows = [{
        "ts_code": "688610.SH", "trade_date": "20261019", "close": 79.21,
        "pre_close": 80.57, "ref_close": 80.5717, "pct_chg": -1.69, "change": -1.36,
        "vol": 26278.83, "amount": 203_720_000, "vol_unit": "lot",
    }]
    frame = mapping.daily_from_rows(rows, asset_type="stock")
    assert "pre_close" not in frame.columns
    assert frame.height == 1
    assert frame["close"][0] == pytest.approx(79.21)


def test_daily_from_rows_index_is_empty() -> None:
    """AxData core.daily 无指数行 → 显式返回空 (由调用方回退原源)。"""
    frame = mapping.daily_from_rows(_rows("query_daily.json"), asset_type="index")
    assert frame.is_empty()
    assert frame.columns == list(mapping.DAILY_OUT_COLS)


def test_daily_from_rows_drops_unparsable_rows() -> None:
    rows = [{"ts_code": None, "trade_date": "20261106", "close": 1.0},
            {"ts_code": "000001.SZ", "trade_date": "bad", "close": 1.0}]
    assert mapping.daily_from_rows(rows, asset_type="stock").is_empty()


# ---------------------------------------------------------------- minute 行映射
def test_minute_from_rows_real_fixture() -> None:
    frame = mapping.minute_from_rows(_rows("query_minute.json"), asset_type="stock")
    assert frame.height == 242
    assert frame.columns == list(mapping.MINUTE_OUT_COLS)
    first = frame.row(0, named=True)
    assert first["symbol"] == "000001.SZ"
    assert first["datetime"] == datetime(2026, 11, 6, 9, 30)
    assert first["volume"] == pytest.approx(7527)
    assert first["amount"] == pytest.approx(8_746_374)
    assert frame["datetime"].max() == datetime(2026, 11, 6, 15, 0)
    assert frame["datetime"].min() == datetime(2026, 11, 6, 9, 30)


def test_minute_from_rows_drops_null_datetime() -> None:
    rows = [{"ts_code": "000001.SZ", "trade_date": "20261106", "minute_time": None}]
    assert mapping.minute_from_rows(rows, asset_type="stock").is_empty()


def test_minute_from_rows_matches_scalar_reference() -> None:
    """向量化实现必须与逐行实现逐位一致 (2026-11-10 提速 9 倍时的等价性契约)。

    覆盖: 常规码 / 源端标错后缀的北交所码 / 缺 minute_time / vol_unit 为空。
    逐行版本按原实现复刻在用例内, 防止「优化时顺手改了判定」。
    """
    rows = _rows("query_minute.json") + [
        # 源端把 920 段标成 .SH, 必须纠正为 .BJ
        {
            "ts_code": "920085.SH", "trade_date": "20261106", "minute_time": "09:30:00",
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05,
            "vol": 100, "amount": 105, "vol_unit": "lot",
        },
        # 缺 minute_time → 丢弃
        {"ts_code": "000001.SZ", "trade_date": "20261106", "minute_time": None,
         "close": 1.0, "vol": 1, "vol_unit": "lot"},
        # vol_unit 为空 → volume 为 null (不抛错)
        {
            "ts_code": "600519.SH", "trade_date": "20261106", "minute_time": "09:31:00",
            "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0,
            "vol": 5, "amount": 5, "vol_unit": None,
        },
    ]

    def scalar_reference(items: list[dict]) -> pl.DataFrame:
        out: list[dict] = []
        for row in items:
            symbol = mapping.to_symbol(row.get("ts_code"))
            moment = mapping.to_datetime(row.get("trade_date"), row.get("minute_time"))
            if symbol is None or moment is None:
                continue
            out.append({
                "symbol": symbol,
                "datetime": moment,
                "open": mapping._to_float(row.get("open")),
                "high": mapping._to_float(row.get("high")),
                "low": mapping._to_float(row.get("low")),
                "close": mapping._to_float(row.get("close")),
                "volume": mapping.norm_vol(row.get("vol"), row.get("vol_unit"), symbol=symbol),
                "amount": mapping.norm_amount(row.get("amount")),
                # source 是出口实体列（不是下游补的 null），逐行版也必须给
                "source": "axdata",
            })
        if not out:
            return pl.DataFrame(schema=mapping._minute_schema())
        return (
            pl.DataFrame(out, schema=mapping._minute_schema())
            .select(list(mapping.MINUTE_OUT_COLS))
            .sort(["symbol", "datetime"])
        )

    expected = scalar_reference(rows)
    actual = mapping.minute_from_rows(rows, asset_type="stock")
    assert actual.schema == expected.schema
    assert actual.equals(expected)
    assert "920085.BJ" in actual["symbol"].to_list()


def test_minute_from_rows_rejects_non_lot_unit() -> None:
    """`vol_unit` 不是 lot 必须显式失败 (不猜 share ÷100), 向量化后仍成立。"""
    rows = [{
        "ts_code": "000001.SZ", "trade_date": "20261106", "minute_time": "09:30:00",
        "close": 1.0, "vol": 100, "vol_unit": "share",
    }]
    with pytest.raises(mapping.AxDataUnitError):
        mapping.minute_from_rows(rows, asset_type="stock")


# ---------------------------------------------------------------- realtime 行映射
def test_realtime_from_rows_mixed_products() -> None:
    """C-3: 11 码混合 (股票/ETF/LOF/北交所/指数) 全部归一且分品种正确。"""
    rows = mapping.realtime_from_rows(_rows("request_tencent.json"))
    assert len(rows) == 11
    by_symbol = {row["symbol"]: row for row in rows}
    assert set(by_symbol) == {
        "600519.SH", "000001.SZ", "510050.SH", "159915.SZ", "161725.SZ", "920000.BJ",
        "000001.SH", "399001.SZ", "399006.SZ", "000688.SH", "899050.BJ",
    }
    assert by_symbol["600519.SH"]["last_price"] == pytest.approx(1453.0)
    assert by_symbol["600519.SH"]["name"] == "贵州茅台"


def test_realtime_change_pct_is_decimal() -> None:
    """realtime 契约是小数制: 源端 1.46 (百分数) → 0.0146。"""
    rows = mapping.realtime_from_rows(_rows("request_tencent.json"))
    by_symbol = {row["symbol"]: row for row in rows}
    assert by_symbol["000001.SZ"]["change_pct"] == pytest.approx(0.0146)
    assert by_symbol["510050.SH"]["change_pct"] == pytest.approx(-0.0096)
    # 振幅同口径: 2.41 (%) → 0.0241
    assert by_symbol["000001.SZ"]["amplitude"] == pytest.approx(0.0241)


def test_realtime_volume_stays_in_lots() -> None:
    """源端实时 volume 已是手 (1,640,276 手 = 日K vol), 不得再 /100。"""
    rows = mapping.realtime_from_rows(_rows("request_tencent.json"))
    by_symbol = {row["symbol"]: row for row in rows}
    assert by_symbol["000001.SZ"]["volume"] == pytest.approx(1_640_276)
    assert by_symbol["000001.SZ"]["amount"] == pytest.approx(1_927_307_591)


def test_realtime_row_contract_fields() -> None:
    rows = mapping.realtime_from_rows(_rows("request_tencent.json"))
    assert set(rows[0]) == {
        "symbol", "name", "last_price", "prev_close", "open", "high", "low", "volume",
        "amount", "change_pct", "change_amount", "amplitude", "timestamp", "turnover_rate",
        "session",
    }
    assert all(row["timestamp"] and row["timestamp"] > 0 for row in rows)
    # turnover_rate 刻意留空: 源端为百分数, 入口契约为小数制, 宁缺勿错
    assert all(row["turnover_rate"] is None for row in rows)


def test_empty_frames_share_the_canonical_schema() -> None:
    """空帧必须与有数据帧同 schema —— 否则「无数据窗口」会静默产生 dtype 漂移。

    provider 的所有空返回都走 `mapping.empty_daily()/empty_minute()`, 本用例把
    「空帧 schema == 映射输出 schema」钉死, 防止两边各写一份。
    """
    daily_rows = _rows("query_daily.json")
    assert mapping.empty_daily().schema == mapping.daily_from_rows(daily_rows).schema
    assert mapping.empty_daily().columns == list(mapping.DAILY_OUT_COLS)
    assert mapping.empty_daily().is_empty()

    minute_rows = _rows("query_minute.json")
    assert mapping.empty_minute().schema == mapping.minute_from_rows(minute_rows).schema
    assert mapping.empty_minute().columns == list(mapping.MINUTE_OUT_COLS)
    assert mapping.empty_minute().schema["datetime"] == pl.Datetime("us")
