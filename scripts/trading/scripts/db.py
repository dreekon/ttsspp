"""
统一数据库连接管理模块（DuckDB版）。

提供 get_conn() / release_conn() 以及 context manager 支持。
DB升级: SQLite → DuckDB (columnar, ~73%省空间)

用法：
    # 方式1：手动管理
    conn = get_conn()
    try:
        ...
    finally:
        release_conn(conn)

    # 方式2：context manager（推荐）
    with get_conn() as conn:
        ...
"""

import logging
import os
import duckdb
from contextlib import contextmanager
from typing import Generator

from config import settings

logger = logging.getLogger(__name__)

DB_PATH = settings.DB_PATH

# 远程模式开关: 数据迁移后本地不留数据, 采集写入切远程 StockDB
# 默认开启远程; 设 REMOTE_DB=0 回退本地 (调试用)
USE_REMOTE = os.environ.get("REMOTE_DB", "1") != "0"


def _create_conn():
    """创建连接: 远程模式返回远程适配器, 否则本地 DuckDB。"""
    if USE_REMOTE:
        try:
            from remote_conn import RemoteConn, STOCKDB_URL
            logger.info("db: 使用远程 StockDB 连接 (%s)", STOCKDB_URL)
            return RemoteConn()
        except Exception as e:
            logger.warning("db: 远程连接初始化失败(%s), 回退本地", e)
            return duckdb.connect(DB_PATH)
    return duckdb.connect(DB_PATH)


@contextmanager
def get_conn() -> Generator[duckdb.DuckDBPyConnection, None, None]:
    """获取数据库连接的 context manager。

    支持 with 语句自动提交/回滚和关闭。
    """
    conn = _create_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        logger.exception('get_conn: 数据库操作异常，执行回滚')
        try:
            # duckdb 在无活动事务时 rollback 会抛 TransactionException，需吞掉以免掩盖原始错误
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def release_conn(conn: duckdb.DuckDBPyConnection) -> None:
    """释放连接。手动管理模式下使用。"""
    try:
        conn.close()
    except Exception as e:
        logger.warning("Error closing database connection: %s", e)


def upsert_etf_index_map(conn, etf_code: str, **kwargs):
    """INSERT OR REPLACE 写入 etf_index_map，自动维护时效字段。

    Parameters
    ----------
    conn : duckdb.DuckDBPyConnection
        数据库连接
    etf_code : str
        ETF 代码（主键）
    **kwargs : 可选字段
        etf_name, index_name, sina_code, sina_index_code, ths_sector,
        category, data_available, note, tencent_code,
        valid_from, valid_to, status

    自动行为：
    - updated_at 设为当前时间
    - 若 valid_from 为 None 则设为当前日期
    - 若 status 为 None 则设为 'active'
    """
    from datetime import date, datetime

    now = datetime.now()
    today = date.today()

    # 填充默认值
    kwargs.setdefault("valid_from", today.isoformat())
    kwargs.setdefault("status", "active")
    kwargs.setdefault("data_available", 1)

    # 构建所有列
    cols = [
        "etf_code",
        "etf_name", "index_name", "sina_code", "sina_index_code",
        "ths_sector", "category", "data_available", "note", "tencent_code",
        "valid_from", "valid_to", "status", "updated_at",
    ]
    placeholders = ",".join("?" for _ in cols)

    values = []
    for c in cols:
        if c == "etf_code":
            values.append(etf_code)
        elif c == "updated_at":
            values.append(now.isoformat())
        else:
            values.append(kwargs.get(c))

    sql = f"INSERT OR REPLACE INTO etf_index_map ({','.join(cols)}) VALUES ({placeholders})"
    conn.execute(sql, values)
    logger.info("upsert_etf_index_map: etf_code=%s, valid_from=%s, status=%s",
                etf_code, kwargs.get("valid_from"), kwargs.get("status"))
