-- DailyLog 主站完整建表语句（shop_* / user_* 前缀，表结构唯一权威源）
-- SQLite 可直接执行：sqlite3 <SHOPLOG_ROOT>/data/shopping.db < docs/schema.sql
-- MySQL 由管理凭据执行：python3 scripts/dailylog_migrate.py --database dailylog
--   （业务账号 dailylog_shop 无 DDL 权限，这是设计意图，不要用业务账号建表）
-- 推荐方式：运行 scripts/migrate.py（幂等，自动适配双引擎；服务启动时也会幂等执行）

-- 用户表
CREATE TABLE IF NOT EXISTS user_users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      VARCHAR(64) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    display_name  VARCHAR(64),
    token         VARCHAR(64) NOT NULL UNIQUE,  -- 登录会话 token，每次登录轮换
    apikey        VARCHAR(64),                  -- 长期 API Key（MCP/CLI/skill 用），登录/改密不变
    is_admin      INTEGER DEFAULT 0,
    is_active     INTEGER DEFAULT 1,          -- 1=启用，0=被管理员停用（停用后无法登录）
    deleted_at    VARCHAR(32),                -- 非空=已在回收站（软删除，数据保留，无法登录）
    created_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_token ON user_users(token);
CREATE INDEX IF NOT EXISTS idx_users_apikey ON user_users(apikey);
CREATE INDEX IF NOT EXISTS idx_users_deleted ON user_users(deleted_at);

-- 系统级设置（键值）
-- 系统级设置（键值）：单库后归 auth 服务独占写入，业务进程只读。
-- 放 user_ 前缀而不是 shop_ 前缀，是为了让「注册开关」不依赖业务库权限。
CREATE TABLE IF NOT EXISTS user_system_settings (
    skey  VARCHAR(64) PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS shop_settings (
    skey  VARCHAR(64) PRIMARY KEY,
    value TEXT
);

-- 记录主表（公共字段）
CREATE TABLE IF NOT EXISTS shop_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER,
    purchase_date VARCHAR(10) NOT NULL,
    category      VARCHAR(32),
    subcategory   TEXT,
    name          TEXT NOT NULL,
    brand         TEXT,
    price         REAL,
    currency      VARCHAR(8) DEFAULT 'CNY',
    quantity      REAL DEFAULT 1,
    channel       TEXT,
    place         TEXT,
    rating        REAL,
    original_price REAL,
    paid_price     REAL,
    gift_card_value REAL,
    jd_bean_value  REAL,
    unit_price    REAL,
    shelf_life    TEXT,
    produced_date TEXT,
    expiry_date   TEXT,
    -- 用完/吃完时间（ISO 时间戳，NULL 表示还没用完）。保质期提醒页勾选「吃完了/用完了」后
    -- 写这里，属于后端持久化状态：换个浏览器/手机登录看到的提醒列表一致，不再是本机 localStorage。
    consumed_at   TEXT,
    review        TEXT,
    tags          TEXT,
    repurchase    TEXT,
    images        TEXT,
    source        TEXT,
    ingredients   TEXT,
    nutrition     TEXT,
    nutrition_analysis TEXT,
    manufacturer      TEXT,
    manufacturer_address TEXT,
    manufacturer_phone   TEXT,
    tips              TEXT,
    allergens         TEXT,
    license           TEXT,
    purchase_history TEXT,
    product_group    TEXT,
    flavor_name      TEXT,
    created_at    TEXT,
    health_score REAL,
    health_level TEXT,
    health_reason TEXT,
    visibility    VARCHAR(16) DEFAULT 'public',  -- public=对他人可见（默认），private=仅本人可见
    share_note    TEXT                            -- 分享时的补充说明（他人可见）
);
CREATE INDEX IF NOT EXISTS idx_items_date ON shop_items(purchase_date);
CREATE INDEX IF NOT EXISTS idx_items_cat  ON shop_items(category);
CREATE INDEX IF NOT EXISTS idx_items_user ON shop_items(user_id);
CREATE INDEX IF NOT EXISTS idx_items_vis  ON shop_items(visibility);

