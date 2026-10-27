#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺 GUI 控制客户端 — 经 SSH 端口转发访问 D:\\ths_agent.py 服务。

服务端（10.10.10.15）需要在交互桌面里启动:
    RDP 登录 → 双击 D:\\start_ths_agent.bat
本客户端通过 `ssh -L` 转发访问 127.0.0.1:7777。

用法:
    python ths_agent_client.py ping
    python ths_agent_client.py shot out.png
    python ths_agent_client.py windows
    python ths_agent_client.py click 700 400
    python ths_agent_client.py key ctrl+s
    python ths_agent_client.py type "hello"
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

SSH_HOST = "win10ltsc"
REMOTE_PORT = 7777
LOCAL_PORT = 17777


class ThsAgent:
    """经 SSH 隧道访问 Windows 上的 GUI 控制服务。"""

    def __init__(self, ssh_host: str = SSH_HOST, remote_port: int = REMOTE_PORT):
        self.ssh_host = ssh_host
        self.remote_port = remote_port
        self.local_port = LOCAL_PORT
        self._tunnel: subprocess.Popen | None = None

    # ---- 隧道管理 ----
    def start_tunnel(self) -> None:
        if self._tunnel and self._tunnel.poll() is None:
            return
        self._tunnel = subprocess.Popen(
            ["ssh", "-N", "-o", "ExitOnForwardFailure=yes",
             "-L", f"{self.local_port}:127.0.0.1:{self.remote_port}",
             self.ssh_host],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(30):
            time.sleep(0.2)
            if self._probe():
                return
        raise RuntimeError(
            f"隧道已建立但服务无响应。请先在 Windows 桌面启动 D:\\start_ths_agent.bat"
        )

    def stop_tunnel(self) -> None:
        if self._tunnel:
            self._tunnel.terminate()
            self._tunnel = None

    def _probe(self) -> bool:
        try:
            r = self._http("GET", "/ping", timeout=2)
            return bool(r and r.get("ok"))
        except Exception:
            return False

    # ---- HTTP ----
    def _http(self, method: str, path: str, payload: dict | None = None,
              timeout: float = 20, raw: bool = False):
        import requests
        url = f"http://127.0.0.1:{self.local_port}{path}"
        if method == "GET":
            r = requests.get(url, timeout=timeout)
        else:
            r = requests.post(url, json=payload or {}, timeout=timeout)
        r.raise_for_status()
        return r.content if raw else r.json()

    # ---- 端点 ----
    def ping(self) -> dict:
        self.start_tunnel()
        return self._http("GET", "/ping")

    def shot(self, out_path: str | Path) -> Path:
        self.start_tunnel()
        png = self._http("GET", "/shot", raw=True)
        p = Path(out_path)
        p.write_bytes(png)
        return p

    def windows(self) -> list[dict]:
        self.start_tunnel()
        return self._http("GET", "/windows")["windows"]

    def click(self, x: int, y: int, button: str = "left") -> dict:
        self.start_tunnel()
        return self._http("POST", "/click", {"x": x, "y": y, "button": button})

    def key(self, combo: str) -> dict:
        self.start_tunnel()
        return self._http("POST", "/key", {"keys": combo})

    def type_text(self, text: str) -> dict:
        self.start_tunnel()
        return self._http("POST", "/type", {"text": text})

    def scroll(self, delta: int = -3) -> dict:
        self.start_tunnel()
        return self._http("POST", "/scroll", {"delta": delta})

    def find_window(self, keyword: str) -> dict | None:
        for w in self.windows():
            if keyword in w["title"]:
                return w
        return None


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    a = ThsAgent()
    try:
        if cmd == "ping":
            print(json.dumps(a.ping(), ensure_ascii=False, indent=2))
        elif cmd == "shot":
            out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/ths_shot.png"
            print("已保存:", a.shot(out))
        elif cmd == "windows":
            for w in a.windows()[:40]:
                print(f"  hwnd={w['hwnd']:<10} {w['title'][:50]}")
        elif cmd == "click":
            print(a.click(int(sys.argv[2]), int(sys.argv[3]),
                          sys.argv[4] if len(sys.argv) > 4 else "left"))
        elif cmd == "key":
            print(a.key(sys.argv[2]))
        elif cmd == "type":
            print(a.type_text(sys.argv[2]))
        elif cmd == "scroll":
            print(a.scroll(int(sys.argv[2]) if len(sys.argv) > 2 else -3))
        else:
            print(__doc__)
            return 1
    finally:
        a.stop_tunnel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
