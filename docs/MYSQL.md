# DailyLog MySQL 部署手册（0.8.x）

0.8.10 起从「两库两账号」改为**单库 `dailylog` + 表前缀隔离**，SQLite 仍是默认后端。
本文说明 MySQL 下的建库、三账号授权、建表、迁移与排障。

## 1. 数据模型：一个库，三种前缀

| 前缀 | 表 | 归属进程 |
|---|---|---|
| `user_` | `user_users`、`user_settings`、`user_system_settings`、`user_mcp_apikeys`、`user_imported_apikeys` | `dailylog-auth` |
| `shop_` | `shop_items`、`shop_purchases`、`shop_settings`、`shop_food_items`、`shop_beauty_items`、`shop_clothing_items`、`shop_electronics_items`、`shop_health_items` | `dailylog-shop` |
| `util_` | `util_families`、`util_family_members`、`util_bills_water`、`util_bills_electric`、`util_bills_gas`、`util_bill_tiers`、`util_unified_users`、`util_unified_user_migrations` | `dailylog-util` |
| `trip_` | `trip_trips`、`trip_days`、`trip_items`、`trip_attachments` | `dailylog-shop`（旅游记录已并入主站进程） |

**前缀即权限边界**（默认模式）：一个进程只能写自己前缀的表，对其他前缀最多 SELECT。
`util_unified_users`（身份映射缓存）之所以放 `util_` 而不是 `user_`，就是因为它由水电费进程写入。

> 例外：`dailylog_shop` 目前持有**库级 DML**（见第 3 章），前缀隔离对它不生效。
> 这样做的好处是新增表（例如 `trip_` 四表）无需再逐表补 GRANT；代价是该账号能写
> `user_*` / `util_*` 任意表。是否保留由运维决定，`check_db_grants.py` 会明确告警。

## 2. 建库与三个账号

以 root 执行一次（示例实例端口 9306，改成自己的端口）：

```sql
CREATE DATABASE dailylog CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE USER 'dailylog_auth'@'127.0.0.1' IDENTIFIED BY '<强密码-A>';
CREATE USER 'dailylog_shop'@'127.0.0.1' IDENTIFIED BY '<强密码-B>';
CREATE USER 'dailylog_util'@'127.0.0.1' IDENTIFIED BY '<强密码-C>';
```

> 只给**库级 USAGE**，表级权限由 `scripts/dailylog_p2_util_scope.sql` 按前缀逐表授予。
> 三个账号都**不给** `CREATE`（除各自前缀表的常规 DDL 外）—— 结构变更统一走管理凭据。
> root 密码只用于初始化，不写入任何配置文件或仓库。

## 3. 授权矩阵

| 账号 | 自己前缀 | 跨前缀 |
|---|---|---|
| `dailylog_auth` | `user_*` 全部读写 + DDL | 无 |
| `dailylog_shop` | `shop_*` / `trip_*` 全部读写 + DDL（`shop_*` 部分）；**另持库级 DML** `dailylog.*` | 因库级 DML 实际可写任意前缀表（原设计为只读） |
| `dailylog_util` | `util_*` 全部读写 + DDL（`util_unified_user_migrations` 只读） | `user_users`、`user_settings`、`user_mcp_apikeys`、`user_system_settings` 只读 |

### 3.1 逐表授权 vs 库级授权

两种模式都可用，区别只在“新增表要不要补 GRANT”：

| | 逐表授权（原设计） | 库级 DML（`dailylog_shop` 现行） |
|---|---|---|
| 新增表 | 必须补 GRANT，漏了首次访问才 1142 | 自动可读写，无需操作 |
| 权限边界 | 前缀隔离成立 | **前缀隔离失效**，可写 `user_*` / `util_*` |
| DDL | 表级可含 CREATE/ALTER | 库级只授 DML，**结构变更仍只走管理凭据** |
| 授权脚本 | `dailylog_p2_util_scope.sql` / `dailylog_p3_trip_scope.sql` | 一条 `GRANT SELECT, INSERT, UPDATE, DELETE ON dailylog.* TO ...` |

