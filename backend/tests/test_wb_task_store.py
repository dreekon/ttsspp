"""L-05 A1 wb_task_store 存储层: 单次读 / 原子写 / 滚动清理 / 容错。

覆盖 ``app/services/wb_task_store.py``:
  - 90 天滚动清理 (prune)
  - 每 20 次写入触发一次 prune (PRUNE_EVERY)
  - 非法 JSON / 半行容错 (读与 prune 都不抛)
  - list_recent 倒序 + limit
  - ``total`` 语义 = 文件内非空行总数 (含已过期未 prune 行, 冻结契约 #1)
  - ``GET /api/wb/tasks`` 只读文件一次 (冻结契约 #2)
  - prune 原子写: 失败时原文件完整 (冻结契约 #3)
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from app.custom import wb_tasks
from app.services import wb_task_store as store


def _path(data_dir: Path) -> Path:
    return store._path(data_dir)


def _rec(ts: int, task: str = "t", status: str = "ok", content: str = "c") -> dict:
    return {"ts": ts, "task": task, "status": status, "content": content}


def _write_lines(data_dir: Path, records: list[dict]) -> None:
    p = _path(data_dir)
    with p.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _list(data_dir: Path, **kwargs):
    """冻结契约 #1: list_recent 返回 (records, total)。"""
    records, total = store.list_recent(data_dir, **kwargs)
    return records, total


def _fake_request(data_dir: Path):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                repo=SimpleNamespace(store=SimpleNamespace(data_dir=data_dir)),
            ),
        ),
    )


# ----------------------------------------------------------------------------
# 1) 滚动清理
# ----------------------------------------------------------------------------


def test_prune_drops_records_older_than_90d(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    old = now - 91 * 86400 * 1000
    _write_lines(tmp_path, [_rec(old, task="old"), _rec(now, task="fresh")])

    store._prune_locked(_path(tmp_path))

    records, total = _list(tmp_path)
    assert [r["task"] for r in records] == ["fresh"]
    assert total == 1, "过期行未被 prune 掉"


def test_prune_triggers_every_20_writes(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(store, "_prune_locked", lambda p: calls.append(p))
    monkeypatch.setattr(store, "_write_count", 0)

    for i in range(19):
        store.append(tmp_path, task="t", status="ok", content=str(i))
    assert calls == [], "第 19 次写就触发了 prune (PRUNE_EVERY=20)"

    store.append(tmp_path, task="t", status="ok", content="19")
    assert len(calls) == 1, "第 20 次写未触发 prune"


# ----------------------------------------------------------------------------
# 2) 容错: 非法 JSON / 半行
# ----------------------------------------------------------------------------


def test_corrupt_jsonl_line_is_skipped(tmp_path: Path) -> None:
    p = _path(tmp_path)
    now = int(time.time() * 1000)
    with p.open("w", encoding="utf-8") as f:
        f.write(json.dumps(_rec(now), ensure_ascii=False) + "\n")
        f.write("{not valid json\n")
        f.write("\n")  # 空行
        f.write('{"ts": 123, "task": "t", "status": "ok"}')  # 末行无换行

    records, _ = _list(tmp_path)
    assert [r["ts"] for r in records] == [now], "非法/过期行未被跳过"

    # prune 也不得抛异常
    store._prune_locked(p)
    records_after, _ = _list(tmp_path)
    assert [r["ts"] for r in records_after] == [now]


# ----------------------------------------------------------------------------
# 3) list_recent 排序 / 截断 / total 语义
# ----------------------------------------------------------------------------


def test_list_recent_is_desc_by_ts_and_limited(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    _write_lines(tmp_path, [
        _rec(now - 3000, task="a"),
        _rec(now - 1000, task="b"),
        _rec(now - 2000, task="c"),
    ])

    records, _ = _list(tmp_path, limit=2)
    assert [r["task"] for r in records] == ["b", "c"], "未按 ts 倒序或未截断到 limit"


def test_total_semantics_is_all_stored_lines(tmp_path: Path) -> None:
    """``total`` = 文件内非空行总数, 含已过期但未 prune 的行 (冻结契约 #1)。"""
    now = int(time.time() * 1000)
    old = now - 200 * 86400 * 1000
    _write_lines(tmp_path, [_rec(now, task="new"), _rec(old, task="old")])

    records, total = _list(tmp_path, days=90)
    assert [r["task"] for r in records] == ["new"], "过期行应被 days 过滤掉"
    assert total == 2, "total 应包含过期未 prune 的行"


def test_list_recent_filter_by_task_and_status(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    _write_lines(tmp_path, [
        _rec(now - 1, task="x", status="ok"),
        _rec(now - 2, task="x", status="fail"),
        _rec(now - 3, task="y", status="ok"),
    ])

    records, _ = _list(tmp_path, task="x")
    assert {r["task"] for r in records} == {"x"}
    records, _ = _list(tmp_path, task="x", status="fail")
    assert [r["status"] for r in records] == ["fail"]


# ----------------------------------------------------------------------------
# 4) 契约形态: list_recent 返回 (records, total) — 冻结契约 #1
# ----------------------------------------------------------------------------


def test_list_recent_returns_records_and_total(tmp_path: Path) -> None:
    now = int(time.time() * 1000)
    _write_lines(tmp_path, [_rec(now)])

    result = store.list_recent(tmp_path)
    assert isinstance(result, tuple), f"list_recent 应返回二元组, 实际 {type(result)}"
    assert len(result) == 2
    records, total = result
    assert records and total == 1


# ----------------------------------------------------------------------------
# 5) GET 端点只读文件一次 — 冻结契约 #2
# ----------------------------------------------------------------------------


def test_get_reads_file_once(tmp_path: Path, monkeypatch) -> None:
    now = int(time.time() * 1000)
    _write_lines(tmp_path, [_rec(now)])
    target = _path(tmp_path)

    opens: list[int] = []
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        if self == target:
            opens.append(1)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)

    result = wb_tasks.list_tasks(_fake_request(tmp_path), days=90, limit=500)

    assert result["total"] == 1
    assert len(result["tasks"]) == 1
    assert {"tasks", "total"} <= set(result.keys()), "响应结构被改动"
    assert len(opens) == 1, f"GET /api/wb/tasks 读了 {len(opens)} 次文件 (期望 1 次)"


# ----------------------------------------------------------------------------
# 6) prune 原子写 — 冻结契约 #3
# ----------------------------------------------------------------------------



def test_prune_write_is_atomic(tmp_path: Path, monkeypatch) -> None:
    """在"就地写原文件"阶段注入崩溃: 原子实现下原文件应保持完整。"""
    now = int(time.time() * 1000)
    _write_lines(tmp_path, [_rec(now, task="keep")])
    p = _path(tmp_path)
    original = p.read_text(encoding="utf-8")

    real_open = Path.open

    def crashing_open(self, mode="r", *args, **kwargs):
        # 命中"以写/截断模式就地打开原文件": 先截断再抛, 模拟写一半崩溃。
        # 原子实现写的是 *临时文件* (self != p), 不会命中。
        if self == p and any(ch in mode for ch in ("w", "x")):
            f = real_open(self, mode, *args, **kwargs)
            f.close()  # 触发截断
            raise OSError("simulated crash after in-place truncate")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", crashing_open)

    store._prune_locked(p)  # 不得抛出

    assert p.read_text(encoding="utf-8") == original, "prune 就地截断原文件, 崩则丢数据"
