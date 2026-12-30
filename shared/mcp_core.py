#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一 MCP 协议层（0.8.0）

合并前：协议实现有两份，一份 707 行（``utility/scripts/mcp_server.py``），
一份嵌在 ``scripts/server.py`` + ``scripts/mcp_tools.py`` 的 ``handle()`` 里。
两边都是 JSON-RPC 2.0 的同一套骨架（initialize / tools/list / tools/call /
错误码 / id 透传），却各写一遍、错误文案与未知工具的码值都不一样。

本模块只保留**协议**，不含任何业务工具：

* 工具清单（``tools``）与处理器表（``handlers``）由调用方注册：
  购物组一套、账单组一套，两份 ``mcp_server`` 各自只留注册表。
* 两侧历史上存在的细节差异（未知工具的码值、未知方法的文案、通知是否回包、
  initialize 的 protocolVersion 来源、工具结果是否包成 content 块）全部做成
  参数，默认值即 0.7.2 线上的行为——**改造不改变任何对外可观察行为**。

传输
----
HTTP 模式下由各服务的 ``Handler`` 读 body、解析 JSON、交给 :meth:`McpServer.handle`；
stdio 模式下由薄壳逐行读写。协议层不碰 socket、不碰 stdout。

SSE
---
MCP Streamable HTTP 允许服务端用 ``text/event-stream`` 回包。0.7.2 两侧都只回
``application/json``，为不改变既有行为，SSE 默认关闭，仅当 ``MCP_SSE=1`` 且客户端
``Accept`` 明确接受 event-stream 时才启用（见 :func:`wants_sse` / :func:`sse_frame`）。
"""

import json
import os

DEFAULT_PROTOCOL = "2024-11-05"


# --------------------------------------------------------------------------
# JSON-RPC 消息构造
# --------------------------------------------------------------------------
def ok(rid, result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def err(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def text_result(text, is_error=False):
    """MCP 工具结果的标准形态：content 块数组。"""
    return {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}


def json_result(obj, is_error=False):
    """把 Python 对象序列化成 content 文本块（购物侧 0.7.x 的做法）。"""
    return text_result(json.dumps(obj, ensure_ascii=False, indent=2, default=str),
                       is_error=is_error)


# 错误码（JSON-RPC 2.0 标准 + 本项目沿用）
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603


# --------------------------------------------------------------------------
# 协议实现
# --------------------------------------------------------------------------
class McpServer:
    """一份 JSON-RPC 2.0 分发器，两侧各自实例化。

    参数（默认值 = 水电费侧 0.7.2 行为；购物侧显式传入不同的值）：

    name / version
        服务名与版本，用于 ``initialize`` 的 ``serverInfo``。``version`` 可以是
        字符串，也可以是返回字符串的函数（购物侧的版本来自仓库 ``VERSION`` 文件）。
    tools / handlers
        工具声明数组 与 ``{工具名: 处理器}``。
    call_handler
        如何调用处理器：默认 ``fn(args)``；购物侧传 ``lambda fn, args: fn(api, args)``。
    result_wrapper
        工具返回值 → ``content`` 块。``None`` 表示处理器自己返回完整结果
        （水电费侧历来如此）。
    notification_by_absent_id
        ``True``（水电费）：没有 ``id`` 视为通知、不回包；
        ``False``（购物）：只有 ``notifications/initialized`` 不回包。
    """

    def __init__(self, name, version, tools, handlers,
                 protocol_version=DEFAULT_PROTOCOL,
                 echo_client_protocol=False,
                 notification_by_absent_id=True,
                 call_handler=None,
                 result_wrapper=None,
                 unknown_tool_code=METHOD_NOT_FOUND,
                 unknown_tool_message="未知工具: {name}",
                 unknown_method_message="未知方法: {method}",
                 extra_methods=None,
                 exception_payload=None):
        self.name = name
        self.version = version
        self.tools = tools
        self.handlers = handlers
        self.protocol_version = protocol_version
        self.echo_client_protocol = echo_client_protocol
        self.notification_by_absent_id = notification_by_absent_id
        self.result_wrapper = result_wrapper
        self.unknown_tool_code = unknown_tool_code
        self.unknown_tool_message = unknown_tool_message
        self.unknown_method_message = unknown_method_message
        self.extra_methods = dict(extra_methods or {})
        self.call_handler = call_handler or (lambda fn, args: fn(args))
        # 未提供兜底时：保留原异常语义（SystemExit 表示「操作被拒绝」）
        self.exception_payload = exception_payload or self._default_exception_payload

    # ---- 内部 ----
    def _version(self):
        return self.version() if callable(self.version) else self.version

    @staticmethod
    def _default_exception_payload(exc):
        if isinstance(exc, SystemExit):
            return text_result("操作被拒绝：请检查用户名/家庭是否存在，以及是否有权限",
                               True)
        return text_result(f"{type(exc).__name__}: {exc}", True)

    def server_info(self):
        return {"name": self.name, "version": self._version()}

    def capabilities(self):
        return {"tools": {"listChanged": False}}

    # ---- 单条消息 ----
    def handle(self, msg):
        """处理一条 JSON-RPC 消息；返回响应 dict 或 None（通知、不回包）。"""
        if not isinstance(msg, dict):
            return err(None, INVALID_REQUEST, "无效请求")
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}
        # 两种通知判定口径：水电费按「有无 id」，购物按方法名
        is_notification = self.notification_by_absent_id and "id" not in msg

        if method == "initialize":
            version = (params.get("protocolVersion", DEFAULT_PROTOCOL)
                       if self.echo_client_protocol else self.protocol_version)
            result = {
                "protocolVersion": version,
                "capabilities": self.capabilities(),
                "serverInfo": self.server_info(),
            }
            return None if is_notification else ok(msg_id, result)

        if method in ("notifications/initialized", "initialized"):
            return None

        if method == "ping":
            return None if is_notification else ok(msg_id, {})

        if method == "tools/list":
            return None if is_notification else ok(msg_id, {"tools": self.tools})

        if method == "tools/call":
            return self._call_tool(msg_id, params)

        if method in self.extra_methods:
            if is_notification:
                return None
            return ok(msg_id, self.extra_methods[method](params))

        if is_notification:
            return None
        return err(msg_id, METHOD_NOT_FOUND,
                   self.unknown_method_message.format(method=method))

    def _call_tool(self, msg_id, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        fn = self.handlers.get(name)
        if fn is None:
            return err(msg_id, self.unknown_tool_code,
                       self.unknown_tool_message.format(name=name))
        try:
            raw = self.call_handler(fn, args)
            payload = self.result_wrapper(raw) if self.result_wrapper else raw
        except Exception as e:  # SystemExit 单独拦：utility.py 用 sys.exit(1) 表示拒绝
            payload = self.exception_payload(e)
        except SystemExit as e:
            # SystemExit 不是 Exception：不拦会一路穿出去把长驻 MCP 进程打死
            payload = self.exception_payload(e)
        return ok(msg_id, payload)

    # ---- 批量消息 ----
    def handle_batch(self, payload):
        """JSON-RPC batch：返回响应列表（通知与 None 结果被丢弃）。"""
        responses = []
        for msg in payload or []:
            if not isinstance(msg, dict):
                continue
            try:
                r = self.handle(msg)
            except Exception:
                if self.notification_by_absent_id and "id" not in msg:
                    continue
                r = err(msg.get("id"), INTERNAL_ERROR, "内部错误")
            if r is not None:
                responses.append(r)
        return responses


# --------------------------------------------------------------------------
# SSE（Streamable HTTP 可选传输）
# --------------------------------------------------------------------------
def sse_enabled():
    return (os.environ.get("MCP_SSE") or "").strip() in ("1", "true", "yes", "on")


def wants_sse(accept_header):
    """客户端是否明确要求 event-stream（且服务端开关打开）。"""
    if not sse_enabled():
        return False
    return "text/event-stream" in (accept_header or "").lower()


def sse_frame(payload):
    """把一条 JSON-RPC 响应/响应数组包成 SSE 帧（event: message + data 行）。"""
    data = json.dumps(payload, ensure_ascii=False, default=str)
    prefix = bytes((100, 97, 116, 97, 58, 32)).decode()
    body = ''.join(prefix + ln + chr(10) for ln in data.splitlines())
    return ('event: message' + chr(10) + body + chr(10)).encode('utf-8')
