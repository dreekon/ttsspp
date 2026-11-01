# -*- coding: utf-8 -*-
"""写 sync_ready.json —— 但只有在「数据确实变了」时才写。

## 为什么加校验

原版无条件写 ready：只要编排器返回 0（哪怕是「6 次重试后放弃、没下到任何
新数据」），也会写 ready，NAS 见到就同步一次，用**旧数据覆盖 NAS 上好的数据**。

现在的判据是 manifest.txt 的指纹（行数 + 字节数 + mtime）。genman2.py 每次
都会重写 manifest，所以：
  - 真的有新数据 → 文件集合/大小变化 → 指纹变 → 写 ready
  - 上游没放数据 → manifest 内容与上次相同 → 指纹不变 → **不写 ready**

指纹单独存一份 prev_fingerprint.json，跨次运行可比。
"""

import hashlib
import json
import os
import sys
import time

MANIFEST = r"D:\stockdb\manifest.txt"
READY = r"D:\stockdb\sync_ready.json"
FP_FILE = r"D:\stockdb\prev_fingerprint.json"


def fingerprint(path: str) -> dict | None:
    """用「行数 + 字节数 + 内容摘要」算指纹。

    不用 mtime：genman2.py 每次都会重写文件，mtime 必然变化，会把
    「内容没变」误判成「数据变了」。
    """
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    lines = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            lines += chunk.count(b"\n")
    return {"lines": lines, "sha256": h.hexdigest()}


def main() -> int:
    cur = fingerprint(MANIFEST)
    if cur is None:
        print("[fail] manifest.txt 不存在，不写 ready")
        return 1

    prev = None
    if os.path.exists(FP_FILE):
        try:
            with open(FP_FILE, encoding="utf-8") as fh:
                prev = json.load(fh)
        except Exception:  # noqa: BLE001
            prev = None

    changed = prev is None or prev.get("sha256") != cur["sha256"]

    with open(FP_FILE, "w", encoding="utf-8") as fh:
        json.dump(cur, fh, ensure_ascii=False)

    if not changed:
        print(
            f"[skip] manifest 未变化 (lines={cur['lines']}, sha256={cur['sha256'][:12]}), "
            "不写 ready —— 上游没有新数据"
        )
        return 0

    data = {
        "ts": int(time.time()),
        "iso": time.strftime("%Y-%m-%d %H:%M:%S"),
        "manifest_lines": cur["lines"],
        "manifest_sha256": cur["sha256"],
    }
    with open(READY, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    print(f"[ok] ready marker written: {READY} {data}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
