#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DailyLog 水电费数据库入口（0.8.0 起是 ``shared.db`` 的薄封装）

0.7.2 及以前本文件（317 行）是水电费侧独有的双后端层，购物侧另有一份
``scripts/db.py`` 解决同样的问题。0.8.0 把机制合并到 ``shared.db``，
本文件只保留**水电费侧特有**的部分：

* 运行目录解析（``UL_APP_DIR`` > ``UL_ROOT`` > ``utility/``）
* 后端选择（``UL_BACKEND`` > ``db_config.json``，见 shared.config）
* 本侧的表结构声明（``REQUIRED_TABLES`` / ``ADDED_COLUMNS`` / schema 文件）
* 对外 API 名称（``get_conn`` / ``upsert_sql`` / ``_mysql_sql`` …）保持不变，
  所以 ``utility.py``、``auth_server.py``、迁移脚本、单测都不用改。

行对象模式：水电费侧继续用驱动原生行（``sqlite3.Row`` / pymysql ``DictCursor``），
``row_mode="raw"``——历史上业务代码里有 ``list(r.values())[0]`` 这类用法，
包装成通用行对象会改变行为，没有必要冒这个风险。
"""

import sys
from pathlib import Path

_SELF_DIR = Path(__file__).resolve().parent
_UTILITY_DIR = _SELF_DIR.parent          # utility/（schema 文件与 db_config 所在）
_REPO_ROOT = _UTILITY_DIR.parent         # 仓库根（shared/ 所在）
for _p in (str(_REPO_ROOT), str(_SELF_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import shared.config as shared_config  # noqa: E402
import shared.db as _db  # noqa: E402


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def resolve_app_dir():
    """运行目录解析：UL_APP_DIR > UL_ROOT > 仓库 utility/。"""
    return shared_config.utility_app_dir()


def _settings():
    return shared_config.UtilitySettings()


def get_backend():
    """后端选择：UL_BACKEND > db_config.json.backend > db_config.json.mysql.backend > sqlite。"""
    return _settings().backend


def db_config_path():
    return str(_settings().db_config_path)


def load_mysql_config():
    """读取 MySQL 连接配置（本地配置文件，不入库）。"""
    return _settings().mysql_config()


# --------------------------------------------------------------------------
# 方言与 SQL 辅助（机制在 shared.db）
# --------------------------------------------------------------------------
def _mysql_sql(sql):
    """SQLite 风格 SQL -> MySQL（字面量保护 + 全部已知改写，见 shared.db.translate_mysql）。"""
    return _db.mysql_sql(sql)


def upsert_sql(table, cols, params_count, conflict_cols, update_cols):
    """生成方言正确的 upsert 语句（SQLite ON CONFLICT / MySQL ON DUPLICATE KEY）。"""
    return _db.upsert_sql(table, cols, params_count, conflict_cols, update_cols,
                          backend=get_backend())


def now_expr():
    return _db.now_expr(get_backend())


# --------------------------------------------------------------------------
# 表结构声明（本侧独有）
# --------------------------------------------------------------------------
REQUIRED_TABLES = {
    # DailyLog 单库：水电费侧物理表统一 util_ 前缀，用户侧统一 user_ 前缀。
    "user_users", "util_families", "util_family_members",
    "util_bills_water", "util_bills_electric", "util_bills_gas",
    # 0.8.7：api_tokens 已下线（全站统一 MCP API Key），不再作为必需表。
    # user_settings 属用户域（由 dailylog-auth 建表），业务账号通常是只读，
    # 列进必需表会因「看不到表」误判为缺表而触发建表（DDL 无权限）。

    # 0.6.0：阶梯分档子表。加入必需表清单后，旧库首次连接就会补建，
    # 否则老库升级后 add_bill 写分档会直接撞 "no such table: bill_tiers"。
    "util_bill_tiers",
}

# 0.6.0 新增列（旧库补列用；只增不删，绝不改已有列）
ADDED_COLUMNS = {
    "base_amount": "REAL",
    "surcharge_amount": "REAL",
    "billing_mode": "TEXT",
}


def schema_file_path():
    """返回仓库内 schema 文件（MySQL: db/schema.mysql.sql；SQLite: db/schema.sql）。"""
    name = "db/schema.mysql.sql" if get_backend() == "mysql" else "db/schema.sql"
    return _UTILITY_DIR / name


def _schema_spec():
    st = _settings()

    def _cache_key(backend):
        if backend == "mysql":
            try:
                cfg = st.mysql_config()
                return f"mysql:{cfg['host']}:{cfg['port']}/{cfg['database']}"
            except Exception:
                return "mysql:unknown"
        return f"sqlite:{st.db_path}"

    return _db.SchemaSpec(REQUIRED_TABLES, ADDED_COLUMNS, lambda backend: schema_file_path(),
                          _cache_key)


def ensure_added_columns(conn):
    """给三张 bills 表补齐 0.6.0 新增列（幂等）。"""
    return _db.ensure_added_columns(conn, [t for t in REQUIRED_TABLES if "_bills_" in t],
                                    ADDED_COLUMNS, get_backend())


def ensure_schema(conn):
    """幂等建表：检测核心表缺失后执行 schema 文件（均为 CREATE TABLE IF NOT EXISTS）。"""
    return _db.ensure_schema(conn, _schema_spec(), get_backend())


# --------------------------------------------------------------------------
# 连接
# --------------------------------------------------------------------------
def get_conn():
    """返回统一连接对象（sqlite3 Row / pymysql DictCursor，均支持 row['col']）。"""
    backend = get_backend()
    if backend == "mysql":
        return _db.connect("mysql", mysql_kwargs=load_mysql_config(), row_mode="raw",
                           schema_hook=ensure_schema)
    st = _settings()
    return _db.connect("sqlite", sqlite_path=st.db_path, row_mode="raw",
                       sqlite_pragmas=True, schema_hook=ensure_schema)


# 兼容：历史上直接 ``from db_backend import _Conn`` 的写法很少，但保留别名更安全
_Conn = _db.Conn


def _split_statements(sql):
    """按分号拆分多语句（跳过空行与 -- 注释行；本项目 schema 无存储过程/触发器）。"""
    parts, cur = [], []
    for line in sql.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        cur.append(line)
        if line.rstrip().endswith(";"):
            parts.append("\n".join(cur))
            cur = []
    if cur:
        parts.append("\n".join(cur))
    return [p.strip() for p in parts if p.strip()]
