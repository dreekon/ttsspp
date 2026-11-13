"""`services/remove_etf_from_daily` 一次性运维脚本 — 测试。

钉住两件事：

1. **流式落盘命名**：分区首写落 `part-stream-{i}.parquet`，脚本只 glob
   `date=*/part.parquet` 会整段漏掉这些分区，ETF 行永远删不掉。
2. **文件边界**：多文件分区必须逐文件原地写回（仍是 `part-stream-0.parquet`），
   不能合并成 `part.parquet` 再删 stream 文件 —— 那是需要分区锁的
   minute_adjust 语义，一次性脚本不该引入。
"""
from __future__ import annotations

import polars as pl
import pytest

from app.services import remove_etf_from_daily as mod


def _daily(symbols: list[str], day: str) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": symbols,
        "date": [day] * len(symbols),
        "close": [10.0] * len(symbols),
    })


def _put(root, day: str, frame: pl.DataFrame, name: str):
    d = root / "kline_daily" / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(d / name)
    return d / name


@pytest.fixture()
def data_dir(tmp_path):
    """假 data_dir: ETF 维表 + 两个分区(一个 stream 命名, 一个 part 命名)。"""
    etf_dir = tmp_path / "instruments_etf" / "date=2026-01-02"
    etf_dir.mkdir(parents=True)
    pl.DataFrame({"symbol": ["510300.SH"]}).write_parquet(etf_dir / "part.parquet")
    _put(tmp_path, "2026-11-09", _daily(["600000.SH", "510300.SH"], "2026-11-09"),
         "part-stream-0.parquet")
    _put(tmp_path, "2026-11-10", _daily(["000001.SZ", "510300.SH"], "2026-11-10"),
         "part.parquet")
    return tmp_path


def _run(monkeypatch, data_dir, *argv):
    monkeypatch.setattr(mod, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr("sys.argv", ["remove_etf_from_daily.py", *argv])
    return mod.main()


def test_stream_named_partition_is_processed_in_place(monkeypatch, data_dir):
    assert _run(monkeypatch, data_dir) == 0
    d = data_dir / "kline_daily" / "date=2026-11-09"
    # 文件边界不变: 仍是 stream 命名, 没有凭空多出 part.parquet
    assert [p.name for p in sorted(d.iterdir())] == ["part-stream-0.parquet"]
    left = pl.read_parquet(d / "part-stream-0.parquet")
    assert left["symbol"].to_list() == ["600000.SH"]


def test_part_named_partition_still_processed(monkeypatch, data_dir):
    assert _run(monkeypatch, data_dir) == 0
    left = pl.read_parquet(data_dir / "kline_daily" / "date=2026-11-10" / "part.parquet")
    assert left["symbol"].to_list() == ["000001.SZ"]


def test_dry_run_leaves_files_untouched(monkeypatch, data_dir):
    assert _run(monkeypatch, data_dir, "--dry-run") == 0
    stream = pl.read_parquet(
        data_dir / "kline_daily" / "date=2026-11-09" / "part-stream-0.parquet"
    )
    assert sorted(stream["symbol"].to_list()) == ["510300.SH", "600000.SH"]


def test_empty_shell_partition_is_ignored(monkeypatch, data_dir):
    """目录建了但没落文件的空壳分区不该被当成一天(partition_files 会跳过)。"""
    (data_dir / "kline_daily" / "date=2026-11-11").mkdir(parents=True)
    assert _run(monkeypatch, data_dir) == 0
    assert list((data_dir / "kline_daily" / "date=2026-11-11").iterdir()) == []
