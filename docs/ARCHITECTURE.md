---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 5c462fda08d022c3bf06f0c7c13f492d_1e6965fb045611f292fc5254008d8a86
    ReservedCode1: GCqMziKENzlKTZAJoX2GeVG3L1QJFHSUgzoUToTxuo32vdkuKYRhgzi6DpOGWIdihb5S00pIU/zqsNLEHiiIL43/xfz0FMj1Z5GWfLKfzX1w/KFKBVHFJ/mw5sVMxA7bRh2H0rMB1gE5JoV/GMEI/suT4i9qKT86FtOoHLfb1SYb5INuzPLvAmfPeCI=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 5c462fda08d022c3bf06f0c7c13f492d_1e6965fb045611f292fc5254008d8a86
    ReservedCode2: GCqMziKENzlKTZAJoX2GeVG3L1QJFHSUgzoUToTxuo32vdkuKYRhgzi6DpOGWIdihb5S00pIU/zqsNLEHiiIL43/xfz0FMj1Z5GWfLKfzX1w/KFKBVHFJ/mw5sVMxA7bRh2H0rMB1gE5JoV/GMEI/suT4i9qKT86FtOoHLfb1SYb5INuzPLvAmfPeCI=
---

# 架构说明（0.8.0）

一个站点、两个 Tab、两个进程、两个库，**共用一套公共层**。

```
                     ┌──────────────────────── nginx (8088) ────────────────────────┐
                     │  /            → 购物静态页 + /api/*  → 127.0.0.1:8787          │
                     │  /utility/    → 剥前缀后            → 127.0.0.1:8099          │
                     └──────────────────────────────────────────────────────────────┘
                                    │                              │
                    ┌───────────────▼────────────┐   ┌─────────────▼──────────────┐
                    │  shoppinglog  8787         │   │  utilitylog  8099          │
                    │  scripts/server.py         │   │  utility/auth_server.py    │
                    │  ── 购物记录 + 统一认证源 ──│   │  ── /utility 网关 + 账单 ──│
                    └───────────────┬────────────┘   └─────────────┬──────────────┘
                                    │ 回环 HTTP（X-Internal-Token）│
                                    └──────────────┬──────────────┘
                                                   │
                    ┌──────────────────────────────▼───────────────────────────────┐
                    │                     shared/  （0.8.0 公共层）                 │
                    │ auth  http  db  config  mcp_core  deploy_common.sh           │
                    └──────────────┬──────────────────────────┬────────────────────┘
                                   │                          │
                        shoppinglog 库（唯一用户源）    utilitylog 库（账单业务）
```

---

## 1. 模块划分

### 1.1 购物记录（主站）

| 路径 | 职责 |
|---|---|
| `scripts/server.py` | 唯一的 HTTP 入口：页面 + `/api/*` + `/api/mcp`；同时是**全站唯一认证源** |
| `scripts/mcp_tools.py` | 购物组工具注册表（`TOOLS` / `HANDLERS`），协议交给 `shared.mcp_core` |
| `scripts/db.py` | 数据库连接薄封装，转发到 `shared.db`（`row_mode="wrap"`） |
| `scripts/version.py` | 版本号唯一来源：读仓库根 `VERSION` |
| `scripts/deploy.sh` · `status.sh` · `restart.sh` · `deploy_all.sh` | 部署 / 状态 / 重启 / 一键全量，均 source `shared/deploy_common.sh` |
| `scripts/run_tests.py` | **统一测试入口**（main / utility / mcp 三套件） |
| `site/` | 静态页面；`uni-nav.js` 是全站唯一顶栏（Tab + 用户 + 退出） |

### 1.2 水电费（`utility/`，原 UtilityLog monorepo 迁入）

| 路径 | 职责 |
|---|---|
| `utility/auth_server.py` | `/utility` 前缀下的网关：Cookie 校验、页面、账单 API、`/utility/api/mcp` |
| `utility/scripts/utility.py` | 账单业务逻辑（CLI + 库层入口） |
| `utility/scripts/mcp_server.py` | 账单组工具注册表 + stdio 壳，协议交给 `shared.mcp_core` |
| `utility/scripts/db_backend.py` | 数据库薄封装，转发到 `shared.db`（`row_mode="raw"`，保留驱动原生行） |
| `utility/scripts/bill_parser.py` / `pdf_*` | PDF 解析（CPU 密集） |
| `utility/site/` | 水电费页面 |
| `utility/scripts/deploy.sh` | 水电费部署（薄封装，公共逻辑在 `shared/deploy_common.sh`） |

