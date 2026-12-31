#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""迁移校验：旧库 → 新库 逐表「主键集合 + 行内容哈希」比对。

## 为什么需要这个脚本

0.8.x 把 `shoppinglog` / `utilitylog` 两库并成单库 `dailylog`。迁移（复制数据）
与切流（改连接串）**不是同一个动作**：数据复制完到服务切到新库之间有一段窗口，
窗口内的写入全部落在旧库，切流后新库没有这些行，表现就是「数据凭空消失」。

真实事故（2026-12-31）：17:19:46 完成复制（当时 `util_bills_water` 最大 id=64），
17:24:55 通过 MCP 录入的 12 月水费落进旧库（id=178），17:57:06 才切到新库，
于是这笔账在新库里不存在。

只用 `COUNT(*)` 对比是查不出来的：
  · 旧库多一行、新库多一行 → 总数相等，实际丢了一条；
  · 行数相等但内容被改（订正金额、改备注、换口径）→ COUNT 完全看不出来。
所以本脚本比两件事：**主键集合差集** 与 **共有主键的行内容哈希**。

## 用法

    # 旧库配置 + 新库配置（两者都只读）
    python3 scripts/verify_db_migration.py \
        --old-config ~/myapp/backups/legacy-db.json \
        --new-config ~/myapp/dailylog/shop/config.local.json

    # 机器可读（给部署脚本 / CI 用）
    python3 scripts/verify_db_migration.py --old-config a.json --new-config b.json --json

    # 追加或覆盖表映射、追加忽略列
    python3 scripts/verify_db_migration.py ... --map items=shop_items,foo=bar \
        --ignore-cols token,password_hash

配置文件支持三种形态，自动识别：
    1) {"mysql": {"host","port","user","password","database"}}   # 项目运行配置
    2) {"host","port","user","password","database"}              # 扁平写法
    3) {"path": "/abs/xxx.db"} 或 {"sqlite": "/abs/xxx.db"}      # SQLite

## 退出码

    0  全部一致          1  存在差异（详见输出）        2  参数/连接/读取错误

## 边界

· 只读：仅发 SELECT 与元数据查询，不写任何库。
· 不做自动修补：差异要人看，尤其「旧有新无」有可能是切流窗口内的合法新数据。
· `created_at` / `updated_at` / `last_used` / `applied_at` 默认不参与比对（各库写入时间不同）。
· `user_users.token` 这类运行时会轮换的列，切库后必然不同，需要时用 --ignore-cols 显式排除。
"""
from __future__ import annotations

import argparse
import datetime
import decimal
import json
import sqlite3
import sys
from pathlib import Path

# 旧表名 → 新表名。两库合并时的既有约定，新增表在这里补一行即可。
DEFAULT_MAP = {
    "items": "shop_items",
    "purchases": "shop_purchases",
    "food_items": "shop_food_items",
    "beauty_items": "shop_beauty_items",
    "clothing_items": "shop_clothing_items",
    "electronics_items": "shop_electronics_items",
    "health_items": "shop_health_items",
    "settings": "shop_settings",
    "users": "user_users",
    "mcp_apikeys": "user_mcp_apikeys",
    "imported_apikeys": "user_imported_apikeys",
    "bills_electric": "util_bills_electric",
    "bills_gas": "util_bills_gas",
    "bills_water": "util_bills_water",
    "bill_tiers": "util_bill_tiers",
    "families": "util_families",
    "family_members": "util_family_members",
    "unified_users": "util_unified_users",
    "unified_user_migrations": "util_unified_user_migrations",
}

# 复合主键或非 id 主键的表；未列出的表默认用 id 作主键
DEFAULT_KEYS = {
    "settings": ("skey",),
    "food_items": ("item_id",),
    "beauty_items": ("item_id",),
    "clothing_items": ("item_id",),
    "electronics_items": ("item_id",),
    "health_items": ("item_id",),
    "family_members": ("family_id", "user_id"),
    "unified_user_migrations": ("username",),
}

DEFAULT_IGNORE = ("created_at", "updated_at", "last_used", "applied_at")


# --------------------------------------------------------------------------
# 连接与元数据
# --------------------------------------------------------------------------
def load_config(path: str) -> dict:
    """把配置文件归一成 {engine, ...}，认得项目的三种写法。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"[verify] 读不到配置 {path}: {exc}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[verify] 配置不是合法 JSON {path}: {exc}")

    for key in ("mysql", "db", "database_conf"):
        section = raw.get(key)
        if isinstance(section, dict) and section.get("user"):
            return {
                "engine": "mysql",
                "host": section.get("host", "127.0.0.1"),
                "port": int(section.get("port", 3306)),
                "user": section["user"],
                "password": section.get("password", "") or "",
                "database": section.get("database") or section.get("db"),
            }
    if raw.get("user") and (raw.get("database") or raw.get("db")):
        return {
            "engine": "mysql",
            "host": raw.get("host", "127.0.0.1"),
            "port": int(raw.get("port", 3306)),
            "user": raw["user"],
            "password": raw.get("password", "") or "",
            "database": raw.get("database") or raw.get("db"),
        }
    for key in ("path", "sqlite", "db_path", "file"):
        if raw.get(key):
            return {"engine": "sqlite", "path": str(raw[key])}
    if isinstance(raw.get("data"), dict) and raw["data"].get("path"):
        return {"engine": "sqlite", "path": str(raw["data"]["path"])}
    raise SystemExit(f"[verify] 无法识别的配置格式：{path}")


