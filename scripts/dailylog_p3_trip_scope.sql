-- =============================================================================
-- DailyLog 单库 P3：旅游记录（trip_ 前缀）最小授权
--
-- 背景
-- ----
-- 旅游记录（原独立项目 triplog）0.8.38 并入 DailyLog，成为第三个顶栏 Tab。
-- 表结构由 `docs/schema.sql` 统一建（`scripts/dailylog_migrate.py` 用管理凭据执行），
-- 本脚本**只补授权**，不重复维护一份 DDL —— 表结构只有 schema.sql 一个权威源。
--
-- 为什么需要单独授权：业务账号 dailylog_shop 是**逐表**授权（无库级 CREATE），
-- 新前缀下的每张表都必须显式 GRANT，否则首次访问就是 1142。
--
-- 执行（管理凭据）：
--   mysql -h 127.0.0.1 -P 9306 -u root -p dailylog < scripts/dailylog_p3_trip_scope.sql
--   或先跑 python3 scripts/dailylog_migrate.py（建表）再执行本脚本。
--
-- 幂等：GRANT 重复执行是加法语义，不会报错。
-- =============================================================================

-- 账号 host 用 information_schema 现成的，避免 'localhost' / '%' 建出两份账号。
SELECT `host` INTO @uhost FROM `mysql`.`user`
 WHERE `user` = 'dailylog_shop' ORDER BY (`host` = '%') DESC LIMIT 1;

-- trip_ 四张表的读写权限归主站（行程 API 跑在 dailylog-shop 进程内）。
-- 不授予 CREATE / DROP / ALTER：结构变更仍必须由管理凭据执行，与 shop_ 侧的
-- 「结构锁」口径保持一致（见 docs/MYSQL.md 第 2 章）。
SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.`trip_trips` TO ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.`trip_days` TO ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.`trip_items` TO ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.`trip_attachments` TO ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- 复核：应看到 4 行 trip_ 表级授权（账号 host 同样是查出来的，不能写死 '%'）
SET @sql := CONCAT('SHOW GRANTS FOR ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;
