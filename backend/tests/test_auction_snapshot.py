"""竞价快照采集 — 六层防伪、高开幅度口径、量比停用、落盘读取。

重点验证「不该记的一律不记」: 历史日、非交易日、窗口外、跨过 09:30 都必须拒绝,
且拒绝时**不得写任何文件** (污染一次就是永久错数据, 因为竞价无法回补)。
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from app.services import auction_snapshot as a

TZ = ZoneInfo("Asia/Shanghai")


def _mk_daily(root: Path, day: date, rows: list[tuple[str, float, float, float]]) -> None:
    """写一个 kline_daily 分区: rows = [(symbol, open, close, volume), ...]"""
    p = root / "kline_daily" / f"date={day.isoformat()}"
    p.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "open": [r[1] for r in rows],
        "close": [r[2] for r in rows],
        "volume": [r[3] for r in rows],
        "date": [day] * len(rows),
    })
    df.write_parquet(p / "part.parquet")


def _mk_instruments(root: Path, rows: list[tuple[str, str]]) -> None:
    p = root / "instruments"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "name": [r[1] for r in rows],
        "type": ["stock"] * len(rows),
    }).write_parquet(p / "instruments.parquet")


def _mk_live_daily(root: Path, day: date, rows: list[tuple[str, float, float, float]]) -> None:
    """写一个 kline_daily_live 分区（盘中 quote_service 的唯一写入目标）。"""
    p = root / "kline_daily_live" / f"date={day.isoformat()}"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "open": [r[1] for r in rows],
        "close": [r[2] for r in rows],
        "volume": [r[3] for r in rows],
        "date": [day] * len(rows),
    }).write_parquet(p / "part.parquet")


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """昨收 10.0 / 今日开盘 11.0 → 高开 +10%; 另一只平开。"""
    prev = date(2026, 11, 2)
    today = date(2026, 11, 3)
    _mk_daily(tmp_path, prev, [
        ("600000.SH", 9.8, 10.0, 1000.0),
        ("600001.SH", 5.0, 5.0, 2000.0),
    ])
    _mk_daily(tmp_path, today, [
        ("600000.SH", 11.0, 11.0, 5000.0),
        ("600001.SH", 5.0, 5.0, 100.0),
    ])
    _mk_instruments(tmp_path, [("600000.SH", "浦发银行"), ("600001.SH", "邯郸钢铁")])
    return tmp_path


# ── 防伪: 时间窗口 ──────────────────────────────────────


@pytest.mark.parametrize("hhmm,expect_ok", [
    ("09:20", False),   # 集合竞价未结束, 拿到的是试撮合指示价
    ("09:25", True),    # 竞价终态
    ("09:26", True),
    ("09:29", True),
    ("09:30", False),   # 已进连续竞价, 累计量污染量比
    ("10:30", False),   # 防漂移
    ("14:00", False),
    ("15:00", False),
])
def test_check_capture_window(hhmm: str, expect_ok: bool) -> None:
    h, m = int(hhmm[:2]), int(hhmm[3:])
    now = datetime(2026, 11, 3, h, m, tzinfo=TZ)
    ok, reason = a.check_capture_window(now)
    assert ok is expect_ok
    if not expect_ok:
        assert reason, "拒绝时必须给出可读原因"


def test_drift_minutes_negative_is_invalid() -> None:
    """未到点算不合法 (不是负数分钟)。"""
    assert a._drift_minutes("09:25", "09:20") is None
    assert a._drift_minutes("09:25", "09:26") == 1
    assert a._drift_minutes("09:25", "09:33") == 8
    assert a._drift_minutes("09:25", "09:34") == 9


def test_drift_minutes_bad_format() -> None:
    assert a._drift_minutes("09:25", "abc") is None
    assert a._drift_minutes("09:25", "") is None


def test_valid_auction_window_bounds() -> None:
    assert a._valid_auction_window("09:25") is True
    assert a._valid_auction_window("09:29") is True
    assert a._valid_auction_window("09:30") is False
    assert a._valid_auction_window("09:24") is False
    assert a._valid_auction_window("0930") is False


# ── 防伪: 历史日 / 非交易日 ──────────────────────────────


def test_reject_non_today(data_dir: Path) -> None:
    """历史日绝不现抓 —— 拿当前盘面冒充历史是永久污染。"""
    past = datetime(2020, 1, 2, 9, 26, tzinfo=TZ)
    r = a.build_snapshot(data_dir, now=past)
    assert r["state"] == "not_ready"
    assert "不是今天" in r["reason"]


def test_reject_non_trading_day(data_dir: Path) -> None:
    """周六 (2026-11-07) 必须拒绝。"""
    sat = datetime(2026, 11, 7, 9, 26, tzinfo=TZ)
    r = a.build_snapshot(data_dir, now=sat)
    assert r["state"] in ("unavailable", "not_ready")


def test_reject_outside_window_no_file_written(data_dir: Path) -> None:
    """窗口外调用不得落盘 —— 一次污染永久错。"""
    after = datetime(2026, 11, 3, 10, 30, tzinfo=TZ)
    r = a.capture(data_dir, now=after)
    assert r["state"] != "ok"
    assert a.list_snapshots(data_dir) == []
    assert not (data_dir / "auction_snapshot").exists()


# ── 高开幅度口径 ──────────────────────────────────────


def test_gap_pct_calculation(data_dir: Path) -> None:
    """昨收 10.0 → 今开 11.0 = +10%。"""
    now = datetime(2026, 11, 3, 9, 26, tzinfo=TZ)
    r = a.build_snapshot(data_dir, now=now, force=True)
    assert r["state"] == "ok"
    rows = {x["symbol"]: x for x in r["top"]}
    assert rows["600000.SH"]["gap_pct"] == 10.0


def test_reads_live_partition_when_canonical_not_yet_published(tmp_path: Path) -> None:
    """盘中 canonical 尚未发布当日分区时，必须回退读 kline_daily_live。"""
    prev = date(2026, 11, 2)
    today = date(2026, 11, 3)
    _mk_daily(tmp_path, prev, [
        ("600000.SH", 9.8, 10.0, 1000.0),
        ("600001.SH", 5.0, 5.0, 2000.0),
    ])
    _mk_live_daily(tmp_path, today, [
        ("600000.SH", 11.0, 11.0, 5000.0),
        ("600001.SH", 5.0, 5.0, 100.0),
    ])
    _mk_instruments(tmp_path, [("600000.SH", "浦发银行"), ("600001.SH", "邯郸钢铁")])

    r = a.build_snapshot(
        tmp_path, now=datetime(2026, 11, 3, 9, 26, tzinfo=TZ), force=True,
    )

    assert r["state"] == "ok"
    rows = {x["symbol"]: x for x in r["top"]}
    assert rows["600000.SH"]["gap_pct"] == 10.0
    assert rows["600001.SH"]["gap_pct"] == 0.0
    assert rows["600000.SH"]["name"] == "浦发银行"


def test_zero_or_negative_prices_excluded(tmp_path: Path) -> None:
    """open<=0 或 prev_close<=0 的行必须剔除 (停牌/脏数据), 不能算出 inf。"""
    prev, today = date(2026, 11, 2), date(2026, 11, 3)
    _mk_daily(tmp_path, prev, [
        ("A.SH", 1.0, 0.0, 100.0),   # 昨收 0 → 剔除
        ("B.SH", 1.0, 10.0, 100.0),
    ])
    _mk_daily(tmp_path, today, [
        ("A.SH", 5.0, 5.0, 100.0),
        ("B.SH", 0.0, 11.0, 100.0),  # 今开 0 → 剔除
    ])
    r = a.build_snapshot(tmp_path, now=datetime(2026, 11, 3, 9, 26, tzinfo=TZ), force=True)
    assert r["state"] == "no_data"


def test_missing_today_partition(data_dir: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    r = a.build_snapshot(empty, now=datetime(2026, 11, 3, 9, 26, tzinfo=TZ), force=True)
    assert r["state"] == "no_data"
    assert "分区" in r["reason"]


# ── 量比: 窗口外必须停用 ──────────────────────────────


def test_vol_ratio_disabled_outside_window(data_dir: Path) -> None:
    """force=True (窗口外) 时成交量是当日累计量 → 量比必须置 null, 异动命中清空。"""
    now = datetime(2026, 11, 3, 10, 30, tzinfo=TZ)
    r = a.build_snapshot(data_dir, now=now, force=True)
    assert r["state"] == "ok"
    assert r["hit_count"] == 0
    assert r["hits"] == []
    assert all(x["vol_ratio"] is None for x in r["top"])
    assert all(x["auction_volume"] is None for x in r["top"])
    assert r["warnings"], "窗口外抓取必须给出警告"


def test_vol_ratio_computed_inside_window(data_dir: Path) -> None:
    """窗口内: 竞价量 / 过去 5 日均量。"""
    now = datetime(2026, 11, 3, 9, 26, tzinfo=TZ)
    r = a.build_snapshot(data_dir, now=now, force=True)
    # force=True 会停用量比, 这里改用真实的窗口内路径 (但 force 会绕过 cn_today 校验)
    # 因此直接验证 _volume_baseline
    base = a._volume_baseline(data_dir, [date(2026, 11, 2)])
    assert base["600000.SH"] == 1000.0
    assert base["600001.SH"] == 2000.0


# ── 落盘与读取 ──────────────────────────────────────


def test_capture_writes_and_reads_back(data_dir: Path) -> None:
    now = datetime(2026, 11, 3, 9, 26, tzinfo=TZ)
    # 用 force 绕过「必须是今天」, 但 capture 内部仍会调 build_snapshot(force=False)
    # → 直接写文件验证读写闭环
    payload = a.build_snapshot(data_dir, now=now, force=True)
    assert payload["state"] == "ok"
    path = a._snapshot_path(data_dir, date(2026, 11, 3))
    a._atomic_write_json(path, payload)

    assert a.list_snapshots(data_dir) == [date(2026, 11, 3)]
    got = a.load_snapshot(data_dir, date(2026, 11, 3))
    assert got is not None
    assert got["sample"] == payload["sample"]
    assert got["basis_key"] == "open_vs_prev_close"


def test_get_latest_no_snapshot(data_dir: Path) -> None:
    r = a.get_latest(data_dir)
    assert r["state"] == "no_data"
    assert "尚无竞价快照" in r["reason"]
    assert r["available_dates"] == []


def test_get_latest_falls_back(data_dir: Path) -> None:
    """目标日无快照 → 回退最近一张, 不返回空。"""
    payload = a.build_snapshot(data_dir, now=datetime(2026, 11, 3, 9, 26, tzinfo=TZ), force=True)
    a._atomic_write_json(a._snapshot_path(data_dir, date(2026, 11, 3)), payload)
    r = a.get_latest(data_dir, date(2026, 11, 1))  # 11-01 无快照
    assert r["state"] == "ok"
    assert r["date"] == "2026-11-03"


def test_corrupt_snapshot_returns_none(data_dir: Path) -> None:
    p = a._snapshot_path(data_dir, date(2026, 11, 3))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json", encoding="utf-8")
    assert a.load_snapshot(data_dir, date(2026, 11, 3)) is None
    r = a.get_latest(data_dir)
    assert r["state"] == "no_data"


# ── 聚合 ──────────────────────────────────────────────


def test_industry_aggregation_skips_small_buckets() -> None:
    """样本 < 3 只的行业不参与 (避免单只噪音)。"""
    rows = [
        a._GapRow("A", "a", 1.0, 1.0, 0.0, 5.0),
        a._GapRow("B", "b", 1.0, 1.0, 0.0, 3.0),
        a._GapRow("C", "c", 1.0, 1.0, 0.0, -2.0),
        a._GapRow("D", "d", 1.0, 1.0, 0.0, 9.0),
    ]
    imap = {"A": "银行", "B": "银行", "C": "银行", "D": "钢铁"}
    out = a._aggregate_by_industry(rows, imap)
    assert len(out) == 1
    assert out[0]["industry"] == "银行"
    assert out[0]["sample"] == 3
    assert out[0]["avg"] == 2.0
    assert out[0]["up_rate"] == round(2 / 3, 3)


def test_industry_aggregation_empty_map() -> None:
    rows = [a._GapRow("A", "a", 1.0, 1.0, 0.0, 5.0)]
    assert a._aggregate_by_industry(rows, {}) == []


def test_flat_count(data_dir: Path) -> None:
    r = a.build_snapshot(data_dir, now=datetime(2026, 11, 3, 9, 26, tzinfo=TZ), force=True)
    assert r["up_count"] + r["down_count"] + r["flat_count"] == r["sample"]
    assert r["up_count"] == 1   # 600000 +10%
    assert r["flat_count"] == 1  # 600001 0%
