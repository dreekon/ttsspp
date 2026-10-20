#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
remote_conn.py — 远程 StockDB 连接适配器 (DuckDB 兼容接口 → HTTP API)

背景: 数据迁移后本地不留数据, 所有采集脚本的写入目标切到远程 StockDB (10.10.10.10:8000)。
方案: 提供与 duckdb 连接对象兼容的 execute/commit/close 接口, 底层转发到远程 /api/sql。
效果: 走 db.get_conn() 的采集脚本 (akshare_collect.py / collect_margin.py) 零改动切换。

用法:
    from remote_conn import RemoteConn
    conn = RemoteConn()
    conn.execute("INSERT INTO t VALUES (?, ?)", [1, 'x'])
    conn.commit()
"""
import logging

import requests

logger = logging.getLogger(__name__)

STOCKDB_URL = "http://10.10.10.10:8000"


class RemoteConn:
    """DuckDB 连接兼容对象, 转发到远程 StockDB /api/sql。

    支持: execute(sql, params) / commit() / rollback() / close()
    execute 返回 self (兼容链式), fetchone/fetchall 通过结果对象提供。
    """

    def __init__(self, url: str = STOCKDB_URL):
        self.url = url.rstrip("/")
        self._closed = False
        self._session = requests.Session()

    # ---- DuckDB 兼容接口 ----

    def execute(self, sql: str, params=None):
        if self._closed:
            raise RuntimeError("connection closed")
        payload = {"sql": sql}
        if params:
            # 统一转 list (tuple → list, 标量 → [标量])
            if isinstance(params, (list, tuple)):
                payload["params"] = list(params)
            else:
                payload["params"] = [params]
        r = self._session.post(f"{self.url}/api/sql", json=payload, timeout=120)
        if r.status_code != 200:
            raise RuntimeError(f"remote execute {r.status_code}: {r.text[:300]}")
        d = r.json()
        # 返回结果对象 (兼容 fetchone/fetchall)
        return _RemoteResult(d)

    def commit(self):
        # 远程每次 execute 即事务, 无需显式提交
        pass

    def rollback(self):
        # 远程无事务回滚, 记录日志即可
        logger.warning("RemoteConn.rollback called (no-op on remote)")

    def close(self):
        self._closed = True
        self._session.close()

    def cursor(self):
        """DuckDB 兼容: 返回 self (DuckDB cursor 即连接本身)"""
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False


class _RemoteResult:
    """远程查询结果: 兼容 fetchone/fetchall/description"""

    def __init__(self, data: dict):
        self.columns = data.get("columns", [])
        self.rows = data.get("rows", [])
        self._idx = 0

    def fetchone(self):
        if self._idx >= len(self.rows):
            return None
        row = self.rows[self._idx]
        self._idx += 1
        return row

    def fetchall(self):
        rows = self.rows[self._idx:]
        self._idx = len(self.rows)
        return rows

    @property
    def description(self):
        return [(c, None, None, None, None, None, None) for c in self.columns]


def make_remote_conn():
    """工厂: 返回远程连接对象 (供 db.get_conn 切换)"""
    return RemoteConn()