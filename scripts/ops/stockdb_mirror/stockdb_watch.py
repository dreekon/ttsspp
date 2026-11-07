#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS 侧持续 watcher（D12）。

旧行为：`nas_daily_sync.sh` 每天 16:10 启动，轮询 `.15` 的 ready 标记最多 6 小时，
超时就整轮失败。`.15` 的下载耗时在 20 分钟到 2 小时之间波动，固定“等到某个
时刻”既慢又脆。

新行为：watcher 常驻，每 `--interval` 秒读一次 `.15` 的 `sync_ready.json`：
  - ready 不可达 → 记日志，继续等；
  - `manifest_sha256` 与上次成功同步的指纹相同 → **no-op**；
  - 与当前已发布快照的 `source_manifest_sha256` 相同 → 只更新 last_seen；
  - 出现新指纹 → 触发一次同步（调用 `nas_daily_sync.sh`），成功后记 last_seen。

不再有“今天必须 ready，否则 6 小时超时”的语义：ready 只代表 `.15` 有新快照，
没有新快照就什么都不做。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
DEFAULT_BASE = Path("/vol1/1000/appdata/stockdb/snapshot")
DEFAULT_WIN = "http://10.10.10.15:8000"
DEFAULT_SYNC = "/vol1/1000/appdata/stockdb/nas_daily_sync.sh"


def log(message: str) -> None:
    print(f"[{datetime.now(CST).isoformat(timespec='seconds')}] {message}", flush=True)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def fetch_ready(url: str, timeout: float = 15.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"{url.rstrip('/')}/sync_ready.json", timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        log(f"ready 不可达: {exc}")
        return None
    if not isinstance(payload, dict):
        log(f"ready 格式异常: {payload!r}")
        return None
    return payload


def run_sync(script: str, manifest_sha: str) -> int:
    env = dict(os.environ)
    env["EXPECTED_MANIFEST_SHA"] = manifest_sha
    log(f"发现新快照 {manifest_sha[:12]}，触发同步: {script}")
    proc = subprocess.run(["/bin/bash", script], env=env, check=False)
    log(f"同步结束 rc={proc.returncode}")
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="持续监听 .15 快照并触发 NAS 同步")
    parser.add_argument("--win", default=os.environ.get("STOCKDB_MIRROR_URL", DEFAULT_WIN))
    parser.add_argument("--base", default=os.environ.get("STOCKDB_SNAPSHOT_DIR", str(DEFAULT_BASE)))
    parser.add_argument("--sync-script", default=os.environ.get("STOCKDB_SYNC_SCRIPT", DEFAULT_SYNC))
    parser.add_argument("--interval", type=float, default=300.0)
    parser.add_argument("--once", action="store_true", help="只检查一次（测试/手工）")
    args = parser.parse_args(argv)

    base = Path(args.base)
    last_seen_path = base / "last_seen.json"
    while True:
        ready = fetch_ready(args.win)
        if ready is None:
            if args.once:
                return 2
            time.sleep(args.interval)
            continue

        manifest_sha = str(ready.get("manifest_sha256") or "")
        if not manifest_sha:
            log(f"ready 缺 manifest_sha256，忽略: {ready}")
        else:
            last_seen = _read_json(last_seen_path)
            current = _read_json(base / "current.json")
            if manifest_sha == last_seen.get("manifest_sha256"):
                log(f"快照未变化 ({manifest_sha[:12]})，no-op")
            elif manifest_sha == current.get("source_manifest_sha256"):
                log(f"快照已发布 ({manifest_sha[:12]})，更新 last_seen")
                _atomic_json(
                    last_seen_path,
                    {"manifest_sha256": manifest_sha, "ready_ts": ready.get("ts"), "seen_at": datetime.now(CST).isoformat(timespec="seconds")},
                )
            else:
                rc = run_sync(args.sync_script, manifest_sha)
                if rc == 0:
                    _atomic_json(
                        last_seen_path,
                        {"manifest_sha256": manifest_sha, "ready_ts": ready.get("ts"), "seen_at": datetime.now(CST).isoformat(timespec="seconds")},
                    )
                else:
                    log(f"同步失败 rc={rc}，保留旧 last_seen，{args.interval:.0f}s 后重试")

        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
