# ShoppingLog

**当前版本：v0.7.2**

一个站点、两个大 Tab：**购物记录**（`/`）与**水电费**（`/utility/`）。两个后端进程、两套库，
共用**同一套用户体系与同一个登录态** —— 同一个用户名密码登录一次，两个 Tab 都通。

全站只有**一条顶栏**（`site/uni-nav.js`，绝对路径 `/uni-nav.js` 引入）：左侧站点名 + 两个 Tab，
右侧当前用户 + 「设置」+「退出登录」（未登录时只有一个「登录」按钮）。
不再有页面内第二套用户区，退出登录全站只有一个入口 —— 就在这条顶栏上。

English: [README.en.md](README.en.md)

![部署结构](docs/images/architecture.svg)

## 仓库结构（0.7.0 起为 monorepo）

| 路径 | 内容 |
|---|---|
| `scripts/` `site/` | 购物记录后端（8787）与静态页面 |
| `utility/` | 水电费子系统，原 UtilityLog 全量迁入（含自己的 `scripts/` `site/` `db/` `docs/`） |
| `docs/` | 主站文档；`docs/nginx.single-entry.conf.example`、`docs/supervisor.utilitylog.ini.example` 为单入口部署模板 |
| `utility/docs/` | 水电费子系统文档 |

`utility/` 保留着原 UtilityLog 的完整提交历史（`git log -- utility/` 可见 40 次提交），
所以老仓库的 blame 与 release notes 都还能查。

## 单域名单入口

对外只暴露一个端口（示例 8088），由 nginx 按前缀分流：

- `/utility/` → 水电费后端（示例 8099），反代时剥掉 `/utility` 前缀；
- `/api/` → 购物记录后端（示例 8787）；
- 其余 → 购物记录静态页（主站 root）。

配置见 [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example)，
进程托管见 [docs/supervisor.shoppinglog.ini.example](docs/supervisor.shoppinglog.ini.example) 与
[docs/supervisor.utilitylog.ini.example](docs/supervisor.utilitylog.ini.example)。

## 统一用户体系

- **唯一用户源是 `shoppinglog.users`**。水电费后端不跨库 JOIN（它用的 `ul_app` 账号没有 `shoppinglog` 权限），
  需要校验时向主站发本机回环请求（`/api/me`、`/api/auth/verify-password`），靠 `X-Internal-Token` 互认。
- **Cookie 统一为 `shopping_token`**（`Path=/`），水电费页面与 API 都认它；历史上的 `ul_token` 只在登出时被清除，不再被接受。
- 水电费库保留 `unified_users` 镜像表（`id` / `username` / `display_name` / `is_active` / `synced_at`），
  登录成功后按主站 id 幂等 upsert；存量业务表靠迁移脚本对齐，见下节。
- 密码格式双向兼容：主站 3 段 `pbkdf2_sha256$salt$hash`，老 UtilityLog 4 段 `pbkdf2_sha256$iters$salt$hash`。
- **长期凭据（MCP / CLI API Key）也只有一套**：0.7.1 起 `shoppinglog.mcp_apikeys` 是唯一真相，
  水电费后端的 `Bearer` 一律交主站 `/api/auth/verify-apikey` 校验，本地 `mcp_apikeys` / `api_tokens`
  只留档不参与鉴权；两边的 `/api/apikeys*` 是同一个接口（水电费侧代理到主站），
  任一 Tab 新增或吊销即时对两边生效。

## 存量数据迁移（旧 UtilityLog → 统一用户 id）

0.6.x 及以前，UtilityLog 的 `families` / `bills_*` / `api_tokens` / `user_settings` 等表记的是
**旧 `utilitylog.users.id`**；0.7.0 起必须等于**主站 `shoppinglog.users.id`**。两者对不上会导致"登录成功但看不到自己的家庭和账单"。

```bash
# 预演：只打印映射明细与影响行数，不写库、不备份
python3 utility/scripts/migrate_unified_users.py --dry-run

# 真跑：先自动备份到运行目录 backups/migrate_unified_users_<时间戳>.json，再迁移
python3 utility/scripts/migrate_unified_users.py
```

- 映射**按 username 建立**，不硬编码 id；主站没有同名用户的历史账号原样保留、不动数据。
- 幂等：已对齐的数据不会重复处理，台账表 `unified_user_migrations` 记录每次映射，可以反复执行。
- 若某个历史占位账号正好占用了目标 id，它的数据会被挪到负 id 保留区（只保留不删），脚本会打印明细。
- 主站起不来时可用 `--users-json <文件>` 喂离线用户清单（格式同 `/api/auth/users`）。

部署与验证细节见 [docs/CHANGELOG.md](docs/CHANGELOG.md) 的 0.7.0 条目。

## 功能

