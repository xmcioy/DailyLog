#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把水电费库里的历史长期凭据收编进主站（0.7.1 全站一套 MCP / CLI 凭据）

问题
----
0.6.x 及以前，两个子系统各有一张 ``mcp_apikeys``（水电费还有 ``api_tokens``
里 ``scope='api'`` 的老 Key），设置页各管各的。0.7.1 起长期凭据只由主站
``shoppinglog.mcp_apikeys`` 签发与吊销，水电费侧 Bearer 一律交主站校验。
如果只切换校验源而不搬迁存量 Key，现役 MCP 客户端会**全部 401**。

做法
----
读本地 ``utilitylog.mcp_apikeys``（``is_active=1``）与 ``api_tokens``
（``scope='api'`` 且未过期），按 **username** 映射到主站用户，逐条调用主站
内部接口 ``POST /api/auth/import-apikey`` 写入主站。

为什么要回环而不是直连主站库
--------------------------
运行账号 ``ul_app`` 没有 ``shoppinglog`` 库权限（也不该为了导数据去开跨库
权限）。因此写入动作由主站代做，脚本只负责读源库、映射用户、发起请求。

幂等
----
主站侧按 ``api_key`` 去重：已存在的 key 直接返回 ``existed=true``，不重复插入、
不改动原记录。脚本自身还会写台账 ``imported_apikeys``（本地库，记录 key 的
sha256 摘要与主站 id），重复执行时先查台账与主站，两次都命中就跳过。
因此「跑一次」和「跑三次」结果一致。

备份
----
真实执行前把**将要导入**的记录（含 sha256 摘要、用户名、备注名、来源表，
以及主站返回的 id 便于回滚）写入运行目录
``backups/import_local_apikeys_<时间戳>.json``。``--dry-run`` 只预演、不备份、
不写库、不请求写入接口。

安全
----
- 备份与输出里**只出现 key 的前缀**（``xxxxxxxx…后四位``），不落明文；
  台账也只存 sha256 摘要。
- 不打印、不记录内部共享密钥。

用法
----
    # 1) 预演（推荐先跑这个）
    python3 scripts/import_local_apikeys.py --dry-run

    # 2) 真实执行
    python3 scripts/import_local_apikeys.py

    # 3) 只想迁其中一类来源
    python3 scripts/import_local_apikeys.py --source mcp_apikeys

配置来源（与 unified_auth.py 一致）：
    UL_SHOPLOG_AUTH_BASE       主站 API 根地址，默认 http://127.0.0.1:8787
    UL_INTERNAL_AUTH_TOKEN     回环共享密钥（或 auth_config.json 的
                               shoplog.internal_token / internal_token）
    UL_APP_DIR / UL_DB / UL_DB_CONFIG / UL_BACKEND   同 db_backend.py
