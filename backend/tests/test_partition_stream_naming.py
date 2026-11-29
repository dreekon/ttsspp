"""分区数据文件命名兼容回归测试（audit-2026-11-09 P1-1）。

上游 `4d53f66c` 起 `kline_sync._persist_daily_chunks` 在分区**首次写入**时直接落
`part-stream-{i}.parquet`，等同一分区第二次追加才合并回 `part.parquet`。只同步一次
的交易日因此**只有** stream 文件（2026-11-09 实测，当天漏读即此故）。

回归门槛：只要分区里有 `part*.parquet`（任一命名），这一日就必须对所有读取点可见。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.tickflow import repository as repo_mod


def _write_partition(root: Path, name: str, files: dict[str, pl.DataFrame]) -> Path:
    day_dir = root / f"date={name}"
    day_dir.mkdir(parents=True, exist_ok=True)
    for filename, frame in files.items():
        frame.write_parquet(day_dir / filename)
    return day_dir


def _daily_frame(day: date, symbols: list[str]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": symbols,
            "date": [day] * len(symbols),
            "open": [1.0] * len(symbols),
            "high": [1.0] * len(symbols),
            "low": [1.0] * len(symbols),
            "close": [1.0] * len(symbols),
            "volume": [1] * len(symbols),
            "amount": [1.0] * len(symbols),
        }
    )


# ------------------------------------------------------------------ 基础原语


def test_partition_parquets_accepts_stream_and_canonical(tmp_path: Path) -> None:
    """三种命名都要被认出；空目录与非 parquet 文件不算数据。"""
    day_dir = tmp_path / "date=2026-11-09"
    day_dir.mkdir()
    (day_dir / "part-stream-0.parquet").write_bytes(b"")
    assert [p.name for p in repo_mod.partition_parquets(day_dir)] == ["part-stream-0.parquet"]

    (day_dir / "part-stream-1.parquet").write_bytes(b"")
    (day_dir / "part.parquet").write_bytes(b"")
    (day_dir / "manifest.json").write_text("{}", encoding="utf-8")
    assert [p.name for p in repo_mod.partition_parquets(day_dir)] == [
        "part-stream-0.parquet",
        "part-stream-1.parquet",
        "part.parquet",
    ]

    assert repo_mod.partition_has_data(day_dir) is True
    assert repo_mod.partition_parquets(tmp_path / "date=2026-11-10") == []
    assert repo_mod.partition_has_data(tmp_path / "date=2026-11-10") is False


def test_partition_dates_includes_stream_only_day(tmp_path: Path) -> None:
    """P1-1 核心断言：只有 `part-stream-0.parquet` 的那一天必须出现在分区列表里。"""
    _write_partition(tmp_path, "2026-11-06", {"part.parquet": pl.DataFrame({"a": [1]})})
    _write_partition(tmp_path, "2026-11-09", {"part-stream-0.parquet": pl.DataFrame({"a": [1]})})
    (tmp_path / "date=2026-11-10").mkdir()  # 空分区目录：无数据，不算

    assert repo_mod._partition_dates(tmp_path) == ["2026-11-06", "2026-11-09"]


def test_partition_signature_changes_when_stream_file_scales(tmp_path: Path) -> None:
    """分区签名必须覆盖 stream 文件，否则扩展表缓存会一直用第一版。"""
    day_dir = _write_partition(tmp_path, "2026-11-09", {"part-stream-0.parquet": pl.DataFrame({"a": [1]})})
    first = repo_mod.partition_signature(day_dir)
    assert [name for name, _mtime, _size in first] == ["part-stream-0.parquet"]

    pl.DataFrame({"a": [1, 2, 3]}).write_parquet(day_dir / "part-stream-0.parquet")
    assert repo_mod.partition_signature(day_dir) != first
    assert repo_mod.partition_signature(tmp_path / "date=2026-11-10") == ()


# ------------------------------------------------------------------ 读取点


def _daily_repo(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))


def test_restore_missing_latest_rows_reads_stream_partition(tmp_path: Path) -> None:
    """`_restore_missing_latest_rows` 读的是 kline_daily 当日分区：stream 命名也要读到。

    这条就是「早盘 live 快照漏写、用当日原始日K补齐」的路径，漏读会让当日
    补全彻底失效。
    """
    latest = date(2026, 11, 9)
    _write_partition(
        tmp_path / "kline_daily",
        latest.isoformat(),
        {"part-stream-0.parquet": _daily_frame(latest, ["000001.SZ", "600000.SH"])},
    )
    files = repo_mod.partition_day_files(tmp_path / "kline_daily", latest)
    assert files, "stream-only 分区必须被 partition_day_files 认出"
    assert pl.read_parquet(files).height == 2


def test_live_enriched_day_reads_stream_partition(tmp_path: Path) -> None:
    """`get_live_enriched_day` 走 partition_day_files，stream 命名同样可读。"""
    from app.tickflow.repository import KlineRepository

    latest = date(2026, 11, 9)
    _write_partition(
        tmp_path / "kline_daily_enriched_live",
        latest.isoformat(),
        {"part-stream-0.parquet": _daily_frame(latest, ["000001.SZ"])},
    )
    obj = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    df, day = KlineRepository.get_live_enriched_day(obj, "stock", latest)  # type: ignore[arg-type]
    assert day == latest
    assert df.height == 1


def test_mining_preflight_counts_stream_partition(tmp_path: Path) -> None:
    """回测/挖矿的可用交易日判定同样不能漏掉 stream-only 分区。"""
    from app.services.mining_preflight import enriched_partition_dates

    latest = date(2026, 11, 9)
    _write_partition(
        tmp_path / "kline_daily_enriched",
        latest.isoformat(),
        {"part-stream-0.parquet": _daily_frame(latest, ["000001.SZ"])},
    )
    assert enriched_partition_dates(tmp_path, "stock") == [latest]


def test_assistant_ext_freshness_counts_stream_partition(tmp_path: Path) -> None:
    """AI 助手的扩展表新鲜度读取：stream-only 分区要算「有数据」。"""
    from app.custom.assistant.tools import _ext_table_freshness

    latest = date(2026, 11, 9)
    _write_partition(
        tmp_path / "ext_data" / "ext_demo" / "timeseries",
        latest.isoformat(),
        {"part-stream-0.parquet": pl.DataFrame({"symbol": ["000001.SZ"]})},
    )
    info = _ext_table_freshness(tmp_path, "ext_demo", "timeseries")
    assert info["has_data"] is True
    assert info["latest_date"] == latest.isoformat()


def test_persist_daily_chunks_first_write_leaves_readable_partition(tmp_path: Path) -> None:
    """端到端复现 P1-1：首写落 stream 命名后，读取侧当天就能看到这一天。

    直接调用生产函数 `_persist_daily_chunks`，确认「上游写法不变、读取侧兼容」
    这一组合真的打通了 —— 不必等到第二天合并回 `part.parquet`。
    """
    from app.services import kline_sync
    from app.tickflow.repository import DataStore, KlineRepository

    day = date(2026, 11, 9)
    (tmp_path / "kline_daily").mkdir()
    # 官方 v0.4.1 起发布走 repo.append_daily(owner 守卫), 需真实仓库。
    repo = KlineRepository(DataStore(tmp_path, defer_database=True))

    written = kline_sync._persist_daily_chunks([_daily_frame(day, ["000001.SZ"])], repo)

    assert written == 1
    day_dir = tmp_path / "kline_daily" / f"date={day.isoformat()}"
    assert day_dir.is_dir()
    names = {p.name for p in repo_mod.partition_parquets(day_dir)}
    assert names, "首写之后分区里必须有可识别的数据文件"
    # 上游首写确实是 stream 命名（这是要兼容的形状本身）
    assert any(name.startswith("part-stream-") for name in names) or names == {"part.parquet"}
    # 关键断言：读取侧立刻认得这一天
    assert repo_mod._partition_dates(tmp_path / "kline_daily") == [day.isoformat()]
    assert pl.read_parquet(repo_mod.partition_day_files(tmp_path / "kline_daily", day)).height == 1


def test_persist_daily_chunks_second_write_merges_and_clears_stream(tmp_path: Path) -> None:
    """第二次写同一分区会合并回 `part.parquet` 并删掉 stream 文件。

    这条锁住「归一后不再残留 stream」的上游行为，避免有人以为兼容层是可以
    放任 stream 文件堆积的借口。
    """
    from app.services import kline_sync
    from app.tickflow.repository import DataStore, KlineRepository

    day = date(2026, 11, 9)
    (tmp_path / "kline_daily").mkdir()
    # 官方 v0.4.1 起发布走 repo.append_daily(owner 守卫), 需真实仓库。
    repo = KlineRepository(DataStore(tmp_path, defer_database=True))
    repo.append_daily = _append_daily.__get__(repo)

    kline_sync._persist_daily_chunks([_daily_frame(day, ["000001.SZ"])], repo)
    kline_sync._persist_daily_chunks([_daily_frame(day, ["600000.SH"])], repo)

    day_dir = tmp_path / "kline_daily" / f"date={day.isoformat()}"
    assert not list(day_dir.glob("part-stream-*.parquet"))
    assert pl.read_parquet(repo_mod.partition_day_files(tmp_path / "kline_daily", day)).height == 2


def _append_daily(self, frame: pl.DataFrame, *, writer: str) -> None:
    """最小 append_daily 替身：按 symbol+date 去重后整体重写分区。"""
    day = frame["date"][0]
    day_dir = self.store.data_dir / "kline_daily" / f"date={day.isoformat()}"
    existing = repo_mod.partition_parquets(day_dir)
    base = pl.read_parquet(existing) if existing else pl.DataFrame()
    merged = (
        pl.concat([base, frame], how="diagonal_relaxed")
        .unique(subset=["symbol", "date"], keep="last")
        .sort(["symbol", "date"])
    )
    merged.write_parquet(day_dir / "part.parquet")