`dailylog_shop` 切换为库级授权的命令（管理凭据）：

```sql
GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.* TO 'dailylog_shop'@'127.0.0.1';
```

> 想回到前缀隔离：先 `REVOKE SELECT, INSERT, UPDATE, DELETE ON dailylog.* FROM 'dailylog_shop'@'127.0.0.1'`，
> 再执行 `dailylog_p3_trip_scope.sql` 补 `trip_*` 表级授权，最后跑 `check_db_grants.py` 复核。

授权变更统一收敛到 `scripts/dailylog_p2_util_scope.sql`（幂等，可反复执行）：

```bash
mysql -h 127.0.0.1 -P 9306 -u root -p dailylog < scripts/dailylog_p2_util_scope.sql
```

脚本做四件事：建 `user_system_settings` 并从 `shop_settings` 搬设置、把历史 `user_unified_*`
改名为 `util_unified_*`、按前缀补 GRANT、回收改名后遗留的孤儿授权。

## 4. 建表（管理凭据，不走业务账号）

```bash
DAILYLOG_ADMIN_DB_PASSWORD='<root 或管理账号密码>' \
python3 scripts/dailylog_migrate.py --database dailylog
```

- 业务进程启动时 `DAILYLOG_SKIP_SCHEMA=1`，只做连接与使用，不建表。
- 业务账号执行 DDL 必然 `1142 CREATE command denied`，这是**设计使然**，不是故障。

## 5. 三份运行配置

| 进程 | 配置文件 | 关键字段 |
|---|---|---|
| `dailylog-auth` | `<run>/auth/config.local.json` | `db.*`（`dailylog_auth`）、`internal_auth_token` |
| `dailylog-shop` | `<run>/shop/config.local.json` | `db.*`（`dailylog_shop`）、`internal_auth_token` |
| `dailylog-util` | `<run>/util/db_config.json` | `backend: mysql`、`mysql.*`（`dailylog_util`） |

`<run>` 默认 `~/myapp/dailylog/{auth,shop,util}`。配置文件 0600、不入库；
`internal_auth_token` 三处必须一致，用于进程间互认（`X-Internal-Token`）。

引擎判定优先级：环境变量 `DAILYLOG_DB_ENGINE`（兼容 `SHOPLOG_DB_ENGINE`）> 配置文件 > 默认 `sqlite`。

## 6. 授权自检

```bash
python3 scripts/check_db_grants.py            # 全部三个角色
python3 scripts/check_db_grants.py shop util  # 只查指定角色
```

判定规则：自己前缀下每张现存表必须有写权限（`util_unified_user_migrations` 按设计只需 SELECT）、
对其他前缀不得持有写权限。`scripts/deploy_all.sh` 第⑥步会自动跑，失败即中止部署。

有效权限 = **表级 ∪ 库级**。库级授权（`GRANT ... ON dailylog.*`）在 `SHOW GRANTS` 里表名位置是
`*`，0.8.40 之前解析器把它当成一张叫 `*` 的表，导致库级授权被完全忽略、自检误报“缺写权限”。
识别到某角色持库级 DML 时，脚本会打印一条明确告警，并跳过逐表越权检查（库级必然覆盖全部表）。

新增表后忘记授权，这个自检会先失败，而不是等用户点开页面才报 1142。

## 7. 身份映射迁移（旧库 id → 统一 id）

`util_unified_users.id` 必须等于 `user_users.id`，否则「登录成功但看不到自己的家庭和账单」。

```bash
python3 utility/scripts/migrate_unified_users.py --dry-run   # 预演，只打印映射与行数
python3 utility/scripts/migrate_unified_users.py            # 真跑，先自动备份再迁移
```

按 username 映射、不硬编码 id、幂等可重复执行；台账写在 `util_unified_user_migrations`。

## 8. 从 SQLite 切到 MySQL（或反向）

