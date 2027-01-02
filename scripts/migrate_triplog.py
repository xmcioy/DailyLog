#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把独立项目 triplog 的 SQLite 数据搬进 DailyLog 单库的 ``trip_`` 表。

背景
----
旅游记录 0.8.38 并入 DailyLog，表结构见 ``docs/schema.sql``（``trip_`` 前缀），
比原 triplog 多一列 ``user_id``：行程是个人数据，必须归属到某个账号。
老板这台机器上的历史行程全部归 ``xmcioy``（可用 ``--username`` 改）。

为什么单独一个脚本，而不是塞进 ``dailylog_migrate.py``
--------------------------------------------------
``dailylog_migrate.py`` 只做结构（DDL，需要管理凭据）。数据搬迁是 DML，
业务账号 dailylog_shop 有权限、无需管理凭据，也不该混进"建表"流程里——
否则每次建表都会顺带碰一次历史数据，风险大得多。

幂等
----
按 (user_id, source, source_trip_id) 判重：已存在就更新标题/日期/路线等字段，
不删除也不重建；行程日 / 条目 / 附件会按"删旧插新"整段替换，避免重复导入时
越插越多。``--dry-run`` 只统计不写库。

用法
----
    python3 scripts/migrate_triplog.py --dry-run          # 先看会导多少
    python3 scripts/migrate_triplog.py                    # 正式导入
    python3 scripts/migrate_triplog.py --username xmcioy
    python3 scripts/migrate_triplog.py --source-db /path/to/triplog.db
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
for _p in (str(_REPO), str(_REPO / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

DEFAULT_SOURCE = Path(os.path.expanduser("~")) / "myapp" / "triplog" / "data" / "triplog.db"
# 生产运行目录：配置（config.local.json 的 db 段）在这里，不在仓库里。
# 不指向它的话 shared_config 会回退到仓库根，engine 缺省成 sqlite，
# 迁移就会安静地写进仓库里的空库，看起来"成功"其实没进 MySQL 单库。
DEFAULT_RUN_ROOT = Path(os.path.expanduser("~")) / "myapp" / "dailylog" / "shop"

TRIP_FIELDS = ("source", "source_trip_id", "title", "start_date", "end_date", "day_count",
               "route", "status", "source_url", "edit_url", "summary", "cover_image")
DAY_FIELDS = ("day_index", "day_date", "title", "city", "note")
ITEM_FIELDS = ("day_index", "start_time", "sort_order", "item_type", "title", "place",
               "lat", "lng", "note", "cost", "currency")
ATTACH_FIELDS = ("kind", "title", "file_path", "url", "mime", "size_bytes", "note")


def _rows(conn, sql, params=()):
    cur = conn.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def _pick(row: dict, fields) -> dict:
    return {k: row.get(k) for k in fields}


def find_user_id(conn, username: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM user_users WHERE username = ? AND deleted_at IS NULL", (username,)
    ).fetchone()
    if not row:
        return None
    return int(row["id"] if hasattr(row, "__getitem__") else row[0])


def main() -> int:
    ap = argparse.ArgumentParser(description="triplog(SQLite) → DailyLog trip_ 表 数据搬迁")
    ap.add_argument("--source-db", default=str(DEFAULT_SOURCE),
                    help="triplog 的 SQLite 文件（默认 ~/myapp/triplog/data/triplog.db）")
    ap.add_argument("--username", default="xmcioy",
                    help="历史行程归属的账号（默认 xmcioy）")
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = ap.parse_args()

    src_path = Path(args.source_db)
    if not src_path.is_file():
        print(f"ERROR: 源库不存在：{src_path}", file=sys.stderr)
        return 2

    # 必须在 import db 之前定好运行目录：shared_config 在 import 期就把 ROOT 固化了。
    if not os.environ.get("SHOPLOG_ROOT") and (DEFAULT_RUN_ROOT / "config.local.json").is_file():
        os.environ["SHOPLOG_ROOT"] = str(DEFAULT_RUN_ROOT)

    import db          # 业务账号连接（trip_ 表已授权即可）
    import trips as trip_mod

    engine, db_cfg = db.load_db_config()
    print(f"[migrate-trip] 目标库 engine={engine} "
          f"database={db_cfg.get('database')} "
          f"{db_cfg.get('host') or ''}:{db_cfg.get('port') or ''}")
    if engine != "mysql":
        print("[migrate-trip] 警告：目标不是 MySQL，请确认 SHOPLOG_ROOT 指向生产运行目录",
              file=sys.stderr)

    src = sqlite3.connect(str(src_path))
    src.row_factory = sqlite3.Row
    try:
        trips_rows = [dict(r) for r in src.execute("SELECT * FROM trips ORDER BY id")]
        days_rows = [dict(r) for r in src.execute("SELECT * FROM trip_days ORDER BY trip_id, day_index")]
        items_rows = [dict(r) for r in src.execute("SELECT * FROM trip_items ORDER BY trip_id, id")]
        attach_rows = [dict(r) for r in src.execute("SELECT * FROM trip_attachments ORDER BY trip_id, id")]
    finally:
        src.close()

    print(f"[migrate-trip] 源库 {src_path}")
    print(f"[migrate-trip] 读到 trips={len(trips_rows)} days={len(days_rows)} "
          f"items={len(items_rows)} attachments={len(attach_rows)}")

    conn = db.connect()
    try:
        # 目标表必须先建好（docs/schema.sql → dailylog_migrate.py 用管理凭据执行）
        # 两种后端的"表不存在"都是抛异常，不是返回空行，所以只能靠异常判断。
        missing = []
        for t in trip_mod.REQUIRED_TABLES:
            try:
                conn.execute(f"SELECT COUNT(*) AS c FROM {t}").fetchone()
            except Exception:
                missing.append(t)
        if missing:
            raise RuntimeError(
                f"目标表缺失：{','.join(missing)}。请先用管理凭据执行 "
                f"scripts/dailylog_migrate.py 建表，再执行 "
                f"scripts/dailylog_p3_trip_scope.sql 补授权。")

        uid = find_user_id(conn, args.username)
        if uid is None:
            print(f"ERROR: 账号不存在或已停用：{args.username}", file=sys.stderr)
            return 2
        print(f"[migrate-trip] 归属账号 {args.username} → user_id={uid}")

        if args.dry_run:
            print("[migrate-trip] --dry-run：不写库")
            return 0

        created = updated = 0
        trip_id_map: dict[int, int] = {}     # 旧 trip.id → 新 trip_trips.id
        day_id_map: dict[int, int] = {}      # 旧 trip_days.id → 新 trip_days.id

        for t in trips_rows:
            key = (uid, t.get("source") or "qyer", str(t.get("source_trip_id") or t["id"]))
            old = conn.execute(
                "SELECT id FROM trip_trips WHERE user_id = ? AND source = ? AND source_trip_id = ?",
                key,
            ).fetchone()
            payload = _pick(t, TRIP_FIELDS)
            payload["source"] = payload["source"] or "qyer"
            payload["source_trip_id"] = str(payload["source_trip_id"] or t["id"])

            if old:
                new_id = int(old["id"])
                sets = ", ".join(f"{k} = ?" for k in payload)
                conn.execute(
                    f"UPDATE trip_trips SET {sets}, updated_at = datetime('now','localtime') "
                    f"WHERE id = ?", (*payload.values(), new_id),
                )
                updated += 1
            else:
                cols = ["user_id", *payload.keys()]
                marks = ", ".join("?" for _ in cols)
                cur = conn.execute(
                    f"INSERT INTO trip_trips ({', '.join(cols)}) VALUES ({marks})",
                    (uid, *payload.values()),
                )
                new_id = int(cur.lastrowid)
                created += 1
            trip_id_map[int(t["id"])] = new_id

        # 行程日 / 条目 / 附件：整段替换，重复导入不会累加
        for old_trip_id, new_trip_id in trip_id_map.items():
            conn.execute("DELETE FROM trip_items WHERE trip_id = ?", (new_trip_id,))
            conn.execute("DELETE FROM trip_attachments WHERE trip_id = ?", (new_trip_id,))
            conn.execute("DELETE FROM trip_days WHERE trip_id = ?", (new_trip_id,))

        for d in days_rows:
            new_trip_id = trip_id_map.get(int(d["trip_id"]))
            if new_trip_id is None:
                continue
            payload = _pick(d, DAY_FIELDS)
            cols = ["trip_id", *payload.keys()]
            marks = ", ".join("?" for _ in cols)
            cur = conn.execute(
                f"INSERT INTO trip_days ({', '.join(cols)}) VALUES ({marks})",
                (new_trip_id, *payload.values()),
            )
            day_id_map[int(d["id"])] = int(cur.lastrowid)

        for it in items_rows:
            new_trip_id = trip_id_map.get(int(it["trip_id"]))
            if new_trip_id is None:
                continue
            payload = _pick(it, ITEM_FIELDS)
            new_day_id = day_id_map.get(int(it["day_id"])) if it.get("day_id") else None
            cols = ["trip_id", "day_id", *payload.keys()]
            marks = ", ".join("?" for _ in cols)
            conn.execute(
                f"INSERT INTO trip_items ({', '.join(cols)}) VALUES ({marks})",
                (new_trip_id, new_day_id, *payload.values()),
            )

        for a in attach_rows:
            new_trip_id = trip_id_map.get(int(a["trip_id"]))
            if new_trip_id is None:
                continue
            payload = _pick(a, ATTACH_FIELDS)
            new_day_id = day_id_map.get(int(a["day_id"])) if a.get("day_id") else None
            cols = ["trip_id", "day_id", *payload.keys()]
            marks = ", ".join("?" for _ in cols)
            conn.execute(
                f"INSERT INTO trip_attachments ({', '.join(cols)}) VALUES ({marks})",
                (new_trip_id, new_day_id, *payload.values()),
            )

        conn.commit()
        stats = trip_mod.api_stats(conn, uid)
        print(f"[migrate-trip] 行程 新建 {created} / 更新 {updated}")
        print(f"[migrate-trip] 目标库现状：{stats}")
        print("[migrate-trip] OK")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
