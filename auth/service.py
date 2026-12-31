#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DailyLog 用户主服务（auth 角色）

职责：注册 / 登录 / 登出 / 会话 / 密码 / MCP API Key / 用户管理 / 系统设置。
不承载业务数据：购物记录走 shop 服务，水电费走 util 服务。

设计要点
--------
* 与 shop / util 共用同一份实现（scripts/server.py），靠 DAILYLOG_ROLE 与
  路由归属表（is_auth_path）划分进程职责，避免两份认证代码漂移——0.7.x
  之前正是两份实现，Cookie 属性与 302 行为都各自漂移过。
* 只持有 user_* 前缀的库权限；业务表一律无权访问。
* 建表/补列不在这里做：由 scripts/dailylog_migrate.py 用管理凭据执行，
  本进程用 DAILYLOG_SKIP_SCHEMA=1 运行。

用法：
    DAILYLOG_ROLE=auth DAILYLOG_SKIP_SCHEMA=1 SHOPLOG_ROOT=~/myapp/dailylog/auth \
        python3 auth/service.py --port 8786
"""
import os
import sys
from pathlib import Path

_SELF = Path(__file__).resolve().parent
_REPO = _SELF.parent
for _p in (str(_REPO), str(_SELF.parent / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 必须在 import server 之前定角色：server 在模块级读取
os.environ["DAILYLOG_ROLE"] = "auth"

import server  # noqa: E402

if __name__ == "__main__":
    server.main()
