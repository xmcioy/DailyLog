#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.7.1 全站统一 MCP / CLI 凭据端到端验证（真实执行，非模拟）

拓扑（全部本机临时端口，不碰线上 8787/8099/8088/8089）：
    18088  单入口反代（模拟 docs/nginx.single-entry.conf.example 路由）
      ├─ /utility/... → 127.0.0.1:18099  (utility/auth_server.py，剥前缀)
      └─ 其余          → 127.0.0.1:18787  (scripts/server.py，主站 API)

数据：$E2E_WORK/e2e/{shop,util}/data/*.db 为生产库的只读副本（SQLite），
      生产 MySQL 只被 SELECT 过，未写入。E2E_WORK 默认系统临时目录下 e2e-0.7.1/。

覆盖（对应任务第 7 项）：
    A  未登录访问 /utility/api/apikeys 必须 401
    B  主站签发的新 key：主站 /api/mcp 与 /utility/api/mcp 都能鉴权
    C  导入脚本 --dry-run / 真跑 / 幂等（测试库）；旧 utility 本地 key 导入后仍可用
    D  两个 Tab 都能看到同一份 key 列表（代理端点读的是主站数据）
    E  任一 Tab 吊销后两边同时 401；其中「购物 Tab 删」走主站回调清缓存
    F  通过水电费 Tab 的代理新建 key，主站立即可见（表单→JSON 转换）
"""
import hashlib
import http.client
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]        # <repo>/docs/e2e/e2e_apikeys.py
TEMP = Path(os.environ.get("E2E_WORK") or Path(tempfile.gettempdir()) / "e2e-0.7.1")
TEMP.mkdir(parents=True, exist_ok=True)
E2E = TEMP / "e2e"
SHOP_DB = E2E / "shop" / "data" / "shopping.db"
UTIL_DB = E2E / "util" / "data" / "utility.db"
UTIL_APP = E2E / "util"
OUTDIR = TEMP / "e2e-artifacts"
OUTDIR.mkdir(parents=True, exist_ok=True)

HOST, PORT = "127.0.0.1", 18088
TEST_PASSWORD = os.environ.get("E2E_TEST_PASSWORD") or ("E2e-" + secrets.token_urlsafe(9))
RESULTS = []


def rec(step, name, expect, actual, ok, note=""):
    RESULTS.append({"step": step, "name": name, "expect": expect,
                    "actual": actual, "pass": bool(ok), "note": note})
    flag = "PASS" if ok else "FAIL"
    print(f"[{flag}] {step} {name}\n       期望: {expect}\n       实际: {actual}"
          + (f"\n       备注: {note}" if note else ""), flush=True)
    return ok


def req(method, path, body=None, cookie=None, ctype="application/json", extra=None):
    conn = http.client.HTTPConnection(HOST, PORT, timeout=15)
    headers = {}
    data = None
    if body is not None:
        data = body if isinstance(body, (bytes, str)) else json.dumps(body)
        if isinstance(data, str):
            data = data.encode()
        headers["Content-Type"] = ctype
        headers["Content-Length"] = str(len(data))
    if cookie:
        headers["Cookie"] = cookie
    if extra:
        headers.update(extra)
    conn.request(method, path, body=data, headers=headers)
    r = conn.getresponse()
    raw = r.read()
    hdrs = r.getheaders()
    conn.close()
    try:
        js = json.loads(raw.decode("utf-8"))
    except Exception:
        js = None
    return r.status, hdrs, raw, js


def cookie_from(hdrs, name):
    for k, v in hdrs:
        if k.lower() == "set-cookie" and v.split(";")[0].startswith(name + "="):
            return v.split(";")[0]
    return None


def sql(db, q, args=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(q, args).fetchall()
    finally:
        c.close()


def sql_exec(db, q, args=()):
    c = sqlite3.connect(db)
    try:
        c.execute(q, args)
        c.commit()
    finally:
        c.close()


def reset_test_password():
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", TEST_PASSWORD.encode(), bytes.fromhex(salt), 120_000)
    val = f"pbkdf2_sha256${salt}${h.hex()}"
    sql_exec(SHOP_DB, "UPDATE user_users SET password_hash=? WHERE username='xmcioy'", (val,))
    return len(val.split("$"))


def mcp_call(apikey, path="/api/mcp"):
    """用 API Key 走一次 MCP initialize，返回 (status, json)。"""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    extra = {"Authorization": f"Bearer {apikey}"} if apikey else {}
    s, _hdrs, _raw, js = req("POST", path, body=payload, extra=extra)
    return s, js


def run_script(name, args, env_extra=None):
    env = os.environ.copy()
    env.update({"UL_APP_DIR": str(UTIL_APP), "UL_DB": str(UTIL_DB),
                "UL_BACKEND": "sqlite", "UL_SHOPLOG_AUTH_BASE": "http://127.0.0.1:18787",
                "UL_INTERNAL_AUTH_TOKEN": "e2e-test-internal-token"})
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, str(REPO / "utility" / "scripts" / name)] + args,
                       cwd=str(REPO / "utility"), env=env,
                       capture_output=True, text=True, timeout=180)
    return p.returncode, p.stdout, p.stderr


def save(name, text):
    (OUTDIR / name).write_text(text, encoding="utf-8")


def reset_import_state():
    """把"待导入"状态复位，让脚本可以反复执行。

    只动测试副本：清本地台账与本地旧 Key，并删掉主站副本里上一轮由导入脚本
    产生的两条记录（按备注名精确匹配，不碰生产语义上的真实 Key）。
    不这么做的话，第二次跑时 C1/C2 会命中「无需导入」，验证力度归零。
    """
    for q in ("DELETE FROM user_imported_apikeys",
              "DELETE FROM user_mcp_apikeys"):
        try:
            sql_exec(UTIL_DB, q)
        except Exception:
            pass
    try:
        sql_exec(SHOP_DB,
                 "DELETE FROM user_mcp_apikeys WHERE name IN "
                 "('legacy-marvis','legacy-api-token')")
    except Exception:
        pass


def seed_legacy_key():
    """在测试副本里造一把「0.6.x 时代水电费自己签发的」本地 Key。

    测试库的 mcp_apikeys 表由 auth_server 启动时 ensure 出来（SQLite 源库没有
    这张表），所以必须在服务起来之后再插。user_id 用 4 是因为 0.7.0 迁移后
    xmcioy 的统一 id 就是 4 —— 正好验证导入脚本按 unified_users 解析用户名
    （若它错误地 JOIN 历史 users 表，这条会被认成 deplogin 而导入失败）。
    """
    key = "8f1c0d3e-2b4a-4c9d-9e11-" + secrets.token_hex(6)
    try:
        row = sql(UTIL_DB, "SELECT id FROM user_mcp_apikeys WHERE is_active=1")
    except Exception:
        return None            # 表还没建（服务未起）
    if row:
        return sql(UTIL_DB, "SELECT api_key FROM user_mcp_apikeys WHERE is_active=1")[0][0]
    sql_exec(UTIL_DB,
             "INSERT INTO user_mcp_apikeys(user_id, name, api_key, is_active, created_at) "
             "VALUES (4, 'legacy-marvis', ?, 1, '2026-11-01 10:00:00')", (key,))
    return key


def local_util_keys():
    """测试副本里 utilitylog 本地待收编的明文 Key（测试库专用）。"""
    rows = sql(UTIL_DB, "SELECT api_key FROM user_mcp_apikeys WHERE is_active=1")
    keys = [r[0] for r in rows]
    rows = sql(UTIL_DB, "SELECT token FROM api_tokens WHERE scope='api'")
    keys += [r[0] for r in rows]
    return [k for k in keys if k]


def main():
    print("=" * 72)
    print(f"0.7.1 统一 MCP 凭据端到端验证  起始 {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 72, flush=True)

    reset_import_state()
    legacy_key = seed_legacy_key()
    rec("P1", "测试副本造一把 0.6.x 本地旧 Key", "mcp_apikeys 出现 xmcioy(unified id=4) 的活跃 Key",
        f"key={'已就绪' if legacy_key else '未就绪（表不存在？）'}",
        bool(legacy_key), "模拟升级前水电费自己签发、现役 MCP 正在用的那一把")

    segs = reset_test_password()
    rec("P0", "测试副本口令就绪", "3 段 PBKDF2（主站格式）",
        f"哈希段数={segs}", segs == 3, "只改 SQLite 副本")

    # ---------- A. 未登录 ----------
    s, _, _, js = req("GET", "/utility/api/apikeys")
    rec("A1", "未登录 GET /utility/api/apikeys", "401",
        f"{s} {(js or {}).get('error', '')[:40]}", s == 401,
        "未登录不能看到任何 Key")
    s, _, _, js = req("POST", "/utility/api/apikeys", body={"name": "x"})
    rec("A2", "未登录 POST /utility/api/apikeys", "401", str(s), s == 401)

    # ---------- 登录 ----------
    s, hdrs, _, js = req("POST", "/api/login",
                         {"username": "xmcioy", "password": TEST_PASSWORD})
    COOKIE = cookie_from(hdrs, "shopping_token")
    rec("A3", "统一账号登录主站", "200 + shopping_token",
        f"{s} cookie={'有' if COOKIE else '无'}", s == 200 and bool(COOKIE))
    if not (s == 200 and COOKIE):
        print("登录失败，终止", flush=True)
        return dump(1)

    # ---------- B. 主站新建 key：两边都能用 ----------
    s, _, _, js = req("POST", "/api/apikeys", body={"name": "e2e-071-主站新建"},
                      cookie=COOKIE)
    K1 = (js or {}).get("api_key")
    rec("B1", "主站 POST /api/apikeys 新建 key", "200 且返回明文 api_key",
        f"{s} key={'有' if K1 else '无'}", s == 200 and bool(K1))

    s, js = mcp_call(K1, "/api/mcp")
    rec("B2", "主站新建的 key 走主站 /api/mcp", "200",
        f"{s} {str(js)[:60]}", s == 200)

    s, js = mcp_call(K1, "/utility/api/mcp")
    rec("B3", "同一把 key 走水电费 /utility/api/mcp", "200（凭据已全站统一）",
        f"{s} {str(js)[:60]}", s == 200)

    # ---------- C. 旧本地 key 收编 ----------
    old_keys = local_util_keys()
    rc, outp, errp = run_script("import_local_apikeys.py", ["--dry-run"])
    save("import-apikeys-dry-run.txt", outp + errp)
    rec("C1", "导入脚本 --dry-run", "rc=0 且列出待导入、未写库",
        f"rc={rc} 待导入行={outp.count('待导入')}", rc == 0 and "计划导入" in outp)

    before = len(sql(UTIL_DB, "SELECT id FROM user_imported_apikeys")) if _has_ledger() else 0
    rc, outp, errp = run_script("import_local_apikeys.py", [])
    save("import-apikeys-apply.txt", outp + errp)
    rec("C2", "导入脚本真跑", "rc=0 且备份生成、逐条导入成功",
        f"rc={rc} {[l for l in outp.splitlines() if '结论' in l][:1]}",
        rc == 0 and "导入完成" in outp)
    rec("C3", "导入脚本自动备份", "backups/ 下出现 import_local_apikeys_*.json",
        f"{len(list((UTIL_APP / 'backups').glob('import_local_apikeys_*.json')))} 个",
        len(list((UTIL_APP / "backups").glob("import_local_apikeys_*.json"))) >= 1,
        "只含 sha256 摘要与前缀，无明文")
    bk = sorted((UTIL_APP / "backups").glob("import_local_apikeys_*.json"))
    plain_in_backup = any(k in bk[-1].read_text(encoding="utf-8") for k in old_keys) if bk else True
    rec("C4", "备份不含明文 Key", "备份文件中查不到任何旧 Key 明文",
        f"命中明文={plain_in_backup}", not plain_in_backup)

    rc, outp, errp = run_script("import_local_apikeys.py", [])
    save("import-apikeys-rerun.txt", outp + errp)
    rec("C5", "导入脚本重复执行（幂等）", "rc=0 且无需导入",
        f"rc={rc} {[l for l in outp.splitlines() if '结论' in l][:1]}",
        rc == 0 and ("无需导入" in outp))

    if old_keys:
        s, js = mcp_call(old_keys[0], "/utility/api/mcp")
        rec("C6", "旧 utility 本地 key（导入后）走水电费 MCP", "200（客户端不断线）",
            f"{s} {str(js)[:60]}", s == 200)
        s, js = mcp_call(old_keys[0], "/api/mcp")
        rec("C7", "同一把旧 key 走主站 /api/mcp", "200（已进入主站凭据表）",
            f"{s}", s == 200)

    # ---------- D. 两个 Tab 看到同一份列表 ----------
    s, _, _, js = req("GET", "/api/apikeys", cookie=COOKIE)
    shop_keys = {k["id"]: k for k in ((js or {}).get("keys") or [])}
    s2, _, _, js2 = req("GET", "/utility/api/apikeys", cookie=COOKIE)
    util_keys = {k["id"]: k for k in ((js2 or {}).get("keys") or [])}
    rec("D1", "两个 Tab 读到同一份 Key 列表", "id 集合完全一致",
        f"主站 {len(shop_keys)} 把 / 水电费 {len(util_keys)} 把",
        s == 200 and s2 == 200 and set(shop_keys) == set(util_keys),
        "水电费端点代理到主站，不再读本地表")

    # ---------- F. 经水电费 Tab 代理新建 ----------
    s, _, _, js = req("POST", "/utility/api/apikeys",
                      body="name=" + "e2e-071-水电费新建",
                      ctype="application/x-www-form-urlencoded", cookie=COOKIE)
    K2 = (js or {}).get("api_key")
    rec("F1", "水电费 Tab 用表单新建 key（代理转 JSON）", "200 且返回明文",
        f"{s} key={'有' if K2 else '无'}", s == 200 and bool(K2))
    s, _, _, js = req("GET", "/api/apikeys", cookie=COOKIE)
    names = [k.get("name") for k in ((js or {}).get("keys") or [])]
    rec("F2", "代理新建的 key 主站立即可见", "主站列表包含该备注名",
        f"{'命中' if 'e2e-071-水电费新建' in names else '未命中'}",
        "e2e-071-水电费新建" in names)

    # ---------- E. 吊销：两边同时失效 ----------
    # E1/E2：从购物 Tab 吊销 K1（主站直删 + 回调清水电费缓存）
    kid = next((k["id"] for k in shop_keys.values()
                if k.get("name") == "e2e-071-主站新建"), None)
    s, _, _, js = req("POST", "/api/apikeys/delete", body={"id": str(kid)}, cookie=COOKIE)
    rec("E1", "购物 Tab 吊销 K1", "200", f"{s} {str(js)[:40]}", s == 200)
    s, _ = mcp_call(K1, "/api/mcp")
    rec("E2", "吊销后 K1 走主站 /api/mcp", "401", str(s), s == 401)
    s, _ = mcp_call(K1, "/utility/api/mcp")
    rec("E3", "吊销后 K1 立刻走水电费 MCP", "401（主站回调已清水电费缓存，不等 60s）",
        str(s), s == 401,
        "若这里 200，说明 purge 回调失效，吊销会出现最长 60s 的窗口")

    # E4/E5：从水电费 Tab 吊销 K2（代理删除 + 本进程清缓存）
    s, _, _, js = req("GET", "/api/apikeys", cookie=COOKIE)
    kid2 = next((k["id"] for k in ((js or {}).get("keys") or [])
                 if k.get("name") == "e2e-071-水电费新建"), None)
    s, _, _, js = req("POST", "/utility/api/apikeys/delete",
                      body=f"id={kid2}", ctype="application/x-www-form-urlencoded",
                      cookie=COOKIE)
    rec("E4", "水电费 Tab 吊销 K2（表单）", "200 且响应来自主站",
        f"{s} {str(js)[:40]}", s == 200)
    s, _ = mcp_call(K2, "/api/mcp")
    rec("E5", "吊销后 K2 走主站 /api/mcp", "401", str(s), s == 401)
    s, _ = mcp_call(K2, "/utility/api/mcp")
    rec("E6", "吊销后 K2 走水电费 MCP", "401", str(s), s == 401)

    # ---------- G. 主站 MCP 端点仍然拒绝无凭据 ----------
    s, js = mcp_call("", "/utility/api/mcp")
    rec("G1", "空 Bearer 走水电费 MCP", "401", str(s), s == 401)

    return dump()


def _has_ledger():
    try:
        sql(UTIL_DB, "SELECT id FROM user_imported_apikeys LIMIT 1")
        return True
    except Exception:
        return False


def dump(fail_fast=0):
    ok = sum(1 for r in RESULTS if r["pass"])
    total = len(RESULTS)
    payload = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "host": f"{HOST}:{PORT}", "total": total, "passed": ok,
               "results": RESULTS}
    p = OUTDIR / "e2e-apikeys-report.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=" * 72)
    print(f"合计 {total} 项，通过 {ok} 项，失败 {total - ok} 项")
    print("=" * 72)
    print(f"报告已写入 {p}", flush=True)
    return 0 if ok == total and not fail_fast else 1


if __name__ == "__main__":
    sys.exit(main())