1. 按第 2、4 步建库建表；
2. 一次性搬数据：按前缀分组，`users` 保留原 id 与 hash，`items` / `purchases` / `bills_*` 保留原 `id` 与 `user_id`；
3. 扩展品类表（`shop_<cat>_items`）先比对列集合，取交集插入，缺列按 `scripts/shop.py` 的 `EXT_SCHEMAS` 补齐；
4. 迁移后两端记录数与统计总额应一致，再切 `db.engine`。

切回 SQLite：把 `db.engine` 改回 `sqlite`（或设 `DAILYLOG_DB_ENGINE=sqlite`），SQLite 数据不受影响。

## 9. 两库合并：原子窗口与迁移校验

### 9.1 必须把「复制」和「切流」当成一个动作

数据复制完成 ≠ 迁移完成。从复制结束到服务真正连上新库之间，进程仍写旧库，
这段窗口里的写入在切流后会「凭空消失」。0.8.x 合并时踩过一次：
17:19:46 复制完快照（`util_bills_water` 最大 id=64），17:24:55 通过 MCP 录入的
12 月水费落进旧库（id=178），17:57:06 才切配置，于是新库里没有这笔账——
写入链路本身没有任何报错，页面当时也正常，问题在切流后才暴露。

固定顺序（窗口越短越好，全程记录时间戳）：

```
1. supervisorctl stop dailylog-auth dailylog-shop dailylog-util   # 先停写入
2. 复制数据（保留原 id / user_id / hash，不重新生成）
3. 改三份运行配置的 database → dailylog
4. supervisorctl start ...（起服务后立刻看 /api/version、/api/health）
5. 跑校验脚本（9.2），差异清零后才允许 drop 旧库
```

顺序不能颠倒成「先复制、等有空再切」。如果必须留出观察期，就先停写再复制，
或者复制后立即切——不要让服务停在旧库上继续写。

### 9.2 校验：主键集合 + 行内容哈希

只比 `COUNT(*)` 不够用：一边多一行、另一边也多一行时总数相等；
行数相等但金额/备注被订正过，COUNT 同样看不出来。用 `scripts/verify_db_migration.py`
逐表比**主键集合差集**与**共有主键的行内容**：

```bash
python3 scripts/verify_db_migration.py \
    --old-config ~/myapp/backups/legacy-db.json \
    --new-config ~/myapp/dailylog/shop/config.local.json

# CI / 部署脚本用
python3 scripts/verify_db_migration.py ... --json      # {"ok":false,"tables":[...]}

# 追加表映射 / 追加忽略列
python3 scripts/verify_db_migration.py ... --map items=shop_items --ignore-cols token
```

输出每个表的状态（`ok` / `diff` / `skip` / `missing_table`），`diff` 会列出
「仅旧库有的主键 + 整行」与「内容不同的列（旧值 vs 新值）」，各最多 5 条样本。

退出码：`0` 一致，`1` 有差异，`2` 参数或连接错误。

默认忽略列：`created_at`、`updated_at`、`last_used`、`applied_at`（两库写入时间天然不同）。
`user_users.token` 这类切库后会重新签发的列，按需用 `--ignore-cols` 排除，不要默认忽略。

### 9.3 差异怎么处理

| 差异类型 | 判断 | 处理 |
|---|---|---|
| 仅旧库有行 | 时间戳落在「复制完成 → 切流」窗口内 | 按原主键补迁：`INSERT INTO dailylog.<新表> SELECT * FROM <旧库>.<旧表> WHERE id=...`，补完复跑校验 |
| 仅旧库有行，且时间戳在复制前 | 复制漏表/漏列 | 按主键范围重传该表 |
| 新库有、旧库无 | 切流后的正常新增 | 无需处理 |
| 内容不同 | 可能是切库后的人工订正 | 以业务口径为准，别盲目回滚旧值 |

补迁前先备份目标库：`mysqldump --single-transaction dailylog > backup.sql`。
旧库确实要删时，保留 dump 至少一个发布周期，删除后确认 `SHOW DATABASES` 里没有残留。

## 9.4 triplog（SQLite）→ `trip_` 表

旅游记录原为独立项目 triplog（自带 SQLite）。并入后数据进单库 `trip_` 四表，
多了 `user_id` 列用于按账号归属。迁移脚本：`scripts/migrate_triplog.py`。

