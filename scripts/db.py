#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ShoppingLog 数据库入口（0.8.0 起是 ``shared.db`` 的薄封装）

0.7.2 及以前本文件自己实现了 343 行双后端兼容层（方言翻译、``CompatRow``、
MySQL 的 ``sqlite_master`` / ``PRAGMA table_info`` / ``CREATE INDEX IF NOT EXISTS``
改写……）。这些能力现在合并到 ``shared.db``，与水电费侧共用一份：

* 方言翻译 :func:`shared.db.translate_mysql`（含字符串字面量保护）
* 连接与行对象 :class:`shared.db.Conn` / :class:`shared.db.Cursor`
* upsert / now_expr / 事务上下文

本文件只保留**购物侧的配置解析**（config.local.json 的 db 段 + SHOPLOG_* 环境变量），
对上层暴露的仍是原来的 ``connect()``，所有调用方（server / shop / migrate /
sync_site / recalc_health）无需改动。

后端选择优先级（与 0.7.2 完全一致）：
  1. 环境变量 SHOPLOG_DB_ENGINE
  2. config.local.json 的 db.engine
  3. 默认 sqlite
"""

import json
import sys
from pathlib import Path

_SELF_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SELF_DIR.parent
for _p in (str(_REPO_ROOT), str(_SELF_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import shared.config as shared_config  # noqa: E402
from shared.db import (  # noqa: E402,F401
    CompatRow, Cursor, Conn, transaction, translate_mysql, mysql_sql, upsert_sql, now_expr,
)

ROOT = shared_config.shopping_root()
CONFIG_FILE = ROOT / "config.local.json"


def load_db_config():
    """返回 (engine, cfg_dict)。engine 为 'sqlite' 或 'mysql'。"""
    st = shared_config.ShoppingSettings(ROOT)
    return st.engine, dict(st.db_cfg)


def mysql_kwargs(db_cfg=None):
    """从配置/环境变量组装 pymysql.connect 关键字（缺省不填，让 pymysql 默认）。

    ``db_cfg`` 参数为兼容旧调用方保留：配置统一由 shared.config 读取，
    传进来的 dict 不再被信任（避免「调用方自己解析的配置」与统一视图不一致）。
    """
    return shared_config.ShoppingSettings(ROOT).mysql_kwargs()


def connect():
    """建立连接：engine/参数全部来自 shared.config 的统一视图。"""
    st = shared_config.ShoppingSettings(ROOT)
    if st.engine == "mysql":
        return Conn("mysql", mysql_kwargs=st.mysql_kwargs(), row_mode="wrap")
    return Conn("sqlite", sqlite_path=st.db_path, row_mode="wrap")


if __name__ == "__main__":
    engine, cfg = load_db_config()
    print(f"engine={engine}")
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
