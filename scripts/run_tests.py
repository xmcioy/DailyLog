#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一测试入口（0.8.0）。commit 前必须全绿。

一条命令覆盖全部四个套件，不再分别记「主站跑这个、水电费跑那个」：

===================  ==========================================================
套件                 内容
===================  ==========================================================
``main``             主站集成测试（本文件 CASES：鉴权/密码/权限/隔离/可见性...）
``utility``          ``utility/scripts/test_bill_parser.py`` + ``test_db_backend.py``
``mcp``              ``scripts/test_mcp_protocol.py``（协议层，两侧注册表）
                     + ``scripts/test_mcp.py``（stdio 端到端，临时目录起服务）
===================  ==========================================================

用法：
  python3 scripts/run_tests.py              # 全部套件（默认）
  python3 scripts/run_tests.py -k auth      # 只跑主站里名称含 auth 的用例
  python3 scripts/run_tests.py --suite mcp  # 只跑某个套件（main/utility/mcp）
  python3 scripts/run_tests.py -v           # 显示失败堆栈与子进程输出

设计：
  - 每个用例在独立的临时运行目录上起一个真实 HTTP 服务（随机端口），互不干扰
  - 只依赖标准库，不引入 pytest
  - utility / mcp 套件以子进程方式调用各自的测试文件，避免测试文件各写一份入口
