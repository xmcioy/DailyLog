#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""极简单入口反代，模拟 docs/nginx.single-entry.conf.example 的路由规则。

  /utility/...  -> 127.0.0.1:18099  剥掉 /utility 前缀
  其余          -> 127.0.0.1:18787

只用于本地端到端验证，不参与部署。
"""
import http.client
import mimetypes
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

UP_UTIL = ("127.0.0.1", 18099)
UP_SHOP = ("127.0.0.1", 18787)
SITE_DIR = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2]) / "site"   # 模拟 nginx root
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _route(self):
        path = self.path
        if path == "/utility" or path.startswith("/utility/"):
            target = UP_UTIL
            path = path[len("/utility"):] or "/"
        else:
            target = UP_SHOP
        return target, path

    def _serve_static(self):
        """等价于 nginx root <repo>/site 的静态服务。"""
        rel = self.path.split("?", 1)[0].lstrip("/") or "index.html"
        target = (SITE_DIR / rel).resolve()
        if not str(target).startswith(str(SITE_DIR.resolve())) or not target.is_file():
            return False
        data = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self.send_response_only(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        return True

    def _proxy(self):
        if self.command in ("GET", "HEAD") and not self.path.startswith(("/api/", "/utility")):
            if self._serve_static():
                return
        target, path = self._route()
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None

        conn = http.client.HTTPConnection(*target, timeout=15)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Host"] = f"{target[0]}:{target[1]}"
        headers["X-Forwarded-For"] = "127.0.0.1"
        try:
            conn.request(self.command, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except Exception as e:
            self.send_response(502)
            msg = f"upstream error: {e}".encode()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)
            return
        finally:
            conn.close()

        self.send_response_only(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in HOP:
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_HEAD = _proxy


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", 18088), Handler)
    print("single-entry proxy on 127.0.0.1:18088", flush=True)
    srv.serve_forever()
