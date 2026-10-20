#!/usr/bin/env python3
"""每周日凌晨2:00 数据库VACUUM压缩"""
import logging
import os
from db import get_conn
from config import setup_logging, settings

LOG_DIR = os.path.expanduser("~/doc/audit")
log = logging.getLogger(__name__)


def main():
    before = os.path.getsize(settings.DB_PATH)
    with get_conn() as conn:
        conn.execute("VACUUM")
    after = os.path.getsize(settings.DB_PATH)
    saved = (1 - after/before) * 100
    if saved > 5:
        log.info("✅ VACUUM: %dKB → %dKB (-%.0f%%)", before/1024, after/1024, saved)


if __name__ == '__main__':
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="weekly_vacuum.log")
    main()
