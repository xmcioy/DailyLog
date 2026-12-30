#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ShoppingLog / UtilityLog 公共层（0.8.0）

两个子系统跑在两个进程里（见 docs/ARCHITECTURE.md「为什么保留双进程」），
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

导入方式：仓库根加入 sys.path 后 ``import shared.auth``。两侧入口脚本都在
``Path(__file__).resolve().parent.parent`` 处插入仓库根（见各脚本顶部）。
"""
