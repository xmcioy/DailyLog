# 测试与验收

## 1. 两套测试，commit 前必须全绿

| 命令 | 覆盖 | 说明 |
|---|---|---|
| `python3 scripts/run_tests.py` | 集成测试（47 项） | 每个用例在**临时运行目录**起一个真实 HTTP 服务（随机端口），互不干扰；只依赖标准库 |
| `python3 scripts/test_mcp.py` | MCP 协议（stdio + HTTP） | 临时库起真实服务，21 项断言 + 5 项 HTTP 传输用例 |

常用参数：
```
python3 scripts/run_tests.py            # 全量
python3 scripts/run_tests.py -k auth    # 只跑名称含 auth 的用例
python3 scripts/run_tests.py -v         # 显示每个用例
```

### 集成测试覆盖了什么

鉴权与账号：密码策略、改密、Token 重置、管理员权限与自保护、退出登录、用户生命周期
（停用 → 回收站 → 恢复 → 永久删除）、数据隔离。

数据与记录：新增 / 编辑 / 删除、扩展字段不丢失、品类迁移、图片归档与单张删除、
目录穿越防护、可见性与公开广场（不泄露购买记录、只流出公开图片）。

**购买记录（0.6.0）**：新建商品自带首条购买记录；复购只新增 `purchases` 不重复建商品；
不能复购他人商品；编辑购买字段同步 `purchases`；删除商品级联清理购买记录。

版本号：`/api/version` 与仓库 `VERSION` 一致且免鉴权；MCP `initialize.serverInfo.version` 一致、
无效 Token 返回 401 JSON。

## 2. 部署验收（改完代码必须做，不允许发布未验证的代码）

```bash
python3 scripts/run_tests.py       # 全绿
bash scripts/deploy.sh             # 部署并自检
```

`deploy.sh` 会自动做这些断言，任一不过就 `DEPLOY_FAIL`：

1. `http://127.0.0.1:8787/api/health` 存活；
2. 仓库 `VERSION` == 线上 `/api/version`（不一致 = 没部署上去）；
3. **8088 复核**：前端可访问 + `/api/version` 一致 + `/api/mcp` 可达
   （带 `SHOPLOG_API_TOKEN` 时做真实 `initialize` 校验版本；否则验无效 Token 返回 401 JSON，
   若为 302 说明被 `auth_request` 拦截）。

带 Token 的完整验收：

```bash
SHOPLOG_API_TOKEN=<网页设置里的 API Token> bash scripts/deploy.sh
```

## 2.5 单入口 + 统一用户端到端验证（0.7.0 起）

改动了登录 / Cookie / `/utility/` 前缀 / nginx 分流 / 迁移脚本时，除两套自动测试外，还要在
**临时端口 + 独立测试库**上跑一遍真实 HTTP 端到端，不允许只写结论。

约束：不 reload / restart 线上 nginx 与 supervisor，不改 `/opt/homebrew/etc/nginx/servers/` 生效配置，
不写生产库 `shoppinglog` / `utilitylog`。

```bash
# 1. 从生产库只读复制出独立 SQLite 测试库（主站 + 水电费各一份），并写不含真实凭据的测试配置
#    主站：<test>/shop/data/shopping.db   水电费：<test>/util/data/utility.db
# 2. 起两个后端（临时端口）
SHOPLOG_ROOT=<test>/shop SHOPLOG_INTERNAL_TOKEN=e2e-test-internal-token \
  python3 scripts/server.py --port 18787 &
UL_APP_DIR=<test>/util UL_DB=<test>/util/data/utility.db UL_BACKEND=sqlite \
  UL_AUTH_PORT=18099 UL_PUBLIC_PREFIX=/utility \
  UL_SHOPLOG_AUTH_BASE=http://127.0.0.1:18787 \
  UL_INTERNAL_AUTH_TOKEN=e2e-test-internal-token python3 utility/auth_server.py &
# 3. 用一个最小反向代理模拟 nginx：/utility/* 剥前缀转 18099，其余转 18787，静态页取 site/
python3 <test>/proxy.py &            # 127.0.0.1:18088
# 4. 跑用例（会重置测试副本里 xmcioy 的口令为已知测试口令，生产哈希不动）
python3 <test>/e2e_run.py
```

必须覆盖：未登录 `401` / `302`、统一账号登录后 `shopping_token` 跨站可用（主站 `/api/me` 与
`/utility/api/families` 同时通过）、购物侧一条记录增删改查、水电侧账单新增 + 重复探测 + 确认覆盖 +
新建家庭与家庭切换、旧 `ul_token` 被拒、登出清 Cookie、迁移脚本 `--dry-run` / 真跑 / 重复执行幂等、
迁移前后 `/utility/data.js` 与 `families` 的可见性变化。

0.7.0 的实测结果留证：`docs/e2e-0.7.0-report.json`（34 项，全部通过）。

### 2.5.1 统一 MCP / CLI 凭据（0.7.1 起）

改了 `mcp_apikeys`、`Bearer` 通道、`/api/apikeys*` 端点时，另跑：

```bash
python3 <test>/proxy.py &                    # 同上，模拟单入口
python3 docs/e2e/e2e_apikeys.py
```

覆盖：未登录 `/utility/api/apikeys` 401、主站签发的新 Key 两站都能过 MCP 鉴权、
导入脚本 `--dry-run` / 真跑 / 幂等（含"备份里没有明文"）、旧本地 Key 导入后仍可用、
两个 Tab 的 Key 列表一致、任一 Tab 吊销后两边同时 401、水电费 Tab 用表单新建 Key。

脚本会**复位测试副本**（清本地台账与旧 Key、删掉上一轮导入进主站副本的两条记录）
以便反复执行；只动 SQLite 副本，不碰生产。

0.7.1 实测：`docs/e2e-apikeys-0.7.1-report.json`（25 项，全部通过）。

## 3. 手动复核（可选）

```bash
curl -s http://127.0.0.1:8088/api/version          # 线上版本号
curl -s https://<域名>/api/version                 # 域名侧是否同样可达
curl -s -X POST https://<域名>/api/mcp -H "Authorization: Bearer <TOKEN>" \
     -H "Content-Type: application/json" \
     -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'   # 应返回 serverInfo.version
```

浏览器侧：打开 `http://127.0.0.1:8088`，右下角徽标应显示当前版本号；
新增记录弹窗默认只显示「传图 / 选已有商品」，传图后自动识别并展开字段。

## 4. 提交与发布顺序（公约）

```
改代码 → run_tests 全绿 → test_mcp 全绿 → deploy.sh 验证通过 → git commit（版本自动 +1）→ 推送
```

推送：`git push gitea main`；GitHub 走 ssh key（`https` 被墙会 502）。
