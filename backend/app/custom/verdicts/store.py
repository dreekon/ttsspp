"""判据账本（verdicts）JSONL 存储层。

判据是用户自己写的一句话 + 方向 + 阈值 + 截止交易日 + 状态，属于「用户台账」，
**不进 ext 表**（否则会被因子/回测读到，违反语义与隐私边界）。落盘位置：
``data/user_data/verdicts.jsonl``，追加式 JSONL，与 ``alerts.jsonl`` 同类。

机器只做两件事（对齐 vibe-astock 的克制设计）：
  1. 到期提醒（按交易日，周末/节假日顺延到下一交易日）；
  2. 维护三态（pending / met / broken / dropped），由用户手动判定。

不算涨跌、不算胜率、不做 NLP 解析、不替用户下结论。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.market_time import CN_TZ

VALID_STATUS = ("pending", "met", "broken", "dropped")
VALID_TYPE = ("decision_point", "falsifier")

# 判据到期/锁定的时间边界（北京时间 09:15）。写盘时间用 UTC 存储，
# 比较时换算回 +08:00（CN_TZ 来自 tivelo_market_cn）。
MARKET_LOCK_HOUR = 9
MARKET_LOCK_MINUTE = 15


class VerdictStore:
    """线程安全的追加式 JSONL 存储。

    读取时全量载入（判据是个人台账，量级极小），写入时追加一行并原子重命名，
    避免与其它进程/线程交叉写坏文件。
    """

    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._path = self._data_dir / "user_data" / "verdicts.jsonl"
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def _ensure_dir(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def _load_all(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        records: list[dict[str, Any]] = []
        with self._path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    # 单行损坏不拖垮整表，跳过并继续读后续行。
                    continue
        return records

    def _append(self, records: list[dict[str, Any]]) -> None:
        self._ensure_dir()
        tmp = self._path.with_suffix(".jsonl.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp, self._path)

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            records = self._load_all()
        records.sort(key=lambda r: (r.get("due", ""), r.get("written_at", "")))
        return records

    def create(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            records = self._load_all()
            records.append(record)
            self._append(records)
        return record

    def resolve(self, verdict_id: str, status: str, *, updated_at: str | None = None) -> dict[str, Any] | None:
        if status not in VALID_STATUS:
            raise ValueError(f"非法状态: {status}")
        with self._lock:
            records = self._load_all()
            updated = False
            resolved: dict[str, Any] | None = None
            for rec in records:
                if rec.get("id") == verdict_id:
                    rec["status"] = status
                    rec["updated_at"] = updated_at or _utcnow_iso()
                    resolved = rec
                    updated = True
            if not updated:
                return None
            self._append(records)
        return resolved

    def delete(self, verdict_id: str) -> bool:
        with self._lock:
            records = self._load_all()
            kept = [r for r in records if r.get("id") != verdict_id]
            if len(kept) == len(records):
                return False
            self._append(kept)
        return True

    def mark_reminded(self, verdict_id: str, *, reminded_at: str | None = None) -> dict[str, Any] | None:
        """把判据标记为「已提醒」，去重用：到期后同一判据只提醒一次。

        返回更新后的记录；id 不存在返回 None。
        """
        with self._lock:
            records = self._load_all()
            for rec in records:
                if rec.get("id") == verdict_id:
                    rec["reminded"] = True
                    rec["reminded_at"] = reminded_at or _utcnow_iso()
                    self._append(records)
                    return rec
        return None


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def written_is_after_market_lock(written_at: str | None) -> bool:
    """判定写入时间是否晚于当日 09:15（北京时间）。

    晚于锁定时点的判据标「事后」，不进战绩统计。无写入时间时保守视为事后。
    """
    if not written_at:
        return True
    try:
        dt = datetime.fromisoformat(written_at)
    except ValueError:
        return True
    if dt.tzinfo is None:
        return True
    local = dt.astimezone(CN_TZ)
    return (local.hour, local.minute) > (MARKET_LOCK_HOUR, MARKET_LOCK_MINUTE)


def due_is_overdue(due: str, today: date) -> tuple[bool, int]:
    """判定判据是否到期（纯自然日判定，不含日历顺延）。

    规则：截止日 ``due`` 早于或等于今天即到期；``overdue_days`` = 距截止日
    经过的自然日数（0 = 今天到期）。周末/节假日顺延由调用方（routes 层）先
    算出「顺延后的有效到期日」再传入本函数，本函数保持纯函数、不依赖日历。

    返回 ``(is_due, overdue_days)``。
    """
    try:
        d = date.fromisoformat(due)
    except ValueError:
        return False, 0
    overdue = (today - d).days
    if overdue < 0:
        return False, overdue
    return True, overdue


def effective_due(due: str, today: date, is_trading: callable, next_trading: callable) -> str:
    """计算判据的有效到期日（含周末/节假日顺延）。

    若 ``due`` 落在非交易日，到期日顺延到其后最近的交易日；否则保持 ``due``。
    两个 callable 由 routes 层注入（惰性导入 trading_calendar），store 保持不依赖日历。

    - ``is_trading(d)`` → bool：d 是否交易日。
    - ``next_trading(d)`` → date：d 之后最近的交易日（无则返回 d）。
    """
    try:
        d = date.fromisoformat(due)
    except ValueError:
        return due
    # 已过期的判据无需顺延（保持原 due，overdue 照常计算）
    if (today - d).days > 0:
        return due
    if is_trading(d):
        return due
    nxt = next_trading(d)
    if nxt is None:
        return due
    return nxt.isoformat()
