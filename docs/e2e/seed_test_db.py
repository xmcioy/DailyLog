#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从生产 MySQL 只读复制数据，生成两套 SQLite 独立测试库（不写生产库）。"""
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import pymysql

REPO = Path(os.environ.get("REPO_ROOT") or Path(__file__).resolve().parents[2])
E2E = Path(os.environ.get("E2E_WORK") or Path(tempfile.gettempdir()) / "e2e-0.7.0") / "e2e"
SHOP_ROOT = E2E / "shop"
UTIL_ROOT = E2E / "util"


def mysql_conn(cfg):
    return pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                           password=cfg["password"], database=cfg["database"],
                           charset=cfg.get("charset", "utf8mb4"),
                           cursorclass=pymysql.cursors.DictCursor)


def copy_tables(myconn, dbpath, tables=None):
    conn = sqlite3.connect(dbpath)
    cur = myconn.cursor()
    cur.execute("SHOW TABLES")
    all_tables = [list(r.values())[0] for r in cur.fetchall()]
    todo = tables or all_tables
    report = {}
    for t in todo:
        if t not in all_tables:
            report[t] = "missing-src"
            continue
        cur.execute(f"SELECT * FROM `{t}`")
        rows = cur.fetchall()
        if not rows:
            report[t] = 0
            continue
        cols = list(rows[0].keys())
        scols = {r[1] for r in conn.execute(f'PRAGMA table_info("{t}")').fetchall()}
        if not scols:
            report[t] = "missing-dst"
            continue
        keep = [c for c in cols if c in scols]
        ph = ",".join("?" * len(keep))
        sql = f'INSERT OR REPLACE INTO "{t}" ({",".join(f"{chr(34)}{c}{chr(34)}" for c in keep)}) VALUES ({ph})'
        n = 0
        for r in rows:
            conn.execute(sql, [r[c] for c in keep])
            n += 1
        report[t] = n
    conn.commit()
    conn.close()
    return report


def main():
    # 生产配置路径可用 SHOPLOG_PROD_CONFIG / UTILITYLOG_PROD_CONFIG 覆盖（仅只读用途）
    shop_cfg = json.load(open(os.environ.get(
        "SHOPLOG_PROD_CONFIG",
        os.path.expanduser("~/myapp/dailylog/shop/config.local.json"))))["db"]
    util_cfg = json.load(open(os.environ.get(
        "UTILITYLOG_PROD_CONFIG",
        os.path.expanduser("~/myapp/dailylog/util/db_config.json"))))["mysql"]

    (SHOP_ROOT / "data").mkdir(parents=True, exist_ok=True)
    (UTIL_ROOT / "data").mkdir(parents=True, exist_ok=True)

    # 1) 主站 SQLite：用仓库权威 schema 建表后灌数据
    shop_db = SHOP_ROOT / "data" / "shopping.db"
    if shop_db.exists():
        shop_db.unlink()
    conn = sqlite3.connect(shop_db)
    conn.executescript((REPO / "docs" / "schema.sql").read_text(encoding="utf-8"))
    conn.commit()
    conn.close()

    my = mysql_conn(shop_cfg)
    r1 = copy_tables(my, shop_db)
    my.close()

    # 2) utility SQLite：用项目自身 ensure_schema 建表（保证与运行时一致）
    util_db = UTIL_ROOT / "data" / "utility.db"
    if util_db.exists():
        util_db.unlink()
    for suf in ("-wal", "-shm"):
        p = Path(str(util_db) + suf)
        if p.exists():
            p.unlink()
    os.environ["UL_APP_DIR"] = str(UTIL_ROOT)
    os.environ["UL_DB"] = str(util_db)
    os.environ["UL_BACKEND"] = "sqlite"
    sys.path.insert(0, str(REPO / "utility" / "scripts"))
    import db_backend  # noqa
    c = db_backend.get_conn()
    c.close()

    my = mysql_conn(util_cfg)
    r2 = copy_tables(my, util_db)
    my.close()

    print("== 主站 SQLite 复制 ==")
    for k, v in sorted(r1.items()):
        print(f"  {k:<20} {v}")
    print("== utility SQLite 复制 ==")
    for k, v in sorted(r2.items()):
        print(f"  {k:<20} {v}")

    # 3) 运行配置（不含任何真实凭据：SQLite 后端 / 测试密钥）
    (SHOP_ROOT / "config.local.json").write_text(json.dumps({
        "db": {"engine": "sqlite"},
        "internal_auth_token": "e2e-test-internal-token",
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (UTIL_ROOT / "db_config.json").write_text(json.dumps({
        "backend": "sqlite"
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    (UTIL_ROOT / "auth_config.json").write_text(json.dumps({
        "shoplog": {"base": "http://127.0.0.1:18787",
                    "internal_token": "e2e-test-internal-token"}
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print("测试运行目录：", E2E)


if __name__ == "__main__":
    main()
