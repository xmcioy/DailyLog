#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
UtilityLog 端到端回归验证（0.5.5）

用途：每次 deploy.sh upgrade 之后执行，确认「升级后的程序真的可用」，而不只是端口在听。

覆盖范围：
  1) MCP 服务（scripts/mcp_server.py，stdio JSON-RPC）：
     initialize / tools/list / add_family / add_bill / list_bills
     / get_summary / share_family / list_members / unshare_family / delete_bill
  2) 家庭共享同等权限：被共享者能读、能写、能删（共享即共同管理）
  3) 网页 API（auth_server）：主站登录 → /api/me → /api/tokens 已下线(410)
     → 改密码 → /api/families → 成员增删 → Bearer / Basic 双通道鉴权
  4) 业务不变式：水 amount = water_fee + sewage_fee（分项之和必须自洽）

安全性：
  - 全部操作在自建的临时用户 / 临时家庭 / 临时账单上进行，与真实数据隔离；
  - 无论成功失败，结束时都会清理这些临时数据（finally 块）；
  - 不打印任何明文凭据（API Key 只显示前 8 位）。

用法：
  /usr/bin/python3 scripts/e2e_verify.py            # 自动拉起服务并验证
  /usr/bin/python3 scripts/e2e_verify.py --no-server # 服务已在跑，只验证
  环境变量：UL_APP_DIR / UL_AUTH_PORT（默认 8099）/ UL_BACKEND
