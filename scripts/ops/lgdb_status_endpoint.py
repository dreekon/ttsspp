"""LGDB 状态端点 (10.10.10.15:7898) —— 给 TSP 日报提供 stockdb 服务/同步状态。

为什么需要
----------
2026-10-23 实测: stockdb 服务 17:05 启动失败退出, 7899 断连 5.5 小时,
但 TSP 的数据采集日报仍显示「日K ✅」(因为数据停在当天, 日报只比对日期)。
服务挂了没人知道 —— 这个端点就是让「服务层 + 同步层」可被日报读到。

暴露三层:
  1. service  —— 计划任务状态 / 进程 / 7899 端口
  2. sync     —— stockdb_sync.log 最后一次同步的 rc/耗时/分片完成度
  3. shards   —— 各分片 disable 标记与文件数

用法
----
    python lgdb_status_endpoint.py            # 前台跑, 监听 0.0.0.0:7898
    python lgdb_status_endpoint.py --port N

只读: 不修改任何文件, 不启停任何服务。
"""
from __future__ import annotations

import json
import re
import socket
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STOCKDB_DIR = Path(r"D:\stockdb")
SYNC_LOG = STOCKDB_DIR / "stockdb_sync.log"
STOCKDB_LOG = STOCKDB_DIR / "log.txt"
SHARDS = ("data", "data1", "data2", "data3")
PORT = 7898

# 从 sync 日志里抓的关键行
_RE_DONE = re.compile(r"^\[([\d\-: ]+)\] orchestrator done rc=(-?\d+)", re.M)
_RE_FINISHED = re.compile(r"^\[([\d\-: ]+)\] sync finished: (.+)$", re.M)
# 实际日志行: "  verify data3  -> not-complete" (行首有缩进, 中间多空格)。
# 旧正则用 ^\s+ 锚定行首会漏掉, 改为不锚定行首 + 灵活空白。
_RE_VERIFY = re.compile(r"verify\s+(\w+)\s*->\s*(\S+)", re.M)
_RE_DOWN = re.compile(r"down=(\d+)min")
_RE_SIZE = re.compile(r"size=([\d.]+)GB")
_RE_DELTA = re.compile(r"delta=([+\-][\d.]+)MB")
_RE_DONE_SHARDS = re.compile(r"done=\[([^\]]*)\]")
_RE_PENDING = re.compile(r"pending=\[([^\]]*)\]")
_RE_RETRIES = re.compile(r"retries=(\d+)/(\d+)")


def _run_ps(cmd: str, timeout: int = 20) -> str:
    """跑 PowerShell 并返回 stdout。失败返回空串(调用方降级)。"""
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return (r.stdout or "").strip()
    except Exception:
        return ""


def probe_service() -> dict:
    """计划任务状态 + 进程 + 7899 端口。"""
    out: dict = {"task_state": None, "last_result": None, "process_running": False, "port_7899": False}
    ps = _run_ps(
        "$t = Get-ScheduledTask -TaskName stockdb-service -ErrorAction SilentlyContinue; "
        "if ($t) { $i = Get-ScheduledTaskInfo -TaskName stockdb-service; "
        "Write-Output ('STATE=' + $t.State); Write-Output ('RESULT=' + $i.LastTaskResult) }"
    )
    for line in ps.splitlines():
        line = line.strip()
        if line.startswith("STATE="):
            out["task_state"] = line[6:]
        elif line.startswith("RESULT="):
            try:
                out["last_result"] = int(line[7:])
            except ValueError:
                out["last_result"] = line[7:]
    proc = _run_ps(
        "$p = Get-Process stockdb -ErrorAction SilentlyContinue; "
        "if ($p) { Write-Output ('PID=' + $p.Id + ';START=' + $p.StartTime.ToString('s')) }"
    )
    if proc.startswith("PID="):
        out["process_running"] = True
        parts = dict(kv.split("=", 1) for kv in proc.split(";") if "=" in kv)
        out["pid"] = parts.get("PID")
        out["started_at"] = parts.get("START")
    # 端口: 用 python 自己连, 避免再起一次 powershell
    try:
        with socket.create_connection(("127.0.0.1", 7899), timeout=3):
            out["port_7899"] = True
    except OSError:
        out["port_7899"] = False
    return out


