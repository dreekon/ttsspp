#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB (10.10.10.10:7899) 统一读写客户端。

LGDB 是 stockdb 二进制 KV 库。HTTP 层只读，支持：
  - get: 精确读取
  - vals: 读取值集合

写入与删除必须走远端 SDK：
  - set / delete: rd.set(table, *keys, value) / rd.delete(table, *keys)
  - mset: pipe.mset(full_key, value) 入队后 pipe.do() 批量执行

本模块没有把 SDK 复制到本机；写操作通过 ssh 在远端执行固定 bootstrap 脚本，
业务数据放在 stdin JSON，避免把表名/key/value 拼进 shell。
"""
import json
import os
import shlex
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union

import requests

LGDB_URL = os.environ.get("LGDB_URL", "http://10.10.10.10:7899")
# 【2026-11-01 修正】读服务随主源回迁 NAS：LGDB 读端点由 10.10.10.15:7899 改回
#   10.10.10.10:7899（.15 降为备份并已停服，实测 .15 返回 HTTP 502）。
#   下方 LGDB_URL / LGDB_SDK_HOST 两处默认值同步更新；环境变量仍优先，
#   备份机切回只需 export LGDB_URL=... 不用改代码。
# 【2026-10-15 修正】LGDB 主源曾从 .10:7899 迁至 .15:7899（10-14 用户指令）。
# 写路径不再走 SSH→远端 SDK（.15 是 Windows VM、SSH 不可达），改为 NAS 本机
# python3 加载 pybao SDK，`stockdb.init(host='.15', port=7899)` 远程直连写入
# （2026-10-15 实测 mset/set/delete 均可用；.15 HTTP 层仍只读）。
# 【2026-10-26 修正】默认值此前两处都是错的，导致所有写库脚本静默失败：
#   1. LGDB_SSH_HOST 默认 "fnos-z5" —— 该 ssh 别名已于 2026-10-24 用户重命名为
#      "fnos"（HostName 10.10.10.10），旧名解析失败 → ssh exit=255。
#   2. LGDB_SDK_DIR 默认 /vol1/1000/data/digital/stockdb/pybao —— 那里只有
#      Windows 版 3.14t+stockdb.pyd（PE32+），NAS 是 Linux、python3 无法 import。
#      真正的 ELF 版在 /vol1/1000/appdata/stockdb/pybao/stockdb.abi3.so
#      （file: ELF 64-bit LSB shared object, x86-64）。
# 实测（2026-10-26）：len(日k)=19951433 读 OK；资金流水 set/read/delete OK。
LGDB_SSH_HOST = os.environ.get("LGDB_SSH_HOST", "fnos")  # SDK 所在主机（NAS）
LGDB_SDK_DIR = os.environ.get(
    "LGDB_SDK_DIR",
    "/vol1/1000/appdata/stockdb/pybao",
)
LGDB_SDK_HOST = os.environ.get("LGDB_SDK_HOST", "10.10.10.10")
LGDB_SDK_PORT = int(os.environ.get("LGDB_SDK_PORT", "7899"))


class LgdbError(RuntimeError):
    """LGDB 客户端统一异常。"""


def _normalize_keys(keys) -> List[str]:
    """接受字符串、tuple/list，统一转 key 层级字符串列表。"""
    if keys is None:
        return []
    if isinstance(keys, str):
        return [keys]
    if isinstance(keys, (tuple, list)) and len(keys) == 1 and isinstance(
        keys[0], (tuple, list)
    ):
        keys = keys[0]
    return [str(k) for k in keys]


def _coerce_op_result(value: Any) -> Any:
    """SDK 的 set/delete 计数会以 QueryResult 形式返回，JSON 化后是数字字符串。"""
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    if isinstance(value, list):
        return [_coerce_op_result(v) for v in value]
    return value


_REMOTE_SOURCE_TEMPLATE = r"""
import json
import sys
import traceback

sys.path.insert(0, __SDK_DIR__)
import stockdb

# 直连 LGDB 主机（旧版默认连 localhost；LGDB 迁出本机后必须显式 init）
rd = stockdb.init(host=__SDK_HOST__, port=int(__SDK_PORT__), socket_timeout=8)


