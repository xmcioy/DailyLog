# 版本更新记录

版本号唯一来源：仓库根 `VERSION` 文件。每次提交递增第三位（patch）；第二位 / 第一位只在明确要求时才升。
递增命令：`bash scripts/bump_version.sh`（`patch` 默认 / `minor` / `major`）。

---

## 0.8.42（2027-01-02）

**删除旧 triplog 存档（先备份后删）**

0.8.41 下线后保留的两份存档，经确认已删除：

| 路径 | 处理 |
|---|---|
| `~/project/triplog`（源码，152K，**无 .git**，没有版本历史兜底） | 已删除 |
| `~/myapp/triplog`（运行目录，92K，含 `data/triplog.db` 原始数据） | 已删除 |

删除前全量备份到 `~/myapp/backups/triplog-archive-20270102/`（276K）：

- `project-triplog/` —— 源码整目录
- `run-triplog/` —— 运行目录（含 `data/triplog.db`）
- `triplog-20270102.sql` —— 完整 SQL dump（289 行）

备份校验：`PRAGMA integrity_check` = `ok`，`24 trips / 188 days`，与迁移前一致。

删除后复核：`dailylog` 库 `trip_` 表仍为 24 行程 / 188 天，`/trip/` 200、`/` 200、
`/utility/` 302，三个服务正常。

### 文档

`docs/MYSQL.md` 9.4 同步更新：源库默认路径已不存在，重跑迁移必须显式传
`--source-db`，示例改为指向归档备份路径（已实跑 `--dry-run` 验证可用）。

---

## 0.8.41（2027-01-02）

**旧 triplog 下线；补迁移文档**

旅游记录数据已完整迁入 `trip_` 表并验证通过，旧独立站点成为重复入口，本轮下线。
全部动作都可回退，没有删除任何数据。

### 下线内容

| 对象 | 处理 | 回退 |
|---|---|---|
| supervisord `triplog`（8087） | `stop` → `.ini` 改名 `triplog.ini.disabled.20270102` → `reread`/`update`（进程组已移除） | 改回文件名 + `supervisorctl update` |
| nginx `servers/triplog.conf`（8090） | 改名 `triplog.conf.disabled.20270102`，`nginx -t` 通过后 `reload` | 改回文件名 + `nginx -s reload` |

下线前先确认过 `swtrip.mhyper.online` / `trip.mhyper.online` 均无 DNS 解析，
即旧站点没有 Cloudflare Tunnel 入口，下线不影响任何外网访问。

验证：8090 与 8087 均无响应、端口已释放；`/trip/` 200、`/` 200、`/utility/` 302（未登录跳登录）。

### 保留的存档

- `~/project/triplog`（源码）
- `~/myapp/triplog`（运行目录，含 `data/triplog.db` 这份 SQLite 原始数据）

两者都没动。确认新站长期无问题后再决定是否删除。

### 文档

`docs/MYSQL.md` 新增 9.4「triplog（SQLite）→ `trip_` 表」，写清三个易踩点：

1. **目标库靠 `SHOPLOG_ROOT` 定位**。核对命令不带它就会连到仓库根的 SQLite 空库并报
   `no such table: user_users`（本轮实测踩到并修正）。
2. 迁移幂等，重复执行行数不增长。
3. 迁移后必须重启 `dailylog-shop`，否则 trip 路由仍是 404（`SKIP_SCHEMA=1` 只保证缺表不影响启动）。

---

## 0.8.40（2027-01-02）

**旅游记录落地：trip_ 四表建成、24 条历史行程迁入、授权改为库级**

0.8.39 修完 DDL 方言后，本轮把旅游记录真正跑通，并按运维要求把
`dailylog_shop` 的授权从「逐表」改成「库级 DML」。

### 授权模式变更（运维决策）

```sql
GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.* TO 'dailylog_shop'@'127.0.0.1';
```

- 好处：新增表不再需要逐表补 GRANT（原来的 `dailylog_p3_trip_scope.sql` 这类脚本
  每加一张表就要加一段，漏一次就是首次访问 1142）。
- 代价：**前缀隔离对 `dailylog_shop` 失效**——它能写 `user_*` / `util_*` 任意表，
  而原设计要求跨前缀最多 SELECT。原有的逐表授权（含 `shop_*` 的 DDL）保留未撤，
  与库级 DML 构成并集；库级本身**不含** DDL，结构变更仍只走管理凭据。
- 回退路径写进 `docs/MYSQL.md` 3.1：先 REVOKE 库级，再跑 `dailylog_p3_trip_scope.sql`。

### 授权自检修复

`check_db_grants.py` 原来只认表级授权。库级授权在 `SHOW GRANTS` 里是
``ON `dailylog`.*``，表名位置为 `*`，旧解析把它当成一张叫 `*` 的表，于是：

- 库级授权对所有表都不生效 → 误报「缺写权限 trip_trips（现有: 无）」；
- 跨前缀「越权写」检查同样看不到库级授权 → 真实越权被漏报。

现在解析出（表级, 库级）两组权限，有效权限 = 表级 ∪ 库级；识别到库级 DML 时
打印明确告警并跳过逐表越权检查，结尾汇总也会区分「前缀内可写、跨前缀只读」
与「库级授权角色：shop（前缀隔离已放弃）」。

### 线上落地记录

| 步骤 | 结果 |
|---|---|
| 建表 | `trip_trips` / `trip_days` / `trip_items` / `trip_attachments` + 7 个索引，全部创建 |
| 授权 | `dailylog_shop@127.0.0.1` → `dailylog.*` DML |
| 迁移 | 24 条行程 / 188 天，归属 `xmcioy`（user_id=4） |
| 重启 | `dailylog-shop` 加载新代码（`DAILYLOG_SKIP_SCHEMA=1`，重启不触碰 schema） |
| 验证 | 未登录 401、非数字 id 400、不存在 404、已登录 `total=24`、详情 7 天时间线、MCP `trips_list` 返回 24 条 |

迁移前先在 SQLite 演练库上用真实数据跑过整链路：首次 24 新建，二次 0 新建 / 24 更新
（幂等），跨用户 `trips=0` / `detail=None`。源数据体检结论：零唯一键冲突、零字段超长、
日期格式全部合规、零孤儿记录；4 条无 `start_date` 的行程归入「未填日期」。

---

## 0.8.39（2027-01-02）

**修 0.8.38 遗留的 MySQL 方言缺陷：`trip_` 四表在单库上建不出来**

0.8.38 的 `trip_` DDL 是照搬 triplog 原 SQLite 库的写法：

```sql
created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
```

在 SQLite 侧没问题，在 MySQL 侧是**两条独立的死路**：

1. `TEXT` 列不允许带默认值（MySQL 8.0.13 起才允许表达式默认值，且仅限常量表达式）；
2. `NOW()` 属非确定性函数，不允许出现在 `DEFAULT` 表达式里（`ERROR 1067 Invalid
   default value`），`DATETIME` 列的当前时间只能写成 `DEFAULT CURRENT_TIMESTAMP`
   这一特例语法。

结果：`dailylog_migrate.py` 用管理凭据执行到第一张 `trip_trips` 就中断，
后面三张表、七个索引全部不会创建，迁移脚本再报"目标表缺失"。

### 修复

- `docs/schema.sql`：`trip_` 四表的时间列统一改为
  `DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP`，与 `user_mcp_apikeys` 同一口径
  （该写法 SQLite 与 MySQL 都接受，不依赖任何方言函数）。
- `scripts/dailylog_p3_trip_scope.sql`：复核语句原本写死 `SHOW GRANTS FOR
  'dailylog_shop'@'%'`，而实际账号是 `@127.0.0.1`，执行到复核对必然 1141。
  改为复用前面查出的 `@uhost`。授权动作本身是幂等的加法语义，可重复执行。
- `scripts/migrate_triplog.py`：
  - 未显式设置 `SHOPLOG_ROOT` 时默认指向生产运行目录 `~/myapp/dailylog/shop`。
    原来会回退到仓库根，配置缺失导致 engine 缺省成 `sqlite`，迁移"成功"却写进了
    仓库里的空库；现在开头就打印实际目标（engine / database / host:port），
    非 MySQL 直接告警。
  - 表存在性检查改为捕获异常。原来判断 `fetchone() is None`，而两种后端的
    "表不存在"都是抛异常，这个分支永远进不去，报错信息指向不了真正的原因；
    现在一次性列出全部缺失表并指明要执行的两个脚本。

### 验证

- `scripts/run_tests.py` 248 / 0 通过。
- MySQL 侧用 `PREPARE` 做过语句级语法校验：7 条 `CREATE INDEX` 全部通过；
  4 条 `CREATE TABLE` 因业务账号无 DDL 权限返回 1142（预期），需管理凭据实建。

---


**旅游记录（原独立项目 triplog）并入 DailyLog：第三个顶栏 Tab**

原 triplog 是独立站点（8087、自带 SQLite、无用户体系）。这次并入 DailyLog，
遵循与购物 / 水电费完全一致的口径：**共用用户体系、共用设置页、共用 MCP 凭据、
单库单前缀**。

### 形态选择

并入主站进程（`dailylog-shop`），而不是再起第四个服务。理由：trip 只有两个只读
查询接口，为它单开进程、单开端口、单开配置，换不来隔离收益（没有长任务、没有
独立权限域），却多一份部署面与故障面。进程仍是三个，Tab 变成三个。

### 数据模型

- `docs/schema.sql` 新增 `trip_` 前缀四张表：`trip_trips` / `trip_days` /
  `trip_items` / `trip_attachments`，结构对齐原 triplog，**多一列 `user_id`**。
- 归属模型与水电费不同：行程是**个人**数据，不是家庭共享数据。所有查询带
  `user_id` 条件；查别人的行程返回 404（不用 403，避免探测存在性）。
- `scripts/dailylog_p3_trip_scope.sql`：给 `dailylog_shop` 补 `trip_*` 四张表的
  `SELECT/INSERT/UPDATE/DELETE`（业务账号是逐表授权，新前缀必须显式 GRANT；
  仍不授 DDL，结构变更只走管理凭据）。

### 后端

- 新增 `scripts/trips.py`：`api_trips` / `api_trip_detail` / `api_stats`，纯业务查询，
  方言无关（`?` 占位由 `shared.db` 翻译）。
- `scripts/server.py`：`GET /api/trips`、`GET /api/trips/{id}`，鉴权沿用统一入口
  （Cookie `dailylog_token` 或 Bearer API Key）。
- `scripts/mcp_tools.py`：新增 `trips_list` / `trip_get` 两个工具，走主站 `/api/mcp`
  同一套 apikey，进程内回环复用同一条鉴权链路。

### 前端

- `site/trip/{index,trip,report}.html`：三个页面从 triplog 迁入，改造成 `/trip/`
  前缀 + `?id=` 参数，统一引入 `/uni-nav.js`；401 一律跳 `/login.html?next=...`，
  不再把 401 当业务错误显示。
- `site/uni-nav.js`：第三个 Tab「旅游记录」；`currentKey()` 先判 `/trip` 再判
  `/utility`；≤600px 用短标签（购物/水电/旅游），避免三个中文长标签把用户区挤出
  可视区（顶栏是 `overflow:hidden`，挤出去就点不到）。
- 页面路由不需要改 nginx：`/trip/` 落在主站 root（`site/trip/index.html`），
  与购物首页同一条静态规则。

### 数据搬迁

- 新增 `scripts/migrate_triplog.py`：SQLite（`~/myapp/triplog/data/triplog.db`）→
  单库 `trip_` 表。按 `(user_id, source, source_trip_id)` 判重，已存在则更新；
  行程日/条目/附件整段替换，重复导入不会累加。支持 `--dry-run` 与 `--username`
  （历史行程归属账号，默认 `xmcioy`）。
- 与 `dailylog_migrate.py` 分离：后者只做 DDL（需管理凭据），数据搬迁是 DML
  （业务账号有权限），混在一起会让「建表」顺带碰历史数据。

### 工具与自检

- `scripts/check_db_grants.py`：`check_role` 改为接受**前缀元组**，`dailylog_shop`
  同时负责 `shop_` 与 `trip_`；否则新前缀会被误判为「跨前缀越权写」。
- `scripts/run_tests.py`：新增「旅游记录：鉴权 / 结构 / 用户隔离 / 非法 id」用例，
  覆盖未登录 401、空库结构、非数字 id 400、不存在 404、跨用户不可见（列表 + 详情）。

### 验证

- `run_tests.py`：**248 通过 / 0 失败**（原 247 + 新增旅游记录用例）
- `utility/scripts/e2e_verify.py`：**58 / 58**
- `compileall`：通过

### 尚待执行（需管理凭据）

线上库的建表与授权还没执行：业务账号按设计没有 DDL 权限，管理口令不在仓库里。

1. `python3 scripts/dailylog_migrate.py --database dailylog`（建 `trip_` 四张表）
2. 用管理凭据执行 `scripts/dailylog_p3_trip_scope.sql`（补 GRANT）
3. `python3 scripts/migrate_triplog.py`（历史行程 → `xmcioy`）

三步跑完再下线旧的 `triplog` 进程与运行目录。

---

## 0.8.37（2027-01-02）

**服务日志行首加时间戳：区分「当前运行」与「历史异常」**

上一轮验收的遗留改进项。合并改名后，`logs/` 下的日志由 supervisord 捕获 stdout/stderr 写入并轮转（`stdout_logfile_maxbytes=50MB`、`backups=3`、`redirect_stderr=true`），轮转本身没问题，但**日志内容没有任何时间信息** —— 排查时只能靠堆栈里的仓库路径（旧仓 `ShoppingLog/` vs 现仓 `DailyLog/`）反推是哪个时代写的，无法按时间切分。

### 变更

- 新增 `shared/log.py`：`StampedStream` 透明包装 `sys.stdout` / `sys.stderr`，在**每个逻辑行起始处**插入 `YYYY-MM-DD HH:MM:SS ` 前缀。
  - 覆盖 `print`、第三方库输出、以及未捕获异常的多行 traceback（一次 `write` 内含多个换行时，后续行同样加前缀）；
  - 行内续写（无换行的多次 `write`）不重复加前缀；
  - 空写入不产生前缀或额外换行；
  - `install()` 幂等，线程安全（HTTP 多线程写同一流），其余属性经 `__getattr__` 转发给底层流。
- `scripts/server.py`：`main()` 首行调用 `log_util.install()`，覆盖 `dailylog-auth` / `dailylog-shop` / `dailylog-util` 三角色。
- `utility/auth_server.py`：`__main__` 首行调用 `shared_log.install()`。
- 命令行工具（`dailylog_shop.py` 等）不受影响：包装只在服务进程入口安装，CLI 输出保持原样。
- `scripts/run_tests.py`：新增 `log_stamp` 用例（前缀格式 / 行内续写 / 多行 traceback / 空写 / install 幂等 / uninstall 还原）。

### 不改的部分

- supervisord 侧的轮转参数不动（现有 50MB×3 已够用，问题只是缺时间戳）。
- `scripts/mcp_server.py` 的 stdio 模式**不装**包装：那是 MCP 协议通道，任何多余输出都会破坏 JSON-RPC 帧。

### 验证

- `run_tests.py`：**247 通过 / 0 失败**（原 246 + 新增 `log_stamp`）
- `utility/scripts/e2e_verify.py`：**58 / 58**
- `deploy_all.sh`：联合健康检查全绿（`DEPLOY_ALL_OK`，部署时 VERSION 仍为 0.8.36，bump 由 pre-commit 完成）
- 实机日志：重启后 `auth/logs/server.log`、`shop/logs/server.log` 新增行为 `2027-01-02 16:29:03 dailylog-auth v0.8.36 listening on 127.0.0.1:8786`，历史行保持无前缀，两代内容可直接按格式区分。

---

## 0.8.36（2027-01-01）

**补齐 0.8.35 遗漏的 9 处旧品牌（认证层当前架构描述）**

0.8.35 扫的是「注释/输出里的品牌名」，漏掉了 `unified_auth` 里把旧品牌当**架构主语**用的句子——这些描述的是「现在认证源是谁」，属当前事实，不是历史叙述，必须一并订正。

### 变更

- `utility/scripts/unified_auth.py`（7 处）：`调用 ShoppingLog 认证接口失败` / `把 ShoppingLog 返回的用户信息` / `校验会话 token（ShoppingLog 签发）` / `ShoppingLog 不可达` / `改密委托 ShoppingLog（唯一认证源）` / `以 ShoppingLog 为准对齐` 中的主语统一为「主站」；`统一后 UtilityLog 的 users 表不是认证源` 改为「统一后水电费子系统的用户表（`user_users`）不是认证源」。
- `utility/scripts/utility.py`（2 处）：`用户身份的唯一来源是 ShoppingLog 的 users 表` → `DailyLog 主站的 user_users 表`；`真正的密码校验在 ShoppingLog` → `在主站`。

### 保留

