-- =============================================================================
-- DailyLog 单库 P2：用户域设置表 + 身份映射表归入 util 前缀 + 最小授权补齐
--
-- 用管理凭据执行（业务账号没有跨前缀 DDL / GRANT 权限）：
--   mysql -h 127.0.0.1 -P 9306 -u root -p dailylog < scripts/dailylog_p2_util_scope.sql
--
-- 幂等：建表用 IF NOT EXISTS；改名用 information_schema 判断后再执行
--      （RENAME TABLE 在 MySQL 里没有 IF EXISTS，重复跑会报 1146）。
-- =============================================================================

-- ---------------------------------------------------------------------------
-- 1. 系统级设置表归用户域（auth 独占写），shop / util 只读
--    0.8.x 之前这些键存在 shop_settings（购物侧的键值表），这里搬一次。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `user_system_settings` (
  `skey`  VARCHAR(64) NOT NULL,
  `value` TEXT,
  PRIMARY KEY (`skey`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

INSERT INTO `user_system_settings` (`skey`, `value`)
SELECT `skey`, `value` FROM `shop_settings`
ON DUPLICATE KEY UPDATE `value` = VALUES(`value`);

-- ---------------------------------------------------------------------------
-- 2. 身份映射表归入 util 前缀
--    这两张表是水电费自己的「统一 id ↔ 用户名」缓存，用户体系进程不读它们。
--    放在 user_ 前缀下会导致 dailylog_util 必须持有 user_ 表的写权限，
--    与「按前缀最小授权」的边界冲突，因此改到 util_ 前缀。
-- ---------------------------------------------------------------------------
SET @has_map := (SELECT COUNT(*) FROM information_schema.tables
                 WHERE table_schema = DATABASE() AND table_name = 'user_unified_users');
SET @sql := IF(@has_map > 0,
  'RENAME TABLE `user_unified_users` TO `util_unified_users`',
  'DO 0');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @has_mig := (SELECT COUNT(*) FROM information_schema.tables
                 WHERE table_schema = DATABASE() AND table_name = 'user_unified_user_migrations');
SET @sql := IF(@has_mig > 0,
  'RENAME TABLE `user_unified_user_migrations` TO `util_unified_user_migrations`',
  'DO 0');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- ---------------------------------------------------------------------------
-- 3. 权限补齐（按表前缀最小授权）
--    · util 需要读写自己的映射表；
--    · util 读取 user_settings 只为一件事：图片账单走视觉模型时的 API 配置；
--    · 其余 user_* 表维持只读（校验身份用），不授予写权限。
--    账号 host 用 information_schema 现成的，避免 'localhost' / '%' 建出两份账号。
-- ---------------------------------------------------------------------------
SELECT `host` INTO @uhost FROM `mysql`.`user`
 WHERE `user` = 'dailylog_util' ORDER BY (`host` = '%') DESC LIMIT 1;

SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE ON `dailylog`.`util_unified_users` TO ''dailylog_util''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT ON `dailylog`.`util_unified_user_migrations` TO ''dailylog_util''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT ON `dailylog`.`user_settings` TO ''dailylog_util''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, INDEX, ALTER ON `dailylog`.`user_system_settings` TO ''dailylog_auth''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT ON `dailylog`.`user_system_settings` TO ''dailylog_shop''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @sql := CONCAT('GRANT SELECT ON `dailylog`.`user_system_settings` TO ''dailylog_util''@''', @uhost, '''');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

-- 回收改名前遗留的孤儿授权（表已不存在，留着会让将来同名表意外可写）
SET @orphan1 := (SELECT COUNT(*) FROM `mysql`.`tables_priv`
                 WHERE `User` = 'dailylog_auth' AND `Host` = @uhost
                   AND `Db` = 'dailylog' AND `Table_name` = 'user_unified_users');
SET @sql := IF(@orphan1 > 0,
  CONCAT('REVOKE ALL PRIVILEGES ON `dailylog`.`user_unified_users` FROM ''dailylog_auth''@''', @uhost, ''''),
  'DO 0');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

SET @orphan2 := (SELECT COUNT(*) FROM `mysql`.`tables_priv`
                 WHERE `User` = 'dailylog_auth' AND `Host` = @uhost
                   AND `Db` = 'dailylog' AND `Table_name` = 'user_unified_user_migrations');
SET @sql := IF(@orphan2 > 0,
  CONCAT('REVOKE ALL PRIVILEGES ON `dailylog`.`user_unified_user_migrations` FROM ''dailylog_auth''@''', @uhost, ''''),
  'DO 0');
PREPARE s FROM @sql; EXECUTE s; DEALLOCATE PREPARE s;

FLUSH PRIVILEGES;

-- ---------------------------------------------------------------------------
-- 4. 自检：三账号各自可见的表清单（应为前缀内 + 少量只读 user_ 表）
-- ---------------------------------------------------------------------------
SELECT `user`, `host` FROM `mysql`.`user` WHERE `user` LIKE 'dailylog%';
SHOW GRANTS FOR 'dailylog_util'@'%';
