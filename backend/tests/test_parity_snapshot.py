"""对拍快照工具 `scripts/ops/parity_snapshot.py` 的回归测试。

覆盖快照可复现、stream 命名识别、diff 三分类、空壳分区、verify 计数。
数据目录一律放在 `tmp_path/data`，快照输出放 `tmp_path`，两者互不干扰。
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[2]
_PATH = ROOT / "scripts" / "ops" / "parity_snapshot.py"


def _load():
    spec = importlib.util.spec_from_file_location("parity_snapshot_under_test", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def _write_partition(
    data_dir: Path,
    table: str,
    day: str,
    *,
    closes: list[float],
    filename: str = "part.parquet",
) -> Path:
    day_dir = data_dir / table / f"date={day}"
    day_dir.mkdir(parents=True, exist_ok=True)
    df = pl.DataFrame(
        {
            "symbol": [f"{i:06d}.SZ" for i in range(len(closes))],
            "date": [day] * len(closes),
            "close": closes,
        }
    )
    path = day_dir / filename
    df.write_parquet(path)
    return path


def _snapshot(data_dir: Path, table: str = "kline_minute") -> dict:
    return mod.build_snapshot(data_dir, [table])


def _snapshot_to(path: Path, data_dir: Path, table: str = "kline_minute") -> Path:
    assert mod.main(
        ["snapshot", "--data-dir", str(data_dir), "--table", table, "--out", str(path)]
    ) == 0
    return path


# ----------------------------------------------------------------------
# snapshot
# ----------------------------------------------------------------------


def test_snapshot_is_byte_reproducible(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0])
    _write_partition(data, "kline_minute", "2026-10-13", closes=[3.0])

    out_a = _snapshot_to(tmp_path / "a.json", data)
    out_b = _snapshot_to(tmp_path / "b.json", data)

    assert out_a.read_bytes() == out_b.read_bytes()


def test_snapshot_counts_stream_named_files(tmp_path):
    data = tmp_path / "data"
    # 上游首次写入落 part-stream-0.parquet；只认 part.parquet 的写法会漏掉这一天。
    _write_partition(data, "kline_minute", "2026-11-09", closes=[1.0, 2.0, 3.0],
                     filename="part-stream-0.parquet")

    snap = mod.snapshot_table(data, "kline_minute")

    assert snap["partitions"] == 1
    assert snap["files"] == 1
    assert snap["rows"] == 3
    record = snap["per_partition"]["2026-11-09"]
    assert (record["files"], record["rows"]) == (1, 3)
    assert record["sha256"] == hashlib.sha256(
        (data / "kline_minute" / "date=2026-11-09" / "part-stream-0.parquet").read_bytes()
    ).hexdigest()


def test_snapshot_hashes_multiple_files_in_name_order(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0],
                     filename="part-stream-1.parquet")
    _write_partition(data, "kline_minute", "2026-10-12", closes=[2.0],
                     filename="part-stream-0.parquet")

    record = mod.snapshot_table(data, "kline_minute")["per_partition"]["2026-10-12"]

    assert record["files"] == 2
    assert record["rows"] == 2
    digest = hashlib.sha256()
    base = data / "kline_minute" / "date=2026-10-12"
    for name in ("part-stream-0.parquet", "part-stream-1.parquet"):
        digest.update((base / name).read_bytes())
    assert record["sha256"] == digest.hexdigest()


def test_empty_shell_partition_is_not_counted(tmp_path):
    data = tmp_path / "data"
    (data / "kline_minute" / "date=2026-10-12").mkdir(parents=True)
    _write_partition(data, "kline_minute", "2026-10-13", closes=[1.0])

    snap = mod.snapshot_table(data, "kline_minute")

    assert snap["partitions"] == 1
    assert list(snap["per_partition"]) == ["2026-10-13"]


def test_snapshot_does_not_write_into_data_dir(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0])
    before = sorted(p.relative_to(data) for p in data.rglob("*"))

    _snapshot_to(tmp_path / "snap.json", data)

    after = sorted(p.relative_to(data) for p in data.rglob("*"))
    assert before == after


# ----------------------------------------------------------------------
# diff
# ----------------------------------------------------------------------


def test_diff_detects_rows_changed(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0])
    before = _snapshot(data)

    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0, 3.0])
    after = _snapshot(data)

    diff = mod.diff_snapshots(before, after)
    entry = diff["tables"]["kline_minute"]

    assert diff["has_diff"] is True
    assert entry["rows_changed"] == [{"date": "2026-10-12", "before": 2, "after": 3}]
    assert entry["content_changed"] == []


def test_diff_detects_content_changed_with_same_rows(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0])
    before = _snapshot(data)

    # 行数不变、值被改写 —— 最危险的一类，必须单独成桶
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 9.9])
    after = _snapshot(data)

    entry = mod.diff_snapshots(before, after)["tables"]["kline_minute"]

    assert entry["content_changed"] == [
        {"date": "2026-10-12", "files_before": 1, "files_after": 1}
    ]
    assert entry["rows_changed"] == []


def test_diff_detects_partitions_added_and_removed(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0])
    before = _snapshot(data)

    _write_partition(data, "kline_minute", "2026-10-13", closes=[1.0])
    (data / "kline_minute" / "date=2026-10-12").rename(
        data / "kline_minute" / "date=2026-10-11"
    )
    after = _snapshot(data)

    entry = mod.diff_snapshots(before, after)["tables"]["kline_minute"]

    assert entry["partitions_added"] == ["2026-10-11", "2026-10-13"]
    assert entry["partitions_removed"] == ["2026-10-12"]


def test_diff_identical_snapshots_exit_zero(tmp_path, capsys):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0])
    a = _snapshot_to(tmp_path / "a.json", data)
    b = _snapshot_to(tmp_path / "b.json", data)

    assert mod.main(["diff", "--before", str(a), "--after", str(b)]) == 0
    assert "no differences" in capsys.readouterr().out


def test_diff_with_differences_exits_one(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0])
    a = _snapshot_to(tmp_path / "a.json", data)
    _write_partition(data, "kline_minute", "2026-10-13", closes=[1.0])
    b = _snapshot_to(tmp_path / "b.json", data)

    assert mod.main(["diff", "--before", str(a), "--after", str(b)]) == 1


# ----------------------------------------------------------------------
# verify
# ----------------------------------------------------------------------


def test_verify_reports_missing_and_unexpected(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0])
    _write_partition(data, "kline_minute", "2026-10-13", closes=[3.0, 4.0])
    before = _snapshot(data)

    # 10-12 内容变化（预期内）；10-13 行数变化（不在预期清单 → unexpected）
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 8.8])
    _write_partition(data, "kline_minute", "2026-10-13", closes=[3.0, 4.0, 5.0])
    keys = [("000001.SZ", "2026-10-12"), ("000002.SZ", "2026-10-11")]

    result = mod.verify(data, before, keys, None)

    assert result["expected_keys"] == 2
    assert result["changed_partitions"] == 2
    # 10-11 没有任何变化 → 预期键落空
    assert result["missing"] == [("000002.SZ", "2026-10-11")]
    # 10-13 变了却不在清单里
    assert result["unexpected"] == ["2026-10-13"]


def test_verify_exit_codes(tmp_path, capsys):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 2.0])
    before = _snapshot_to(tmp_path / "before.json", data)
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0, 7.7])

    expect_ok = tmp_path / "ok.csv"
    expect_ok.write_text("000001.SZ,2026-10-12\n", encoding="utf-8")
    assert mod.main(["verify", "--data-dir", str(data), "--before", str(before),
                     "--expect-keys", str(expect_ok)]) == 0

    expect_bad = tmp_path / "bad.csv"
    expect_bad.write_text("000001.SZ,2026-10-11\n", encoding="utf-8")
    assert mod.main(["verify", "--data-dir", str(data), "--before", str(before),
                     "--expect-keys", str(expect_bad)]) == 1
    out = capsys.readouterr().out
    # 预期键在 10-11，实际变化的是 10-12：missing 与 unexpected 各 1
    assert "expected 1 keys, actually changed 1 partitions, missing 1, unexpected 1" in out


def test_verify_requires_table_when_snapshot_has_several(tmp_path):
    data = tmp_path / "data"
    _write_partition(data, "kline_minute", "2026-10-12", closes=[1.0])
    _write_partition(data, "kline_daily", "2026-10-12", closes=[1.0])
    before = mod.build_snapshot(data, ["kline_minute", "kline_daily"])

    with pytest.raises(ValueError, match="--table"):
        mod.resolve_verify_table(before, None)
    assert mod.resolve_verify_table(before, "kline_daily") == "kline_daily"


def test_verify_rejects_single_file_table(tmp_path):
    data = tmp_path / "data"
    (data / "adj_factor").mkdir(parents=True)
    pl.DataFrame({"symbol": ["600519.SH"], "trade_date": ["2026-10-12"]}).write_parquet(
        data / "adj_factor" / "all.parquet"
    )
    before = _snapshot(data, "adj_factor")

    with pytest.raises(ValueError, match="单文件表"):
        mod.verify(data, before, [("600519.SH", "2026-10-12")], None)


def test_parse_expect_keys_skips_header_and_rejects_bad_rows(tmp_path):
    ok = tmp_path / "ok.csv"
    ok.write_text("symbol,date\n\n000001.SZ,2026-10-12\n", encoding="utf-8")
    assert mod.parse_expect_keys(ok) == [("000001.SZ", "2026-10-12")]

    bad = tmp_path / "bad.csv"
    bad.write_text("symbol,date\n000001.SZ,2026-13-01\n", encoding="utf-8")
    with pytest.raises(ValueError, match="日期"):
        mod.parse_expect_keys(bad)