- `scripts/server.py:2107`「UtilityLog 的历史数据里 `user_id` 指向旧库 `user_users.id`」——历史数据说明。
- `shared/__init__.py:3`「原 ShoppingLog / UtilityLog 合并后的公共实现」——合并史说明。
- `shared/auth.py` 老账号 4 段哈希兼容、`docs/e2e/e2e_run.py` 对应用例名、`migrations/*` 与 `migrate_unified_users.py` / `import_local_apikeys.py` 的历史动作描述。

### 验证

- `run_tests.py`：**246 通过 / 0 失败**
- `utility/scripts/e2e_verify.py`：**58 / 58**
- `compileall` 通过

---

## 0.8.35（2027-01-01）

**代码层旧品牌与写死版本号收口（65 处）**

### 变更

- **注释 / docstring / 运行时输出里的 `ShoppingLog`、`UtilityLog` 统一到当前命名**：项目名 `DailyLog`、program 名 `dailylog-shop` / `dailylog-util`、子系统称谓 `水电费子系统`。涉及 `scripts/{db,deploy,deploy_all,mcp_server,mcp_tools,migrate,run,server,version,run_tests,bump_version.sh}`、`shared/config.py`、`utility/auth_server.py`、`utility/scripts/{db_backend,deploy.sh,e2e_verify,sync_site,test_db_backend,utility,unified_auth}`。
- **用户可见文案订正**：`unified_auth.ERR_AUTH_SOURCE`（认证失败时返回给前端的 401 提示）由「登录态由 ShoppingLog 统一提供」改为「登录态由 DailyLog 主站统一提供」。
- **运行时输出订正**：`run_tests.py` 汇总行 `[main] DailyLog 集成测试`、`auth_server` 启动横幅 `DailyLog utilities auth gateway`、`server.py` 生成的 `INITIAL_ADMIN.txt` 正文。
- **删除 docstring 里写死的过期版本号**（`0.2` / `0.3` / `0.4.1` / `0.5.2` / `0.5.4` / `0.5.5`）：这些数字与根 `VERSION` 长期脱节（当前 0.8.x），是第二处「版本号多源」；统一为「版本号唯一来源是仓库根 `VERSION`」，与 README 的处理口径一致。
- **修正两处事实错误**：`unified_auth` 原写「唯一用户源是 ShoppingLog 的 users 表（MySQL `shoppinglog.users`）」，实际是 `dailylog.user_users`；`auth_server` / `server.py` 里同样的「users 表」一并订正为 `user_users`。

### 保留原样（历史叙述，不应改）

- `utility/db/migrations/migrate_bill_tiers.py`、`migrate_family_share.py`、`migrate_unified_users.py`、`import_local_apikeys.py`：描述的是当时发生的历史迁移动作。
- `shared/auth.py` 的「UtilityLog 老账号 4 段哈希」兼容说明、`server.py` 的「UtilityLog 历史数据 `user_id` 指向旧库」、`docs/e2e/e2e_run.py` 的「3 段主站 / 4 段 UtilityLog」用例名。
- `utility/scripts/deploy.sh` 关于 monorepo 迁入的路径说明（`$HOME/project/UtilityLog` → `$HOME/project/DailyLog/utility`）。

### 验证

- `run_tests.py`：**246 通过 / 0 失败**（main 80 / utility 123 / mcp 43）
- `utility/scripts/e2e_verify.py`：**58 / 58 全通过**
- `deploy_all.sh --check-only`：`DEPLOY_ALL_OK`，三服务 RUNNING
- `python3 -m compileall` 与 `bash -n` 全部通过

---

## 0.8.34（2027-01-01）

**LICENSE 署名与项目名对齐**

### 变更

- **`LICENSE` 版权行 `UtilityLog Contributors` → `DailyLog Contributors`**：这份 MIT 许可是 0.8.31 从 `utility/LICENSE` 上移合并而来的，署名沿用了合并前的子系统名，与当前项目名不一致。年份 `2026` 保持首次发布年不变。

### 验证

- 仅许可证文本变更，无代码改动；版本号按仓库规则随提交递增

---

## 0.8.33（2027-01-01）

**第二轮审查：修 e2e 旧运行目录默认值、文档与代码口径三方对齐、补依赖声明**

### 修复（真实缺陷）

- **`utility/scripts/e2e_verify.py` 的 `UL_APP_DIR` 默认值仍是 `~/myapp/utilitylog`**（改名前的运行目录，已不存在）。不注入环境变量直接跑 e2e 时，MCP 子进程读不到 `db_config.json`，家庭共享与账单读写一批断言全挂（`MySQL backend requires config file: ~/myapp/utilitylog/db_config.json`）。默认改为 `~/myapp/dailylog/util`，独立执行恢复 58/58；此前只有部署脚本注入了该变量才通过，掩盖了这个问题。
- **`shared/auth.py` 的 docstring 与实际常量矛盾**：顶部写「会话 Cookie 名 ``shopping_token``」，而第 39 行是 `COOKIE_NAME = "dailylog_token"`。订正注释。
- **Cookie 名三方不一致**：`docs/ARCHITECTURE.md` 记作 `COOKIE_NAME="shopping_token"`、`README.en.md` 说 "The cookie is `shopping_token`"，与代码和中文 README 冲突，统一为 `dailylog_token`（历史名作为 `LEGACY_COOKIE_NAMES` 仅在登出时清理）。

### 修复（文档时效性）

- **README 版本号写死且严重滞后**：中文 `v0.8.14`（实际 0.8.32，落后 18 个 patch）、英文 `v0.7.2`。改为「见仓库根 `VERSION`」，杜绝再次漂移。
- **英文 README 的 Install 章节整体停留 0.7.2**：还在教 `scripts/migrate.py` + `nohup scripts/server.py` + 双入口 nginx。重写为当前形态：三 supervisord program、单入口 8088、`deploy_all.sh` 统一升级、数据库授权自检。
- **死链**：`README.en.md`、`docs/api.md` 指向已改名的 `docs/nginx.shopping.conf.example`，改为 `docs/nginx.single-entry.conf.example`；`README.en.md` 文档索引里该废弃模板的条目一并删除（文件已不存在，留着是无效索引）。
- **`utility/docs/API.md` 引用已删除的 `utility/scripts/deploy.py`**：改为中心化 supervisord 的 `dailylog-util` program，并注明独立进程模式已于 0.8.31 删除。
- **旧品牌标题 9 处**：`README.en.md`、`docs/DESIGN.md`、`docs/HEALTH-SCORE.md`、`docs/KNOWLEDGE-ARCHITECTURE.md`、`docs/api.md`、`docs/schema.md`、`utility/docs/{API,CODE_WALKTHROUGH,DESIGN}.md` 统一为 DailyLog；`docs/DESIGN.md` 的 `MySQL shoppinglog 库` 改 `dailylog 库`、克隆目录 `cd ShoppingLog` 改 `cd DailyLog`，项目叙述补「原名 ShoppingLog，0.8 起与 UtilityLog 合并」。
- **两个迁移脚本 docstring 的示例命令**用的也是旧运行目录，一并订正。

### 新增

- **`requirements.txt`**：仓库此前没有任何依赖声明，唯一必需第三方包 `PyMySQL` 与可选的 `pypdf`（PDF 账单解析）只存在于零散文档。中文/英文 README 安装步骤补 `pip install -r requirements.txt`，并说明纯 SQLite 后端零第三方依赖。

### 验证

- `run_tests.py`：main 80 / utility 123 / mcp 43，**246 通过 / 0 失败**
- `utility/scripts/e2e_verify.py`：**58 / 58 全通过**（修复默认路径后独立执行）
- `deploy_all.sh --check-only`：`DEPLOY_ALL_OK 0.8.32`，三服务 RUNNING，授权自检通过
- 三份 `supervisor.dailylog-*.ini.example` 与实际 `conf.d/dailylog-*.ini` 的 `environment` 变量名逐项一致；`docs/nginx.single-entry.conf.example` 与实际 nginx conf 的 21 个 location 结构一致
- Markdown 死链 0；`pyflakes` 仍只剩 2 处刻意保留（`scripts/db.py` 转发导出、`bill_parser` 的 pypdf 探测）

---

## 0.8.32（2027-01-01）

**统一 shell 脚本可执行位**

### 修复

- **仓库内 `*.sh` 的 git mode 不一致**：`scripts/{deploy,deploy_all,install-hooks,restart}.sh` 与 `utility/scripts/{deploy,ensure_service}.sh` 是 `100644`，而 `scripts/{bump_version,run,status}.sh`、`shared/deploy_common.sh` 是 `100755`。文档虽统一用 `bash xxx.sh` 显式调用、不影响现有流程，但 `./scripts/status.sh` 这类直接执行会 `Permission denied`。全部统一为 `100755`。
- 其中 `utility/scripts/ensure_service.sh` 的降级是 0.8.31 那次编辑误带入的（原本是 `100755`），本次一并恢复。

### 验证

- `git ls-files -s '*.sh'` 全部 `100755`
- `run_tests.py` 246 通过 / 0 失败

---

## 0.8.31（2027-01-01）

**全面清理：死代码 / 死入口 / 重复文档；修复改名遗留的默认值与守护脚本程序名**

### 修复（本轮审查发现的真实缺陷）

- **`utility/scripts/ensure_service.sh` 的 `SUP_PROG` 还是 `utilitylog`**：兜底看门狗用这个程序名去 `supervisorctl start`，而 supervisord 的 ini 里 program 名是 `dailylog-util` —— 一旦走到这条兜底路径就是「拉起一个不存在的 program」。改为 `${UL_SUP_PROG:-dailylog-util}`，注释里的旧品牌名一并订正。
- **`scripts/deploy.sh` 三处改名遗留默认值**：`DB_NAME` 默认 `shoppinglog`、`cfg.get("database")` 兜底 `shoppinglog`、launchd `LABEL=com.meria.shoppinglog`。配置文件缺失时会把库指到已删除的旧库，launchd 也会注册成旧标签。全部订正为 `dailylog` / `com.meria.dailylog`。
- **两个 git 钩子互相覆盖**：`scripts/install-hooks.sh` 装的是「版本号递增」，`utility/scripts/install_hooks.sh` 装的是「敏感信息扫描」，两者都写 `.git/hooks/pre-commit` —— 后装的把先装的整个替换掉，等于其中一个从未生效（本机装的确实是旧版，无敏感扫描）。合并为单一钩子：先扫描暂存区，命中真实路径 / 凭据 / 私钥 / 明文密码则阻止提交，通过后再递增版本号。扫描器从 `utility/scripts/pre-commit.py` 移到 `scripts/hooks/secret_scan.py`。
- **Basic realm 品牌字符串**：`UtilityLog Private` → `DailyLog Private`（仅 401 响应头文案，无行为变化）。

### 清理：死代码

- **零引用模块级符号 10 个**（全仓文本 + AST 双重复核后整段删除）：`shared/http.py` 的 `cache_headers` 与 `RouteTable`（路由表早已改用各服务的分发表）、`shared/auth.py` 的 `new_session_token` 与 `basic_auth_from_request`、`shared/db.py` 的 `reset_schema_cache`、`utility/auth_server.py` 的 `_now_str`、`bill_parser._first`、`unified_auth.unified_user_by_name`、`utility.py` 的 `owned_family_ids` 与 `load_bill_tiers`。
- **未使用导入 / 无用局部变量 30 处**：`pyflakes` 从 34 条降到 0 条（保留两处有意义的 `# noqa`：`scripts/db.py` 的转发导出、`bill_parser` 里探测 pypdf 是否可用的 `import pypdf`）。删局部变量时保留其调用的副作用（`require_user` 的校验、`make_user` 的建号、`conn.execute` 的写入）。

### 清理：死入口与重复文档

- 删除 `scripts/install-service.sh`（LaunchAgent 常驻，已被中心化 supervisord + `deploy_all.sh` 取代；`scripts/deploy.sh` 内部自带 launchd 兜底，不依赖它）。
- 删除 `scripts/push_via_api.py`（一次性事故工具：用 GitHub API 绕过不可达的 git 协议推清理后的历史，零引用）。
- 删除 `utility/scripts/deploy.py`（跨平台 Python 部署器，launchd / systemd / Windows 三路，现统一走 `deploy_all.sh` + `utility/scripts/deploy.sh`）。
- 删除 `utility/scripts/install_hooks.sh`（钩子已合并，见上）。
- 删除 `utility/db/migrations/migrate_multiuser.py`、`migrate_families_unique.py`（0.1→0.2 与 0.3.2 的一次性历史迁移，表名是无前缀旧名，对当前 `dailylog` 库无适用场景）。
- 删除重复文档：`utility/README.md`、`utility/README.zh-CN.md`、`utility/AGENTS.md`、`utility/CHANGELOG.md`、`utility/docs/TESTING.md`、`utility/docs/AI_AGENTS.md`。内容已被根 `README.md` / `docs/*` 覆盖，且仍在描述 8089 独立入口、`~/myapp/utilitylog` 运行目录、cron 看门狗等已下线的部署形态。
- `utility/LICENSE` 提升为仓库根 `LICENSE`（此前仓库根没有许可证文件，开源页面显示不出协议）。

### 保留说明（刻意不删）

- `utility/scripts/ensure_service.sh`：`utility/scripts/deploy.sh` 的 launchd 兜底分支仍在调用它，是活的兜底路径。
- `utility/db/schema.sql`：`utility/scripts/db_backend.py` 的 `schema_file_path()` 在 SQLite 后端会读它（测试与本地实例用得上）。
- `docs/e2e-*.json`、`docs/e2e-0.7.2-shots/`：历史验收证据，`docs/CHANGELOG.md` 与 `docs/TESTING.md` 有引用。

### 文档订正：旧库名 / 旧表名 / 旧端口

- `README.en.md`：ini 模板名（`supervisor.dailylog-auth|shop|util.ini.example`）、唯一用户源（`dailylog.user_users`）、长期凭据真相源（`dailylog.user_mcp_apikeys`）、迁移段主键口径，并把 `install-service.sh` 段换成 `status.sh` / `restart.sh` / `deploy_all.sh`。
- `docs/DESIGN.md`：常驻方式从 LaunchAgent 改为 supervisord + 三个 program 模板。
- `docs/MYSQL.md`：补迁备份命令（`mysqldump dailylog`，不再指向已删的旧库）。
- `docs/TESTING.md`：约束改为「不写生产库 `dailylog`」。
- `docs/api.md`：`/api/health`、`/api/version` 示例对齐真实返回（`dailylog-shop` / `0.8.30`，原为 `shoppinglog-api` / `0.5.3`）。
- `docs/schema.sql`：头注释从「ShoppingLog 0.2 + `-ushopping` + 旧库名」改为当前口径，并写明业务账号无 DDL 权限、建表走 `dailylog_migrate.py`。
- `config.example.json`：`database` → `dailylog`，`user` → `dailylog_shop`（否则首次部署会按示例指到旧库）。
- `utility/docs/API.md`：8089 独立入口 → 8088 单入口 `/utility/` 前缀；`ul_token` → `dailylog_token`；realm 文案。
- `site/settings.html`、`skill/shopping-log/SKILL.md`、`scripts/server.py`、`utility/auth_server.py`：注释与用户可见文案里的旧库名 / 旧表名 / MCP 服务名统一为 `dailylog`、`user_mcp_apikeys`、`dailylog-shop`。
- `scripts/status.sh`：8089 探测保留（用于发现残留监听），但输出与注释标明「已下线，非 false 即残留」。

### 验证

- `python3 scripts/run_tests.py`：**246 通过 / 0 失败**（main 80 / utility 123 / mcp 43）
- `bash scripts/deploy_all.sh --check-only`：`DEPLOY_ALL_OK`
- `pyflakes`（全仓 `*.py`）：0 告警（除两处刻意保留的 `# noqa`）

---

## 0.8.30（2027-01-01）

**修复水电费侧长连接污染导致的偶发 405；订正 MCP 端点与旧运行目录口径**

### 修复：4xx 响应污染 HTTP/1.1 长连接 → 偶发 `405 Method Not Allowed`

- **现象**：`deploy_all.sh --check-only` 间歇报 `单入口 /utility/ 返回 405`，而手工 `curl` 连测 30 次全是 302；nginx access.log 有真实 `GET /utility/ 405` 记录，同秒的 `/api/version`、`/login.html` 都是 200。
- **根因**：`utility/auth_server.py` 声明 `protocol_version = "HTTP/1.1"` 启用长连接，而鉴权失败分支（如 `POST /api/bills/upload`、`POST /api/mcp`）在读取请求体之前就返回 401，`Content-Length` 声明的字节留在 socket 缓冲区。同一条连接上的下一个请求解析 requestline 时读到这段残留，method 被解析成未知值，命中 `__getattr__` 的 `do_` 兜底逻辑返回 405。nginx 的 `upstream dailylog_util { keepalive 8; }` 会复用连接，脏连接回到池里后持续污染后续请求。
- **复现**：同一条 TCP 连接上 `POST /api/mcp`（body=`{}`）→ 401，紧接 `GET /` → 405（`Allow: GET, HEAD, POST, OPTIONS`）；对照组用不带 body 的 POST，下一请求正常 302。100% 稳定复现。
- **修复**：`shared/http.py` 的 `send_bytes` 对 `status >= 400` 显式发送 `Connection: close` 并置 `close_connection = True`，错误响应一律掐断连接，脏连接不可能回到复用池。`send_json` / `send_empty` / `send_error_json` 都经由它，覆盖全部错误响应。
- **影响面**：购物侧 `scripts/server.py` 响应 `HTTP/1.0`、每个请求都关连接，本来就免疫；本次改动对它是空操作。
- **回归**：`utility/scripts/test_http_methods.py` 新增 `probe_keepalive_poison`，断言 401 必须带 `Connection: close`，且同连接后续请求不得出现 405。