-- 购买记录表（0.6.0 起）：一次购买一行，与商品档案 items 1:N
-- 设计取舍：items 存「商品」（名称/品牌/成分/评价/图片），purchases 存「每一次购买」
-- （日期/价格/数量/渠道）。同一件商品买 N 次就有 N 行，价格历史与复购统计直接可算，
-- 商品信息不再被重复 N 份而互相打架。items 上保留的 price/purchase_date 等列只是
-- 「最近一次购买」的冗余缓存（由 purchases 派生），不另做权威来源。
CREATE TABLE IF NOT EXISTS shop_purchases (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER,
    item_id         INTEGER,                     -- 商品档案 items.id
    purchase_date   VARCHAR(10) NOT NULL,
    price           REAL,
    currency        VARCHAR(8) DEFAULT 'CNY',
    quantity        REAL DEFAULT 1,
    unit_price      REAL,
    original_price  REAL,
    paid_price      REAL,
    gift_card_value REAL,
    jd_bean_value   REAL,
    channel         TEXT,
    place           TEXT,
    note            TEXT,
    created_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_purchases_item ON shop_purchases(item_id);
CREATE INDEX IF NOT EXISTS idx_purchases_user_date ON shop_purchases(user_id, purchase_date);

-- 品类扩展表（低耦合分表：item_id 关联主表 1:1；列定义与 shop.EXT_SCHEMAS 保持一致）
CREATE TABLE IF NOT EXISTS shop_food_items (
    item_id INTEGER PRIMARY KEY REFERENCES shop_items(id) ON DELETE CASCADE,
    shelf_life TEXT, produced_date TEXT, expiry_date TEXT,
    eating_method TEXT, image_desc TEXT, ingredients TEXT,
    nutrition TEXT, nutrition_analysis TEXT, manufacturer TEXT,
    manufacturer_address TEXT, manufacturer_phone TEXT,
    tips TEXT, allergens TEXT, license TEXT, standard_no TEXT,
    entrusting_party TEXT, entrusting_address TEXT, origin TEXT,
    storage_condition TEXT, service_hotline TEXT, specs TEXT, flavors TEXT
);
CREATE TABLE IF NOT EXISTS shop_health_items (
    item_id INTEGER PRIMARY KEY REFERENCES shop_items(id) ON DELETE CASCADE,
    shelf_life TEXT, produced_date TEXT, expiry_date TEXT,
    manufacturer TEXT, manufacturer_address TEXT, manufacturer_phone TEXT,
    tips TEXT, license TEXT, origin TEXT, storage_condition TEXT,
    service_hotline TEXT, specs TEXT, indications TEXT, dosage TEXT,
    contraindications TEXT, adverse_reactions TEXT, cautions TEXT,
    approval_no TEXT
);
CREATE TABLE IF NOT EXISTS shop_beauty_items (
    item_id INTEGER PRIMARY KEY REFERENCES shop_items(id) ON DELETE CASCADE,
    shelf_life TEXT, produced_date TEXT, expiry_date TEXT,
    ingredients TEXT, manufacturer TEXT, manufacturer_address TEXT,
    manufacturer_phone TEXT, tips TEXT, allergens TEXT, license TEXT,
    origin TEXT, storage_condition TEXT, service_hotline TEXT, specs TEXT,
    eating_method TEXT, standard_no TEXT, image_desc TEXT
);
CREATE TABLE IF NOT EXISTS shop_clothing_items (
    item_id INTEGER PRIMARY KEY REFERENCES shop_items(id) ON DELETE CASCADE,
    size TEXT, color TEXT, material TEXT, care TEXT,
    style TEXT, season TEXT
);
CREATE TABLE IF NOT EXISTS shop_electronics_items (
    item_id INTEGER PRIMARY KEY REFERENCES shop_items(id) ON DELETE CASCADE,
    model TEXT, specs TEXT, warranty TEXT, serial TEXT
);

-- ---------------------------------------------------------------------------
-- MCP / CLI 长期 API Key（0.6.33）
--   独立于 users.apikey 的权威存储：UUID4 格式，服务重启 / 数据迁移后不丢。
--   鉴权顺序：users.apikey（兼容旧值）→ mcp_apikeys.api_key（新增）。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_mcp_apikeys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name VARCHAR(64) NOT NULL,
    api_key VARCHAR(64) NOT NULL UNIQUE,
    is_active INTEGER NOT NULL DEFAULT 1,
    -- 时间列用 DATETIME + CURRENT_TIMESTAMP：该组合 SQLite 与 MySQL 都接受（MySQL 下
    -- TEXT 不允许带默认值）。业务写入一律由应用层传 'YYYY-MM-DD HH:MM:SS' 参数，
    -- 默认值仅作兜底，因此不依赖任何方言函数（NOW() / datetime('now')）。
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_used DATETIME
);
-- api_key 的唯一约束由列上的 UNIQUE 承担（MySQL 侧自动命名 uq_mcp_apikeys_key，
-- SQLite 侧为 sqlite_autoindex），不要重复建同名索引，否则 MySQL 会多一个冗余唯一索引。
CREATE INDEX IF NOT EXISTS idx_mcp_apikeys_user ON user_mcp_apikeys(user_id);

