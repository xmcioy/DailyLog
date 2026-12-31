---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 5c462fda08d022c3bf06f0c7c13f492d_436d6215cf9111f1acb8525400638852
    ReservedCode1: iZW+9zkq9enjYsEebQjRaawt2WadnBOSKJzcvEkM/IBhSN5LZKVb3DTAPOGUndvC0DSzlF4mN22O0WJjn6sOAi3DmgHuX6Jdk1TjPqIdaX3coWbEyigctY5NgQa2gE3dFfNaSpykNB5oRzXPEa65LAlfodl+tiLjs/IOnh4t3/FMKiM5QcaZ0u5UGYk=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 5c462fda08d022c3bf06f0c7c13f492d_436d6215cf9111f1acb8525400638852
    ReservedCode2: iZW+9zkq9enjYsEebQjRaawt2WadnBOSKJzcvEkM/IBhSN5LZKVb3DTAPOGUndvC0DSzlF4mN22O0WJjn6sOAi3DmgHuX6Jdk1TjPqIdaX3coWbEyigctY5NgQa2gE3dFfNaSpykNB5oRzXPEa65LAlfodl+tiLjs/IOnh4t3/FMKiM5QcaZ0u5UGYk=
---

# DailyLog MySQL 部署手册（0.8.x）

0.8.10 起从「两库两账号」改为**单库 `dailylog` + 表前缀隔离**，SQLite 仍是默认后端。
本文说明 MySQL 下的建库、三账号授权、建表、迁移与排障。

## 1. 数据模型：一个库，三种前缀

| 前缀 | 表 | 归属进程 |
|---|---|---|
| `user_` | `user_users`、`user_settings`、`user_system_settings`、`user_mcp_apikeys`、`user_imported_apikeys` | `dailylog-auth` |
| `shop_` | `shop_items`、`shop_purchases`、`shop_settings`、`shop_food_items`、`shop_beauty_items`、`shop_clothing_items`、`shop_electronics_items`、`shop_health_items` | `dailylog-shop` |
| `util_` | `util_families`、`util_family_members`、`util_bills_water`、`util_bills_electric`、`util_bills_gas`、`util_bill_tiers`、`util_unified_users`、`util_unified_user_migrations` | `dailylog-util` |

将来旅游接入用 `trip_` 前缀，不动前面三类。

**前缀即权限边界**：一个进程只能写自己前缀的表，对其他前缀最多 SELECT。
`util_unified_users`（身份映射缓存）之所以放 `util_` 而不是 `user_`，就是因为它由水电费进程写入。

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
| `dailylog_shop` | `shop_*` 全部读写 + DDL | `user_users`、`user_mcp_apikeys`、`user_system_settings` 只读 |
| `dailylog_util` | `util_*` 全部读写 + DDL（`util_unified_user_migrations` 只读） | `user_users`、`user_settings`、`user_mcp_apikeys`、`user_system_settings` 只读 |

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

## 9. 常见故障

| 现象 | 原因 | 处理 |
|---|---|---|
| `1142 SELECT/INSERT denied ... for table 'x'` | 该前缀下新增/改名的表漏授权 | 跑 `dailylog_p2_util_scope.sql` 或按前缀补 GRANT，再跑 `check_db_grants.py` |
| `1142 CREATE command denied` 出现在启动日志 | 业务账号尝试建表 | 正常降级；建表走 `dailylog_migrate.py`。0.8.14 起表已存在时不再尝试 |
| 登录成功但看不到家庭/账单 | `util_unified_users.id` 与 `user_users.id` 不一致 | 跑第 7 节的迁移脚本 |
| `not enough arguments for format string` | 空参数仍被交给 pymysql 做 `%` 格式化（`schema.mysql.sql` 里的 `DATE_FORMAT('%Y-%m')`） | 已在 `shared/db.py` 修复：空参数传 `None` |
| 水电费启动被判「缺表」 | `REQUIRED_TABLES` 里混进了用户域表 | 已在 `utility/scripts/db_backend.py` 移除 `user_settings` |

## 10. 其它约定

- 代码统一走 `shared/db.py`（SQLite 方言自动转译：`PRAGMA`、`sqlite_master`、`INSERT OR IGNORE`、`ON CONFLICT` 等）。
- `docs/schema.sql` 为双引擎通用版：被索引/主键的文本列用 `VARCHAR`，`settings.key` 因保留字改为 `skey`。
- 强制 `utf8mb4` 连接，支持中文与 emoji。
- 测试覆盖两条后端：SQLite 跑逻辑，MySQL 实测跑类型与 `DictCursor`（0.8.0 曾因只测 SQLite 在线上炸过类型转换）。
*（内容由AI生成，仅供参考）*