**记录**
- 网页新增 / 编辑 / 删除，卡片 + 表格两种视图，搜索、筛选、分类与月度图表
- **传图录入**：多选或拖拽订单截图、包装、营养成分表 → 本地 OCR 自动填充 → 核对补漏 → 保存
- **食品健康评分**：纯规则算法（糖 / 钠 / 脂肪 / 膳食纤维 / 添加剂等）给出 0-100 分与理由
- 图片随选随存、可单张删除；编辑时也能追加，拍歪的图可一键左/右旋转 90°

**商品与购买记录**
- 商品档案与购买记录分开存：同一件商品买 N 次只有一份商品信息 + N 条购买记录
- 自动算复购次数、累计花费、均价、最低 / 最高价、首次与最近购买日期
- **再买一次**：弹窗里搜已有商品，或卡片上点 🛒，只补本次价格 / 日期 / 数量 / 渠道

**分享**
- 每条记录可选公开 / 私有；公开广场 `/public.html` 免登录可看，按商品聚合多人的评价
- 只公开商品图文、成分与评价，**价格、购买日期、渠道等购买记录一律不出去**

**账号与接入**
- 多用户数据隔离；密码强度校验、改密、Token 自助重置；管理员后台 + 用户回收站
- MCP 服务内置在服务端（`POST /api/mcp`，9 个工具），AI 客户端用 API Token 访问，不碰数据库
- CLI `scripts/shop.py` 同样走 Token

## 安装

```bash
# 1. 克隆
git clone <repo-url> ShoppingLog && cd ShoppingLog

# 2. 建库（默认 SQLite；users/settings/items/purchases/品类扩展表 + 默认管理员）
python3 -m venv .venv && source .venv/bin/activate
python3 scripts/migrate.py

# 3. 启动 API 服务（只监听 127.0.0.1:8787）
mkdir -p logs
nohup python3 scripts/server.py --port 8787 >> logs/server.log 2>&1 &

# 4. nginx 对外（参考 docs/nginx.shopping.conf.example）
#    监听 8088：静态页面 + /api/* 反代；/api/mcp 单独放行并透传 Authorization

# 5. 常驻托管（推荐 supervisord 统一托管，开机自启 + 崩溃自动拉起）
cp docs/supervisor.shoppinglog.ini.example ~/myapp/supervisor/conf.d/shoppinglog.ini   # 按需改路径
supervisorctl -c ~/myapp/supervisor/supervisord.conf reread && update
supervisorctl -c ~/myapp/supervisor/supervisord.conf status shoppinglog   # 应为 RUNNING

# 5b. 没有 supervisord 的机器可退化为 macOS ~/Library/LaunchAgents
bash scripts/install-service.sh            # 写 plist + 注册。注意：要在普通终端里跑，
                                            # 受限终端/沙箱里 launchctl 会报 Input/output error
bash scripts/install-service.sh --status    # 看状态：state = running 表示已托管
bash scripts/install-service.sh --uninstall # 不再自启

托管后：登录后自动拉起、崩溃自动重启（MySQL 还没就绪时会重试直到连上）。
日常升级直接 `bash scripts/deploy.sh`：脚本会自动识别托管方式（supervisord → LaunchAgent → 双 fork），
按对应方式重启服务并校验版本，不会把服务降级成脱离托管的裸进程。
```

打开 `http://localhost:8088`。首次部署会自动创建管理员，账号密码写在 `data/INITIAL_ADMIN.txt`，
登录后请立即改密码并删除该文件。公开广场免登录：`http://localhost:8088/public.html`。

切 MySQL：`config.local.json` 里设 `db.engine = "mysql"`，详见 [docs/MYSQL.md](docs/MYSQL.md)。

## 传图录入怎么用

![传图录入流程](docs/images/upload-flow.svg)

1. 点「＋ 新增记录」→ 选择或拖入图片（可多选），图片立即归档并自动本地识别
2. 识别完自动展开表单，识别到的字段标绿，缺的手动补（名称和价格必填）
3. 保存。若这是买过的东西，改在第二步上方搜已有商品「再买一次」，只填本次购买信息

## 文档

| 文档 | 内容 |
|---|---|
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | 版本更新记录 |
| [docs/api.md](docs/api.md) | HTTP API 与 MCP 接口说明 |
| [docs/TESTING.md](docs/TESTING.md) | 测试与部署验收（commit 前必须全绿） |
| [docs/DESIGN.md](docs/DESIGN.md) | 架构与程序设计 |
| [docs/schema.md](docs/schema.md) · [docs/schema.sql](docs/schema.sql) | 表结构设计与建表语句 |
| [docs/MYSQL.md](docs/MYSQL.md) | MySQL 部署与迁移 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 后续计划 |
| [docs/nginx.shopping.conf.example](docs/nginx.shopping.conf.example) | nginx 配置示例（分域名双入口，0.6.x 及以前） |
| [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example) | nginx 配置示例（0.7.0 单域名单入口） |
| [docs/supervisor.shoppinglog.ini.example](docs/supervisor.shoppinglog.ini.example) | supervisord 服务配置模板（购物记录） |
| [docs/supervisor.utilitylog.ini.example](docs/supervisor.utilitylog.ini.example) | supervisord 服务配置模板（水电费） |