def probe_sync() -> dict:
    """从 stockdb_sync.log 解析最后一次同步结果。"""
    out: dict = {
        "log_exists": SYNC_LOG.exists(),
        "last_rc": None, "finished_at": None, "finished_reason": None,
        "down_min": None, "size_gb": None, "delta_mb": None,
        "done_shards": [], "pending_shards": [], "retries": None,
        "verify": {},
    }
    if not out["log_exists"]:
        return out
    try:
        # 只读尾部, 避免大文件全量读
        text = SYNC_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out

    dones = _RE_DONE.findall(text)
    if dones:
        out["finished_at"], out["last_rc"] = dones[-1][0], int(dones[-1][1])
    fin = _RE_FINISHED.findall(text)
    if fin:
        out["finished_reason"] = fin[-1][1].strip()[:300]
    # 分片 verify 取最后一次出现
    for shard, status in _RE_VERIFY.findall(text):
        out["verify"][shard] = status
    # 最后一个进度行的指标
    tail = text[-4000:]
    if m := _RE_DOWN.search(tail):
        out["down_min"] = int(m.group(1))
    if m := _RE_SIZE.search(tail):
        out["size_gb"] = float(m.group(1))
    if m := _RE_DELTA.search(tail):
        out["delta_mb"] = float(m.group(1))
    if m := _RE_DONE_SHARDS.search(tail):
        out["done_shards"] = [s for s in m.group(1).split(",") if s]
    if m := _RE_PENDING.search(tail):
        out["pending_shards"] = [s for s in m.group(1).split(",") if s]
    if m := _RE_RETRIES.search(tail):
        out["retries"] = f"{m.group(1)}/{m.group(2)}"
    return out


def probe_shards() -> dict:
    """各分片: 是否 COMPLETE(disable 标记) / 文件数 / 大小。"""
    out: dict = {}
    for name in SHARDS:
        d = STOCKDB_DIR / name
        item = {"exists": d.is_dir(), "complete": (d / "disable").exists(), "files": 0, "size_gb": 0.0}
        if item["exists"]:
            try:
                files = [p for p in d.iterdir() if p.is_file()]
                item["files"] = len(files)
                item["size_gb"] = round(sum(p.stat().st_size for p in files) / 1024**3, 2)
            except OSError:
                pass
        out[name] = item
    return out


def probe_errors() -> dict:
    """log.txt 最近的 leveldb 错误数 (data3 空目录会持续报)。"""
    out = {"log_exists": STOCKDB_LOG.exists(), "leveldb_errors": 0, "last_error": None}
    if not out["log_exists"]:
        return out
    try:
        text = STOCKDB_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    errs = [ln for ln in text.splitlines() if "open leveldb failed" in ln]
    out["leveldb_errors"] = len(errs)
    if errs:
        out["last_error"] = errs[-1].strip()[:200]
    return out


def collect() -> dict:
    return {
        "as_of": datetime.now().isoformat(timespec="seconds"),
        "host": "10.10.10.15",
        "service": probe_service(),
        "sync": probe_sync(),
        "shards": probe_shards(),
        "errors": probe_errors(),
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path.split("?")[0] not in ("/status", "/"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"use /status"}')
            return
        try:
            body = json.dumps(collect(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
        except Exception as e:  # noqa: BLE001
            body = json.dumps({"error": str(e)[:200]}, ensure_ascii=False).encode("utf-8")
            self.send_response(500)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静音访问日志, 避免刷屏
        pass


def main() -> int:
    port = PORT
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"lgdb-status listening on 0.0.0.0:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
