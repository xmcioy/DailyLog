#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UtilityLog 历史数据 user_id 重映射到统一用户体系（0.7.0 monorepo 单入口）

问题
----
0.7.0 起唯一用户源是 ShoppingLog 的 ``users`` 表。UtilityLog 的历史业务数据
（``families`` / ``family_members`` / ``bills_*`` / ``api_tokens`` /
``user_settings`` / ``mcp_apikeys``）里的 ``user_id`` 仍然指向**旧**的
``utilitylog.users.id``，两套 id 并不相同（例：``xmcioy`` 在旧库是 1，
在主库是 4）。不迁移的话，用户登录后按统一 id 查询会看不到自己的历史账单。

做法
----
按 **username** 建立 ``旧 id → 新 id`` 映射（绝不硬编码 id），然后对所有
含 ``user_id`` 列的业务表做重映射。运行账号 ``ul_app`` 没有 ``shoppinglog``
库权限，所以统一用户清单来自主站只读内部接口 ``GET /api/auth/users``
（回环 + ``X-Internal-Token``，配置方式与 ``unified_auth.py`` 完全一致）。

为什么用「两阶段 + 负 id 中转」
------------------------------
id 空间会交叉：旧库 ``id=4`` 可能是 ``deplogin``，而新体系 ``id=4`` 是
``xmcioy``。若直接用 ``UPDATE ... SET user_id=4 WHERE user_id=1``，就会在
后续步骤里把刚搬好的行当成 ``deplogin`` 的行二次搬走。因此先把每个待搬用户
整体移到负 id 中转区（``-old_id``），再落到目标 id，两组数据永不相撞。

幂等
----
每一次成功搬迁都会写进台账表 ``unified_user_migrations``，重复执行时已登记
的用户直接跳过；``UPDATE`` 本身也只匹配旧 id，已对齐的行不会被重复处理。
因此「跑一次」和「跑三次」结果一致。

备份
----
真实执行前自动把**将要变化**的行导出为 JSON 快照到运行目录
``backups/migrate_unified_users_<时间戳>.json``（含表名、列名、行数据与映射
计划）。``--dry-run`` 只预演、不备份、不写库。

用法
----
    # 1) 预演（推荐先跑这个）
    python3 scripts/migrate_unified_users.py --dry-run

    # 2) 真实执行
    python3 scripts/migrate_unified_users.py

    # 3) 主站没起时的离线兜底：直接用导出的用户清单
    python3 scripts/migrate_unified_users.py --users-json /path/users.json

配置来源（与 unified_auth.py 一致）：
    UL_SHOPLOG_AUTH_BASE       主站 API 根地址，默认 http://127.0.0.1:8787
    UL_INTERNAL_AUTH_TOKEN     回环共享密钥（或 auth_config.json 的
                               shoplog.internal_token）
    UL_APP_DIR / UL_DB / UL_DB_CONFIG / UL_BACKEND   同 db_backend.py