-- ============================================================================
-- 旅游记录（trip_ 前缀，0.8.38 起由独立项目 triplog 整合进来）
--
-- 与购物 / 水电费的区别：行程是**个人**数据，按 user_id 归属（水电费是家庭共享）。
-- 查询一律带 user_id 条件，跨用户不可见；管理员不做越权读取。
--
-- 方言约束（与 user_mcp_apikeys 同口径）：时间列必须写 DATETIME DEFAULT
-- CURRENT_TIMESTAMP。不能沿用 triplog 原库的 TEXT DEFAULT (datetime('now','localtime'))：
-- MySQL 的 TEXT 列不允许默认值，且 NOW() 属非确定性函数不能出现在 DEFAULT 表达式里。
-- ============================================================================

-- 行程主表
CREATE TABLE IF NOT EXISTS trip_trips (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,           -- 归属用户（user_users.id）
    source          VARCHAR(32) NOT NULL DEFAULT 'qyer',
    source_trip_id  VARCHAR(64) NOT NULL,
    title           VARCHAR(255) NOT NULL,
    start_date      VARCHAR(10),
    end_date        VARCHAR(10),
    day_count       INTEGER,
    route           TEXT,
    status          VARCHAR(32),
    source_url      VARCHAR(512),
    edit_url        VARCHAR(512),
    summary         TEXT,
    cover_image     VARCHAR(512),
    created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, source, source_trip_id)
);
CREATE INDEX IF NOT EXISTS idx_trip_trips_user_start ON trip_trips(user_id, start_date);
CREATE INDEX IF NOT EXISTS idx_trip_trips_status ON trip_trips(status);

-- 行程日（第 N 天）
CREATE TABLE IF NOT EXISTS trip_days (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     INTEGER NOT NULL REFERENCES trip_trips(id) ON DELETE CASCADE,
    day_index   INTEGER NOT NULL,
    day_date    VARCHAR(10),
    title       VARCHAR(255),
    city        VARCHAR(128),
    note        TEXT,
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(trip_id, day_index)
);
CREATE INDEX IF NOT EXISTS idx_trip_days_trip ON trip_days(trip_id, day_index);

-- 日内条目（时间 / 类型 / 标题 / 地点 / 经纬度 / 备注 / 费用）
CREATE TABLE IF NOT EXISTS trip_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     INTEGER NOT NULL REFERENCES trip_trips(id) ON DELETE CASCADE,
    day_id      INTEGER REFERENCES trip_days(id) ON DELETE CASCADE,
    day_index   INTEGER,
    start_time  VARCHAR(8),
    sort_order  INTEGER NOT NULL DEFAULT 0,
    item_type   VARCHAR(32) NOT NULL DEFAULT 'place',
    title       VARCHAR(255) NOT NULL,
    place       VARCHAR(255),
    lat         REAL,
    lng         REAL,
    note        TEXT,
    cost        REAL,
    currency    VARCHAR(8) DEFAULT 'CNY',
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_trip_items_trip_day ON trip_items(trip_id, day_index, sort_order);
CREATE INDEX IF NOT EXISTS idx_trip_items_day ON trip_items(day_id);

-- 行程附件（票据 / 截图 / PDF 等，文件本身落在运行目录）
CREATE TABLE IF NOT EXISTS trip_attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     INTEGER NOT NULL REFERENCES trip_trips(id) ON DELETE CASCADE,
    day_id      INTEGER REFERENCES trip_days(id) ON DELETE SET NULL,
    item_id     INTEGER REFERENCES trip_items(id) ON DELETE SET NULL,
    kind        VARCHAR(32) NOT NULL DEFAULT 'file',
    title       VARCHAR(255),
    file_path   VARCHAR(512),
    url         VARCHAR(512),
    mime        VARCHAR(128),
    size_bytes  INTEGER,
    note        TEXT,
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_trip_attachments_trip ON trip_attachments(trip_id);
