#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DailyLog 公共层（原 ShoppingLog / UtilityLog 合并后的公共实现）

三个子系统跑在各自进程里（见 docs/ARCHITECTURE.md「为什么保留多进程」），
但**重复实现只留一份**：

===================  =========================================================
模块                 职责
===================  =========================================================
``shared.config``    三份配置文件 + 环境变量覆盖 → 一个 Settings
``shared.auth``      密码哈希/校验、会话 token、Cookie、apikey、内部通道守卫
``shared.http``      JSON/错误响应、路由分发表、静态文件服务（HEAD 正确）
``shared.db``        mysql/sqlite 双后端连接、方言翻译、upsert、幂等建表
``shared.mcp_core``  MCP 的 JSON-RPC 2.0 协议层（工具由调用方注册）
===================  =========================================================

导入方式：仓库根加入 sys.path 后 ``import shared.auth``。各入口脚本都在
``Path(__file__).resolve().parent.parent`` 处插入仓库根（见各脚本顶部）。
"""

import os as _os

# --------------------------------------------------------------------------
# 环境变量别名归一化（DailyLog 统一命名）
#
# 0.9.0 起对外配置统一用 ``DAILYLOG_*``；``SHOPLOG_*``（购物时代）与 ``UL_*``
# （水电费时代）保留为兼容别名。映射在此处双向补齐：任一侧有值，另一侧为空时
# 自动写入，因此老部署脚本/老配置文件不改也能跑，新脚本只写新名即可。
#
# 这一步必须发生在任何模块读环境变量之前，所以放在包初始化里。
# --------------------------------------------------------------------------
ENV_ALIASES = {
    # 运行目录 / 源码目录
    "SHOPLOG_ROOT": "DAILYLOG_ROOT",
    "SHOPLOG_SRC": "DAILYLOG_SRC",
    "SHOPLOG_APP": "DAILYLOG_APP",
    "SHOPLOG_CWD": "DAILYLOG_CWD",
    "SHOPLOG_LOG": "DAILYLOG_LOG",
    "SHOPLOG_SITE_DIR": "DAILYLOG_SITE_DIR",
    # 端口
    "SHOPLOG_PORT": "DAILYLOG_SHOP_PORT",
    "SHOPLOG_WEB_PORT": "DAILYLOG_WEB_PORT",
    # 数据库
    "SHOPLOG_DB_ENGINE": "DAILYLOG_DB_ENGINE",
    "SHOPLOG_DB_HOST": "DAILYLOG_DB_HOST",
    "SHOPLOG_DB_PORT": "DAILYLOG_DB_PORT",
    "SHOPLOG_DB_USER": "DAILYLOG_DB_USER",
    "SHOPLOG_DB_PASSWORD": "DAILYLOG_DB_PASSWORD",
    "SHOPLOG_DB_DATABASE": "DAILYLOG_DB_DATABASE",
    "SHOPLOG_DB_CHARSET": "DAILYLOG_DB_CHARSET",
    # 启动引导 / 内部通道
    "SHOPLOG_ADMIN_USER": "DAILYLOG_ADMIN_USER",
    "SHOPLOG_ADMIN_PASSWORD": "DAILYLOG_ADMIN_PASSWORD",
    "SHOPLOG_INTERNAL_TOKEN": "DAILYLOG_INTERNAL_TOKEN",
    "SHOPLOG_API_URL": "DAILYLOG_API_URL",
    "SHOPLOG_APIKEY": "DAILYLOG_APIKEY",
    # 进程间地址
    "SHOPLOG_AUTH_BASE": "DAILYLOG_AUTH_BASE",
    "UL_SHOPLOG_AUTH_BASE": "DAILYLOG_AUTH_BASE",
    "SHOPLOG_UTILITY_AUTH_BASE": "DAILYLOG_UTIL_BASE",
    # 水电费（原 UL_*）
    "UL_ROOT": "DAILYLOG_UTIL_DIR",
    "UL_APP_DIR": "DAILYLOG_UTIL_DIR",
    "UL_DB": "DAILYLOG_UTIL_DB",
    "UL_BACKEND": "DAILYLOG_UTIL_BACKEND",
    "UL_DB_CONFIG": "DAILYLOG_UTIL_DB_CONFIG",
    "UL_AUTH_CONFIG": "DAILYLOG_UTIL_AUTH_CONFIG",
    "UL_AUTH_PORT": "DAILYLOG_UTIL_PORT",
    "UL_PUBLIC_PREFIX": "DAILYLOG_UTIL_PREFIX",
    # supervisor / 部署脚本
    "SHOPLOG_SUPERVISOR_CONF": "DAILYLOG_SUPERVISOR_CONF",
    "SHOPLOG_SUPERVISOR_CTL": "DAILYLOG_SUPERVISOR_CTL",
    "SHOPLOG_SUP_DIR": "DAILYLOG_SUP_DIR",
    "UL_SUPERVISOR_CONF": "DAILYLOG_SUPERVISOR_CONF",
    "UL_SUPERVISOR_CTL": "DAILYLOG_SUPERVISOR_CTL",
    "UL_PY": "DAILYLOG_PY",
}


def _normalize_env():
    for legacy, current in ENV_ALIASES.items():
        old_val = _os.environ.get(legacy)
        new_val = _os.environ.get(current)
        if new_val is not None and str(new_val).strip() != "":
            if old_val is None or str(old_val).strip() == "":
                _os.environ[legacy] = new_val
        elif old_val is not None and str(old_val).strip() != "":
            _os.environ[current] = old_val


_normalize_env()