"""
import argparse
import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
PY = sys.executable

sys.path.insert(0, str(SCRIPTS))
import version  # 版本号唯一来源：仓库根 VERSION 文件
import health_score  # 健康评分（纯规则，服务端唯一权威）
import shop  # 品类扩展表路由 + 列定义（查询投影由它生成）

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


# ---------------------------------------------------------------- 基础设施
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Server:
    """在临时运行目录上启动一个真实服务实例。"""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shoplog_test_"))
        self.app = self.tmp / "app"
        self.app.mkdir(parents=True)
        self.port = free_port()
        self.proc = None

    def __enter__(self):
        env = dict(os.environ, SHOPLOG_ROOT=str(self.app),
                   SHOPLOG_SITE_DIR=str(self.tmp / "site"))
        self.proc = subprocess.Popen(
            [PY, "server.py", "--port", str(self.port)],
            cwd=str(SCRIPTS), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        # 等端口可用
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=1).read()
                return self
            except Exception:
                if self.proc.poll() is not None:
                    out = self.proc.stdout.read().decode("utf-8", "replace")
                    raise RuntimeError(f"服务启动失败:\n{out}")
                time.sleep(0.1)
        raise RuntimeError("服务启动超时")

    def __exit__(self, *a):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, method, path, body=None, token=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method)
        r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                return e.code, json.loads(e.read().decode() or "{}")
            except Exception:
                return e.code, {}

    def req_full(self, method, path, body=None, token=None):
        """返回 (status, headers, json)——需要看 Set-Cookie 时用。"""
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(url, data=data, method=method)
        r.add_header("Content-Type", "application/json")
        if token:
            r.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), {}

    def get(self, path, token=None):
        return self.req("GET", path, None, token)

    def raw_get(self, path, token=None):
        """只关心状态码的原始 GET——图片接口返回二进制，不能按 JSON 解析。"""
        url = f"http://127.0.0.1:{self.port}{path}"
        r = urllib.request.Request(url, method="GET")
        if token:
            r.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                resp.read()
                return resp.status, dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers)

    def post(self, path, body=None, token=None):
        return self.req("POST", path, body, token)

    # 便捷方法
    def make_user(self, username, password, admin=False):
        """通过真实注册接口造用户；管理员权限用直连库补设。

        不用 db.connect()：模块级 ROOT 在 import 时就固化，切换 SHOPLOG_ROOT
        不生效，会连到错误的库。改用 sqlite3 打开本次运行目录的库。
        """
        import sqlite3
        db_path = self.app / "data" / "shopping.db"
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("INSERT OR REPLACE INTO shop_settings (skey, value) VALUES ('allow_register','1')")
            con.commit()
        finally:
            con.close()
        code, d = self.post("/api/register", {"username": username, "password": password})
        if code != 200:
            raise AssertionError(f"注册 {username} 失败: {code} {d}")
        # 0.8.26：注册不再回明文 token（会话只由 /api/login 签发），按真实前端
        # 流程补一次登录拿会话 token。
        if admin:
            con = sqlite3.connect(str(db_path))
            try:
                con.execute("UPDATE user_users SET is_admin=1 WHERE username=?", (username,))
                con.commit()
            finally:
                con.close()
        code, d = self.post("/api/login", {"username": username, "password": password})
        if code != 200:
            raise AssertionError(f"登录 {username} 失败: {code} {d}")
        return d["token"]

    def apikey_of(self, username):
        """取长期 apikey（0.6.32：MCP 端点只认它，不认登录 token）。"""
        rows = self.sql("SELECT apikey FROM user_users WHERE username=?", (username,))
        if not rows or not rows[0][0]:
            raise AssertionError(f"用户 {username} 没有 apikey")
        return rows[0][0]

    def make_admin_first(self, username="root", password="Root@12345"):
        """首个用户：注册后提权为管理员。返回 token。"""
        return self.make_user(username, password, admin=True)

    def sql(self, query, params=()):
        """直连本次运行目录的库做断言（绕过 HTTP，验证落库结果）。"""
        import sqlite3
        con = sqlite3.connect(str(self.app / "data" / "shopping.db"))
        try:
            return con.execute(query, params).fetchall()
        finally:
            con.close()

    def uid_of(self, admin_token, username, bin_mode=False):
        path = "/api/users?bin=1" if bin_mode else "/api/users"
        users = self.get(path, admin_token)[1].get("users", [])
        hit = [u["id"] for u in users if u["username"] == username]
        if not hit:
            raise AssertionError(f"找不到用户 {username}（bin={bin_mode}）")
        return hit[0]


def assert_eq(actual, expected, what=""):
    if actual != expected:
        raise AssertionError(f"{what}: 期望 {expected!r}，实际 {actual!r}")


def assert_true(cond, what=""):
    if not cond:
        raise AssertionError(f"{what}: 断言失败")


# ---------------------------------------------------------------- 用例
@case("health 存活")
def t_health(s):
    code, d = s.get("/api/health")
    assert_eq(code, 200, "状态码")
    assert_true(d.get("ok"), "ok 字段")


@case("版本号：/api/version 与仓库 VERSION 一致且免鉴权")
def t_version(s):
    code, d = s.get("/api/version")          # 不带 token：网页右下角徽标靠它取版本
    assert_eq(code, 200, "/api/version 状态码")
    assert_eq(d.get("version"), version.get_version(), "版本号与 VERSION 文件一致")
    code2, d2 = s.get("/api/health")
    assert_eq(code2, 200, "/api/health 状态码")
    assert_eq(d2.get("version"), version.get_version(), "health 版本号与 VERSION 文件一致")


@case("MCP：initialize 版本与 VERSION 一致，无效 Token 返回 401")
def t_mcp_version(s):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}}}
    # 无效 Token：必须是 401 JSON，不能被登录页 302 吞掉（nginx auth_request 踩过的坑）
    code, _ = s.post("/api/mcp", init, token="invalid-token")
    assert_eq(code, 401, "无效 Token 调用 /api/mcp 状态码")
    # 登录 token 冒充 apikey：必须 401（两个值分开，且 token 会随登录轮换）
    tok = s.make_user("mcp_ver", "Mcpver@12345")
    code, d = s.post("/api/mcp", init, token=tok)
    assert_eq(code, 401, "登录 token 调用 /api/mcp 应 401")
    assert_eq(d.get("error_code"), "invalid_apikey", "401 应显式标记 invalid_apikey")
    assert_true("apikey" in (d.get("error") or ""), "401 文案应点名 apikey")
    # 有效 apikey：serverInfo.version 必须等于仓库 VERSION
    key = s.apikey_of("mcp_ver")
    code, d = s.post("/api/mcp", init, token=key)
    assert_eq(code, 200, "有效 apikey 调用 /api/mcp 状态码")
    assert_eq(d["result"]["serverInfo"]["version"], version.get_version(), "MCP serverInfo 版本")


@case("旅游记录：鉴权 / 结构 / 用户隔离 / 非法 id")
def t_trip_api(s):
    """trip_ 表整合后的接口契约（0.8.38）。

    覆盖：未登录 401、空库结构、非数字 id 400、不存在 404、
    以及**跨用户不可见**（行程是个人数据，不是家庭共享数据）。
    """
    for p in ("/api/trips", "/api/trips/1"):
        code, _ = s.get(p)
        assert_eq(code, 401, f"{p} 未登录状态码")

    tok_a = s.make_user("trip_owner_a", "Trip@12345")
    tok_b = s.make_user("trip_owner_b", "Trip@12345")

    code, d = s.get("/api/trips", token=tok_a)
    assert_eq(code, 200, "/api/trips 状态码")
    assert_eq(d.get("total"), 0, "空库 total 应为 0")
    assert_eq(d.get("groups"), [], "空库分组应为空列表")

    code, _ = s.get("/api/trips/abc", token=tok_a)
    assert_eq(code, 400, "非数字 id 应 400")

    code, _ = s.get("/api/trips/999999", token=tok_a)
    assert_eq(code, 404, "不存在的行程应 404")

    # 直连库插一条归 A 的行程（trip 侧没有写接口，测试必须自己造数据）
    uid_a = s.sql("SELECT id FROM user_users WHERE username='trip_owner_a'")[0][0]
    import sqlite3 as _sqlite3
    con = _sqlite3.connect(str(s.app / "data" / "shopping.db"))
    try:
        con.execute(
            "INSERT INTO trip_trips (user_id, source, source_trip_id, title, start_date,"
            " end_date, day_count, route, status) VALUES (?,?,?,?,?,?,?,?,?)",
            (uid_a, "qyer", "test-1", "测试行程", "2026-05-01", "2026-05-03", 3,
             "上海 → 杭州", "已结束"),
        )
        con.commit()
        trip_id = s.sql("SELECT id FROM trip_trips WHERE user_id=?", (uid_a,))[0][0]
        con.execute(
            "INSERT INTO trip_days (trip_id, day_index, day_date, title, city) "
            "VALUES (?,?,?,?,?)", (trip_id, 1, "2026-05-01", "出发", "上海"),
        )
        con.commit()
    finally:
        con.close()

    code, d = s.get("/api/trips", token=tok_a)
    assert_eq(code, 200, "本人列表状态码")
    assert_eq(d.get("total"), 1, "本人应看到 1 条行程")
    assert_eq(d["groups"][0]["year"], "2026", "按年份分组")
    assert_eq(d["groups"][0]["items"][0]["day_count"], 3, "天数")
    assert_true("2026-05-01 ~ 2026-05-03" in (d["groups"][0]["items"][0]["span"] or ""),
                "日期跨度文案")

    code, d = s.get(f"/api/trips/{trip_id}", token=tok_a)
    assert_eq(code, 200, "详情状态码")
    assert_eq(d["trip"]["title"], "测试行程", "详情标题")
    assert_eq(d["stats"]["day_count"], 3, "详情按 day_count 补齐 3 天")
    assert_eq(d["days"][0]["title"], "出发", "第 1 天标题来自 trip_days")

    # 别人的行程：不给 403，直接 404，避免探测存在性
    code, d = s.get("/api/trips", token=tok_b)
    assert_eq(d.get("total"), 0, "他人列表不应包含别人的行程")
    code, d = s.get(f"/api/trips/{trip_id}", token=tok_b)
    assert_eq(code, 404, "他人行程应 404")


@case("未带 token 访问受保护接口应 401")
def t_auth_required(s):
    for p in ("/api/items", "/api/me", "/api/settings", "/api/users"):
        code, _ = s.get(p)
        assert_eq(code, 401, f"{p} 状态码")


@case("注册：密码强度不足应被拒")
def t_register_weak(s):
    s.make_user("admin_boot", "Admin@12345", admin=True)
    for pw, why in [("123", "太短"), ("12345678", "纯数字"),
                    ("abcdefgh", "纯字母"), ("aaaaaaaa", "重复字符")]:
        code, d = s.post("/api/register", {"username": "u_" + pw, "password": pw})
        assert_eq(code, 400, f"弱密码 {why} 应被拒")
        assert_true(d.get("error"), "应有错误信息")


@case("注册：强密码通过，不回明文 token / apikey")
def t_register_ok(s):
    c = s.make_user("admin_boot2", "Admin@12345", admin=True)
    s.post("/api/settings", {"allow_register": "1"}, c)
    code, d = s.post("/api/register", {"username": "newuser", "password": "Str0ng!pass"})
    assert_eq(code, 200, "注册应成功")
    # 0.8.26：注册只建账号 —— 会话 token 由 /api/login 签发，长期 Key 走 /api/apikeys
    assert_true("token" not in d, "注册不应回明文 token")
    assert_true("apikey" not in d, "注册不应回明文 apikey")
    code, d2 = s.post("/api/login", {"username": "newuser", "password": "Str0ng!pass"})
    assert_eq(code, 200, "新账号应能登录")
    assert_true(d2.get("token"), "登录应返回 token")


@case("登录：密码错误 401，正确 200 且轮换 token")
def t_login(s):
    s.make_user("alice", "Alice@12345")
    code, _ = s.post("/api/login", {"username": "alice", "password": "wrong"})
    assert_eq(code, 401, "错误密码")
    code, d = s.post("/api/login", {"username": "alice", "password": "Alice@12345"})
    assert_eq(code, 200, "正确密码")
    assert_true(d.get("token"), "应返回 token")


@case("改密：原密码错 403，新密码弱 400，成功后旧 token 失效")
def t_change_password(s):
    tok = s.make_user("bob", "Bob@123456")
    code, _ = s.post("/api/password", {"old_password": "bad", "new_password": "New@12345"}, tok)
    assert_eq(code, 403, "原密码错误")
    code, _ = s.post("/api/password", {"old_password": "Bob@123456", "new_password": "123"}, tok)
    assert_eq(code, 400, "新密码太弱")
    code, d = s.post("/api/password", {"old_password": "Bob@123456", "new_password": "New@12345"}, tok)
    assert_eq(code, 200, "改密应成功")
    new_tok = d.get("token")
    assert_true(new_tok and new_tok != tok, "应返回新 token")
    # 旧 token 失效
    code, _ = s.get("/api/me", tok)
    assert_eq(code, 401, "旧 token 应失效")
    # 新 token 可用
    code, _ = s.get("/api/me", new_tok)
    assert_eq(code, 200, "新 token 应可用")


@case("token 重置：返回新 token 且旧的失效")
def t_reset_token(s):
    tok = s.make_user("carol", "Carol@12345")
    code, d = s.post("/api/token", {}, tok)
    assert_eq(code, 200, "重置应成功")
    new_tok = d.get("token")
    assert_true(new_tok and new_tok != tok, "应换新 token")
    assert_eq(s.get("/api/me", tok)[0], 401, "旧 token 失效")
    assert_eq(s.get("/api/me", new_tok)[0], 200, "新 token 可用")


@case("管理员：用户列表仅管理员可访问")
def t_admin_list(s):
    admin = s.make_user("root", "Root@12345", admin=True)
    normal = s.make_user("dave", "Dave@12345")
    assert_eq(s.get("/api/users", normal)[0], 403, "普通用户应 403")
    code, d = s.get("/api/users", admin)
    assert_eq(code, 200, "管理员应 200")
    names = [u["username"] for u in d.get("users", [])]
    assert_true("root" in names and "dave" in names, "应含所有用户")
    assert_true(all("password_hash" not in u for u in d["users"]), "不得返回密码哈希")


@case("管理员：停用用户后其 token 立即失效且无法登录")
def t_admin_disable(s):
    admin = s.make_user("root2", "Root@12345", admin=True)
    tok = s.make_user("erin", "Erin@12345")
    uid = [u["id"] for u in s.get("/api/users", admin)[1]["users"] if u["username"] == "erin"][0]
    code, _ = s.post("/api/users/active", {"id": uid, "active": False}, admin)
    assert_eq(code, 200, "停用应成功")
    assert_eq(s.get("/api/me", tok)[0], 401, "被停用后 token 应立即失效")
    code, _ = s.post("/api/login", {"username": "erin", "password": "Erin@12345"})
    assert_eq(code, 403, "被停用后应无法登录")


@case("管理员：不能停用自己 / 不能取消自己的管理员")
def t_admin_self_protect(s):
    admin = s.make_user("root3", "Root@12345", admin=True)
    uid = [u["id"] for u in s.get("/api/users", admin)[1]["users"] if u["username"] == "root3"][0]
    assert_eq(s.post("/api/users/active", {"id": uid, "active": False}, admin)[0], 400, "不能停用自己")
    assert_eq(s.post("/api/users/admin", {"id": uid, "admin": False}, admin)[0], 400, "不能降权自己")


@case("管理员：重置他人口令后对方旧 token 失效")
def t_admin_reset_pw(s):
    admin = s.make_user("root4", "Root@12345", admin=True)
    tok = s.make_user("frank", "Frank@12345")
    uid = [u["id"] for u in s.get("/api/users", admin)[1]["users"] if u["username"] == "frank"][0]
    code, _ = s.post("/api/users/password", {"id": uid, "new_password": "Reset@12345"}, admin)
    assert_eq(code, 200, "重置应成功")
    assert_eq(s.get("/api/me", tok)[0], 401, "对方旧 token 应失效")
    assert_eq(s.post("/api/login", {"username": "frank", "password": "Reset@12345"})[0], 200, "新密码可登录")


@case("数据隔离：看不到他人私有记录")
def t_isolation(s):
    a = s.make_user("ua", "Ua@123456")
    b = s.make_user("ub", "Ub@123456")
    code, d = s.post("/api/add", {"name": "A的私有", "price": 1, "category": "其他",
                                  "visibility": "private"}, a)
    assert_eq(code, 200, "新增应成功")
    items_b = s.get("/api/items", b)[1]["items"]
    assert_true(all(it["name"] != "A的私有" for it in items_b), "B 不应看到 A 的私有记录")


@case("可见性：默认 public，可改 private，公开列表随之变化")
def t_visibility(s):
    a = s.make_user("uv", "Uv@123456")
    code, d = s.post("/api/add", {"name": "默认公开商品", "price": 9.9, "category": "其他"}, a)
    iid = d["id"]
    # 默认应为 public
    mine = s.get("/api/items", a)[1]["items"]
    row = [it for it in mine if it["id"] == iid][0]
    assert_eq(row.get("visibility") or "public", "public", "默认可见性")
    # 公开广场能查到
    pub = s.get("/api/public", a)[1]["items"]
    assert_true(any(it["id"] == iid for it in pub), "应出现在公开广场")
    # 改为私有
    code, _ = s.post("/api/update", {"id": iid, "visibility": "private"}, a)
    assert_eq(code, 200, "改为私有应成功")
    pub2 = s.get("/api/public", a)[1]["items"]
    assert_true(all(it["id"] != iid for it in pub2), "私有后不应出现在公开广场")


@case("公开广场：同一商品不同用户各自的评价都可见")
def t_shared_reviews(s):
    a = s.make_user("us1", "Us@123456")
    b = s.make_user("us2", "Us@123456")
    for who, tok, review in (("A", a, "我觉得不错"), ("B", b, "我觉得一般")):
        s.post("/api/add", {"name": "同款饼干", "price": 9.9, "category": "其他",
                            "review": review}, tok)
    pub = s.get("/api/public", a)[1]["items"]
    same = [it for it in pub if it["name"] == "同款饼干"]
    assert_eq(len(same), 2, "两条记录都应在公开广场")
    reviews = sorted(it["review"] for it in same)
    assert_eq(reviews, ["我觉得一般", "我觉得不错"], "各自评价应保留")
    assert_true(all(it.get("owner_name") for it in same), "应带作者名")


@case("公开广场：被停用用户的记录不出现")
def t_public_excludes_disabled(s):
    admin = s.make_user("root5", "Root@12345", admin=True)
    tok = s.make_user("gone", "Gone@12345")
    s.post("/api/add", {"name": "将被隐藏", "price": 1, "category": "其他"}, tok)
    uid = [u["id"] for u in s.get("/api/users", admin)[1]["users"] if u["username"] == "gone"][0]
    s.post("/api/users/active", {"id": uid, "active": False}, admin)
    # flat=1 + 大 size：按原始行查，避免只翻第一页分组带来的偶发漏检
    pub = s.get("/api/public?flat=1&size=100", admin)[1]["items"]
    assert_true(all(it["name"] != "将被隐藏" for it in pub), "停用用户的记录应隐藏")


@case("编辑：不丢品类扩展字段（回归 O-2）")
def t_update_keeps_ext(s):
    tok = s.make_user("ue", "Ue@123456")
    code, d = s.post("/api/add", {
        "name": "测试饼干", "price": 9.9, "category": "食品",
        "ingredients": "小麦粉", "manufacturer": "某厂", "license": "SC123",
        "origin": "山东", "storage_condition": "阴凉", "allergens": "含大豆",
        "flavors": "原味"}, tok)
    iid = d["id"]
    before = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == iid][0]
    # 只改名字
    s.post("/api/update", {"id": iid, "name": "改名了"}, tok)
    after = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == iid][0]
    for f in ("ingredients", "manufacturer", "license", "origin",
              "storage_condition", "allergens"):
        assert_eq(after.get(f), before.get(f), f"字段 {f} 不应被清空")
    assert_eq(after["name"], "改名了", "名称应已更新")


@case("多口味：两个口味各自营养表/配料表必须分开记")
def t_flavors_multi(s):
    tok = s.make_user("fv", "Fv@123456")
    code, d = s.post("/api/add", {
        "name": "双拼猪肉渣", "price": 19.9, "category": "食物",
        "nutrition": {"energy_kj": 2514, "protein_g": 27.6, "fat_g": 43.5,
                      "carbs_g": 25.6, "sodium_mg": 390},
        "ingredients": "猪肉、白砂糖、食用盐",
        "flavors": [
            {"flavor": "香辣味", "spec": "80g",
             "nutrition": {"能量": "2480kJ", "蛋白质": "26.0g", "脂肪": "45.0g",
                           "碳水化合物": "24.0g", "钠": "820mg"},
             "ingredients": "猪肉、辣椒粉、白砂糖、味精"},
            {"flavor": "烧烤味", "spec": "80g",
             "nutrition": {"energy_kj": 2514, "protein_g": 27.6, "fat_g": 43.5,
                           "carbs_g": 25.6, "sodium_mg": 390},
             "ingredients": "猪肉、烧烤调料、白砂糖"},
        ]}, tok)
    assert_eq(code, 200, "多口味新增应成功")
    iid = d["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    fl = it.get("flavors")
    assert_true(isinstance(fl, list) and len(fl) == 2, "flavors 应为 2 个口味对象")
    names = [f.get("flavor") for f in fl]
    assert_eq(names, ["香辣味", "烧烤味"], "口味名与顺序应保留")
    spicy = fl[0]
    assert_eq(spicy.get("ingredients"), "猪肉、辣椒粉、白砂糖、味精", "口味配料表应独立保存")
    assert_eq(spicy["nutrition"].get("energy_kj"), 2480, "口味营养表应按标准键归一化")
    assert_eq(spicy["nutrition"].get("sodium_mg"), 820, "口味钠值应独立保存")
    assert_eq(spicy.get("spec"), "80g", "口味规格应保存")
    # 分口味评分取最低：香辣味钠更高、蛋白略低，应成为商品分来源
    assert_true(it.get("health_score") is not None, "应算出健康分")
    assert_true("香辣味" in (it.get("health_reason") or ""), "评分理由应注明最低分口味")


@case("多口味：营养表内嵌口味子表应自动拆到 flavors（不丢数据）")
def t_flavors_legacy_nested(s):
    tok = s.make_user("fv2", "Fv2@12345")
    code, d = s.post("/api/add", {
        "name": "双拼猪肉渣(旧写法)", "price": 19.9, "category": "食物",
        "nutrition": {"benchmark": "每100克", "energy_kj": 2514, "protein_g": 27.6,
                      "fat_g": 43.5, "carbs_g": 25.6, "sodium_mg": 390,
                      "_flavor": "烧烤味",
                      "香辣味_每100克": {"energy_kj": 2480, "protein_g": 26.0,
                                       "fat_g": 45.0, "carbs_g": 24.0, "sodium_mg": 820}},
    }, tok)
    assert_eq(code, 200, "旧写法新增应成功（不报错）")
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == d["id"]][0]
    fl = it.get("flavors") or []
    got = {f.get("flavor"): f.get("nutrition") for f in fl}
    assert_true("烧烤味" in got, "顶层表标记的口味应保留")
    assert_true("香辣味" in got, "嵌套子表口味不应被丢弃")
    assert_eq(got["香辣味"].get("sodium_mg"), 820, "嵌套表钠值应完整迁出")
    assert_eq(it.get("nutrition"), None, "顶层表已迁为口味表时不应残留半张表")


@case("权限：改他人记录应被拒")
def t_update_others(s):
    a = s.make_user("ua2", "Ua@123456")
    b = s.make_user("ub2", "Ub@123456")
    iid = s.post("/api/add", {"name": "A的商品", "price": 1, "category": "其他"}, a)[1]["id"]
    code, _ = s.post("/api/update", {"id": iid, "name": "被B改了"}, b)
    assert_eq(code, 403, "越权修改应 403")
    code, _ = s.post("/api/delete", {"id": iid}, b)
    assert_eq(code, 403, "越权删除应 403")


@case("删除：级联清理扩展表")
def t_delete_cascade(s):
    tok = s.make_user("ud", "Ud@123456")
    iid = s.post("/api/add", {"name": "待删除", "price": 1, "category": "食品",
                              "ingredients": "x"}, tok)[1]["id"]
    code, _ = s.post("/api/delete", {"id": iid}, tok)
    assert_eq(code, 200, "删除应成功")
    mine = s.get("/api/items", tok)[1]["items"]
    assert_true(all(it["id"] != iid for it in mine), "记录应消失")


@case("购买记录拆表：新增商品自带首条购买记录")
def t_purchase_created_with_item(s):
    tok = s.make_user("ph1", "Ph@123456")
    iid = s.post("/api/add", {"name": "咖啡", "price": 30, "quantity": 2,
                              "purchase_date": "2026-10-01", "channel": "山姆"}, tok)[1]["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(it["purchase_count"], 1, "新建商品应自带 1 条购买记录")
    assert_eq(it["purchases"][0]["price"], 30.0, "购买记录价格")
    assert_eq(it["purchases"][0]["channel"], "山姆", "购买记录渠道")
    assert_eq(it["purchases"][0]["purchase_date"], "2026-10-01", "购买日期")
    # 库里也应真的落在 purchases 表（不是只在 items 上镜像）
    rows = s.sql("SELECT item_id, price FROM shop_purchases WHERE item_id=?", (iid,))
    assert_eq(len(rows), 1, "purchases 表应有一行")


@case("复购：传 item_id 只新增购买记录，不重复建商品")
def t_repurchase(s):
    tok = s.make_user("ph2", "Ph@123456")
    iid = s.post("/api/add", {"name": "牙膏", "price": 20, "purchase_date": "2026-09-01",
                              "channel": "京东", "category": "美妆护肤"}, tok)[1]["id"]
    code, d = s.post("/api/add", {"item_id": iid, "price": 18, "purchase_date": "2026-10-05"}, tok)
    assert_eq(code, 200, "复购应成功")
    assert_true(d.get("reused"), "应标记为复购")
    items = s.get("/api/items", tok)[1]["items"]
    it = [x for x in items if x["id"] == iid][0]
    assert_eq(len(items), 1, "商品档案不应重复创建")
    assert_eq(it["purchase_count"], 2, "应有 2 条购买记录")
    assert_eq(it["total_spent"], 38.0, "总花费")
    assert_eq(it["avg_price"], 19.0, "均价")
    assert_eq(it["first_purchase_date"], "2026-09-01", "首次购买日期")
    assert_eq(it["last_purchase_date"], "2026-10-05", "最近购买日期")
    # 复购未传渠道 → 沿用上一次（省得重复填）
    assert_eq(it["purchases"][0]["channel"], "京东", "未传字段应沿用上次购买")


@case("复购：不能复购别人的商品")
def t_repurchase_others(s):
    a = s.make_user("ph3a", "Ph@123456")
    b = s.make_user("ph3b", "Ph@123456")
    iid = s.post("/api/add", {"name": "别人的东西", "price": 9}, a)[1]["id"]
    code, _ = s.post("/api/add", {"item_id": iid, "price": 9}, b)
    assert_eq(code, 403, "复购他人商品应 403")


@case("编辑购买字段：同步 purchases，商品档案同步更新")
def t_update_purchase(s):
    tok = s.make_user("ph4", "Ph@123456")
    iid = s.post("/api/add", {"name": "洗发水", "price": 50, "purchase_date": "2026-10-01"}, tok)[1]["id"]
    code, _ = s.post("/api/update", {"id": iid, "price": 45, "channel": "天猫",
                                     "review": "好用"}, tok)
    assert_eq(code, 200, "更新应成功")
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(it["purchases"][0]["price"], 45.0, "购买价格应同步到 purchases")
    assert_eq(it["purchases"][0]["channel"], "天猫", "购买渠道应同步")
    assert_eq(it["review"], "好用", "商品档案字段也应更新")
    assert_eq(it["purchase_count"], 1, "编辑不应新增购买记录")


@case("删除商品：购买记录级联清理")
def t_delete_cascade_purchases(s):
    tok = s.make_user("ph5", "Ph@123456")
    iid = s.post("/api/add", {"name": "纸巾", "price": 10, "purchase_date": "2026-10-01"}, tok)[1]["id"]
    s.post("/api/add", {"item_id": iid, "price": 11, "purchase_date": "2026-10-10"}, tok)
    assert_eq(len(s.sql("SELECT id FROM shop_purchases WHERE item_id=?", (iid,))), 2, "删除前应有 2 条")
    s.post("/api/delete", {"id": iid}, tok)
    assert_eq(len(s.sql("SELECT id FROM shop_purchases WHERE item_id=?", (iid,))), 0, "删除后购买记录应清空")


@case("删除单条购买记录：商品保留，缓存刷新为剩余最近一次")
def t_purchase_delete(s):
    tok = s.make_user("ph6", "Ph@123456")
    iid = s.post("/api/add", {"name": "牛奶", "price": 12, "purchase_date": "2026-10-01",
                              "channel": "盒马"}, tok)[1]["id"]
    s.post("/api/add", {"item_id": iid, "price": 15, "purchase_date": "2026-10-20"}, tok)
    pid = s.sql("SELECT id FROM shop_purchases WHERE item_id=? AND purchase_date=?",
                (iid, "2026-10-20"))[0][0]
    code, d = s.post("/api/purchase/delete", {"id": pid}, tok)
    assert_eq(code, 200, "删除单条购买记录应成功")
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(it["purchase_count"], 1, "应剩 1 条购买记录")
    assert_eq(it["price"], 12.0, "商品上的「最近一次购买」缓存应刷新为剩下的那条")
    assert_eq(it["purchase_date"], "2026-10-01", "缓存日期同步刷新")
    assert_eq(it["channel"], "盒马", "缓存渠道同步刷新")
    # 删别人的购买记录 → 403
    other = s.make_user("ph6b", "Ph@123456")
    code, _ = s.post("/api/purchase/delete", {"id": pid}, other)
    assert_eq(code, 403, "删他人购买记录应 403")
    # 删完最后一条：商品仍在，只是暂时没有购买记录
    pid2 = s.sql("SELECT id FROM shop_purchases WHERE item_id=?", (iid,))[0][0]
    s.post("/api/purchase/delete", {"id": pid2}, tok)
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(it["purchase_count"], 0, "最后一条删掉后次数为 0")
    assert_eq(it["purchases"], [], "购买记录为空数组")


# ---------------------------------------------------------------- 本轮新增
PNG_1PX = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
           "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
# 4x2 非正方形 PNG：用来验证旋转后宽高互换（1x1 图看不出方向）
PNG_4X2 = ("iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAFElEQVR4nGP4z8DAAMb//0MZ"
           "UA4Aep8J984HxOcAAAAASUVORK5CYII=")

# ---- HEIC/HEIF 样本：现场用 macOS sips 把一张带文字的 PNG 转成 .heic ----
# 不往仓库里塞二进制样本；顺便保证「拿到的 HEIC 头是真 heic brand」。
def make_heic_sample():
    """返回 (heic_bytes, has_text)；本机缺 sips/Pillow 时返回 (None, False)。"""
    if not shutil.which("sips"):
        return None, False
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return None, False
    font, has_text = None, False
    for fp in ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
               "/System/Library/Fonts/PingFang.ttc",
               "/System/Library/Fonts/Helvetica.ttc"):
        if Path(fp).exists():
            try:
                font = ImageFont.truetype(fp, 28)
                has_text = True
                break
            except Exception:
                font = None
    img = Image.new("L", (300, 110), 255)
    if font is not None:
        d = ImageDraw.Draw(img)
        d.text((8, 8), "牛奶 250ml", fill=0, font=font)
        d.text((8, 58), "15.80元", fill=0, font=font)
    tmpd = Path(tempfile.mkdtemp(prefix="shoplog_heic_"))
    png = tmpd / "sample.png"
    img.save(png, format="PNG", optimize=True)
    heic = tmpd / "IMG_1106.heic"
    r = subprocess.run(["sips", "-s", "format", "heic", str(png), "--out", str(heic)],
                       capture_output=True, timeout=120)
    if r.returncode != 0 or not heic.is_file():
        return None, False
    return heic.read_bytes(), has_text


def _heif_decodable(raw):
    """用 sips 把字节解成 JPEG，确认样本是真能解码的 HEIF（不是改了后缀的垃圾）。"""
    if not shutil.which("sips"):
        return True
    tmpd = Path(tempfile.mkdtemp(prefix="shoplog_heif_probe_"))
    src, out = tmpd / "probe.heif", tmpd / "probe.jpg"
    src.write_bytes(raw)
    try:
        r = subprocess.run(["sips", "-s", "format", "jpeg", str(src), "--out", str(out)],
                           capture_output=True, timeout=120)
        ok = r.returncode == 0 and out.is_file() and out.read_bytes()[:3] == b"\xff\xd8\xff"
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    return ok


def make_heif_sample():
    """返回 (heif_bytes, has_text)；本机缺 sips/Pillow 时返回 (None, False)。

    本机 sips 的 public.heif 只可读不可写（--formats 里没有 Writable），
    所以先用 sips 生成 HEIC，再把 ftyp 主品牌改写成 mif1 —— 该文件的
    compatible brands 里本来就有 mif1，改完仍是合法 HEIF 容器
    （用例里会用 sips 回读解码验证，确保不是「乱改后缀」的假样本）。
    """
    heic_bytes, has_text = make_heic_sample()
    if not heic_bytes:
        return None, False
    raw = bytearray(heic_bytes)
    if raw[4:8] != b"ftyp":
        return None, False
    if b"mif1" not in bytes(raw[:32]):
        return None, False
    raw[8:12] = b"mif1"
    heif = bytes(raw)
    if not _heif_decodable(heif):
        return None, False
    return heif, has_text


def sniff_head_bytes(raw):
    return bytes(raw)[:16]


def sniff_head(path):
    return sniff_head_bytes(Path(path).read_bytes())


@case("首次部署：自动建默认管理员，凭 INITIAL_ADMIN.txt 即可登录")
def t_bootstrap_admin(s):
    notice = s.app / "data" / "INITIAL_ADMIN.txt"
    assert_true(notice.exists(), "首次启动应生成 data/INITIAL_ADMIN.txt")
    text = notice.read_text(encoding="utf-8")
    import re as _re
    m = _re.search(r"用户名:\s*(\S+)", text)
    p = _re.search(r"密码:\s*(\S+)", text)
    assert_true(m and p, "文件应含用户名与密码")
    # 密码必须满足强度策略（否则自己生成的密码自己都改不了）
    assert_true(len(p.group(1)) >= 8, "默认密码长度应 >= 8")
    code, d = s.post("/api/login", {"username": m.group(1), "password": p.group(1)})
    assert_eq(code, 200, "默认管理员应能直接登录")
    tok = d.get("token")
    assert_true(bool(tok), "应返回 token")
    code, me = s.get("/api/me", tok)
    assert_true(me.get("is_admin"), "默认账号应是管理员")


@case("首次部署：已有用户时不重复创建管理员（重启幂等）")
def t_bootstrap_idempotent(s):
    assert_eq(s.sql("SELECT COUNT(*) FROM user_users")[0][0], 1, "空库启动应恰好 1 个用户")
    # 用同一运行目录再跑一次 ensure_schema：应返回 None（不重复建号）
    env = dict(os.environ, SHOPLOG_ROOT=str(s.app),
               SHOPLOG_SITE_DIR=str(s.tmp / "site"))
    r = subprocess.run(
        [PY, "-c", "import server;print(server.ensure_schema())"],
        cwd=str(SCRIPTS), env=env, capture_output=True, text=True, timeout=60)
    assert_eq(r.returncode, 0, f"重跑 ensure_schema 应成功: {r.stderr[-300:]}")
    assert_true("None" in r.stdout, f"已有用户时不应再建管理员，实际输出: {r.stdout.strip()}")
    assert_eq(s.sql("SELECT COUNT(*) FROM user_users")[0][0], 1, "用户数不应变化")


@case("图片：先上传归档，编辑时可删单张并清理磁盘文件")
def t_images_flow(s):
    tok = s.make_user("img1", "Img@123456")
    code, d = s.post("/api/images", {"images": [PNG_1PX, PNG_1PX],
                                     "purchase_date": "2026-10-01",
                                     "name": "测试图"}, tok)
    assert_eq(code, 200, "预上传应成功")
    paths = d.get("images") or []
    assert_eq(len(paths), 2, "应返回两张图的归档路径")
    for p in paths:
        assert_true(p.startswith("images/"), f"路径应在 images/ 下: {p}")
        assert_true((s.app / p).is_file(), f"磁盘文件应存在: {p}")

    code, d2 = s.post("/api/add", {"name": "带图记录", "price": 1,
                                   "category": "其他", "images": paths}, tok)
    assert_eq(code, 200, "新增应成功")
    iid = d2["id"]
    row = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == iid][0]
    assert_eq(len(row["images"]), 2, "记录应关联 2 张图")

    # 编辑：只保留第一张 → 第二张的磁盘文件应被删除
    code, d3 = s.post("/api/update", {"id": iid, "images": [paths[0]]}, tok)
    assert_eq(code, 200, "更新应成功")
    assert_eq(d3.get("images_removed"), 1, "应报告删除 1 个文件")
    assert_true(not (s.app / paths[1]).exists(), "被移除的文件应从磁盘删除")
    assert_true((s.app / paths[0]).is_file(), "保留的文件应还在")
    row2 = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == iid][0]
    assert_eq(len(row2["images"]), 1, "记录里应只剩 1 张图")

    # 删单张接口
    code, d4 = s.post("/api/images/delete", {"path": paths[0], "item_id": iid}, tok)
    assert_eq(code, 200, "删单张应成功")
    assert_true(not (s.app / paths[0]).exists(), "文件应已删除")
    row3 = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == iid][0]
    assert_eq(len(row3["images"]), 0, "记录里不应再有图")

    # 删除记录时，关联图片也应一起清理
    code, d5 = s.post("/api/images", {"images": [PNG_1PX]}, tok)
    p2 = d5["images"][0]
    iid2 = s.post("/api/add", {"name": "待删带图", "price": 1, "category": "其他",
                               "images": [p2]}, tok)[1]["id"]
    assert_eq(s.post("/api/delete", {"id": iid2}, tok)[0], 200, "删除记录应成功")
    assert_true(not (s.app / p2).exists(), "记录删除后图片文件也应清理")


@case("图片：HEIF(.heif) 上传自动转 JPG（mif1 容器、字节为 JPEG、可解码）")
def t_heif_upload(s):
    heif_bytes, has_text = make_heif_sample()
    if heif_bytes is None:
        print("     [跳过] 本机无法生成 HEIF 样本（缺 sips / Pillow）")
        return
    head = sniff_head_bytes(heif_bytes)
    # 前置：样本是真 HEIF（ftyp 主品牌 mif1），不是改了后缀的 JPEG
    assert_eq(head[4:8], b"ftyp", "样本应是 ISO-BMFF 容器")
    assert_true(head[8:12] in (b"mif1", b"msf1"), f"样本主品牌应是 mif1/msf1，实际: {head[8:12]!r}")
    assert_true(head[:3] != b"\xff\xd8\xff", "样本不应是 JPEG 字节")

    tok = s.make_user("heif1", "Heif@123456")
    b64 = base64.b64encode(heif_bytes).decode()
    code, d = s.post("/api/images", {"images": [b64], "filenames": ["IMG_3001.HEIF"],
                                     "purchase_date": "2026-11-03"}, tok)
    assert_eq(code, 200, ".heif 预上传应成功")
    paths = d.get("images") or []
    assert_eq(len(paths), 1, "应返回 1 个归档路径")
    p = paths[0]
    assert_true(p.lower().endswith(".jpg"), f".heif 应落成 .jpg，实际: {p}")
    assert_eq(d.get("converted"), 1, "应报告 1 张已转码")
    assert_true(not (d.get("unconverted") or []), "转码成功时不应有 unconverted")
    assert_true("IMG_3001" in p, f"未填商品名时应沿用原始文件名，实际: {p}")

    disk = s.app / p
    assert_true(disk.is_file(), f"归档文件应存在: {p}")
    disk_head = sniff_head(disk)
    assert_true(disk_head[:3] == b"\xff\xd8\xff", f"落盘字节应是 JPEG，实际头: {disk_head[:4]!r}")
    assert_true(disk_head[4:8] != b"ftyp", "落盘文件不应还是 HEIF 字节")

    pil = None
    try:
        from PIL import Image
        pil = Image
    except Exception:
        pass
    if pil is not None:
        with pil.open(disk) as im:
            w, h = im.size
            fmt = im.format
        assert_eq(fmt, "JPEG", "重新解码格式应是 JPEG")
        assert_true(w > 0 and h > 0, f"解码尺寸应有效: {w}x{h}")

    if has_text:
        import local_ocr
        ocr = local_ocr.ocr_fields([str(disk)])
        text = ocr.get("ocr_text") or ""
        assert_true(("牛奶" in text) or ("15.80" in text) or ("牛奶" in (ocr.get("name") or "")),
                    f"OCR 应读出图中文字，实际: {text!r}")

    # 一次性直传（/api/upload）同样要转成 .jpg
    code, d2 = s.post("/api/upload", {"images": [b64], "filenames": ["IMG_3002.heif"],
                                      "name": "HEIF 直传", "price": 12.5,
                                      "category": "食物"}, tok)
    assert_eq(code, 200, "/api/upload 直传 HEIF 应成功")
    row = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == d2["id"]][0]
    up = row["images"]
    assert_true(bool(up), "/api/upload 应归档图片")
    for q in up:
        assert_true(q.lower().endswith(".jpg"), f"/api/upload 的 HEIF 也应落成 .jpg: {q}")
        assert_true(sniff_head(s.app / q)[:3] == b"\xff\xd8\xff",
                    f"/api/upload 落盘字节应是 JPEG: {q}")
    assert_eq(row.get("health_score"), None, "无营养无配料时不应硬凑健康分")


@case("图片：伪 HEIF / 非图片转不了码时按 .heif 原后缀保留，不伪装成 .jpg")
def t_heif_kept_original(s):
    tok = s.make_user("heif2", "Heif@123456")
    # 头是 ftyp+mif1 但内容全是垃圾：嗅探认定是 HEIF 家族，所有转码器都会失败
    fake = b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1heic" + b"\x00" * 64
    code, d = s.post("/api/images", {"images": [base64.b64encode(fake).decode()],
                                     "filenames": ["broken.heif"],
                                     "purchase_date": "2026-11-03"}, tok)
    assert_eq(code, 200, "转码失败的 HEIF 也应受理（保留原文件）")
    p = (d.get("images") or [""])[0]
    assert_true(p.lower().endswith(".heif"), f"转码失败应保留原后缀 .heif（不得硬改成 .heic），实际: {p}")
    assert_eq(len(d.get("unconverted") or []), 1, "应返回转码失败清单")
    assert_true((s.app / p).read_bytes() == fake, "失败时应原字节原样保留")
    assert_true(not d.get("converted"), "失败时不应报告已转码")

    # 认不出格式的非图片：按原始文件名后缀如实保留，不改成 .jpg
    junk = b"this is definitely not an image" * 4
    code, d2 = s.post("/api/images", {"images": [base64.b64encode(junk).decode()],
                                      "filenames": ["note.heif"],
                                      "purchase_date": "2026-11-03"}, tok)
    assert_eq(code, 200, "非图片字节也应受理（如实保存）")
    p2 = (d2.get("images") or [""])[0]
    assert_true(p2.lower().endswith(".heif"), f"非图片应按原名后缀保留 .heif，实际: {p2}")
    assert_true((s.app / p2).read_bytes() == junk, "非图片字节应原样保留")
    assert_true(not d2.get("converted"), "非图片不应报告已转码")

    # 兜底后缀只取「真实容器对应」的：伪 HEIF 名字却叫 .png，不能被当成 png 存
    code, d3 = s.post("/api/images", {"images": [base64.b64encode(fake).decode()],
                                      "filenames": ["wrong.png"],
                                      "purchase_date": "2026-11-03"}, tok)
    assert_eq(code, 200, "后缀与字节不符时也应受理")
    p3 = (d3.get("images") or [""])[0]
    assert_true(p3.lower().endswith(".heic"), f"字节是 HEIF 时应回到 .heic 后缀，实际: {p3}")
    assert_true((s.app / p3).read_bytes() == fake, "字节应原样保留")


@case("图片：HEIC 上传自动转 JPG（扩展名/字节一致、可解码、OCR 出字）")
def t_heic_upload(s):
    heic_bytes, has_text = make_heic_sample()
    if heic_bytes is None:
        print("     [跳过] 本机没有 sips，无法生成 HEIC 样本")
        return
    # 前置：样本确实是 HEIC（ftyp 主品牌 heic），不是改了后缀的 JPEG
    assert_true(sniff_head_bytes(heic_bytes)[4:8] == b"ftyp"
                and sniff_head_bytes(heic_bytes)[8:12] in (b"heic", b"heix", b"mif1"),
                f"样本应是真 HEIC，实际头: {sniff_head_bytes(heic_bytes)[:12]!r}")

    tok = s.make_user("heic1", "Heic@123456")
    b64 = base64.b64encode(heic_bytes).decode()
    # 商品名故意留空：此时后端应拿前端带上来的原始文件名当存档名
    code, d = s.post("/api/images", {"images": [b64], "filenames": ["IMG_1106.HEIC"],
                                     "purchase_date": "2026-11-01"}, tok)
    assert_eq(code, 200, "HEIC 预上传应成功")
    paths = d.get("images") or []
    assert_eq(len(paths), 1, "应返回 1 个归档路径")
    p = paths[0]
    assert_true(p.lower().endswith(".jpg"), f"HEIC 应落成 .jpg，实际: {p}")
    assert_eq(d.get("converted"), 1, "应报告 1 张已转码")
    assert_true(not (d.get("unconverted") or []), "转码成功时不应有 unconverted")
    assert_true("IMG_1106" in p, f"未填商品名时应沿用原始文件名，实际: {p}")

    disk = s.app / p
    assert_true(disk.is_file(), f"归档文件应存在: {p}")
    head = sniff_head(disk)
    assert_true(head[:3] == b"\xff\xd8\xff", f"落盘字节应是 JPEG，实际头: {head[:4]!r}")
    assert_true(head[4:8] != b"ftyp", "落盘文件不应还是 HEIC 字节")

    # 可被重新解码（浏览器 <img> 与后续 OCR 都依赖这点）
    pil = None
    try:
        from PIL import Image
        pil = Image
    except Exception:
        pass
    if pil is not None:
        with pil.open(disk) as im:
            w, h = im.size
            fmt = im.format
        assert_eq(fmt, "JPEG", "重新解码格式应是 JPEG")
        assert_true(w > 0 and h > 0, f"解码尺寸应有效: {w}x{h}")

    # OCR 能读出图里的字
    if has_text:
        import local_ocr
        ocr = local_ocr.ocr_fields([str(disk)])
        text = ocr.get("ocr_text") or ""
        assert_true(("牛奶" in text) or ("15.80" in text) or ("牛奶" in (ocr.get("name") or "")),
                    f"OCR 应读出图中文字，实际: {text!r}")

    # 记录里也能正常关联这张转码后的图
    code, d2 = s.post("/api/add", {"name": "HEIC 商品", "price": 15.8, "category": "食物",
                                   "images": [p]}, tok)
    assert_eq(code, 200, "带 HEIC 转码图的记录应能保存")
    row = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == d2["id"]][0]
    assert_eq(row["images"], [p], "记录应关联转码后的 .jpg 路径")

    # 一次性走 /api/upload（base64 直传）：同样要转成 .jpg 落盘
    code, d3 = s.post("/api/upload", {"images": [b64], "filenames": ["IMG_2001.HEIC"],
                                      "name": "HEIC 直传", "price": 9.9,
                                      "category": "食物"}, tok)
    assert_eq(code, 200, "/api/upload 直传 HEIC 应成功（无营养表时曾 500）")
    row3 = [it for it in s.get("/api/items", tok)[1]["items"] if it["id"] == d3["id"]][0]
    up_imgs = row3["images"]
    assert_true(bool(up_imgs), "/api/upload 应归档图片")
    for q in up_imgs:
        assert_true(q.lower().endswith(".jpg"), f"/api/upload 的 HEIC 也应落成 .jpg: {q}")
        assert_true(sniff_head(s.app / q)[:3] == b"\xff\xd8\xff",
                    f"/api/upload 落盘字节应是 JPEG: {q}")
    # 图里没有营养表 / 配料表：评分应为空而不是抛异常
    assert_eq(row3.get("health_score"), None, "无营养无配料时不应硬凑健康分")


@case("图片：伪 HEIC/非图片转不了码时如实保留 .heic，不伪装成 .jpg")
def t_heic_kept_original(s):
    tok = s.make_user("heic2", "Heic@123456")
    # 头是 ftyp+heic 但内容是垃圾：嗅探认定是 HEIC，所有转码器都会失败
    fake = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1" + b"\x00" * 64
    code, d = s.post("/api/images", {"images": [base64.b64encode(fake).decode()],
                                     "filenames": ["broken.heic"],
                                     "purchase_date": "2026-11-02"}, tok)
    assert_eq(code, 200, "转码失败的 HEIC 也应受理（保留原文件）")
    p = (d.get("images") or [""])[0]
    assert_true(p.lower().endswith(".heic"), f"转码失败应保留 .heic，实际: {p}")
    assert_eq(len(d.get("unconverted") or []), 1, "应返回转码失败清单")
    assert_true((s.app / p).read_bytes() == fake, "失败时应原字节原样保留")
    assert_true(not d.get("converted"), "失败时不应报告已转码")

    # 认不出格式的非图片：按原始文件名后缀如实保留，不改成 .jpg
    junk = b"this is definitely not an image" * 4
    code, d2 = s.post("/api/images", {"images": [base64.b64encode(junk).decode()],
                                      "filenames": ["note.heic"],
                                      "purchase_date": "2026-11-02"}, tok)
    assert_eq(code, 200, "非图片字节也应受理（如实保存）")
    p2 = (d2.get("images") or [""])[0]
    assert_true(p2.lower().endswith(".heic"), f"非图片应按原名后缀保留，实际: {p2}")
    assert_true((s.app / p2).read_bytes() == junk, "非图片字节应原样保留")
    assert_true(not d2.get("converted"), "非图片不应报告已转码")


@case("图片：拒绝越界路径（目录穿越）")
def t_image_traversal(s):
    tok = s.make_user("img2", "Img@123456")
    for bad in ("images/../../etc/passwd", "/etc/passwd", "../data/shopping.db", "data/x.jpg"):
        code, _ = s.post("/api/images/delete", {"path": bad}, tok)
        assert_eq(code, 400, f"越界路径应被拒: {bad}")


@case("图片：原地旋转 90° 后宽高互换、路径不变；非 90 倍数与越界路径被拒")
def t_image_rotate(s):
    tok = s.make_user("img3", "Img@123456")
    code, d = s.post("/api/images", {"images": [PNG_4X2], "purchase_date": "2026-10-02",
                                     "name": "旋转测试图"}, tok)
    assert_eq(code, 200, "预上传应成功")
    path = d["images"][0]
    abs_path = s.app / path

    def size(p):
        out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(p)],
                             capture_output=True, text=True)
        w = re.search(r"pixelWidth:\s*(\d+)", out.stdout)
        h = re.search(r"pixelHeight:\s*(\d+)", out.stdout)
        return (int(w.group(1)), int(h.group(1)))

    assert_eq(size(abs_path), (4, 2), "上传原图应为 4x2")

    code, d2 = s.post("/api/images/rotate", {"path": path, "degrees": 90}, tok)
    assert_eq(code, 200, "旋转应成功")
    assert_eq(d2.get("path"), path, "旋转必须原地覆盖，路径不能变（记录里存的是这个路径）")
    assert_true(abs_path.is_file(), "旋转后文件仍应存在")
    assert_eq(size(abs_path), (2, 4), "顺时针 90° 后宽高应互换为 2x4")

    # 逆时针再转回去，尺寸还原
    assert_eq(s.post("/api/images/rotate", {"path": path, "degrees": -90}, tok)[0], 200,
              "逆时针旋转应成功")
    assert_eq(size(abs_path), (4, 2), "逆时针 90° 应转回 4x2")

    # 非法角度与越界路径
    assert_eq(s.post("/api/images/rotate", {"path": path, "degrees": 45}, tok)[0], 400,
              "非 90 度倍数应拒绝")
    assert_eq(s.post("/api/images/rotate",
                     {"path": "images/../../etc/passwd", "degrees": 90}, tok)[0], 400,
              "越界路径应拒绝")
    assert_eq(s.post("/api/images/rotate",
                     {"path": "images/2026-10/不存在.jpg", "degrees": 90}, tok)[0], 404,
              "文件不存在应返回 404")


@case("公开广场：按商品分组分页，同款不跨页")
def t_public_pagination(s):
    tok = s.make_user("pg1", "Pg@123456")
    for i in range(5):
        s.post("/api/add", {"name": f"分页商品{i}", "price": i + 1, "category": "其他"}, tok)
    for r in ("好用", "一般"):
        s.post("/api/add", {"name": "同款测试品", "price": 9, "category": "其他",
                            "review": r}, tok)

    code, d = s.get("/api/public?page=1&size=3", tok)
    assert_eq(code, 200, "分页请求应成功")
    assert_eq(d["total"], 6, "共 6 件不同商品")
    assert_eq(d["pages"], 2, "size=3 应分 2 页")
    assert_eq(len(d["groups"]), 3, "第一页应有 3 组")
    assert_true(d["has_next"] and not d["has_prev"], "首页的翻页标志应正确")

    d2 = s.get("/api/public?page=2&size=3", tok)[1]
    assert_eq(len(d2["groups"]), 3, "第二页应有 3 组")
    assert_true(d2["has_prev"] and not d2["has_next"], "末页的翻页标志应正确")

    # 同一商品的两条记录必须落在同一组，不能被分页切开
    all_groups = d["groups"] + d2["groups"]
    g = [x for x in all_groups if x["name"] == "同款测试品"]
    assert_eq(len(g), 1, "同款只应出现在一个分组里")
    assert_eq(len(g[0]["items"]), 2, "同款的两条评价应在同一组")

    # 越界页应返回空而不是报错
    d3 = s.get("/api/public?page=99&size=3", tok)[1]
    assert_eq(len(d3["groups"]), 0, "越界页应返回空")
    assert_true(d3["page"] == 99, "页码应被回显")


@case("公开广场：关键词搜索只返回匹配商品")
def t_public_search(s):
    tok = s.make_user("pg2", "Pg@123456")
    s.post("/api/add", {"name": "苹果汁饮料", "price": 5, "category": "其他"}, tok)
    s.post("/api/add", {"name": "香蕉牛奶", "price": 6, "category": "其他"}, tok)
    d = s.get("/api/public?q=" + urllib.parse.quote("苹果"), tok)[1]
    assert_eq(d["total"], 1, "应只命中 1 件商品")
    assert_eq(d["groups"][0]["name"], "苹果汁饮料", "命中商品应正确")


@case("用户：停用 → 回收站 → 恢复 → 永久删除（数据只在最后一步消失）")
def t_user_recycle_bin(s):
    admin = s.make_user("root6", "Root@12345", admin=True)
    tok = s.make_user("bin1", "Bin@123456")
    iid = s.post("/api/add", {"name": "回收站测试商品", "price": 2,
                              "category": "其他"}, tok)[1]["id"]
    uid = s.uid_of(admin, "bin1")

    # 1) 停用：不能登录，但数据仍在
    assert_eq(s.post("/api/users/active", {"id": uid, "active": False}, admin)[0], 200, "停用应成功")
    assert_eq(s.post("/api/login", {"username": "bin1", "password": "Bin@123456"})[0],
              403, "停用后不能登录")
    assert_eq(s.sql("SELECT COUNT(*) FROM shop_items WHERE id=?", (iid,))[0][0], 1, "停用不动数据")

    # 2) 移入回收站：正常列表消失、回收站可见、无法登录、数据保留
    code, _ = s.post("/api/users/delete", {"id": uid}, admin)
    assert_eq(code, 200, "软删应成功")
    names = [u["username"] for u in s.get("/api/users", admin)[1]["users"]]
    assert_true("bin1" not in names, "正常用户列表不应再出现")
    assert_true("bin1" in [u["username"] for u in s.get("/api/users?bin=1", admin)[1]["users"]],
                "应出现在回收站")
    assert_eq(s.post("/api/login", {"username": "bin1", "password": "Bin@123456"})[0],
              401, "回收站账号应按不存在处理")
    assert_eq(s.get("/api/items", tok)[0], 401, "旧 token 应失效")
    assert_eq(s.sql("SELECT COUNT(*) FROM shop_items WHERE id=?", (iid,))[0][0], 1,
              "软删除必须保留数据")
    pub = s.get("/api/public", admin)[1]["items"]
    assert_true(all(it["name"] != "回收站测试商品" for it in pub),
                "回收站账号的记录不应出现在公开广场")

    # 3) 恢复：立即可用
    code, _ = s.post("/api/users/restore", {"id": uid}, admin)
    assert_eq(code, 200, "恢复应成功")
    assert_eq(s.post("/api/login", {"username": "bin1", "password": "Bin@123456"})[0],
              200, "恢复后应能登录")
    assert_true("bin1" in [u["username"] for u in s.get("/api/users", admin)[1]["users"]],
                "应回到正常列表")
    pub2 = s.get("/api/public", admin)[1]["items"]
    assert_true(any(it["name"] == "回收站测试商品" for it in pub2),
                "恢复后记录应重新出现在公开广场")

    # 4) 不在回收站时不能永久删除（防止一步误删）
    assert_eq(s.post("/api/users/purge", {"id": uid}, admin)[0], 400,
              "未进回收站时永久删除应被拒")

    # 5) 软删 → 永久删除：数据真正消失
    assert_eq(s.post("/api/users/delete", {"id": uid}, admin)[0], 200, "再次软删")
    code, d = s.post("/api/users/purge", {"id": uid}, admin)
    assert_eq(code, 200, "永久删除应成功")
    assert_eq(s.sql("SELECT COUNT(*) FROM shop_items WHERE user_id=?", (uid,))[0][0], 0,
              "该用户记录应被删除")
    assert_eq(s.sql("SELECT COUNT(*) FROM user_users WHERE id=?", (uid,))[0][0], 0,
              "用户应被删除")
    assert_true("bin1" not in [u["username"] for u in s.get("/api/users?bin=1", admin)[1]["users"]],
                "回收站里也应消失")


@case("用户：不能删除自己，也不能永久删除自己")
def t_user_self_delete(s):
    admin = s.make_user("root8", "Root@12345", admin=True)
    uid = s.uid_of(admin, "root8")
    assert_eq(s.post("/api/users/delete", {"id": uid}, admin)[0], 400, "不能删自己")
    assert_eq(s.post("/api/users/purge", {"id": uid}, admin)[0], 400, "不能永久删自己")


@case("用户：重置密码后回收站也登录不了（token 已被轮换）")
def t_user_deleted_token(s):
    admin = s.make_user("root9", "Root@12345", admin=True)
    tok = s.make_user("bin2", "Bin2@1234")
    uid = s.uid_of(admin, "bin2")
    s.post("/api/users/delete", {"id": uid}, admin)
    assert_eq(s.get("/api/me", tok)[0], 401, "进回收站后旧 token 失效")
    # 恢复后旧 token 也回不来（token 已轮换），必须重新登录
    s.post("/api/users/restore", {"id": uid}, admin)
    assert_eq(s.get("/api/me", tok)[0], 401, "恢复不会复活旧 token")


@case("退出登录：服务端下发过期 Cookie（JS 删不掉 HttpOnly）")
def t_logout(s):
    tok = s.make_user("lo1", "Lo@123456")
    code, headers, d = s.req_full("POST", "/api/logout", {}, tok)
    assert_eq(code, 200, "退出应成功")
    cookie = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
    assert_true("dailylog_token=" in cookie, f"应下发清除 Cookie 的响应头，实际: {cookie!r}")
    assert_true("Max-Age=0" in cookie, f"Cookie 应过期，实际: {cookie!r}")
    assert_true("HttpOnly" in cookie, "清除时也要保持 HttpOnly 属性")
    # 退出不作废 API Token（CLI/skill 仍在用）
    assert_eq(s.get("/api/me", tok)[0], 200, "退出网页不应把 API Token 一起废掉")


@case("设置：只回脱敏凭据，不回明文 Token / apikey")
def t_settings_token_plain(s):
    tok = s.make_user("tk1", "Tk@123456")
    code, d = s.get("/api/settings", tok)
    assert_eq(code, 200, "读取设置应成功")
    u = d.get("user") or {}
    # 0.8.26：/api/settings 只给脱敏值，明文只在各自签发通道出现
    assert_true("token" not in u, "设置不应回明文 token")
    assert_true("apikey" not in u, "设置不应回明文 apikey")
    assert_true(tok not in str(u), "响应里不应出现完整 token 值")
    assert_true("*" in (u.get("token_masked") or ""), "应回带掩码的 token")
    assert_true("*" in (u.get("apikey_masked") or ""), "应回带掩码的 apikey")


@case("公开广场：不泄露购买记录（价格/日期/渠道/地点/数量）")
def t_public_no_purchase_data(s):
    tok = s.make_user("pv1", "Pv@123456")
    s.post("/api/add", {
        "name": "公开字段测试品", "price": 88.8, "category": "食品",
        "purchase_date": "2026-10-01", "channel": "天猫", "place": "上海",
        "quantity": 3, "review": "还不错", "share_note": "推荐",
        "images": ["images/2026-10/fake.jpg"], "rating": 4,
        "ingredients": "小麦粉", "brand": "某牌", "tags": "零食",
    }, tok)
    d = s.get("/api/public", tok)[1]
    g = [x for x in d["groups"] if x["name"] == "公开字段测试品"][0]
    it = g["items"][0]

    # 0.5.2 起公开广场是大图卡片：图片 / 成分 / 营养 / 食用方式改为可公开；
    # 购买记录类字段（含生产日期、到期日）仍然一律不出现。
    for hidden in ("price", "purchase_date", "channel", "place", "quantity",
                   "currency", "paid_price", "original_price",
                   "unit_price", "purchase_history", "source",
                   "expiry_date", "produced_date"):
        assert_true(hidden not in it, f"购买/明细字段 {hidden} 不应出现在公开接口")

    for shown in ("name", "brand", "category", "review", "share_note", "rating",
                  "owner_name", "images", "ingredients", "eating_method"):
        assert_true(shown in it, f"可共享字段 {shown} 应出现")

    # 分组里也不应带「最近购买时间」
    assert_true("last_date" not in g, "分组不应返回 last_date（购买时间）")


@case("公开图片：只流出挂在公开记录上的图（私有/越界一律拒绝）")
def t_public_image_guard(s):
    tok = s.make_user("pi1", "Pi@123456")
    # 公开记录带一张图
    s.post("/api/add", {
        "name": "公开图片测试品", "category": "食品", "purchase_date": "2026-10-02",
        "images": ["images/2026-10/pub-visible.jpg"], "visibility": "public",
    }, tok)
    # 私有记录带一张图
    s.post("/api/add", {
        "name": "私有图片测试品", "category": "食品", "purchase_date": "2026-10-02",
        "images": ["images/2026-10/pub-hidden.jpg"], "visibility": "private",
    }, tok)

    ok_pub = s.raw_get("/api/public-image?p=images/2026-10/pub-visible.jpg")
    ok_priv = s.raw_get("/api/public-image?p=images/2026-10/pub-hidden.jpg")
    ok_none = s.raw_get("/api/public-image?p=images/2026-10/nope.jpg")
    ok_esc = s.raw_get("/api/public-image?p=" + urllib.parse.quote("../config.example.json"))

    # 文件本身不存在（用例不落盘真实图片）→ 404 而不是 200 裸奔；
    # 关键是「私有图 / 越界路径」绝不能返回 200
    assert_true(ok_priv[0] in (403, 404), f"私有记录图片不应可访问，实际 {ok_priv[0]}")
    assert_true(ok_none[0] == 404, f"不存在的图片应 404，实际 {ok_none[0]}")
    assert_true(ok_esc[0] in (400, 403, 404), f"越界路径应被拒绝，实际 {ok_esc[0]}")
    assert_true(ok_pub[0] in (200, 404), f"公开图片接口应正常响应，实际 {ok_pub[0]}")


@case("公开广场：免登录可访问")
def t_public_no_auth(s):
    s.make_user("pv2", "Pv@123456")
    code, d = s.get("/api/public")   # 不带任何 token
    assert_eq(code, 200, "未登录也应能读公开广场")
    assert_true(isinstance(d.get("groups"), list), "应返回分组数组")


# ------------------------------------------------- 前端展示层（shared.js 单一来源）
# 背景：个人页与公开广场曾经各写一份展示逻辑，导致公开页星级用 Math.round 取整、
# 半星显示不出来，营养成分单位也不一致（千焦/克 vs kJ/g）。
# 现在两页必须共用 site/shared.js，任何人再把公共函数抄回页面里都会被这里拦下。
SHARED_NAMES = ["esc", "money", "amt", "starStr", "healthScore", "healthGrade",
                "healthColor", "nutriTable", "nutriSummary", "initial"]
CONST_NAMES = ["NUTRI_LABEL", "NUTRI_UNIT", "NRV", "NUTRI_ORDER"]
REDEFINE_RE = re.compile(
    r"^\s*(?:function\s+(?:%s)\b|const\s+(?:%s)\b)" % ("|".join(SHARED_NAMES), "|".join(CONST_NAMES)),
    re.M)


@case("展示层：两页共用 shared.js，公共函数不得重复定义")
def t_shared_display_layer(s):
    site = ROOT / "site"
    shared = site / "shared.js"
    assert_true(shared.exists(), "缺少 site/shared.js")

    shared_txt = shared.read_text(encoding="utf-8")
    for fn in SHARED_NAMES:
        assert_true(re.search(r"function\s+%s\s*\(" % fn, shared_txt),
                    f"shared.js 缺少函数 {fn}")

    for page in ("index.html", "public.html"):
        p = site / page
        assert_true(p.exists(), f"缺少 site/{page}")
        txt = p.read_text(encoding="utf-8")
        assert_true('src="/shared.js"' in txt, f"site/{page} 未引用 /shared.js")
        bad = REDEFINE_RE.findall(txt)
        assert_true(not bad, f"site/{page} 重复定义了公共函数 {bad}，展示逻辑必须只写在 shared.js")

    # nginx 必须放行 /shared.js，否则免登录的公开广场加载不到
    conf = ROOT / "docs" / "nginx.single-entry.conf.example"
    if conf.exists():
        c = conf.read_text(encoding="utf-8")
        assert_true("location = /shared.js" in c,
                    "nginx 模板未放行 /shared.js，公开广场会白屏")


@case("展示层：星级支持半星（node 实跑 shared.js）")
def t_shared_star_half(s):
    shared_txt = (ROOT / "site" / "shared.js").read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        # 没有 node 时退化为源码断言：至少不能再用 Math.round 取整星级
        body = shared_txt.split("function starStr")[1][:400]
        assert_true("Math.round" not in body, "starStr 不应再用 Math.round 取整（半星会丢）")
        assert_true('class="half"' in shared_txt, "starStr 缺少半星实现")
        return

    js = """
    global.window = global;
    global.document = {
      getElementById: function(){ return null; },
      head: { appendChild: function(){} },
      createElement: function(){ return {}; }
    };
    """ + shared_txt + """
    console.log(JSON.stringify({
      s35: SL.starStr(3.5), s4: SL.starStr(4), s0: SL.starStr(0), s5: SL.starStr(5),
      esc: SL.esc('<a href="x">'), money: SL.money(1234.5),
      hcNull: SL.healthColor(null), hc85: SL.healthColor(85),
      nutri: SL.nutriTable({energy_kj:840, protein_g:6}),
      grade: SL.healthGrade(85)
    }));
    """
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=60)
    assert_eq(r.returncode, 0, f"shared.js 在 node 下执行失败：{r.stderr[:300]}")
    d = json.loads(r.stdout.strip().splitlines()[-1])

    # 3.5 星 = 3 颗实心 + 1 颗半星 + 1 颗空心
    assert_eq(d["s35"].count('class="on"'), 3, "3.5 星应有 3 颗实心")
    assert_eq(d["s35"].count('class="half"'), 1, "3.5 星应有 1 颗半星")
    assert_eq(d["s35"].count("<i>★</i>"), 1, "3.5 星应有 1 颗空心")
    assert_eq(d["s4"].count('class="on"'), 4, "4 星应有 4 颗实心")
    assert_eq(d["s4"].count('class="half"'), 0, "整数分不应有半星")
    assert_eq(d["s5"].count('class="on"'), 5, "5 星应全实心")
    assert_eq(d["s0"], "", "0 分不渲染星级")
    assert_true("&lt;" in d["esc"] and "&quot;" in d["esc"], "esc 转义不完整")
    assert_eq(d["money"], "¥1,234.50", "金额格式应为 ¥1,234.50")
    assert_eq(d["hcNull"], "", "健康分为 null 不应上色")
    assert_true(d["hc85"], "健康分 85 应返回颜色")
    assert_eq(d["grade"], "A", "85 分应为 A 级")
    assert_true("千焦" in d["nutri"], "营养单位应统一为中文（千焦/克/毫克）")


@case("展示层：排序以「单元」为单位，多口味组按第一个口味参与排序（node 实跑 index.html）")
def t_unit_sort(s):
    """0.6.18 修的 bug：先对 item 排序再聚合成组，组位置随组内哪条记录排在前面而漂移，
    tab 顺序也跟着跳。这里断言组单元只用第一个口味（最早录入）的字段参与排序。"""
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    node = shutil.which("node")
    if not node:
        assert_true("function sortUnits" in html, "缺少单元级排序 sortUnits")
        assert_true("function unitVal" in html, "缺少 unitVal")
        return

    js = r"""
    const html = __HTML__;
    function grab(name){
      const i = html.indexOf("function " + name + "(");
      if (i < 0) throw new Error("missing " + name);
      let depth = 0, started = false;
      for (let j = i; j < html.length; j++){
        const ch = html[j];
        if (ch === "{"){ depth++; started = true; }
        else if (ch === "}"){ depth--; if (started && depth === 0) return html.slice(i, j+1); }
      }
      throw new Error("unbalanced " + name);
    }
    eval(grab("buildUnits")); eval(grab("unitHead")); eval(grab("unitVal")); eval(grab("sortUnits"));
    const items = [
      {id:11, name:"单A", price:10, purchase_date:"2026-10-01", rating:4},
      {id:21, name:"组-口味1", price:2, purchase_date:"2026-10-24", rating:3, product_group:"g1", flavor_name:"桂花"},
      {id:5,  name:"单B", price:5, purchase_date:"2026-11-07", rating:5},
      {id:22, name:"组-口味2", price:20, purchase_date:"2026-11-01", rating:5, product_group:"g1", flavor_name:"茉莉"}
    ];
    const name = u => u.type === "group" ? "G" : u.item.name;
    const seq = k => sortUnits(buildUnits(items), k).map(name);
    const g = sortUnits(buildUnits(items), "price").find(u => u.type === "group");
    console.log(JSON.stringify({
      price: seq("price"), priceAsc: seq("priceAsc"),
      date: seq("date"), dateAsc: seq("dateAsc"), rating: seq("rating"),
      tabs: g.items.map(x => x.flavor_name), headId: g.items[0].id
    }));
    """
    js = js.replace("__HTML__", json.dumps(html))
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=60)
    assert_eq(r.returncode, 0, f"index.html 排序逻辑在 node 下执行失败：{r.stderr[:300]}")
    d = json.loads(r.stdout.strip().splitlines()[-1])

    # 组内口味恒按 id 升序，「第一个口味」不随排序漂移
    assert_eq(d["headId"], 21, "组内第一个口味应为最早录入（id 最小）那条")
    assert_eq(d["tabs"], ["桂花", "茉莉"], "组内 tab 顺序应固定为录入顺序")
    # 组单元只按第一个口味（price=2）参与排序，不受组内另一口味 price=20 影响
    assert_eq(d["price"], ["单A", "单B", "G"], "价格↓ 应按首口味 2 排在最后")
    assert_eq(d["priceAsc"], ["G", "单B", "单A"], "价格↑ 应按首口味 2 排在最前")
    assert_eq(d["date"], ["单B", "G", "单A"], "日期↓ 应按首口味 10-24 定位组")
    assert_eq(d["dateAsc"], ["单A", "G", "单B"], "日期↑ 应按首口味 10-24 定位组")
    # 评分↓ 取首口味 rating=3，而不是组内更高的 5
    assert_eq(d["rating"], ["单B", "单A", "G"], "评分↓ 应取首口味 rating，不得取组内最高分")


@case("保质期提醒页：到期日解析与三段分组（node 实跑 expiry.html）")
def t_expiry_buckets(s):
    """site/expiry.html：顶部即将到期 / 中间一个月以上 / 底部已过期。
    到期日优先取 expiry_date（可能带「（生产日期+保质期推算）」这类中文后缀），
    缺失时按 produced_date + shelf_life（天/个月/年）推算，两者都没有的记录不纳入提醒。
    0.6.29：勾选「吃完了/用完了」改为后端持久化（items.consumed_at），
    splitRows 只按 consumed_at 分流，不再读本机 localStorage。"""
    html = (ROOT / "site" / "expiry.html").read_text(encoding="utf-8")
    index = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert_true('href="/expiry.html"' in index, "index.html 缺少保质期提醒入口")
    assert_true("function classify" in html, "缺少三段分组 classify")
    assert_true('href="/index.html#item-' in html, "提醒行未链接到记录详情（#item-<id>）")
    # 深链落点：卡片必须带 id，且首页要能处理 #item-<id>（含路由切换后的 hashchange）
    assert_true('id="item-${it.id}"' in index, "cardHTML 未输出 id=\"item-<id>\" 锚点")
    assert_true('id="item-${items[0].id}"' in index, "groupHTML 未输出组锚点")
    assert_true("function jumpToHash" in index, "index.html 缺少 jumpToHash 深链处理")
    assert_true('addEventListener("hashchange"' in index, "index.html 未监听 hashchange")

    node = shutil.which("node")
    if not node:
        return

    js = r"""
    const html = __HTML__;
    function grab(name){
      const i = html.indexOf("function " + name + "(");
      if (i < 0) throw new Error("missing " + name);
      let depth = 0, started = false;
      for (let j = i; j < html.length; j++){
        const ch = html[j];
        if (ch === "{"){ depth++; started = true; }
        else if (ch === "}"){ depth--; if (started && depth === 0) return html.slice(i, j+1); }
      }
      throw new Error("unbalanced " + name);
    }
    function grabLine(marker){
      const i = html.indexOf(marker);
      if (i < 0) throw new Error("missing " + marker);
      return html.slice(i, html.indexOf("\n", i)).replace("const TODAY", "var TODAY");
    }
    eval(grabLine("const TODAY"));
    eval(grab("parseDate")); eval(grab("calcExpiry")); eval(grab("expiryOf"));
    eval(grab("daysLeft")); eval(grab("fmtDate")); eval(grab("label")); eval(grab("classify"));
    eval(grab("splitRows"));

    const DAY = 86400000;
    const exp = o => { const d = expiryOf(o); return d ? fmtDate(d) : null; };

    // 三段分组：左边界 30 天仍算「即将到期」，31 天进「一个月以上」，负数进「已过期」
    const mk = (id, left, consumed) => ({ it: { id, name: "n" + id, consumed_at: consumed || null }, left });
    const c = classify([mk(1,5), mk(2,0), mk(3,45), mk(4,40), mk(5,-1), mk(6,-10), mk(7,31), mk(8,30)]);
    const ids = arr => arr.map(r => r.it.id);

    // 标了「用完」的（consumed_at 非空）从提醒三段里摘掉，其余保持原排序
    const sp = splitRows([mk(1, 5, "2026-11-10T09:00:00"), mk(2, -1), mk(3, 45, "2026-11-12T20:00:00"), mk(4, 40)]);

    console.log(JSON.stringify({
      plain:   exp({expiry_date:"2026-12-02"}),
      suffix:  exp({expiry_date:"2026-12-02（生产日期+保质期30天推算）"}),
      short:   exp({expiry_date:"2026/12/2"}),
      byDays:  exp({produced_date:"2026-10-01", shelf_life:"30天"}),
      byMonth: exp({produced_date:"2026-08-20", shelf_life:"6个月"}),
      byYear:  exp({produced_date:"2026-01-10", shelf_life:"1年"}),
      none:    expiryOf({name:"没有日期", shelf_life:"12个月"}),
      left:    daysLeft(new Date(TODAY.getTime() + 7*DAY)),
      labels:  [label(-10), label(0), label(3)],
      soon: ids(c.soon), later: ids(c.later), overdue: ids(c.overdue),
      counts: [c.soon.length, c.later.length, c.overdue.length],
      splitLive: ids(sp.live), splitEaten: ids(sp.eaten)
    }));
    """
    js = js.replace("__HTML__", json.dumps(html))
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=60)
    assert_eq(r.returncode, 0, f"expiry.html 分组逻辑在 node 下执行失败：{r.stderr[:300]}")
    d = json.loads(r.stdout.strip().splitlines()[-1])

    # 到期日解析：纯日期 / 带中文后缀 / 斜杠格式都要能读出年月日
    assert_eq(d["plain"], "2026-12-02", "标准 expiry_date 应解析为 2026-12-02")
    assert_eq(d["suffix"], "2026-12-02", "带中文后缀的 expiry_date 应仍能取到日期")
    assert_eq(d["short"], "2026-12-02", "斜杠格式日期应归一为 2026-12-02")
    # 缺失 expiry_date 时按生产日期 + 保质期推算（规则与 scripts/shop.py 一致）
    assert_eq(d["byDays"], "2026-10-31", "30 天保质期应推算为 2026-10-31")
    assert_eq(d["byMonth"], "2027-02-20", "6 个月保质期应推算为 2027-02-20")
    assert_eq(d["byYear"], "2027-01-10", "1 年保质期应推算为 2027-01-10")
    assert_eq(d["none"], None, "既无到期日也无生产日期时不生成提醒")
    assert_eq(d["left"], 7, "剩余天数应按整天计算")
    assert_eq(d["labels"], ["已过期 10 天", "今天到期", "剩 3 天"], "倒计时文案不符")
    # 排序：即将到期/一个月以上由近到远，已过期由「刚过期」到「过期最久」
    assert_eq(d["soon"], [2, 1, 8], "即将到期应按剩余天数升序，且含第 30 天")
    assert_eq(d["later"], [7, 4, 3], "一个月以上应按到期时间升序")
    assert_eq(d["overdue"], [5, 6], "已过期应按过期时间由近到远")
    assert_eq(d["counts"], [3, 3, 2], "三段数量不符")
    # 0.6.28：勾「吃完了」即移出提醒列表，只留在底部折叠区（可撤销）
    assert_eq(d["splitLive"], [2, 4], "标了用完的不应再出现在提醒三段里")
    assert_eq(d["splitEaten"], [3, 1], "已用完的应单独成组，且最近标记的排在前面")
    assert_true('data-eat="${it.id}"' in html, "提醒行缺少「吃完了/用完了」勾选按钮")
    assert_true("data-uneat" in html, "已用完列表缺少撤销按钮")
    # 0.6.29：状态改由后端承载，本机 key 只用于一次性迁移旧数据
    assert_true('localStorage.setItem("shoplog-expiry-done"' not in html, "不应再把勾选写进本机 localStorage")
    assert_true("migrateLocalDone" in html, "缺少 0.6.28 本机旧勾选的一次性迁移")
    assert_true('localStorage.removeItem("shoplog-expiry-done")' in html, "旧勾选迁移后应清掉本机 key")
    assert_true('"/api/consume"' in html, "勾选后未调用后端 /api/consume 落库")
    assert_true("consumed_at" in html, "expiry.html 未按 consumed_at 判定用完状态")
    assert_true("吃完了/用完了" in html, "文案应覆盖日用品，写成「吃完了/用完了」")
    assert_true("购入" in html, "提醒行应标明购买批次（购入日期）")
    assert_true("batchText" in html and "purchase_date" in html, "缺少批次（哪次买的）展示")
    assert_true("到期 " in html, "提醒行应同时展示批次到期日")
    assert_true("data-toggle-done" in html, "已用完分组缺少展开/收起")


@case("保质期提醒：勾选「吃完了/用完了」落库多端一致（/api/consume）")
def t_consume_persist(s):
    """0.6.29：已完成状态从本机 localStorage 改为后端字段 items.consumed_at。
    要求：① 勾选后 /api/items 能读到 consumed_at（换设备/换浏览器一致）；
    ② 撤销把它清回 NULL 并重新进提醒；③ 不能改别人的记录；④ 缺 id 报 400。"""
    a = s.make_user("uc", "Uc@123456")
    b = s.make_user("ud", "Ud@123456")
    code, d = s.post("/api/add", {"name": "酸奶", "price": 9.9, "category": "食品",
                                  "purchase_date": "2026-11-01", "expiry_date": "2026-11-20"}, a)
    assert_eq(code, 200, "新增应成功")
    iid = d["id"]

    def consumed_of(token):
        items = s.get("/api/items", token)[1]["items"]
        row = [it for it in items if it["id"] == iid]
        assert_true(bool(row), "记录应存在")
        return row[0].get("consumed_at")

    assert_true(not consumed_of(a), "新记录 consumed_at 应为空")

    code, d = s.post("/api/consume", {"id": iid, "consumed": True}, a)
    assert_eq(code, 200, "勾选应成功")
    assert_true(d.get("consumed_at"), "接口应回传标记时间")
    stamp = consumed_of(a)
    assert_true(bool(stamp), "勾选后 consumed_at 应落库并被 /api/items 读到")
    assert_true("T" in stamp, "consumed_at 应为 ISO 时间戳")

    # 撤销：清回 NULL，重新进提醒
    code, d = s.post("/api/consume", {"id": iid, "consumed": False}, a)
    assert_eq(code, 200, "撤销应成功")
    assert_true(consumed_of(a) is None, "撤销后 consumed_at 应清空")

    # 越权：B 不能标记 A 的记录
    code, d = s.post("/api/consume", {"id": iid, "consumed": True}, b)
    assert_eq(code, 403, "不能改别人的记录")
    assert_true(consumed_of(a) is None, "越权请求不应改动数据")

    # 参数缺失
    code, d = s.post("/api/consume", {"consumed": True}, a)
    assert_eq(code, 400, "缺 id 应报 400")
    # 未登录
    code, d = s.post("/api/consume", {"id": iid, "consumed": True})
    assert_true(code in (401, 403), "未登录不应放行")


@case("更新：评分与评价可改写且互不覆盖（含半星 / 0 分未评分）")
def t_update_rating_review(s):
    """0.6.22 用户反馈「网页编辑改不了评分星级和评价」——
    前端缺评分控件，后端 /api/update 白名单本已含 rating/review，这里锁死后端语义。"""
    tok = s.make_user("ur", "Ur@123456")
    iid = s.post("/api/add", {"name": "测试薯片", "price": 6.5, "category": "食物",
                              "purchase_date": "2026-11-01"}, tok)[1]["id"]

    def cur():
        return [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]

    code, _ = s.post("/api/update", {"id": iid, "rating": 3.5, "review": "有点咸"}, tok)
    assert_eq(code, 200, "更新评分与评价应成功")
    it = cur()
    assert_eq(it["rating"], 3.5, "半星评分 3.5 应原样落库（不得取整）")
    assert_eq(it["review"], "有点咸", "评价应落库")

    # 只改评分：未提交的 review 不能被清空
    s.post("/api/update", {"id": iid, "rating": 4}, tok)
    it = cur()
    assert_eq(it["rating"], 4.0, "评分应更新为 4")
    assert_eq(it["review"], "有点咸", "只改评分不应清空评价")

    # 只改评价：评分不能丢
    s.post("/api/update", {"id": iid, "review": "其实还挺脆"}, tok)
    it = cur()
    assert_eq(it["rating"], 4.0, "只改评价不应清空评分")
    assert_eq(it["review"], "其实还挺脆", "评价应更新")

    # 0 表示「未评分」，前端清除按钮走的就是这条路径
    s.post("/api/update", {"id": iid, "rating": 0}, tok)
    assert_eq(cur()["rating"], 0, "0 分应落库（前端按未评分渲染）")


@case("编辑弹窗：评分控件存在且编辑态可见、保存提交 rating（0.6.22 回归）")
def t_edit_rating_field(s):
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert_true('id="fRating"' in html, "缺评分滑块 #fRating")
    assert_true('id="fRatingStars"' in html, "缺星级预览容器")
    assert_true("function syncRating(" in html, "缺 syncRating 渲染函数")
    assert_true("function setRating(" in html, "缺 setRating 回填函数")
    assert_true("rating:ratingValue()" in html, "submitItem 未提交 rating，改了也不落库")
    # 评分行不得带 only-new，否则编辑态会被 setEntryMode/编辑分支隐藏
    line = [l for l in html.splitlines() if 'id="fRating"' in l][0]
    assert_true("only-new" not in line, "评分行不能加 .only-new（编辑态会被隐藏）")
    # 编辑弹窗必须回填原评分，否则一保存就把已有评分覆盖成 0
    seg = html.split("function openEditModal")[1].split("function submitItem")[0]
    assert_true("setRating(it.rating" in seg, "openEditModal 未回填 rating，保存会清零")
    assert_true('document.getElementById("fReview").value=it.review' in seg,
                "openEditModal 未回填评价")
    # 提交体里 review 必须仍在（注册过 rating 时误删 review 会导致评价丢失）
    body = html.split("function submitItem")[1].split("if(isReuse)")[0]
    assert_true("review," in body, "submitItem 的 base 缺 review 字段")


@case("编辑弹窗：缩略图 ✕ 不得复用卡片删除的 .del（否则会误删整条记录）")
def t_thumb_delete_class(s):
    """0.6.14 修的 bug：卡片「删除整条记录」用 .del + data-id 走全局事件委托，
    编辑弹窗的缩略图 ✕ 也用了 class="del"（只有 data-idx），于是点一下就会被
    全局委托当成删记录 → 弹「确定删除「undefined」吗」→ POST /api/delete
    带 id=null → 服务端 400「缺少 id」。这里用静态断言守住两条不变量。"""
    html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    assert_true('class="mini-del"' in html, "缩略图删除按钮应使用 .mini-del 类名")
    assert_true('querySelectorAll(".mini-del")' in html, "缩略图删除事件应绑定 .mini-del")
    assert_true('<button class="del" type="button" data-idx=' not in html,
                "缩略图按钮不能再用 .del（会和卡片删除的全局委托撞车）")
    tail = html.split('closest(".del")')[1][:300]
    assert_true("dataset.id" in tail,
                "全局 .del 委托必须校验 data-id，否则没有 id 的 .del 会被当成删记录")


@case("建表：品类扩展表列定义 shop.EXT_SCHEMAS 与 docs/schema.sql 一致")
def t_ext_schema_in_sync(s):
    """两份定义漂移过一次：beauty_items 少列，而 /api/items 的 LEFT JOIN 投影按
    shop.EXT_SCHEMAS 生成，结果拉列表必报 “no such column” → 连接直接断开。
    这里守住两份定义，防止再漂移。"""
    txt = (ROOT / "docs" / "schema.sql").read_text(encoding="utf-8")
    for t, cols in shop.EXT_SCHEMAS.items():
        m = re.search(r"CREATE TABLE IF NOT EXISTS %s \((.*?)\);" % shop.ext_table(t), txt, re.S)
        assert_true(m, f"docs/schema.sql 缺少品类扩展表 {shop.ext_table(t)}")
        have = set(re.findall(r"([a-z_]+)\s+(?:TEXT|INTEGER|REAL|VARCHAR)", m.group(1)))
        have.discard("item_id")
        assert_eq(sorted(have), sorted(cols), f"扩展表 {t} 的列定义与 shop.EXT_SCHEMAS 不一致")


@case("品类扩展表：美妆类字段可存可读（回归 schema.sql 缺列导致列表 500）")
def t_beauty_ext_roundtrip(s):
    tok = s.make_user("ubt", "Ubt@123456")
    code, d = s.post("/api/add", {
        "name": "保湿面霜", "price": 99, "category": "美妆护肤",
        "allergens": "含香精", "standard_no": "GB/T 29665",
        "eating_method": "洁面后取适量涂抹"}, tok)
    assert_eq(code, 200, "新增美妆商品应成功")
    rows = s.get("/api/items", tok)[1]["items"]
    row = [it for it in rows if it["id"] == d["id"]][0]
    assert_eq(row.get("allergens"), "含香精", "allergens 应能读回")
    assert_eq(row.get("standard_no"), "GB/T 29665", "standard_no 应能读回")


# ---------------------------------------------------------------- 健康评分
# 评分的唯一权威是 scripts/health_score.py：新增 / 编辑都必须在服务端算好，
# 前端只展示不再另算一套（否则同一件商品两个页面两个分）。
BAD_NUTRITION = {"energy_kj": 2500, "protein_g": 2, "fat_g": 40,
                 "carbs_g": 60, "sodium_mg": 900}
BAD_INGREDIENTS = "棕榈油、白砂糖、食用香精、氢化植物油"
GOOD_NUTRITION = {"energy_kj": 300, "protein_g": 10, "fat_g": 1,
                  "carbs_g": 10, "fiber_g": 6, "sodium_mg": 50}
GOOD_INGREDIENTS = "燕麦、全麦粉"


@case("健康评分：新增记录服务端自动算分并落库")
def t_health_on_add(s):
    tok = s.make_user("hs1", "Hs@123456")
    code, d = s.post("/api/add", {
        "name": "高油薯片", "price": 6.9, "category": "食品",
        "nutrition": BAD_NUTRITION, "ingredients": BAD_INGREDIENTS,
    }, tok)
    assert_eq(code, 200, "新增应成功")
    iid = d["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    hs = health_score.score_food(BAD_NUTRITION, BAD_INGREDIENTS)
    assert_true(it.get("health_score") is not None, "新增应自动算健康分（不能是 NULL）")
    assert_eq(it["health_score"], hs["score"], "落库分数应与后端规则一致")
    assert_eq(it["health_level"], hs["level"], "档位名称应与后端规则一致")
    assert_eq(it["health_grade"], hs["grade"], "A/B/C/D 档次应由后端换算")
    assert_eq(it["health_grade"], "D", "高油高钠零食应是 D 档")
    # 库里也要真的写进去（不是只在接口返回时现算）
    rows = s.sql("SELECT health_score, health_level FROM shop_items WHERE id=?", (iid,))
    assert_eq(rows[0][0], hs["score"], "shop_items.health_score 应落库")
    assert_eq(rows[0][1], hs["level"], "items.health_level 应落库")


@case("健康评分：品类路由唯一入口（非食品不得走食品口径）")
def t_health_routing(s):
    nut = {"energy_kj": 900, "protein_g": 2, "fat_g": 5, "carbs_g": 40, "sodium_mg": 300}
    ing = "水、甘油、肉豆蔻酸、氢氧化钾、泛醇"
    # 食品 → 食品口径
    assert_eq(health_score.score_by_category(nut, ing, "食物")["score"],
              health_score.score_food(nut, ing)["score"], "食物应走 score_food")
    # 非食品 → 日化口径（曾经 recalc 脚本直调 score_food，同商品线上 72 / 离线 63）
    assert_eq(health_score.score_by_category(nut, ing, "美妆护肤")["score"],
              health_score.score_cosmetic(ing)["score"], "非食品应走 score_cosmetic")
    assert_true(health_score.score_by_category(nut, ing, "美妆护肤")["score"]
                != health_score.score_food(nut, ing)["score"], "两套口径不应同分")


@case("营养归一化：非标键名 / 千卡 / 带单位字符串自动转标准键")
def t_nutrition_normalize(s):
    tok = s.make_user("nutr1", "Nu@123456")
    iid = s.post("/api/add", {
        "name": "归一化饼干", "price": 9.9, "category": "食品",
        "nutrition": {"energy": "1484kJ", "protein": "9.0g", "fat": 0.6,
                      "carbs": 77, "sugar": 0, "sodium": "164mg"},
    }, tok)[1]["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    n = it["nutrition"]
    assert_eq(set(n.keys()) >= {"energy_kj", "protein_g", "fat_g", "carbs_g", "sodium_mg"},
              True, "应归一化为标准键")
    assert_eq(n["energy_kj"], 1484.0, "带单位 kJ 应转为数字")
    assert_eq(n["protein_g"], 9.0, "带单位 g 应转为数字")
    assert_eq(n["sodium_mg"], 164.0, "带单位 mg 应转为数字")

    # 千卡自动换算
    iid2 = s.post("/api/add", {
        "name": "千卡标注饼干", "price": 9.9, "category": "食品",
        "nutrition": {"energy_kcal": 240, "protein_g": 5},
    }, tok)[1]["id"]
    n2 = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid2][0]["nutrition"]
    assert_eq(n2.get("energy_kj"), 1004.2, "240 kcal ≈ 1004.2 kJ")


@case("营养：整段中文营养成分表字符串能自动解析（不再静默存 null）")
def t_nutrition_text(s):
    tok = s.make_user("nutr2", "Nu@123456")
    text = ("每100g：能量1777kJ(≈425kcal)、蛋白质4.5g、脂肪15.3g、"
            "碳水化合物63.5g、糖3.2g、膳食纤维5.6g、钠798mg")
    iid = s.post("/api/add", {
        "name": "文本营养薯脆", "price": 3.5, "category": "食物",
        "nutrition": text,
    }, tok)[1]["id"]
    n = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]["nutrition"]
    assert_eq(n is not None, True, "文本营养串必须落库，不能是 null")
    assert_eq(n["energy_kj"], 1777.0, "能量按 kJ 直取")
    assert_eq(n["fat_g"], 15.3, "脂肪取总量，不能被其他脂肪标签干扰")
    assert_eq(n["fiber_g"], 5.6, "膳食纤维独立成键")
    assert_eq(n["sodium_mg"], 798.0, "钠按 mg 存储")


@case("营养：无法解析时必须 400 报错而不是写 null 抹掉数据")
def t_nutrition_reject(s):
    tok = s.make_user("nutr3", "Nu@123456")
    code, body = s.post("/api/add", {
        "name": "垃圾营养", "price": 1, "category": "食物",
        "nutrition": "随便一段没有任何营养标签的话",
    }, tok)
    assert_eq(code, 400, "无法解析的营养应返回 400")
    assert_eq("nutrition" in (body.get("error") or ""), True, "错误信息应指向 nutrition")


@case("健康评分：食物走食品规则，不能落入化妆品成分评分")
def t_health_food_rule(s):
    tok = s.make_user("nutr4", "Nu@123456")
    iid = s.post("/api/add", {
        "name": "食品评分薯片", "price": 3.5, "category": "食物",
        "ingredients": "马铃薯雪花全粉、植物油、食用香精",
        "nutrition": {"energy_kj": 1777, "protein_g": 4.5, "fat_g": 15.3,
                      "carbs_g": 63.5, "sodium_mg": 798},
    }, tok)[1]["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq("头皮" in (it.get("health_reason") or ""), False, "食品不应出现化妆品话术")
    assert_eq(it["health_score"] is not None, True, "食品应算出分数")


@case("更新：只改扩展字段也要真的落库（曾静默跳过）")
def t_update_ext_only(s):
    tok = s.make_user("ext1", "Ex@123456")
    iid = s.post("/api/add", {
        "name": "焦饼", "price": 12.9, "category": "食品",
        "nutrition": BAD_NUTRITION, "ingredients": BAD_INGREDIENTS,
    }, tok)[1]["id"]
    code, d = s.post("/api/update", {
        "id": iid, "nutrition_analysis": "碳水偏高，注意份量。", "eating_method": "开袋即食。",
    }, tok)
    assert_eq(code, 200, "更新应成功")
    assert_true(d.get("health_score") is not None, "更新后应回传健康分")
    rows = s.sql("SELECT nutrition_analysis, eating_method FROM shop_food_items WHERE item_id=?", (iid,))
    assert_eq(rows[0][0], "碳水偏高，注意份量。", "nutrition_analysis 应落库")
    assert_eq(rows[0][1], "开袋即食。", "eating_method 应落库")


@case("健康评分：没有营养也没有配料时不硬凑分")
def t_health_skips_without_data(s):
    tok = s.make_user("hs0", "Hs@123456")
    iid = s.post("/api/add", {"name": "纯棉T恤", "price": 59, "category": "衣服"}, tok)[1]["id"]
    it = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(it.get("health_score"), None, "无营养/配料数据不应给分")
    assert_eq(it.get("health_grade"), None, "无数据不应有档次")


@case("健康评分：改营养或配料后自动重算")
def t_health_on_update(s):
    tok = s.make_user("hs2", "Hs@123456")
    iid = s.post("/api/add", {
        "name": "燕麦片", "price": 19.9, "category": "食品",
        "nutrition": GOOD_NUTRITION, "ingredients": GOOD_INGREDIENTS,
    }, tok)[1]["id"]
    before = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(before["health_grade"], "A", "高纤低脂应是 A 档")
    # 只改配料（营养还是好的）→ 也要重算，且不能因为没传 nutrition 就把营养判空
    s.post("/api/update", {"id": iid, "ingredients": BAD_INGREDIENTS}, tok)
    mid = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_true(mid["health_score"] < before["health_score"],
                f"配料变差后分数应下降（{before['health_score']} → {mid['health_score']}）")
    # 再改营养 → 继续重算
    s.post("/api/update", {"id": iid, "nutrition": BAD_NUTRITION}, tok)
    after = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_true(after["health_score"] < mid["health_score"], "营养变差后分数应继续下降")
    assert_eq(after["health_grade"], "D", "高油高钠应是 D 档")
    # 评分只由服务端产出：普通用户传 health_score 一律丢弃并重算
    s.post("/api/update", {"id": iid, "health_score": 88}, tok)
    manual = [x for x in s.get("/api/items", tok)[1]["items"] if x["id"] == iid][0]
    assert_eq(manual["health_score"], after["health_score"],
              "普通用户传的分应被丢弃并按营养/配料重算")
    # 管理员人工复核：显式 force_health=true 才允许覆盖（update 仅限本人记录）
    admin = s.make_user("hsroot", "Hs@123456", admin=True)
    aid = s.post("/api/add", {"name": "管理员复核样", "price": 1, "category": "食物",
                              "nutrition": BAD_NUTRITION, "ingredients": BAD_INGREDIENTS}, admin)[1]["id"]
    s.post("/api/update", {"id": aid, "health_score": 88, "force_health": True}, admin)
    forced = [x for x in s.get("/api/items", admin)[1]["items"] if x["id"] == aid][0]
    assert_eq(forced["health_score"], 88.0, "管理员 force_health=true 时复核分应保留")


@case("健康评分：同款多口味缺配料的口味继承完整口味的分（不跳档）")
def t_health_group_align(s):
    """一包多口味 = 一个 product_group 下的多条记录。缺配料表的那条不能因为
    「少了一张表所以少扣分」反而拿到更高档次 —— 必须与同组完整口味对齐。"""
    tok = s.make_user("grp1", "Grp@123456")
    full_id = s.post("/api/add", {
        "name": "糯糯铜锣烧（浓厚生巧味）", "price": 9.9, "category": "食品",
        "product_group": "罗森 糯糯铜锣烧",
        "nutrition": {"energy_kj": 1232, "protein_g": 3.5, "fat_g": 17.4,
                      "carbs_g": 31.1, "sodium_mg": 95},
        "ingredients": "小麦粉、白砂糖、植物油、可可液块、麦芽糊精、食用香精、"
                       "单硬脂酸甘油酯、卡拉胶、柠檬酸、山梨酸钾、焦糖色、碳酸氢钠、食用盐",
    }, tok)[1]["id"]
    bare_id = s.post("/api/add", {
        "name": "糯糯铜锣烧（抹茶生巧味）", "price": 9.9, "category": "食品",
        "product_group": "罗森 糯糯铜锣烧",
        "nutrition": {"energy_kj": 1226, "protein_g": 3.4, "fat_g": 16.5,
                      "carbs_g": 32.8, "sodium_mg": 111},
    }, tok)[1]["id"]
    items = {x["id"]: x for x in s.get("/api/items", tok)[1]["items"]}
    a, b = items[full_id], items[bare_id]
    assert_true(b["health_score"] is not None, "缺配料表也要有分（按营养表算后再对齐）")
    assert_eq(b["health_score"], a["health_score"],
              f"缺配料口味应与完整口味同分（{b['health_score']} vs {a['health_score']}）")
    assert_eq(b["health_grade"], a["health_grade"], "同款两口味不应跨档")
    assert_true("同款多口味" in (b.get("health_reason") or ""), "理由应注明继承来源")
    # 补齐配料后应改回按自身数据评分，不再继承
    s.post("/api/update", {"id": bare_id, "ingredients": "小麦粉、抹茶粉、白砂糖、植物油"}, tok)
    after = {x["id"]: x for x in s.get("/api/items", tok)[1]["items"]}[bare_id]
    assert_true("同款多口味" not in (after.get("health_reason") or ""),
                "补表后应脱离继承，按自身数据算分")
    assert_true(after["health_score"] is not None, "补表后仍应有分")


@case("公开广场：按健康档次 A/B/C/D 筛选")
def t_public_grade_filter(s):
    tok = s.make_user("hs3", "Hs@123456")
    s.post("/api/add", {"name": "燕麦能量棒", "price": 9.9, "category": "食品",
                        "nutrition": GOOD_NUTRITION, "ingredients": GOOD_INGREDIENTS}, tok)
    s.post("/api/add", {"name": "罪恶薯片", "price": 6.9, "category": "食品",
                        "nutrition": BAD_NUTRITION, "ingredients": BAD_INGREDIENTS}, tok)
    s.post("/api/add", {"name": "纯棉卫衣", "price": 199, "category": "衣服"}, tok)

    def names(grade):
        d = s.get(f"/api/public?flat=1&size=100&grade={grade}", tok)[1]
        assert_true(d.get("ok"), f"grade={grade} 查询失败")
        return [it["name"] for it in d["items"]]

    assert_eq(sorted(names("A")), ["燕麦能量棒"], "A 档只应有高分商品")
    assert_eq(sorted(names("D")), ["罪恶薯片"], "D 档只应有低分商品")
    assert_eq(sorted(names("B")) + sorted(names("C")), [], "本例没有 B/C 档商品")
    assert_eq(sorted(names("none")), ["纯棉卫衣"], "none = 还没评分的商品")
    code, _ = s.get("/api/public?grade=X", tok)
    assert_eq(code, 400, "未知档次应 400")


@case("健康档次：后端 GRADE_BANDS 与前端 shared.js 阈值一致")
def t_grade_bands_consistent(s):
    # 后端阈值
    expect = {80: "A", 79: "B", 60: "B", 59: "C", 40: "C", 39: "D", 0: "D"}
    for score, grade in expect.items():
        g, name = health_score.grade_of(score)
        assert_eq(g, grade, f"{score} 分的档次应为 {grade}")
        assert_true(name, f"{score} 分应有档位名称")
    assert_eq(health_score.grade_of(None)[0], None, "空分不应有档次")

    # 前端阈值（node 实跑 shared.js 的 healthGrade，逐档比对）
    node = shutil.which("node")
    if not node:
        return
    shared_txt = (ROOT / "site" / "shared.js").read_text(encoding="utf-8")
    js = """
    global.window = global;
    global.document = {getElementById: function(){ return null; },
                       head: {appendChild: function(){}}, createElement: function(){ return {}; }};
    """ + shared_txt + """
    var scores = [0, 39, 40, 59, 60, 79, 80, 100];
    console.log(JSON.stringify(scores.map(function(s){ return [s, SL.healthGrade(s)]; })));
    """
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=60)
    assert_eq(r.returncode, 0, f"shared.js 执行失败：{r.stderr[:300]}")
    for score, grade in json.loads(r.stdout.strip().splitlines()[-1]):
        assert_eq(grade, health_score.grade_of(score)[0],
                  f"前端与后端在 {score} 分的档次不一致（前端 {grade}）")


@case("MCP：add_item 分类必填、非法值被拒、「食品」归一为「食物」")
def t_mcp_category_required(s):
    s.make_user("cat1", "Cat@123456")
    key = s.apikey_of("cat1")

    def call(arguments):
        return s.post("/api/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": "add_item", "arguments": arguments}},
                      token=key)

    # 1) 缺分类：必须报错，且不能落库
    code, d = call({"name": "无分类锅巴", "price": 9.9})
    assert_eq(code, 200, "MCP 调用本身应 200")
    assert_eq(d["result"]["isError"], True, "缺 category 应报错（不能默默写库）")
    assert_true("category" in d["result"]["content"][0]["text"], "错误信息应说明 category")
    assert_eq(len(s.sql("SELECT id FROM shop_items WHERE name='无分类锅巴'")), 0, "报错时不应落库")

    # 2) 枚举外的值：同样报错
    code, d = call({"name": "乱分类锅巴", "price": 9.9, "category": "零食锅巴"})
    assert_eq(d["result"]["isError"], True, "非法分类应报错")
    assert_eq(len(s.sql("SELECT id FROM shop_items WHERE name='乱分类锅巴'")), 0, "非法分类不应落库")

    # 3) 「食品」是常见误写：自动归一到前端枚举里的「食物」
    code, d = call({"name": "咸蛋黄黑米锅巴", "price": 13.7, "category": "食品"})
    assert_eq(d["result"]["isError"], False, "「食品」应被归一为「食物」并成功")
    iid = json.loads(d["result"]["content"][0]["text"])["id"]
    rows = s.sql("SELECT category FROM shop_items WHERE id=?", (iid,))
    assert_eq(rows[0][0], "食物", "落库分类应是归一后的「食物」")
    # 归一后要能命中扩展表路由（食品扩展字段真的写进 food_items）
    code, d = call({"name": "归一路由饼干", "price": 8.8, "category": "食品",
                    "nutrition": {"energy_kj": 1800, "fat_g": 20}, "ingredients": "小麦粉、植物油"})
    iid2 = json.loads(d["result"]["content"][0]["text"])["id"]
    assert_eq(len(s.sql("SELECT item_id FROM shop_food_items WHERE item_id=?", (iid2,))), 1,
              "归一后的分类应命中 food_items 扩展表")


@case("分类纠正：其他→食物 仅改分类也补建 food_items 行")
def t_cat_fix_creates_ext_row(s):
    """历史脏数据纠正：分类由「其他」改成「食物」时，即使不传扩展字段也要补建 food_items 行。

    曾经踩过：id=31 鳕鱼饼分类是「其他」，改成「食物」后 food_items 仍无行，
    规格/标准号等字段无处落盘，页面长期空白。
    """
    tok = s.make_user("cat2", "Cat@123456")
    key = s.apikey_of("cat2")
    def call(name, arguments):
        return s.post("/api/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": arguments}},
                      token=key)

    code, d = s.post("/api/add", {"name": "脏数据鳕鱼饼", "price": 13.95, "category": "其他"},
                     token=tok)
    assert_true(code in (200, 201), f"建脏数据应成功，得到 {code} {d}")
    iid = d.get("id") or (d.get("item") or {}).get("id")
    assert_true(iid, f"应返回新记录 id：{d}")
    assert_eq(len(s.sql("SELECT item_id FROM shop_food_items WHERE item_id=?", (iid,))), 0,
              "「其他」品类本不该有 food_items 行")

    code, d = call("update_item", {"id": iid, "category": "食物"})
    assert_eq(d["result"]["isError"], False, f"改分类应成功：{d}")
    assert_eq(s.sql("SELECT category FROM shop_items WHERE id=?", (iid,))[0][0], "食物", "分类应已改为食物")
    assert_eq(len(s.sql("SELECT item_id FROM shop_food_items WHERE item_id=?", (iid,))), 1,
              "仅改分类也应补建 food_items 行")


@case("MCP API Key：本人列表返回完整明文（可复制），管理员看他人仍脱敏")
def t_apikeys_plaintext(s):
    """网页「设置 → MCP API Key」要能直接复制完整 Key，不再「仅创建时可见一次」。

    - 本人 GET /api/apikeys 必须回完整 api_key（= 创建时返回值），prefix 仍保留给兼容方
    - 明文必须真的能鉴权（不是摆设），否则复制出去也用不了
    - 管理员 /api/users 走的是另一套脱敏逻辑，任何完整 Key 都不得泄露
    """
    tok = s.make_user("key1", "Key@123456")
    code, d = s.post("/api/apikeys", {"name": "家里脚本"}, token=tok)
    assert_eq(code, 200, "创建 Key 应成功")
    created = d.get("api_key") or ""
    assert_true(len(created) == 36, f"UUID4 长度应为 36，实际 {len(created)}")
    assert_eq(d.get("name"), "家里脚本", "备注名应回显")

    code, d = s.get("/api/apikeys", tok)
    assert_eq(code, 200, "本人读取 Key 列表应成功")
    keys = d.get("keys") or []
    assert_eq(len(keys), 1, "应恰好 1 把 Key")
    k = keys[0]
    assert_eq(k.get("api_key"), created, "本人列表必须返回完整明文 Key")
    assert_true("*" in (k.get("prefix") or ""), "prefix 应保留脱敏格式（兼容旧调用方）")
    assert_true(k.get("prefix") != created, "prefix 不得等于明文")
    assert_eq(k.get("is_active"), 1, "新建 Key 应处于启用状态")

    # 明文可直接用于 MCP 端点（复制出去就能用）
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}}}
    assert_eq(s.post("/api/mcp", init, token=created)[0], 200,
              "列表返回的明文 Key 应可直接鉴权 MCP")

    # 他人看不到这把 Key
    other = s.make_user("key2", "Key@123456")
    code, d2 = s.get("/api/apikeys", other)
    assert_eq(len(d2.get("keys") or []), 0, "不应看到他人 Key")

    # 管理员用户列表仍脱敏：无 api_key 字段、无明文
    admin = s.make_user("keyroot", "Keyroot@12345", admin=True)
    code, d3 = s.get("/api/users", admin)
    assert_eq(code, 200, "管理员用户列表应成功")
    row = [u for u in d3.get("users", []) if u.get("username") == "key1"]
    assert_true(row, "管理员列表应包含 key1")
    assert_true("api_key" not in row[0], "管理员列表不得出现 api_key 明文字段")
    assert_true("*" in (row[0].get("apikey_masked") or ""), "管理员列表应只给 apikey_masked")
    assert_true(created not in json.dumps(d3), "管理员列表不得泄露完整 MCP Key")

    # 删除后就查不到了
    kid = k.get("id")
    code, _ = s.post("/api/apikeys/delete", {"id": str(kid)}, token=tok)
    assert_eq(code, 200, "删除 Key 应成功")
    assert_eq(len(s.get("/api/apikeys", tok)[1].get("keys") or []), 0, "删除后列表应为空")


# ---------------------------------------------------------------- 公开访问模型（0.6.40）
def _live_lines(txt, leaders):
    """只保留「真实生效」的行：整行注释（#、//、/*、*、<!--）一律剔掉。
    模板和页面里都有解释历史方案的注释，注释里出现 auth_request / login.html
    不代表真的在拦截，断言必须按生效代码判断，否则一改注释就误报。"""
    out = []
    for ln in txt.splitlines():
        t = ln.strip()
        if not t:
            continue
        if any(t.startswith(c) for c in leaders):
            continue
        out.append(t)
    return out


@case("公开访问模型：nginx 模板不得挂页面级 auth_request / 401→302")
def t_public_access_model_nginx(s):
    conf = ROOT / "docs" / "nginx.single-entry.conf.example"
    assert_true(conf.exists(), "缺少 docs/nginx.single-entry.conf.example")
    live = _live_lines(conf.read_text(encoding="utf-8"), ("#",))
    joined = "\n".join(live)

    assert_true(not re.search(r"(?m)^\s*auth_request\b", joined),
                "nginx 模板仍有生效的 auth_request：页面层不得做登录拦截")
    assert_true(not re.search(r"error_page\s+401\s*=?\s*302", joined),
                "nginx 模板仍有 error_page 401 =302：未登录会被整页转成登录页")
    assert_true(not re.search(r"return\s+30\d\s+/?(?:.*/)?login\.html", joined),
                "nginx 模板仍有把未登录请求 302 到 login.html 的指令")

    # 页面与静态资源整体放行，接口仍走后端（后端按用户返回 401 JSON）
    assert_true(re.search(r"(?m)^\s*location\s+/\s*\{", joined),
                "nginx 模板缺少 location / 整体放行，页面无法公开访问")
    assert_true(re.search(r"(?m)^\s*location\s+/api/\s*\{", joined),
                "nginx 模板缺少 location /api/ 代理，接口鉴权应交给后端")


@case("公开访问模型：index/expiry 未登录不得整页跳登录页，须给引导态")
def t_public_access_model_pages(s):
    site = ROOT / "site"
    for page in ("index.html", "expiry.html"):
        p = site / page
        assert_true(p.exists(), f"缺少 site/{page}")
        txt = p.read_text(encoding="utf-8")
        live = _live_lines(txt, ("//", "/*", "*", "<!--"))
        joined = "\n".join(live)

        for ln in live:
            if "/login.html" not in ln:
                continue
            assert_true(not re.search(
                r"(?:location\.href|location\.replace|location\.assign|window\.location(?:\.href)?)\s*[=(]", ln),
                f"site/{page} 仍用整页跳转强制去 /login.html：{ln[:120]}")
        assert_true(".redirected" not in joined,
                    f"site/{page} 仍有 r.redirected 分支（说明仍按登录态整页跳转）")

        # 未登录引导态：提示条 + 登录/注册入口 + 「不显示个人数据」的说明
        assert_true('id="guestBanner"' in txt, f"site/{page} 缺少未登录提示条 #guestBanner")
        assert_true('href="/login.html"' in txt, f"site/{page} 引导态缺少登录入口")
        assert_true('href="/register.html"' in txt, f"site/{page} 引导态缺少注册入口")

    idx = (site / "index.html").read_text(encoding="utf-8")
    assert_true("renderGuestState" in idx, "index.html 缺少未登录引导态渲染 renderGuestState")
    exp = (site / "expiry.html").read_text(encoding="utf-8")
    assert_true("showGuest" in exp, "expiry.html 缺少未登录引导态渲染 showGuest")


@case("公开访问模型：页面放行不等于数据放行，接口未登录仍 401 JSON")
def t_public_access_model_api_isolated(s):
    for path in ("/api/items", "/api/me"):
        code, d = s.get(path)
        assert_eq(code, 401, f"{path} 未登录必须返回 401（不能靠页面拦截）")
        assert_eq(d.get("ok"), False, f"{path} 未登录响应应为 ok=false")
        assert_true(d.get("error"), f"{path} 未登录响应应带中文错误说明")
    code, d = s.post("/api/consume", {"id": 1, "consumed": True})
    assert_eq(code, 401, "/api/consume 未登录必须返回 401，接口层按用户隔离")
    # 已登录用户仍然只看到自己的数据（隔离未被公开访问改动破坏）
    tok = s.make_user("guest_a", "Guest@12345")
    code, d = s.get("/api/items", tok)
    assert_eq(code, 200, "登录后 /api/items 应成功")
    assert_eq(len(d.get("items") or []), 0, "新用户初始不应有任何记录")


# ---------------------------------------------------------------- 部署托管探测（0.6.41）
# 背景：deploy.sh 曾用 `supervisorctl status`（全量）的返回码判「supervisord 活没活」。
# 本机 scan-9092 / scanconf-9094 常驻 STOPPED，全量 status 恒返回 3，于是部署每次都以为
# supervisor 不可用，回退 double-fork 自己起一个，跟 supervisord 抢 8787 端口。
# 下面用「假 supervisorctl」驱动 deploy.sh 的真实探测代码（SHOPLOG_DEPLOY_PROBE=1 只探测不动作）。
_FAKE_CTL = r'''#!/bin/bash
# 假 supervisorctl：mode 由 FAKE_SUP_MODE 控制，其余参数（-c conf）忽略
mode="${FAKE_SUP_MODE:-alive_managed}"
sub=""; prog=""
i=1
while [ $i -le $# ]; do
  a="${!i}"
  if [ "$a" = "-c" ]; then i=$((i+2)); continue; fi
  if [ -z "$sub" ]; then sub="$a"; else prog="$a"; fi
  i=$((i+1))
done
case "$sub" in
  pid)
    [ "$mode" = "dead" ] && { echo "unix:///tmp/none.sock refused connection" >&2; exit 7; }
    echo 4242; exit 0 ;;
  status)
    if [ -z "$prog" ]; then
      # 全量 status：存在 STOPPED 程序时返回 3（正是老代码踩的坑）
      echo "csas-log-agent                  RUNNING   pid 2201, uptime 2:00:00"
      echo "scan-9092                       STOPPED   Dec 14 09:00 AM"
      echo "scanconf-9094                   STOPPED   Dec 14 09:00 AM"
      echo "shoppinglog                     RUNNING   pid 100, uptime 1:00:00"
      exit 3
    fi
    if [ "$mode" = "alive_unmanaged" ]; then
      echo "$prog: ERROR (no such process)"; exit 4
    fi
    echo "$prog                     RUNNING   pid 100, uptime 1:00:00"; exit 0 ;;
  *) exit 0 ;;
esac
'''


def _deploy_probe(mode, ctl=None, conf_exists=True):
    """跑一次 deploy.sh 的探测出口，返回 stdout 文本。"""
    tmp = Path(tempfile.mkdtemp(prefix="deploy_probe_"))
    try:
        app = tmp / "app"
        app.mkdir()
        (app / "config.local.json").write_text(json.dumps({"db": {"engine": "sqlite"}}), encoding="utf-8")
        if ctl is None:
            ctl = tmp / "supervisorctl"
            ctl.write_text(_FAKE_CTL, encoding="utf-8")
            ctl.chmod(0o755)
        conf = tmp / "supervisord.conf"
        if conf_exists:
            conf.write_text("[supervisorctl]\nserverurl=unix:///tmp/x.sock\n", encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "SHOPLOG_DEPLOY_PROBE": "1",
            "SHOPLOG_SRC": str(ROOT),
            "SHOPLOG_APP": str(app),
            "SHOPLOG_SUPERVISOR_CTL": str(ctl),
            "SHOPLOG_SUPERVISOR_CONF": str(conf) if conf_exists else str(tmp / "nope.conf"),
            "FAKE_SUP_MODE": mode,
        })
        r = subprocess.run(["bash", str(SCRIPTS / "deploy.sh")],
                           cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _probe_kv(out):
    """只取探测出口的两行输出（sup_mode= / prog_state=），别把日志里的等号混进来。"""
    kv = {}
    for ln in out.splitlines():
        ln = ln.strip()
        for key in ("sup_mode", "prog_state"):
            if ln.startswith(key + "="):
                kv[key] = ln[len(key) + 1:]
    return kv


@case("部署托管探测：其它程序 STOPPED 时仍必须走 supervisor（不得回退 double-fork）")
def t_deploy_probe_alive(s):
    rc, out = _deploy_probe("alive_managed")
    kv = _probe_kv(out)
    assert_eq(rc, 0, f"探测应正常退出，实际 rc={rc}，输出：{out[-800:]}")
    assert_eq(kv.get("sup_mode"), "alive",
              "全量 status 返回 3 时仍须判定 supervisord 可达（老代码在这里误判成不可用）")
    assert_eq(kv.get("prog_state"), "RUNNING", "已纳管的 shoppinglog 应读出 RUNNING")


@case("部署托管探测：判据必须是 supervisorctl pid，不能再用全量 status 返回码")
def t_deploy_probe_static(s):
    # 0.8.0：判活/探针实现移到 shared/deploy_common.sh（两个 deploy.sh 共用一份），
    # 所以静态断言同时检查「入口脚本」与「公共层」，语义仍是：
    #   判活只认 supervisorctl pid、不用全量 status 返回码、纳管判断识别 no such process
    txt = (SCRIPTS / "deploy.sh").read_text(encoding="utf-8")
    common = (ROOT / "shared" / "deploy_common.sh").read_text(encoding="utf-8")
    live = "\n".join(_live_lines(txt, ("#",))) + "\n" + "\n".join(_live_lines(common, ("#",)))
    assert_true(re.search(r"sup\s+pid\s*>", live), "缺少 `supervisorctl pid` 判活（deploy.sh / deploy_common.sh）")
    assert_true("sup_alive()" in live, "deploy.sh 缺少 sup_alive() 判活封装")
    assert_true("sup_prog_state()" in live, "deploy.sh 缺少 sup_prog_state() 纳管判断")
    assert_true("dc_sup_alive" in common, "公共层缺少 dc_sup_alive 判活")
    assert_true("dc_sup_prog_state" in common, "公共层缺少 dc_sup_prog_state 纳管判断")
    assert_true(not re.search(r"sup\s+status\s*>\s*/dev/null", live),
                "仍在用全量 `supervisorctl status` 的返回码判活（会因 STOPPED 程序误判）")
    assert_true("no such process" in live, "纳管判断须识别 `no such process` 输出")
    # 两条回退提示必须能区分「没找到 supervisor」与「supervisord 没在跑」
    assert_true("没找到可执行的 supervisorctl" in txt, "缺少「找不到 supervisorctl」的回退提示")
    assert_true("supervisord 没在跑" in txt, "缺少「supervisord 没在跑」的回退提示")


@case("部署托管探测：supervisord 真没在跑才回退 double-fork")
def t_deploy_probe_dead(s):
    rc, out = _deploy_probe("dead")
    kv = _probe_kv(out)
    assert_eq(rc, 0, f"探测应正常退出，实际 rc={rc}，输出：{out[-800:]}")
    assert_eq(kv.get("sup_mode"), "dead", "supervisorctl pid 连不上时判为 dead，才允许回退")
    assert_true("supervisord 没在跑" in out, "回退提示要说明是 supervisord 没在跑")


@case("部署托管探测：程序未纳管时判为 alive + 空状态，提示走 reread/update")
def t_deploy_probe_unmanaged(s):
    rc, out = _deploy_probe("alive_unmanaged")
    kv = _probe_kv(out)
    assert_eq(rc, 0, f"探测应正常退出，实际 rc={rc}，输出：{out[-800:]}")
    assert_eq(kv.get("sup_mode"), "alive", "程序未纳管不等于 supervisord 不可用")
    assert_eq(kv.get("prog_state"), "", "未纳管时状态应为空（不能把 ERROR 行当成状态）")


@case("部署托管探测：supervisorctl 缺失时判为 none，回退提示点明找不到工具")
def t_deploy_probe_no_ctl(s):
    rc, out = _deploy_probe("alive_managed", ctl=Path("/nonexistent/supervisorctl"))
    kv = _probe_kv(out)
    assert_eq(rc, 0, f"探测应正常退出，实际 rc={rc}，输出：{out[-800:]}")
    assert_eq(kv.get("sup_mode"), "none", "找不到可执行 supervisorctl 应判 none")
    assert_true("没找到可执行的 supervisorctl" in out, "回退提示要说明是找不到 supervisorctl")


# ---------------------------------------------------------------- 运行
def run_main_suite(filter_kw, verbose):
    """主站集成测试套件（原 run_tests.py 的 CASES）。返回 (通过数, 失败列表)。"""
    selected = [(n, f) for n, f in CASES if not filter_kw or filter_kw in n]
    if not selected:
        print(f"没有匹配的用例（filter={filter_kw}）")
        return 0, [("筛选", RuntimeError(f"没有匹配的用例（filter={filter_kw}）"), "")]

    print(f"[main] DailyLog 集成测试：共 {len(selected)} 个用例")
    passed, failed = 0, []
    t0 = time.time()
    for name, fn in selected:
        try:
            with Server() as s:
                fn(s)
            passed += 1
            print(f"  ✓ {name}")
        except Exception as e:
            failed.append((name, e, traceback.format_exc()))
            print(f"  ✗ {name}")
            print(f"      {type(e).__name__}: {e}")
            if verbose:
                print(traceback.format_exc())
    print(f"[main] 结果：{passed} 通过 / {len(failed)} 失败 / 共 {len(selected)}"
          f"  用时 {time.time() - t0:.1f}s")
    return passed, failed


def _parse_counts(out):
    """从子测试输出里解析 (通过数, 失败数)；解析不到就按「一个脚本算一例」。

    兼容三种既有汇总格式：
      - `通过 12 项，失败 0 项`              (test_bill_parser.py)
      - `[test_db_backend] 通过 17 / 17`     (test_db_backend.py / test_mcp_protocol.py)
      - 只有「全部通过」而无计数            (scripts/test_mcp.py)
    """
    if not out:
        return 1, 0
    m = re.search(r"通过\s*(\d+)\s*项，失败\s*(\d+)\s*项", out)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = re.search(r"通过\s*(\d+)\s*/\s*(\d+)", out)
    if m:
        got, total = int(m.group(1)), int(m.group(2))
        return got, max(0, total - got)
    return 1, 0


def _run_subprocess(label, cmd, cwd, verbose):
    """跑一个子测试文件；返回 (是否成功, 通过数, 失败数, 说明)。"""
    print(f"\n[{label}] $ {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        print(f"[{label}] 超时（>1800s）")
        return False, 0, 1, "超时"
    out = proc.stdout or ""
    tail = out.strip().splitlines()[-6:]
    for line in tail:
        print(f"  {line}")
    got, nfail = _parse_counts(out)
    if proc.returncode != 0:
        if verbose or not tail:
            print(out)
            print(proc.stderr or "")
        print(f"[{label}] 失败（退出码 {proc.returncode}）")
        return False, got, max(nfail, 1), f"退出码 {proc.returncode}"
    print(f"[{label}] 通过（{got} 项）")
    return True, got, nfail, f"{got} 项通过"


def run_utility_suite(verbose):
    """水电费侧单测：账单解析 + 数据库后端（两个既有测试文件，不重复维护）。"""
    ok_all, notes, tp, tf = True, [], 0, 0
    for label, name in (("utility/test_bill_parser", "test_bill_parser.py"),
                        ("utility/test_db_backend", "test_db_backend.py"),
                        ("utility/test_http_methods", "test_http_methods.py")):
        ok, got, nfail, note = _run_subprocess(
            label, [PY, str(ROOT / "utility" / "scripts" / name)], ROOT, verbose)
        ok_all = ok_all and ok
        tp += got
        tf += nfail
        notes.append(f"{name}: {note}")
    return ok_all, tp, tf, "; ".join(notes)


def run_mcp_suite(verbose):
    """MCP 套件：协议层（进程内）+ stdio 端到端（临时目录起服务，不碰生产库）。"""
    ok1, g1, f1, n1 = _run_subprocess(
        "mcp/protocol", [PY, str(SCRIPTS / "test_mcp_protocol.py")], ROOT, verbose)
    ok2, g2, f2, n2 = _run_subprocess(
        "mcp/stdio-e2e", [PY, str(SCRIPTS / "test_mcp.py")], ROOT, verbose)
    return (ok1 and ok2), g1 + g2, f1 + f2, f"protocol: {n1}; stdio-e2e: {n2}"


# ---------------------------------------------------------------- 日志层
@case("log_stamp")
def test_log_stamp(s):
    """shared/log：行首时间戳、同一行续写不重复加、空写不产前缀、install 幂等且可还原。

    纯函数用例，不依赖 s（服务实例）；签名统一是为了跑在同一个套件循环里。
    """
    sys.path.insert(0, str(ROOT))
    from shared.log import StampedStream, install, uninstall, _MARKER

    buf = io.StringIO()
    st = StampedStream(buf)
    st.write("[auth] 第一行\n")
    st.write("[auth] 续写无换行")
    st.write("结束\n")
    st.write("第二行\n")
    out = buf.getvalue().splitlines()
    assert len(out) == 3, out
    pat = r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} "
    for line in out:
        assert re.match(pat, line), line
    assert out[0].endswith("[auth] 第一行"), out[0]
    assert out[1].endswith("[auth] 续写无换行结束"), out[1]
    assert out[2].endswith("第二行"), out[2]

    # 空写入不得凭空产生前缀或换行
    st.write("")
    assert buf.getvalue().count("\n") == 3

    # 多行 traceback 每行都带时间戳（排查时代际切分依赖这一点）
    buf2 = io.StringIO()
    st2 = StampedStream(buf2)
    st2.write("Traceback (most recent call last):\n  File \"a.py\", line 1\nValueError: x\n")
    lines2 = buf2.getvalue().splitlines()
    assert len(lines2) == 3 and all(re.match(pat, x) for x in lines2), lines2

    # install 幂等 + uninstall 还原
    orig_out, orig_err = sys.stdout, sys.stderr
    try:
        install()
        install()
        wrapped = sys.stdout
        assert getattr(wrapped, _MARKER, False)
        install()
        assert sys.stdout is wrapped, "install 不应重复包装"
        assert getattr(sys.stderr, _MARKER, False)
    finally:
        uninstall()
    assert sys.stdout is orig_out and sys.stderr is orig_err


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-k", "--filter", default=None, help="只跑主站里名称含此串的用例")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--suite", default="all",
                    choices=["all", "main", "utility", "mcp"],
                    help="只跑指定套件（默认 all）")
    args = ap.parse_args()

    want = args.suite
    summary = []
    total_pass, total_fail = 0, 0

    if want in ("all", "main"):
        passed, failed = run_main_suite(args.filter, args.verbose)
        total_pass += passed
        total_fail += len(failed)
        summary.append(("main", passed, len(failed)))
        main_failed = failed
    else:
        main_failed = []

    if want in ("all", "utility"):
        ok, tp, tf, note = run_utility_suite(args.verbose)
        total_pass += tp
        total_fail += tf
        summary.append(("utility", tp, tf))

    if want in ("all", "mcp"):
        ok, tp, tf, note = run_mcp_suite(args.verbose)
        total_pass += tp
        total_fail += tf
        summary.append(("mcp", tp, tf))

    print("\n" + "=" * 60)
    for name, p, f in summary:
        print(f"  {name:<8} 通过 {p} / 失败 {f}")
    print(f"  合计     {total_pass} 通过 / {total_fail} 失败")
    if main_failed:
        print("\n主站失败详情：")
        for name, e, tb in main_failed:
            print(f"\n--- {name} ---\n{tb}")
        return 1
    if total_fail:
        return 1
    print("全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