### 订正

- `~/.workbuddy/mcp.json` 的 `dailylog-util` 端点由 `/utility/mcp` 改为 `/utility/api/mcp`，与 `docs/MCP.md` 口径一致（仍保持 `disabled: true`，Bearer 凭据未改动）。
- `docs/e2e/seed_test_db.py` 默认生产配置路径由已删除的 `~/myapp/shoppinglog`、`~/myapp/utilitylog` 改为 `~/myapp/dailylog/shop`、`~/myapp/dailylog/util`。
- `docs/KNOWLEDGE-ARCHITECTURE.md`、`skill/shopping-log/SKILL.md` 的运行目录口径同步到 `~/myapp/dailylog/{shop,util}`。

### 修复：部署链路（`deploy_all.sh` 全链路走通）

按审查结论重跑部署时逐层暴露的阻断项，逐条修掉：

| 位置 | 问题 | 修复 |
|---|---|---|
| `scripts/deploy_all.sh`、`scripts/restart.sh`、`utility/scripts/deploy.sh` | shell 变量名紧跟中文全角标点（如 `$cfg（`）被解析为未定义变量 → `unbound variable` | 7 处改为 `${var}` |
| `utility/db/schema.mysql.sql` | 文件里仍保留跨前缀的 `user_users`、`api_tokens`、`user_settings` 建表段，业务账号对 `user_` 前缀无 DDL 权限 → `ERROR 1142` | 删掉三段，只留 7 张 `util_` 表；结构变更统一走 `scripts/dailylog_migrate.py` |
| `utility/scripts/deploy.sh` `apply_schema()` | MySQL 对 `CREATE TABLE IF NOT EXISTS` 的**已存在**表仍校验 CREATE / REFERENCES 权限，整份 schema 喂给业务账号必失败 | 先查 `information_schema.tables`，只执行缺失表；全部存在则跳过 |
| 同上 `run_migration()` | 迁移脚本在运行目录执行 → `ModuleNotFoundError: No module named 'shared'`（`shared/` 在仓库根，运行目录是平铺副本） | 迁到源码仓 `REPO_DIR` 执行，`UL_APP_DIR` 仍指运行目录，数据位置不变 |
| `utility/db/migrations/migrate_family_share.py` | 无条件执行含 `REFERENCES util_families` 的 DDL，表已存在仍触发 1142 | 表存在则跳过 DDL，只做数据回填 |
| `utility/db/migrations/migrate_bill_tiers.py` | `BILL_TABLES` 用旧裸名 `bills_water` 等，而脚本后半段已硬编码 `util_bills_electric` / `util_bill_tiers` → `Table 'dailylog.bills_water' doesn't exist` | 表名统一为 `util_` 前缀 |
| 同上 `write_supervisor_program()` | 程序名仍是改名前的 `utilitylog`，与 `dailylog-util.ini` 同时被纳管，两个进程抢 8099，后起的必进 `BACKOFF` | 程序名改 `dailylog-util`；**已存在的 ini 不再覆盖**（内含本机维护的内部共享密钥与源码仓 cwd）；首次生成时 cwd 指向源码仓 |
| 同上 `verify()` | 仍按旧架构探测已下线的 8089 独立站点（一排 `000000`）和裸表名（`users`/`api_tokens`/`families`… → 恒报「核心表缺失 8」） | 改为单入口 8088 + `/utility/` 前缀 + `/utility/api/mcp`，端口未监听则跳过；核心表清单改 `util_` 实际表名 |
| 同上 `run_unit_tests()` / `run_e2e()` | 从运行目录执行，同样缺 `shared` | 改为从源码仓执行；单元测试另加干净环境（`env -u UL_BACKEND -u UL_APP_DIR ...`），否则「默认 sqlite」「环境变量优先」等用例必然误判 |
| 同上 `NGINX_PORT` / `DB_NAME` | 默认值仍是 `8089` / `utilitylog` | 改为 `8088` / `dailylog` |

### 修复：端到端验证与统一认证架构对齐

`utility/scripts/e2e_verify.py` 停留在 0.7.0 之前的模型（本站自己注册用户、自己登录），改造后与「用户体系归 dailylog-auth」一致：

- 临时用户准备改走主站 `POST /api/register`（8786）。util 账号对 `user_*` 只有 SELECT，本地 CLI `register` 会 `ERROR 1142` —— 这是权限隔离的设计结果，不是缺陷。
- 登录改走主站 `POST /api/login`（只认 JSON 正文）。`dailylog_token` 作用域是主机级、不带端口，所以同一 CookieJar 对 8099 的请求会自动携带；直连 8099 的 `/login` 在 0.7.0 之后只会 302 到主站登录页。
- 清理拆两段：业务表用 util 账号删；`user_users` 换 auth 的库账号删，否则清理静默失败、e2e 临时用户越积越多。
- 删除 `newtok` 死代码：该变量从未定义（0.8.7 下线 `/api/tokens/reset` 后遗留），一旦执行就 `NameError` 中断整个 e2e。
- 三处断言订正：`/api/bills` 只有 POST（GET 是 404，鉴权验证改用无 Cookie 客户端的 `/api/me`）；Key 脱敏前缀是「前 5 + `***` + 后 4」；设置页已收敛到主站，本站访问只 302。

### 验证

- `scripts/run_tests.py`：main 80 / utility 123 / mcp 43，**246 通过 / 0 失败**。
- `utility/scripts/e2e_verify.py`：**58 / 58 全通过**（改造前 55/58，且中途被 `NameError` 直接打断）。
- `bash scripts/deploy_all.sh`：`DEPLOY_ALL_OK 版本 0.8.30 · 主站 :8787 · 水电费 :8099 · 单入口 :8088`。
- `bash scripts/deploy_all.sh --check-only` 连跑 3 轮无 405；nginx access.log 里 405 最后一条停在修复前，之后无新增。

---

## 0.8.29（2027-01-01）

**运行目录历史遗留文件清理；README / DESIGN 的运行目录口径同步到 DailyLog 单库现状**

`~/myapp/dailylog/` 下清理了 8 个已无引用的遗留文件（均在 `.gitignore` 覆盖范围内，不入库；
含数据的两项已先备份到 `~/myapp/backups/dailylog-runtime-cleanup-20270101-092036/` 并记录 sha256）：

| 文件 | 依据 |
|---|---|
| `util/.auth_tokens.json` | 旧令牌兜底存储；令牌早已迁到 `api_tokens` 表（该表亦已随旧库废弃），`auth_server.py` 不读取 |
| `util/.htpasswd` | 旧 Basic 认证凭据；鉴权已由 dailylog-auth 承接 |
| `util/auth_config.json.bak.20261230-175940`、`shop/config.local.json.bak.20261230-175940` | 一次性改配置留下的 .bak 副本 |
| `shop/shopping.db` | 0 字节旧 SQLite；后端已切 MySQL |
| `shop/.DS_Store` | Finder 元数据 |
| `shop/dashboard.html` | 旧独立看板页；不在 nginx root，无代码引用 |
| `shop/git-history-backup-20261027.bundle` | 一次性 git 历史备份；主仓库历史完整 |

文档同步（消除「运行目录还有 `.auth_tokens.json` / `.htpasswd`」的错误描述）：
`utility/docs/DESIGN.md` 的目录分离说明与运行目录树、`utility/README.md`、
`utility/README.zh-CN.md` 的运行目录表格；顺带把这两份 README 里残留的 `~/myapp/utilitylog`
改为 `~/myapp/dailylog/util`。`utility/scripts/deploy.py` / `deploy.sh` 的排除列表保留原样
（防御性排除，文件不存在也无副作用）。

## 0.8.28（2027-01-01）

**文档补注：DESIGN 里 0.4.1 的「Token 明文」条目加收敛说明**

`docs/DESIGN.md` 的版本演进列表记录的是当时行为，容易被误读为现状。给 0.4.1 那条补一句
限定：0.8.26 起 `/api/settings` 只回 `token_masked` / `apikey_masked`，明文仅出现在签发
通道（会话 token → `/api/login`；长期 Key → `/api/apikeys`、`/api/token`）。纯文档，无代码变更。

---

## 0.8.27（2026-12-31）

**设置入口收敛到顶栏真链接：页内 `#settingsBtn` 删除，e2e 断言同步到新行为**

0.8.7 之后顶栏「设置」已由 `site/uni-nav.js` 渲染成 `<a href="/settings.html">` 真链接，
但 `site/index.html` 还留着 0.7.2 时期的隐藏 `<button id="settingsBtn">`、`openSettings()`
函数和 `if(sb) sb.onclick=openSettings` 绑定。三者只互相引用，uni-nav 从不点击它
（它自己就带 `openSettings` 与 `a[href]`），属纯死代码，本次一并删除。

`docs/e2e/e2e_nav.py` 随之对齐：原断言是「点击设置打开主站设置弹窗」
（`dialogBefore` / `dialogAfter`）、「`#settingsBtn` 为隐藏节点」、「`settingsBtn` 绑定需判空」，
现在改为「页内无 `#settingsBtn`」+「顶栏 settings 是 `A` 且 `href=/settings.html`」+
「废弃元素已删除」。harness 不再点击设置，只读 `href` —— 点真链接会把 iframe 导航走，
后面「退出登录」那条断言就拿不到原页面了。

---

## 0.8.26（2026-12-31）

**凭据明文收敛到签发通道；index.html 最后一块设置死代码清掉；supervisor 重启参数统一**

### 一、`/api/settings` 不再回明文凭据，登录只回会话 token

改之前的明文出口有四处，其中三处是"随时可查"而非"签发时一次性交付"：

| 接口 | 改前 | 改后 |
|---|---|---|
| `GET /api/settings` | `user.token` + `user.apikey` 明文 | 只回 `token_masked` / `apikey_masked` |
| `POST /api/login` | `token` + `apikey` | 只回 `token`（并写 HttpOnly Cookie） |
| `POST /api/register` | `token` + `apikey` | 只回 `username`（前端注册完本来就跳登录页） |
| `GET /api/apikeys` | 本人可见完整 `api_key` | 不变（Key 管理页的正式出口） |
| `POST /api/token` | `token` + `apikey` | 不变（重置即轮换，新值必须当面交付） |

判定依据是"凭据能不能被顺手抄走"：`GET /api/settings` 是一次普通读接口，被 XSS / 共享机器 /
截图泄露一次就等于把长期 Key 交出去了；而登录与重置是签发动作，一次性交付是必须的。
唯一消费 `/api/settings` 明文的前端代码是 `site/index.html` 里 `openSettings()` 的
`return` 之后的死代码（见下节），删掉无行为影响；`site/settings.html` 走 `/api/apikeys`，
水电费侧不消费该接口。

### 二、`site/index.html` 的 `#settingsModal` 死代码彻底移除

0.8.7 把设置收敛到全站唯一 `/settings.html` 之后，`index.html` 里的弹窗只是"不再可达"，
HTML、CSS 与整套专属脚本一直留着。本次清理 355 行（HTML / JS 328 行 + CSS 27 行）：

- HTML：`#settingsModal` 整块（账号 / MCP Key / 改密码 / 用户管理四个区）；
- CSS：`#itemModal,#settingsModal` 合并选择器里脱掉 `#settingsModal`，另删掉已无任何元素
  使用的弹窗样式类 `.st-msg` / `.tok-label` / `.token-box` / `.st-sec` / `.st-hint` /
  `.modal-card.wide` / `.user-list` / `.u-row` / `.badge` / `.pub-pager` / `.st-check`
  （`.btn-row`、`.modal-card`、`.modal-head`、`.modal-body` 仍被新增/编辑弹窗使用，保留）；
- JS：`openSettings()` 里 `return` 之后的不可达分支、`NEW_KEY` / `escAttr` / `loadKeys` /
  `addKey` / `deleteKey` / `copyText` / `copyToken` / `savePassword` / `switchUserTab` /
  `loadUsers` / `userAction` 等弹窗专属函数，以及 `settingsClose` / `tokenCopyBtn` /
  `keyAddBtn` / `pwdSaveBtn` / `tabUsers` / `tabBin` / `sAllowReg` 七处 DOM 绑定和
  `ME_APIKEY` 变量。

**这些绑定必须先删元素再删绑定**：`document.getElementById("settingsClose").onclick=…`
在元素消失后会抛 `TypeError`，把后面整段事件绑定（新增记录、图片拖拽、遮罩关闭）一起中断
——这正是本次清理要连绑定一起处理的直接原因。删除后 `openSettings()` 只剩
`location.href = "/settings.html"`，顶栏隐藏的 `#settingsBtn` 触发点保持不变。

### 三、supervisor `startretries` 统一为 20

`dailylog-auth` / `dailylog-shop` 原来是 10，`dailylog-util` 是 20。三者在同一台机器上共享
MySQL 与 Python 解释器，启动失败的诱因相同（数据库还没起来、端口还在 TIME_WAIT、
解释器升级后首次冷启动慢），没有理由给 auth/shop 更少的重试次数——10 次失败后进程进入
`FATAL`，supervisor 不再自动拉起，反而要人肉介入。现统一为 20，
`docs/supervisor.dailylog-*.ini.example` 同步。

---

## 0.8.7（2026-12-31）

**设置合并为一个页面，凭据表合并为一套：全站只留一个设置入口、一套 API Key**

### 一、顶栏去掉「家庭账本」

`site/uni-nav.js` 里那句 `nav.appendChild(el("span","uni-brand","家庭账本"))` 删掉，
配套的 `.uni-brand` 样式（亮色 / 暗色 / 移动端隐藏三处）一并清理。顶栏最左不再是
一句品牌文案，而是直接进入「购物记录 / 水电费」两个 Tab —— 站点本身已经叫
ShoppingLog，再挂一个「家庭账本」既不属于任一 Tab，也和页面标题重复。

### 二、设置合并为全站唯一 `/settings.html`

改之前，点「设置」会按当前 Tab 分流到两套完全不同的界面：

| Tab | 设置落点 | 内容 |
|---|---|---|
| 购物记录 | `site/index.html` 内的 `#settingsModal` 弹窗 | 我的账号 / MCP API Key / 修改密码 / 用户管理 |
| 水电费 | `utility/site/settings.html` 独立页 | MCP API Key / 修改密码 / 家庭共享 |

同一件事（改密码、管 Key）在两个地方各写一遍，字段名、提示文案、成功后的行为都不完全一致，
改一处很容易漏另一处。现在统一：

- 新增 `site/settings.html`（全站唯一设置页），四块内容：**我的账号 / MCP API Key /
  修改密码 / 水电费 · 家庭共享**；
- `uni-nav.js` 的 `openSettings()` 不再按 Tab 分流，一律 `location.href = "/settings.html"`；
  `buildUserArea()` 里两个 Tab 的设置都是真链接（可中键新开、可复制网址），不再是「一个按钮 + 一个链接」；
- 水电费旧路径 `/utility/settings.html`、`/utility/settings` 由 `auth_server.py` 302 到
  `/settings.html`，旧书签继续可用；
- 旧 `utility/site/settings.html` 从仓库移除（git 历史可恢复）。

「家庭共享」是水电费独有业务，仍留在这一页，但不再是一个独立设置页——它只是设置页的最后一块。

### 三、凭据表合并：`utilitylog` 侧不再有自己的 Key 表

这是本次真正的结构性改动。`utilitylog` 库长期存在两张与实际鉴权无关的凭据表：

| 表 | 行数 | 实际用途 | 处置 |
|---|---|---|---|
| `api_tokens` | 8（7 条 `scope='session'` 历史会话 + 1 条 `scope='api'`） | 0.7.0 之前的本地会话；`scope='api'` 那把 0.7.1 已导入主站 | 下线 |
| `mcp_apikeys` | 1（`marvis-mcp`，已作为 id=9 导入主站） | 本地 MCP Key 留档 | 下线 |

改动前先核对过主站 `shoppinglog.mcp_apikeys` 已完整收编本地两条记录（id=9 对应本地
`013c5c25…`，id=10 `legacy-api-token` 对应本地 `api_tokens` id=178 的 `A9qr0_0e…`），
本地无任何「主站尚未收编的凭据」，因此可以安全下线。

代码层（`utility/auth_server.py`）：

- 删除 `ensure_auth_tables()` 中两张表的 DDL（MySQL / SQLite 两种方言各一段）；
- 删除本地 token 存取函数：`issue_token` / `revoke_token` / `issue_api_token` /
  `list_api_tokens` / `reset_api_token` / `token_user`；
