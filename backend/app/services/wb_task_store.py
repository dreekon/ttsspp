"""WorkBuddy 定时任务报告存储 — JSONL 追加写 + 滚动清理（90 天）。

职责:
  - 把 WorkBuddy automation 推送的任务报告追加写入 data/user_data/wb_tasks.jsonl
  - 查询 (按任务/状态过滤、时间倒序、限量)
  - 滚动清理: 保留近 90 天 + 上限 20000 条兜底

设计对齐 alert_store (JSONL 每行一条, 追加写, 读时全量加载过滤)。
报告量级低 (每天 ~9 条, 90 天 ~810 条), 无性能压力。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# 保留策略: 90 天 (用户拍板) + 上限兜底
MAX_DAYS = 90
MAX_RECORDS = 20000
# 每隔多少次写入触发一次清理 (避免每次写都 prune)
PRUNE_EVERY = 20

_lock = threading.Lock()
_write_count = 0


def _path(data_dir: Path) -> Path:
    p = data_dir / "user_data" / "wb_tasks.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def append(
    data_dir: Path,
    task: str,
    status: str,
    content: str,
    author: str = "unknown",
) -> dict:
    """追加一条任务报告; 返回落盘记录 (含服务端生成的 ts 毫秒)。

    author: 上报方简称 (workbuddy / tsp / tsp-cron / hermes / dsh ...), 看板据此区分来源。
    """
    record = {
        "ts": int(time.time() * 1000),
        "task": task,
        "status": status,
        "author": (author or "unknown").strip().lower()[:32] or "unknown",
        "content": content,
    }
    line = json.dumps(record, ensure_ascii=False)
    with _lock:
        p = _path(data_dir)
        with p.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        global _write_count
        _write_count += 1
        if _write_count >= PRUNE_EVERY:
            _write_count = 0
            _prune_locked(p)
    return record


def list_recent(
    data_dir: Path,
    days: int = MAX_DAYS,
    limit: int = 500,
    task: str | None = None,
    status: str | None = None,
) -> tuple[list[dict], int]:
    """单次读取文件, 返回 (过滤后倒序且截断到 limit 的记录, 文件内非空行总数)。

    total 语义 = 文件内非空行数 (含已过期但未 prune 的行), 与历史 count() 完全一致。
    单次遍历同时算 total 与过滤结果, 调用方无需再全量读一遍文件。
    """
    cutoff = (time.time() - days * 86400) * 1000  # 毫秒
    out: list[dict] = []
    total = 0
    p = _path(data_dir)
    if not p.exists():
        return [], 0
    try:
        with _lock, p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                total += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("ts", 0) < cutoff:
                    continue
                if task and rec.get("task") != task:
                    continue
                if status and rec.get("status") != status:
                    continue
                out.append(rec)
    except Exception as e:  # noqa: BLE001
        logger.warning("wb_task_store read failed: %s", e)
        return [], 0
    out.sort(key=lambda x: x.get("ts", 0), reverse=True)
    return out[:limit], total


def _prune_locked(p: Path) -> None:
    """(调用方需持锁) 保留近 MAX_DAYS 天 + 上限 MAX_RECORDS 条。"""
    cutoff = (time.time() - MAX_DAYS * 86400) * 1000
    kept: list[dict] = []
    try:
        with p.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("ts", 0) >= cutoff:
                    kept.append(rec)
    except FileNotFoundError:
        return
    except Exception as e:  # noqa: BLE001
        logger.warning("wb_task_store prune read failed: %s", e)
        return
    if len(kept) > MAX_RECORDS:
        kept.sort(key=lambda x: x.get("ts", 0))
        kept = kept[-MAX_RECORDS:]
    try:
        # 原子重写: 先写同目录临时文件, 再 os.replace 覆盖 —— 写第 N 行时崩溃
        # 也不会截断原文件丢失历史。本模块所有读写都在 _lock 下串行, 替换瞬间
        # 不存在并发读句柄, 故无需 replace_with_retry 的 Windows 读锁重试。
        tmp = p.with_name(p.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            for rec in kept:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, p)
    except Exception as e:  # noqa: BLE001
        logger.warning("wb_task_store prune write failed: %s", e)