### 1.3 公共层 `shared/`（0.8.0 新增）

| 模块 | 内容 | 收敛了哪些重复 |
|---|---|---|
| `shared/auth.py` | 密码哈希/校验（生成 3 段 `pbkdf2_sha256$salt$hash`，120000 次；校验兼容 3 段与 4 段 `iters` 格式，iters 上限 200 万）、会话 token、`COOKIE_NAME="shopping_token"`、Cookie 头（`Path=/; HttpOnly; SameSite=Lax`）、旧 `ul_token` 兼容常量、UUID4 apikey、`internal_guard`（回环 + `X-Internal-Token` 常量时间比较） | `scripts/server.py` 的 `hash_password` / `verify_password` / `_internal_guard` / Cookie 常量；`utility/scripts/utility.py` 的 `hash_password`；`utility/auth_server.py` 的 Cookie 常量 |
| `shared/http.py` | JSON/错误响应、路由分发表、静态文件服务（含 HEAD 与 `Content-Length`）、缓存头、302（显式 `Content-Length: 0`） | 两站各自的 `_json` / `_json_err` / `serve_static` / `_redirect` |
| `shared/db.py` | mysql / sqlite 双后端连接工厂、`?`→`%s` 占位符适配、行转字典、事务上下文、schema 补列 | 以 `utility/scripts/db_backend.py` 的成熟实现为基础，`scripts/db.py` 方言能力并入 |
| `shared/config.py` | 统一读取三份配置 + 环境变量覆盖，对外只暴露 `Settings` | 原先三处各自 `json.load(open(...))` |
| `shared/mcp_core.py` | JSON-RPC 2.0 分发、initialize、tools/list、tools/call、错误码与 id 透传、SSE、Bearer 钩子 | 原 `utility/scripts/mcp_server.py` 707 行协议段 + 购物侧 `handle()` 157 行 |
| `shared/deploy_common.sh` | 解释器解析、supervisorctl 判活、健康探针、JSON 字段取值、端口探测 | 两站 `deploy.sh` 各写一份且细节不同的三段 |

**公共层的边界**：只放「两边都需要且行为必须一致」的东西。任何一侧特有的语义都不进公共层，
而是做成公共层的参数（见 `shared.mcp_core.McpServer` 的参数表）——这是 0.8.0 能"删一半代码但不改行为"的关键。

---

## 2. 为什么保留双进程

`shared/` 已经把代码收敛成一份，进程仍然是两个。这不是没做完，而是三个硬约束决定的：

1. **库权限隔离**。水电费进程用 MySQL 账号 `ul_app`，该账号**没有** `shoppinglog` 库的任何权限，
   连 `SELECT` 都不行。它要校验用户只能走回环 HTTP 去问主站。若合成一个进程，
   就得给同一份进程同时持有两库权限，等于把「谁能读写用户表」这条边界拆掉。
2. **PDF 解析的 CPU 隔离**。账单导入要在本机解析 PDF（`bill_parser` + `pdf_*`），
   是典型的 CPU 密集长任务。放在同一个进程里会和购物页的请求抢 GIL：
   一次大账单导入就能让页面卡住。分进程后最多是水电费 Tab 慢，购物 Tab 不受影响。
3. **故障域**。账单侧出问题（解析崩、库连不上）不该让登录和购物记录一起挂。
   分进程时 supervisord 能独立重启其中一个。

代价是：一次请求可能跨两个进程（登录校验）。为此有专门的回环通道，见下节 §4。

> 结论：**代码一份（`shared/`）、进程两个（supervisor program × 2）、入口一个（nginx 8088）**。
> 这就是「方案 3：抽公共层、保留双进程」。

---

## 3. 数据边界