- 删除本地 Key 存取函数：`list_mcp_keys` / `create_mcp_key` / `delete_mcp_key` / `_mask_key`；
- `auth_from_cookie()` 去掉「本地历史会话回退」，会话只认主站 `verify_session`；
- `_handle_logout()` 不再尝试删本地会话记录，登出就是清 Cookie；
- `GET /api/tokens`、`POST /api/tokens/reset` 返回 **410** 并指向 `/api/apikeys`
  （老客户端拿到空列表会误判「没配 Key」，给个明确出口比静默返回空更安全）；
- `db_backend.REQUIRED_TABLES` 去掉 `api_tokens`，旧库不再被要求补建这张表。

数据层：两张表 `RENAME` 为 `api_tokens_deprecated_0807` / `mcp_apikeys_deprecated_0807`
留档，**没有做物理删除**，随时可以改回原名回滚。下线前已 `mysqldump`
（`--skip-lock-tables --single-transaction`，`ul_app` 无 LOCK TABLES 权限）备份到本地。

下线后「一处吊销、两边同时失效」不再依赖两边各自的吊销状态：凭据只有主站一份，
`/api/apikeys` 与 `/utility/api/apikeys` 返回完全相同的结果，购物记录与水电费的 MCP
共用同一把 Key。

### 验证

- `scripts/run_tests.py`：**243 通过 / 0 失败**（main 80 / utility 120 / mcp 43）；
- 登录态实测：`/utility/api/me` → 200 `xmcioy`；`/api/tokens` 与 `/api/tokens/reset` → 410；
  `/api/apikeys` 与 `/utility/api/apikeys` 返回同一批 Key（id=10 / 9 / 1）；
  `/utility/api/families` → 200「浦发虹湾」；
- 真实浏览器（Edge 内核 + CDP，桌面 1280×800 / 手机 390×844 模拟）：
  顶栏文本为「购物记录 水电费 xmcioy 设置 退出登录」，**不含「家庭账本」**；
  两个 Tab 的设置都是 `A[href="/settings.html"]`；设置页四块内容完整、无横向溢出；
- 页面状态：`/settings.html` 200，`/utility/settings.html` 与 `/utility/settings` 302 到
  `/settings.html`。

### 遗留

- `site/index.html` 里旧 `#settingsModal` 的 HTML 与内部绑定仍保留（该文件 22 万字符，
  大范围删改容易引入回归），但 `openSettings()` 已改为跳转，弹窗不再可达；
- 两张 `_deprecated_0807` 表留档观察，确认无回滚需求后再物理删除。

---

## 0.8.6（2026-12-31）

**修主站启动竞态：数据库比应用晚起会一路撞进 supervisor FATAL，造成成片 502**

本节同时**补正 0.8.5 对 502 的判断**。0.8.5 当时只看到 `upstream prematurely closed`
（`/utility/data.js` 崩溃），据此认为 502 已随 DictCursor 修复消失。修完之后现场又出现
502，继续抓日志才拿到完整答案——502 有两个独立来源：

| 来源 | 现象 | 归属 |
|---|---|---|
| `/utility/data.js` 因元组游标抛 `TypeError`，未写响应即断连 | nginx 记 `upstream prematurely closed`，159 次 | **水电费侧**，0.8.4 的 DictCursor 修复解决 |
| **主站进程根本没起来**（8787 无监听） | nginx 记 `connect() failed (Connection refused)` | **主站侧**，本节修复 |

### 现场

2026-12-31 13:46 系统升级重启（macOS 27.3 → 27.3.1），时间线由三个日志交叉得到：

```
13:46:22  mysqld 启动（ps lstart 确认）        ← MySQL 起得慢
13:46:22  supervisord 解析 shoppinglog.ini
13:46:23  spawn shoppinglog → Connection refused
13:46:28  spawn → Connection refused
13:46:32  spawn → Connection refused
13:46:38  spawn → Connection refused
13:46:40  gave up: shoppinglog entered FATAL
```

`startretries=3`（水电费是 20，所以它活下来了）。**进入 FATAL 后 supervisor 不再自动拉起**，
8787 从此无监听，直到人工 `start`。这期间访问就是成片 502。

根因不是 MySQL 坏了，而是**启动顺序竞态**：数据库比应用晚起十几秒是开机常态，
但服务把它当成致命错误，抢跑 3 次就放弃。

### 修复

两个服务入口都加 `wait_for_db()`：启动阶段对数据库做**有限退避等待**
（默认 90 秒上限、3 秒间隔），连上就继续，超时才退出交给 supervisor 重试。
「数据库比应用晚起」从此不再是致命故障。

实测（隔离目录、指向必然连不上的 MySQL 端口）：

```
[startup] 数据库未就绪（第 1 次）：(2003, "Can't connect to MySQL server ...")；3s 后重试
[startup] 数据库未就绪（第 2 次）：...；3s 后重试
[startup] 数据库未就绪（第 3 次）：...；3s 后重试
```

进程持续存活，不再抢跑退出。该行为已加入回归测试。

### 现场恢复

`supervisorctl start shoppinglog` 后 8787 立即 200，`/api/version` 恢复。

### 仍待确认

- `shoppinglog` 的 `startretries=3` 与水电费的 `20` 不一致，属于配置层面的第二道防线，
  即使有 `wait_for_db` 也建议拉齐（改 supervisor 配置需确认）。
- `nginx.conf` 里 `error_log` 写了三条（同一文件不同 level），每条错误重复记录 6 倍，
  error.log 已 11 MB，排查噪声很大；清理需 reload 全局 nginx（影响所有站点）。

---

## 0.8.5（2026-12-31）

**修登录 / 注册页布局错位；复盘「莫名其妙 502」的根因**

### 一、登录页错位（Tab 与输入框挤在一起）

根因在布局模型，不在样式细节：`login.html` 的 `body` 是
`display:flex; align-items:center; justify-content:center`（flex 默认 `row`），
而 `uni-nav.js` 用 `document.body.insertBefore(nav, document.body.firstChild)`
把统一顶栏插成 body 第一个子元素。于是**顶栏和登录卡片变成两个并排的 flex item**，
Tab、用户名框、密码框横向挤在一行，手机上整页错位。

修复：

- `body` 改成 `flex-direction: column`（顶栏在上，卡片在下方）
- 卡片改 `margin: auto` 居中 —— column 布局下 `align-items` / `justify-content`
  只会把卡片顶到最上面，不能用来居中单个卡片
- 卡片 `max-width: calc(100vw - 32px)`，并加 `≤400px` 媒体查询收内边距，
  避免 340px 固定宽度在 320~375px 屏上贴边
- `register.html` 与登录页是同一套 CSS，同源问题一并修复

验证（真实浏览器，CDP `Emulation.setDeviceMetricsOverride` 精确视口）：

| 检查项 | 桌面 1280×800 | 手机 390×844 |
|---|---|---|
| 顶栏独立成行 | x=0 y=0 宽 1280 高 52 | x=0 y=0 宽 390 高 50 |
| 与卡片重叠高度 | 0 | 0 |
| 卡片水平居中 | 左右各 470 | 左右各 25 |
| 横向溢出 | 无 | 无 |

### 二、「莫名其妙 502」的根因

`/opt/homebrew/etc/nginx/logs/error.log` 中本项目相关错误统计：

| 类型 | 次数 | 说明 |
|---|---|---|
| `upstream prematurely closed connection` | 202 | 其中 **`GET /utility/data.js` 159 次** |
| `connect() failed (Connection refused)` | 195 | 服务重启瞬间，无法避免 |
| `auth request unexpected status: 502` | 45 | 已废弃的旧配置遗留，现行配置无 `auth_request` |
| `client timed out` | 13 | — |

**结论：502 不是网络问题，是 0.8.4 修的那个 bug 的另一个面。**
`/utility/data.js` 因 MySQL 元组游标抛 `TypeError`，后端未写出任何响应就断开连接，
nginx 记为 `upstream prematurely closed connection`，客户端看到的就是 502。
DictCursor 修复后该路径不再崩溃，502 随之消失（0.8.4 之后仅剩服务重启瞬间的
`Connection refused`）。

### 待确认（未改动）

`nginx.conf` 里 `error_log` 写了三条（同一文件，不同 level），每条错误被重复写入 6 次，
error.log 已膨胀到 11 MB，排查时噪声很大。清理需要改全局 nginx 配置并 reload
（会影响所有站点，不只是本项目），故留待确认后再动。

---

## 0.8.4（2026-12-31）

**修两个线上故障：MySQL 下水电费历史数据全空、点水电费莫名 501**

> 本版对应两次提交：`2dddadd`（DictCursor + 方法收口）、`d6632f0`（`do_` 前缀兜底）。
> 版本号由 pre-commit 钩子自动递增，故中间经历的 0.8.3 未单独成条。

### 一、MySQL 行对象退化成元组 → 账单明细全空（重构回归）

0.8.0 把水电费私有的 `db_backend.py` 抽成公共层 `shared/db.py` 时，MySQL 分支漏传了
`cursorclass=pymysql.cursors.DictCursor`：

```python
# 0.8.0 之前 db_backend.py:166（正确）
pymysql.connect(..., cursorclass=pymysql.cursors.DictCursor)

# 0.8.0 之后 shared/db.py（漏了）
self._conn = pymysql.connect(**(mysql_kwargs or {}))
```

`db_backend.get_conn()` 走的是 `row_mode="raw"`（直接用驱动原生行，注释里写的就是
"`sqlite3.Row` / pymysql `DictCursor`，均支持 `row['col']`"）。连接没有 DictCursor，
raw 模式就把元组游标直接交给业务层，于是：

- `user_id_by_name()` 第一行 `row["id"]` 抛 `TypeError: tuple indices must be integers`
- `/data.js` 与账单接口 500，前端拿到空列表 → **用户侧表现是「水电气历史记录全没了」**
- 同一原因还会打挂所有 `row["col"]` / `list(row.values())[0]` 写法

**为什么单测没拦住**：SQLite 侧 `row_factory=sqlite3.Row` 天然支持列名访问，测试默认后端是 SQLite，
MySQL 分支从未被覆盖。属典型「双后端只有一侧被测」的结构性盲区。

修复：`shared/db.py` 建连时 `kw.setdefault("cursorclass", pymysql.cursors.DictCursor)`
（调用方显式指定则不覆盖）；顺手把 `_execute_mysql` 里 `(cur.fetchone() or (0,))[0]`
改成 `_first_value()`，dict / 元组游标都能取首列。

数据本身没有丢：修复后 `dump_json('xmcioy')` 返回 37 条账单（水 8 / 电 20 / 气 9）、
家庭「浦发虹湾」owner 可见，`uid=4` 与主站 `shoppinglog.users.id` 一致。

### 二、未实现 HTTP 方法直接 501

两侧 Handler 只实现了 `GET` / `HEAD` / `POST`，其余方法落到 `BaseHTTPRequestHandler`
默认实现，直接回 `501 Not Implemented`。CDN 预取、浏览器预连接、监控探活都会发 `OPTIONS`，
用户侧表现是「点水电费就 501」。0.8.0 只补了 `HEAD`，OPTIONS 等仍在漏。

修复：`shared/http.py` 新增公共函数，两侧 Handler 统一收口——

- `OPTIONS` → `204` + `Allow: GET, HEAD, POST, OPTIONS`（不鉴权，预检通常不带 Cookie）
- `PUT` / `DELETE` / `PATCH` / `TRACE` → `405` + `Allow`（语义正确，不再是 501）

本站同源、无跨域需求，因此不带 `Access-Control-Allow-*`。

另外给两个 Handler 加了 `do_` 前缀兜底：`BaseHTTPRequestHandler.handle_one_request`
用 `hasattr(self, 'do_XXX')` 决定路由、缺失即 `send_error(501)`，显式列举永远列不全
（WebDAV 的 PROPFIND、代理的 CONNECT、各种自定义前缀）。现在任何未实现方法一律落到
`405 + Allow`，**501 在本服务里结构上不可能再出现**。

### 测试

- 新增 `utility/scripts/test_http_methods.py`：起两个真实服务（独立临时目录 / SQLite，不碰生产库），
  对 `/`、`/api/me` 做方法矩阵探测，断言 OPTIONS=204、PUT/DELETE/PATCH=405、任何方法都不是 501。
  已注册进 `scripts/run_tests.py` 的 utility 套件。
- `utility/scripts/test_db_backend.py` 增 `t_mysql_row_mode()`：用替身连接断言传给
  `pymysql.connect` 的 `cursorclass` 必须是 DictCursor（raw / wrap 两种模式），
  且调用方显式指定时不覆盖。
- 全量：**217 通过 / 0 失败**（0.8.2 为 158，新增 59）。

---

## 0.8.2（2026-12-31）

**销毁旧独立仓库，supervisor 配置按 0.8.0 模板重新落地**

0.8.0 把代码整合到一个仓库，但旧的 `~/project/UtilityLog` 还留在原地，
`utility/scripts/deploy.sh` 里仍保留「新路径找不到就回退旧仓库」的分支，
launchd 里还有一个指向**运行目录旧代码副本**的 `com.meria.utility-auth.plist`。
三者叠加的效果是：某天路径一变，可能在不知情的情况下跑起一份过期代码。0.8.2 把这条路彻底断掉。

### 删除旧仓库

- `~/project/UtilityLog` 已删除（移入回收站）。删除前做全量备份：
  `~/myapp/backups/UtilityLog-legacy-repo-20261231-080048.tar.gz`（1.8 MB / 232 个条目，
  其中 147 个 git 对象文件），需要历史可随时解出。
- 删除前已核对：`git diff f18fa37 HEAD:utility --diff-filter=D` 为空，
  即 monorepo **没有丢掉旧仓库的任何文件**；旧仓库工作区也是干净的。
  提交历史由 subtree merge 保留在主仓库，`git log -- utility/` 仍可追溯。

### 修掉三处「还会跑回旧代码」的通道

| 位置 | 改动 |
|---|---|
| `utility/scripts/deploy.sh` | 删除回退到 `~/project/UtilityLog` 的分支，改为明确报错并提示用 `UL_REPO_DIR` 指定 |
| `utility/scripts/e2e_verify.py` | `REPO` 默认值从 `~/project/UtilityLog` 改为 monorepo 内 `utility/` |
| `com.meria.utility-auth.plist` | 停用（改名为 `.disabled-20261231-080048`）。它指向 `~/myapp/utilitylog/auth_server.py`——运行目录里的旧代码副本，且 `KeepAlive`，与 supervisord 构成双托管隐患 |

### supervisor 重新落地

- **修模板错误**：`docs/supervisor.utilitylog.ini.example` 原写 `command=<PYTHON> auth_server.py --port <PORT>`，
  但 `auth_server.py` 只认 `UL_AUTH_PORT` 环境变量，没有 `--port` 参数。已改为无参 command +
  `UL_AUTH_PORT="<PORT>"`，并补了注释说明。
- 两份 ini 按模板渲染落地（原文件备份为 `*.ini.bak.20261231-080014`），`reread` + `update`，
  两个 program 平滑重启。渲染后占位符 0 残留，主站保留 `~/.local/bin` 在 PATH 里。

### 验证

- `scripts/status.sh` 全绿：VERSION 与两个 API 端点一致、supervisord alive、8787 / 8099 / 8088 监听、
  8089 无监听、`/login.html` 200、`/utility/` 302、`HEAD /utility/` 非 501、水电费 `/api/me` 401。
- 生产三把 Key 逐把打：`8787:200`、`8099:200`、`8088/utility:200`（新 supervisor 配置下）。
- 删除旧仓库后服务未受影响（进程 4358 / 4371 全程未重启）。

---

## 0.8.1（2026-12-30）

仅修正 CHANGELOG 中 0.8.0 条目对 `HEAD /utility/` 行为的描述（返回与 GET 一致的状态码，而非固定 200）。

---

## 0.8.0（2026-12-30）

**代码层整合：抽公共层 `shared/`、MCP 协议合并、启动与测试入口统一；进程数不变**

0.7.x 解决的是「一个网址、一套用户、一套凭据」，但实现上仍有大量重复：
密码哈希两套（3 段 / 4 段各写一遍）、Cookie 常量两处、JSON 响应工具两处、
MCP 的 JSON-RPC 分发两份（157 行 + 707 行）、部署与判活逻辑三份、测试入口两个。
0.8.0 把这些收敛成一份，**保留双进程**（理由见 `docs/ARCHITECTURE.md`：
库权限隔离、账单 PDF 解析的 CPU 隔离、故障域独立）。

### 公共层 `shared/`

