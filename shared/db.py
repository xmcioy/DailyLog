#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一数据库层（0.8.0）

合并前的状况
------------
两个子系统各自实现了一套「SQLite 写 SQL、MySQL 自动翻译」的兼容层：

* ``scripts/db.py``（343 行）：面向购物侧，SQL 翻译覆盖 ``sqlite_master`` /
  ``sqlite_sequence`` / ``CREATE INDEX IF NOT EXISTS`` / ``PRAGMA table_info`` /
  ``date('now', ?)`` 等，行对象包装成 ``CompatRow``。
* ``utility/scripts/db_backend.py``（317 行）：面向水电费侧，多了**字符串字面量
  保护**（`?`→`%s` 不许误伤 `LIKE '%?%'`）、``usage`` 保留字加反引号、
  幂等建表 / 补列、``upsert_sql()`` 方言生成。

两边是同一个问题的两份答案，改一处方言就要改两处，且都踩过「不报错、结果不对」
的静默错误。本模块以 ``db_backend.py`` 的成熟实现为基础，把购物侧多出来的
方言与行对象能力合并进来，形成**一份**实现：

* :func:`translate_mysql` —— 双方言翻译（字面量保护 + 全部已知改写）
* :func:`mysql_sql`      —— 单参数版（兼容 ``db_backend._mysql_sql`` 的调用习惯）
* :func:`upsert_sql` / :func:`now_expr`
* :class:`Conn` / :class:`Cursor` / :class:`CompatRow` —— 统一连接与行对象
* :func:`ensure_schema`  —— 幂等建表 / 补列（由调用方给 ``SchemaSpec`` 描述）

``row_mode``
------------
购物侧历史上把行包装成 ``CompatRow``（同时支持 ``row["col"]`` 与 ``row[0]``），
水电费侧历史上直接用 ``sqlite3.Row`` / ``pymysql`` 的 ``DictCursor`` 行。
两者都能 ``row["col"]``，但内部代码里存在 ``list(r.values())[0]`` 之类的用法，
为了让**改造前后字节级行为一致**，连接对象提供 ``row_mode``：

* ``"wrap"``（购物侧沿用）：统一包装成 ``CompatRow``
* ``"raw"``（水电费侧沿用）：原样返回驱动给的行对象

