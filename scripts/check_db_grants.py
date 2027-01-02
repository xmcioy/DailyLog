#!/usr/bin/env python3
"""DailyLog 单库授权自检：按表前缀核对三个业务账号的逐表 GRANT。

背景
----
0.8.10 起 DailyLog 用一个库 ``dailylog``，靠表前缀区分领域：
``user_*``（身份/设置）、``shop_*``（购物）、``util_*``（水电费）、
``trip_*``（旅游记录）。三个 MySQL 账号按前缀逐表授权，最小权限。新增表、改名
或漏 GRANT 时，业务不会立刻报错（首次访问才 1142），所以部署流程要主动核对。

0.8.38：一个角色可以拥有**多个**前缀（旅游记录并入主站后由 dailylog_shop 负责
``trip_*``），因此 ``check_role`` 收前缀元组，不再是单值。

检查项
------
1. 每个角色对自己前缀下**所有现存表**都有写权限（INSERT/UPDATE/DELETE）
2. 每个角色对其他前缀的表**没有写权限**（只允许 SELECT）
3. 表清单为空、账号连不上、SHOW GRANTS 解析不出表级授权 —— 都算失败

退出码：0 全部通过；1 有不符合项（会逐条打印）
"""
from __future__ import annotations

import json
import os
import re
import sys

try:
    import pymysql
except Exception:  # pragma: no cover
    print("[grants] 缺少 pymysql，无法自检（MySQL 模式下必须安装）", file=sys.stderr)
    sys.exit(2)

WRITE_PRIVS = {"ALL PRIVILEGES", "INSERT", "UPDATE", "DELETE"}
GRANT_RE = re.compile(r"^GRANT\s+(?P<privs>.+?)\s+ON\s+`?(?P<db>[^`.]+)`?\.`?(?P<table>[^`]+)`?\s+TO\s", re.I)

# 设计上只需读权限的表（写权限缺失不算问题）
READONLY_BY_DESIGN = {
    "util": {"util_unified_user_migrations"},  # 迁移审计表，只允许读
}


def load_db_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as fp:
        raw = json.load(fp)
    if "mysql" in raw:  # utility 的 db_config.json
        return raw["mysql"]
    if "db" in raw:  # auth/shop 的 config.local.json
        return raw["db"]
    return raw


def parse_grants(rows) -> dict:
    """返回 {table: set(priv)}；表级授权才算，库级/全局授权忽略。"""
    out: dict[str, set[str]] = {}
    for (line,) in rows:
        m = GRANT_RE.match(line)
        if not m:
            continue
        privs = {p.strip().upper() for p in m.group("privs").split(",")}
        out.setdefault(m.group("table"), set()).update(privs)
    return out


def check_role(role: str, cfg_path: str, prefixes) -> list[str]:
    problems: list[str] = []
    if not os.path.exists(cfg_path):
        return [f"{role}: 配置不存在 {cfg_path}"]
    cfg = load_db_config(cfg_path)
    if str(cfg.get("engine") or cfg.get("backend") or "mysql").lower() != "mysql":
        print(f"[grants] {role}: 非 MySQL 后端，跳过")
        return []
    try:
        conn = pymysql.connect(
            host=cfg.get("host", "127.0.0.1"), port=int(cfg.get("port", 3306)),
            user=cfg.get("user"), password=cfg.get("password"),
            database=cfg.get("database"), charset=cfg.get("charset", "utf8mb4"),
        )
    except Exception as exc:
        return [f"{role}: 连接失败 {type(exc).__name__}: {exc}"]

    try:
        cur = conn.cursor()
        cur.execute("SHOW GRANTS")
        grants = parse_grants(cur.fetchall())
        cur.execute("SHOW TABLES")
        tables = [r[0] for r in cur.fetchall()]
    finally:
        conn.close()

    own = [t for t in tables if t.startswith(tuple(prefixes))]
    other = [t for t in tables if not t.startswith(tuple(prefixes))]
    label = "/".join(prefixes)
    readonly_ok = READONLY_BY_DESIGN.get(role, set())
    if not own:
        problems.append(f"{role}: 前缀 {label} 下没有任何表（授权无从核对）")

    for t in own:
        privs = grants.get(t, set())
        if t in readonly_ok:
            if "SELECT" not in privs:
                problems.append(f"{role}: 缺读权限 {t}（设计上应可读）")
            continue
        if not (privs & WRITE_PRIVS):
            problems.append(f"{role}: 缺写权限 {t}（现有: {', '.join(sorted(privs)) or '无'}）")

    for t in other:
        privs = grants.get(t, set())
        if privs & WRITE_PRIVS:
            problems.append(f"{role}: 越权写 {t}（不应持有写权限）")

    writable = sum(1 for t in own if grants.get(t, set()) & WRITE_PRIVS)
    readable = sum(1 for t in other if "SELECT" in grants.get(t, set()))
    print(f"[grants] {role}: 本前缀 {writable}/{len(own)} 表可写；跨前缀只读 {readable} 表；共 {len(tables)} 表")
    return problems


def main() -> int:
    home = os.path.expanduser("~")
    base = os.environ.get("DAILYLOG_RUN_DIR") or os.path.join(home, "myapp", "dailylog")
    targets = [
        ("auth", os.environ.get("DAILYLOG_AUTH_CFG") or os.path.join(base, "auth", "config.local.json"), ("user_",)),
        # 旅游记录（trip_）的 API 跑在主站进程里，归 shop 账号
        ("shop", os.environ.get("DAILYLOG_SHOP_CFG") or os.path.join(base, "shop", "config.local.json"), ("shop_", "trip_")),
        ("util", os.environ.get("DAILYLOG_UTIL_CFG") or os.path.join(base, "util", "db_config.json"), ("util_",)),
    ]
    only = set(sys.argv[1:]) if len(sys.argv) > 1 else None
    problems: list[str] = []
    for role, path, prefixes in targets:
        if only and role not in only:
            continue
        problems.extend(check_role(role, path, prefixes))

    if problems:
        print("[grants] 授权自检未通过：")
        for p in problems:
            print(f"  - {p}")
        print("[grants] 修复方式：以 root 执行 scripts/dailylog_p2_util_scope.sql 或按前缀补 GRANT")
        return 1
    print("[grants] 授权自检通过：前缀内可写、跨前缀只读")
    return 0


if __name__ == "__main__":
    sys.exit(main())