"""
import argparse
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 与服务托管使用同一解释器（deploy.sh 以 UL_PY 传入；PATH 里的 python3 未必有 pymysql）
PY = os.environ.get("UL_PY", sys.executable or "/usr/bin/python3")
REPO = os.environ.get("UL_REPO_DIR") or str(Path(__file__).resolve().parents[1])  # 0.8.1：默认指向 monorepo 内的 utility/，老独立仓库已删除
APP = os.environ.get("UL_APP_DIR", os.path.expanduser("~/myapp/dailylog/util"))
PORT = int(os.environ.get("UL_AUTH_PORT", "8099"))
BASE = "http://127.0.0.1:%d" % PORT

# 0.8.30：用户体系（注册/登录/密码）全在 dailylog-auth（8786）。
# util 账号对 user_* 只有 SELECT，本地 `utility.py register` 会直接
# ERROR 1142 —— 准备临时用户必须走主站 HTTP。
AUTH_BASE = os.environ.get("DAILYLOG_AUTH_BASE", "http://127.0.0.1:8786")
AUTH_APP = os.environ.get("DAILYLOG_AUTH_DIR",
                          os.path.expanduser("~/myapp/dailylog/auth"))

# 临时数据一律带此前缀，清理时按前缀精确识别，绝不动真实数据
TAG = "e2e_tmp_"
U_A = TAG + "a"
U_B = TAG + "b"
FAM = TAG + "family"
MONTH = "2099-01"

PASS_A = "E2e-A-" + os.urandom(6).hex()
PASS_B = "E2e-B-" + os.urandom(6).hex()
PASS_A2 = "E2e-A2-" + os.urandom(6).hex()

results = []


def env():
    e = dict(os.environ)
    e.update({"UL_BACKEND": os.environ.get("UL_BACKEND", "mysql"),
              "UL_APP_DIR": APP,
              "PYTHONPATH": os.path.join(REPO, "scripts")})
    return e


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    mark = "PASS" if ok else "FAIL"
    print("  [%s] %s%s" % (mark, name, ("  -> " + detail) if detail else ""), flush=True)
    return ok


def cli(args):
    """调用 CLI（唯一数据写入口），返回 (rc, stdout, stderr)"""
    r = subprocess.run([PY, os.path.join(REPO, "scripts", "utility.py")] + args,
                       cwd=REPO, env=env(), capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


# ---------------- 主站（dailylog-auth）用户通道 ----------------
def auth_register(username, password):
    """在主站注册用户，返回 (code, body)。

    直接用库账号 INSERT 会绕开密码哈希与 allow_register 开关，所以走后端接口。
    """
    data = json.dumps({"username": username, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        AUTH_BASE + "/api/register", data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        r = op.open(req, timeout=10)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return "ERR", repr(e)[:200]


def web_login(web, user, password):
    """在主站登录，把会话 Cookie 留在 web 里，返回 (code, body)。

    Cookie 名 dailylog_token、作用域是主机级（不带端口），所以主站登录一次后，
    同一个 CookieJar 里对 8099 的请求会自动带上 —— util 就是这么复用会话的。
    直连 8099 的 /login 在 0.7.0 之后只会 302 到主站登录页，不再签发 Cookie。
    """
    # 主站 /api/login 只认 JSON 正文（表单会拿到 400）
    body = json.dumps({"username": user, "password": password}).encode("utf-8")
    req = urllib.request.Request(
        AUTH_BASE + "/api/login", data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        r = web.op.open(req, timeout=10)
        return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return "ERR", repr(e)[:200]


def mysql_bin():
    from shutil import which
    for c in ["mysql", "/opt/homebrew/bin/mysql", "/usr/local/bin/mysql"]:
        q = which(c) or c
        if os.path.exists(q) and os.access(q, os.X_OK):
            return q
    return None


def mysql_exec(mysql, cfg, sqls):
    e = dict(os.environ)
    e["MYSQL_PWD"] = cfg.get("password", "")
    for sql in sqls:
        subprocess.run([mysql, "-h" + str(cfg.get("host", "127.0.0.1")),
                        "-P" + str(cfg.get("port", 9306)),
                        "-u" + str(cfg.get("user", "dailylog_util")),
                        str(cfg.get("database", "dailylog")),
                        "-e", sql], env=e, capture_output=True, text=True)


# ---------------- MCP 客户端（stdio JSON-RPC 2.0） ----------------
class MCP:
    def __init__(self):
        # stderr 落盘而非丢弃：工具的报错堆栈全在那里，丢弃等于自断诊断线索
        self.p = subprocess.Popen(
            [PY, os.path.join(REPO, "scripts", "mcp_server.py")],
            cwd=REPO, env=env(), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=open("/tmp/ul_mcp_e2e.log", "a"),
            text=True, bufsize=1)
        self.mid = 0

    def _send(self, obj):
        self.p.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def _recv(self):
        while True:
            line = self.p.stdout.readline()
            # 空串 = EOF：服务进程已退出。
            # 这里必须直接抛错 —— 若继续 readline 会永远返回空串，直接死循环。
            if line == "":
                raise RuntimeError("MCP 服务已退出（stdout 收到 EOF）")
            if line.strip():
                return json.loads(line)

    def request(self, method, params=None):
        self.mid += 1
        self._send({"jsonrpc": "2.0", "id": self.mid, "method": method,
                    "params": params or {}})
        # 跳过服务主动推来的通知，直到拿到本次 id 的响应
        try:
            for _ in range(20):
                msg = self._recv()
                if msg.get("id") == self.mid:
                    return msg
        except RuntimeError:
            raise
        raise RuntimeError("未收到 id=%s 的响应" % self.mid)

    def call(self, tool, arguments):
        res = self.request("tools/call", {"name": tool, "arguments": arguments})
        if "error" in res:
            return {"isError": True, "text": json.dumps(res["error"], ensure_ascii=False)}
        content = res.get("result", {}).get("content") or [{}]
        text = content[0].get("text", "")
        # 工具返回的业务结果尽量解析为 JSON
        try:
            return json.loads(text)
        except Exception:
            return {"isError": res.get("result", {}).get("isError", False),
                    "text": text}

    def close(self):
        try:
            self.p.stdin.close()
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            pass


# ---------------- HTTP 客户端（绕过代理 + 带 Cookie） ----------------
class Web:
    def __init__(self):
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cj),
            urllib.request.ProxyHandler({}))  # 本地请求不走代理，否则会被误判 502

    def post(self, path, data=None, headers=None, follow=True):
        body = urllib.parse.urlencode(data or {}).encode()
        req = urllib.request.Request(BASE + path, data=body,
                                     headers=headers or {}, method="POST")
        try:
            r = self.op.open(req, timeout=10)
            return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def post_json(self, path, obj, headers=None):
        """POST JSON body（0.5.3：/api/bills 与 /api/bills/check 都是 JSON 接口）"""
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(BASE + path,
                                     data=json.dumps(obj).encode("utf-8"),
                                     headers=h, method="POST")
        try:
            r = self.op.open(req, timeout=10)
            return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def get(self, path, headers=None):
        req = urllib.request.Request(BASE + path, headers=headers or {})
        try:
            r = self.op.open(req, timeout=10)
            return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")


# ---------------- 清理 ----------------
def cleanup():
    """删除本次临时数据（顺序：账单→成员→家庭→用户）

    0.8.30：业务表用 util 账号删；user_users 归主站 auth，util 账号对它只有
    SELECT，必须换 auth 的库账号删 —— 否则清理静默失败，e2e 临时用户越积越多。
    """
    mysql = mysql_bin()
    if not mysql:
        print("  [WARN] 未找到 mysql 客户端，跳过清理")
        return
    try:
        cfg = json.load(open(os.path.join(APP, "db_config.json"))).get("mysql", {})
        mysql_exec(mysql, cfg, [
            # 三张费种表都要清（按家庭名定位，只删本次临时家庭的账单）
            "DELETE bm FROM util_bills_water bm JOIN util_families f ON bm.family_id=f.id"
            " WHERE f.name=%s" % repr(FAM),
            "DELETE bm FROM util_bills_electric bm JOIN util_families f ON bm.family_id=f.id"
            " WHERE f.name=%s" % repr(FAM),
            "DELETE bm FROM util_bills_gas bm JOIN util_families f ON bm.family_id=f.id"
            " WHERE f.name=%s" % repr(FAM),
            "DELETE FROM util_family_members WHERE family_id IN"
            " (SELECT id FROM util_families WHERE name=%s)" % repr(FAM),
            "DELETE FROM util_families WHERE name=%s" % repr(FAM),
        ])
    except Exception as ex:
        print("  [WARN] 清理业务数据失败: %s" % ex)
    try:
        acfg = json.load(open(os.path.join(AUTH_APP, "config.local.json"))).get("db", {})
        mysql_exec(mysql, acfg,
                   ["DELETE FROM user_users WHERE username LIKE '%s%%'" % TAG])
    except Exception as ex:
        print("  [WARN] 清理临时用户失败: %s" % ex)


def wait_server(seconds=20):
    import socket
    deadline = time.time() + seconds
    while time.time() < deadline:
        s = socket.socket()
        s.settimeout(1)
        try:
            s.connect(("127.0.0.1", PORT))
            s.close()
            return True
        except Exception:
            time.sleep(0.4)
        finally:
            try:
                s.close()
            except Exception:
                pass
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-server", action="store_true", help="服务已在运行，只做验证")
    args = ap.parse_args()

    srv = None
    if args.no_server:
        if not wait_server(10):
            print("[e2e] 服务未就绪，无法验证", flush=True)
            return 2
    else:
        if not wait_server(1):
            print("[e2e] 拉起 auth_server（独立进程模式）...", flush=True)
            srv = subprocess.Popen(
                [PY, "auth_server.py"], cwd=APP, env=env(),
                stdout=open(os.path.join(APP, "auth_server.log"), "a"),
                stderr=subprocess.STDOUT, start_new_session=True)
        if not wait_server(25):
            print("[e2e] 服务未就绪，无法验证", flush=True)
            return 2

    try:
        run_all()
    finally:
        cleanup()
        if srv:
            srv.terminate()

    failed = [r for r in results if not r[1]]
    print("\n[e2e] 通过 %d / %d" % (len(results) - len(failed), len(results)))
    if failed:
        print("[e2e] 失败项：")
        for n, _, d in failed:
            print("  - %s %s" % (n, d))
        return 1
    print("[e2e] 全部通过 ✅")
    return 0


def run_all():
    # ============ 0) 准备临时用户 ============
    print("[e2e] 0. 准备临时用户（%s / %s）" % (U_A, U_B), flush=True)
    # 0.8.30：注册走主站（8786）。util 账号对 user_* 只读，本地 CLI register
    # 会 ERROR 1142 —— 那是权限隔离的设计结果，不是缺陷。
    code, body = auth_register(U_A, PASS_A)
    check("主站注册用户 A", code == 200, "code=%s %s" % (code, body[:100]))
    code, body = auth_register(U_B, PASS_B)
    check("主站注册用户 B", code == 200, "code=%s %s" % (code, body[:100]))

    # 重复注册必须被拒绝（早期版本假成功返回 0，真实故障也被掩盖）
    code, body = auth_register(U_A, PASS_A)
    check("重复注册被拒绝（不再假成功）", code != 200,
          "code=%s %s" % (code, body[:80]))

    # ============ 1) MCP 服务 ============
    print("[e2e] 1. MCP 服务（stdio JSON-RPC）", flush=True)
    m = MCP()
    try:
        res = m.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "e2e_verify", "version": "0.5.5"}})
        ok = "result" in res and "serverInfo" in res.get("result", {})
        check("MCP initialize 握手", ok, res.get("result", {}).get("serverInfo", {}).get("name", ""))

        res = m.request("tools/list")
        names = [t["name"] for t in res.get("result", {}).get("tools", [])]
        need = ["add_bill", "list_bills", "list_families", "add_family",
                "update_bill", "delete_bill", "share_family", "unshare_family",
                "list_members", "get_summary"]
        missing = [n for n in need if n not in names]
        check("MCP tools/list 暴露 10 个工具", not missing,
              "缺失: %s" % missing if missing else "%d 个" % len(names))

        # 新建家庭（通过 MCP）
        r = m.call("add_family", {"name": FAM, "user": U_A})
        check("MCP add_family 通过 A 建家庭", not r.get("isError"), str(r)[:160])

        # 家庭 id：从 list_families 里取
        r = m.call("list_families", {"user": U_A})
        fams = r if isinstance(r, list) else r.get("families", [])
        fid = None
        for f in fams:
            if f.get("name") == FAM:
                fid = f.get("id")
        check("MCP list_families 能看到自建家庭", fid is not None, "family_id=%s" % fid)

        # 通过 MCP 录一笔水费，且满足「总价 = 分项之和」
        r = m.call("add_bill", {
            "family": FAM, "month": MONTH, "type": "water",
            "usage": 20.0, "amount": 76.0,
            "water_fee": 50.0, "sewage_fee": 26.0,
            "water_unit_price": 2.5, "sewage_unit_price": 1.4444,
            "prev_reading": 100.0, "cur_reading": 120.0,
            "current_tier": 1, "tier_remaining": 200.0, "year_usage": 180.0,
            "user": U_A})
        check("MCP add_bill 录入水费（含阶梯档位）", not r.get("isError"), str(r)[:160])

        r = m.call("list_bills", {"family": FAM, "user": U_A})
        bills = r if isinstance(r, list) else r.get("bills", [])
        b1 = bills[0] if bills else {}
        got = b1.get("id")
        check("MCP list_bills 读回该账单", bool(got), "id=%s" % got)
        if got:
            sum_ok = abs((b1.get("water_fee") or 0) + (b1.get("sewage_fee") or 0)
                         - (b1.get("amount") or 0)) < 0.01
            check("不变式：amount = water_fee + sewage_fee", sum_ok,
                  "%.2f = %.2f + %.2f" % (b1.get("amount") or 0,
                                          b1.get("water_fee") or 0,
                                          b1.get("sewage_fee") or 0))

        r = m.call("get_summary", {"family": FAM, "year": 2099, "user": U_A})
        check("MCP get_summary 汇总可用", not r.get("isError"), str(r)[:120])

        # ---- 0.5.2：upsert 语义显式化 ----
        # 第一次：带 note 的完整录入
        m.call("add_bill", {"family": FAM, "month": "2099-03", "type": "water",
                            "usage": 10.0, "amount": 40.0, "note": "第一次录入",
                            "water_fee": 20.0, "sewage_fee": 20.0,
                            "user": U_A})
        # 第二次（增量保留，默认）：不传 note → 旧 note 应保留
        m.call("add_bill", {"family": FAM, "month": "2099-03", "type": "water",
                            "usage": 12.0, "amount": 40.0,
                            "water_fee": 20.0, "sewage_fee": 20.0,
                            "user": U_A})
        r = m.call("list_bills", {"family": FAM, "month": "2099-03", "user": U_A})
        bills_03 = r if isinstance(r, list) else r.get("bills", [])
        note_after_inc = (bills_03[0].get("note") if bills_03 else None)
        check("增量保留（默认）：未传字段保留旧值", note_after_inc == "第一次录入",
              "note=%r" % note_after_inc)

        # 第三次（全量覆盖 replace=true）：不传 note → 应被清空
        m.call("add_bill", {"family": FAM, "month": "2099-03", "type": "water",
                            "usage": 14.0, "amount": 40.0,
                            "water_fee": 20.0, "sewage_fee": 20.0,
                            "replace": True, "user": U_A})
        r = m.call("list_bills", {"family": FAM, "month": "2099-03", "user": U_A})
        bills_03 = r if isinstance(r, list) else r.get("bills", [])
        note_after_rep = (bills_03[0].get("note") if bills_03 else "missing")
        usage_after_rep = (bills_03[0].get("usage") if bills_03 else None)
        check("全量覆盖（replace=true）：未传字段被清空", note_after_rep in (None, ""),
              "note=%r" % note_after_rep)
        check("全量覆盖仍写入本次传入的字段", usage_after_rep == 14.0,
              "usage=%s" % usage_after_rep)

        # ---- 0.5.2：不变式告警 ----
        # 故意造一条 amount 与分项之和不自洽的记录，服务端应告警（不是静默）
        r = m.call("add_bill", {"family": FAM, "month": "2099-04", "type": "water",
                                "usage": 10.0, "amount": 99.0,
                                "water_fee": 20.0, "sewage_fee": 20.0,
                                "user": U_A})
        check("金额不自洽时给出告警（不静默）",
              "warning" in str(r).lower() and "不自洽" in str(r),
              str(r)[:120])

        # ============ 2) 家庭共享：同等权限 ============
        print("[e2e] 2. 家庭共享（被共享者同等管理权限）", flush=True)
        r = m.call("share_family", {"family_id": fid, "to_user": U_B, "user": U_A})
        check("MCP share_family 共享给 B", not r.get("isError"), str(r)[:160])

        r = m.call("list_families", {"user": U_B})
        fams_b = r if isinstance(r, list) else r.get("families", [])
        check("B 能看到被共享的家庭", any(f.get("name") == FAM for f in fams_b),
              "%d 个可见家庭" % len(fams_b))

        r = m.call("list_bills", {"family": FAM, "user": U_B})
        bills_b = r if isinstance(r, list) else r.get("bills", [])
        check("B 能读到 A 的账单（可读）", len(bills_b) >= 1, "%d 条" % len(bills_b))

        # 被共享者写入：B 在该共享家庭录一笔电费
        r = m.call("add_bill", {
            "family": FAM, "month": "2099-02", "type": "electric",
            "usage": 300.0, "amount": 150.0,
            "peak_usage": 200.0, "peak_price": 0.6,
            "valley_usage": 100.0, "valley_price": 0.3,
            "peak_prev_reading": 1000.0, "peak_cur_reading": 1200.0,
            "valley_prev_reading": 500.0, "valley_cur_reading": 600.0,
            "current_tier": 1, "tier_remaining": 3000.0, "year_usage": 2400.0,
            "user": U_B})
        check("B 能向共享家庭写入账单（可写）", not r.get("isError"), str(r)[:160])

        r = m.call("list_members", {"family_id": fid, "user": U_A})
        members = r if isinstance(r, list) else r.get("members", [])
        roles = {mm.get("username"): mm.get("role") for mm in members}
        check("成员表含 owner=A + member=B",
              roles.get(U_A) == "owner" and roles.get(U_B) == "member",
              "roles=%s raw=%s" % (roles, str(r)[:160]))

        # 非成员不得访问（用一个根本不存在的用户名，也应被拒绝而不是放行）
        rc, out, err = cli(["--user", TAG + "ghost", "list-members", str(fid)])
        check("非成员访问成员表被拒绝", rc != 0, (err or out)[:80])

        # 拥有者可以删掉被共享者写的那笔 —— 共享双方权限等同的另一面
        r = m.call("list_bills", {"family": FAM, "user": U_A})
        bills = r if isinstance(r, list) else r.get("bills", [])
        target = [b for b in bills if b.get("month") == "2099-02"]
        if target:
            rr = m.call("delete_bill", {"id": target[0]["id"],
                                        "type": "electric", "user": U_A})
            check("A 能删除 B 写入的账单（同等管理权限）", not rr.get("isError"),
                  str(rr)[:100])

        r = m.call("unshare_family", {"family_id": fid, "from_user": U_B, "user": U_A})
        check("MCP unshare_family 取消 B 的共享", not r.get("isError"), str(r)[:160])
        r = m.call("list_families", {"user": U_B})
        fams_b2 = r if isinstance(r, list) else r.get("families", [])
        check("取消共享后 B 不再看到该家庭",
              not any(f.get("name") == FAM for f in fams_b2), "%d 个可见家庭" % len(fams_b2))

        r = m.call("list_members", {"family_id": fid, "user": U_A})
        members = r if isinstance(r, list) else r.get("members", [])
        check("取消共享后成员表只剩 owner", len(members) == 1, "%d 人" % len(members))

        # 服务必须经历以上全部调用仍然存活（含被拒绝的调用）
        alive = m.request("ping")
        check("MCP 服务在全部调用后仍存活", "result" in alive, "")
    except RuntimeError as e:
        check("MCP 服务在调用过程中保持存活", False, str(e))
    finally:
        m.close()

    # ============ 3) 网页 API ============
    print("[e2e] 3. 网页 API（用户管理 / API Key / 共享）", flush=True)
    w = Web()
    code, _ = w.get("/api/me")
    check("未登录访问 /api/me 返回 401", code == 401, "got %s" % code)

    code, body = web_login(w, U_A, PASS_A)
    has_cookie = any(c.name == "dailylog_token" for c in w.cj)
    check("主站登录成功并注入会话 Cookie", has_cookie and code == 200,
          "code=%s" % code)

    code, body = w.get("/api/me")
    ok = code == 200 and json.loads(body).get("user", {}).get("username") == U_A
    check("已登录 /api/me 返回本人", ok, "code=%s" % code)

    # 0.8.7：本地 api_tokens 表下线，两个服务共用主站 mcp_apikeys 一套凭据。
    # 旧接口保留明确出口（410），避免老客户端拿到空列表误判「没配 Key」。
    code, body = w.get("/api/tokens")
    check("GET /api/tokens 已下线（410 指向 /api/apikeys）", code == 410, "got %s" % code)
    code, body = w.post("/api/tokens/reset")
    check("POST /api/tokens/reset 已下线（410）", code == 410, "got %s" % code)

    # 会话令牌不能当 Bearer Key 用：Bearer 只认主站签发的长期 Key。
    # 用全新客户端（无 Cookie）：/api/bills 只接受 POST，GET 是 404，不能用来验鉴权；
    # 且已登录的 Cookie 会先把请求放行，掩盖 Bearer 校验结果。
    w_fake = Web()
    code, _ = w_fake.get("/api/me", {"Authorization": "Bearer not-a-real-key"})
    check("伪造 Bearer Key 被拒绝", code in (401, 403), "got %s" % code)
    # 0.8.30：删掉此处对 newtok 的引用 —— 该变量从未定义（0.8.7 下线
    # /api/tokens/reset 后遗留的死代码，一旦执行就 NameError 打断整个 e2e）。
    # Bearer 通道统一用 3.2 段真实创建的 Key 验证。

    import base64
    basic = base64.b64encode(("%s:%s" % (U_A, PASS_A)).encode()).decode()
    w2 = Web()
    code, body = w2.get("/api/me", {"Authorization": "Basic " + basic})
    check("Basic 用户名密码通道可用", code == 200, "code=%s" % code)

    # ---- MCP API Key 列表完整明文（0.6.x：网页要能直接复制，不再"仅创建时可见"）----
    print("[e2e] 3.2 MCP API Key 列表完整明文", flush=True)
    code, body = w.post("/api/apikeys", {"name": "e2e_plain_key"})
    created_key = json.loads(body).get("api_key", "") if code == 200 else ""
    check("POST /api/apikeys 创建 Key 返回明文",
          code == 200 and len(created_key) == 36, "len=%d" % len(created_key))

    code, body = w.get("/api/apikeys")
    keys = json.loads(body).get("keys", []) if code == 200 else []
    target = next((k for k in keys if k.get("name") == "e2e_plain_key"), {})
    full = target.get("api_key", "")
    pre = target.get("prefix", "") or ""
    check("GET /api/apikeys 本人列表返回完整明文 Key（36 位 UUID4）",
          code == 200 and len(full) == 36 and full == created_key, "len=%d" % len(full))
    check("同一列表仍保留脱敏 prefix（前5+***+后4，兼容旧前端/日志）",
          pre.startswith(full[:5]) and pre.endswith(full[-4:]) and "***" in pre,
          "prefix=%s" % pre)
    code, _ = w.get("/api/me", {"Authorization": "Bearer " + full})
    check("列表里的明文 Key 可直接作 Bearer 调用", code == 200, "code=%s" % code)

    # 越权边界：别的登录用户拿不到我列表里的 Key
    wb = Web()
    web_login(wb, U_B, PASS_B)
    codeb, bodyb = wb.get("/api/apikeys")
    bkeys = json.loads(bodyb).get("keys", []) if codeb == 200 else []
    check("他人 /api/apikeys 不含我的 Key（本人隔离）",
          codeb == 200 and all(k.get("api_key") != created_key for k in bkeys)
          and created_key not in bodyb,
          "%d 个 key" % len(bkeys))
    code, body = w.get("/api/users")
    # /api/users 是 0.4.1 起共享选人用的公开列表接口（只 SELECT username/display_name），
    # 断言应为「不泄露任何凭据」而非「接口不存在」；若将来收紧为不开放，也算通过。
    check("他人列表接口不泄露凭据（/api/users 仅用户名，无 Key/密码/哈希）",
          code in (401, 403, 404, 405)
          or (code == 200 and created_key not in body
              and '"api_key"' not in body and '"password"' not in body
              and '"password_hash"' not in body),
          "code=%s len=%d" % (code, len(body)))

    code, body = w.post("/api/apikeys/delete", {"id": str(target.get("id"))})
    check("POST /api/apikeys/delete 删除自建 Key", code == 200, "code=%s" % code)

    code, body = w.get("/api/families")
    fams = json.loads(body).get("families", []) if code == 200 else []
    fid_web = None
    for f in fams:
        if f.get("name") == FAM:
            fid_web = f["id"]
    check("GET /api/families 返回家庭列表", code == 200 and fid_web is not None,
          "family_id=%s" % fid_web)

    # 共享：A 把家庭共享给 B（网页路径）
    if fid_web:
        code, body = w.post("/api/families/%d/members" % fid_web, {"username": U_B})
        check("网页 API 共享家庭给 B", code == 200, "code=%s %s" % (code, body[:80]))

        code, body = w.get("/api/families/%d/members" % fid_web)
        mem = json.loads(body).get("members", []) if code == 200 else []
        check("网页 API 列出成员含 B",
              any(mm.get("username") == U_B for mm in mem), "%d 人" % len(mem))

        # 非拥有者不能增删成员
        w3 = Web()
        web_login(w3, U_B, PASS_B)
        code3, _ = w3.post("/api/families/%d/members" % fid_web,
                           {"username": "someone_else"})
        check("非拥有者增删成员被拒绝", code3 >= 400, "code=%s" % code3)

        code, body = w.post("/api/families/%d/members/remove" % fid_web,
                            {"username": U_B})
        check("网页 API 移除成员 B", code == 200, "code=%s" % code)

    # ---- 0.5.3：重复账单保存前确认（不再静默 upsert）----
    # 前置：MCP 段已在 FAM/MONTH 录过一笔水费（usage=20, amount=76）
    print("[e2e] 3.5 重复账单保存前确认", flush=True)
    code, body = w.post_json("/api/bills/check",
                             {"family": FAM, "month": MONTH, "type": "water"})
    cj = json.loads(body) if code == 200 else {}
    check("POST /api/bills/check 探测到既有账单",
          code == 200 and cj.get("exists") is True and cj.get("existing", {}).get("amount") == 76.0,
          "code=%s %s" % (code, body[:120]))

    code, body = w.post_json("/api/bills/check",
                             {"family": FAM, "month": "2098-12", "type": "water"})
    cj = json.loads(body) if code == 200 else {}
    check("无记录时 check 返回 exists=false",
          code == 200 and cj.get("exists") is False, "code=%s" % code)

    # 未确认就提交 → 必须 409，且旧记录原封不动
    code, body = w.post_json("/api/bills",
                             {"family": FAM, "month": MONTH, "type": "water",
                              "usage": 99.0, "amount": 99.0, "user": U_A})
    dj = json.loads(body) if body.startswith("{") else {}
    check("重复保存未确认返回 409 + duplicate 标记",
          code == 409 and dj.get("duplicate") is True, "code=%s %s" % (code, body[:120]))
    code, body = w.post_json("/api/bills/check",
                             {"family": FAM, "month": MONTH, "type": "water"})
    cj = json.loads(body) if code == 200 else {}
    not_touched = cj.get("existing", {}).get("usage") == 20.0
    check("409 拦截后旧记录未被改动", not_touched,
          "usage=%s" % cj.get("existing", {}).get("usage"))

    # 确认覆盖（replace）→ 整单替换成功
    code, body = w.post_json("/api/bills",
                             {"family": FAM, "month": MONTH, "type": "water",
                              "usage": 24.0, "amount": 80.0,
                              "water_fee": 50.0, "sewage_fee": 30.0,
                              "confirm_overwrite": True, "replace": True,
                              "user": U_A})
    check("确认覆盖后保存成功", code == 200 and json.loads(body).get("ok") is True,
          "code=%s %s" % (code, body[:120]))
    code, body = w.post_json("/api/bills/check",
                             {"family": FAM, "month": MONTH, "type": "water"})
    cj = json.loads(body) if code == 200 else {}
    ex = cj.get("existing", {})
    check("覆盖后金额与用量已替换", ex.get("usage") == 24.0 and ex.get("amount") == 80.0,
          "usage=%s amount=%s" % (ex.get("usage"), ex.get("amount")))
    check("覆盖后 check 仍返回既有记录",
          cj.get("exists") is True, "")

    # 改密码（放最后：改完当前会话失效）
    code, body = w.post("/api/password", {"old": PASS_A, "new": PASS_A2})
    check("POST /api/password 修改密码", code == 200, "code=%s %s" % (code, body[:80]))
    w4 = Web()
    code, _ = web_login(w4, U_A, PASS_A2)
    check("新密码可登录", code == 200, "code=%s" % code)
    w5 = Web()
    code, _ = web_login(w5, U_A, PASS_A)
    check("旧密码已失效",
          code in (401, 403) and not any(c.name == "dailylog_token" for c in w5.cj),
          "code=%s" % code)

    # ============ 4) 页面 ============
    print("[e2e] 4. 页面", flush=True)
    w6 = Web()
    web_login(w6, U_A, PASS_A2)
    # 0.8.7：设置页收敛为全站唯一的 /settings.html（由主站提供），水电费站不再
    # 自带设置页，访问一律 302 指过去 —— 所以这里断言的是「正确指向」而不是 200。
    code, body = w6.get("/settings.html")
    check("已登录访问 /settings.html 302 到主站设置页", code == 302, "code=%s" % code)
    code, body = w6.get("/")
    check("已登录访问首页", code == 200, "code=%s" % code)
    code, body = w6.get("/data.js")
    check("已登录访问 /data.js（含共享家庭数据）",
          code == 200 and '"families"' in body, "code=%s" % code)


if __name__ == "__main__":
    sys.exit(main())