| 库 | 内容 | 谁能写 |
|---|---|---|
| `shoppinglog` | `users`（**唯一用户源**）、`mcp_apikeys`、`items` / `purchases` / 扩展表、`user_settings`、`unified_users`（镜像） | 主站进程 |
| `utilitylog` | `families`、`bills_*`、`user_settings`、`unified_users`（镜像） | 水电费进程 |
| `utilitylog` 的 `mcp_apikeys` / `api_tokens(scope='api')` | 历史留档，**不参与鉴权** | 无（0.7.1 起不再读） |

不变式：

- 用户名密码只在 `shoppinglog.users`。水电费库里的 `unified_users` 是镜像（`id` = 主站 `users.id`），
  靠登录成功后幂等 upsert 保持同步，**不是第二真相源**。
- 长期凭据只有 `shoppinglog.mcp_apikeys` + `users.apikey` 回落。
- Cookie 只有 `shopping_token`（`Path=/`），历史 `ul_token` 仅在登出时被清除。

---

## 4. 桥接方式（跨进程但不跨权限）

```
utility/auth_server.py ──(127.0.0.1)──► shoppinglog:8787
    GET  /api/me                  Cookie / Bearer → 当前用户
    POST /api/auth/verify-password 登录校验
    POST /api/auth/verify-apikey   Bearer 长期凭据校验（60s 正向缓存）
    POST /api/internal/mcp-key    MCP Key 导入（水电费侧读不到主站表）
```

- 只允许**回环来源**（`127.0.0.1` / `::1`）+ 请求头 `X-Internal-Token` 与共享密钥比较（`shared.auth.internal_guard`）。
  不满足 → `403`（`internal channel disabled` / `forbidden`），文案与 0.7.2 一致。
- 共享密钥来源：`SHOPLOG_INTERNAL_AUTH_TOKEN` 环境变量或运行目录 `auth_config.json`，**不进仓库**。
- 缓存一致性：主站吊销 Key 后调用 `POST /api/internal/purge-apikey-cache`，水电费侧清掉 60s 缓存。
  这条链路是唯一保证，删掉就会出现"已吊销但仍能用"的窗口。

---

## 5. 统一入口

| 场景 | 命令 | 说明 |
|---|---|---|
| 部署/升级两侧 | `bash scripts/deploy_all.sh` | 主站先、水电费后；各自部署完做健康检查；`--check-only` 只体检 |
| 重启 | `bash scripts/restart.sh [shoppinglog\|utilitylog] [--no-wait]` | 默认两侧按序重启 |
| 看状态 | `bash scripts/status.sh [--json]` | 版本 / supervisord / 端口 / 两 Tab / HEAD / MCP 四端点冒烟 |
| 测试 | `python3 scripts/run_tests.py [--suite all\|main\|utility\|mcp] [-k 关键词]` | 一条命令跑全部套件 |
| 旧习惯 | `bash scripts/deploy.sh`、`bash utility/scripts/deploy.sh upgrade` | 保留，改为薄封装调用公共逻辑 |

进程托管模板（字段风格已对齐）：`docs/supervisor.shoppinglog.ini.example`、
`docs/supervisor.utilitylog.ini.example`。两者是**两个 program**，上线时分别 `reread`/`update`。

---

## 6. 测试分层

| 套件 | 内容 | 需要什么 |
|---|---|---|
| `main` | 主站集成测试（80 例）：路由、鉴权、Cookie、MCP 鉴权、部署探针、公开访问模型 | 本机可起临时 SQLite |
| `utility` | `test_bill_parser.py`（18 例）+ `test_db_backend.py`（17 例） | 纯本地 |
| `mcp` | `test_mcp_protocol.py`（42 例协议断言，含两侧差异锁定）+ `test_mcp.py`（stdio/HTTP 端到端） | 后者需主站可达 |

`test_mcp_protocol.py` 是 0.8.0 的护栏：它断言两侧在 `unknown_tool_code` / `notification_by_absent_id` /
`echo_client_protocol` / 异常文案上的历史差异**保持原样**，同时断言两组工具名不冲突。
以后谁想"顺手统一"这些差异，会先被测试拦住。
*（内容由AI生成，仅供参考）*