class Conn:
    """薄封装：MySQL 与 SQLite 用同一套 columns()/rows() 接口。"""

    def __init__(self, conf: dict, label: str):
        self.conf = conf
        self.label = label
        if conf["engine"] == "mysql":
            try:
                import pymysql  # 延迟导入：只跑 SQLite 校验的环境不需要它
            except ImportError:
                raise SystemExit("[verify] 需要 pymysql：pip install pymysql")
            self.conn = pymysql.connect(
                host=conf["host"], port=conf["port"], user=conf["user"],
                password=conf["password"], database=conf["database"],
                charset="utf8mb4", connect_timeout=5,
                cursorclass=pymysql.cursors.DictCursor,
            )
            self.mark = "%s"
        else:
            path = conf["path"]
            if not Path(path).exists():
                raise SystemExit(f"[verify] {label} 的 SQLite 文件不存在：{path}")
            self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.conn.row_factory = sqlite3.Row
            self.mark = "?"

    def tables(self) -> set:
        if self.conf["engine"] == "mysql":
            rows = self._query(
                "SELECT table_name AS t FROM information_schema.tables "
                "WHERE table_schema=%s", (self.conf["database"],))
            return {r["t"] for r in rows}
        rows = self._query("SELECT name AS t FROM sqlite_master WHERE type='table'")
        return {r["t"] for r in rows}

    def columns(self, table: str) -> list:
        if self.conf["engine"] == "mysql":
            rows = self._query(
                "SELECT column_name AS c FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (self.conf["database"], table))
            return [r["c"] for r in rows]
        if table not in self.tables():
            return []
        return [r["name"] for r in self._query(f'PRAGMA table_info("{table}")')]

    def rows(self, table: str, cols: list, key: tuple) -> dict:
        collist = ", ".join(f"`{c}`" for c in cols)
        out = {}
        for r in self._query(f"SELECT {collist} FROM `{table}`"):
            k = tuple(r[c] for c in key)
            out[k] = tuple(_norm(r[c]) for c in cols)
        return out

    def _query(self, sql: str, args: tuple = ()):
        cur = self.conn.cursor()
        try:
            cur.execute(sql, args)
            return cur.fetchall()
        finally:
            cur.close()

    def close(self):
        self.conn.close()


def _norm(v):
    """把不同驱动返回的类型归一，避免「值相同但类型不同」被判成差异。"""
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return str(v)
    if isinstance(v, decimal.Decimal):
        return format(v.normalize(), "f")
    if isinstance(v, float):
        return repr(round(v, 6))
    return v


# --------------------------------------------------------------------------
# 比对
# --------------------------------------------------------------------------
def compare(old: Conn, new: Conn, table_map: dict, key_map: dict, ignore: set) -> list:
    old_tables, new_tables = old.tables(), new.tables()
    results = []
    for ot, nt in sorted(table_map.items()):
        item = {"old": ot, "new": nt}
        if ot not in old_tables:
            item.update(status="skip", reason="旧库无此表")
            results.append(item)
            continue
        if nt not in new_tables:
            item.update(status="missing_table", reason="新库无此表")
            results.append(item)
            continue

        key = key_map.get(ot, ("id",))
        ocols, ncols = old.columns(ot), new.columns(nt)
        if not all(c in ocols for c in key):
            item.update(status="skip", reason=f"旧表缺主键列 {key}")
            results.append(item)
            continue

        shared = [c for c in ocols if c in ncols and c not in ignore]
        if not shared:
            item.update(status="skip", reason="无共有业务列")
            results.append(item)
            continue
        use = [c for c in key if c in shared] + [c for c in shared if c not in key]

        o_rows = old.rows(ot, use, key)
        n_rows = new.rows(nt, use, key)
        common = set(o_rows) & set(n_rows)
        diff = [k for k in common if o_rows[k] != n_rows[k]]
        only_old = sorted(set(o_rows) - set(n_rows), key=str)

        item.update(
            status="ok" if not only_old and not diff else "diff",
            old_rows=len(o_rows), new_rows=len(n_rows),
            common=len(common), content_diff=len(diff), only_old=len(only_old),
            samples=[{"key": list(k),
                      "only_in_old": list(o_rows[k])} for k in only_old[:5]],
            diff_samples=[{"key": list(k),
                           "cols": [[use[i], o_rows[k][i], n_rows[k][i]]
                                    for i in range(len(use)) if o_rows[k][i] != n_rows[k][i]][:6]}
                          for k in diff[:5]],
        )
        results.append(item)
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="旧库→新库迁移校验（只读）")
    ap.add_argument("--old-config", required=True, help="旧库配置文件（JSON）")
    ap.add_argument("--new-config", required=True, help="新库配置文件（JSON）")
    ap.add_argument("--map", default="", help="追加表映射，形如 a=b,c=d")
    ap.add_argument("--ignore-cols", default="", help="追加忽略列，逗号分隔")
    ap.add_argument("--json", action="store_true", help="输出 JSON（给脚本/CI 用）")
    args = ap.parse_args(argv)

    table_map = dict(DEFAULT_MAP)
    for pair in filter(None, (p.strip() for p in args.map.split(","))):
        if "=" not in pair:
            raise SystemExit(f"[verify] --map 需要 a=b 形式，收到：{pair}")
        k, v = pair.split("=", 1)
        table_map[k.strip()] = v.strip()

    ignore = set(DEFAULT_IGNORE)
    ignore.update(c.strip() for c in args.ignore_cols.split(",") if c.strip())

    try:
        old = Conn(load_config(args.old_config), "旧库")
        new = Conn(load_config(args.new_config), "新库")
    except SystemExit:
        raise
    except Exception as exc:                                    # 连接失败
        print(f"[verify] 连接失败：{exc}", file=sys.stderr)
        return 2

    try:
        results = compare(old, new, table_map, DEFAULT_KEYS, ignore)
    except Exception as exc:
        print(f"[verify] 比对中断：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        old.close()
        new.close()

    bad = [r for r in results if r["status"] in ("diff", "missing_table")]
    if args.json:
        print(json.dumps({"ok": not bad, "tables": results}, ensure_ascii=False, indent=2))
    else:
        print("=" * 78)
        print(f"{'旧表':<24}{'新表':<26}{'状态':<14}明细")
        print("-" * 78)
        for r in results:
            if r["status"] == "ok":
                detail = f"旧{r['old_rows']}=新{r['new_rows']} 内容一致"
            elif r["status"] == "diff":
                detail = (f"旧{r['old_rows']}/新{r['new_rows']} 共有{r['common']} "
                          f"仅旧库{r['only_old']} 内容差异{r['content_diff']}")
            else:
                detail = r.get("reason", "")
            print(f"{r['old']:<24}{r['new']:<26}{r['status']:<14}{detail}")
            for s in r.get("samples") or []:
                print(f"    ! 仅旧库有 主键={s['key']} 行={str(s['only_in_old'])[:90]}")
            for s in r.get("diff_samples") or []:
                print(f"    ~ 内容不同 主键={s['key']} {s['cols']}")
        print("-" * 78)
        oks = len([r for r in results if r["status"] == "ok"])
        print(f"结论：{oks}/{len(results)} 表一致；差异表 {len(bad)} 个")
        if bad:
            print("处理建议：仅旧库有的行先确认是否落在「迁移完成 → 切流」窗口内，"
                  "再用 INSERT ... SELECT 按原主键补迁；内容差异按业务口径确认以哪边为准。")
        print("=" * 78)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