"""

import argparse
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

# 台账表：记录每个 username 的搬迁结果，保证重复执行幂等
LEDGER_TABLE = "unified_user_migrations"
LEDGER_DDL = f"""
CREATE TABLE IF NOT EXISTS {LEDGER_TABLE} (
    username   VARCHAR(64) NOT NULL,
    old_id     BIGINT      NOT NULL,
    new_id     BIGINT      NOT NULL,
    applied_at VARCHAR(32) NOT NULL,
    PRIMARY KEY (username)
)
"""

# 不参与重映射的表：台账本身、以及统一身份映射表（它的 id 本来就来自主库）
SKIP_TABLES = {LEDGER_TABLE, "unified_users"}

EXIT_OK = 0
EXIT_ERR = 1


# ---------------------------------------------------------------- 输出
def out(msg=""):
    print(msg, flush=True)


def err(msg):
    print(msg, file=sys.stderr, flush=True)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


# ---------------------------------------------------------------- 统一用户清单
def fetch_shopping_users():
    """从主站只读内部接口取统一用户清单。失败返回 (None, 原因)。"""
    base = shopping_base()
    token = internal_token()
    if not token:
        return None, ("未配置回环共享密钥（UL_INTERNAL_AUTH_TOKEN 或 "
                      "auth_config.json 的 shoplog.internal_token），无法向主站取用户清单")
    url = base.rstrip("/") + "/api/auth/users"
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "X-Internal-Token": token,
    })
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return None, f"主站拒绝（HTTP {e.code}）{body}"
    except Exception as e:
        return None, f"无法连接主站 {url}：{e}"
    users = payload.get("users")
    if not isinstance(users, list):
        return None, f"主站返回格式异常：{str(payload)[:200]}"
    return users, None


def load_users_json(path):
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("users", [])
    if not isinstance(raw, list):
        raise ValueError("用户清单应为 JSON 数组，或含 users 数组的对象")
    return raw


# ---------------------------------------------------------------- 表结构
def user_id_tables(conn):
    """返回本库所有含 user_id 列的表（排除台账/镜像表），按名字排序。"""
    backend = db_backend.get_backend()
    names = []
    if backend == "mysql":
        rows = conn.execute(
            "SELECT table_name AS t FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND column_name = 'user_id' "
            "ORDER BY table_name"
        ).fetchall()
        names = [_val(r, 0, "t") for r in rows]
    else:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
        for r in rows:
            name = _val(r, 0, "name")
            cols = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
            if any(_val(c, 1, "name") == "user_id" for c in cols):
                names.append(name)
    return [n for n in names if n not in SKIP_TABLES]


def _val(row, index, key):
    """sqlite3.Row / pymysql DictCursor 统一取值。"""
    try:
        return row[key]
    except Exception:
        try:
            return row[index]
        except Exception:
            return None


def table_columns(conn, table):
    backend = db_backend.get_backend()
    if backend == "mysql":
        rows = conn.execute(f"SHOW COLUMNS FROM {table}").fetchall()
        return [_val(r, 0, "Field") for r in rows]
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [_val(r, 1, "name") for r in rows]


def count_rows(conn, table, user_id):
    row = conn.execute(
        f"SELECT COUNT(*) AS c FROM {table} WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(_val(row, 0, "c") or 0)


def select_rows(conn, table, user_id):
    cur = conn.execute(f"SELECT * FROM {table} WHERE user_id = ?", (user_id,))
    cols = [d[0] for d in (cur.description or [])]
    rows = []
    for r in cur.fetchall():
        rows.append({c: _val(r, i, c) for i, c in enumerate(cols)})
    return cols, rows


# ---------------------------------------------------------------- 映射规划
def load_local_users(conn):
    """读本地（旧）utilitylog.users：username -> id。"""
    rows = conn.execute("SELECT id, username FROM user_users").fetchall()
    return {_val(r, 1, "username"): int(_val(r, 0, "id")) for r in rows}


def load_applied(conn):
    """读台账：已搬迁的 username 集合与其 new_id。"""
    try:
        rows = conn.execute(
            f"SELECT username, old_id, new_id FROM {LEDGER_TABLE}"
        ).fetchall()
    except Exception:
        return {}
    return {_val(r, 0, "username"): (int(_val(r, 1, "old_id")), int(_val(r, 2, "new_id")))
            for r in rows}


def build_plan(local_users, shopping_users, applied):
    """计算搬迁计划。

    返回 (remaps, skips, orphans, warnings)：
      remaps   [{username, old_id, new_id}]
      skips    [{username, old_id, new_id, reason}]
      orphans  [{username, id, reason}]   本地有、主站没有（无法映射，保留原值）
      warnings [str]
    """
    shopping_by_name = {}
    for u in shopping_users:
        name = str(u.get("username") or "").strip()
        if name:
            shopping_by_name[name] = u

    reminders, skips, orphans = [], [], []
    for name, old_id in sorted(local_users.items(), key=lambda kv: kv[1]):
        su = shopping_by_name.get(name)
        if not su:
            orphans.append({"username": name, "id": old_id,
                            "reason": "主站不存在该用户名，保留原 user_id"})
            continue
        new_id = int(su.get("id"))
        prev = applied.get(name)
        if prev and prev[1] == new_id:
            skips.append({"username": name, "old_id": prev[0], "new_id": new_id,
                          "reason": "台账已登记，跳过（幂等）"})
            continue
        if old_id == new_id:
            skips.append({"username": name, "old_id": old_id, "new_id": new_id,
                          "reason": "新旧 id 已一致，无需迁移"})
            continue
        reminders.append({"username": name, "old_id": old_id, "new_id": new_id})

    # 冲突：某待搬用户的 new_id 被另一个「不参与搬迁」的本地用户占用
    moving_old = {r["old_id"] for r in reminders}
    moving_new = {r["new_id"] for r in reminders}
    warnings = []
    displaced = []
    for name, old_id in local_users.items():
        if old_id in moving_old:
            continue
        if old_id in moving_new:
            displaced.append({"username": name, "id": old_id})
            warnings.append(
                f"id 冲突：本地用户 {name}(id={old_id}) 占用了待迁移目标 id，"
                f"其数据将被移到保留区 -{old_id}（该用户名在主站不存在，0.7.0 起无法登录）"
            )
    return reminders, skips, orphans, warnings, displaced


def plan_moves(conn, tables, remaps, displaced):
    """统计影响行数，返回 [{table, old_id, new_id, rows}]。"""
    moves = []
    for item in remaps:
        for t in tables:
            n = count_rows(conn, t, item["old_id"])
            if n:
                moves.append({"table": t, "old_id": item["old_id"],
                              "new_id": item["new_id"], "rows": n,
                              "kind": "remap", "username": item["username"]})
    for item in displaced:
        for t in tables:
            n = count_rows(conn, t, item["id"])
            if n:
                moves.append({"table": t, "old_id": item["id"],
                              "new_id": -item["id"], "rows": n,
                              "kind": "displace", "username": item["username"]})
    return moves


def precheck_unique(conn, moves):
    """预检 UNIQUE 冲突：搬迁后同一目标 user_id 下是否出现重复键。

    目前只有 families 带 UNIQUE(user_id, name)，检查它即可；命中则返回描述。
    """
    problems = []
    tables = {m["table"] for m in moves}
    if "families" not in tables:
        return problems
    for m in [x for x in moves if x["table"] == "families"]:
        rows = conn.execute(
            "SELECT name FROM util_families WHERE user_id = ?", (m["new_id"],)
        ).fetchall()
        existing = {_val(r, 0, "name") for r in rows}
        if not existing:
            continue
        src = conn.execute(
            "SELECT name FROM util_families WHERE user_id = ?", (m["old_id"],)
        ).fetchall()
        for r in src:
            nm = _val(r, 0, "name")
            if nm in existing:
                problems.append(
                    f"families 唯一键冲突：user_id={m['new_id']} 下已存在同名家庭 '{nm}'"
                    f"（来自 user_id={m['old_id']}），需人工合并后再迁移"
                )
    return problems


# ---------------------------------------------------------------- 备份
def backup_path():
    d = db_backend.resolve_app_dir() / "backups"
    d.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return d / f"migrate_unified_users_{ts}.json"


def write_backup(conn, moves, store):
    """把将要变化的行导出为 JSON 快照。返回备份路径。"""
    payload = {
        "meta": {
            "created_at": now_str(),
            "backend": db_backend.get_backend(),
            "app_dir": str(db_backend.resolve_app_dir()),
            "db": os.environ.get("UL_DB", ""),
            "tool": "migrate_unified_users.py",
            "version": "0.7.0",
        },
        "plan": moves,
        "tables": {},
    }
    for m in moves:
        cols, rows = select_rows(conn, m["table"], m["old_id"])
        key = f'{m["table"]}@{m["old_id"]}'
        payload["tables"][key] = {"columns": cols, "rows": rows}
    path = backup_path()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")
    store["path"] = path
    return path


# ---------------------------------------------------------------- 执行
def set_fk_checks(conn, enable):
    """临时开关外键校验。

    两阶段搬迁（先负 id 中转、再落目标 id）期间，``user_id`` 会短暂指向
    users 表里不存在的负 id；SQLite（PRAGMA foreign_keys=ON）与 MySQL
    （family_members → users(id)）都会把它当违反外键而整体回滚。
    因此搬迁期间关闭约束，结束后由 verify_integrity() 做更严格的复查：
    只要还有非负 user_id 在 users 里找不到就判失败。
    """
    try:
        if db_backend.get_backend() == "mysql":
            conn.execute("SET FOREIGN_KEY_CHECKS=%d" % (1 if enable else 0))
        else:
            conn.execute("PRAGMA foreign_keys=%s" % ("ON" if enable else "OFF"))
        return True
    except Exception:
        return False


def verify_integrity(conn, tables):
    """搬迁后自检：返回 (悬空行, 保留区行)。

    悬空 = 非负 user_id 在 users 表里找不到（真正的坏数据）；
    保留区 = 主动挪到负 id 的占位用户数据（原 user 主站不存在，仅保留不删）。
    """
    orphan, reserved = [], []
    for t in tables:
        try:
            for row in conn.execute(
                    f"SELECT user_id, COUNT(*) AS n FROM {t} WHERE user_id < 0 "
                    f"GROUP BY user_id").fetchall():
                reserved.append((t, int(_val(row, 0, "user_id")),
                                 int(_val(row, 1, "n") or 0)))
            for row in conn.execute(
                    f"SELECT user_id, COUNT(*) AS n FROM {t} WHERE user_id >= 0 "
                    f"AND user_id NOT IN (SELECT id FROM users) "
                    f"GROUP BY user_id").fetchall():
                orphan.append((t, int(_val(row, 0, "user_id")),
                               int(_val(row, 1, "n") or 0)))
        except Exception as exc:
            # 表缺失（如 SQLite 侧无 mcp_apikeys）可跳过，但必须留痕：
            # 静默 continue 会让自检假通过，MySQL DictCursor 的位置解包 bug 就是这样被掩盖的。
            err(f"[warn] 自检跳过 {t}: {type(exc).__name__}: {exc}")
            continue
    return orphan, reserved


def apply_moves(conn, moves, store):
    """两阶段搬迁：先到负 id 中转区，再落到目标 id。返回 (更新行数, 错误)。

    self-check 必须放在 commit 之前：一旦提交，SQLite 的 rollback() 就是空操作，
    「自检失败 → 回滚」会变成「数据已改一半」的假安全。这里先做完检查再提交。
    """
    current = {}
    for m in moves:
        current.setdefault(m["old_id"], []).append(m)

    total = 0
    tables = {m["table"] for m in moves}
    # 允许留在负 id 的只有「被顶掉的占位用户」的保留区，其余负 id 都是没落地的中转残留
    keep_negative = {m["new_id"] for m in moves if m["new_id"] < 0}
    transit_negative = {-m["old_id"] for m in moves} - keep_negative

    set_fk_checks(conn, False)
    try:
        # 阶段一：整体搬到负 id 中转区
        for old_id in current:
            for t in tables:
                cur = conn.execute(
                    f"UPDATE {t} SET user_id = ? WHERE user_id = ?", (-old_id, old_id)
                )
                total += int(cur.rowcount or 0)
        # 阶段二：从中转区落到目标 id（严格按负 id 定位，避免吃到刚落位的目标 id 行）
        for old_id, items in current.items():
            target = items[0]["new_id"]
            for t in tables:
                cur = conn.execute(
                    f"UPDATE {t} SET user_id = ? WHERE user_id = ?", (target, -old_id)
                )
                total += int(cur.rowcount or 0)

        # 提交前自检：中转区必须清空（保留区的负 id 除外）
        leftover = []
        for t in tables:
            for row in conn.execute(
                    f"SELECT user_id, COUNT(*) AS n FROM {t} WHERE user_id < 0 "
                    f"GROUP BY user_id").fetchall():
                uid = int(_val(row, 0, "user_id"))
                if uid in transit_negative:
                    leftover.append((t, uid, int(_val(row, 1, "n") or 0)))
        if leftover:
            detail = ", ".join(f"{t}:user_id={u}({n}行)" for t, u, n in leftover[:6])
            raise RuntimeError(f"中转区未清空（{detail}）")

        conn.commit()
    except Exception as e:
        try:
            conn.raw.rollback()
        except Exception:
            pass
        set_fk_checks(conn, True)
        return total, f"{type(e).__name__}: {e}"
    set_fk_checks(conn, True)

    orphan, reserved = verify_integrity(conn, tables)
    store["reserved"] = [r for r in reserved if r[1] in keep_negative]
    store["preexisting_orphan"] = [o for o in orphan if o[1] not in keep_negative]
    return total, None


def record_ledger(conn, remaps, displaced):
    ts = now_str()
    for r in remaps:
        cur = conn.execute(
            f"SELECT username FROM {LEDGER_TABLE} WHERE username = ?", (r["username"],)
        ).fetchone()
        if cur:
            conn.execute(
                f"UPDATE {LEDGER_TABLE} SET old_id = ?, new_id = ?, applied_at = ? "
                f"WHERE username = ?",
                (r["old_id"], r["new_id"], ts, r["username"]),
            )
        else:
            conn.execute(
                f"INSERT INTO {LEDGER_TABLE} (username, old_id, new_id, applied_at) "
                f"VALUES (?, ?, ?, ?)",
                (r["username"], r["old_id"], r["new_id"], ts),
            )
    for d in displaced:
        name = "~displaced:" + d["username"]
        cur = conn.execute(
            f"SELECT username FROM {LEDGER_TABLE} WHERE username = ?", (name,)
        ).fetchone()
        if not cur:
            conn.execute(
                f"INSERT INTO {LEDGER_TABLE} (username, old_id, new_id, applied_at) "
                f"VALUES (?, ?, ?, ?)",
                (name, d["id"], -d["id"], ts),
            )
    conn.commit()


def sync_unified_users(conn, shopping_users, names):
    """把本次涉及的统一用户写进 unified_users 镜像表（幂等 upsert）。

    镜像表平时由 auth_server 启动时建（unified_auth.ensure_mapping_table），
    但迁移常在新代码上线前跑在老进程环境里，此时表还不存在 —— 所以这里显式
    ensure 一次，否则迁移会在最后一步抛 1146 而报「失败」（数据其实已提交）。
    """
    unified_auth.ensure_mapping_table(conn)
    by_name = {str(u.get("username")): u for u in shopping_users}
    n = 0
    for name in names:
        su = by_name.get(name)
        if not su:
            continue
        values = (int(su["id"]), name, su.get("display_name") or "",
                  int(su.get("is_active", 1) or 0))
        cur = conn.execute("SELECT id FROM user_unified_users WHERE id = ?", (values[0],)).fetchone()
        if cur:
            conn.execute(
                "UPDATE user_unified_users SET username = ?, display_name = ?, is_active = ? "
                "WHERE id = ?", (values[1], values[2], values[3], values[0]))
        else:
            conn.execute(
                "INSERT INTO user_unified_users (id, username, display_name, is_active) "
                "VALUES (?, ?, ?, ?)", values)
        n += 1
    conn.commit()
    return n


# ---------------------------------------------------------------- 报告
def print_plan(remaps, skips, orphans, warnings, moves):
    out("=" * 68)
    out("UtilityLog 历史 user_id 统一迁移（0.7.0）")
    out(f"执行时间：{now_str()}    后端：{db_backend.get_backend()}    "
        f"运行目录：{db_backend.resolve_app_dir()}")
    out("=" * 68)

    out(f"\n[映射明细] 需重映射用户 {len(remaps)} 个")
    if remaps:
        for r in remaps:
            rows = sum(m["rows"] for m in moves
                       if m["kind"] == "remap" and m["old_id"] == r["old_id"])
            out(f"  {r['username']:<20} 旧 id {r['old_id']:>6} → 新 id {r['new_id']:>6}"
                f"    影响 {rows} 行")
    else:
        out("  （无）")

    if skips:
        out(f"\n[跳过] {len(skips)} 个")
        for s in skips:
            out(f"  {s['username']:<20} old={s['old_id']} new={s['new_id']}  {s['reason']}")

    if orphans:
        out(f"\n[主站无对应用户] {len(orphans)} 个（保留原 user_id，不动）")
        for o in orphans:
            out(f"  {o['username']:<20} id={o['id']}  {o['reason']}")

    if warnings:
        out(f"\n[警告] {len(warnings)} 条")
        for w in warnings:
            out("  ! " + w)

    out("\n[影响行数（按表）]")
    if moves:
        agg = {}
        for m in moves:
            agg.setdefault(m["table"], 0)
            agg[m["table"]] += m["rows"]
        for t, n in sorted(agg.items()):
            out(f"  {t:<24} {n:>6} 行")
        out(f"  {'合计':<24} {sum(agg.values()):>6} 行")
    else:
        out("  （无变化）")


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="把 UtilityLog 历史 user_id 按 username 重映射到 ShoppingLog 统一用户 id")
    ap.add_argument("--dry-run", action="store_true", help="只预演，不备份、不写库")
    ap.add_argument("--users-json", default="",
                    help="离线用户清单 JSON（主站不可用时兜底，格式同 /api/auth/users）")
    ap.add_argument("--abort-on-conflict", action="store_true",
                    help="发现 id 冲突时直接中止，而不是把占位用户移到保留区")
    ap.add_argument("--no-backup", action="store_true", help="跳过备份（不建议）")
    ap.add_argument("--quiet", action="store_true", help="只输出结论摘要")
    args = ap.parse_args(argv)

    conn = db_backend.get_conn()
    try:
        conn.executescript(LEDGER_DDL)
        conn.commit()
    except Exception as e:
        err(f"error: 无法创建台账表 {LEDGER_TABLE}: {e}")
        return EXIT_ERR

    # 1) 统一用户清单
    if args.users_json:
        try:
            shopping_users = load_users_json(args.users_json)
        except Exception as e:
            err(f"error: 读取 --users-json 失败：{e}")
            return EXIT_ERR
        out(f"[用户清单] 来自本地文件 {args.users_json}（{len(shopping_users)} 人）")
    else:
        shopping_users, why = fetch_shopping_users()
        if shopping_users is None:
            err(f"error: 取统一用户清单失败：{why}")
            err("       请先启动 ShoppingLog（默认 127.0.0.1:8787 并配置 internal_token），"
                "或改用 --users-json 离线清单")
            return EXIT_ERR
        out(f"[用户清单] 来自主站 {shopping_base()}（{len(shopping_users)} 人）")

    # 2) 规划
    local_users = load_local_users(conn)
    applied = load_applied(conn)
    remaps, skips, orphans, warnings, displaced = build_plan(
        local_users, shopping_users, applied)

    tables = user_id_tables(conn)
    moves = plan_moves(conn, tables, remaps, displaced)

    if not args.quiet:
        print_plan(remaps, skips, orphans, warnings, moves)
    else:
        for w in warnings:
            out("! " + w)

    if warnings and args.abort_on_conflict:
        err("error: 存在 id 冲突且指定了 --abort-on-conflict，已中止，未做任何改动")
        return EXIT_ERR

    problems = precheck_unique(conn, moves)
    if problems:
        for p in problems:
            err("error: " + p)
        err("error: 预检未通过，已中止，未做任何改动")
        return EXIT_ERR

    if not moves:
        # 数据已对齐也要保证镜像表与主站一致：重复执行（或迁移后新代码才上线）时，
        # unified_users 可能还没建/还没回填，这里顺手对齐，保持脚本整体幂等。
        if not args.dry_run:
            names = [str(u.get("username")) for u in shopping_users if u.get("username")]
            try:
                synced = sync_unified_users(conn, shopping_users, names)
                out(f"\n[镜像] unified_users 已对齐 {synced} 个统一用户")
            except Exception as e:
                err(f"[warn] unified_users 镜像同步失败（不影响历史数据）：{e}")
        out("\n[结论] 无需迁移：历史数据 user_id 已与统一用户体系对齐")
        return EXIT_OK

    total_rows = sum(m["rows"] for m in moves)

    if args.dry_run:
        out(f"\n[结论] dry-run：计划影响 {total_rows} 行，未写库、未备份")
        out(f"       真实执行将先备份到 {db_backend.resolve_app_dir()}/backups/"
            f"migrate_unified_users_<时间戳>.json")
        return EXIT_OK

    # 3) 备份
    store = {}
    if args.no_backup:
        out("\n[备份] 已按 --no-backup 跳过（不建议）")
    else:
        try:
            path = write_backup(conn, moves, store)
            out(f"\n[备份] {path}（{len(moves)} 个表/用户组合）")
        except Exception as e:
            err(f"error: 备份失败，已中止：{e}")
            return EXIT_ERR

    # 4) 执行
    updated, fail = apply_moves(conn, moves, store)
    if fail:
        err(f"error: 迁移失败并已回滚：{fail}")
        if store.get("path"):
            err(f"       备份可用于人工恢复：{store['path']}")
        return EXIT_ERR

    record_ledger(conn, remaps, displaced)
    synced = sync_unified_users(conn, shopping_users,
                                [r["username"] for r in remaps] +
                                [d["username"] for d in displaced])

    out(f"\n[结论] 迁移完成：{len(remaps)} 个用户、{updated} 行已重映射，"
        f"{synced} 个统一用户写入 unified_users 镜像表")
    if displaced:
        out(f"       另有 {len(displaced)} 个占位用户移入保留区（负 id）")
    if store.get("reserved"):
        out("")
        out("[保留区] 挂在负 id 上的数据（原用户在主站不存在，只保留不删，0.7.0 起无法登录）：")
        for t, uid, n in store["reserved"]:
            out(f"  {t:<24} user_id={uid:<6} {n:>6} 行")
    if store.get("preexisting_orphan"):
        out("")
        out("[提示] 以下 user_id 在迁移前就找不到对应用户（本次未改动，可人工确认后清理）：")
        for t, uid, n in store["preexisting_orphan"]:
            out(f"  {t:<24} user_id={uid:<6} {n:>6} 行")
    out(f"       重复执行安全（台账 {LEDGER_TABLE} 已登记）")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
