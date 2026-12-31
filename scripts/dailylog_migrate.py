#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DailyLog 建表与迁移（用管理凭据执行 DDL）

为什么单独一个脚本
------------------
单库 `dailylog` 下三个服务账号按表前缀最小授权（user_ / shop_ / util_），
都**没有**跨前缀的 DDL 权限。建表、补列、索引与数据回填必须由管理凭据完成，
运行时进程只做 DML。这样「业务账号能改结构」这个隐患被结构性消除。

用法：
    DAILYLOG_ADMIN_DB_PASSWORD='***' \\
        python3 scripts/dailylog_migrate.py --database dailylog

    # 只建结构不引导管理员
    ... --skip-bootstrap

幂等：schema.sql 全部是 CREATE TABLE IF NOT EXISTS，补列走 PRAGMA 探测，
可重复执行。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
for _p in (str(_REPO), str(_REPO / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def migrate_system_settings(server_mod):
    """把系统级设置从 shop_settings 搬到 user_system_settings（归 auth 独占写）。"""
    conn = server_mod.db.connect()
    moved = []
    try:
        try:
            rows = conn.execute("SELECT skey, value FROM shop_settings").fetchall()
        except Exception:
            rows = []
        for r in rows:
            k = r["skey"] if isinstance(r, dict) else r[0]
            v = r["value"] if isinstance(r, dict) else r[1]
            server_mod.set_setting(conn, k, v)
            moved.append(k)
        conn.commit()
    finally:
        conn.close()
    return moved


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9306)
    ap.add_argument("--user", default=os.environ.get("DAILYLOG_ADMIN_DB_USER", "root"))
    ap.add_argument("--password",
                    default=os.environ.get("DAILYLOG_ADMIN_DB_PASSWORD", ""))
    ap.add_argument("--database", default=os.environ.get("DAILYLOG_DB", "dailylog"))
    ap.add_argument("--engine", default="mysql", choices=("mysql", "sqlite"))
    ap.add_argument("--skip-bootstrap", action="store_true",
                    help="不创建默认管理员（库里已有账号时用）")
    args = ap.parse_args()

    if args.engine == "mysql" and not args.password:
        print("ERROR: 需要管理凭据（--password 或 DAILYLOG_ADMIN_DB_PASSWORD）",
              file=sys.stderr)
        return 2

    tmp = Path(tempfile.mkdtemp(prefix="dailylog_migrate_"))
    try:
        cfg = {
            "db": {"engine": args.engine, "host": args.host, "port": args.port,
                   "user": args.user, "password": args.password,
                   "database": args.database, "charset": "utf8mb4"},
            "internal_auth_token": "migrate-only",
        }
        cfg_path = tmp / "config.local.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        os.environ["SHOPLOG_ROOT"] = str(tmp)
        os.environ.pop("DAILYLOG_SKIP_SCHEMA", None)

        import server  # noqa: E402  在此之后 ROOT 才指向临时运行目录

        print(f"[migrate] engine={args.engine} db={args.database} user={args.user}")
        created = server.ensure_schema()
        print("[migrate] 建表/补列/回填完成")
        moved = migrate_system_settings(server)
        print(f"[migrate] 系统设置迁移：{len(moved)} 项 → user_system_settings"
              f"{'（' + ','.join(moved) + '）' if moved else ''}")
        if created and not args.skip_bootstrap:
            name, pw = created
            print(f"[migrate] 已创建默认管理员：{name} / {pw}")
            print("[migrate] 请登录后立即改密。")
        elif created:
            print("[migrate] 已创建默认管理员（--skip-bootstrap 下不打印口令）")
        else:
            print("[migrate] 已有账号，跳过引导")
        print("[migrate] OK")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
