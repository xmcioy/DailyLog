# DailyLog（日常记录）

**当前版本：见仓库根 `VERSION` 文件（唯一版本来源，不在文档里重复写死）**

一个站点、三个大 Tab：**购物记录**（`/`）、**水电费**（`/utility/`）与**旅游记录**（`/trip/`）。
三个后端进程、**一个数据库**，共用**同一套用户体系与同一个登录态** —— 同一个用户名密码登录一次，所有 Tab 都通。

全站只有**一条顶栏**（`site/uni-nav.js`，绝对路径 `/uni-nav.js` 引入）：左侧站点名 + 各 Tab，
右侧当前用户 + 「设置」+「退出登录」（未登录时只有一个「登录」按钮）。
不再有页面内第二套用户区，退出登录全站只有一个入口 —— 就在这条顶栏上。

English: [README.en.md](README.en.md)

## 仓库结构

| 路径 | 内容 |
|---|---|
| `scripts/` `site/` | 购物记录后端与静态页面（`dailylog-shop`，8787） |
| `utility/` | 水电费子系统（`dailylog-util`，8099），保留原 UtilityLog 的完整提交历史（`git log -- utility/`） |
| `scripts/trips.py` `site/trip/` | 旅游记录（原独立项目 triplog）：行程列表/详情 API 与三个静态页，跑在主站进程内，表前缀 `trip_` |
| `shared/` | 公共层：配置、DB 封装、鉴权、HTTP、部署工具函数（三进程共用同一份） |
| `auth/` | 用户体系服务入口（`dailylog-auth`，8786） |
| `scripts/server.py` | 唯一后端入口，按 `DAILYLOG_ROLE=all\|auth\|shop` 决定角色 |
| `docs/` | 架构、MySQL、API、部署模板等文档 |

## 三个进程、一个库

| 进程 | 端口 | 职责 | 库权限 |
|---|---|---|---|
| `dailylog-auth` | 8786 | 注册 / 登录 / 登出 / 会话校验 / 密码 / 用户管理 / API Key / 系统设置 | `user_*` 读写 |
| `dailylog-shop` | 8787 | 商品 / 购买记录 / 公开广场 / 图片 / 扩展品类 / **旅游记录** / MCP | `shop_*` `trip_*` 读写，`user_*` 只读 |
| `dailylog-util` | 8099 | 家庭 / 成员 / 水电气账单 / 阶梯 / 账单解析 / MCP | `util_*` 读写，`user_*` 只读 |

单库 `dailylog`，用**表前缀**区分领域：`user_`（身份与设置）、`shop_`（购物）、`util_`（水电费）、
`trip_`（旅游记录）。三个 MySQL 账号按前缀逐表授权，最小权限；DDL 不经过业务账号，
统一由管理凭据执行 `python3 scripts/dailylog_migrate.py --database dailylog`。

为什么要拆三个进程而不是一个：**库权限隔离**（业务账号拿不到 `user_*` 写权限）、
**CPU 隔离**（账单 PDF 解析是长任务）、**故障域隔离**（任一侧崩溃可独立重启）。
代价是用户体系端点要靠回环 HTTP 转发，见下节。

## 单域名单入口

对外只暴露一个端口（示例 8088），由 nginx 按前缀分流：

- `/utility/` → `dailylog-util`（8099），反代时剥掉 `/utility` 前缀；
- `/api/` → `dailylog-shop`（8787），其中用户体系端点由 shop 反代给 `dailylog-auth`；
- 其余 → 购物记录静态页。

配置见 [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example)，
进程托管见 [docs/supervisor.dailylog-auth.ini.example](docs/supervisor.dailylog-auth.ini.example)、
[docs/supervisor.dailylog-shop.ini.example](docs/supervisor.dailylog-shop.ini.example)、
[docs/supervisor.dailylog-util.ini.example](docs/supervisor.dailylog-util.ini.example)。

## 统一用户体系

- **唯一用户源在 `dailylog.user_users`**（`dailylog-auth` 独占写）。shop / util 对 `user_*` 只有 SELECT。
- **用户体系端点统一由 auth 提供**：`/api/login`、`/api/me`、`/api/settings`、`/api/apikeys*` 等
  在 shop / util 侧是**反向代理**，前端路径与调用方式完全不变。
- **Cookie 统一为 `dailylog_token`**（`Path=/`）；历史 `shopping_token` / `ul_token` 只在登出时被清理，不再被接受。
- **长期凭据只有一套**：`user_mcp_apikeys`。shop / util 的 `Bearer` 交 auth 的
  `/api/auth/verify-apikey` 校验（`X-Internal-Token` 互认），两边的 `/api/apikeys*` 是同一个接口。
- **身份映射表**：`util_unified_users` 是水电费自己的 `id ↔ username` 缓存（`id` = `user_users.id`），
  登录成功后幂等 upsert。它放 `util_` 前缀而不是 `user_`，是为了让 util 账号不必持有用户表写权限。
