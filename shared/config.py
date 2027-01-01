#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一配置层（0.8.0）

背景
----
0.7.x 之前三处配置各自读文件，读法还都不一样：

* ``scripts/server.py``        → ``<SHOPLOG_ROOT>/config.local.json``（db 段 + internal_auth_token）
* ``utility/scripts/db_backend``→ ``<UL_APP_DIR>/db_config.json``
* ``utility/scripts/unified_auth``→ ``<UL_APP_DIR>/auth_config.json``（嵌套 shoplog.* 与顶层两套写法）

同一份「库在哪、对端地址是什么、共享密钥是什么」被三处各解析一遍，
配置字段一改就要改三处（0.7.0 就出现过 ``auth_base`` / ``shoplog.base`` 两份写法并存）。

本模块把它们收敛成一个入口：``load_settings()`` 返回一个 ``Settings``，
其中 ``settings.shopping`` / ``settings.utility`` 分别对应两个子系统的配置视图。
**文件格式与优先级完全保持原样**，只是读的地方从三处变成一处。

约定
----
* 所有环境变量覆盖逻辑都放在这里，业务代码不再直接读 ``os.environ`` 里的配置项。
* 文件解析失败一律降级为空 dict（与原实现一致），绝不能因为配置读不出来就崩服务。
* 环境变量优先于配置文件——这是 0.7.x 既有行为，部署脚本靠它做临时端口验证。
"""

import json
import os
from functools import cached_property
from pathlib import Path

# 仓库根（源码根，不是运行目录）：shared/ 的上一级
REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def read_json(path):
    """读 JSON 配置文件；不存在 / 解析失败返回空 dict（与原实现同样兜底）。"""
    try:
        p = Path(path)
        if not p.exists():
            return {}
    except OSError:
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def env_str(*names, default=""):
    """按顺序取第一个非空环境变量（strip 后非空才算）。"""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return default


def env_int(*names, default):
    v = env_str(*names)
    if not v:
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# 购物侧（dailylog-shop）
# --------------------------------------------------------------------------
def shopping_root():
    """运行目录：SHOPLOG_ROOT > 仓库根。数据、配置、图片都在这里。"""
    return Path(env_str("DAILYLOG_ROOT", "SHOPLOG_ROOT", default=str(REPO_ROOT)))


class ShoppingSettings:
    """购物侧（dailylog-shop）配置视图（config.local.json + 环境变量覆盖）。"""

    def __init__(self, root=None):
        self.root = Path(root) if root else shopping_root()

    # ---- 配置文件（按 root 定位，读失败降级为空） ----
    @property
    def config_path(self):
        return self.root / "config.local.json"

    @cached_property
    def raw(self):
        return read_json(self.config_path)

    @cached_property
    def db_cfg(self):
        cfg = self.raw.get("db")
        return cfg if isinstance(cfg, dict) else {}

    @cached_property
    def engine(self):
        """sqlite / mysql。优先级：SHOPLOG_DB_ENGINE > db.engine > sqlite。"""
        engine = env_str("DAILYLOG_DB_ENGINE", "SHOPLOG_DB_ENGINE",
                         default=str(self.db_cfg.get("engine") or "sqlite")).lower()
        return engine if engine in ("sqlite", "mysql") else "sqlite"

    def mysql_kwargs(self):
        """pymysql.connect 关键字（环境变量 > 配置文件 > 默认值）。"""
        env_map = {
            "host": "DAILYLOG_DB_HOST",
            "port": "DAILYLOG_DB_PORT",
            "user": "DAILYLOG_DB_USER",
            "password": "DAILYLOG_DB_PASSWORD",
            "database": "DAILYLOG_DB_DATABASE",
            "charset": "DAILYLOG_DB_CHARSET",
        }

        def pick(key, default=None):
            v = os.environ.get(env_map[key])
            if v is not None:
                return v
            return self.db_cfg.get(key, default)

        kwargs = {
            "host": pick("host", "127.0.0.1"),
            "user": pick("user", "root"),
            "password": pick("password", ""),
            "database": pick("database", "dailylog"),
            "charset": pick("charset", "utf8mb4"),
            "autocommit": False,
        }
        try:
            kwargs["port"] = int(pick("port", 3306))
        except (TypeError, ValueError):
            kwargs["port"] = 3306
        return {k: v for k, v in kwargs.items() if v is not None}

    @cached_property
    def internal_token(self):
        """回环互通共享密钥：SHOPLOG_INTERNAL_TOKEN > internal_auth_token。未配置=通道关闭。"""
        return env_str("DAILYLOG_INTERNAL_TOKEN", "SHOPLOG_INTERNAL_TOKEN",
                       default=str(self.raw.get("internal_auth_token") or "").strip())

    @property
    def data_dir(self):
        return self.root / "data"

    @property
    def db_path(self):
        """SQLite 库文件（db.path 可覆盖）；MySQL 后端下仅作占位。"""
        return Path(str(self.db_cfg.get("path") or (self.data_dir / "shopping.db")))


# --------------------------------------------------------------------------
# 水电费侧（dailylog-util）
# --------------------------------------------------------------------------
def utility_app_dir():
    """运行目录：DAILYLOG_UTIL_DIR > UL_APP_DIR > UL_ROOT > 仓库 utility/。"""
    env = env_str("DAILYLOG_UTIL_DIR", "UL_APP_DIR", "UL_ROOT")
    return Path(env) if env else (REPO_ROOT / "utility")


class UtilitySettings:
    """水电费侧（dailylog-util）配置视图（db_config.json + auth_config.json + 环境变量覆盖）。"""

    def __init__(self, app_dir=None):
        self.app_dir = Path(app_dir) if app_dir else utility_app_dir()

    # ---- 文件定位 ----
    @property
    def db_config_path(self):
        return Path(env_str("DAILYLOG_UTIL_DB_CONFIG", "UL_DB_CONFIG",
                            default=str(self.app_dir / "db_config.json")))

    @property
    def auth_config_path(self):
        return Path(env_str("DAILYLOG_UTIL_AUTH_CONFIG", "UL_AUTH_CONFIG",
                            default=str(self.app_dir / "auth_config.json")))

    @cached_property
    def db_raw(self):
        return read_json(self.db_config_path)

    @cached_property
    def auth_raw(self):
        return read_json(self.auth_config_path)

    # ---- 数据库 ----
    @cached_property
    def backend(self):
        """DAILYLOG_UTIL_BACKEND > UL_BACKEND > db_config.backend > ... > sqlite。"""
        env = env_str("DAILYLOG_UTIL_BACKEND", "UL_BACKEND").lower()
        if env in ("sqlite", "mysql"):
            return env
        raw = self.db_raw.get("backend")
        if raw in (None, ""):
            mysql = self.db_raw.get("mysql")
            raw = (mysql or {}).get("backend", "") if isinstance(mysql, dict) else ""
        b = str(raw).strip().lower()
        return b if b in ("sqlite", "mysql") else "sqlite"

    def mysql_config(self):
        """MySQL 连接配置（缺文件时抛 FileNotFoundError，沿用原实现的提示文案）。"""
        if not self.db_config_path.exists():
            raise FileNotFoundError(
                f"MySQL backend requires config file: {self.db_config_path} "
                "(copy from db_config.example.json and fill in)")
        mysql = self.db_raw.get("mysql", self.db_raw)
        return {
            "host": mysql.get("host", "127.0.0.1"),
            "port": int(mysql.get("port", 3306)),
            "user": mysql["user"],
            "password": mysql["password"],
            "database": mysql.get("database", "dailylog"),
            "charset": mysql.get("charset", "utf8mb4"),
        }

    @property
    def db_path(self):
        return Path(env_str("DAILYLOG_UTIL_DB", "UL_DB",
                            default=str(self.app_dir / "data" / "utility.db")))

    # ---- 与主站互通 ----
    @cached_property
    def shoplog_base(self):
        """用户体系 API 根地址：DAILYLOG_AUTH_BASE > UL_SHOPLOG_AUTH_BASE >
        auth_config.shoplog.base > auth_config.auth_base > 默认 8786（dailylog-auth）。"""
        v = env_str("DAILYLOG_AUTH_BASE", "UL_SHOPLOG_AUTH_BASE")
        if v:
            return v.rstrip("/")
        nested = self.auth_raw.get("shoplog")
        cfg = nested if isinstance(nested, dict) else {}
        v = str(cfg.get("base") or self.auth_raw.get("auth_base") or "").strip()
        return (v or "http://127.0.0.1:8786").rstrip("/")

    @cached_property
    def internal_token(self):
        """回环共享密钥：DAILYLOG_INTERNAL_TOKEN > UL_INTERNAL_AUTH_TOKEN > 配置文件。"""
        v = env_str("DAILYLOG_INTERNAL_TOKEN", "UL_INTERNAL_AUTH_TOKEN")
        if v:
            return v
        nested = self.auth_raw.get("shoplog")
        cfg = nested if isinstance(nested, dict) else {}
        return str(cfg.get("internal_token") or self.auth_raw.get("internal_token") or "").strip()

    @cached_property
    def public_prefix(self):
        return (env_str("UL_PUBLIC_PREFIX", default="/utility") or "/utility").rstrip("/") or "/utility"

    @cached_property
    def auth_port(self):
        return env_int("UL_AUTH_PORT", default=8099)


# --------------------------------------------------------------------------
# 统一入口
# --------------------------------------------------------------------------
class Settings:
    """两个子系统的配置视图，一次构造、按需惰性读取。"""

    def __init__(self, shopping_root_=None, utility_app_dir_=None):
        self.shopping = ShoppingSettings(shopping_root_)
        self.utility = UtilitySettings(utility_app_dir_)

    def describe(self):
        """给 status / 诊断脚本用的一行摘要（不含任何凭据）。"""
        return {
            "shopping": {
                "root": str(self.shopping.root),
                "engine": self.shopping.engine,
                "config": str(self.shopping.config_path),
                "internal_channel": bool(self.shopping.internal_token),
            },
            "utility": {
                "app_dir": str(self.utility.app_dir),
                "backend": self.utility.backend,
                "db_config": str(self.utility.db_config_path),
                "auth_config": str(self.utility.auth_config_path),
                "shoplog_base": self.utility.shoplog_base,
                "internal_channel": bool(self.utility.internal_token),
            },
        }


def load_settings(shopping_root_=None, utility_app_dir_=None):
    """唯一配置入口：每次调用读一份新的视图（配置文件很小，且需要跟环境变量保持一致）。"""
    return Settings(shopping_root_, utility_app_dir_)