| 模块 | 职责 | 取代了 |
|---|---|---|
| `shared/auth.py` | 密码哈希（生成 3 段 / 校验兼容 3、4 段）、会话 token、`shopping_token` 常量与 Cookie 属性、apikey 生成、内部通道校验（回环 + 常量时间比较） | `server.py` 里的 `hash_password` / `verify_password` / `_internal_guard`、`utility.py` 的 `hash_password`、两处 Cookie 常量 |
| `shared/http.py` | JSON / 错误响应、路由分发、静态文件服务、缓存头 | `server.py::_send`、`auth_server.py::_json` / `_json_err` |
| `shared/db.py` | MySQL / SQLite 连接工厂、占位符适配、行转字典、事务上下文 | 以 `utility/scripts/db_backend.py` 为基础提升，购物侧复用 |
| `shared/config.py` | 三份配置文件 + 环境变量覆盖，统一 Settings | 三处各自读文件 |
| `shared/mcp_core.py` | JSON-RPC 2.0、initialize / tools/list / tools/call、SSE、错误码、Bearer 钩子 | 两份协议实现合并，各自只留工具注册表 |
| `shared/deploy_common.sh` | 解释器选择、supervisor 判活、健康探针 | 两份 `deploy.sh` + `ensure_service.sh` 的重复段 |

### 其他

- **MCP 一套配置**：`/api/mcp`（购物工具组）与 `/utility/api/mcp`（账单工具组）共用协议层与同一凭据源，说明合并到 `docs/MCP.md`。
- **启动 / 部署 / 状态统一**：新增 `scripts/deploy_all.sh`、`scripts/status.sh`、`scripts/restart.sh`；两个旧 `deploy.sh` 改为薄封装，既有命令仍可用。
- **测试一个入口**：`python3 scripts/run_tests.py` 一次跑完主站单测 + 水电费单测 + MCP 协议测试。
- **版本号统一**：`utility/__version__` 改为读仓库根 `VERSION`（原先硬编码 `0.6.0`，与主站漂移）。
- **修**：`utility/scripts/deploy.sh` 的 `rsync --delete` 未排除 `backups/`，会把迁移与导入脚本的自动备份删掉 —— 已加排除。
- **修**：`HEAD /utility/` 原先返回 501（后端不支持 HEAD），现在返回与 GET 一致的状态码（未登录 302 → 登录页、已登录 200），静态资源正确带 `Content-Length`。

### 验证

- 统一测试入口：**158 通过 / 0 失败**（主站 80 + 水电费 35 + MCP 43）。
- `docs/e2e/e2e_apikeys.py`：**25 / 25 通过** —— 未登录 401、主站签发的 Key 两站 MCP 均可用、吊销后两站同时失效（含缓存清理回调）、两 Tab Key 列表同源、代理端点表单转 JSON。
- 拓扑：临时端口 18787（主站）/ 18099（水电费）/ 18088（模拟单入口），数据为生产库只读副本，全程未写生产库。
- 注：测试主站需设 `SHOPLOG_UTILITY_AUTH_BASE=http://127.0.0.1:18099`，否则吊销后的缓存清理回调会打到默认 8099；生产环境默认值 8099 正好正确。

---

## 0.7.2（2026-12-30）

**全站一条顶栏：Tab + 用户信息 + 设置 + 登录/退出，页面里不再有第二套用户区**

0.7.0 / 0.7.1 把用户与凭据统一了，但界面上还是各做各的：购物页有「设置 / 退出登录」，
水电费页有自己的 `.userbar`（欢迎语 + 设置 + 退出表单），两边样式也不一样。
0.7.2 把导航收敛成**一条全站顶栏**，所有页面共用 `site/uni-nav.js`。

### 顶栏（`site/uni-nav.js`，绝对路径 `/uni-nav.js` 引入）

- **左**：站点名 + 两个 Tab（购物记录 `/`、水电费 `/utility/`），当前 Tab 按
  `location.pathname` 判断并高亮（`aria-current="page"`）。
- **右**：`GET /api/me`（同域 Cookie）取当前用户。已登录显示 `display_name`（缺省回落
  `username`）+「设置」+「退出登录」；未登录只显示一个「登录」，跳
  `/login.html?next=<当前路径>`。**401 / 403 / 5xx / 网络失败一律按未登录渲染**，不弹窗、不报错。
- **退出登录**：调主站 `POST /api/logout`（`credentials: same-origin`），成功后跳
  `/login.html`。不再依赖 `/utility/logout`。
- **设置**：购物 Tab 触发页面内 `#settingsBtn`（打开主站设置弹窗，元素不在则跳 `/`）；
  水电费 Tab 直接跳 `/utility/settings.html`。
- **移动端优先**：`≤600px` 隐藏站点名，Tab 与用户区同行不换行（用户名 `text-overflow: ellipsis`），
  按钮统一 `36px` 触控高度；`≤360px` 连用户名也隐藏，只留 Tab + 设置 + 退出。
- **深浅色**：浅色为默认白卡片；`html[data-theme="dark"]` 下切换深底浅字。
- **层级**：`z-index: 40` —— 低于主站设置弹窗（95）/ 通用弹窗（90）/ toast（80），
  高于页面内 sticky 工具条（20），弹窗不会被顶栏遮挡。
- 只注入一条：已有 `#uniNav` 或脚本重复加载（`window.__uniNavLoaded`）都不再重复注入；
  顶栏是独立节点，不接管页面自己的 header 内容。

### 删除各页面重复的用户区

- `utility/site/index.html`：整块 `.userbar`（欢迎语 / 当前用户 / 设置 / 退出表单）与相关样式删除；
  header 从紫色渐变大色块改为**与购物站一致的浅色卡片风**（白底、细分割线、圆角），
  保留标题、副标题与「＋ 上传账单」。`DATA.user` 回填处加了判空，元素不存在也不抛错。
- `utility/site/settings.html`：删掉顶部「退出登录」链接（顶栏已有），页内「当前账号」与全部功能保留。
- `site/index.html`：移除可见的「设置」按钮与设置弹窗内的「退出登录」按钮 —— 退出全站只剩顶栏一个入口。
  `#settingsBtn` 以隐藏节点保留作为顶栏的触发点，`#logoutBtn` 删除。
- `site/login.html` / `site/register.html`：只显示站点名与 Tab，不渲染右侧用户区
  （避免未登录时出现指向自身的「登录」按钮）；`site/public.html`、`site/expiry.html` 按未登录态渲染。

### 兼容与回归

- 主站 `settingsBtn` / `logoutBtn` 绑定全部改为**取到才绑**，元素被删后不再抛
  `Cannot set properties of null`。
- 水电费前端 401 跳转仍指向 `/login.html?next=...`，没有回退成 `/utility/login.html`。
- 服务端零改动（仅核对 `POST /api/logout` 的方法与响应）。

### 验证（`docs/e2e/e2e_nav.py`，32 项全通过）

方法：`seed_test_db.py` 从生产 MySQL **只读复制**出 SQLite 测试库 → 临时端口起两套后端
（`18787` 主站 / `18099` 水电费）→ `docs/e2e/proxy.py` 模拟 nginx 单入口（`18088`）→
headless Edge `--dump-dom` 取**执行完 JS 的真实 DOM**，再用同源 iframe 在浏览器内真实点击顶栏按钮。

- 未登录：两个 Tab 顶栏都是「登录」，`href=/login.html?next=%2F`；`/utility/` 未登录访问
  `302 → /login.html?next=%2Futility%2F`。
- 登录后（真实 `POST /api/login` 拿 `shopping_token`）：两个 Tab 顶栏显示**同一个** `xmcioy`；
  购物 Tab 的「设置」是 BUTTON、点击确实打开主站设置弹窗（`#settingsModal` 由 off 变 on）；
  水电费 Tab 的「设置」是 `A → /utility/settings.html`。
- 「退出登录」真实发出 `POST /api/logout`（same-origin），响应
  `Set-Cookie: shopping_token=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0`，之后 `/api/me` 回 401，
  两个 Tab 都回到未登录态。
- 一页两套用户区已消失：水电费页 `.userbar` 与「欢迎，」均无，渲染文本里「退出登录」只出现 1 次；
  设置页保留「当前账号」；购物页无 `#logoutBtn`；重复加载脚本后 `#uniNav` 仍是 1 个。
- 排版实测（同源 iframe 读 rect）：`375×760` 下站点名隐藏、Tab/用户名/设置/退出同一行且全部落在视口内，
  两个按钮高 36px；`320` 宽下用户名让位、按钮仍可点；`1280` 宽下站点名可见、顶栏高 52px 单行。
- 删除元素无残留裸引用（grep + 运行时无 TypeError）。

报告：[docs/e2e-nav-0.7.2-report.json](e2e-nav-0.7.2-report.json)；截图：
[docs/e2e-0.7.2-shots/](e2e-0.7.2-shots/)（375px 两 Tab、1280px 两 Tab）。

---

## 0.7.1（2026-12-30）

**全站一套 MCP / CLI 长期凭据：主站签发与吊销，水电费侧全部复用**

0.7.0 统一了用户与登录态，但 `mcp_apikeys` 还是两边各一份、设置页各管各的 ——
同一台机器上的 MCP 客户端要在两个 Tab 里配两把 Key，吊销还得记得两边都删。
0.7.1 把长期凭据收敛成一份：**`shoppinglog.mcp_apikeys` 是唯一真相**。

### 主站新增内部端点（回环 + 共享密钥，只校验不签发）

- `POST /api/auth/verify-apikey`：入参 `{"api_key": ...}`，命中
  `mcp_apikeys(is_active=1)` 或 `users.apikey` 时返回该用户 `id/username/display_name`
  并更新 `last_used`。**入参走 body 不走 query**：Key 出现在 URL 会被访问日志与
  Referer 带走。未命中一律返回同一句 `401 {"error":"invalid api key"}`，
  不区分「不存在 / 已停用 / 用户被停用」，避免内部通道变成 Key 存在性探测器。
- `POST /api/auth/import-apikey`：历史 Key 收编专用（`username` + `api_key` + `name`），
  按 `api_key` 幂等 —— 已存在返回 `existed=true` 不动原记录。
- 两者都复用 `_internal_guard()`：只接受 `127.0.0.1/::1`、`X-Internal-Token`
  常量时间比较、通道未配置时整体关闭。

### 水电费侧只认主站

- `utility/scripts/unified_auth.py` 新增 `verify_apikey(api_key)`：调主站上述端点，
  **正向缓存 60s、负向 10s**，主站不可达时不缓存（避免一次抖动封 10 秒）。
  缓存键用 Key 的 `sha256` 摘要而非明文 —— 内存里不留可用凭据。
  未配置 `shoplog.internal_token` 时给出明确告警并禁用该通道。
- `utility/auth_server.py` 的 Bearer 通道改为 **只** 走 `verify_apikey`；
  本地 `mcp_apikeys` 与 `api_tokens(scope='api')` 不再作为鉴权源（`token_user()`
  里的 `mcp_apikeys` 回退分支已删除，否则吊销过的 Key 还能从水电费侧进来）。
  Cookie（`shopping_token`）与 Basic 通道保持 0.7.0 行为不变。

### API Key 管理端点改为薄代理

- `GET /api/apikeys`、`POST /api/apikeys`、`POST /api/apikeys/delete` 把请求
  （Cookie / Authorization / body）转发到主站同名接口，状态码与 body 原样返回，
  不再读写本地表。前端路径不变，旧 8089 入口与将来单入口行为一致。
- 唯一不"原样"的地方：body 是 `application/x-www-form-urlencoded` 时先转 JSON
  再转发（主站同名接口只吃 JSON，水电费前端历史上用表单发）。前端因此零改动。
- 主站不可达返回 `502`，不伪装成 401 —— 否则用户会以为 Key 失效而去重新配。

### 吊销即时生效（不留 60s 窗口）

- 水电费侧 `POST /api/internal/purge-apikey-cache`（回环 + 共享密钥）清空凭据缓存。
- 主站 `POST /api/apikeys/delete` 成功后 **best-effort** 调它（地址
  `SHOPLOG_UTILITY_AUTH_BASE`，默认 `http://127.0.0.1:8099`，超时 1s）。
  失败只影响时效（最多晚 60 秒），不影响吊销结果。
- 经水电费代理删除时，本进程删除成功即清缓存。
- 于是「任一处新增或吊销即时对两边生效」在正常路径上成立，不再是宣传语。

### MCP 端点路径别名

- 水电费除原有 `/mcp`（对外 `/utility/mcp`）外，也接受 `/api/mcp`，
  与主站路径一致，客户端两站可共用同一套 URL 规则。

### 历史凭据收编：`utility/scripts/import_local_apikeys.py`

```bash
python3 utility/scripts/import_local_apikeys.py --dry-run   # 只列计划，不写库、不备份
python3 utility/scripts/import_local_apikeys.py             # 先备份再导入
```

- 读本地 `mcp_apikeys(is_active=1)` 与 `api_tokens(scope='api'` 且未过期`)`，
  按 **username** 映射到主站用户 —— username 取自 `unified_users` 镜像表，
  历史 `users` 表只作回退。这一步不能省：0.7.0 迁移后同一个 `user_id=4`
  在镜像表里是 `xmcioy`、在历史表里却是 `deplogin`，照历史表解析会把 Key
  导到错的人身上（或 404）。
- 写入由主站代做（`ul_app` 没有 `shoppinglog` 库权限，不为导数据开跨库权）。
- **先备份**到运行目录 `backups/import_local_apikeys_<时间戳>.json`：只含
  Key 的 `sha256` 摘要与前缀、主站返回的 `id`（便于回滚），**明文不入备份**，
  文件权限 600。
- **幂等**：本地台账 `imported_apikeys`（存摘要）+ 主站按 `api_key` 去重，
  重复执行输出「无需导入」。
- 导入后本地两表只留档、不参与鉴权；吊销统一到任一 Tab 的设置页。

### 前端文案

- 主站设置页与 `utility/site/settings.html` 的 MCP API Key 区块都写明：
  「这套 Key 全站通用：购物记录与水电费的 MCP / CLI 共用同一把，任一处新增或吊销
  即时对两边生效。」

### 验证

**自动化端到端（临时端口 + 独立测试库，生产库只读复制，未写生产）**
`docs/e2e/e2e_apikeys.py`，25 项全部通过，报告 `docs/e2e-apikeys-0.7.1-report.json`（2026-12-30 20:22 复跑确认可重复）。

- 未登录 `GET/POST /utility/api/apikeys` → `401`。
- 主站 `POST /api/apikeys` 签发 K1 → 主站 `/api/mcp` `200`、水电费 `/utility/api/mcp` `200`
  （同一把 Key 两站通用）。
- 导入脚本：`--dry-run` rc=0 列出待导入且未写库；真跑 rc=0 新建 2 把、生成备份；
  备份文件中查不到任何旧 Key 明文；重复执行 rc=0「无需导入」。
- 测试副本里模拟的 0.6.x 本地旧 Key（`user_id=4`，靠 `unified_users` 解析成 xmcioy）
  导入后走水电费 MCP `200`、走主站 `/api/mcp` `200` —— 现役客户端不断线。
- 两个 Tab 的 Key 列表 id 集合完全一致（水电费端点读的是主站数据）。
- 水电费 Tab 用表单新建 Key → `200`，主站列表立即可见（表单→JSON 转换生效）。
- 吊销：购物 Tab 删除 K1 后两站同时 `401`（含水电费侧，验证 purge 回调）；
  水电费 Tab 删除 K2 后两站同时 `401`。

**0.7.0 回归无破坏**：在同一测试副本上把业务表 `user_id` 回退成迁移前状态后重跑
`docs/e2e/e2e_run.py`，34 项全部通过（`docs/e2e-0.7.0-report.json`）。
注：生产库已在 0.7.0 阶段完成迁移，直接从生产复制的副本是「迁移后」状态，
该脚本的迁移用例需要先把副本回退成迁移前状态才有意义。

**生产执行（2026-12-30 20:19，本机）**

- `import_local_apikeys.py --dry-run` → rc=0，待导入 2 把，均为 `xmcioy`
  （`mcp_apikeys id=1` 前缀 `013c5c25…5ba1`、`api_tokens id=178` 前缀 `A9qr0_0e…boO8`）。
- 真跑 → rc=0：备份 `backups/import_local_apikeys_20261230-201940.json`，
  新建 2 把写入主站（id=9、id=10），失败 0。
- 重启 `shoppinglog`（加载 0.7.1，`/api/version` → `0.7.1`）与 `utilitylog`。
- 主站库只读复核：`shoppinglog.mcp_apikeys` 中 id=9 `marvis-mcp`、
  id=10 `legacy-api-token`，均 `user_id=4 is_active=1`（主站设置页读的就是这张表）。
- 现有 utility Key 与旧 `scope='api'` Token：`8099 /api/mcp` → `200`、
  `8787 /api/mcp` → `200`（客户端无需改配置）。
- 主站侧新建临时 Key（id=12）：`8787` → `200`、`8099` → `200`；
  删除并触发 purge 后两边同时 `401`；临时 Key 已清理（残留 0 行）。

### 已知取舍

- 若直接用 SQL 从主站库删 Key（绕过 `/api/apikeys/delete` 接口），水电费侧的
  purge 回调不会触发，会出现最长 60 秒的窗口。用接口删没有这个问题。
- 水电费库的 `mcp_apikeys` / `api_tokens` 保留原数据不删（留档与回滚），
  它们不再影响鉴权 —— 看到它们还有活跃记录属于预期。

## 0.7.0（2026-12-30）

**一个站点两个 Tab：购物记录 + 水电费；monorepo 合并、统一用户体系、单域名单入口**

### 仓库合并

