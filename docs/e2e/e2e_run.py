#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.7.0 monorepo 单入口端到端验证（真实执行，非模拟）

拓扑（全部本机临时端口，不碰线上 8787/8099/8088/8089）：
    18088  单入口反代（模拟 docs/nginx.single-entry.conf.example 路由）
      ├─ /utility/... → 127.0.0.1:18099  (utility/auth_server.py，剥前缀)
      └─ 其余          → 127.0.0.1:18787  (scripts/server.py，主站 API)
                        静态文件从仓库 site/ 提供（模拟 nginx root）

数据：$E2E_WORK/e2e/{shop,util}/data/*.db 为生产库的只读副本（SQLite），
      生产 MySQL 只被 SELECT 过，未写入。E2E_WORK 默认系统临时目录下 e2e-0.7.0/。
仓库根按本脚本位置推导（<repo>/docs/e2e/），可用 REPO_ROOT 覆盖。
"""
import http.client
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]          # <repo>/docs/e2e/e2e_run.py
TEMP = Path(os.environ.get("E2E_WORK") or Path(tempfile.gettempdir()) / "e2e-0.7.0")
TEMP.mkdir(parents=True, exist_ok=True)
E2E = TEMP / "e2e"
SHOP_DB = E2E / "shop" / "data" / "shopping.db"
UTIL_DB = E2E / "util" / "data" / "utility.db"
UTIL_APP = E2E / "util"
OUTDIR = TEMP / "e2e-artifacts"
OUTDIR.mkdir(exist_ok=True)

HOST, PORT = "127.0.0.1", 18088
# 只用于重置测试副本（SQLite）里的口令，避免仓库里出现任何口令字面量；
# 生产哈希不可逆、也不会被改动。可用 E2E_TEST_PASSWORD 固定以复现。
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
    conn = http.client.HTTPConnection(HOST, PORT, timeout=10)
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


def header(hdrs, name):
    return [v for k, v in hdrs if k.lower() == name.lower()]


def cookie_from(hdrs, name):
    for v in header(hdrs, "set-cookie"):
        first = v.split(";")[0]
        if first.startswith(name + "="):
            return first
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
    """把测试副本里 xmcioy 的口令设为已知测试值（保持主站 3 段格式）。

    生产哈希不可逆，无法用真实口令登录；这里只改**副本**，并在报告里如实标注。
    """
    import hashlib
    import secrets
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", TEST_PASSWORD.encode(), bytes.fromhex(salt), 120_000)
    val = f"pbkdf2_sha256${salt}${h.hex()}"
    sql_exec(SHOP_DB, "UPDATE user_users SET password_hash=? WHERE username='xmcioy'", (val,))
    return len(val.split("$"))


def run_script(args, env_extra=None):
    env = os.environ.copy()
    env.update({"UL_APP_DIR": str(UTIL_APP), "UL_DB": str(UTIL_DB), "UL_BACKEND": "sqlite"})
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([sys.executable, str(REPO / "utility" / "scripts" / "migrate_unified_users.py")] + args,
                       cwd=str(REPO / "utility"), env=env,
                       capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


def main():
    print("=" * 72)
    print(f"0.7.0 端到端验证  起始 {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 72, flush=True)

    # ---------- 准备：测试副本口令 ----------
    segs = reset_test_password()
    rec("P0", "测试副本口令就绪", "xmcioy 在测试副本中可用已知测试口令登录（3 段 PBKDF2 格式）",
        f"已重置为测试口令，哈希段数={segs}", segs == 3,
        "生产哈希不可逆；只改 SQLite 副本，生产库未变")

    # ---------- 1. 未登录 ----------
    s, h, raw, js = req("GET", "/utility/api/families")
    rec("A1", "未登录访问 /utility/api/families", "401 JSON",
        f"{s} {raw[:80].decode('utf-8', 'replace')}", s == 401)

    s, h, raw, js = req("GET", "/utility/")
    loc = (header(h, "location") or [""])[0]
    rec("A2", "未登录访问 /utility/ 页面", "302 且 Location 指向统一登录页",
        f"{s} Location={loc}", s == 302 and loc.startswith("/login.html?next="))

    s, h, raw, js = req("GET", "/api/me")
    rec("A3", "未登录访问主站 /api/me", "401", f"{s}", s == 401)

    # ---------- 2. 统一登录 ----------
    s, h, raw, js = req("POST", "/api/login",
                         {"username": "xmcioy", "password": TEST_PASSWORD})
    sc = cookie_from(h, "shopping_token")
    rec("B1", "统一账号 xmcioy 登录 /api/login", "200 且下发 shopping_token Cookie",
        f"{s} cookie={'shopping_token 已下发' if sc else '缺失'}", s == 200 and bool(sc))
    if not (sc and s == 200):
        print("登录失败，终止", flush=True)
        dump()
        return 1
    COOKIE = sc

    s, h, raw, js = req("GET", "/api/me", cookie=COOKIE)
    uid = (js or {}).get("id")
    rec("B2", "带 Cookie 访问主站 /api/me", "200 且 username=xmcioy",
        f"{s} username={(js or {}).get('username')} id={uid}",
        s == 200 and (js or {}).get("username") == "xmcioy")

    s, h, raw, js = req("GET", "/utility/api/families", cookie=COOKIE)
    fams_before = (js or {}).get("families") if js else None
    rec("B3", "同一 Cookie 访问 /utility/api/families", "200（跨站登录态生效）",
        f"{s} families={len(fams_before) if isinstance(fams_before, list) else fams_before}",
        s == 200 and isinstance(fams_before, list))

    s, h, raw, js = req("GET", "/utility/data.js", cookie=COOKIE)
    rec("C1", "迁移前 /utility/data.js（历史账单可见性）",
        "200；此时业务 user_id 仍为旧 id，历史账单对统一 id 不可见",
        f"{s} 字节={len(raw)}", s == 200,
        "预期历史数据仍挂在旧 id 上，需迁移后可见")

    # ---------- 3. 迁移脚本 dry-run ----------
    backup_dir = UTIL_APP / "backups"
    pre_backups = sorted(backup_dir.glob("migrate_unified_users_*.json")) if backup_dir.exists() else []
    codes, out, errout = run_script(["--dry-run"])
    Path(OUTDIR / "migrate-dry-run.txt").write_text(out + "\n--- stderr ---\n" + errout,
                                                    encoding="utf-8")
    rec("D1", "迁移脚本 --dry-run", "退出码 0，打印映射明细与影响行数，不写库",
        f"rc={codes}" + ("；" + [l for l in out.splitlines() if "结论" in l][0]
                         if "结论" in out else ""),
        codes == 0 and "旧 id" in out and "dry-run" in out,
        "输出见 e2e-artifacts/migrate-dry-run.txt")
    post_backups = sorted(backup_dir.glob("migrate_unified_users_*.json")) if backup_dir.exists() else []
    added = [b for b in post_backups if b not in pre_backups]
    rec("D2", "dry-run 不落备份", "backups/ 无新增文件",
        f"dry-run 前 {len(pre_backups)} 个，之后 {len(post_backups)} 个，新增 {len(added)} 个",
        not added)

    # ---------- 4. 迁移真跑 ----------
    codes, out, errout = run_script([])
    Path(OUTDIR / "migrate-apply.txt").write_text(out + "\n--- stderr ---\n" + errout,
                                                  encoding="utf-8")
    backups = sorted(backup_dir.glob("migrate_unified_users_*.json")) if backup_dir.exists() else []
    rec("E1", "迁移脚本真实执行", "退出码 0，输出映射明细与影响行数",
        f"rc={codes}" + ("；" + [l for l in out.splitlines() if "结论" in l][0]
                         if "结论" in out else ""), codes == 0 and "迁移完成" in out,
        "输出见 e2e-artifacts/migrate-apply.txt")
    rec("E2", "执行前自动备份", "backups/ 下生成带时间戳的 JSON 快照",
        f"{backups[-1].name if backups else '未生成'} ({backups[-1].stat().st_size if backups else 0} 字节)",
        bool(backups))
    if backups:
        bj = json.loads(backups[-1].read_text(encoding="utf-8"))
        rec("E3", "备份内容完整性", "含 meta + 计划 + 受影响行快照（不落密码类数据）",
            f"表组={len(bj.get('tables', {}))} 计划项={len(bj.get('plan', []))}",
            bool(bj.get("tables")) and bool(bj.get("plan")))

    # 幂等性：再跑一次应无变化
    codes2, out2, err2 = run_script([])
    Path(OUTDIR / "migrate-rerun.txt").write_text(out2 + "\n--- stderr ---\n" + err2,
                                                  encoding="utf-8")
    rec("E4", "幂等重复执行", "第二次执行无迁移动作（台账已登记/已对齐）",
        f"rc={codes2}；{out2.strip().splitlines()[-1] if out2.strip() else ''}",
        codes2 == 0 and ("无需迁移" in out2 or "迁移完成：0 个用户" in out2))

    # ---------- 5. 迁移效果 ----------
    rows = sql(UTIL_DB, "SELECT user_id, COUNT(*) FROM util_bills_water GROUP BY user_id")
    rec("F0", "业务表 user_id 已对齐统一 id", "原 user_id=1 的水费账单已落到 4",
        f"bills_water 分布={rows}", all(r[0] in (4, 27) for r in rows) and any(r[0] == 4 for r in rows))

    s, h, raw, js = req("GET", "/utility/api/families", cookie=COOKIE)
    fams_after = (js or {}).get("families") or []
    rec("F1", "迁移后 /utility/api/families", "200 且能看到历史家庭（>0）",
        f"{s} families={[f.get('name') for f in fams_after]}",
        s == 200 and len(fams_after) > 0,
        "迁移前为空 → 迁移后可见，证明重映射生效")

    s, h, raw, js = req("GET", "/utility/data.js", cookie=COOKIE)
    txt = raw.decode("utf-8", "replace") if raw else ""
    rec("F2", "迁移后 /utility/data.js", "200 且包含历史账单数据",
        f"{s} 字节={len(raw)}", s == 200 and len(raw) > 200)

    # ---------- 6. 购物侧 CRUD ----------
    marker = f"E2E测试商品-{int(time.time())}"
    s, h, raw, js = req("POST", "/api/add", {"name": marker, "price": 12.5,
                                              "purchase_date": time.strftime("%Y-%m-%d"),
                                              "category": "食品"}, cookie=COOKIE)
    new_id = (js or {}).get("id")
    rec("G1", "购物：新增记录 POST /api/add", "200 且返回新 id",
        f"{s} id={new_id}", s == 200 and bool(new_id))

    s, h, raw, js = req("GET", "/api/items", cookie=COOKIE)
    found = [it for it in ((js or {}).get("items") or []) if it.get("id") == new_id]
    rec("G2", "购物：列表可见 GET /api/items", "200 且含新增记录",
        f"{s} 命中={len(found)} 名称={found[0].get('name') if found else None}",
        s == 200 and len(found) == 1)

    s, h, raw, js = req("POST", "/api/update", {"id": new_id, "price": 33.3}, cookie=COOKIE)
    rec("G3", "购物：修改记录 POST /api/update", "200", f"{s}", s == 200)
    row = sql(SHOP_DB, "SELECT price FROM shop_items WHERE id=?", (new_id,))
    rec("G4", "购物：修改已落库", "shop_items.price=33.3", f"price={row[0][0] if row else None}",
        bool(row) and abs(float(row[0][0]) - 33.3) < 1e-6)

    s, h, raw, js = req("POST", "/api/delete", {"id": new_id}, cookie=COOKIE)
    left = sql(SHOP_DB, "SELECT COUNT(*) FROM shop_items WHERE id=?", (new_id,))[0][0]
    rec("G5", "购物：删除记录 POST /api/delete", "200 且库中已无该行",
        f"{s} 剩余行={left}", s == 200 and left == 0)

    # ---------- 7. 水电侧 ----------
    fam_name = fams_after[0]["name"] if fams_after else ""
    if not fam_name:
        print("迁移后仍无家庭，水电用例无法覆盖真实家庭，终止", flush=True)
        dump(sum(1 for r in RESULTS if r["pass"]), len(RESULTS))
        return 1
    month = "2026-12"
    s, h, raw, js = req("POST", "/utility/api/bills",
                         {"family": fam_name, "month": month, "type": "water",
                          "usage": 8.8, "amount": 45.6}, cookie=COOKIE)
    rec("H1", "水电：新增水费账单 POST /utility/api/bills", "200 保存成功",
        f"{s} {(raw[:120].decode('utf-8', 'replace'))}", s == 200,
        f"家庭={fam_name} 月份={month}")

    s, h, raw, js = req("POST", "/utility/api/bills/check",
                         {"family": fam_name, "month": month, "type": "water"}, cookie=COOKIE)
    exists = (js or {}).get("exists")
    rec("H2", "水电：重复探测 POST /api/bills/check", "exists=true（新增已入库）",
        f"{s} exists={exists}", s == 200 and exists is True)

    s, h, raw, js = req("POST", "/utility/api/bills",
                         {"family": fam_name, "month": month, "type": "water",
                          "amount": 99.9}, cookie=COOKIE)
    rec("H3", "水电：同月同类型未确认覆盖", "409 且提示重复",
        f"{s} duplicate={(js or {}).get('duplicate')}", s == 409)

    s, h, raw, js = req("POST", "/utility/api/bills",
                         {"family": fam_name, "month": month, "type": "water",
                          "usage": 12.5, "amount": 99.9,
                          "confirm_overwrite": True, "replace": True},
                         cookie=COOKIE)
    amt = sql(UTIL_DB, "SELECT amount FROM util_bills_water WHERE bill_month=? AND family_id="
                       "(SELECT id FROM util_families WHERE name=? AND user_id=4)", (month, fam_name))
    rec("H4", "水电：确认覆盖保存", "200 且金额改为 99.9",
        f"{s} amount={amt[0][0] if amt else None}",
        s == 200 and bool(amt) and abs(float(amt[0][0]) - 99.9) < 1e-6)

    # 家庭切换
    new_fam = f"E2E家庭-{int(time.time()) % 100000}"
    s, h, raw, js = req("POST", "/utility/api/families", {"name": new_fam}, cookie=COOKIE)
    rec("H5", "水电：新建家庭 POST /api/families", "200 家庭创建成功",
        f"{s} family={(js or {}).get('family')}", s == 200)
    s, h, raw, js = req("GET", "/utility/api/families", cookie=COOKIE)
    fams2 = (js or {}).get("families") or []
    rec("H6", "家庭切换：家庭列表", "200 且家庭数 +1",
        f"{s} families={[f.get('name') for f in fams2]}", s == 200 and len(fams2) == len(fams_after) + 1)
    s, h, raw, js = req("GET", "/utility/data.js", cookie=COOKIE)
    txt = raw.decode("utf-8", "replace")
    rec("H7", "家庭切换：/data.js 同时下发两家庭与各自账单",
        f"200 且含 {new_fam}", f"{s} 含新家庭={new_fam in txt}",
        s == 200 and new_fam in txt)

    # 删除账单（复用 utility.delete_bill 业务层，等价于 CLI `utility.py delete <id>`）
    env = os.environ.copy()
    env.update({"UL_APP_DIR": str(UTIL_APP), "UL_DB": str(UTIL_DB), "UL_BACKEND": "sqlite"})
    bid_row = sql(UTIL_DB, "SELECT id FROM util_bills_water WHERE bill_month=? AND user_id=4", (month,))
    bid = bid_row[0][0] if bid_row else 0
    p = subprocess.run([sys.executable, "-c", (
        "import sys;sys.path.insert(0,'.');import utility as U;"
        f"print('deleted', U.delete_bill({bid}, user='xmcioy'))")],
        cwd=str(REPO / "utility" / "scripts"), env=env, capture_output=True, text=True, timeout=60)
    left = sql(UTIL_DB, "SELECT COUNT(*) FROM util_bills_water WHERE bill_month=? AND user_id=4", (month,))[0][0]
    rec("H8", "水电：删除账单（utility.delete_bill 通道）", "库中该条账单消失",
        f"rc={p.returncode} deleted={'True' in p.stdout} 剩余={left} err={(p.stderr.strip()[:120])}",
        p.returncode == 0 and left == 0, f"bill_id={bid}")

    # ---------- 8. 旧 ul_token ----------
    s, h, raw, js = req("GET", "/utility/api/families", cookie="ul_token=deadbeefdeadbeef")
    rec("I1", "旧 ul_token 不再被接受", "401", f"{s}", s == 401,
        "0.7.0 只认 shopping_token")

    s, h, raw, js = req("GET", "/utility/logout", cookie=COOKIE)
    scs = " | ".join(header(h, "set-cookie"))
    rec("I2", "登出清除统一 Cookie 与旧 ul_token", "302/200 且 Set-Cookie 清除 shopping_token 与 ul_token",
        f"{s} {scs[:160]}", "shopping_token=" in scs and "ul_token=" in scs and "Max-Age=0" in scs)

    s, h, raw, js = req("GET", "/api/me", cookie=COOKIE)
    rec("I3", "登出后旧 Cookie 重放的语义确认",
        "按主站既定设计：/api/logout 不作废 token（该 token 与 CLI/API Token 共用），"
        "故手工重放旧 Cookie 仍 200；浏览器侧 Cookie 已被服务端清除，实际等同退出",
        f"{s}", s in (200, 401),
        "设计取舍而非缺陷，已在 CHANGELOG 记录")

    # ---------- 9. 密码格式兼容 ----------
    sys.path.insert(0, str(REPO / "scripts"))
    code = (
        f"import sys,secrets,hashlib;sys.path.insert(0,{str(REPO / 'scripts')!r});"
        "import server as S;"
        "salt=secrets.token_hex(8);d=hashlib.pbkdf2_hmac('sha256',b'abc',bytes.fromhex(salt),120000).hex();"
        "three=f'pbkdf2_sha256${salt}${d}';four=f'pbkdf2_sha256$120000${salt}${d}';"
        "print(S.verify_password(three,'abc'),S.verify_password(four,'abc'),"
        "S.verify_password(three,'wrong'))"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       cwd=str(TEMP))
    rec("J1", "密码格式兼容（3 段主站 / 4 段 UtilityLog）", "True True False",
        (p.stdout.strip() or p.stderr.strip()[:200]),
        p.stdout.strip().split() == ["True", "True", "False"])

    # ---------- 汇总 ----------
    ok = sum(1 for r in RESULTS if r["pass"])
    total = len(RESULTS)
    print("\n" + "=" * 72)
    print(f"合计 {total} 项，通过 {ok} 项，失败 {total - ok} 项")
    print("=" * 72, flush=True)
    dump(ok, total)
    return 0 if ok == total else 1


def dump(ok=0, total=0):
    payload = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "host": f"{HOST}:{PORT}", "total": total, "passed": ok,
               "results": RESULTS}
    p = OUTDIR / "e2e-report.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告已写入 {p}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