同一个实现、一个开关，而不是两套代码。
"""

import os
import re
import sqlite3
from pathlib import Path


# --------------------------------------------------------------------------
# 行对象（兼容 sqlite3.Row）
# --------------------------------------------------------------------------
class CompatRow:
    """同时支持按列名/下标访问与 keys()/values()/迭代，行为对齐 sqlite3.Row。"""

    __slots__ = ("_keys", "_vals")

    def __init__(self, keys, values):
        self._keys = tuple(keys)
        self._vals = tuple(values)

    def keys(self):
        return self._keys

    def values(self):
        return self._vals

    def items(self):
        return tuple(zip(self._keys, self._vals))

    def __iter__(self):
        return iter(self._vals)

    def __len__(self):
        return len(self._vals)

    def __getitem__(self, k):
        if isinstance(k, int):
            return self._vals[k]
        try:
            return self._vals[self._keys.index(k)]
        except ValueError:
            raise KeyError(k)

    def __contains__(self, k):
        return k in self._keys

    def get(self, k, default=None):
        try:
            return self[k]
        except KeyError:
            return default

    def __eq__(self, other):
        if isinstance(other, CompatRow):
            return self._keys == other._keys and self._vals == other._vals
        return NotImplemented

    def __repr__(self):
        return f"CompatRow({dict(zip(self._keys, self._vals))!r})"


# --------------------------------------------------------------------------
# 游标包装
# --------------------------------------------------------------------------
class Cursor:
    """包装驱动的游标，统一成 sqlite3.Cursor 常用面。"""

    def __init__(self, raw_cur, keys=None):
        self._cur = raw_cur
        self._keys = keys or ([d[0] for d in (raw_cur.description or [])]
                              if raw_cur.description else [])

    def fetchone(self):
        r = self._cur.fetchone()
        if r is None:
            return None
        if isinstance(r, dict):
            return CompatRow(r.keys(), r.values())
        return CompatRow(self._keys, r)

    def fetchall(self):
        rows = self._cur.fetchall()
        if not rows:
            return []
        if isinstance(rows[0], dict):
            return [CompatRow(r.keys(), r.values()) for r in rows]
        return [CompatRow(self._keys, r) for r in rows]

    @property
    def lastrowid(self):
        return getattr(self._cur, "lastrowid", None)

    @property
    def rowcount(self):
        return getattr(self._cur, "rowcount", -1)

    @property
    def description(self):
        return self._cur.description

    def close(self):
        try:
            self._cur.close()
        except Exception:
            pass

    def __iter__(self):
        return iter(self.fetchall())


class _NoopCursor:
    """空游标（MySQL 下「索引已存在」这类无需执行的分支用）。"""

    description = [("_noop",)]

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def close(self):
        pass

    lastrowid = None
    rowcount = 0


# --------------------------------------------------------------------------
# SQLite SQL -> MySQL 方言
# --------------------------------------------------------------------------
_DATE_NOW_RE = re.compile(r"date\('now'\s*,\s*\?\)", re.I)
_DATETIME_NOW_RE = re.compile(r"\bdatetime\(['\"]now['\"],\s*['\"]localtime['\"]\)", re.I)
_OR_IGNORE_RE = re.compile(r"INSERT\s+OR\s+IGNORE\s+INTO", re.I)
_CONFLICT_RE = re.compile(
    r"ON\s+CONFLICT\s*\(\s*(\w+)\s*\)\s*DO\s+UPDATE\s+SET\s+(\w+)\s*=\s*excluded\.(\w+)", re.I)
_AUTOINCR_RE = re.compile(r"\bAUTOINCREMENT\b", re.I)
_SQLITE_MASTER_RE = re.compile(
    r"SELECT\s+1\s+FROM\s+sqlite_master\s+WHERE\s+type\s*=\s*'table'\s+AND\s+name\s*=\s*'(\w+)'", re.I)
_SQLITE_SEQ_RE = re.compile(r"DELETE\s+FROM\s+sqlite_sequence\s+WHERE\s+name\s*=\s*'(\w+)'", re.I)
_LAST_ROWID_RE = re.compile(r"\blast_insert_rowid\(\)", re.I)
_USAGE_RE = re.compile(r"(?<!`)\busage\b(?!`)", re.I)
_INTERVAL_PARAM_RE = re.compile(r"^-?(\d+)\s+days?$")


def _stash_literals(sql):
    """把字符串字面量摘出来占位，返回 (sql, restore_fn)。

    不先摘字面量就做全局替换会制造「不报错、结果不对」的静默错误：``LIKE '%?%'``
    会变成 ``'%%s%'``，``'usage_report'`` 会被塞进反引号，匹配语义直接错。
    """
    literals = []

    def _stash(m):
        literals.append(m.group(0))
        return "\x00LIT%d\x00" % (len(literals) - 1)

    stashed = re.sub(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"", _stash, sql)
    return stashed, lambda s: re.sub(r"\x00LIT(\d+)\x00",
                                     lambda m: literals[int(m.group(1))], s)


def translate_mysql(sql, params=None):
    """SQLite 风格 SQL -> MySQL；返回 ``(sql, params)``。

    改动清单（每一条都是历史上真实踩过的坑）：

    * ``sqlite_master`` 存在性检查 → ``information_schema.tables``
    * ``DELETE FROM sqlite_sequence`` → ``ALTER TABLE x AUTO_INCREMENT = 1``
    * ``datetime('now','localtime')`` → ``NOW()``；``date('now', ?)`` → ``DATE_SUB(CURDATE(), INTERVAL %s DAY)``
    * ``INSERT OR IGNORE`` → ``INSERT IGNORE``
    * ``ON CONFLICT(c) DO UPDATE SET x=excluded.x`` → ``ON DUPLICATE KEY UPDATE x=VALUES(x)``
    * ``AUTOINCREMENT`` → ``AUTO_INCREMENT``；``last_insert_rowid()`` → ``LAST_INSERT_ID()``
    * ``usage`` 列名加反引号（MySQL 保留字）
    * ``?`` → ``%s``（字面量内的 ``?`` 不动）
    """
    sql = _SQLITE_MASTER_RE.sub(
        r"SELECT 1 FROM information_schema.tables WHERE table_schema = DATABASE() "
        r"AND table_name = '\1'", sql)
    sql = _SQLITE_SEQ_RE.sub(r"ALTER TABLE \1 AUTO_INCREMENT = 1", sql)
    sql = _DATETIME_NOW_RE.sub("NOW()", sql)
    sql = _DATE_NOW_RE.sub("DATE_SUB(CURDATE(), INTERVAL %s DAY)", sql)
    sql = _OR_IGNORE_RE.sub("INSERT IGNORE INTO", sql)
    sql = _CONFLICT_RE.sub(
        lambda m: f"ON DUPLICATE KEY UPDATE {m.group(2)} = VALUES({m.group(3)})", sql)

    sql, restore = _stash_literals(sql)
    sql = _AUTOINCR_RE.sub("AUTO_INCREMENT", sql)
    sql = sql.replace("?", "%s")
    sql = _LAST_ROWID_RE.sub("LAST_INSERT_ID()", sql)
    sql = _USAGE_RE.sub("`usage`", sql)
    sql = restore(sql)

    new_params = []
    for p in (params or ()):
        # date('now', '-7 days') 的参数要转成纯数字，才能匹配 INTERVAL %s DAY
        if isinstance(p, str):
            m = _INTERVAL_PARAM_RE.match(p.strip())
            if m:
                new_params.append(int(m.group(1)))
                continue
        new_params.append(p)
    return sql, (tuple(new_params) if isinstance(params, (list, tuple)) else params)


def mysql_sql(sql):
    """单参数方言翻译（兼容 ``db_backend._mysql_sql`` 的用法与单元测试）。"""
    return translate_mysql(sql, ())[0]


def upsert_sql(table, cols, params_count, conflict_cols, update_cols, backend="sqlite"):
    """生成方言正确的 upsert 语句（SQLite ON CONFLICT / MySQL ON DUPLICATE KEY）。"""
    ph = "%s" if backend == "mysql" else "?"
    placeholders = ", ".join(ph for _ in range(params_count))
    col_list = ", ".join(cols)
    conflict = ", ".join(conflict_cols)
    if backend == "mysql":
        upd = ", ".join(f"{c}=VALUES({c})" for c in update_cols)
        return (f"INSERT INTO {table}({col_list}) VALUES ({placeholders}) "
                f"ON DUPLICATE KEY UPDATE {upd}")
    upd = ", ".join(f"{c}=excluded.{c}" for c in update_cols)
    return (f"INSERT INTO {table}({col_list}) VALUES ({placeholders}) "
            f"ON CONFLICT({conflict}) DO UPDATE SET {upd}")


def now_expr(backend="sqlite"):
    return "datetime('now','localtime')" if backend == "sqlite" else "NOW()"


# --------------------------------------------------------------------------
# 统一连接
# --------------------------------------------------------------------------
_CREATE_INDEX_RE = re.compile(
    r"CREATE\s+(UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+(\w+)\s+ON\s+(\w+)\s*\(([^)]+)\)", re.I)
_PRAGMA_TABLE_INFO_RE = re.compile(r"\s*PRAGMA\s+table_info\((\w+)\)\s*", re.I)


class Conn:
    """统一连接对象：SQLite 直连、MySQL 经 pymysql，接口对齐 sqlite3.Connection。"""

    def __init__(self, backend, sqlite_path=None, mysql_kwargs=None,
                 row_mode="wrap", sqlite_pragmas=False, schema_hook=None):
        self.backend = backend if backend in ("sqlite", "mysql") else "sqlite"
        self.row_mode = row_mode
        self._wrap = row_mode != "raw"
        if self.backend == "mysql":
            import pymysql
            kw = dict(mysql_kwargs or {})
            # 行对象契约（见模块头）：raw 模式下业务代码直接 ``row['col']`` /
            # ``list(row.values())[0]``，所以 MySQL 连接必须是 DictCursor。
            # 0.8.0 抽公共层时漏设了这个参数，连接退化成元组游标，
            # 生产表现是 ``TypeError: tuple indices must be integers``，
            # 接口 500、页面明细全空。SQLite 侧因 row_factory=sqlite3.Row
            # 天然支持列名，单测覆盖不到，属重构回归。
            kw.setdefault("cursorclass", pymysql.cursors.DictCursor)
            self._conn = pymysql.connect(**kw)
        else:
            db = str(sqlite_path or "shopping.db")
            Path(db).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(db)
            self._conn.row_factory = sqlite3.Row
            if sqlite_pragmas:
                # PRAGMA 是「连接级」开关，运行时连接必须逐个开启，否则 schema 里的
                # 外键声明形同虚设；WAL 让读写不互相阻塞，缓解 database is locked。
                self._conn.execute("PRAGMA foreign_keys = ON")
                try:
                    self._conn.execute("PRAGMA journal_mode = WAL")
                except sqlite3.Error:
                    pass
        if schema_hook is not None:
            schema_hook(self)
            if self.backend == "sqlite":
                self._conn.commit()

    # ---- 执行 ----
    def execute(self, sql, params=None):
        params = params or ()
        if self.backend != "mysql":
            cur = self._conn.execute(sql, params)
            return Cursor(cur) if self._wrap else cur
        return self._execute_mysql(sql, params)

    def _execute_mysql(self, sql, params):
        # executescript 按 ";" 切分后语句可能带前导 "--" 注释；
        # 匹配前先剥掉，否则 CREATE INDEX / PRAGMA 会漏匹配直发 MySQL 报 1064。
        probe = "\n".join(l for l in sql.splitlines()
                          if not l.strip().startswith("--")).strip()
        probe = probe.rstrip(";").strip()

        m = _CREATE_INDEX_RE.match(probe)
        if m:
            unique, idx_name, table, cols = m.groups()
            cur = self._conn.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = %s AND index_name = %s",
                (table, idx_name),
            )
            # 游标可能是 DictCursor（dict）也可能是元组，取首列用 _first_value 兼容
            exists = (_first_value(cur.fetchone()) or 0) > 0
            cur.close()
            if exists:
                return Cursor(_NoopCursor()) if self._wrap else _NoopCursor()
            cur = self._conn.cursor()
            cur.execute(f"CREATE {unique or ''}INDEX {idx_name} ON {table} ({cols})")
            self._conn.commit()
            return Cursor(cur) if self._wrap else cur

        pm = _PRAGMA_TABLE_INFO_RE.fullmatch(probe)
        if pm:
            cur = self._conn.cursor()
            cur.execute(
                "SELECT ordinal_position - 1 AS cid, column_name AS name, "
                "data_type AS type, CASE WHEN is_nullable = 'NO' THEN 1 ELSE 0 END AS notnull, "
                "column_default AS dflt_value, 0 AS pk "
                "FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = %s "
                "ORDER BY ordinal_position",
                (pm.group(1),),
            )
            wrapped = Cursor(cur) if self._wrap else cur
            self._conn.commit()
            return wrapped

        sql2, params2 = translate_mysql(sql, params)
        cur = self._conn.cursor()
        # 空参数必须传 None：pymysql 收到 () / [] 仍会做 % 格式化，
        # 而 schema/mysql 里 DATE_FORMAT('%Y-%m') 这类字面量会直接报
        # "not enough arguments for format string"。
        if params2 is None or len(params2) == 0:
            cur.execute(sql2)
        else:
            cur.execute(sql2, params2)
        return Cursor(cur) if self._wrap else cur

    def executescript(self, sql):
        if self.backend != "mysql":
            self._conn.executescript(sql)
            return
        for stmt in re.split(r";", sql):
            stmt = stmt.strip()
            if stmt:
                self.execute(stmt)
        self.commit()

    # ---- 事务 ----
    def commit(self):
        self._conn.commit()

    def rollback(self):
        try:
            self._conn.rollback()
        except Exception:
            pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.rollback()
        self.close()
        return False

    @property
    def raw(self):
        return self._conn


def connect(backend="sqlite", sqlite_path=None, mysql_kwargs=None,
            row_mode="wrap", sqlite_pragmas=False, schema_hook=None):
    """连接工厂（双后端唯一的建连入口）。"""
    return Conn(backend, sqlite_path=sqlite_path, mysql_kwargs=mysql_kwargs,
                row_mode=row_mode, sqlite_pragmas=sqlite_pragmas,
                schema_hook=schema_hook)


class transaction:
    """事务上下文管理器：正常提交、异常回滚、无论如何都关连接。"""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                self.conn.rollback()
            else:
                self.conn.commit()
        finally:
            self.conn.close()
        return False


# --------------------------------------------------------------------------
# 幂等建表 / 补列（SchemaSpec 由调用方描述，机制只有一份）
# --------------------------------------------------------------------------
class SchemaSpec:
    """一个子系统的表结构声明。

    * ``required_tables``：缺任意一张就执行 schema 文件
    * ``added_columns``：旧库需要幂等补上的列（只增不删、绝不改已有列）
    * ``schema_file(backend)``：schema 文件定位
    * ``cache_key(backend)``：进程内「表已就绪」缓存的键（不同库不能共用结论）
    """

    def __init__(self, required_tables, added_columns, schema_file, cache_key):
        self.required_tables = tuple(required_tables)
        self.added_columns = dict(added_columns or {})
        self.schema_file = schema_file
        self.cache_key = cache_key


_SCHEMA_OK = set()


def _first_value(row):
    """取一行第一列（兼容 CompatRow / dict / sqlite3.Row / 元组）。"""
    if hasattr(row, "values"):
        vals = list(row.values())
        return vals[0] if vals else None
    try:
        return row[0]
    except Exception:
        return None


def table_columns(conn, table, backend="sqlite"):
    """返回表当前列名集合（SQLite: PRAGMA；MySQL: SHOW COLUMNS）。"""
    if backend == "mysql":
        rows = conn.execute(f"SHOW COLUMNS FROM {table}").fetchall()
        return {_first_value(r) for r in rows}
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    out = set()
    for r in rows:
        try:
            out.add(r["name"])
        except Exception:
            out.add(r[1])
    return out


def ensure_added_columns(conn, tables, added_columns, backend="sqlite"):
    """给已存在的表补齐新增列（幂等）。

    schema 是 ``CREATE TABLE IF NOT EXISTS``，对已存在的表不生效，所以旧库必须
    先 ``ALTER TABLE`` 才能写新列。与 db/migrations 的迁移脚本双重保障：迁移脚本
    负责「显式、可审计的一次性升级」，这里负责「兜底自愈」。
    """
    for table in tables:
        try:
            cols = table_columns(conn, table, backend)
        except Exception:
            continue  # 表不存在时交给 schema 脚本创建
        for col, coltype in added_columns.items():
            if col in cols:
                continue
            if backend == "mysql":
                ddl = f"ALTER TABLE {table} ADD COLUMN {col} DOUBLE NULL"
            else:
                ddl = f"ALTER TABLE {table} ADD COLUMN {col} {coltype}"
            conn.execute(ddl)
    conn.commit()


def ensure_schema(conn, spec, backend="sqlite"):
    """幂等建表 + 补列（检测结果按「后端 + 库」缓存到进程内）。"""
    key = spec.cache_key(backend)
    if key in _SCHEMA_OK:
        return
    if backend == "mysql":
        # SHOW TABLES 第一列就是表名（列名随库名变化，只能按位置取）
        tables = {_first_value(r) for r in conn.execute("SHOW TABLES").fetchall()}
    else:
        cur = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        tables = {r[0] for r in cur.fetchall()}
    if set(spec.required_tables).issubset(tables):
        if spec.added_columns:
            ensure_added_columns(conn, _bills_like_tables(spec), spec.added_columns, backend)
        _SCHEMA_OK.add(key)
        return
    schema = Path(spec.schema_file(backend))
    if not schema.exists():
        raise FileNotFoundError(f"schema file not found: {schema}")
    conn.executescript(schema.read_text(encoding="utf-8"))
    if spec.added_columns:
        ensure_added_columns(conn, _bills_like_tables(spec), spec.added_columns, backend)
    _SCHEMA_OK.add(key)


def _bills_like_tables(spec):
    """需要补列的表：只对包含在 required_tables 里的表补（水电费是 bills_*）。"""
    return [t for t in spec.required_tables if t.startswith("bills_")]


def reset_schema_cache():
    """测试用：清空「表已就绪」缓存。"""
    _SCHEMA_OK.clear()