- UtilityLog 全量并入本仓库 `utility/` 子目录，用 subtree merge 保留完整提交历史
  （`git log --oneline -- utility/` 计 40 次提交，双亲 `2c1d525` + `2ef29c2`）。
  合并提交：`chore(monorepo): 合并 UtilityLog 到 utility/ 子目录`。
- 主站 `scripts/`、`site/` 位置不变，避免改动既有部署脚本与 nginx root。

### 统一用户体系

- **唯一用户源 `shoppinglog.users`**。水电费后端的 MySQL 账号 `ul_app` 没有 `shoppinglog` 权限，
  因此不跨库 JOIN，改为本机回环 HTTP 委托主站认证：
  - 会话校验 → `GET /api/me`（正缓存 60s、负缓存 10s）；
  - 口令校验 → `GET/POST /api/auth/verify-password`；
  - 统一用户清单 → `GET /api/auth/users`（迁移脚本用，只读语义）。
  - 三个内部接口都过 `_internal_guard()`：回环来源校验 + `X-Internal-Token` 常量时间比较，只校验不签发 token。
- 新增 `utility/scripts/unified_auth.py`，负责上述委托与缓存；未配置 `internal_token` 时 Basic 通道自动禁用并告警。
- **Cookie 统一为 `shopping_token`**（`Path=/; HttpOnly; SameSite=Lax`）。`utility/auth_server.py` 的
  `COOKIE_NAME` 改为 `shopping_token`，`LEGACY_COOKIE_NAMES=("ul_token",)` 只在登出时清除，不再接受。
- 水电费库新增 `unified_users` 镜像表（`id` / `username` / `display_name` / `is_active` / `synced_at`），
  登录成功后按主站 id 幂等 upsert；`utility.py` 的 `user_id_by_name()` 先查镜像表再退回历史 `users` 表。
- `verify_password()` 双向兼容：3 段 `pbkdf2_sha256$salt$hash`（主站，120000 次迭代）与
  4 段 `pbkdf2_sha256$iters$salt$hash`（老 UtilityLog）。
- 主站 `do_GET()` 补上 `/api/auth/users` 分支（此前只在 `do_POST()` 实现，导致迁移脚本取清单 404）。

### 存量 user_id 迁移：`utility/scripts/migrate_unified_users.py`

0.6.x 及以前，`families` / `family_members` / `bills_*` / `api_tokens` / `user_settings` / `mcp_apikeys`
里的 `user_id` 是**旧 `utilitylog.users.id`**；0.7.0 起必须等于主站 `shoppinglog.users.id`
（本机实测 `xmcioy`：旧 1 → 新 4）。不对齐的表现是「登录成功但家庭与账单全空」。

```bash
python3 utility/scripts/migrate_unified_users.py --dry-run   # 只打印计划，不写库、不备份
python3 utility/scripts/migrate_unified_users.py             # 先备份再迁移
```

- **按 username 映射**，不硬编码 id。主站没有同名用户的历史账号原样保留、不动数据。
- **执行前自动备份**到运行目录 `backups/migrate_unified_users_<YYYYmmdd-HHMMSS>.json`（`--no-backup` 可关）。
- **幂等**：已对齐的数据不重复处理；台账表 `unified_user_migrations` 记录每次映射，可反复执行。
- **两阶段 + 负 id 中转**：先把待搬数据挪到负 id，再落到目标 id，避免 id 空间交叉导致二次搬迁；
  占用目标 id 但主站不存在的占位账号，其数据移入负 id 保留区（只保留不删）。
- 迁移期间临时关闭外键约束（MySQL `FOREIGN_KEY_CHECKS=0` / SQLite `PRAGMA foreign_keys=OFF`），
  **提交前**自检中转区已清空，提交后恢复约束并区分「保留区」与「迁移前既有孤儿」（后者只提示、不算失败）。
- 报错文案与 `utility/scripts/utility.py` 保持一致：
  `error: user '<x>' not found (用户需在主站 ShoppingLog 注册，再用 migrate_unified_users.py 同步到 utilitylog)`。
- 主站不可用时 `--users-json <file>` 喂离线清单（格式同 `/api/auth/users`）。

### 前端双 Tab

- 新增 `site/uni-nav.js`：注入顶部「购物记录 `/`」「水电费 `/utility/`」两个 Tab，按 `pathname` 高亮，
  不读接口、不碰 Cookie。主站 5 个页面（`index` / `login` / `register` / `public` / `expiry`）与
  `utility/site/index.html`、`settings.html` 均已引入。
- `site/login.html` 新增 `safeNext()`：只接受站内绝对路径（拒绝 `//` 与反斜杠），登录后跳 `?next=`。
- `utility/site/*` 用 `API_BASE="/utility"` 与 `uApi()/api()` 包装，把页面里 `"/api/xxx"` 拼成 `/utility/api/xxx`；
  401 跳 `/login.html?next=<当前路径>`。
- 水电费子系统的独立登录/注册页下线：`/login`、`/register` 一律 302 到统一登录页。

### 部署（单域名单入口）

- 新增 `docs/nginx.single-entry.conf.example`：8088 单入口，
  `server_name swthing.mhyper.online shopping.local`；`location ^~ /utility/` 反代 8099 并剥前缀；
  `/api/` → 8787；`location = /uni-nav.js` 放行；旧域名 `swutil.mhyper.online` 对 `/utility/` 原样 301、
  其余 301 到 `swthing.mhyper.online/utility$request_uri`。
- 新增 `docs/supervisor.utilitylog.ini.example`：`UL_PUBLIC_PREFIX=/utility`、
  `UL_SHOPLOG_AUTH_BASE=http://127.0.0.1:8787`，源码指向 `$HOME/project/DailyLog/utility`，运行目录仍独立。
- `docs/supervisor.shoppinglog.ini.example` 补注：主站是唯一认证源，主站停掉会影响水电费的登录校验。
- `utility/scripts/deploy.sh` 支持 monorepo 路径：新增 `UL_MONOREPO_DIR`，`UL_REPO_DIR` 回退；
  `write_auth_config()` 幂等写 `$APP_DIR/auth_config.json`（不覆盖用户手填的键）；
  `verify()` 期望未登录页面 302 到 `/login.html?next=`。
- **线上生效配置本次未改**：`/opt/homebrew/etc/nginx/servers/` 下仍是双入口（8089→8099），
  supervisor 仍在跑旧代码与旧配置。切换步骤见 `docs/nginx.single-entry.conf.example` 与两个 supervisor 模板。

### 已知取舍

- 主站 `/api/logout` 只清 Cookie、**不作废 token**（该 token 与 CLI / skill 的 API Token 共用，
  网页退出不该把命令行一起踢下线）。因此手工重放旧 Cookie 仍能通过，浏览器侧 Cookie 已被清除，实际等同退出。
- `mcp_apikeys` 表在 SQLite 后端未定义，迁移脚本在 SQLite 下对缺失表容错跳过（MySQL 正常处理）。

### 验证

端到端验证在临时端口与独立测试库上真实执行（主站 `127.0.0.1:18787`、水电费 `127.0.0.1:18099`，
单入口模拟反代 `127.0.0.1:18088`）。**数据库为生产库的只读复制生成的独立 SQLite 副本，全程未写生产库
`shoppinglog` / `utilitylog`**；未 reload / restart 线上 nginx 与 supervisor，未改生效配置。

- 结果：**34 项全部通过 / 0 失败**（可复现脚本见 `docs/e2e/`，用法见 `docs/TESTING.md` §2.5）（明细见 `docs/e2e-0.7.0-report.json`）。
- 未登录：`GET /utility/api/families` → `401`（JSON 未登录错误）；`GET /utility/` → `302`
  `Location: /login.html?next=%2Futility%2F`，且带 `Content-Length: 0`（避免客户端挂起）；主站 `/api/me` → `401`。
- 统一登录：`POST /api/login`（xmcioy）→ `200` + `Set-Cookie: shopping_token=...`；
  同一 Cookie 访问主站 `/api/me` → `200 username=xmcioy id=4`，访问 `/utility/api/families` → `200`（跨 Tab 登录态生效）。
- 迁移脚本（测试副本）：`--dry-run` → `rc=0`，`xmcioy 旧 id 1 → 新 id 4，影响 45 行`，
  按表 `api_tokens 7 / bills_electric 20 / bills_gas 9 / bills_water 8 / families 1 / family_members 1`，
  合计 46 行（含占位账号 `deplogin id=4` 移入保留区 `-4` 的 1 行），**未写库、未备份**；
  真跑 → `rc=0`，备份 `backups/migrate_unified_users_20261230-111949.json`（54729 字节，7 个表/用户组合），
  `迁移完成：1 个用户、92 行已重映射`；再跑一次 → `rc=0`，`xmcioy` 台账已登记跳过，`无需迁移`（幂等）。
- 迁移后可见性：`bills_water` 的 `user_id` 分布由 `[(1, 8)]` 变为 `[(4, 8)]`；
  `/utility/api/families` 由 `[]` 变为 `['浦发虹湾']`；`/utility/data.js` 由 109 字节变为 46089 字节。
- 购物侧 CRUD：`POST /api/add` → 200（新 id）；`GET /api/items` 命中新增记录；
  `POST /api/update` → 200 且库中 `price=33.3`；`POST /api/delete` → 200 且该行已消失。
- 水电侧：`POST /api/bills` 新增（家庭 `浦发虹湾`、月份 `2026-12`）→ 200；`/api/bills/check` → `exists=true`；
  同月同类型未确认覆盖 → `409 duplicate=true`；带 `confirm_overwrite + replace` → 200 且金额改为 99.9；
  `POST /api/families` 新建家庭 → 200；家庭列表由 1 个变 2 个，`/data.js` 同时下发两个家庭及各自账单；
  `utility.delete_bill(id=65, user='xmcioy')` → `deleted=True`，库中剩余 0 行。
- 旧 `ul_token`：请求携带 `ul_token=deadbeef` → `401`（0.7.0 只认 `shopping_token`）；
  登出 `302` 且同时下发 `shopping_token=; Max-Age=0`（`Path=/` 与 `Path=/utility/`）与 `ul_token=; Max-Age=0`。
- 口令格式兼容：3 段主站格式校验通过、4 段老格式校验通过、错误口令拒绝（`True True False`）。

## 0.6.41（2026-12-14）

**修：部署脚本误判「supervisor 不可用」，回退 double-fork 与 supervisord 抢 8787 端口**

**根因：判活用的是全量 `supervisorctl status` 的返回码**

- 只要主机上有一个程序处于 STOPPED（本机 `scan-9092` / `scanconf-9094` 长期 STOPPED），全量 `status`
  就返回码 3，被脚本当成「supervisor 不可用」→ 每次部署都回退自己 double-fork 起进程，与 `supervisord`
  托管的那一份抢 8787，出现两套托管。
- 判活改为 `supervisorctl pid`（返回 0 即存活），再针对 `shoppinglog` 单独查 `status`：
  - `alive` 且已纳管 → `supervisorctl restart shoppinglog`；
  - `alive` 但未纳管 → `reread + update` 纳管后复查，仍未纳管则中止并提示检查 `conf.d/<PROG>.ini`；
  - 只有「找不到 supervisorctl / 没有 supervisord.conf」或「supervisord 真没在跑」才走 double-fork。
- 新增自检出口 `SHOPLOG_DEPLOY_PROBE=1`：只打印 `sup_mode=` / `prog_state=` 就退出，不重启、不 kill。

**验证**

- `bash -n scripts/deploy.sh` 通过；`python3 scripts/run_tests.py` **80 通过 / 0 失败**，其中新增 5 条「部署托管探测」
  覆盖「其它程序 STOPPED 时仍判 alive」的回归用例。
- 部署输出 `supervisor 托管中（shoppinglog 当前 RUNNING）` → `supervisorctl restart shoppinglog`，
  线上 `/api/version` = 0.6.41；`lsof -tiTCP:8787` 仅一个进程且 PPID = supervisord，无双托管残留。

## 0.6.40（2026-12-14）

**改：访问模型改为传统网站式公开访问——页面与静态资源全部放行，数据仍按用户隔离**

- 旧模型：未登录访问任何页面 / 静态资源一律 302 到 `login.html`，每新增一个免登录页面或静态目录都要在
  nginx 补白名单。现改为传统网站形态：页面公开可看，未登录看到引导态并被告知注册，登录后只看自己的数据。
- nginx：删除页面层 `auth_request` 与 `error_page 401 =302`，图片段匿名放行（含缓存头），`/data.js` 继续
  返回 403；接口段不变——未登录仍返回 401 JSON。
- 前端：`index.html`、`expiry.html` 取消 401/403 的整页跳转，改为顶部提示条 + 未登录引导态
  （去登录 / 去注册 / 逛公开广场），列表为空态、KPI 归零；新增、设置、导出 CSV、勾选用完等写操作
  未登录时只提示，不再跳转；退出登录与改密后同样切到未登录引导态。
- 同步修订 `docs/nginx.shopping.conf.example` 与鉴权分层约定（页面层零拦截 / 接口层按用户强隔离）。

**验证**

- 线上实测 `/`、`/index.html`、`/login.html`、`/register.html`、`/public.html`、`/shared.js`、图片均 200；
  `/data.js` 403；`/api/me`、`/api/items` 未登录 401 JSON。
- `python3 scripts/run_tests.py` **75 通过 / 0 失败**，其中新增 3 条「公开访问模型」用例。

## 0.6.39（2026-11-29）

**修：0.6.38 之后手机端仍报「图片太大，超过服务端上传限制」；并按需在上传前压缩大图**

**根因：局域网直连那条链路也有一道 1m 上限，0.6.38 只修了内层**

- 手机在家访问 `swthing.mhyper.online` 命中 `servers/cf-lan.conf` 的 443 server 块（局域网直连，
  绕过 Cloudflare Tunnel），该块同样没配 `client_max_body_size` → 默认 1m，**外层 server 先读 body**，
  内层 `shopping.conf` 的 50m 根本轮不到。所以「本地 8088 测通、手机上照样 413」。
- 现已给该 server 块补 `client_max_body_size 50m`。公网走 Tunnel 的链路命中 `shopping.conf` 的 50m。

**新增：前端上传前压缩（老板要求「大的就帮用户压缩一下」）**

- `site/index.html` 新增 `compressForUpload()` / `decodeImageFile()` / `canvasToJpegBlob()`：
  - 只处理 **>1.2MB** 的图，小图/截图不动（重编码反而可能变大）。
  - 用 `<img>` 解码（浏览器按 EXIF 方向自动摆正，不会压出「躺倒」的照片）→ canvas 重编码 JPEG，
    长边 2000 / 质量 0.85；产物仍 >2.5MB 再压一档（长边 1600 / 质量 0.7）。
  - 透明 PNG 转 JPEG 前铺白底，避免黑底。
  - 压完才比较体积，**只有真的变小才采用**；解不了码的（Chrome 里的 HEIC，浏览器不支持 HEVC 解码）
    原样上传交后端 sips 转码，不伪造结果。
  - 上传期间提示「正在压缩并上传…」，成功后显示 `已保存 N 张图片（已压缩 M 张（3568KB → 612KB））`。
  - `refreshImgName()` 改为 async，选图 input、编辑器选图、拖拽三条入口都走同一套逻辑。

**验证**

- 局域网 443 链路（`swthing.mhyper.online`，`--resolve` 到本机）：7.41MB 请求体 → **200 成功**（改前必 413）。
- 内联 JS `node --check` 通过；`/api/version` 返回 0.6.39。

## 0.6.38（2026-11-29）

**修：网页端传图报「图片上传失败：The string did not match the expected pattern.」（手机端必现）**

**根因：nginx 没配 `client_max_body_size`，默认只有 1m**

- 手机拍照原图 3~8MB，前端 base64 后膨胀约 1.33 倍直传 `/api/images`，请求体远超 1m，
  nginx 直接回 413 的 **HTML 错误页**；前端 `api()` 用 `r.json()` 解析 HTML 失败抛异常，
  Safari 的异常文案就是那句 `The string did not match the expected pattern.`。
  电脑端传小图/截图不会超 1m，所以只有手机端暴露。
- 本地实测复现：1.4MB 请求体 → `nginx/1.31.8 413 Request Entity Too Large`。
- 另一条同样会报这句的路径：登录失效时 `auth_request` 302 到 `/login.html`，
  fetch 跟随重定向拿到 HTML，`r.json()` 同样炸，且错误信息同样看不出原因。

**改动**

- `nginx`（`servers/shopping.conf`）：server 级 `client_max_body_size 50m`。
  注：413 在 nginx 读 body 阶段产生，实测 `error_page 413` 对它不生效（无法改写成 JSON），
  所以非 JSON 兜底放前端做。
- `site/index.html` 的 `api()`：改为先读 `text()` 再 `JSON.parse`，解析失败时按状态码返回中文错误
  —— 413 → 「图片太大，超过服务端上传限制」；重定向到登录页 → 跳登录并提示登录失效；
  其它 → 「服务端返回异常（HTTP xxx）」。**以后再出问题能看到真实原因，而不是 Safari 的原始报错。**