- 密码格式双向兼容：3 段 `pbkdf2_sha256$salt$hash` 与 4 段 `pbkdf2_sha256$iters$salt$hash`。

## 安装与部署

```bash
# 1. 克隆
git clone <repo-url> DailyLog && cd DailyLog

# 2. Python 依赖（唯一必需第三方包是 PyMySQL；纯 SQLite 后端零第三方依赖）
python3 -m pip install -r requirements.txt
#    可选：PDF 账单解析 pypdf，未安装时 PDF 输入会被跳过而不是报错
#    python3 -m pip install "pypdf>=3.0"

# 3. 准备运行目录（配置 / 日志 / 图片，与源码分离）
mkdir -p ~/myapp/dailylog/{auth,shop,util}

# 4. 建库建表（管理凭据，业务账号没有 DDL 权限）
python3 scripts/dailylog_migrate.py --database dailylog

# 5. 三个账号按表前缀逐表授权（root 执行一次，幂等）
mysql -h 127.0.0.1 -P 9306 -u root -p dailylog < scripts/dailylog_p2_util_scope.sql

# 6. 托管（supervisord 三个 program）
cp docs/supervisor.dailylog-auth.ini.example ~/myapp/supervisor/conf.d/dailylog-auth.ini
cp docs/supervisor.dailylog-shop.ini.example ~/myapp/supervisor/conf.d/dailylog-shop.ini
cp docs/supervisor.dailylog-util.ini.example ~/myapp/supervisor/conf.d/dailylog-util.ini
supervisorctl -c ~/myapp/supervisor/supervisord.conf reread && update

# 7. nginx 单入口（8088）
cp docs/nginx.single-entry.conf.example /opt/homebrew/etc/nginx/servers/dailylog.conf
nginx -t && nginx -s reload
```

日常升级走统一入口：

```bash
bash scripts/deploy_all.sh            # 部署三个服务 + 联合健康检查 + 授权自检
bash scripts/deploy_all.sh --check-only   # 只复核，不动服务
bash scripts/status.sh                # 进程 / 端口 / 两个 Tab / MCP 冒烟
bash scripts/restart.sh [dailylog-auth|dailylog-shop|dailylog-util]
```

复核内容包含**数据库授权自检**（`scripts/check_db_grants.py`）：每个账号对自己前缀下的
每张现存表都要有写权限，对其他前缀只能只读；新增表后漏授权会在这里直接失败，而不是等用户点击时才报 1142。

打开 `http://localhost:8088`。首次部署会自动创建管理员，账号密码写在运行目录 `data/INITIAL_ADMIN.txt`，
登录后请立即改密码并删除该文件。公开广场免登录：`http://localhost:8088/public.html`。

切 MySQL：`config.local.json` 里设 `db.engine = "mysql"`，详见 [docs/MYSQL.md](docs/MYSQL.md)。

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
- MCP 服务内置在服务端（`POST /api/mcp`，9 个工具），AI 客户端用 API Key 访问，不碰数据库
- CLI `scripts/shop.py` 同样走 Token；两站共用同一把 Key

## 传图录入怎么用

![传图录入流程](docs/images/upload-flow.svg)

1. 点「＋ 新增记录」→ 选择或拖入图片（可多选），图片立即归档并自动本地识别
2. 识别完自动展开表单，识别到的字段标绿，缺的手动补（名称和价格必填）
3. 保存。若这是买过的东西，改在第二步上方搜已有商品「再买一次」，只填本次购买信息

## 文档

| 文档 | 内容 |
|---|---|
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | 版本更新记录 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 进程拓扑、库表分区、鉴权链路 |
| [docs/api.md](docs/api.md) | HTTP API 与 MCP 接口说明 |
| [docs/TESTING.md](docs/TESTING.md) | 测试与部署验收（commit 前必须全绿） |
| [docs/DESIGN.md](docs/DESIGN.md) | 架构与程序设计 |
| [docs/schema.md](docs/schema.md) · [docs/schema.sql](docs/schema.sql) | 表结构设计与建表语句 |
| [docs/MYSQL.md](docs/MYSQL.md) | MySQL 单库、前缀隔离与三账号授权 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 后续计划 |
| [docs/nginx.single-entry.conf.example](docs/nginx.single-entry.conf.example) | nginx 单域名单入口配置（0.8.x） |
| [docs/supervisor.dailylog-auth.ini.example](docs/supervisor.dailylog-auth.ini.example) | supervisord 配置（用户体系） |
| [docs/supervisor.dailylog-shop.ini.example](docs/supervisor.dailylog-shop.ini.example) | supervisord 配置（购物） |
| [docs/supervisor.dailylog-util.ini.example](docs/supervisor.dailylog-util.ini.example) | supervisord 配置（水电费） |