def to_jsonable(x):
    if isinstance(x, dict):
        return {str(k): to_jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [to_jsonable(v) for v in x]
    if x is None or isinstance(x, (str, int, float, bool)):
        return x
    try:
        return str(x)
    except Exception:
        return None


def run():
    payload = json.load(sys.stdin)
    op = payload["op"]
    if op == "set":
        result = rd.set(
            payload["table"],
            *[str(k) for k in payload["keys"]],
            payload["value"],
        )
    elif op == "mset":
        pipe = rd.pipe()
        for item in payload["items"]:
            full_key = ":".join([str(item["table"])] + [str(k) for k in item["keys"]])
            pipe.mset(full_key, item["value"])
        result = pipe.do()
    elif op == "delete":
        result = rd.delete(
            payload["table"],
            *[str(k) for k in payload.get("keys", [])],
        )
    else:
        raise ValueError("unsupported op: {0}".format(op))
    print(json.dumps({"ok": True, "result": to_jsonable(result)}, ensure_ascii=False))


try:
    run()
except Exception:
    print(
        json.dumps(
            {"ok": False, "error": traceback.format_exc(limit=3)},
            ensure_ascii=False,
        )
    )
"""


class LgdbClient:
    """LGDB 统一客户端。

    get/vals 走 HTTP；set/mset/delete 通过 ssh 调用远端 SDK。
    """

    def __init__(
        self,
        url: Optional[str] = None,
        ssh_host: Optional[str] = None,
        sdk_dir: Optional[str] = None,
        http_timeout: Union[float, Tuple[float, float]] = (5.0, 30.0),
        ssh_timeout: float = 60.0,
    ) -> None:
        self.url = (url or LGDB_URL).rstrip("/")
        self.ssh_host = ssh_host or LGDB_SSH_HOST
        self.sdk_dir = sdk_dir or LGDB_SDK_DIR
        self.http_timeout = http_timeout
        self.ssh_timeout = ssh_timeout
        self._session = requests.Session()

    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "LgdbClient":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ---------- HTTP 读 ----------

    def get(self, table: str, *keys) -> Any:
        """按 表:key[:key2] 精确读取，返回服务端 JSON 值。"""
        return self._http("get", table, _normalize_keys(keys))

    def vals(
        self,
        table: str,
        *keys,
        ap: Optional[str] = None,
        num: Optional[Union[int, str]] = None,
    ) -> Any:
        """读取值集合；ap 服务端投影，num 服务端条数/切片。"""
        params: Dict[str, Any] = {}
        if ap:
            params["ap"] = ap
        if num is not None:
            params["num"] = num
        return self._http("vals", table, _normalize_keys(keys), params=params)

    def vals_prefix(self, table: str, *keys) -> List[Any]:
        """按前缀读值集合。

        LGDB 两层 key 的 vals 需要使用通配路径，例如：
          vals_prefix("日k", "159915") -> 日k:159915:*
          vals_prefix("每日板块", "2026-08-26") -> 每日板块:2026-08-26:*
          vals_prefix("每日情绪") -> 每日情绪:*
        """
        path_parts = [str(table)] + [str(k) for k in keys]
        path = ":".join(path_parts)
        if not path.endswith("*"):
            path += ":*"
        return self._http("vals", table, [], path=path)

    def keys(self, table: str, prefix: str = "*") -> List[str]:
        """枚举 table 下指定前缀的 key 完整路径。"""
        path = str(table) + ":" + str(prefix)
        return self._http("keys", table, [], path=path)

    def len_table(self, table: str) -> int:
        """按 LGDB len 返回全表条数；深层表 keys/vals 可能为空，count 必须用 len。"""
        return int(self._http("len", table, []))

    def _http(
        self,
        cmd: str,
        table: str,
        keys: List[str],
        params: Optional[Dict[str, Any]] = None,
        path: Optional[str] = None,
    ) -> Any:
        if path is None:
            path = ":".join([str(table)] + keys)
        query: Dict[str, Any] = {"cmd": cmd, "t": path, "json": "1"}
        if params:
            query.update(params)
        try:
            resp = self._session.get(
                self.url,
                params=query,
                timeout=self.http_timeout,
            )
        except requests.exceptions.Timeout as e:
            raise LgdbError(
                "LGDB HTTP timeout cmd={0} t={1}: {2}".format(cmd, path, e)
            ) from e
        except requests.exceptions.RequestException as e:
            raise LgdbError(
                "LGDB HTTP failed cmd={0} t={1}: {2}".format(cmd, path, e)
            ) from e
        if resp.status_code != 200:
            raise LgdbError(
                "LGDB HTTP {0} cmd={1} t={2}: {3}".format(
                    resp.status_code,
                    cmd,
                    path,
                    resp.text[:300],
                )
            )
        try:
            data = resp.json()
        except ValueError as e:
            raise LgdbError(
                "LGDB HTTP bad JSON cmd={0} t={1}: {2}".format(cmd, path, e)
            ) from e
        if isinstance(data, dict) and data.get("error"):
            raise LgdbError(
                "LGDB HTTP error cmd={0} t={1}: {2}".format(
                    cmd, path, str(data.get("error"))[:300]
                )
            )
        return data

    # ---------- 远端 SDK 写/删 ----------

    def set(self, table: str, *args) -> Any:
        """幂等写入一条：set(table, key1, key2, value)。"""
        if len(args) < 2:
            raise LgdbError("set requires at least one key and one value")
        value = args[-1]
        keys = _normalize_keys(args[:-1])
        return self._run_remote(
            {"op": "set", "table": table, "keys": keys, "value": value}
        )

    def mset(self, entries: Iterable[Any]) -> Any:
        """通过 pipe.mset 批量写入。

        entries 支持两种形式：
          {"table": "...", "keys": [...], "value": {...}}
          (table, keys, value)
        """
        normalized = []
        for entry in entries:
            if isinstance(entry, dict):
                table = entry["table"]
                keys = entry.get("keys", [])
                value = entry["value"]
            elif isinstance(entry, (tuple, list)) and len(entry) == 3:
                table, keys, value = entry
            else:
                raise LgdbError(
                    "mset entry must be dict(table/keys/value) or (table, keys, value)"
                )
            normalized.append(
                {
                    "table": str(table),
                    "keys": _normalize_keys(keys),
                    "value": value,
                }
            )
        if not normalized:
            return []
        return self._run_remote({"op": "mset", "items": normalized})

    def delete(self, table: str, *keys) -> Any:
        """按 表:key[:key2] 删除精确记录。"""
        return self._run_remote(
            {"op": "delete", "table": table, "keys": _normalize_keys(keys)}
        )

    def _run_remote(self, payload: Dict[str, Any]) -> Any:
        """SDK 写/删：SSH 到 NAS（SDK 所在主机），由 NAS python3 加载 pybao SDK
        并 `stockdb.init(host=<LGDB_SDK_HOST>)` 远程直连 LGDB 执行写入。

        沿革：2026-10-14 旧实现连接的 .10:7899 曾被删除，主源迁至 .15（Windows VM，
        SSH 不可达，但 SDK init() 支持远程 host 参数，2026-10-15 实测 mset/set/delete
        可用）；2026-11-01 读服务随主源回迁 NAS，SDK 直连目标随之改回 .10:7899。
        payload {"op": "set"|"mset"|"delete", ...}，返回值结构与旧版一致。
        """
        source = _REMOTE_SOURCE_TEMPLATE.replace(
            "__SDK_DIR__", json.dumps(self.sdk_dir)
        ).replace("__SDK_HOST__", json.dumps(LGDB_SDK_HOST)).replace(
            "__SDK_PORT__", str(LGDB_SDK_PORT)
        )
        cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            self.ssh_host,
            "python3 -c " + shlex.quote(source),
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=json.dumps(payload, ensure_ascii=False, default=str).encode(
                    "utf-8"
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.ssh_timeout,
            )
        except subprocess.TimeoutExpired as e:
            raise LgdbError(
                "LGDB SSH timeout host={0} op={1}: {2}".format(
                    self.ssh_host, payload.get("op"), e
                )
            ) from e
        except OSError as e:
            raise LgdbError(
                "LGDB SSH launch failed host={0}: {1}".format(self.ssh_host, e)
            ) from e
        if proc.returncode != 0:
            raise LgdbError(
                "LGDB SSH exit={0} host={1} op={2}: {3}".format(
                    proc.returncode,
                    self.ssh_host,
                    payload.get("op"),
                    proc.stderr.decode("utf-8", errors="replace")[:300],
                )
            )
        try:
            data = json.loads(proc.stdout.decode("utf-8"))
        except ValueError as e:
            raise LgdbError(
                "LGDB SSH bad JSON host={0} op={1}: {2}".format(
                    self.ssh_host, payload.get("op"), e
                )
            ) from e
        if not data.get("ok"):
            raise LgdbError(
                "LGDB SSH op failed host={0} op={1}: {2}".format(
                    self.ssh_host,
                    payload.get("op"),
                    str(data.get("error"))[:500],
                )
            )
        return _coerce_op_result(data.get("result"))


def make_client() -> LgdbClient:
    """工厂函数，便于脚本快捷创建客户端。"""
    return LgdbClient()


if __name__ == "__main__":
    raise SystemExit("lgdb_client.py is a helper module, not a standalone script")