- `scripts/server.py`：`do_POST` 入口加 `MAX_BODY_BYTES = 64MB` 兜底，超限直接回 JSON 413，
  避免超大 body 撑爆内存（nginx 已拦一道，这里是第二道）。

**验证**

- 4.15MB payload（真实 HEIC 3.1MB，模拟 `IMG_0001.HEIC`）经 nginx → 上传成功，`converted: 1`。
- 6.84MB payload（3000×2000 JPEG 直传）经 nginx → 200。
- 68.7MB payload → nginx 413（前端会显示「图片太大」中文提示）。
- `scripts/run_tests.py` 72 项全通过。

## 0.6.37（2026-11-29）

**网页端 HEIC / HEIF 图片上传全链路支持（HEIC 主体随 0.6.36 上线，本次补齐 `.heif` 并收口后缀逻辑）**

**修：网页端选图 / 拖拽不认 HEIC，且 HEIC 会被原字节存成 `.jpg`（浏览器打不开、预览挂图）**

- 前端 `site/index.html`：`input[type=file]` 的 `accept` 补 `.heic,.heif`；新增 `isImageFile()`
  以「`type` 以 `image/` 开头 **或** 文件名后缀匹配图片扩展名」判定 —— Chrome 下 HEIC 的
  `File.type` 是空串，只靠 `image/` 前缀会被整批过滤掉（选完弹「没识别到图片」）。选图与拖拽共用该判定。
- 上传时把原始文件名一并以 `filenames` 字段带给后端（网页 `/api/images`、MCP `upload_images` 都带）。
- 后端 `scripts/shop.py`：`store_images(paths, purchase_date, name, report, src_names)` 落盘前用
  `sniff_image_format()` **按文件头字节**判断真实格式（`ftyp` 主品牌属 HEIF 家族即 HEIC，AVIF 同理，
  `ftyp` 不在固定偏移时前 16 字节内再找一次）；HEIC/HEIF/AVIF 走 `convert_heic_to_jpeg()`
  转成 JPEG 再归档，转码顺序 **sips（macOS 原生）→ pillow-heif → ffmpeg**。
- **扩展名与字节必须一致**：转换成功落 `.jpg`；转换失败或嗅探不出格式时按原字节、原后缀保留
  `.heic`/`.avif`，不再出现「heic 字节顶着 .jpg 后缀」这种网页打不开的假图片。
- `scripts/server.py`：临时文件后缀改为按嗅探结果给（`_tmp_image_path`），`save_uploaded_images`
  增加 `filenames` 透传，`/api/images` 响应新增 `converted`（转码张数）与 `unconverted`（失败清单）；
  `/api/upload` 也改走 `_tmp_image_path` 并透传原始文件名。
- 未填商品名时用原始文件名当存档名（`2026-11-01_IMG_1106_1.jpg`），归档目录可追溯来源。
- 自测（`scripts/run_tests.py` 新增 2 例，独立临时实例 + 真 HTTP）：①真 HEIC（sips 现场从带字 PNG 生成）
  上传 → 返回 `.jpg`、落盘字节是 JPEG、PIL 可重新解码、本地 Vision OCR 读出图中「牛奶 / 15.80」、
  能正常挂到记录上；②伪 HEIC（`ftyp` 头 + 垃圾字节）与纯文本冒充 `.heic` 时，如实保留原字节与
  `.heic` 后缀并在 `unconverted` 里报告。全套 70 例通过。

**补（0.6.37）：`.heif` 扩展名支持 + 转码失败「按原名后缀如实保留」**

- 前端 `site/index.html`：提示文案补齐 HEIF，与 `accept="image/*,.heic,.heif"` 保持一致 ——
  ① 选图 / 拖拽的 alert 改为「支持 JPG / PNG / WebP / GIF / HEIC / HEIF 等格式」；
  ② 上传区说明改为「JPG/PNG/WebP/HEIC/HEIF，HEIC/HEIF 会自动转成 JPG」；
  ③ 转码成功提示改为「其中 N 张 HEIC/HEIF 已自动转成 JPG」，转码失败提示改为「.heic/.heif」。
- 后端 `scripts/shop.py` 新增 `fallback_original_ext()`：转码失败保留原文件时**不再硬编码 `.heic`**，
  改为按原始文件名后缀如实保留（`.heif` 就 `.heif`、`.heic` 就 `.heic`，统一小写）；
  仅当原名后缀缺失或与真实容器不符（如 HEIF 字节却叫 `.png`）时，才回退到容器对应后缀（`.heic` / `.avif`），
  保证「扩展名永远与真实容器一致」。
- 自测（`scripts/run_tests.py` 新增 2 例，全套 72 例通过）：
  ① **真 `.heif`**：本机 `sips` 的 `public.heif` 只可读不可写（`--formats` 无 Writable），故由 sips 生成 HEIC 后把
  `ftyp` 主品牌改写为 `mif1`（compatible brands 本就含 mif1），并用 sips 回读解码验证样本合法；上传后断言返回 `.jpg`、
  落盘字节为 JPEG、PIL 重解码为 JPEG、本地 Vision OCR 读图出字、`/api/upload` 直传同样落 `.jpg`；
  ② **伪 `.heif`**：`ftyp`+`mif1` 头 + 垃圾字节、以及纯文本冒充 `.heif`，均原字节原样保留且后缀仍为 `.heif`
  （不被硬改成 `.heic` 或 `.jpg`），并额外断言「HEIF 字节配 `.png` 名」时回退为 `.heic`。既有 `.heic` 用例保持不变。

## 未发布（MCP API Key 独立表，一用户多把）

**改：MCP apikey 从 `users.apikey` 单值升级为 `mcp_apikeys` 多 Key 表，与 UtilityLog 同构**

- 新增 `mcp_apikeys`（`id / user_id / name / api_key / is_active / created_at / last_used`），
  `api_key` 为 UUID4 唯一索引，`user_id` 普通索引，`name` 不再唯一（同一用户可多把）
- 鉴权：`Bearer` 先查 `mcp_apikeys`（命中刷新 `last_used`），再回退 `users.apikey` 兼容旧值
- 新增接口 `GET /api/apikeys`、`POST /api/apikeys`、`POST /api/apikeys/delete`（只允许操作自己的 Key）
- 网页「设置」面板改为多 Key 管理：输入备注名添加、列表看创建时间/最近使用、可删除
- **Key 不再「仅创建时可见一次」**：`GET /api/apikeys` 对本人直接返回完整明文 `api_key`（`prefix` 脱敏值保留兼容旧调用方），
  网页列表以等宽字体显示完整 Key 且可选中，每行带「复制」按钮（Clipboard API 失败自动降级到 `execCommand`，再失败提示手动选中复制）；
  管理员 `GET /api/users` 查看他人时仍只给 `apikey_masked`，脱敏逻辑不动
- `_send` 增加 `default=str` 兜底：MySQL 后端 `DATETIME` 返回 datetime 对象，原先 `json.dumps` 会 TypeError（SQLite 测不出来）
- 建表语句进 `docs/schema.sql`（启动时幂等执行），重启 / 迁移不丢 Key

## 0.6.34（2026-11-21）
**改：健康评分改为服务端 NRV 标准口径（GB 28050），并消灭「同款不同口味跳档」**

- 触发问题：糯糯铜锣烧两个口味营养表几乎一致（能量 1232 / 1226 kJ、脂肪 17.4 / 16.5 g），分数却是 40 与 64，差出一整档。核查结论：**不是公式抖动，是输入不对等** —— 浓厚生巧味有完整配料表（13 种添加剂 + 麦芽糊精 + 植物油），抹茶生巧味配料表三轮 OCR 冲突未落库，于是老公式里「有配料 → 一大批扣分、无配料 → 几乎不扣分」，缺数据的反而拿高分。
- **`scripts/health_score.py`：score_food 重写为 NRV 标准化公式**
  - 统一分母：GB 28050 的 NRV（能量 8400kJ、蛋白 60g、脂肪 60g、饱和脂肪 20g、碳水 300g、糖 50g、纤维 25g、钠 2000mg、钙 800mg），每项先换算成 NRV%，与包装上的 NRV% 列一一对应，可手算复核。
  - 限制项按 NRV% 扣分（钠/糖 0.45、饱和脂肪 0.30、脂肪/能量 0.20），有益项加分并单项封顶（蛋白 ≤8、纤维 ≤10、钙 ≤5，防止「高蛋白」把高油高钠零食托上良好档）；反式脂肪只要 >0 就重罚（WHO 建议摄入量为 0）。
  - 配料维度：添加剂种数分档扣分、油糖原料（PROCESS_RISK）、风险成分（RISK_INGREDIENTS）、配料前三位含糖/油，四项独立不重复扣。
  - **数据不完整封顶**：有营养无配料、或有配料无营养时，分数上限 59（C 档），理由里强制写「缺 X 表，评分不完整」并置顶 —— 不允许「少一张表反而分高」。营养与配料都没有时返回 `None`（原来会给 60 分「良好」，属虚高）。
- **新增 `scripts/health_group.py`：同款多口味对齐**
  - 同一 `product_group` 下的多条记录按「商品单元」看待：组内有完整资料的口味时，取其中最低分作为整组代表分，缺表成员继承；组内全缺表则取组内最低分统一。
  - 完整成员保留自身客观分，不做拉平（真实口味差异应当保留）；成员补齐缺失表后自动脱离继承、按自身数据重算。
  - 接入三处：`recalc_health.py --all`（批量为整库对齐，支持 `--dry-run` 预演，overrides 让预演与真跑结果完全一致）、`server.py` 的 `/api/add` 与 `/api/update`、`shop.py` CLI 更新。
- **`site/index.html`：删掉前端第二套评分口径**
  - `healthOf()` 原先是「有服务端分用服务端分，没有就用 shared.js 的 NRV 公式现算」，形成两条口径，同一条记录在页面与库里可能不同分。现改为只认服务端落库值，无分显示「未评分」；`shared.js` 的 `healthScore()` 标注 `@deprecated` 仅保留兼容引用。
- **实跑结果（真实库 50 条全量重算 + 分组对齐）**
  - 两口味 #61 / #62：40 / 64（C / B，跨档）→ **61 / 61（同 B 档同分）**，#62 理由注明「按完整资料口味 #61 评分代表，本口味缺表待补」。
  - 一批原先虚高的条目回落：#60 洁面乳 84→59（日化不应走食品高分）、#59 紫菜 83→99、#28 藜麦鸡排 79→92、#37 玉米粒 15→33（低于下限 5 分的硬压已取消，最低 5 分）。
  - 重算前全库评分快照已存 temp（`health_snapshot_before_nrv.json`），如需回滚可据此还原。
- **验证**：`run_tests.py` 66/66 通过（新增「同款多口味继承」用例）；`sync_site.py` 重新生成 `site/data.js`，实测 #61 / #62 均为 `health_score=61`、档次 B，继承理由正常展示。

---

## 0.6.33（2026-11-21）
**修：item 级原价 / 实付在网页上终于看得见（此前只有多次购买列表渲染原价）**

- 现象：录入时填了 `original_price` / `paid_price`（如糯糯铜锣烧原价 9.9、实付 7.5），卡片和详情都只显示 `price`，原价「录了但看不到」。
- 根因：前端唯一渲染原价的地方是 `phListHTML`（购买记录逐次列表），依赖 `purchases` 行；一次性录入没有 purchases 行，整块不渲染，item 级原价因此没有任何展示入口。数据本身在库里正常。
- **`site/index.html`（纯展示层，不改数据）**
  - 卡片价格区：`¥7.50 ~~¥9.90~~` 划线原价，下一行 `实付 ¥7.50 · 省 ¥2.40`；原价 ≤ 实价时不显示划线价，避免原价低于售价的脏数据显示成「涨价」。
  - 详情区新增「价格明细」折叠块：原价 / 实付 / 优惠 / 折扣（实付缺省时用实价推算，折扣按实付÷原价×10）。
  - 老记录（无原价且实付等于牌价）不新增任何块，保持原样，零回归面。
- **验证**：`run_tests.py` 65/65 通过；node 实跑 `cardBodyHTML` / `extraBlocks`，用真实 `site/data.js` 复核 #61/#62（原价 9.9 → 划线价 + 省 2.40 + 7.6 折）、#58（无原价 → 不显示）四类场景均符合预期。
- **顺带修测试污染线上数据**：`run_tests.py` 起的临时服务写入会触发 `refresh_site()`，而 `sync_site.SITE_DIR` 硬编码为源码 `site/`，导致跑一次测试就把真实 `site/data.js` 覆盖成 1 条测试数据。现在 `sync_site` 支持 `SHOPLOG_SITE_DIR`（默认不变，生产行为零影响），`run_tests.py` 两处 env 指向临时目录；复跑验证 `data.js` 的 md5 / mtime / 条数（50）测试前后完全一致。

---

## 0.6.32（2026-11-21）
**修：apikey 与登录 token 彻底分离，MCP 401 不再含糊（客户端不该反复重试）**

- 现象：AI 客户端把**登录 token** 当 apikey 填进 MCP 配置后，表现为「时好时坏 401」——登录一次 token 轮换，就再连不上；客户端只会不停重试重连，白烧 token，且看不出是 key 的问题。
- 根因：`/api/mcp` 与普通 REST 共用 `require_user`，Bearer 同时接受 `users.token`（会话）与 `users.apikey`（长期），两个语义不同的值等价可用。
- **服务端 `server.py`**
  - `get_user(handler, apikey_only=False)`：Cookie 只认 `token`（网页会话）；Bearer 默认先认 `token`（兼容既有脚本调 REST），`apikey_only=True` 时**只认 `apikey`**。
  - 新增 `require_mcp_user`，`/api/mcp` 改用该装饰器：Bearer 不是长期 apikey 一律 401，返回 `error_code=invalid_apikey` / `missing_apikey`，文案点名「必须填 apikey、不能用登录 token、请让用户提供新 key、不要重复重试」。
- **MCP 代理 `mcp_server.py`**：401 抛 `AuthError`，把「apikey 无效、停止重试、向用户索取新 key」写进报错正文，避免上层当作瞬时故障重连。
- **SKILL.md**：401 处置改为**立即停止**——不重试、不重装、不反复 `mcp_enable`，直接要用户提供新 API Key。
- **测试**：`run_tests.py` 新增「登录 token 走 MCP Bearer 必须 401 且带 invalid_apikey」，MCP 用例改用真实 apikey；65/65 通过。
- 线上复核（8088）：正确 apikey 200；错误 key / 登录 token 均 401 且返回同一明确文案。

## 0.6.24（2026-11-10）
**修：多口味商品被合并成一条记录（以 id=24 蜂小吉酥脆猪肉渣·双拼为样本）**

- 现象：一个商品两个口味（香辣味 80g + 烧烤味 80g，包装上两组配料表、两份营养成分表）只存了一条 `nutrition`，`flavors` 退化为字符串数组 `["香辣味 80克","烧烤味 80克"]`，口味自己的营养表/配料表全丢。
- 根因：`jsonify_fields` 对 `nutrition` 做 strict 归一（只留标准键），历史录入把第二个口味塞成嵌套键 `香辣味_每100克`，归一化时被静默丢弃；`flavors` 只 `json.dumps` 透传、从不校验结构；前端也只渲染顶层 `nutrition`。
- **服务端 `server.py`**
  - 新增 `normalize_flavors()`：统一成对象数组 `[{flavor, spec, nutrition, ingredients, ...}]`，字符串条目自动升级为对象；口味内挂 `flavors` 嵌套层级直接 400。
  - 新增 `extract_flavor_nutrition()` / `merge_flavors()` / `parse_flavors()`：写入时把 `nutrition` 里的口味嵌套表（如 `香辣味_每100克`）自动提升为 `flavors` 条目并告警，旧数据不再静默丢失。
  - `compute_health()`：多口味时逐口味 `score_food` / `score_cosmetic`，商品分取**最低分口味**，`health_reason` 注明来源口味。
  - 评分护栏：新增 `strip_health_override()`，`add` / `update` 一律丢弃调用方传入的 `health_score` / `health_level` / `health_reason` 并强制重算；只有管理员且显式 `force_health=true` 才允许人工复核分落库（`update` 另支持 `recalc=true` 强制重算）。
- **MCP `mcp_tools.py`**：`add_item` 显式暴露 `flavors`（对象数组 schema，含 `nutrition` / `ingredients` / `spec`）+ 描述写入「多口味铁律」；`update_item` 说明改为「传 flavors 要覆盖全部口味」并提示 `recalc`。
- **技能 `skill/shopping-log/SKILL.md`**：新增 4.1 节（判据 N 组配料表/N 份营养表 → 必须拆 `flavors`；禁止嵌套键凑数；各口味独立能量反算；回读校验长度与字段），第 6 节口味红线同步收紧。
- **前端 `site/shared.js` / `index.html` / `public.html`**：新增 `flavorTables()` / `flavorIngredients()` / `isMultiFlavor()`，多口味时按口味各渲染一张营养表 + 独立配料表（`.flavor-blk`）。原先多口味商品只显示一张表，第二个口味在页面上等于不存在。
- **数据修复**：id=24 已拆为 `flavors=[{烧烤味: 营养表+配料表}, {香辣味: 配料表}]`；香辣味独立营养表原值在历史归一化中丢失，现存原图只拍到正面与实物、无背面营养表，已在 `note` 标注待补拍回填。
- 测试：新增 `t_flavors_multi`（两口味独立营养/配料/评分取最低）、`t_flavors_legacy_nested`（嵌套子表自动拆 flavors 不丢数据）；`t_health_on_update` 按评分护栏新规则改造（普通用户传分被丢弃、管理员 `force_health` 才保留）。63/63 通过。

