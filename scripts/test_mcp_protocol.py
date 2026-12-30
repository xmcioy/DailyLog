#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP 协议层测试（0.8.0 新增，纯进程内、不连网络、不碰数据库）

覆盖 shared.mcp_core 的协议语义，以及**两个子系统各自注册后的可观察行为**——
0.8.0 把两份协议实现合并成一份，最大的风险就是「合并后某一侧的文案/码值变了」，
所以这里按侧分别断言，任何一处漂移都会红。

用例分组：
  A. shared.mcp_core 通用语义：initialize / ping / tools.list / tools.call /
     id 透传 / 未知方法 / 未知工具 / batch / SSE 帧格式
  B. 购物侧（scripts/mcp_tools.py）：协议版本不回显客户端、通知只认
     notifications/initialized、未知工具 -32602、结果包成 content 块、
     异常落成 isError 文本、resources/prompts 返回空集合
  C. 账单侧（utility/scripts/mcp_server.py）：initialize 回显客户端协议版本、
     无 id 即通知、未知工具 -32601、工具结果原样返回、SystemExit 被兜住

用法：
  python3 scripts/test_mcp_protocol.py         # 退出码 0 全通过 / 1 有失败
  python3 scripts/test_mcp_protocol.py -v
"""
import argparse
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "utility" / "scripts"))

import shared.mcp_core as core  # noqa: E402

RESULTS = []
VERBOSE = False


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f"  -> {detail}" if detail and not cond else ""))
    return cond


def case(fn):
    try:
        fn()
    except Exception:
        RESULTS.append((fn.__name__, False, "异常: " + traceback.format_exc(limit=2)))
        print(f"  [FAIL] {fn.__name__} 抛出异常")
        if VERBOSE:
            traceback.print_exc()


# --------------------------------------------------------------------------
# A. 通用协议语义
# --------------------------------------------------------------------------
def t_core_generic():
    print("A. shared.mcp_core 通用语义")

    def dummy(args):
        return {"echo": args}

    def boom(args):
        raise ValueError("坏的参数")

    def bye(args):
        sys.exit(1)

    srv = core.McpServer("demo", "9.9.9", tools=[{"name": "dummy"}],
                         handlers={"dummy": dummy, "boom": boom, "bye": bye},
                         echo_client_protocol=True,
                         notification_by_absent_id=True,
                         result_wrapper=None)

    r = srv.handle({"jsonrpc": "2.0", "id": 7, "method": "initialize",
                    "params": {"protocolVersion": "2025-01-01"}})
    check("initialize 回显客户端协议版本（echo_client_protocol=True）",
          r["result"]["protocolVersion"] == "2025-01-01", str(r))
    check("initialize 带 serverInfo", r["result"]["serverInfo"] ==
          {"name": "demo", "version": "9.9.9"}, str(r["result"]["serverInfo"]))

    check("id 透传（数字）", srv.handle({"id": 42, "method": "ping"})["id"] == 42)
    check("id 透传（字符串）", srv.handle({"id": "abc", "method": "ping"})["id"] == "abc")

    r = srv.handle({"id": 1, "method": "tools/list"})
    check("tools/list 返回注册的工具", r["result"]["tools"] == [{"name": "dummy"}], str(r))

    r = srv.handle({"id": 2, "method": "tools/call",
                    "params": {"name": "dummy", "arguments": {"x": 1}}})
    check("tools/call 结果原样返回（result_wrapper=None）",
          r["result"] == {"echo": {"x": 1}}, str(r))

    r = srv.handle({"id": 3, "method": "tools/call", "params": {"name": "boom"}})
    check("处理器异常落成 isError 结果", r["result"]["isError"] is True, str(r))
    check("异常文案含异常类型", "ValueError" in r["result"]["content"][0]["text"], str(r))

    r = srv.handle({"id": 4, "method": "tools/call", "params": {"name": "bye"}})
    check("SystemExit 被兜住（不会杀掉进程）", r["result"]["isError"] is True, str(r))

    r = srv.handle({"id": 5, "method": "no/such/method"})
    check("未知方法 -> -32601", r["error"]["code"] == core.METHOD_NOT_FOUND, str(r))

    check("无 id 的消息按通知处理（notification_by_absent_id=True）",
          srv.handle({"method": "ping"}) is None)

    batch = srv.handle_batch([
        {"id": 11, "method": "ping"},
        {"method": "notifications/initialized"},
        {"id": 12, "method": "tools/list"},
    ])
    check("batch 丢弃通知、保留响应", [x["id"] for x in batch] == [11, 12], str(batch))

    frame = core.sse_frame({"a": 1})
    check("SSE 帧以 event: message 开头", frame.startswith(b"event: message"), frame[:40])
    data_lines = [ln for ln in frame.decode().splitlines() if ln.startswith("data" + chr(58))]
    check("SSE 帧含单条 data 行且可解析为 JSON",
          len(data_lines) == 1 and json.loads(data_lines[0][5:]) == {"a": 1},
          frame[:80])
    check("SSE 默认关闭（MCP_SSE 未设置时 wants_sse=False）",
          core.wants_sse("text/event-stream") is False)


# --------------------------------------------------------------------------
# B. 购物侧
# --------------------------------------------------------------------------
def t_shopping_side():
    print("B. 购物侧（scripts/mcp_tools.py）")
    import mcp_tools as M
    import version as version_info

    def api(method, path, payload=None, timeout=30):
        return {"ok": True, "path": path}

    r = M.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-01-01"}}, api)
    check("购物侧 initialize 用服务端协议版本",
          r["result"]["protocolVersion"] == M.PROTOCOL_VERSION, str(r["result"]))
    check("购物侧 serverInfo 带版本号（来自 VERSION 文件）",
          r["result"]["serverInfo"]["version"] == version_info.get_version(),
          str(r["result"]["serverInfo"]))

    check("购物侧 notifications/initialized 不回包",
          M.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, api) is None)

    r = M.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"}, api)
    check("购物侧 ping 回空 result", r["result"] == {}, str(r))

    r = M.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, api)
    names = [t["name"] for t in r["result"]["tools"]]
    check("购物侧工具表非空", len(names) > 0, str(names[:3]))
    check("购物侧工具表含 whoami", "whoami" in names, str(names))

    r = M.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": "no_such_tool", "arguments": {}}}, api)
    check("购物侧未知工具 -> -32602", r["error"]["code"] == -32602, str(r))
    check("购物侧未知工具文案保持「未知工具: x」",
          r["error"]["message"] == "未知工具: no_such_tool", r["error"]["message"])

    r = M.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                  "params": {"name": "whoami", "arguments": {}}}, api)
    payload = json.loads(r["result"]["content"][0]["text"])
    check("购物侧工具结果包成 content 文本块（可 JSON 解析）", isinstance(payload, dict),
          str(r["result"])[:120])
    check("购物侧 isError=False", r["result"]["isError"] is False)

    r = M.handle({"jsonrpc": "2.0", "id": 6, "method": "resources/list"}, api)
    check("购物侧 resources/list 返回空集合", r["result"] == {"resources": []}, str(r))
    r = M.handle({"jsonrpc": "2.0", "id": 7, "method": "prompts/list"}, api)
    check("购物侧 prompts/list 返回空集合", r["result"] == {"prompts": []}, str(r))

    r = M.handle({"jsonrpc": "2.0", "id": 8, "method": "x/y"}, api)
    check("购物侧未知方法文案保持「不支持的方法: x」",
          r["error"]["message"] == "不支持的方法: x/y", r["error"]["message"])


# --------------------------------------------------------------------------
# C. 账单侧
# --------------------------------------------------------------------------
def t_utility_side():
    print("C. 账单侧（utility/scripts/mcp_server.py）")
    import mcp_server as M

    r = M.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-01-01"}})
    check("账单侧 initialize 回显客户端协议版本",
          r["result"]["protocolVersion"] == "2025-01-01", str(r["result"]))
    r = M.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}})
    check("账单侧 initialize 缺省协议版本 2024-11-05",
          r["result"]["protocolVersion"] == M.DEFAULT_PROTOCOL, str(r["result"]))
    check("账单侧 serverInfo 版本来自仓库 VERSION",
          r["result"]["serverInfo"]["version"] == M.SERVER_VERSION, str(r["result"]["serverInfo"]))

    check("账单侧无 id 的 ping 视为通知不回包",
          M.handle({"jsonrpc": "2.0", "method": "ping"}) is None)
    r = M.handle({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    check("账单侧带 id 的 ping 回空 result", r["result"] == {}, str(r))

    r = M.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
    names = [t["name"] for t in r["result"]["tools"]]
    check("账单侧工具表非空", len(names) > 0, str(names[:3]))
    check("账单侧工具表含 add_bill", "add_bill" in names, str(names))

    r = M.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                  "params": {"name": "no_such_tool", "arguments": {}}})
    check("账单侧未知工具 -> -32601", r["error"]["code"] == -32601, str(r))

    # list_families 缺少 user：工具返回的就是完整结果块（历史口径）
    r = M.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                  "params": {"name": "list_families", "arguments": {}}})
    check("账单侧工具结果原样返回（不再二次包装）",
          "content" in r["result"] and "isError" in r["result"], str(r["result"])[:120])

    r = M.handle({"jsonrpc": "2.0", "id": 7, "method": "bogus"})
    check("账单侧未知方法文案保持「未知方法: x」",
          r["error"]["message"] == "未知方法: bogus", r["error"]["message"])

    # set_request_user：HTTP 通道下已认证用户强制覆盖工具参数（防冒充）
    M.set_request_user("someone")
    try:
        r = M.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                      "params": {"name": "list_families", "arguments": {"user": "别的用户"}}})
        text = r["result"]["content"][0]["text"]
        check("已认证用户名覆盖工具参数（不出现他人用户名）", "别的用户" not in text, text[:100])
    finally:
        M.set_request_user(None)


# --------------------------------------------------------------------------
# D. 两侧工具表不重叠（同一个 Key 打两个端点不会歧义）
# --------------------------------------------------------------------------
def t_tool_groups():
    print("D. 工具分组")
    import mcp_tools as S
    import mcp_server as U
    shop_names = {t["name"] for t in S.TOOLS}
    bill_names = {t["name"] for t in U.TOOLS}
    check("两侧工具名不冲突", not (shop_names & bill_names),
          str(sorted(shop_names & bill_names)))
    check("购物组工具数 > 0", len(shop_names) > 0, str(len(shop_names)))
    check("账单组工具数 > 0", len(bill_names) > 0, str(len(bill_names)))


def main():
    global VERBOSE
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    VERBOSE = args.verbose

    print("[test_mcp_protocol] shared.mcp_core + 两侧注册表\n")
    for fn in (t_core_generic, t_shopping_side, t_utility_side, t_tool_groups):
        case(fn)

    failed = [r for r in RESULTS if not r[1]]
    print(f"\n[test_mcp_protocol] 通过 {len(RESULTS) - len(failed)} / {len(RESULTS)}")
    if failed:
        for n, _, d in failed:
            print(f"  FAIL {n}\n      {d}")
        return 1
    print("[test_mcp_protocol] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
