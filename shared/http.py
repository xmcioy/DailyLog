#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一 HTTP 响应与静态服务（0.8.0）

合并前两侧各有一套，且已经出现过行为漂移，最典型的是两条：

1. 302 重定向缺 ``Content-Length``：utility 早期因此出现「浏览器一直转圈」，
   修好后主站的 ``_send_redirect`` 仍然没带（因为主站 302 少，问题没暴露）。
2. 服务端没有 ``do_HEAD``：任何 ``HEAD`` 请求都被 ``BaseHTTPRequestHandler``
   回 501（线上表现为「HEAD /utility/ → 501 Not Implemented」）。

本模块把「怎么写一个响应」收敛成一份，两侧都只调用这里的函数：

* 序列化兜底（MySQL 的 DATETIME/DECIMAL vs SQLite 的 str/float）
* ``Content-Length`` 一律显式计算并发送
* ``HEAD`` 与 ``GET`` 同路由、只是不写响应体（``Content-Length`` 照常给出）
* 静态文件服务含路径白名单与分后缀缓存策略

约定：不改变任何既有响应体结构、状态码和错误文案——它们由调用方传入。
"""

import json
import mimetypes
import os
from pathlib import Path

# --------------------------------------------------------------------------
# JSON 序列化
# --------------------------------------------------------------------------
def json_default(obj):
    """MySQL 后端会把 DATETIME/DECIMAL 返回成对象，直接 dumps 会 TypeError。

    统一走这个兜底，保证 sqlite / mysql 双后端行为一致（0.2 起的老坑）。
    """
    import datetime
    import decimal
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    if isinstance(obj, decimal.Decimal):
        return float(obj)
    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", "replace")
    return str(obj)


def dumps(payload, **kw):
    kw.setdefault("ensure_ascii", False)
    return json.dumps(payload, default=json_default, **kw)


# --------------------------------------------------------------------------
# 写响应
# --------------------------------------------------------------------------
def is_head(handler) -> bool:
    """当前请求是否为 HEAD（由 do_HEAD 设置 ``_head_request`` 标记）。"""
    return bool(getattr(handler, "_head_request", False))


def cache_headers(cache_control=None, extra=None):
    """组装缓存相关响应头（dict）。"""
    out = {}
    if cache_control:
        out["Cache-Control"] = cache_control
    if extra:
        out.update(extra)
    return out


def send_bytes(handler, status, body, content_type, extra_headers=None,
               cache_control=None):
    """发送字节响应：Content-Length 恒等给出，HEAD 时不写 body。

    0.8.30：错误响应（``status >= 400``）一律发 ``Connection: close`` 并置
    ``close_connection``，主动掐断长连接。

    历史踩坑（实测可复现）：utility 的 Handler 声明 ``protocol_version = "HTTP/1.1"``
    启用长连接，而鉴权失败分支在读取请求体之前就 ``return``，``Content-Length``
    声明的那些字节留在 socket 缓冲区里；同一条连接上的下一个请求解析 requestline
    时读到这段残留，method 被解析成未知值，命中 ``__getattr__`` 的 ``do_`` 兜底
    返回 405。nginx 的 ``upstream keepalive`` 会复用连接，用户侧表现为
    「偶发 405 Method Not Allowed」（``deploy_all.sh`` 自检也会随机报错）。
    在错误响应上直接断开，脏连接就不可能回到复用池。
    """
    body = body or b""
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    if status >= 400:
        handler.close_connection = True
        handler.send_header("Connection", "close")
    if cache_control:
        handler.send_header("Cache-Control", cache_control)
    # extra_headers 支持 dict 或 [(k, v), ...]：Set-Cookie 可能有多条同名头，
    # 用 dict 会被覆盖，登出时必须用列表形式逐条发。
    items = (extra_headers.items() if isinstance(extra_headers, dict)
             else (extra_headers or []))
    for k, v in items:
        handler.send_header(k, v)
    handler.end_headers()
    if body and not is_head(handler):
        handler.wfile.write(body)


def send_json(handler, status, payload, extra_headers=None, cache_control=None):
    """JSON 响应（``application/json; charset=utf-8``）。"""
    body = dumps(payload).encode("utf-8")
    send_bytes(handler, status, body, "application/json; charset=utf-8",
               extra_headers=extra_headers, cache_control=cache_control)


def send_error_json(handler, status, message, extra_headers=None,
                    cache_control=None):
    """错误响应：``{"ok": false, "error": 文案}``（全站统一错误体）。"""
    send_json(handler, status, {"ok": False, "error": message},
              extra_headers=extra_headers, cache_control=cache_control)


def send_empty(handler, status, extra_headers=None, cache_control=None):
    """无响应体响应（202 / 204 / 405 等），显式 ``Content-Length: 0``。"""
    send_bytes(handler, status, b"", "text/plain; charset=utf-8",
               extra_headers=extra_headers, cache_control=cache_control)


# --------------------------------------------------------------------------
# 方法级响应（OPTIONS / 405）—— 两个子系统的 Handler 共用
# --------------------------------------------------------------------------
# 0.8.2 修：两侧 Handler 长期只实现了 GET/HEAD/POST，
# ``BaseHTTPRequestHandler`` 对未实现的方法（OPTIONS / PUT / DELETE /
# PATCH / TRACE）会直接回 ``501 Not Implemented``。CDN 预取、浏览器
# 预连接、监控探活都会发 OPTIONS，用户侧表现为「点页面莫名其妙 501」。
# 本站同源、无跨域需求，因此 OPTIONS 只回允许的方法，不带 CORS 头。
ALLOWED_METHODS = "GET, HEAD, POST, OPTIONS"


def send_options(handler):
    """OPTIONS → 204 + Allow（不鉴权：预检请求通常不带 Cookie）。"""
    send_empty(handler, 204, extra_headers={"Allow": ALLOWED_METHODS})


def send_method_not_allowed(handler):
    """其余未支持的方法 → 405 + Allow（语义正确，不再落到框架的 501）。"""
    send_empty(handler, 405, extra_headers={"Allow": ALLOWED_METHODS})


def send_redirect(handler, location, extra_headers=None, status=302,
                  cache_control=None):
    """重定向：**必须显式 ``Content-Length: 0``**。

    历史踩坑：只发 Location 不发 Content-Length 时，HTTP/1.1 长连接下客户端
    无法判断响应体何时结束，浏览器会一直转圈（utility 的登录跳转就这样挂过）。
    """
    extra = {"Location": location}
    extra.update(extra_headers or {})
    send_bytes(handler, status, b"", "text/plain; charset=utf-8",
               extra_headers=extra, cache_control=cache_control)


# --------------------------------------------------------------------------
# 路由分发表
# --------------------------------------------------------------------------
class RouteTable:
    """极简路由表：精确路径 O(1)、正则路径按添加顺序匹配。

    ``HEAD`` 自动回落到同路径的 ``GET`` 处理器（协议要求 HEAD 与 GET 同语义，
    只是不返回响应体），因此「HEAD 未实现 → 501」这类缺陷结构上不再出现。

    处理器统一签名 ``fn(handler, **params)``。
    """

    def __init__(self, name=""):
        self.name = name
        self._exact = {}   # (method, path) -> fn
        self._regex = []   # (method, compiled, fn)

    def add(self, method, patterns, fn):
        """注册路由。``patterns`` 可为单个字符串或列表；``^`` 开头视为正则。"""
        if isinstance(patterns, str):
            patterns = [patterns]
        method = method.upper()
        for p in patterns:
            if p.startswith("^"):
                import re
                self._regex.append((method, re.compile(p), fn))
            else:
                self._exact[(method, p)] = fn
        return self

    def match(self, method, path):
        """返回 ``(fn, params)``；未命中返回 ``(None, {})``。"""
        method = method.upper()
        for m in (method, "GET") if method == "HEAD" else (method,):
            fn = self._exact.get((m, path))
            if fn is not None:
                return fn, {}
            for rm, rx, rfn in self._regex:
                if rm != m:
                    continue
                hit = rx.match(path)
                if hit:
                    return rfn, hit.groupdict()
        return None, {}

    def dispatch(self, handler, method, path):
        """匹配并执行；返回 True 表示已处理。"""
        fn, params = self.match(method, path)
        if fn is None:
            return False
        fn(handler, **params)
        return True


# --------------------------------------------------------------------------
# 静态文件服务
# --------------------------------------------------------------------------
#: 分后缀默认缓存策略（图片长缓存、脚本每次校验、其余按浏览器默认）
CACHE_RULES = {
    ".png": "public, max-age=604800",
    ".jpg": "public, max-age=604800",
    ".jpeg": "public, max-age=604800",
    ".gif": "public, max-age=604800",
    ".svg": "public, max-age=604800",
    ".webp": "public, max-age=604800",
    ".ico": "public, max-age=604800",
    ".js": "no-cache, must-revalidate",
}


def decode_path(path):
    """URL 解码（含 + 号处理与非法百分号兜底）。"""
    import urllib.parse
    try:
        return urllib.parse.unquote(path)
    except Exception:
        return path


def is_within(child, parent) -> bool:
    """``child`` 是否位于 ``parent`` 之内（按路径层级，不是字符串前缀）。"""
    try:
        child = Path(os.path.abspath(str(child)))
        parent = Path(os.path.abspath(str(parent)))
    except Exception:
        return False
    if child == parent:
        return True
    try:
        return parent in child.parents
    except Exception:
        return False


def serve_static(handler, path, roots, cache_rules=None, not_found=True):
    """从 ``roots`` 白名单内提供静态文件。

    * 路径规范化 + 白名单双重校验（软链目标也要落在白名单内）
    * 命中即回 200，带 Content-Type / Content-Length / 缓存头
    * 未命中回 404（``not_found=False`` 时只返回 False，让调用方自己决定）

    返回 True 表示已写出响应。
    """
    roots = [Path(r) for r in roots]
    norm = os.path.normpath(decode_path(path).lstrip("/"))
    # 用 abspath 而非 resolve()：保留软链结构，才能识别 site/images → images/ 的映射
    full = Path(os.path.abspath(roots[0] / norm))
    if not any(is_within(full, r) for r in roots):
        if not not_found:
            return False
        handler.send_error(404)
        return True
    if not full.exists() or full.is_dir():
        if not not_found:
            return False
        handler.send_error(404)
        return True
    # 软链目标还需单独校验：防 site/images 软链被指到仓库外
    real = full.resolve()
    if not any(is_within(real, r.resolve()) for r in roots if r.exists()):
        if not not_found:
            return False
        handler.send_error(404)
        return True
    ctype = mimetypes.guess_type(str(full))[0] or "application/octet-stream"
    rules = cache_rules if cache_rules is not None else CACHE_RULES
    cache_control = rules.get(full.suffix)
    body = full.read_bytes()
    send_bytes(handler, 200, body, ctype, cache_control=cache_control)
    return True
