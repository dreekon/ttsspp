"""stockdb 镜像源 HTTP 服务 (Windows .15 侧)

把 D:\stockdb 下的 data / data1 / data2 三个分片通过 HTTP 暴露出来,
供 NAS 做增量同步。

路由:
  GET /manifest.txt            -> 清单 (每行 "<sha256> <size> <rel-path>")
  GET /<rel-path>              -> 文件本体, 支持 Range
  GET /health                  -> 健康检查 JSON
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else r"D:\stockdb")
PORT = int(sys.argv[2] if len(sys.argv) > 2 else 8000)
MANIFEST = ROOT / "manifest.txt"


class Handler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT), **kw)

    def log_message(self, fmt, *args):
        sys.stdout.write("%s %s\n" % (self.log_date_time_string(), fmt % args))
        sys.stdout.flush()

    def do_GET(self):
        if self.path == "/health":
            self._json({"status": "ok", "root": str(ROOT),
                        "manifest": MANIFEST.exists(),
                        "port": PORT})
            return
        if self.path in ("/manifest.txt", "/manifest"):
            if not MANIFEST.exists():
                self.send_error(HTTPStatus.NOT_FOUND, "manifest.txt not generated")
                return
            data = MANIFEST.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        super().do_GET()

    def _json(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    os.chdir(ROOT)
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("serving %s on 0.0.0.0:%d" % (ROOT, PORT), flush=True)
    print("manifest: %s (exists=%s)" % (MANIFEST, MANIFEST.exists()), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