"""

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import db_backend  # noqa: E402
import unified_auth  # noqa: E402
from unified_auth import internal_token, shopping_base  # noqa: E402

EXIT_OK = 0
EXIT_ERR = 1

# 台账表：记录哪些历史 Key 已经被收编（幂等依据之一）
LEDGER_DDL_MYSQL = (
    "CREATE TABLE IF NOT EXISTS user_imported_apikeys ("
    " id INT NOT NULL AUTO_INCREMENT,"
    " source VARCHAR(32) NOT NULL,"
    " source_id BIGINT,"
    " username VARCHAR(64) NOT NULL,"
    " key_sha256 CHAR(64) NOT NULL,"
    " target_id BIGINT,"
    " applied_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    " PRIMARY KEY (id),"
    " UNIQUE KEY uq_imported_apikeys_sha (key_sha256)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
)
LEDGER_DDL_SQLITE = (
    "CREATE TABLE IF NOT EXISTS user_imported_apikeys ("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " source TEXT NOT NULL,"
    " source_id INTEGER,"
    " username TEXT NOT NULL,"
    " key_sha256 TEXT NOT NULL UNIQUE,"
    " target_id INTEGER,"
    " applied_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))"
    ")"
)


def out(msg=""):
    print(msg, flush=True)


def err(msg):
    print(msg, file=sys.stderr, flush=True)


def mask(key):
    """只输出前缀，避免明文进日志/备份。"""
    k = key or ""
    return (k[:8] + "…" + k[-4:]) if len(k) > 14 else "…"


def sha(key):
    return hashlib.sha256((key or "").encode("utf-8")).hexdigest()


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 读源数据
def _rows(conn, sql, params=()):
    try:
        return conn.execute(sql, params).fetchall() or []
    except Exception as e:
        err(f"[warn] 查询失败（跳过这一类来源）：{type(e).__name__}: {e}")
        return []


def _val(row, key, index):
    """兼容 dict / sqlite3.Row / CompatRow。"""
    try:
        return row[key]
    except Exception:
        try:
            return row[index]
        except Exception:
            return None


def load_sources(conn, sources):
    """收集待导入记录：[(source, source_id, username, name, api_key)]"""
    items = []
    if "mcp_apikeys" in sources:
        # 本地 mcp_apikeys：一用户多把 UUID4，0.7.1 起本地不再鉴权
        # username 必须以**统一身份**为准：0.7.0 迁移后 user_id 指向主站 id，
        # 本地历史 users 表的同一个 id 往往对应另一个人（实测 4 = xmcioy 还是
        # deplogin 完全相反）。所以优先 JOIN user_unified_users 镜像表，旧库才回退 users。
        rows = _rows(
            conn,
            "SELECT k.id AS id, k.api_key AS api_key, k.name AS name, "
            "       COALESCE(uu.username, u.username, '') AS username "
            "FROM user_mcp_apikeys k "
            "LEFT JOIN user_unified_users uu ON uu.id = k.user_id "
            "LEFT JOIN user_users u ON u.id = k.user_id "
            "WHERE k.is_active = 1")
        for r in rows:
            items.append({
                "source": "mcp_apikeys",
                "source_id": _val(r, "id", 0),
                "username": str(_val(r, "username", 3) or ""),
                "name": str(_val(r, "name", 2) or ""),
                "api_key": str(_val(r, "api_key", 1) or ""),
            })
    if "api_tokens" in sources:
        # 老式长期 Key：scope='api'，过期的没意义，直接跳过
        rows = _rows(
            conn,
            "SELECT t.id AS id, t.token AS token, "
            "       COALESCE(uu.username, u.username, '') AS username, "
            "       t.expires_at AS expires_at "
            "FROM api_tokens t "
            "LEFT JOIN user_unified_users uu ON uu.id = t.user_id "
            "LEFT JOIN user_users u ON u.id = t.user_id "
            "WHERE t.scope = 'api' AND (t.expires_at IS NULL OR t.expires_at = '')")
        for r in rows:
            items.append({
                "source": "api_tokens",
                "source_id": _val(r, "id", 0),
                "username": str(_val(r, "username", 2) or ""),
                "name": "legacy-api-token",
                "api_key": str(_val(r, "token", 1) or ""),
            })
    # 去空、去重（同一把 key 在两处都存在时只导一次）
    seen, clean = set(), []
    for it in items:
        key = it["api_key"].strip()
        if not key or not it["username"]:
            continue
        if key in seen:
            continue
        seen.add(key)
        it["api_key"] = key
        clean.append(it)
    return clean


def ensure_ledger(conn):
    ddl = (LEDGER_DDL_MYSQL if db_backend.get_backend() == "mysql"
           else LEDGER_DDL_SQLITE)
    try:
        conn.execute(ddl)
        conn.commit()
    except Exception as e:
        err(f"[warn] 建台账表 imported_apikeys 失败（幂等将退化为主站去重）：{e}")


def load_ledger(conn):
    done = set()
    for r in _rows(conn, "SELECT key_sha256 FROM user_imported_apikeys"):
        done.add(str(_val(r, "key_sha256", 0) or ""))
    return done


# ---------------------------------------------------------------- 调主站
def call_import(username, api_key, name):
    """调主站内部接口写入一把 Key，返回 (ok, obj, status)。"""
    sec = internal_token()
    if not sec:
        return False, {"error": "未配置 internal_token，内部通道不可用"}, 0
    payload = json.dumps({"username": username, "api_key": api_key, "name": name},
                         ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        shopping_base() + "/api/auth/import-apikey", data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json",
                 "X-Internal-Token": sec})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return True, json.loads(raw), resp.status
            except json.JSONDecodeError:
                return False, {"error": raw[:200]}, resp.status
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            body = {}
        return False, body or {"error": f"HTTP {e.code}"}, e.code
    except Exception as e:
        return False, {"error": f"主站不可达：{e}"}, 0


# ---------------------------------------------------------------- 备份
def write_backup(items, planned):
    app_dir = db_backend.resolve_app_dir()
    bdir = Path(app_dir) / "backups"
    bdir.mkdir(parents=True, exist_ok=True)
    path = bdir / ("import_local_apikeys_" + time.strftime("%Y%m%d-%H%M%S") + ".json")
    snapshot = {
        "generated_at": now_str(),
        "backend": db_backend.get_backend(),
        "app_dir": str(app_dir),
        "note": "只含 key 的 sha256 摘要与前缀，明文不入备份；target_id 可用于人工回滚（主站删除该 id）",
        "items": [{
            "source": it["source"],
            "source_id": it["source_id"],
            "username": it["username"],
            "name": it["name"],
            "key_prefix": mask(it["api_key"]),
            "key_sha256": sha(it["api_key"]),
            "target_id": planned.get(sha(it["api_key"]), {}).get("target_id"),
            "action": planned.get(sha(it["api_key"]), {}).get("action", "pending"),
        } for it in items],
    }
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    try:
        os.chmod(path, 0o600)   # 里面虽无明文，但仍是凭据指纹，不该全局可读
    except Exception:
        pass
    return path


# ---------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="把水电费库的历史 MCP / API Key 收编进主站（0.7.1）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印计划，不写库、不备份、不请求写入接口")
    ap.add_argument("--no-backup", action="store_true", help="跳过自动备份（不建议）")
    ap.add_argument("--source", choices=("mcp_apikeys", "api_tokens", "all"),
                    default="all", help="只迁移指定来源，默认全部")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    sources = (("mcp_apikeys", "api_tokens") if args.source == "all"
               else (args.source,))

    conn = db_backend.get_conn()
    try:
        items = load_sources(conn, sources)
        ensure_ledger(conn)
        ledger = load_ledger(conn)
    finally:
        conn.close()

    out("=" * 68)
    out("UtilityLog 历史长期凭据收编（0.7.1）")
    out(f"执行时间：{now_str()}    后端：{db_backend.get_backend()}    "
        f"运行目录：{db_backend.resolve_app_dir()}")
    out(f"来源：{', '.join(sources)}    主站：{shopping_base()}")
    out("=" * 68)

    if not items:
        out("\n[结论] 无可导入记录：本地已无 is_active 的 mcp_apikeys 与 scope=api 的长期 Key")
        return EXIT_OK

    out(f"\n[待导入] 共 {len(items)} 把（只显示前缀）")
    for it in items:
        flag = "台账已登记" if sha(it["api_key"]) in ledger else "待导入"
        out(f"  {it['source']:<12} id={str(it['source_id']):<6} "
            f"{it['username']:<20} {mask(it['api_key'])}  {flag}")

    pending = [it for it in items if sha(it["api_key"]) not in ledger]
    if not pending:
        out("\n[结论] 无需导入：本地历史 Key 均已收编（台账已登记）")
        return EXIT_OK

    if args.dry_run:
        out(f"\n[结论] dry-run：计划导入 {len(pending)} 把，未写库、未备份")
        out(f"       真实执行将先备份到 {db_backend.resolve_app_dir()}/backups/"
            "import_local_apikeys_<时间戳>.json")
        return EXIT_OK

    # 备份（在写入之前）
    planned = {}
    if args.no_backup:
        out("\n[备份] 已按 --no-backup 跳过（不建议）")
    else:
        path = write_backup(pending, planned)
        out(f"\n[备份] {path}（{len(pending)} 条，只含摘要与前缀）")

    # 逐条导入
    out("")
    ok_n = skip_n = fail_n = 0
    conn = db_backend.get_conn()
    try:
        for it in pending:
            ok, obj, status = call_import(it["username"], it["api_key"], it["name"])
            digest = sha(it["api_key"])
            if ok and obj.get("ok"):
                existed = bool(obj.get("existed"))
                target_id = obj.get("id")
                planned[digest] = {"target_id": target_id,
                                   "action": "existed" if existed else "created"}
                if existed:
                    skip_n += 1
                    out(f"  [已存在] {it['username']:<20} {mask(it['api_key'])} "
                        f"（主站 id={target_id}）")
                else:
                    ok_n += 1
                    out(f"  [导入]   {it['username']:<20} {mask(it['api_key'])} "
                        f"→ 主站 id={target_id}")
                try:
                    conn.execute(
                        "INSERT INTO user_imported_apikeys"
                        "(source, source_id, username, key_sha256, target_id) "
                        "VALUES (?,?,?,?,?)",
                        (it["source"], it["source_id"], it["username"], digest, target_id))
                    conn.commit()
                except Exception as e:
                    err(f"  [warn] 写台账失败（主站已写入，幂等仍靠主站去重）：{e}")
            else:
                fail_n += 1
                out(f"  [失败]   {it['username']:<20} {mask(it['api_key'])} "
                    f"HTTP={status} {obj.get('error') or ''}")
    finally:
        conn.close()

    out("")
    out(f"[结论] 导入完成：新建 {ok_n} 把、主站已存在 {skip_n} 把、失败 {fail_n} 把")
    if fail_n:
        err("error: 存在导入失败的 Key，请根据上面 HTTP 状态排查"
            "（404=主站无此用户，403=internal_token 不一致，0=主站不可达）")
        return EXIT_ERR
    out("       本地 mcp_apikeys / api_tokens 自此只留档、不参与鉴权；"
        "吊销请到任一 Tab 的设置页（同一份数据）")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