---

## 0.6.22（2026-11-08）
**修：网页编辑弹窗没有评分入口，评价看着也「改不了」**
- 现象：手机端编辑记录时找不到评分星级，评价改完刷新也不明显，用户判断为「评分和评价都不能改」。
- 根因：`site/index.html` 的编辑弹窗 `#stepFields` 只有评价 `#fReview` textarea，**从来没有评分控件**（`git log -S fRating` 为空，非回归而是功能缺口）；后端 `POST /api/update` 的 `allowed` 白名单与 `/api/add` 本来就支持 `rating` / `review`，数据层无需改动。
- **前端新增评分控件**：`#fRating` 滑块（0~5，`step=0.5`，保留 3.5 这类半星）+ `#fRatingStars` 星级预览（复用 shared.js 的 `starStr`）+ 数值文案 + 「清除」按钮（置 0）；新增 `setRating()` / `syncRating()` / `ratingValue()`。
- 控件所在行**不加 `.only-new`**，新增 / 编辑 / 复购三种模式都可见；`openEditModal` 回填 `it.rating`、`openAddModal` 归零、`pickReuse` 预填原评分。
- `submitItem` 的 `base` 增加 `rating:ratingValue()`（0 表示未评分，`starStr(0)` 不渲染星级）；复购分支同样带上 `rating`，避免「再买一次」时把已有评分带丢。
- 测试：新增 `t_update_rating_review`（半星落库、只改评分不清评价、只改评价不丢评分、0 分清零）与 `t_edit_rating_field`（控件存在、编辑态可见、回填与提交字段齐全），58/58 通过。

## 0.6.15（2026-11-07）

**修：录入链路要反复返工——营养键名不认、扩展字段改了不生效、站点数据不刷新、MCP 缺工具**

起因是连续几条记录（鳕鱼饼、香酥脆焦饼）每条都要人工补一遍。逐层查下来问题分散在
服务端、CLI 和 MCP 三处，任何一个环节错都要人工回补，看起来像「技能不好用」。

- **服务端 `server.py`**
  - 新增 `normalize_nutrition()`：`energy/protein/fat/carbs/sugar/sodium`、中文键、
    `kcal`、带单位字符串（`1484kJ` / `9.0g`）全部归一成标准键 `energy_kj/protein_g/...`，
    千卡自动 ×4.184。以前非标键名会静默丢弃，页面营养表空白、健康分偏低。
  - 修复 `update` 只在传了 `category` 时才写扩展表的问题：仅改 `nutrition_analysis` /
    `eating_method` 等扩展字段时会被静默跳过（接口却返回 ok）。
  - `add` / `update` / `delete` 写入后自动重建 `site/data.js` 并回传 `health_score`、
    `health_level`、`site`；新增 `POST /api/sync-site` 作为手动补救端点。
- **CLI `shop.py`**：`add` / `update` 补算健康分并按标准键归一化营养，与网站口径一致。
- **MCP `mcp_tools.py`**
  - 新增 `sync_site` 工具（手动重建站点数据）。
  - `add_item` / `update_item` 返回 `health_score` / `health_level` / `site_synced`，
    调用方可直接判定是否成功，不必再自行核对数据库或页面。
  - 删掉文件内重复定义的 `HANDLERS`（后一份覆盖前一份，导致 `tools/list` 有新工具、
    `tools/call` 却报「未知工具」）。
- **技能 `skill/shopping-log/SKILL.md`**：317 行 → 145 行，收敛为单链路
  `upload_images → add_item → 本地留档 → 腾讯文档`；删掉已无必要的 `shop.py`
  手工补写、`sync_site.py` 手跑、字段名排错等返工步骤，新增「故障排查」表。

## 0.6.14（2026-11-07）

**修：编辑记录时删单张图片，会误触发「删除整条记录」**

- 现象：编辑弹窗里点图片右上角 ✕ → 弹「确定删除「undefined」吗？该商品将从记录库永久删除」→
  确认后提示「删除失败：缺少 id」。图片预览确实消失了，但稍有不慎记录本身也会被误删。
- 根因：卡片上的 🗑（`class="del"` + `data-id`）和弹窗缩略图的 ✕（`class="del"` + `data-idx`）
  **共用同一个类名**，而全局点击委托（`document.addEventListener("click")`）把所有 `.del`
  都当成「删除整条记录」，于是拿 `undefined` 去 `POST /api/delete`。
- 修法：
  - 缩略图按钮改用独立类名 `.mini-del`（CSS `.mini .mini-del` 同步），点击时 `stopPropagation()`；
  - 全局 `.del` 委托加护栏：只处理带 `data-id` 的按钮，以后再有元素复用 `.del` 也不会误删记录。
- 测试：新增静态断言用例（缩略图不得复用 `.del`、全局委托必须校验 `data-id`），50 通过 / 0 失败；
  另用无头浏览器实跑两条路径确认：缩略图 ✕ 静默生效（2 张→1 张、无弹窗、保存后落库 1 张），
  卡片 🗑 仍正常弹确认并删掉整条记录。

## 0.6.13 / 0.6.12（2026-10-31）

仅文档与版本号同步：`README` 版本徽标跟进、修正「脚本会自动识别托管方式」一处笔误、
`deploy.sh` 存活探测改 `supervisorctl status` 的说明补进 changelog，无功能改动。

## 0.6.11（2026-10-31）

**修：deploy.sh 误判 supervisord 没在跑，退回双 fork 抢端口**

- 存活探测原来用 `supervisorctl pid supervisord`，但 supervisord 自身不在进程表里，
  这条恒定失败 → deploy 走「双 fork」兜底分支，于是 supervisord 托管的实例和 deploy 起的
  进程抢 8787 端口。改成用 `supervisorctl status` 探测 Unix socket 是否可用。
- 顺手把 deploy.sh / install-service.sh 里 `$VAR` 紧邻全角标点（`，`）的写法统一成
  `${VAR}`：macOS bash 3.2 会把全角符号并入变量名，`set -u` 下直接报 `unbound variable`。

## 0.6.10（2026-10-30）

**常驻方式改由 supervisord 托管（不再自己 nohup / double-fork）**

- 服务纳管：新增 `~/myapp/supervisor/conf.d/shoppinglog.ini`（符合本机 supervisord 的
  `conf.d/*.ini` 约定），进程名 `shoppinglog`，autostart + autorestart，
  日志仍写 `~/myapp/shoppinglog/logs/server.log`。supervisord 自身由 launchd 托管，
  所以整套链路是「开机自启 → supervisord → 各服务」。
- `deploy.sh`：重启前先识别托管方式，**supervisord 优先**（`supervisorctl restart shoppinglog`；
  第一次纳管时先放掉旧进程再 `reread + update`），其次 LaunchAgent（`launchctl kickstart`），
  最后是双 fork 守护进程兜底。健康检查改成轮询（最多 ~30s），DEPLOY_OK 会打印托管方式。
- `install-service.sh`：检测到 shoppinglog 已在 supervisord 里时直接让位并打印 `status`，
  避免 LaunchAgent 与 supervisord 两套托管抢 8787 端口。
- 仓库模板：`docs/supervisor.shoppinglog.ini.example`；README / README.en.md 第 5 步
  改成 supervisord 优先，保留 LaunchAgent 作为无 supervisord 机器的退化方案。
- 套路词清理：修正多处误植入的 "supervisorctl -c ~/myapp/supervisor/supervisord.conf" 尾缀。

## 0.6.9（2026-10-30）

**开机自启：LaunchAgent 托管链路补齐**

- `install-service.sh`：写 `~/Library/LaunchAgents/com.meria.shoppinglog.plist`
  （RunAtLoad + KeepAlive + 崩溃自动拉起），解释器自动挑「装了 pymysql 的那个」。
  之前脚本一遇 `launchctl bootstrap` 失败就把服务停在「已 kill 未重启」的状态，
  现在注册失败会先用守护进程方式把服务原样拉回来，并打印该在普通终端执行的两行注册命令。
- `deploy.sh`：检测到 LaunchAgent 已注册时改用 `launchctl kickstart -k` 重启，
  不再 kill 后另行双 fork（否则 KeepAlive 立刻重建的实例会与 deploy 起的进程抢 8787 端口，
  托管身份也被破坏）；没注册时行为不变。
- README：版本号同步到 0.6.9，第 5 步补 `--status` / `--uninstall` 与「必须在普通终端执行」提示。

## 0.6.7（2026-10-28）

**修：品类扩展表列漂移导致记录列表直接 500**

- 现象：打开个人页 / 调 `GET /api/items`、`GET /api/public` 时连接被服务端直接断开
  （客户端表现为 `RemoteDisconnected`）。任何有记录的账号都中招。
- 根因：品类扩展表的列定义有两份 —— `scripts/shop.py` 的 `EXT_SCHEMAS`（查询投影由它
  生成）和 `docs/schema.sql`（建表语句）。`beauty_items` 在 schema.sql 里少了
  `allergens / eating_method / standard_no` 三列，而 LEFT JOIN 的投影按 `EXT_SCHEMAS`
  生成，于是 SQLite 报 `no such column: beauty_items.allergens`。
- 修法：
  - `docs/schema.sql` 的 `beauty_items` 补齐三列；
  - `ensure_schema()` 增加「按 `shop.EXT_SCHEMAS` 给扩展表补列」的兜底，旧库（含两份
    定义不同步的库）启动时自动自愈，以后只改代码定义也不会再炸。
- 测试：新增 2 个用例（两份列定义一致性静态比对；美妆类字段存读回归），47 → 49 个，全绿。

## 0.6.6（2026-10-28）

- 运行环境升级到 Python 3.14（uv 管理）：`run.sh` / `deploy.sh` / `install-service.sh`
  的候选解释器首位改为 uv 的 `python3.14`，MySQL 模式依赖（pymysql）已在公共 site-packages 里。
- 终端 `python3` 默认指向 3.14.7（`~/.zshrc` 前置 `~/.local/bin`）。

## 0.6.5（2026-10-27）

- 仓库治理：压缩全部历史为单次提交（0.6.5 全量快照），旧历史已备份成 git bundle；
  删除早期 Markdown 方案的残留目录，运行数据统一留在 `~/myapp/shoppinglog`。

## 0.6.2（2026-10-24）

**健康评分收敛到后端 + 按健康档次筛选（A/B/C/D）**

- **健康评分改为服务端唯一权威**：`/api/add`、`/api/update`（改了营养或配料）都会调用
  `health_score.score_food` 并把 `health_score / health_level / health_reason` 写进库。
  以前只有走 OCR 的 `/api/upload` 才算分，MCP / 手工录入的记录三个字段全是 NULL。
  显式传 `health_score` 时以调用方为准（人工复核优先）。没有营养也没有配料时不硬凑分（非食品）。
- **新增 `health_grade`（A/B/C/D）**：后端按 `health_score` 统一换算（阈值 A≥80 / B≥60 / C≥40 / D<40），
  `site/shared.js` 的 `healthGrade()` 用同一套阈值，并有测试逐档比对防止两处漂移。
  档位名称同步为「优秀 / 良好 / 一般 / 需注意」。
- **按档次筛选**：
  - 个人页（`index.html`）工具栏新增「健康」下拉（全部 / A / B / C / D / 未评分），本地即时筛选；
  - 公开广场（`public.html`）新增 A/B/C/D/未评分 chips，走后端 `GET /api/public?grade=`；
  - MCP `list_items` 新增 `grade` 参数（A/B/C/D/none），返回值带 `health_grade`。
- **老数据补分**：新增 `scripts/recalc_health.py`（默认只补算未评分的，`--all` 全量重算，`--dry-run` 预演）。
- **修**：`/api/add`、`/api/update` 直接传 dict/list 形式的 `nutrition / flavors / purchase_history`
  会让 SQLite/MySQL 绑定失败、连接被直接断开（表现为 RemoteDisconnected）。新增 `jsonify_fields()` 统一序列化。
- 测试：新增 5 个用例（新增自动算分、无数据不给分、编辑重算、公开广场档次筛选、前后端阈值一致）。

**购买记录拆表 + 传图录入改造**

- **购买记录独立成表 `purchases`**：商品档案 `items` 与购买记录 1:N，一次购买一行。
  同款买 N 次不再复制 N 份商品信息，价格历史、复购次数、均价、总花费可直接算。
  - 旧库自动回填：每条已有 `items` 视为「买过一次」，生成首条 `purchases`（幂等，可重复执行）。
  - `items` 上的 `price / purchase_date / channel` 等保留为「最近一次购买」的冗余缓存，随写入同步。
  - `GET /api/items` 额外返回 `purchases / purchase_count / total_spent / avg_price / min_price / max_price / first_purchase_date / last_purchase_date`。
  - `POST /api/add` 传 `item_id` 即**复购**：只新增购买记录，未传的购买字段沿用上一次。
  - `POST /api/update` 改购买字段时同步最近一次购买（或 `purchase_id` 指定的那次）；删除商品级联清理购买记录。
  - `POST /api/purchase/delete` 删掉误记的**单次购买**，商品档案保留，缓存刷新为剩余里最新的那条；
    卡片购买记录每行带 ✕ 按钮。
  - MCP `add_item` 新增 `item_id` 参数，复购同样只新增购买记录。
- **传图录入改成真正两步**：选图（支持多选 / 拖拽）→ 图片立即归档并**自动本地识别**，
  识别完才展开第二步表单（识别到的字段标绿），不再需要手动点「识别并填充」。
- **复购入口**：新增弹窗里可搜索已有商品「再买一次」；卡片操作条新增 🛒 按钮，
  选中后只填本次购买信息（价格 / 日期 / 数量 / 渠道），商品档案不重复创建。
- 卡片「购买记录」折叠块改为读取 `purchases`，显示次数 / 合计 / 均价与每次购买明细。

## 0.6.1（2026-10-24）

- 前端展示层抽出 `site/shared.js`（esc / money / 半星 starStr / healthScore / healthGrade / nutriTable 等），
  个人页与公开广场共用一份实现，修掉公开广场 3.5 星显示成 4 星、营养表单位不一致的问题。
- 同步补文档与测试。

## 0.5.3（2026-10-24）

- 版本号单一来源（`VERSION` + `scripts/version.py` + `bump_version.sh` + pre-commit 钩子）。
- 网页右下角版本徽标；新增免鉴权 `GET /api/version`。
- nginx 8088：`/api/mcp` 单独放行并透传 `Authorization`（无效 Token 返回 401 JSON，不再是登录页 302）；
  `/api/version` 免鉴权；代理超时 300s。
- `deploy.sh` 校验版本一致性 + 8088 前端 / MCP 复核。
- 修复 macOS bash 3.2「`$VAR` 紧邻中文全角括号」被当成变量名一部分的隐患。

## 0.5.2（2026-10-24）

- 公开广场改为小红书式大图卡片（商品图、成分、营养、食用方式公开；购买记录仍不公开）。
- 卡片按钮不重叠（操作条 flex）、卡片主图放大到 4:3。
- 新增 `GET /api/public-image`：免登录图片出口，逐张校验图片确属公开记录。

## 0.5.1（2026-10-24）

- MCP 内置进服务进程（`POST /api/mcp`），不再单独起进程；`mcp_server.py` 退化为 stdio 管道。

## 0.5.0（2026-10-24）

- 新增 MCP 服务与工具集（9 个工具）；`shopping-log` 技能改为纯 MCP 调用，不再直连数据库。

## 0.4.x（2026-10-24）

- 用户生命周期：停用 → 回收站 → 恢复 → 永久删除；管理员自保护。
- 公开广场跨用户聚合；图片归档与目录穿越防护。

## 0.3.0（2026-10-24）

- 纯本地多图 OCR（macOS Vision）自动填充字段且全字段可编辑。
- 本地规则食品健康评分（`health_score / health_level / health_reason` 随记录保存）。
- 删除全部模型设置，全程零模型 API。

## 0.2.0（2026-10-24）

- 删除 admin 内置用户；统一数据库层 `scripts/db.py`（SQLite / MySQL 双引擎，方言自动转译）。
- 本地配置 `config.local.json` + 模板 `config.example.json`；新增 `docs/MYSQL.md`。

## 0.1.0（2026-10-24）

- 多用户基础（注册 / 登录 / Token / 数据隔离）、网页编辑、图文上传、双通道录入。
- 设计文档 / 建表语句 / skill / 中英文 README，推送 Gitea 私有 + GitHub 公开。

---

更细的设计取舍见 [DESIGN.md](DESIGN.md)，接口细节见 [api.md](api.md)。