> 2027-01-02（0.8.42）：旧项目两目录已删除，源库不再位于默认路径
> `~/myapp/triplog/data/triplog.db`。归档备份在
> `~/myapp/backups/triplog-archive-20270102/`（含 `run-triplog/data/triplog.db`
> 与完整 SQL dump）。重跑迁移必须显式指定 `--source-db`。

```bash
# 0. 先建表 + 授权（管理凭据 / 见第 3、4 章），否则脚本会报「目标表缺失」
# 1. 体检：只统计不写库
python3 scripts/migrate_triplog.py --dry-run \
    --source-db ~/myapp/backups/triplog-archive-20270102/run-triplog/data/triplog.db
# 2. 正式迁移（默认归属 xmcioy）
python3 scripts/migrate_triplog.py \
    --source-db ~/myapp/backups/triplog-archive-20270102/run-triplog/data/triplog.db
```

要点：

- **目标库靠 `SHOPLOG_ROOT` 定位**。脚本未显式设置时默认指向 `~/myapp/dailylog/shop`；
  否则 `shared_config` 会回退到仓库根、engine 缺省成 `sqlite`，迁移「成功」却写进仓库空库。
  脚本开头会打印 `engine=` / `database=`，先确认是 `mysql dailylog` 再继续。
- **幂等**：按 `(user_id, source, source_trip_id)` 判重。已存在则更新主表字段，
  行程日/条目/附件按"删旧插新"整段替换，重复执行行数不会增长。
- **迁移完要重启** `dailylog-shop`。进程启动时 `DAILYLOG_SKIP_SCHEMA=1`，
  不会因缺表失败；但 trip 路由是代码里新增的，不重启就是 404。

迁移后核对（应看到 24 / 188 这类真实数字，而不是 0）。
注意必须带 `SHOPLOG_ROOT`，否则 `db.connect()` 会连到仓库根的 SQLite 空库并报
`no such table: user_users`：

```bash
SHOPLOG_ROOT=~/myapp/dailylog/shop python3 - <<'PY'
import sys; sys.path.insert(0, 'scripts'); import db, trips
conn = db.connect(); uid = conn.execute("SELECT id FROM user_users WHERE username='xmcioy'").fetchone()['id']
print(trips.api_stats(conn, uid)); print(trips.api_trips(conn, uid)['total']); conn.close()
PY
```

## 10. 常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| `1142 SELECT/INSERT denied ... for table 'x'` | 该前缀下新增/改名的表漏授权 | 跑 `dailylog_p2_util_scope.sql` 或按前缀补 GRANT，再跑 `check_db_grants.py` |
| `1142 CREATE command denied` 出现在启动日志 | 业务账号尝试建表 | 正常降级；建表走 `dailylog_migrate.py`。0.8.14 起表已存在时不再尝试 |
| 登录成功但看不到家庭/账单 | `util_unified_users.id` 与 `user_users.id` 不一致 | 跑第 7 节的迁移脚本 |
| `not enough arguments for format string` | 空参数仍被交给 pymysql 做 `%` 格式化（`schema.mysql.sql` 里的 `DATE_FORMAT('%Y-%m')`） | 已在 `shared/db.py` 修复：空参数传 `None` |
| 水电费启动被判「缺表」 | `REQUIRED_TABLES` 里混进了用户域表 | 已在 `utility/scripts/db_backend.py` 移除 `user_settings` |

## 11. 其它约定

- 代码统一走 `shared/db.py`（SQLite 方言自动转译：`PRAGMA`、`sqlite_master`、`INSERT OR IGNORE`、`ON CONFLICT` 等）。
- `docs/schema.sql` 为双引擎通用版：被索引/主键的文本列用 `VARCHAR`，`settings.key` 因保留字改为 `skey`。
- 强制 `utf8mb4` 连接，支持中文与 emoji。
- 测试覆盖两条后端：SQLite 跑逻辑，MySQL 实测跑类型与 `DictCursor`（0.8.0 曾因只测 SQLite 在线上炸过类型转换）。
