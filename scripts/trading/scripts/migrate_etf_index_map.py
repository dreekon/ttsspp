#!/usr/bin/env python3
"""
迁移脚本：为 etf_index_map 表添加时效字段（幂等）。
用法：python3 migrate_etf_index_map.py
"""

import logging
import sqlite3
from db import get_conn, upsert_etf_index_map

log = logging.getLogger(__name__)


def _column_exists(conn: sqlite3.Connection, col: str) -> bool:
    """检查列是否已存在。"""
    rows = conn.execute("PRAGMA table_info(etf_index_map)").fetchall()
    return any(r[1] == col for r in rows)


def run_migration():
    with get_conn() as conn:
        # 1. valid_from DATE
        if not _column_exists(conn, "valid_from"):
            conn.execute("ALTER TABLE etf_index_map ADD COLUMN valid_from DATE")
            log.info("  + valid_from")
        else:
            log.info("  ~ valid_from 已存在，跳过")

        # 2. valid_to DATE
        if not _column_exists(conn, "valid_to"):
            conn.execute("ALTER TABLE etf_index_map ADD COLUMN valid_to DATE")
            log.info("  + valid_to")
        else:
            log.info("  ~ valid_to 已存在，跳过")

        # 3. status TEXT DEFAULT 'active'
        if not _column_exists(conn, "status"):
            conn.execute("ALTER TABLE etf_index_map ADD COLUMN status TEXT DEFAULT 'active'")
            log.info("  + status")
        else:
            log.info("  ~ status 已存在，跳过")

        # 4. updated_at TIMESTAMP
        if not _column_exists(conn, "updated_at"):
            conn.execute("ALTER TABLE etf_index_map ADD COLUMN updated_at TIMESTAMP")
            log.info("  + updated_at")
        else:
            log.info("  ~ updated_at 已存在，跳过")

        # 5. 使用 upsert_etf_index_map 重新写入现有数据（确保时效字段）
        rows = conn.execute(
            "SELECT etf_code, etf_name, index_name, sina_code, sina_index_code, "
            "ths_sector, category, data_available, note, tencent_code, "
            "valid_from, valid_to, status "
            "FROM etf_index_map"
        ).fetchall()
        cols = ["etf_code", "etf_name", "index_name", "sina_code", "sina_index_code",
                "ths_sector", "category", "data_available", "note", "tencent_code",
                "valid_from", "valid_to", "status"]
        for r in rows:
            kwargs = dict(zip(cols, r))
            etf_code = kwargs.pop("etf_code")
            # 移除 None 值让 upsert 使用默认值
            kwargs = {k: v for k, v in kwargs.items() if v is not None}
            upsert_etf_index_map(conn, etf_code, **kwargs)
        log.info("  已通过 upsert_etf_index_map 重新写入 %d 行", len(rows))

        # 6. 验证
        cols = [r[1] for r in conn.execute("PRAGMA table_info(etf_index_map)").fetchall()]
        log.info("  迁移完成。当前列：%s", ", ".join(cols))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    run_migration()
