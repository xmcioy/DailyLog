#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DailyLog 主站多用户 API 服务（本地常驻，仅监听 127.0.0.1，由 nginx 反代）

鉴权（二选一）:
  Cookie: dailylog_token=<user.token>
  Authorization: Bearer <user.token>

接口:
  GET  /api/health      健康检查
  POST /api/register    注册 {username,password}（受 allow_register 控制）
  POST /api/login       登录 {username,password} → Set-Cookie + JSON token
  GET  /api/auth-check  鉴权判定（nginx auth_request 用）200/401
  GET  /api/me          当前用户信息
  GET  /api/items       当前用户记录列表
  POST /api/add         结构化新增 {字段...}
  POST /api/update      修改 {id, 字段...}
  POST /api/delete      删除 {id}
  POST /api/upload      多图本地 OCR 上传 {images:[base64...], 字段...} → 本地 OCR + 健康评分后写入
  GET  /api/settings    读取设置（系统级脱敏 + 用户级）
  POST /api/settings    写设置（系统级仅管理员，用户级本人）

说明:
  - 本服务全程本地处理，不调用任何模型 API：OCR 走 macOS Vision framework，
    健康评分为纯规则算法（scripts/local_ocr.py / scripts/health_score.py）。
  - 上传支持一次多张图片；后端逐张本地 OCR，识别结果自动填充字段；
    前端提交的用户字段优先于 OCR 结果，全部字段均可手动编辑。

用法:
  python3 scripts/server.py [--port 8787]
"""

import argparse
import base64
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# 仓库根加入 sys.path：shared/ 公共层放在仓库根（运行目录只有数据，没有代码）
_SELF_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SELF_DIR.parent
for _p in (str(_REPO_ROOT), str(_SELF_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import db
import shop  # 复用分表路由 / 图片归档 / 行转换
import local_ocr
import health_group
import health_score
import mcp_tools
import version as version_info  # 版本号唯一来源：仓库根 VERSION 文件
import shared.auth as auth            # 0.8.0 公共层：密码 / Cookie / 内部通道
import shared.config as shared_config
import shared.http as http_util
import shared.log as log_util         # 0.8.37 公共层：日志行首时间戳
import shared.mcp_core as mcp_core    # 0.8.0 公共层：MCP 协议层
import trips as trip_mod              # 0.8.38 旅游记录（trip_ 前缀）

ROOT = Path(os.environ.get("SHOPLOG_ROOT", Path(__file__).resolve().parent.parent))
# 源码目录（与运行目录 ROOT 分离）：表结构定义文件在源码里，运行目录只有数据
SRC_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_SQL = SRC_ROOT / "docs" / "schema.sql"
DB = ROOT / "data" / "shopping.db"
# 会话常量统一来自 shared.auth（两个 Tab 共用一份登录态，不允许各写各的）
COOKIE_NAME = auth.COOKIE_NAME
COOKIE_MAX_AGE = auth.COOKIE_MAX_AGE

# ---------------- 进程角色（DailyLog 单库多服务） ----------------
# 同一份实现按角色启动不同进程，路由归属由 AUTH_EXACT_PATHS / AUTH_PREFIX_PATHS
# 声明。新增业务（如 trip）只需再加一个角色 + 一组路径，用户体系不必改动。
#   DAILYLOG_ROLE=auth  只服务用户体系端点（注册/登录/会话/API Key/用户管理/设置）
#   DAILYLOG_ROLE=shop  业务端点；用户体系端点反向代理到 auth 进程
# 角色取值：all（单进程，用户体系与业务都本地处理，开发/测试/单机默认）
#           auth（只服务用户体系）、shop（业务，用户体系端点反代给 auth）
ROLE = (os.environ.get("DAILYLOG_ROLE") or "all").strip().lower()
if ROLE not in ("all", "auth", "shop"):
    ROLE = "all"
SERVICE_NAME = {"all": "dailylog", "auth": "dailylog-auth", "shop": "dailylog-shop"}[ROLE]
AUTH_BASE = (os.environ.get("DAILYLOG_AUTH_BASE") or "http://127.0.0.1:8786").rstrip("/")
# /api/health 与 /api/version 不代理：各进程自报，便于运维区分是哪个服务在跑。
AUTH_EXACT_PATHS = frozenset({
    "/api/me", "/api/auth-check", "/api/settings",
    "/api/apikeys", "/api/apikeys/delete", "/api/users",
    "/api/register", "/api/login", "/api/logout", "/api/password", "/api/token",
    "/api/auth/users", "/api/auth/verify-password", "/api/auth/change-password",
    "/api/auth/verify-apikey", "/api/auth/import-apikey",
})
AUTH_PREFIX_PATHS = ("/api/users/", "/api/internal/")


def is_auth_path(path: str) -> bool:
    """该路径是否归 auth 服务（用户体系）所有。"""
    return path in AUTH_EXACT_PATHS or any(path.startswith(p) for p in AUTH_PREFIX_PATHS)
TOKEN_BYTES = auth.TOKEN_BYTES

# 公开广场允许暴露的字段白名单。
# 原则：**购买记录不公开**（价格、购买日期、渠道、地点、数量等），
# 其他与「商品/评价」有关的信息可以共享。
# 采用白名单而非黑名单：新增字段默认不公开，避免以后加字段时不小心泄露。
#
# 0.5.2 起公开广场改成「小红书式大图卡片」，因此额外放出：
#   - images：商品图（大图展示的主体；用户公开分享即视为同意展示图片）
#   - ingredients / nutrition / nutrition_analysis / eating_method：成分表、营养、食用方式
#   - 厂商、产地、规格、贮存等「其他信息」
# 仍**不放**的日期类字段：produced_date / expiry_date（生产日期、到期日属于购买记录，
# 只在本人记录页的「购买记录」折叠块里出现）。
PUBLIC_FIELDS = (
    "id", "user_id", "name", "brand", "category", "subcategory",
    "rating", "review", "share_note", "repurchase", "tags",
    "health_score", "health_level", "health_reason", "health_grade",
    "product_group", "flavor_name", "owner_name",
    # 图文与成分信息（公开广场大图卡片 + 默认折叠的详情）
    "images", "ingredients", "nutrition", "nutrition_analysis",
    "eating_method", "manufacturer", "manufacturer_address",
    "origin", "specs", "tips", "allergens", "storage_condition",
    "standard_no", "shelf_life",
)


# --------------------------------------------------------------------------
# 数据库 / 认证基础
# --------------------------------------------------------------------------
PASSWORD_ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
PASSWORD_DIGITS = "23456789"
# 自动生成的密码会被用户从控制台复制，故意避开 shell 里有特殊含义的 $ & ` " ' \ 等，
# 免得粘进命令行时被展开。用户自己设置的密码不受此限制。
PASSWORD_SYMBOLS = "!#%*-_=+"


def gen_password(length: int = 16) -> str:
    """生成满足 check_password_strength 的随机密码（大小写+数字+符号齐全）。"""
    pool = PASSWORD_ALPHABET + PASSWORD_DIGITS + PASSWORD_SYMBOLS
    while True:
        pw = "".join(secrets.choice(pool) for _ in range(max(12, length)))
        if check_password_strength(pw) is None:
            return pw


def bootstrap_admin(conn):
    """首次部署引导：users 表为空时创建默认管理员。

    没有这一步，全新部署会陷入死锁：注册默认关闭（allow_register=0），
    库里又没有账号，谁都登录不进来，也没有管理员能去打开注册开关。

    密码来源优先级：SHOPLOG_ADMIN_PASSWORD 环境变量 > 随机生成。
    随机密码会打印到控制台并写入 data/INITIAL_ADMIN.txt（权限 0600）。

    返回 (username, password) 或 None（已有用户，跳过）。
    """
    n = conn.execute("SELECT COUNT(*) FROM user_users").fetchone()[0]
    if n:
        return None
    username = (os.environ.get("SHOPLOG_ADMIN_USER") or "admin").strip()[:32] or "admin"
    password = os.environ.get("SHOPLOG_ADMIN_PASSWORD") or gen_password()
    token = secrets.token_hex(TOKEN_BYTES)
    conn.execute(
        "INSERT INTO user_users (username, password_hash, display_name, token, is_admin, "
        "is_active, created_at) VALUES (?,?,?,?,1,1,?)",
        (username, hash_password(password), username, token, now_str()),
    )
    conn.commit()
    # 落盘一份，方便从部署脚本 / 容器日志里找不到时回查
    try:
        notice = ROOT / "data" / "INITIAL_ADMIN.txt"
        notice.parent.mkdir(parents=True, exist_ok=True)
        notice.write_text(
            "DailyLog 首次部署生成的默认管理员\n"
            "请登录后立即修改密码，并删除本文件。\n\n"
            f"用户名: {username}\n密码:   {password}\n",
            encoding="utf-8",
        )
        os.chmod(notice, 0o600)
    except OSError:
        pass
    return username, password


def _add_missing_columns(conn, table, cols):
    """给已存在的旧表补列。表不存在时什么都不做（建表交给 schema.sql）。"""
    try:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return
    if not existing:          # 表不存在
        return
    for name, ddl in cols:
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def ensure_schema():
    """建表 + 补列 + 清理旧配置 + 首次部署引导。幂等，可重复执行。

    表结构唯一权威源是源码目录的 docs/schema.sql。运行目录（SHOPLOG_ROOT）
    只有数据，不含 docs/，所以这里不能按运行目录去找 schema.sql —— 那样在
    全新部署时会跳过建表，随后 ALTER TABLE 打在不存在的表上导致启动失败。

    **升级顺序很关键**：schema.sql 里有针对新列的 `CREATE INDEX`
    （`idx_users_deleted`、`idx_items_vis`）。旧库上这些列还不存在，
    直接 executescript 会在建索引那一步报 `Key column doesn't exist`，
    整个迁移中断。所以必须**先补列，再执行 schema.sql**。

    返回值：首次创建管理员时返回 (username, password)，否则 None。
    """
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect()
    # 第一步：旧库先补齐新列（全新库此时表还不存在，函数直接跳过）
    _add_missing_columns(conn, "user_users", [
        ("is_active", "INTEGER DEFAULT 1"),
        ("deleted_at", "VARCHAR(32)"),
        ("apikey", "VARCHAR(64)"),
    ])
    _add_missing_columns(conn, "shop_items", [
        ("user_id", "INTEGER"),
        ("health_score", "REAL"),
        ("health_level", "TEXT"),
        ("health_reason", "TEXT"),
        ("visibility", "VARCHAR(16) DEFAULT 'public'"),
        ("share_note", "TEXT"),
        ("consumed_at", "TEXT"),
    ])
    conn.commit()
    # 第二步：执行权威建表语句（幂等）
    if SCHEMA_SQL.exists():
        conn.executescript(SCHEMA_SQL.read_text(encoding="utf-8"))
    else:
        # 权威文件缺失（例如裁剪部署）：退回 shop.connect() 的建表逻辑
        conn.close()
        shop.connect().close()
        conn = db.connect()
    existing = {r[1] for r in conn.execute("PRAGMA table_info(shop_items)")}
    if "user_id" not in existing:
        conn.execute("ALTER TABLE shop_items ADD COLUMN user_id INTEGER")
    if "health_score" not in existing:
        conn.execute("ALTER TABLE shop_items ADD COLUMN health_score REAL")
    if "health_level" not in existing:
        conn.execute("ALTER TABLE shop_items ADD COLUMN health_level TEXT")
    if "health_reason" not in existing:
        conn.execute("ALTER TABLE shop_items ADD COLUMN health_reason TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_user ON shop_items(user_id)")
    # 清理旧模型配置：settings 键 + users.model_token 列
    conn.execute("DELETE FROM shop_settings WHERE skey IN ('model_base_url','model_api_key','model_name')")
    ucols = {r[1] for r in conn.execute("PRAGMA table_info(user_users)")}
    if "model_token" in ucols:
        try:
            conn.execute("ALTER TABLE user_users DROP COLUMN model_token")
        except Exception:
            pass
    # 增量补列：新版本字段（幂等，旧库自动升级）
    ucols2 = {r[1] for r in conn.execute("PRAGMA table_info(user_users)")}
    if "is_active" not in ucols2:
        conn.execute("ALTER TABLE user_users ADD COLUMN is_active INTEGER DEFAULT 1")
    if "deleted_at" not in ucols2:
        # 回收站：非空表示已软删除。数据全部保留，只是无法登录、不进公开广场。
        # 用 VARCHAR 而非 TEXT：MySQL 不允许 TEXT 列直接建索引。
        conn.execute("ALTER TABLE user_users ADD COLUMN deleted_at VARCHAR(32)")
    # API Key（0.6.31）：与登录会话 token 彻底解耦的长期凭据，供 MCP / CLI / skill 使用。
    # 背景：token 在每次 /api/login 时轮换（安全默认），静态 Bearer 客户端因此反复 401。
    # apikey 只在用户主动「重置 API Key」时轮换，登录、改密都不动它。
    if "apikey" not in ucols2:
        conn.execute("ALTER TABLE user_users ADD COLUMN apikey VARCHAR(64)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_deleted ON user_users(deleted_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_apikey ON user_users(apikey)")
    # 回填：老账号没有 apikey 时补一个（幂等，已有值不动）
    for _u in conn.execute("SELECT id FROM user_users WHERE apikey IS NULL OR apikey=''").fetchall():
        conn.execute("UPDATE user_users SET apikey=? WHERE id=?",
                     (secrets.token_hex(TOKEN_BYTES), _u[0]))
    icols = {r[1] for r in conn.execute("PRAGMA table_info(shop_items)")}
    if "visibility" not in icols:
        conn.execute("ALTER TABLE shop_items ADD COLUMN visibility VARCHAR(16) DEFAULT 'public'")
    if "share_note" not in icols:
        conn.execute("ALTER TABLE shop_items ADD COLUMN share_note TEXT")
    if "consumed_at" not in icols:
        # 保质期提醒页「吃完了/用完了」的持久化状态：旧库补列，未用完为 NULL
        conn.execute("ALTER TABLE shop_items ADD COLUMN consumed_at TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_vis ON shop_items(visibility)")
    # 购买记录拆表（0.6.0）：一次购买一行。旧库里每条 item 视为「买过一次」，
    # 把购买字段原样回填成首条 purchases，之后每次复购只新增 purchase 行。
    conn.execute("""
        INSERT INTO shop_purchases
            (user_id, item_id, purchase_date, price, currency, quantity, unit_price,
             original_price, paid_price, gift_card_value, jd_bean_value, channel, place, created_at)
        SELECT user_id, id,
               COALESCE(purchase_date, ''), price, currency, quantity, unit_price,
               original_price, paid_price, gift_card_value, jd_bean_value, channel, place, created_at
        FROM shop_items
        WHERE NOT EXISTS (SELECT 1 FROM shop_purchases p WHERE p.item_id = shop_items.id)
    """)
    # 回填可能出现空日期（旧脏数据），统一兜成今天，避免 NOT NULL 约束在 MySQL 上报错
    conn.execute("UPDATE shop_purchases SET purchase_date=? WHERE purchase_date IS NULL OR purchase_date=''",
                 (__import__("datetime").date.today().isoformat(),))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_purchases_item ON shop_purchases(item_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_purchases_user_date ON shop_purchases(user_id, purchase_date)")
    # 品类扩展表补列：列定义的权威源是 shop.EXT_SCHEMAS（查询投影由它生成），
    # docs/schema.sql 是同一份定义的落盘副本。两处曾经漂移过 —— beauty_items 少了
    # allergens / eating_method / standard_no，而 /api/items 的 LEFT JOIN 投影是按
    # EXT_SCHEMAS 生成的，于是每次拉列表都报 "no such column" 直接 500。
    # 这里按代码定义兜底补列：新库由 schema.sql 建好后无副作用，旧库（含两处定义
    # 不同步的库）启动时自动自愈。
    for _t, _cols in shop.EXT_SCHEMAS.items():
        _add_missing_columns(conn, shop.ext_table(_t), [(c, "TEXT") for c in _cols])
    conn.commit()
    # 首次部署引导只由 auth 角色做：多进程并发启动时都去建管理员会撞
    # user_users.username 唯一约束（实测 shop 抢在 auth 后面进来直接崩）。
    # 只有承担用户体系建表的角色（auth / 单进程 all）才能引导首个管理员。
    created = bootstrap_admin(conn) if ROLE in ("auth", "all") else None
    conn.close()
    return created



def utility_auth_base() -> str:
    """水电费网关地址（仅用于吊销 Key 后通知它清缓存，回环）。"""
    v = (os.environ.get("SHOPLOG_UTILITY_AUTH_BASE") or "").strip()
    return (v or "http://127.0.0.1:8099").rstrip("/")


def purge_utility_apikey_cache() -> bool:
    """通知水电费进程清空 API Key 校验缓存（0.7.1 统一凭据用）。

    为什么需要：水电费侧对「Key 是否有效」做 60s 正向缓存，用户在**购物 Tab**
    里吊销 Key 时，那个缓存不会自己知道，会出现「主站已 401、水电费还 200」。
    这里删完立刻喊一声，把窗口压到零。失败只记日志：吊销本身已成功，
    最坏情况是水电费最多再放行 60 秒。
    """
    sec = internal_auth_token()
    if not sec:
        return False        # 内部通道未配置：水电费侧根本没启用 Key 校验
    url = utility_auth_base() + "/api/internal/purge-apikey-cache"
    req = urllib.request.Request(
        url, data=b"{}", method="POST",
        headers={"Content-Type": "application/json", "X-Internal-Token": sec})
    try:
        with urllib.request.urlopen(req, timeout=1.0) as resp:
            return 200 <= resp.status < 300
    except Exception:
        # 水电费没起 / 端口变了：静默忽略，别把购物侧的管理操作拖慢或报错
        return False


def connect():
    conn = db.connect()
    return conn


def internal_auth_token() -> str:
    """回环互通共享密钥（水电费子系统内部通道用）。

    0.8.0 起读取逻辑收敛到 shared.config：环境变量 SHOPLOG_INTERNAL_TOKEN >
    config.local.json 的 ``internal_auth_token``。未配置时该通道整体关闭（返回空串），
    主站登录 / 会话 / API Key 都不受影响。
    """
    return shared_config.ShoppingSettings(ROOT).internal_token


# --------------------------------------------------------------------------
# 密码策略（实现统一在 shared.auth，两侧同一份）
# --------------------------------------------------------------------------
PWD_MIN = 8
PWD_MAX = 128


def check_password_strength(pw: str) -> str | None:
    """密码复杂度校验（0.8.0 起委托 shared.auth，规则与文案不变）。

    规则（与前端提示保持一致）：
      - 长度 8-128
      - 至少包含 字母、数字、符号 中的两类
      - 不得为纯重复字符（如 aaaaaaaa / 11111111）
      - 不得包含用户名（由调用方单独校验）
    """
    return auth.check_password_strength(pw, min_len=PWD_MIN, max_len=PWD_MAX)


def hash_password(password: str) -> str:
    """``pbkdf2_sha256$salt$hash``（3 段 / 120000 次迭代），实现见 shared.auth。"""
    return auth.hash_password(password)


def verify_password(password_hash: str, password: str) -> bool:
    """校验 PBKDF2 哈希，兼容 3 段与 4 段（iters）两种历史格式，见 shared.auth。

    统一用户体系后两人共用一个 users 表，两种格式必须都能登录，
    否则历史上的 utility 账号会在合并登录页里被判为密码错误。
    """
    return auth.verify_password(password_hash, password)


def get_setting(conn, key, default=None):
    """系统级设置（如 allow_register）。

    单库后归 user_ 前缀：写入方只有 auth 服务，shop / util 只读，
    这样「注册开关」不必让业务进程持有 shop_settings 写权限。
    旧库仍回退 shop_settings，迁移脚本会把值搬过来。
    """
    try:
        r = conn.execute("SELECT value FROM user_system_settings WHERE skey=?", (key,)).fetchone()
        if r is not None:
            return r[0]
    except Exception:
        pass
    try:
        r = conn.execute("SELECT value FROM shop_settings WHERE skey=?", (key,)).fetchone()
        return r[0] if r else default
    except Exception:
        return default


def set_setting(conn, key, value):
    """写系统级设置。

    正常写 ``user_system_settings``（auth 独占写的用户域表）。该表需要管理凭据
    建出来（``scripts/dailylog_migrate.py``），业务账号没有 DDL 权限；因此在表
    尚未建好时回退到历史表 ``shop_settings``，保证设置页在切换窗口内不报错。
    """
    try:
        conn.execute("INSERT INTO user_system_settings (skey, value) VALUES (?,?) "
                     "ON CONFLICT(skey) DO UPDATE SET value=excluded.value", (key, value))
        return
    except Exception:
        pass
    conn.execute("INSERT INTO shop_settings (skey, value) VALUES (?,?) "
                 "ON CONFLICT(skey) DO UPDATE SET value=excluded.value", (key, value))


def token_from_request(handler) -> str | None:
    """Bearer 优先、再看 Cookie（兼容既有脚本用登录 token 调 REST）。"""
    return auth.token_from_request(handler)


def bearer_from_request(handler) -> str | None:
    """只取 Authorization: Bearer 的值（MCP / CLI / skill 的通道）。"""
    return auth.bearer_from_request(handler)


def cookie_from_request(handler) -> str | None:
    """只取网页会话 Cookie 的值（浏览器通道）。"""
    return auth.cookie_from_request(handler)


# 401 文案：必须让调用方（含 AI 客户端）一眼看清是「该换 apikey 了」，
# 而不是笼统的「未登录」，否则客户端会拿登录 token 反复重试，白烧 token。
ERR_INVALID_APIKEY = (
    "API Key 无效：Bearer 必须填网页「设置 → API Key」里的长期 apikey，"
    "不能用登录 token（token 每次登录都会轮换）。"
    "请让用户提供新的 apikey 后填入 MCP 配置，不要重复重试。"
)


def get_user(handler, apikey_only=False):
    """解析请求身份（0.6.32）。

    两个凭据各走各的通道，不再互相顶替：
    - Cookie：只认 user_users.token（网页会话）
    - Bearer：默认先认 user_users.token（兼容既有脚本用登录 token 调 REST），
      未命中再认 user_users.apikey；`apikey_only=True` 时**只认 apikey**。

    MCP 端点（/api/mcp）强制 apikey_only：它的调用方是 AI 客户端 / 长期脚本，
    一旦填了会随登录轮换的 token，就会出现「时好时坏 401」并让人分不清
    到底是 apikey 错还是服务挂了。
    """
    cookie_token = cookie_from_request(handler)
    bearer_token = bearer_from_request(handler)
    if not cookie_token and not bearer_token:
        return None
    conn = connect()
    try:
        u = None
        if cookie_token:
            u = conn.execute("SELECT * FROM user_users WHERE token=?", (cookie_token,)).fetchone()
        if u is None and bearer_token:
            if not apikey_only:
                u = conn.execute("SELECT * FROM user_users WHERE token=?", (bearer_token,)).fetchone()
            if u is None:
                # 0.6.35：新表优先——一个用户可持有多把 UUID key，页面可增删
                try:
                    _ak = conn.execute(
                        "SELECT user_id FROM user_mcp_apikeys WHERE api_key=? AND is_active=1",
                        (bearer_token,)).fetchone()
                except Exception:
                    _ak = None   # 老库还没建 mcp_apikeys，退回旧字段
                if _ak is not None:
                    u = conn.execute("SELECT * FROM user_users WHERE id=?",
                                     (_ak[0] if not isinstance(_ak, dict) else _ak["user_id"],)).fetchone()
                    if u is not None:
                        try:
                            conn.execute("UPDATE user_mcp_apikeys SET last_used=? WHERE api_key=?",
                                         (now_str(), bearer_token))
                            conn.commit()
                        except Exception:
                            pass
            if u is None:
                # 兼容旧值：user_users.apikey（自助重置接口仍会轮换它）
                u = conn.execute(
                    "SELECT * FROM user_users WHERE apikey=? AND apikey IS NOT NULL AND apikey<>''",
                    (bearer_token,)).fetchone()
    finally:
        conn.close()
    if not u:
        return None
    d = dict(u)
    # 被管理员停用（is_active=0）或已进回收站（deleted_at 非空）：token 立即失效
    if not d.get("is_active", 1):
        return None
    if d.get("deleted_at"):
        return None
    return d


def require_user(fn):
    def wrapper(handler, *args, **kwargs):
        user = get_user(handler)
        if not user:
            return handler._send(401, {"ok": False,
                                       "error": "未登录或凭据无效：网页请用 Cookie 登录，"
                                                "脚本请用 Authorization: Bearer <apikey>"})
        return fn(handler, user, *args, **kwargs)
    return wrapper


def require_mcp_user(fn):
    """MCP 专用：Bearer 必须是长期 apikey。

    401 时把原因说死（apikey 错/缺），并明确告诉调用方「别重试、要新 key」——
    AI 客户端看到 HttpError 只会反复重连，含糊文案等于让它无限烧 token。
    """
    def wrapper(handler, *args, **kwargs):
        user = get_user(handler, apikey_only=True)
        if not user:
            if bearer_from_request(handler):
                return handler._send(401, {"ok": False,
                                           "error": ERR_INVALID_APIKEY,
                                           "error_code": "invalid_apikey"})
            return handler._send(401, {"ok": False,
                                       "error": "MCP 需要 Authorization: Bearer <apikey>",
                                       "error_code": "missing_apikey"})
        return fn(handler, user, *args, **kwargs)
    return wrapper


def require_admin(fn):
    """管理员专用接口，与 require_user 组合使用。

    用法（注意顺序：require_user 在外层，先注入 user）：
        @require_user
        @require_admin
        def handler(self, user): ...

    require_user 调用时传入 (handler, user)，require_admin 收到 user 后校验再转发。
    """
    def wrapper(handler, user, *args, **kwargs):
        if not user.get("is_admin"):
            return handler._send(403, {"ok": False, "error": "需要管理员权限"})
        return fn(handler, user, *args, **kwargs)
    return wrapper


# --------------------------------------------------------------------------
# 记录读写（复用 shop.py 的分表逻辑）
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# 购买记录（purchases）：一次购买一行，商品档案 items 1:N
# --------------------------------------------------------------------------
# items 上的 price / purchase_date / quantity / channel / place / 各类价格列保留为
# 「最近一次购买」的冗余缓存（写入时与 purchases 同步），历史一律以 purchases 为准。
PURCHASE_COLS = (
    "purchase_date", "price", "currency", "quantity", "unit_price",
    "original_price", "paid_price", "gift_card_value", "jd_bean_value",
    "channel", "place", "note",
)


def _norm_date(v):
    """把日期规范成 YYYY-MM-DD；不合法则返回今天。"""
    s = str(v or "").strip()[:10]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    return __import__("datetime").date.today().isoformat()


def build_purchase_sql(user_id, item_id, fields):
    """构造 INSERT purchases 语句。返回 (sql, values)"""
    now = __import__("datetime").datetime.now().isoformat(timespec="seconds")
    vals = {"user_id": user_id, "item_id": item_id, "created_at": fields.get("created_at") or now}
    for c in PURCHASE_COLS:
        vals[c] = fields.get(c)
    if vals.get("purchase_date"):
        vals["purchase_date"] = _norm_date(vals["purchase_date"])
    else:
        vals["purchase_date"] = __import__("datetime").date.today().isoformat()
    if vals.get("quantity") in (None, ""):
        vals["quantity"] = 1
    cols = ["user_id", "item_id"] + list(PURCHASE_COLS) + ["created_at"]
    sql = f"INSERT INTO shop_purchases ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    return sql, [vals[c] for c in cols]


def fetch_purchases(conn, item_ids):
    """批量取购买记录。返回 {item_id: [purchase_dict, ...]}（按日期倒序）。"""
    out = {i: [] for i in item_ids}
    if not item_ids:
        return out
    q = ",".join("?" * len(item_ids))
    rows = conn.execute(
        f"SELECT * FROM shop_purchases WHERE item_id IN ({q}) "
        "ORDER BY purchase_date DESC, id DESC", list(item_ids)).fetchall()
    for r in rows:
        # 不用 shop.row_to_dict：那是给 items 用的（会补 images/tags/nutrition 等）
        d = {k: r[k] for k in r.keys()}
        out.setdefault(d["item_id"], []).append(d)
    return out


def purchase_summary(items, pmap):
    """把购买历史挂到商品上：次数、总花费、均价、首次/最近购买日期。"""
    for it in items:
        ps = pmap.get(it.get("id")) or []
        prices = [p.get("price") for p in ps if p.get("price") is not None]
        dates = sorted(p.get("purchase_date") for p in ps if p.get("purchase_date"))
        it["purchases"] = ps
        it["purchase_count"] = len(ps)
        it["total_spent"] = round(sum(prices), 2) if prices else None
        it["avg_price"] = round(sum(prices) / len(prices), 2) if prices else None
        it["min_price"] = min(prices) if prices else None
        it["max_price"] = max(prices) if prices else None
        it["first_purchase_date"] = dates[0] if dates else None
        it["last_purchase_date"] = dates[-1] if dates else None
    return items


def build_add_sql(user_id, fields):
    """构造 INSERT items 语句（含 user_id）。返回 (sql, values)"""
    cols = ["user_id", "purchase_date", "category", "subcategory", "name", "brand", "price",
            "currency", "quantity", "channel", "place", "rating", "original_price",
            "paid_price", "gift_card_value", "jd_bean_value", "unit_price",
            "review", "tags", "repurchase", "images", "source",
            "purchase_history", "product_group", "flavor_name", "created_at",
            "ingredients", "nutrition", "health_score", "health_level", "health_reason",
            "visibility", "share_note"]
    vals = []
    for c in cols:
        v = fields.get(c)
        if c == "user_id":
            v = user_id
        elif c == "visibility":
            # 默认公开分享；只接受 public / private
            v = "private" if str(v or "").lower() == "private" else "public"
        elif c == "created_at":
            v = v or __import__("datetime").datetime.now().isoformat(timespec="seconds")
        elif c == "purchase_date" and not v:
            v = __import__("datetime").date.today().isoformat()
        vals.append(v)
    sql = f"INSERT INTO shop_items ({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    return sql, vals


def ext_insert(conn, item_id, category, fields):
    """新建扩展表行。只写入请求体中出现的字段，其余留空。

    即使没有任何字段值也要建行——保证每条属于该品类的记录在扩展表里
    都有对应行，LEFT JOIN 的结果才稳定。
    """
    ext = shop.CAT_TO_EXT.get(category)
    if not ext:
        return
    ev = {}
    for c in shop.EXT_SCHEMAS[ext]:
        if c == "flavors":
            v = fields.get("flavors")
            if v is not None:
                ev[c] = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
        else:
            v = fields.get(c)
            if v is not None:
                ev[c] = v
    exists = conn.execute(f"SELECT 1 FROM {shop.ext_table(ext)} WHERE item_id=?", (item_id,)).fetchone()
    if exists:
        # 已有行 → 增量更新（只写请求体里出现的字段）
        if ev:
            sets = ", ".join(f"{c} = ?" for c in ev)
            conn.execute(f"UPDATE {shop.ext_table(ext)} SET {sets} WHERE item_id=?", [*ev.values(), item_id])
        return
    if ev:
        conn.execute(
            f"INSERT INTO {shop.ext_table(ext)} (item_id, {','.join(ev.keys())}) VALUES (?, {','.join('?' * len(ev))})",
            [item_id, *ev.values()],
        )
    else:
        conn.execute(f"INSERT INTO {shop.ext_table(ext)} (item_id) VALUES (?)", [item_id])


def ext_update(conn, item_id, category, fields):
    """增量更新扩展表：只写入请求体中**实际出现**的字段。

    旧实现是"先 DELETE 扩展行，再按请求体重建"，而网页表单只提交少数字段，
    导致 manufacturer / license / nutrition 等未提交字段被静默清空。
    这里改为：请求体里出现才写，不出现就保留原值。
    """
    ext = shop.CAT_TO_EXT.get(category)
    if not ext:
        return
    has_row = conn.execute(
        f"SELECT 1 FROM {shop.ext_table(ext)} WHERE item_id=?", (item_id,)).fetchone()
    ev = {}
    for c in shop.EXT_SCHEMAS[ext]:
        if c not in fields:
            continue  # 未提交 → 保留原值
        v = fields[c]
        if v is None:
            continue
        if c == "flavors":
            v = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
        ev[c] = v
    if not ev:
        # 只改分类、没提交任何扩展字段时，若目标扩展表还没有行也要补一行空行：
        # 否则「其他 → 食物」这类纠正后，该记录在 food_items 里永远没有对应行，
        # 规格/标准号/委托方等字段无处可写（曾经踩过）。
        if not has_row:
            conn.execute(f"INSERT INTO {shop.ext_table(ext)} (item_id) VALUES (?)", [item_id])
        return
    if has_row:
        sets = ", ".join(f"{c} = ?" for c in ev)
        conn.execute(f"UPDATE {shop.ext_table(ext)} SET {sets} WHERE item_id=?",
                     [*ev.values(), item_id])
    else:
        conn.execute(
            f"INSERT INTO {shop.ext_table(ext)} (item_id, {','.join(ev.keys())}) VALUES (?, {','.join('?' * len(ev))})",
            [item_id, *ev.values()],
        )


def row_to_item(row):
    d = shop.row_to_dict(row)
    return d


def parse_nutrition(raw):
    """营养字段可能是 dict（JSON body）也可能是 JSON 字符串（DB / 表单），统一成 dict。"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            v = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        return v if isinstance(v, dict) else None
    return None


def jsonify_fields(body):
    """把 API 里可能以**对象形式**提交的字段序列化成 JSON 文本。

    网页表单和 MCP 工具都会先序列化，但直接调 /api/add、/api/update 的调用方
    （脚本、测试）可能直接传 dict/list —— 以前会一路带到 SQL 里，
    以「RemoteDisconnected」的形式把连接崩掉。这里统一兜住。
    """
    for f in ("nutrition", "flavors", "purchase_history", "images"):
        v = body.get(f)
        if f == "nutrition" and v not in (None, "", {}):
            # 键名/单位归一化在这里统一做：MCP、网页、脚本三个入口都受益。
            # strict=True：解析不出来就抛 ValueError（→ 4xx），绝不静默写 null，
            # 否则会把库里已有的营养数据悄悄抹平，前端整块营养表随之消失。
            #
            # 多口味兜底（历史数据返工点）：一个商品多个口味时，常见违规写法是把
            # 第二个口味的表塞进 nutrition 的嵌套键（如 "香辣味_每100克": {...}），
            # 归一化只认标准键 → 嵌套表被静默丢弃，最后只剩主口味一组数值。
            # 这里先把嵌套口味表拆出来迁到 flavors，再归一化剩余部分。
            base, extra = extract_flavor_nutrition(v)
            body[f] = json.dumps(normalize_nutrition(base, strict=True), ensure_ascii=False) \
                if base else None
            if not base:
                body.pop(f, None)  # 顶层表为空（全是口味表）→ 不写 nutrition，避免抹成 null
            if extra:
                merged = merge_flavors(normalize_flavors(body.get("flavors")) or [], extra)
                body["flavors"] = json.dumps(merged, ensure_ascii=False)
                print(f"[warn] nutrition 内嵌多口味表已拆分到 flavors：{[e['flavor'] for e in extra]}",
                      file=sys.stderr)
            continue
        if f == "flavors" and v not in (None, "", []):
            # 多口味统一结构：[{flavor, spec, nutrition, ingredients, ...}]，
            # 兼容旧的纯字符串数组（["提拉米苏×2"]）。
            body[f] = json.dumps(normalize_flavors(v, strict=True), ensure_ascii=False)
            continue
        if isinstance(v, (dict, list)):
            body[f] = json.dumps(v, ensure_ascii=False)
    return body


HEALTH_FIELDS = ("health_score", "health_level", "health_reason")


def strip_health_override(body, user):
    """评分只由服务端 compute_health 产出，调用方传入的 health_* 一律丢弃。

    以前 /api/add、/api/update 只要带上 health_score 就直接写库，
    MCP / 网页 / 脚本都能绕过评分规则手填一个数（实测误传 1 分即落库）。
    现在默认强制丢弃并重算；管理员人工复核确需覆盖时，显式传
    force_health=true 才放行。返回「是否放行人工覆盖」。
    """
    force = bool(body.get("force_health")) and bool((user or {}).get("is_admin"))
    if not force:
        for f in HEALTH_FIELDS:
            body.pop(f, None)
    body.pop("force_health", None)
    return force


NUTRI_ALIASES = {
    "energy": "energy_kj", "energy_kj": "energy_kj", "energy_kcal": "energy_kj",
    "kj": "energy_kj", "kcal": "energy_kj", "千焦": "energy_kj", "千卡": "energy_kj",
    "能量": "energy_kj", "能量(kj)": "energy_kj", "能量(kcal)": "energy_kj",
    "protein": "protein_g", "protein_g": "protein_g", "蛋白质": "protein_g",
    "fat": "fat_g", "fat_g": "fat_g", "脂肪": "fat_g",
    "trans_fat": "trans_fat_g", "trans_fat_g": "trans_fat_g", "反式脂肪": "trans_fat_g",
    "carbs": "carbs_g", "carb": "carbs_g", "carbohydrate": "carbs_g",
    "carbohydrates": "carbs_g", "carbs_g": "carbs_g", "碳水化合物": "carbs_g",
    "sugar": "sugar_g", "sugars": "sugar_g", "sugar_g": "sugar_g", "糖": "sugar_g",
    "fiber": "fiber_g", "fiber_g": "fiber_g", "dietary_fiber": "fiber_g",
    "dietary_fiber_g": "fiber_g", "膳食纤维": "fiber_g",
    "sodium": "sodium_mg", "sodium_mg": "sodium_mg", "钠": "sodium_mg",
    "calcium": "calcium_mg", "calcium_mg": "calcium_mg", "钙": "calcium_mg",
}
NUTRI_KCAL_KEYS = {"energy_kcal", "kcal", "千卡", "能量(kcal)"}
NUTRI_ORDER = ("energy_kj", "protein_g", "fat_g", "trans_fat_g", "carbs_g",
               "sugar_g", "fiber_g", "sodium_mg", "calcium_mg")
# 走「食品」健康评分（营养 + 配料规则）的分类标准值。
# 与 mcp_tools.CATEGORIES 保持一致，改动需同步。
FOOD_CATEGORIES = {"食物", "餐饮"}

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _nutri_num(v):
    """把 '12.5g'、'1250kJ'、'≤5'、'12-15' 之类的值转成数字。"""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = _NUM_RE.search(str(v))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


# 文本形式的营养成分表解析规则：标签 → (标准键, 单位换算)
# 顺序敏感：先剔掉「饱和脂肪 / 反式脂肪 / 乳糖」这类长标签，
# 否则「脂肪」「糖」的正则会先命中它们，把 15.3g 脂肪解析成 1.2g 饱和脂肪。
_NUTRI_TEXT_RULES = [
    ("trans_fat_g", r"反式脂肪(?:酸)?", 1.0),
    ("protein_g", r"蛋白质", 1.0),
    ("carbs_g", r"碳水化合物", 1.0),
    ("sugar_g", r"(?<!乳)糖(?!醇)", 1.0),
    ("fiber_g", r"膳食纤维", 1.0),
    ("sodium_mg", r"钠", 1.0),
    ("calcium_mg", r"钙", 1.0),
    # 脂肪放最后，且不允许前面紧跟「饱和/反式」
    ("fat_g", r"(?<![和反]饱和)(?<!反式)脂肪", 1.0),
]
_NUTRI_TEXT_UNIT_RE = re.compile(
    r"(-?\d+(?:\.\d+)?)\s*(kj|千焦|kcal|千卡|大卡|mg|毫克|g|克)?", re.I)


def parse_nutrition_text(raw):
    """从「每100g：能量1777kJ、蛋白质4.5g、脂肪15.3g、钠798mg」这类自然语言里抽营养。

    背景：MCP/OCR/人手录入经常给一段中文营养串而不是对象。以前这种串会被
    静默丢成 None，再用 json.dumps(None) 写成 "null" 覆盖库里的真实值 ——
    「录了营养，页面上营养表却是空的」正是这个原因。空字符串/无任何可识别
    标签时返回 None，由调用方决定是报错还是跳过。
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw
    out = {}
    # 能量单独处理：kJ 直取，kcal 按 4.184 折算
    m = re.search(r"(?:能量|热量)[^0-9\-]{0,8}(-?\d+(?:\.\d+)?)\s*(kj|千焦|kcal|千卡|大卡)?", s, re.I)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "").lower()
        if unit in ("kcal", "千卡", "大卡"):
            val = round(val * 4.184, 1)
        out["energy_kj"] = val
    for key, label, scale in _NUTRI_TEXT_RULES:
        mm = re.search(label + r"[^0-9\-]{0,6}" + _NUTRI_TEXT_UNIT_RE.pattern, s)
        if not mm:
            continue
        val = float(mm.group(1))
        unit = (mm.group(2) or "").lower()
        # 钠/钙按 mg 存储，文本写成「0.8g」要乘 1000；反过来 g 类写成 mg 要除
        if key in ("sodium_mg", "calcium_mg") and unit in ("g", "克"):
            val = val * 1000
        elif key not in ("sodium_mg", "calcium_mg") and unit in ("mg", "毫克"):
            val = val / 1000
        out[key] = val
    return out or None


def normalize_nutrition(raw, strict=False):
    """营养键名/单位归一化（**历史返工重灾区**）。

    OCR、MCP、手工脚本习惯用 energy/protein/... 或中文键名，而前端
    nutriTable() 只认 NUTRI_ORDER 里的标准键，非标键会被静默丢弃 ——
    表现为「录了营养但页面不显示、健康分偏低」。这里在入口统一收口，
    服务端成为唯一规范源。

    strict=True（API 写入入口）时，解析不出来直接抛 ValueError，
    让调用方看到 4xx 报错，而不是把 nutrition 写成 "null" 抹掉已有数据。
    """
    d = parse_nutrition(raw)
    if not d:
        # 字符串形式的营养成分表：先尝试按标签抽，再退回 None
        d = parse_nutrition_text(raw) if isinstance(raw, str) else None
        if strict and raw not in (None, "", {}, []):
            if not d:
                raise ValueError(
                    "nutrition 无法解析：请传对象 "
                    "{\"energy_kj\":1777,\"protein_g\":4.5,\"fat_g\":15.3,\"carbs_g\":...}，"
                    "或含「能量/蛋白质/脂肪/碳水/糖/钠」等标签与数值的文本；"
                    f"当前收到：{str(raw)[:80]!r}")
            print(f"[warn] nutrition 文本已自动解析：{str(raw)[:60]}...", file=sys.stderr)
        if not d:
            return d
    out = {}
    for k, v in d.items():
        key = NUTRI_ALIASES.get(str(k).strip().lower()) or NUTRI_ALIASES.get(str(k).strip())
        n = _nutri_num(v)
        if not key or n is None:
            continue
        if key == "energy_kj" and (str(k).strip().lower() in NUTRI_KCAL_KEYS
                                   or str(k).strip() in NUTRI_KCAL_KEYS):
            n = round(n * 4.184, 1)
        prev = out.get(key)
        out[key] = round(n, 2) if prev is None else prev
    # 保序输出，便于 data.js 与菜单元数据阅读
    return {k: out[k] for k in NUTRI_ORDER + tuple(sorted(set(out) - set(NUTRI_ORDER)))
            if k in out}


# ---------------- 多口味商品（一个商品多个口味，各自独立配料表 / 营养表） ----------------
# 规范结构：flavors = [
#   {"flavor": "香辣味", "spec": "80g",
#    "nutrition": {"energy_kj": 2514, ...}, "ingredients": "猪肉、辣椒、...", ...}, ...]
# 历史写法兼容：纯字符串数组 ["提拉米苏×2", "巴斯克×2"]（只当口味清单，无独立数据）。
FLAVOR_NAME_KEYS = ("flavor", "flavor_name", "口味", "名称", "name")
FLAVOR_ORDER = ("flavor", "spec", "nutrition", "ingredients", "nutrition_analysis",
                "additives", "additive_count", "eating_method", "note")
# 「香辣味_每100克」「烧烤味（每100g）」「原味/per 100g」这类嵌套口味表键名
_FLAVOR_NUT_RE = re.compile(
    r"^(.+?)\s*[_\-—/（(]*\s*(?:每\s*100\s*(?:g|克)|per\s*100\s*g|100\s*g)\s*[)）]*$", re.I)
_FLAVOR_MARK_KEYS = ("_flavor", "_口味", "flavor", "口味", "flavor_name")


def parse_flavors(raw):
    """flavors 字段可能是 list（JSON body）/ JSON 字符串（DB）/ 单个 dict，统一成 list。"""
    if raw in (None, "", {}, []):
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            v = json.loads(s)
        except (json.JSONDecodeError, TypeError):
            return [{"flavor": s}]  # 裸字符串当单个口味名
        return parse_flavors(v)
    if isinstance(raw, dict):
        return [raw]
    if isinstance(raw, list):
        return raw
    return []


def normalize_flavors(raw, strict=False):
    """多口味规范化：口味名必填、口味内 nutrition 走同一套标准键归一化、同名合并。

    这是「两个配料表两个营养成分必须分开记」的服务端收口点：
    以前 flavors 只是自由格式字符串数组，服务端既不校验也不拆分，
    多口味商品于是被压进顶层 nutrition 的嵌套键里，归一化时整块丢失。
    """
    queue = parse_flavors(raw)
    if not queue:
        return queue
    out, idx_by_name = [], {}
    i = -1
    while i + 1 < len(queue):  # 用索引遍历：口味内再嵌口味表时 queue 会追加，需要一并处理
        i += 1
        el = queue[i]
        if isinstance(el, str):
            name = el.strip()
            if not name:
                continue
            ent = {"flavor": name}
        elif isinstance(el, dict):
            name = ""
            for k in FLAVOR_NAME_KEYS:
                if el.get(k) not in (None, ""):
                    name = str(el[k]).strip()
                    break
            if not name:
                if strict:
                    raise ValueError(
                        f"flavors[{i}] 缺少口味名：请用 {{'flavor':'香辣味','nutrition':{{...}},"
                        f"'ingredients':'...'}}；当前收到：{str(el)[:80]}")
                continue
            ent = {"flavor": name}
            spec = el.get("spec") or el.get("规格") or el.get("net_content")
            if spec not in (None, ""):
                ent["spec"] = str(spec).strip()
            nut = el.get("nutrition")
            base, extra = extract_flavor_nutrition(nut)  # 口味内再嵌口味表 → 提升为同级
            queue.extend(extra)  # 追加到队列尾部，由外层 while 继续处理
            if base:
                ent["nutrition"] = normalize_nutrition(base, strict=strict)
            ing = el.get("ingredients")
            if ing not in (None, ""):
                ent["ingredients"] = str(ing).strip()
            for k in FLAVOR_ORDER:
                if k in ent or k in ("flavor", "spec", "nutrition", "ingredients"):
                    continue
                if el.get(k) not in (None, "", []):
                    ent[k] = el[k]
            # 未知键透传（保持扩展性），但不允许口味内再挂 flavors 嵌套层级
            for k, v in el.items():
                if k in ent or k in FLAVOR_NAME_KEYS or k == "flavors":
                    continue
                if v not in (None, "", []):
                    ent[k] = v
        else:
            continue
        if name in idx_by_name:  # 同名口味合并（后者只补空字段）
            tgt = out[idx_by_name[name]]
            for k, v in ent.items():
                if tgt.get(k) in (None, "", {}):
                    tgt[k] = v
            continue
        idx_by_name[name] = len(out)
        ordered = {k: ent[k] for k in FLAVOR_ORDER if k in ent}
        for k, v in ent.items():
            if k not in ordered:
                ordered[k] = v
        out.append(ordered)
    return out


def extract_flavor_nutrition(nut):
    """从 nutrition 里识别「多口味嵌套表」，返回 (顶层表, [{flavor, nutrition}, ...])。

    典型违规数据：{"benchmark":"每100克","energy_kj":2514,...,"_flavor":"烧烤味",
                   "香辣味_每100克":{"energy_kj":2480,...}}
    顶层表自带 "_flavor" 标记时，也把它当作一个口味条目，保证两个口味都不丢。
    """
    if not isinstance(nut, dict) or not nut:
        return nut, []
    base, extra, mark = {}, [], None
    for k, v in nut.items():
        ks = str(k).strip()
        if ks in _FLAVOR_MARK_KEYS and not isinstance(v, (dict, list)):
            if ks in ("_flavor", "_口味", "flavor_name") or ks in ("flavor", "口味"):
                mark = str(v).strip() or mark
            continue
        if isinstance(v, dict) and v:
            m = _FLAVOR_NUT_RE.match(ks)
            if m:
                extra.append({"flavor": m.group(1).strip(), "nutrition": v})
                continue
        base[k] = v
    if mark and base and any(_nutri_num(x) is not None for x in base.values()):
        # 顶层表其实是「标记口味」自己的表 → 也拆成独立口味，避免主口味数据丢失
        extra.insert(0, {"flavor": mark, "nutrition": base})
        base = {}
    return base, extra


def merge_flavors(existing, incoming):
    """把（来自 nutrition 拆分的）口味条目并入已有 flavors，同名不覆盖已有数据。"""
    out = list(existing or [])
    by_name = {str(f.get("flavor")): f for f in out if isinstance(f, dict)}
    for inc in incoming or []:
        name = str(inc.get("flavor") or "").strip()
        if not name:
            continue
        tgt = by_name.get(name)
        if tgt is None:
            ent = {"flavor": name}
            if inc.get("nutrition"):
                ent["nutrition"] = inc["nutrition"]
            out.append(ent)
            by_name[name] = ent
            continue
        for k, v in inc.items():
            if tgt.get(k) in (None, "", {}):
                tgt[k] = v
    return out


def refresh_site():
    """记录写入后自动重建 site/data.js —— 录入即上线，无需再手跑脚本。"""
    try:
        import sync_site
        n = sync_site.build(quiet=True)
        return {"ok": True, "items": n}
    except Exception as e:  # 站点重建失败不应阻断写入
        print(f"[warn] sync_site 失败: {e}", file=sys.stderr)
        return {"ok": False, "error": str(e)}


def compute_health(fields):
    """按「营养 + 配料」算健康评分，返回 hs dict；两者都没有时返回 None（不硬凑分）。

    服务端是健康评分的**唯一权威来源**：新增（/api/add，含 OCR 上传）与
    更新（/api/update 改了营养/配料）都走这里，前端只负责展示，不再另算一套。

    多口味商品（flavors 各带独立营养表/配料表）：逐口味分别计分，商品分取
    **最低分那个口味**（一包多口味，风险最差的口味才代表它），reason 里注明口味。
    """
    nut = parse_nutrition(fields.get("nutrition"))
    ing = fields.get("ingredients")
    cat = (fields.get("category") or "").strip()
    # 分类标准值是「食物」：早先这里只认「食品」「零食」，而归一化会把它们改写
    # 成「食物」，结果所有食品都掉进化妆品评分分支，输出「含香精，敏感头皮
    # 可能刺激」这种荒唐结论。这里按标准值判定，同时兼容未归一的历史数据。
    is_food = cat in FOOD_CATEGORIES or cat in ("食品", "零食", "吃的")

    def score_one(n, i):
        if is_food:
            return health_score.score_food(n, i)
        return health_score.score_cosmetic(i)

    flavs = [f for f in parse_flavors(fields.get("flavors"))
             if isinstance(f, dict) and (f.get("nutrition") or (f.get("ingredients") or "").strip())]
    if flavs:
        scored = []
        for f in flavs:
            hs = score_one(normalize_nutrition(f.get("nutrition")) if f.get("nutrition") else None,
                           f.get("ingredients"))
            if hs:
                scored.append((str(f.get("flavor") or "").strip(), hs))
        if scored:
            worst_name, worst = min(scored, key=lambda x: x[1]["score"])
            agg = dict(worst)
            detail = [{"flavor": n, "score": h["score"], "level": h["level"]} for n, h in scored]
            agg["flavors"] = detail
            if len(scored) > 1:
                agg["summary"] = "多口味按最低分「%s」计（%d 个口味分别评分）：%s" % (
                    worst_name or "未命名", len(scored), worst["summary"])
            else:
                agg["summary"] = "%s：%s" % (worst_name or "口味", worst["summary"])
            return agg

    if not nut and not (ing and str(ing).strip()):
        return None
    return score_one(nut, ing)


def apply_health(fields, hs):
    """把评分结果写回字段字典（供 INSERT / UPDATE 使用）。"""
    if not hs:
        return fields
    fields["health_score"] = hs["score"]
    fields["health_level"] = hs["level"]
    fields["health_reason"] = hs["summary"]
    return fields


def health_grade_sql(letter):
    """健康档次 → SQL 条件片段（公开广场按 A/B/C/D 筛选用）。

    A/B/C/D 走 health_score 区间（阈值来自 health_score.GRADE_BANDS，与前端一致）；
    `none` = 还没评分（没有营养与配料数据的非食品）。未知档位返回 None。
    """
    if not letter:
        return None
    if str(letter).strip().lower() == "none":
        return "shop_items.health_score IS NULL"
    band = health_score.band_of(letter)
    if not band:
        return None
    lo, hi, _name = band
    if hi is None:
        return f"shop_items.health_score >= {int(lo)}"
    return f"shop_items.health_score >= {int(lo)} AND shop_items.health_score < {int(hi)}"


def public_view(it):
    """把一条完整记录裁成「可公开」的字段。

    购买记录（价格 / 购买日期 / 渠道 / 地点 / 数量）一律不输出，
    只保留商品本身的属性、图片、成分与评价。将来给 items 加新字段时，
    默认不会泄露，除非显式加进 PUBLIC_FIELDS。
    """
    out = {k: it.get(k) for k in PUBLIC_FIELDS if k in it}
    out["owner_name"] = it.get("owner_name") or "匿名用户"
    return out


def _prepare_item(row):
    """把数据库行转成前端可用的 item dict：合并扩展字段 + 反序列化 JSON 字段。"""
    it = shop.merged_dict(row)
    for f in ("images", "nutrition", "flavors"):
        v = it.get(f)
        if v:
            try:
                it[f] = json.loads(v)
            except (json.JSONDecodeError, TypeError):
                it[f] = [] if f == "images" else None
        else:
            it[f] = [] if f == "images" else None
    tags = it.get("tags") or ""
    it["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    # 健康档次（A/B/C/D）由后端按 health_score 统一换算，前端只展示、不另算
    it["health_grade"] = health_score.grade_of(it.get("health_score"))[0]
    return it


def _abs_image(path):
    """把 items.images 里的相对路径（images/...）转成绝对路径；越界返回 None。

    只接受 images/ 前缀，并强制解析后仍位于 ROOT/images 下，防目录穿越。
    """
    p = (path or "").strip().lstrip("/")
    if not p.startswith("images/"):
        return None
    base = (ROOT / "images").resolve()
    target = (ROOT / p).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def delete_image_files(paths):
    """删除磁盘上的图片文件，返回成功删除数量。路径必须位于 images/ 下。"""
    n = 0
    for p in paths or []:
        t = _abs_image(p)
        if t and t.is_file():
            try:
                t.unlink()
                n += 1
            except OSError:
                pass
    return n


def images_to_json(v):
    """把请求体里的 images 规整成 JSON 字符串。

    接受三种形态：
      - None                       → None（不改动）
      - 已归档路径数组或 JSON 字符串 → 只保留 images/ 前缀的路径
      - 单个路径字符串             → 包成数组
    旧版 base64 直传走 /api/upload，不经过这里。
    """
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return json.dumps([], ensure_ascii=False)
        if s.startswith("["):
            try:
                v = json.loads(s)
            except json.JSONDecodeError:
                return None
        else:
            v = [s]
    if not isinstance(v, list):
        return None
    keep = [str(x).strip() for x in v
            if isinstance(x, str) and str(x).strip().startswith("images/")]
    return json.dumps(keep, ensure_ascii=False)


def _load_images(raw):
    try:
        v = json.loads(raw or "[]")
        return v if isinstance(v, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


# 临时图片文件的后缀：按真实字节给，Vision/sips 这类系统工具才不挑食
_FMT_TMP_EXT = {"jpeg": ".jpg", "png": ".png", "webp": ".webp", "gif": ".gif",
                "bmp": ".bmp", "tiff": ".tiff", "heic": ".heic", "avif": ".avif"}


def _tmp_image_path(raw_bytes, tag, idx):
    """把 base64 解出来的字节写成临时文件，后缀跟着真实格式走（认不出才用 .img）。"""
    from shop import sniff_image_format
    ext = _FMT_TMP_EXT.get(sniff_image_format(raw_bytes) or "", ".img")
    tmp = Path(tempfile.gettempdir()) / f"shoppinglog_{tag}_{secrets.token_hex(8)}_{idx}{ext}"
    tmp.write_bytes(raw_bytes)
    return tmp


def save_uploaded_images(imgs, purchase_date=None, name=None, report=None, filenames=None):
    """把 base64 图片解码、归档到 images/YYYY-MM/，返回相对路径列表。

    HEIC/HEIF 由 shop.store_images 按真实字节转成 JPEG 后落盘（扩展名 .jpg）；
    report 传入 list 时会带回每张图的处理说明，供接口向前端提示；
    filenames 是前端一并传来的原始文件名（与 imgs 同序，可缺省）。
    """
    import datetime as _dt
    pdate = purchase_date or _dt.date.today().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(pdate)):
        pdate = _dt.date.today().isoformat()
    tmp_paths, src_names = [], []
    try:
        for i, raw in enumerate(imgs):
            if not isinstance(raw, str):
                continue
            if "," in raw:
                raw = raw.split(",", 1)[1]
            try:
                img_bytes = base64.b64decode(raw)
            except Exception:
                continue
            if not img_bytes:
                continue
            tmp_paths.append(_tmp_image_path(img_bytes, "img", i))
            src_names.append(filenames[i] if isinstance(filenames, list)
                             and i < len(filenames) else "")
        if not tmp_paths:
            return []
        return shop.store_images([str(t) for t in tmp_paths], pdate,
                                 str(name or "未识别商品")[:200], report=report,
                                 src_names=src_names)
    finally:
        for t in tmp_paths:
            t.unlink(missing_ok=True)



# --------------------------------------------------------------------------
# HTTP 处理
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def _send(self, code, payload, extra_headers=None):
        # 序列化与响应头统一由 shared.http 负责（default=str 兜底 MySQL 的
        # DATETIME/DECIMAL，HEAD 请求自动只发头不发体）
        http_util.send_json(self, code, payload, extra_headers=extra_headers)

    def _send_redirect(self, location, extra_headers=None):
        # 302 必须显式 Content-Length: 0，否则 HTTP/1.1 长连接下客户端会一直等响应体
        http_util.send_redirect(self, location, extra_headers=extra_headers)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def log_message(self, *args):
        pass

    # ---------------- GET ----------------
    def _role_dispatch(self, method, path):
        """按进程角色分流。返回 True 表示已处理。"""
        authed = is_auth_path(path)
        # 探活与版本号不属于用户体系：各角色进程自报，不代理。
        if path in ("/api/health", "/api/version"):
            return False
        if ROLE == "all":
            return False              # 单进程：用户体系与业务都本地处理
        if ROLE == "auth":
            if authed:
                return False          # 本进程负责，走下面正常路由
            if path.startswith("/api/"):
                self._send(404, {"ok": False,
                                 "error": "当前进程只提供用户体系接口"})
                return True
            return False
        if authed:
            return self._proxy_auth(method, path)
        return False

    def _proxy_auth(self, method, path):
        """把用户体系端点反向代理给 auth 进程，前端路径与 Cookie 语义不变。"""
        try:
            _clen = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            _clen = 0
        body = self.rfile.read(_clen) if _clen > 0 else None
        qs = self.path.split("?", 1)
        url = AUTH_BASE + path + (("?" + qs[1]) if len(qs) > 1 else "")
        req = urllib.request.Request(url, data=body, method=method)
        for h in ("Cookie", "Authorization", "Content-Type", "Accept"):
            v = self.headers.get(h)
            if v:
                req.add_header(h, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, headers, payload = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            status, headers, payload = e.code, e.headers, e.read()
        except Exception as e:
            return self._send(502, {"ok": False,
                                    "error": f"认证服务不可用：{type(e).__name__}"})
        cookies = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else None
        if cookies is None:
            one = headers.get("Set-Cookie")
            cookies = [one] if one else []
        self.send_response(status)
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Type", headers.get("Content-Type") or "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if method != "HEAD":
            self.wfile.write(payload)
        return True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if self._role_dispatch("GET", path):
            return
        if path == "/api/health":
            self._send(200, {"ok": True, "service": SERVICE_NAME, "version": version_info.get_version()})
        elif path == "/api/version":
            # 免鉴权版本号（nginx 里单独放行）：网页右下角徽标用它判断线上跑到哪了
            self._send(200, {"ok": True, "service": SERVICE_NAME, "version": version_info.get_version()})
        elif path == "/api/auth-check":
            user = get_user(self)
            self._send(200, {"ok": True, "user": user["username"]}) if user else self._send(401, {"ok": False})
        elif path == "/api/me":
            self._handle_me()
        elif path == "/api/trips":
            self._handle_trips()
        elif path.startswith("/api/trips/"):
            self._handle_trip_detail(path[len("/api/trips/"):])
        elif path == "/api/items":
            self._handle_items()
        elif path == "/api/public":
            self._handle_public_items()
        elif path == "/api/public-image":
            self._handle_public_image()
        elif path == "/api/settings":
            self._handle_settings_get()
        elif path == "/api/apikeys":
            self._handle_apikeys_list()
        elif path == "/api/users":
            self._handle_users_list()
        elif path == "/api/auth/users":
            # 迁移脚本（utility/scripts/migrate_unified_users.py）按只读语义用 GET 取用户清单；
            # POST 分支保留兼容旧调用方。两条路径同一实现，都要过回环来源 + 共享密钥校验。
            self._handle_internal_list_users()
        else:
            self._send(404, {"ok": False, "error": "not found"})

    # ---------------- 方法级收口（0.8.2） ----------------
    # 此前只实现 GET/HEAD/POST，其余方法落到 BaseHTTPRequestHandler 默认实现
    # 直接回 501；CDN 预取与浏览器预连接会发 OPTIONS，用户侧表现为页面莫名 501。
    def do_OPTIONS(self):
        http_util.send_options(self)

    def do_PUT(self):
        http_util.send_method_not_allowed(self)

    def do_DELETE(self):
        http_util.send_method_not_allowed(self)

    def do_PATCH(self):
        http_util.send_method_not_allowed(self)

    def do_TRACE(self):
        http_util.send_method_not_allowed(self)

    def __getattr__(self, name):
        """任意未实现的方法（CONNECT / PROPFIND / 自定义）一律 405，绝不再回 501。

        ``BaseHTTPRequestHandler.handle_one_request`` 用 ``hasattr(self, 'do_XXX')``
        决定路由，缺失时直接 ``send_error(501)``。显式列出常见方法还不够——
        这里兜一层，让「501 Not Implemented」在本服务里结构上不可能出现。
        只拦 ``do_`` 前缀，其余属性访问照旧抛 AttributeError，不影响正常逻辑。
        """
        if name.startswith("do_"):
            return self._not_allowed
        raise AttributeError(name)

    def _not_allowed(self):
        http_util.send_method_not_allowed(self)

    # ---------------- HEAD ----------------
    def do_HEAD(self):
        """HEAD 与 GET 同一套路由，只是不写响应体（0.8.0 修：此前直接 501）。

        shared.http 的发送函数会读 ``_head_request`` 标记：头照常发（含
        Content-Length），body 不写。因此 nginx / 监控的探活请求不再报 501。
        """
        self._head_request = True
        try:
            self.do_GET()
        finally:
            self._head_request = False

    # ---------------- 旅游记录（0.8.38 整合 triplog） ----------------
    # 行程是个人数据：一律按当前登录用户过滤，不存在的 id 与别人的 id 同样返回 404，
    # 避免用「403 vs 404」的差异探测别人有哪些行程。
    def _handle_trips(self):
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        conn = connect()
        try:
            self._send(200, trip_mod.api_trips(conn, int(user["id"])))
        finally:
            conn.close()

    def _handle_trip_detail(self, raw):
        if not raw.isdigit():
            return self._send(400, {"ok": False, "error": "行程 id 必须是数字"})
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        conn = connect()
        try:
            data = trip_mod.api_trip_detail(conn, int(user["id"]), int(raw))
        finally:
            conn.close()
        if data is None:
            return self._send(404, {"ok": False, "error": f"行程不存在：{raw}"})
        self._send(200, data)

    def _handle_me(self):
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        self._send(200, {
            "ok": True,
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
            "is_admin": user["is_admin"],
            "is_active": user.get("is_active", 1) if user.get("is_active") is not None else 1,
            "token_masked": mask_key(user["token"]),
            "apikey_masked": mask_key(user.get("apikey") or ""),
            "created_at": user["created_at"],
        })

    def _handle_items(self):
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        conn = connect()
        try:
            joins, ext_cols = shop.ext_join_sql()
            rows = conn.execute(
                f"SELECT shop_items.*, {ext_cols} FROM shop_items {joins} WHERE shop_items.user_id=? "
                "ORDER BY purchase_date DESC, id DESC", (user["id"],)
            ).fetchall()
            items = [_prepare_item(r) for r in rows]
            purchase_summary(items, fetch_purchases(conn, [it.get("id") for it in items]))
        finally:
            conn.close()
        self._send(200, {"ok": True, "items": items})

    def _handle_settings_get(self):
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        conn = connect()
        try:
            sys_ = {
                "allow_register": get_setting(conn, "allow_register", "0"),
            }
        finally:
            conn.close()
        # 0.8.26：明文凭据只走各自的签发通道 —— 会话 token 由 /api/login 返回并
        # 直接落到 HttpOnly Cookie；长期 Key 由 /api/apikeys 列表（本人）与
        # /api/token 重置返回。设置接口一律只回脱敏值，避免任意一次 GET 就能把
        # 长期凭据抄走。
        self._send(200, {"ok": True, "system": sys_, "user": {
            "token_masked": mask_key(user["token"]),
            "apikey_masked": mask_key(user.get("apikey") or ""),
        }})

    # ---- 公开广场：跨用户的公开记录（按商品名分组 + 分页） ----
    def _handle_public_items(self):
        """公开广场：所有 visibility='public' 的记录，按商品名分组后分页返回。

        用途：同一件商品，不同用户可以有各自的记录与评价，互相可见。
        分页对象是**商品分组**而不是原始行 —— 否则同一商品会被切到两页里，
        分组展示就失去意义。
        输出经 public_view() 裁剪：只给商品属性与评价，**不给购买记录**
        （价格/购买日期/渠道/地点/数量/图片），也不给账号敏感信息。
        """
        qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

        def _int(name, default, lo, hi):
            try:
                v = int((qs.get(name, [default])[0]))
            except (TypeError, ValueError):
                v = default
            return max(lo, min(hi, v))

        page = _int("page", 1, 1, 100000)
        size = _int("size", 12, 1, 100)
        keyword = (qs.get("q", [""])[0] or "").strip()
        flat = (qs.get("flat", ["0"])[0] or "0") in ("1", "true", "yes")
        grade = (qs.get("grade", [""])[0] or "").strip()

        where = ["COALESCE(shop_items.visibility,'public')='public'",
                 "COALESCE(user_users.is_active,1)=1",
                 "user_users.deleted_at IS NULL"]
        args = []
        if keyword:
            where.append("LOWER(shop_items.name) LIKE ?")
            args.append(f"%{keyword.lower()}%")
        if grade:
            cond = health_grade_sql(grade)
            if not cond:
                return self._send(400, {"ok": False, "error": "grade 只支持 A/B/C/D/none"})
            where.append(cond)
        where_sql = " AND ".join(where)

        conn = connect()
        try:
            joins, ext_cols = shop.ext_join_sql()
            if flat:
                total = conn.execute(
                    f"SELECT COUNT(*) FROM shop_items {joins} LEFT JOIN user_users ON user_users.id=shop_items.user_id "
                    f"WHERE {where_sql}", args).fetchone()[0]
                rows = conn.execute(
                    f"SELECT shop_items.*, {ext_cols}, user_users.display_name AS owner_name "
                    f"FROM shop_items {joins} LEFT JOIN user_users ON user_users.id=shop_items.user_id "
                    f"WHERE {where_sql} ORDER BY shop_items.purchase_date DESC, shop_items.id DESC "
                    f"LIMIT ? OFFSET ?", [*args, size, (page - 1) * size]).fetchall()
                items = [public_view(_prepare_item(r)) for r in rows]
                pages = (total + size - 1) // size
                return self._send(200, {
                    "ok": True, "flat": True, "items": items, "groups": [],
                    "total": total, "page": page, "size": size, "pages": pages,
                    "has_prev": page > 1, "has_next": page < pages,
                    "grade": grade or "",
                })

            # 1) 分组统计（分组键 = 小写去空格后的商品名）
            total = conn.execute(
                f"SELECT COUNT(DISTINCT LOWER(TRIM(shop_items.name))) FROM shop_items {joins} "
                f"LEFT JOIN user_users ON user_users.id=shop_items.user_id WHERE {where_sql}",
                args).fetchone()[0]
            groups = conn.execute(
                f"SELECT MIN(TRIM(shop_items.name)) AS gname, COUNT(*) AS cnt, "
                f"COUNT(DISTINCT shop_items.user_id) AS owners, "
                f"MAX(shop_items.purchase_date) AS last_date, MIN(shop_items.id) AS first_id "
                f"FROM shop_items {joins} LEFT JOIN user_users ON user_users.id=shop_items.user_id "
                f"WHERE {where_sql} GROUP BY LOWER(TRIM(shop_items.name)) "
                f"ORDER BY last_date DESC, first_id DESC LIMIT ? OFFSET ?",
                [*args, size, (page - 1) * size]).fetchall()
            pages = (total + size - 1) // size
            if not groups:
                return self._send(200, {
                    "ok": True, "flat": False, "items": [], "groups": [],
                    "total": 0, "page": page, "size": size, "pages": 0,
                    "has_prev": False, "has_next": False,
                    "grade": grade or "",
                })

            # 2) 取本页各分组的全部记录（不跨页切分同一商品）
            names = [g["gname"] for g in groups]
            keys = [n.strip().lower() for n in names]
            ph = ",".join("?" * len(keys))
            rows = conn.execute(
                f"SELECT shop_items.*, {ext_cols}, user_users.display_name AS owner_name "
                f"FROM shop_items {joins} LEFT JOIN user_users ON user_users.id=shop_items.user_id "
                f"WHERE {where_sql} AND LOWER(TRIM(shop_items.name)) IN ({ph}) "
                f"ORDER BY shop_items.purchase_date DESC, shop_items.id DESC",
                [*args, *keys]).fetchall()
        finally:
            conn.close()

        bucket: dict[str, list] = {}
        for r in rows:
            it = public_view(_prepare_item(r))
            bucket.setdefault(str(it.get("name") or "").strip().lower(), []).append(it)
        out = []
        for g, key in zip(groups, keys):
            # 注意：分组里不带 last_date —— 「最近一次购买时间」也是购买记录
            out.append({
                "name": g["gname"],
                "count": g["cnt"],
                "owner_count": g["owners"],
                "items": bucket.get(key, []),
            })
        self._send(200, {
            "ok": True, "flat": False, "groups": out,
            "items": [x for grp in out for x in grp["items"]],
            "total": total, "page": page, "size": size, "pages": pages,
            "has_prev": page > 1, "has_next": page < pages,
            "grade": grade or "",
        })

    # ---- 公开广场图片：匿名可访问，但只流出「挂在公开记录上」的图片 ----
    def _handle_public_image(self):
        """GET /api/public-image?p=images/2026-10/xxx.jpg

        为什么需要单独的接口：nginx 对 /images/* 做了登录鉴权（图片属于隐私数据），
        而公开广场是免登录页面，直接 <img src="/images/..."> 会被 302 到登录页，
        图片全裂。这里逐个校验：该图必须出现在某条 visibility='public'、且作者账号
        未被停用/删除的记录里，才把文件流出去；否则 403/404。
        图片数据仍然不出运行目录（_abs_image 已做目录穿越防护）。
        """
        qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        rel = (qs.get("p", [""])[0] or "").strip().lstrip("/")
        target = _abs_image(rel)
        if not target or not target.is_file():
            return self._send(404, {"ok": False, "error": "图片不存在"})

        conn = connect()
        try:
            rows = conn.execute(
                "SELECT shop_items.images AS images FROM shop_items "
                "LEFT JOIN user_users ON user_users.id=shop_items.user_id "
                "WHERE shop_items.images LIKE ? AND COALESCE(shop_items.visibility,'public')='public' "
                "AND COALESCE(user_users.is_active,1)=1 AND user_users.deleted_at IS NULL",
                (f"%{rel}%",)).fetchall()
        finally:
            conn.close()

        allowed = False
        for r in rows:
            raw = shop.row_to_dict(r).get("images") or ""
            try:
                imgs = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                imgs = []
            if isinstance(imgs, list) and rel in [str(x).strip().lstrip("/") for x in imgs]:
                allowed = True
                break
        if not allowed:
            return self._send(403, {"ok": False, "error": "该图片未公开"})

        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        try:
            data = target.read_bytes()
        except OSError:
            return self._send(404, {"ok": False, "error": "图片读取失败"})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    # ---- 管理员：用户列表 ----
    @require_user
    @require_admin
    def _handle_users_list(self, user):
        """默认返回正常用户（不含回收站）；?bin=1 只返回回收站内的用户。"""
        qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
        only_bin = (qs.get("bin", ["0"])[0] or "0") in ("1", "true", "yes")
        conn = connect()
        try:
            cond = "deleted_at IS NOT NULL" if only_bin else "deleted_at IS NULL"
            rows = conn.execute(
                "SELECT id, username, display_name, is_admin, is_active, deleted_at, "
                f"created_at, token, apikey FROM user_users WHERE {cond} ORDER BY id").fetchall()
            n_items = {r[0]: r[1] for r in conn.execute(
                "SELECT user_id, COUNT(*) FROM shop_items GROUP BY user_id").fetchall()}
        finally:
            conn.close()
        users = []
        for r in rows:
            d = dict(r)
            d.pop("token", None)
            d["token_masked"] = mask_key(r["token"])
            d.pop("apikey", None)
            d["apikey_masked"] = mask_key(r["apikey"] or "")
            d["is_active"] = d.get("is_active") if d.get("is_active") is not None else 1
            d["item_count"] = n_items.get(d["id"], 0)
            users.append(d)
        self._send(200, {"ok": True, "users": users, "bin": only_bin})

    # ---------------- POST ----------------
    # 请求体上限（0.6.38）：/api/images 走 base64，手机 HEIC 原图 3~8MB，base64 后膨胀约 1.33 倍。
    # nginx 侧也配了 client_max_body_size，这里再兜底一道，避免超大 body 直接撑爆内存。
    MAX_BODY_BYTES = 64 * 1024 * 1024

    def do_POST(self):
        try:
            _clen = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            _clen = 0
        if _clen > self.MAX_BODY_BYTES:
            self._send(413, {"ok": False, "error":
                             "图片太大（%.1fMB），请压缩后再上传" % (_clen / 1048576.0)})
            return
        path = self.path.split("?", 1)[0]
        if self._role_dispatch("POST", path):
            return
        if path == "/api/register":
            self._handle_register()
        elif path == "/api/login":
            self._handle_login()
        elif path == "/api/logout":
            self._handle_logout()
        elif path == "/api/auth/verify-password":
            self._handle_internal_verify_password()
        elif path == "/api/auth/change-password":
            self._handle_internal_change_password()
        elif path == "/api/auth/users":
            self._handle_internal_list_users()
        elif path == "/api/auth/verify-apikey":
            # 0.7.1：水电费后端的 Bearer 通道把长期 Key 交到这里校验（只校验不签发）
            self._handle_internal_verify_apikey()
        elif path == "/api/auth/import-apikey":
            # 0.7.1：历史 Key 收编（迁移脚本用；幂等，key 已存在则不动）
            self._handle_internal_import_apikey()
        elif path == "/api/mcp":
            self._handle_mcp()
        elif path == "/api/add":
            self._handle_add()
        elif path == "/api/update":
            self._handle_update()
        elif path == "/api/consume":
            self._handle_consume()
        elif path == "/api/delete":
            self._handle_delete()
        elif path == "/api/sync-site":
            self._handle_sync_site()
        elif path == "/api/purchase/delete":
            self._handle_purchase_delete()
        elif path == "/api/upload":
            self._handle_upload()
        elif path == "/api/ocr":
            self._handle_ocr()
        elif path == "/api/images":
            self._handle_images_upload()
        elif path == "/api/images/delete":
            self._handle_image_delete()
        elif path == "/api/images/rotate":
            self._handle_image_rotate()
        elif path == "/api/settings":
            self._handle_settings_post()
        elif path == "/api/password":
            self._handle_change_password()
        elif path == "/api/token":
            self._handle_reset_token()
        elif path == "/api/apikeys":
            self._handle_apikeys_create()
        elif path == "/api/apikeys/delete":
            self._handle_apikeys_delete()
        elif path in ("/api/users/active", "/api/users/admin", "/api/users/password",
                      "/api/users/delete", "/api/users/restore", "/api/users/purge"):
            self._handle_user_admin(path.rsplit("/", 1)[-1])
        else:
            self._send(404, {"ok": False, "error": "not found"})

    # ---- 注册 ----
    def _handle_register(self):
        body = self._read_json()
        if not body or not body.get("username") or not body.get("password"):
            return self._send(400, {"ok": False, "error": "缺少 username/password"})
        username = str(body["username"]).strip()
        password = str(body["password"])
        if len(username) < 2 or len(username) > 32:
            return self._send(400, {"ok": False, "error": "用户名长度需 2-32"})
        if not re.match(r"^[A-Za-z0-9_\u4e00-\u9fa5.-]+$", username):
            return self._send(400, {"ok": False, "error": "用户名只能含字母、数字、下划线、中文、点、连字符"})
        err = check_password_strength(password)
        if err:
            return self._send(400, {"ok": False, "error": err})
        if password.lower() == username.lower():
            return self._send(400, {"ok": False, "error": "密码不能与用户名相同"})
        conn = connect()
        try:
            if get_setting(conn, "allow_register", "0") != "1":
                return self._send(403, {"ok": False, "error": "注册未开放，请联系管理员"})
            if conn.execute("SELECT 1 FROM user_users WHERE username=?", (username,)).fetchone():
                return self._send(409, {"ok": False, "error": "用户名已存在"})
            token = secrets.token_hex(TOKEN_BYTES)
            apikey = secrets.token_hex(TOKEN_BYTES)
            conn.execute(
                "INSERT INTO user_users (username, password_hash, display_name, token, apikey, is_admin, created_at) "
                "VALUES (?,?,?,?,?,0,?)",
                (username, hash_password(password), username, token, apikey, now_str()),
            )
            conn.commit()
        finally:
            conn.close()
        # 0.8.26：注册只建账号，不再回明文 token / apikey —— 前端注册完统一跳
        # 登录页，会话 token 由 /api/login 签发，长期 Key 在 /api/apikeys 里取。
        self._send(200, {"ok": True, "username": username})

    # ---- 登录 ----
    def _handle_login(self):
        body = self._read_json()
        if not body or not body.get("username") or not body.get("password"):
            return self._send(400, {"ok": False, "error": "缺少 username/password"})
        conn = connect()
        try:
            u = conn.execute("SELECT * FROM user_users WHERE username=?", (str(body["username"]).strip(),)).fetchone()
        finally:
            conn.close()
        if not u or not verify_password(u["password_hash"], str(body["password"])):
            return self._send(401, {"ok": False, "error": "用户名或密码错误"})
        if u.get("deleted_at"):
            # 回收站账号按"不存在"处理，不泄露它曾经存在
            return self._send(401, {"ok": False, "error": "用户名或密码错误"})
        if not u.get("is_active", 1):
            return self._send(403, {"ok": False, "error": "账号已被停用，请联系管理员"})
        # 0.1: 登录即轮换会话 token（旧会话失效）；apikey 不参与，长期不动
        new_token = secrets.token_hex(TOKEN_BYTES)
        conn = connect()
        try:
            conn.execute("UPDATE user_users SET token=? WHERE id=?", (new_token, u["id"]))
            conn.commit()
        finally:
            conn.close()
        # 0.8.26：登录只回会话 token（并已写进 HttpOnly Cookie）；长期 apikey
        # 不在这里暴露，改由 /api/apikeys 列表交付。
        self._send(200, {"ok": True, "username": u["username"], "token": new_token}, extra_headers={
            "Set-Cookie": auth.session_cookie(new_token),
        })

    # ---- 内部：用户名密码校验（水电费子系统 Basic 兼容通道） ----
    def _internal_guard(self):
        """内部通道三重防线：回环来源 + 共享密钥 + 通道已配置（判定逻辑见 shared.auth）。

        返回 True 表示放行；否则已经把 403 写回去了。
        """
        reason = auth.internal_guard(self, internal_auth_token())
        if reason is None:
            return True
        if reason == "disabled":
            self._send(403, {"ok": False, "error": "internal channel disabled"})
        else:
            self._send(403, {"ok": False, "error": "forbidden"})
        return False

    def _handle_internal_verify_password(self):
        """给同机水电费子系统用的**只校验、不签发**接口。

        为什么需要它：统一用户体系后 Basic 认证必须校验 dailylog.user_users，
        而水电费子系统的库账号读不到这个库（也不该为了认证去开跨库权限）。
        三条防线，缺一不可：

        1. 只接受回环地址（nginx 反代进来的请求来源不是 127.0.0.1 的，直接拒）
        2. 必须带 ``X-Internal-Token``，且与配置里的共享密钥恒等比较
        3. **不签发也不轮换 token**，只回用户身份，避免把登录副作用暴露成接口
        """
        if not self._internal_guard():
            return
        body = self._read_json()
        if not body or not body.get("username") or body.get("password") is None:
            return self._send(400, {"ok": False, "error": "缺少 username/password"})
        username = str(body["username"]).strip()
        conn = connect()
        try:
            u = conn.execute("SELECT * FROM user_users WHERE username=?", (username,)).fetchone()
        finally:
            conn.close()
        if not u or not verify_password(u["password_hash"], str(body["password"])):
            return self._send(401, {"ok": False, "error": "用户名或密码错误"})
        if u.get("deleted_at"):
            return self._send(401, {"ok": False, "error": "用户名或密码错误"})
        if not u.get("is_active", 1):
            return self._send(403, {"ok": False, "error": "账号已被停用，请联系管理员"})
        self._send(200, {"ok": True, "user": {
            "id": u["id"],
            "username": u["username"],
            "display_name": u.get("display_name") or u["username"],
            "is_active": int(u.get("is_active", 1) or 0) or 1,
        }})

    # ---- 内部：修改密码（统一用户体系下唯一写入口） ----
    def _handle_internal_change_password(self):
        """水电费子系统「设置 → 修改密码」的落点。

        主站 user_users 表是唯一认证源，水电费子系统不能自己改 —— 委托到这里。
        改密后按主站策略轮换会话 token，并把新 token 返回给调用方，
        由调用方用同一个 Cookie 名重新种下，避免用户改完密码两个 Tab 一起掉线。
        """
        if not self._internal_guard():
            return
        body = self._read_json() or {}
        username = str(body.get("username") or "").strip()
        old_pw = str(body.get("old_password") or "")
        new_pw = str(body.get("new_password") or "")
        if not username or not old_pw or not new_pw:
            return self._send(400, {"ok": False, "error": "缺少 username/old_password/new_password"})
        conn = connect()
        try:
            u = conn.execute("SELECT * FROM user_users WHERE username=?", (username,)).fetchone()
        finally:
            conn.close()
        if not u or not verify_password(u["password_hash"], old_pw):
            return self._send(403, {"ok": False, "error": "原密码不正确"})
        if u.get("deleted_at") or not u.get("is_active", 1):
            return self._send(403, {"ok": False, "error": "账号不可用"})
        err = check_password_strength(new_pw)
        if err:
            return self._send(400, {"ok": False, "error": err})
        if new_pw.lower() == u["username"].lower():
            return self._send(400, {"ok": False, "error": "密码不能与用户名相同"})
        if old_pw == new_pw:
            return self._send(400, {"ok": False, "error": "新密码不能与原密码相同"})
        new_token = secrets.token_hex(TOKEN_BYTES)
        conn = connect()
        try:
            conn.execute("UPDATE user_users SET password_hash=?, token=? WHERE id=?",
                         (hash_password(new_pw), new_token, u["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True, "token": new_token})

    def _handle_internal_verify_apikey(self):
        """给同机水电费子系统用的**只校验、不签发**长期 API Key 接口。

        0.7.1 起全站只有一套 MCP / CLI 长期凭据：主站 ``mcp_apikeys`` 是唯一真相，
        水电费后端不再读本地 ``mcp_apikeys`` / ``api_tokens`` 判身份，而是把 Bearer
        交给这里校验。与 ``_handle_internal_verify_password`` 同一套三条防线
        （回环来源 + 共享密钥 + 只校验不签发）。

        入参用 body 而不是 query string：key 出现在 URL 里会被访问日志与
        Referer 带走，body 至少不进日志。

        未命中一律返回同一句 401，不区分「key 不存在 / 已停用 / 用户被停用」，
        避免把内部通道变成 key 存在性的探测口。
        """
        if not self._internal_guard():
            return
        body = self._read_json() or {}
        key = str(body.get("api_key") or "").strip()
        if not key:
            return self._send(400, {"ok": False, "error": "缺少 api_key"})
        conn = connect()
        try:
            u = None
            try:
                ak = conn.execute(
                    "SELECT user_id FROM user_mcp_apikeys WHERE api_key=? AND is_active=1",
                    (key,)).fetchone()
            except Exception:
                ak = None   # 老库还没建 mcp_apikeys，退回 user_users.apikey
            if ak is not None:
                u = conn.execute("SELECT * FROM user_users WHERE id=?",
                                 (ak["user_id"],)).fetchone()
                if u is not None:
                    try:
                        conn.execute("UPDATE user_mcp_apikeys SET last_used=? WHERE api_key=?",
                                     (now_str(), key))
                        conn.commit()
                    except Exception:
                        pass
            if u is None:
                # 兼容尚未迁移的旧值 user_users.apikey（自助重置接口仍会轮换它）
                u = conn.execute(
                    "SELECT * FROM user_users WHERE apikey=? AND apikey IS NOT NULL AND apikey<>''",
                    (key,)).fetchone()
        finally:
            conn.close()
        if not u:
            return self._send(401, {"ok": False, "error": "invalid api key"})
        d = dict(u)
        if not d.get("is_active", 1) or d.get("deleted_at"):
            # 账号停用 / 进回收站：已签发的 Key 立即失效
            return self._send(401, {"ok": False, "error": "invalid api key"})
        self._send(200, {"ok": True, "user": {
            "id": d.get("id"),
            "username": d.get("username"),
            "display_name": d.get("display_name") or d.get("username") or "",
            "is_active": 1,
        }})

    def _handle_internal_import_apikey(self):
        """把水电费库里的历史 Key 收编进主站（0.7.1 迁移专用，回环 + 共享密钥）。

        为什么要这个接口：水电费的库账号 ``dailylog_util`` 没有 ``user_*`` 表权限，
        导入脚本读不到也写不了 ``dailylog.user_mcp_apikeys``，只能由主站代写。

        幂等：``api_key`` 已存在直接返回 ``existed``，不重复插入、不改动原记录
        （重复执行导入脚本应当是空操作）。返回 ``id`` 便于脚本记录回滚点。
        """
        if not self._internal_guard():
            return
        body = self._read_json() or {}
        username = str(body.get("username") or "").strip()
        key = str(body.get("api_key") or "").strip()
        if not username or not key:
            return self._send(400, {"ok": False, "error": "缺少 username / api_key"})
        name = str(body.get("name") or "").strip()[:64] or ("imported-" + key[:8])
        conn = connect()
        try:
            u = conn.execute("SELECT id, username FROM user_users WHERE username=?",
                             (username,)).fetchone()
            if u is None:
                return self._send(404, {"ok": False,
                                        "error": f"主站无此用户：{username}"})
            uid = u["id"]
            try:
                row = conn.execute("SELECT id, user_id FROM user_mcp_apikeys WHERE api_key=?",
                                   (key,)).fetchone()
            except Exception:
                return self._send(500, {"ok": False, "error": "mcp_apikeys 表不存在"})
            if row is not None:
                same = int(row["user_id"]) == int(uid)
                return self._send(200, {"ok": True, "id": row["id"], "existed": True,
                                        "user_id": row["user_id"], "same_user": same})
            conn.execute(
                "INSERT INTO user_mcp_apikeys(user_id, name, api_key, is_active, created_at) "
                "VALUES (?,?,?,1,?)", (uid, name, key, now_str()))
            conn.commit()
            new_id = None
            try:
                got = conn.execute("SELECT id FROM user_mcp_apikeys WHERE api_key=?",
                                   (key,)).fetchone()
                new_id = got["id"] if got is not None else None
            except Exception:
                pass
            self._send(200, {"ok": True, "id": new_id, "existed": False, "user_id": uid})
        finally:
            conn.close()

    def _handle_internal_list_users(self):
        """给迁移脚本用的**只读**用户清单（回环 + 共享密钥）。

        用途：UtilityLog 的历史数据里 ``user_id`` 指向旧库 user_users.id，
        迁移时要按 username 对齐到本库 user_users.id。运行账号 ul_app 没有
        ``user_*`` 表权限，所以由本进程代读，脚本拿结果做重映射。

        只返回 id / username / display_name / is_active，绝不返回
        password_hash 或 token —— 即使内部通道被滥用也拿不到凭据。
        """
        if not self._internal_guard():
            return
        conn = connect()
        try:
            rows = conn.execute(
                "SELECT id, username, display_name, is_active FROM user_users "
                "ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        users = [{
            "id": r["id"],
            "username": r["username"],
            "display_name": r.get("display_name") or "",
            "is_active": int(r.get("is_active", 1) or 0),
            "deleted": bool(r.get("deleted_at")) if "deleted_at" in r.keys() else False,
        } for r in rows]
        self._send(200, {"ok": True, "users": users, "count": len(users)})

    # ---- 记录增删改 ----
    @require_user
    def _handle_add(self, user):
        """新增。两种模式：

        1) 带 `item_id`：**复购已有商品** —— 只新增一条 purchases，商品档案不动
           （可选同时更新评分/评价/图片等商品字段）。
        2) 不带 `item_id`：新建商品档案 + 首条购买记录。
        """
        body = self._read_json()
        if not body:
            return self._send(400, {"ok": False, "error": "请求体为空"})
        try:
            jsonify_fields(body)
        except ValueError as e:
            return self._send(400, {"ok": False, "error": str(e)})
        force_health = strip_health_override(body, user)
        conn = connect()
        try:
            reuse_id = body.get("item_id")
            if reuse_id:
                try:
                    reuse_id = int(reuse_id)
                except (TypeError, ValueError):
                    return self._send(400, {"ok": False, "error": "item_id 无效"})
                row = conn.execute("SELECT * FROM shop_items WHERE id=? AND user_id=?",
                                   (reuse_id, user["id"])).fetchone()
                if not row:
                    return self._send(403, {"ok": False, "error": "商品不存在或无权限"})
                # 只在显式提交时更新商品字段（评分/评价/图片等），未提交的原样保留
                upd, vals = [], []
                for f in ("rating", "review", "repurchase", "tags", "visibility", "share_note"):
                    if f in body and body[f] is not None:
                        v = body[f]
                        if f == "visibility":
                            v = "private" if str(v).lower() == "private" else "public"
                        upd.append(f"{f} = ?")
                        vals.append(v)
                if body.get("images") is not None:
                    img_json = images_to_json(body.get("images"))
                    if img_json is not None:
                        upd.append("images = ?")
                        vals.append(img_json)
                if upd:
                    conn.execute(f"UPDATE shop_items SET {', '.join(upd)} WHERE id=? AND user_id=?",
                                 [*vals, reuse_id, user["id"]])
                # 购买字段缺省沿用上一次购买（复购时价格/渠道通常不变，省得重复填）
                last = conn.execute(
                    "SELECT * FROM shop_purchases WHERE item_id=? ORDER BY purchase_date DESC, id DESC LIMIT 1",
                    (reuse_id,)).fetchone()
                pf = {}
                if last:
                    for c in PURCHASE_COLS:
                        pf[c] = last[c]
                for k in PURCHASE_COLS:
                    v = body.get(k)
                    if v is not None and v != "":
                        pf[k] = v
                pf["purchase_date"] = (body.get("purchase_date")
                                       or (last["purchase_date"] if last else None)
                                       or __import__("datetime").date.today().isoformat())
                sql, pvals = build_purchase_sql(user["id"], reuse_id, pf)
                cur = conn.execute(sql, pvals)
                conn.commit()
                return self._send(200, {"ok": True, "id": reuse_id,
                                        "purchase_id": cur.lastrowid, "reused": True})

            if not body.get("name"):
                return self._send(400, {"ok": False, "error": "缺少 name"})
            img_json = images_to_json(body.get("images"))
            if img_json is not None:
                body["images"] = img_json
            # 健康评分：服务端统一算，前端/MCP 不用自己算。
            # 调用方传入的 health_* 已在 strip_health_override 里丢弃，此处必定重算。
            if not force_health:
                apply_health(body, compute_health(body))
            sql, vals = build_add_sql(user["id"], body)
            cur = conn.execute(sql, vals)
            item_id = cur.lastrowid
            ext_insert(conn, item_id, body.get("category"), body)
            psql, pvals = build_purchase_sql(user["id"], item_id, body)
            conn.execute(psql, pvals)
            conn.commit()
            # 同款多口味：新记录若属某分组，按组内完整资料口径对齐（缺表成员继承代表分）
            health_group.align_one(conn, item_id)
            hs_row = conn.execute(
                "SELECT health_score, health_level FROM shop_items WHERE id=?",
                (item_id,)).fetchone()
        finally:
            conn.close()
        self._send(200, {"ok": True, "id": item_id,
                         "health_score": hs_row["health_score"] if hs_row else None,
                         "health_level": hs_row["health_level"] if hs_row else None,
                         "site": refresh_site()})

    # ---- 保质期提醒：勾选「吃完了/用完了」（后端持久化，多端一致） ----
    @require_user
    def _handle_consume(self, user):
        """标记 / 取消标记某条记录「已用完」。

        语义：items 一行 = 一个购买批次（现有录入方式就是一次购买一条记录，各自带自己的
        保质期与到期日），所以「用完」状态也落在这一行上——提醒页按批次展示、按批次勾选。
        consumed_at 为 NULL 表示还没用完，非 NULL 是标记时间（ISO 秒级）。
        该状态属于服务端数据，同一账号在任何设备/浏览器上看到的提醒列表一致，
        取代 0.6.28 只记在本机 localStorage 的做法。
        """
        body = self._read_json() or {}
        try:
            item_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            item_id = 0
        if item_id <= 0:
            return self._send(400, {"ok": False, "error": "缺少 id"})
        consumed = body.get("consumed")
        consumed = True if consumed is None else bool(consumed)
        conn = connect()
        try:
            row = conn.execute("SELECT id FROM shop_items WHERE id=? AND user_id=?",
                               (item_id, user["id"])).fetchone()
            if not row:
                return self._send(403, {"ok": False, "error": "记录不存在或无权限"})
            ts = None
            if consumed:
                ts = __import__("datetime").datetime.now().isoformat(timespec="seconds")
            conn.execute("UPDATE shop_items SET consumed_at=? WHERE id=? AND user_id=?",
                         (ts, item_id, user["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True, "id": item_id, "consumed": consumed, "consumed_at": ts})

    @require_user
    def _handle_update(self, user):
        body = self._read_json()
        if not body or not body.get("id"):
            return self._send(400, {"ok": False, "error": "缺少 id"})
        try:
            jsonify_fields(body)
        except ValueError as e:
            return self._send(400, {"ok": False, "error": str(e)})
        force_health = strip_health_override(body, user)
        recalc = bool(body.pop("recalc", False))
        item_id = int(body["id"])
        conn = connect()
        try:
            row = conn.execute("SELECT * FROM shop_items WHERE id=? AND user_id=?", (item_id, user["id"])).fetchone()
            if not row:
                return self._send(403, {"ok": False, "error": "记录不存在或无权限"})
            # 改了营养或配料 → 服务端重算健康评分，保持「后端唯一权威」。
            # 没填的那一项取库里的旧值，避免只改配料时把营养判空。
            # recalc=true 可在数据不变时强制重算；调用方传入的 health_* 已被
            # strip_health_override 丢弃，非 force_health 场景无法手填评分。
            if not force_health and (recalc or "nutrition" in body or "ingredients" in body):
                merged = {k: row[k] for k in row.keys()}
                ext = shop.CAT_TO_EXT.get(body.get("category") or row.get("category") or "其他")
                if ext:
                    ex = conn.execute(f"SELECT * FROM {shop.ext_table(ext)} WHERE item_id=?",
                                  (item_id,)).fetchone()
                    if ex:
                        merged.update({k: ex[k] for k in ex.keys()})
                merged.update({k: v for k, v in body.items() if v is not None})
                apply_health(body, compute_health(merged))
            upd, vals = [], []
            allowed = ["purchase_date", "category", "subcategory", "name", "brand", "price",
                       "currency", "quantity", "channel", "place", "rating", "original_price",
                       "paid_price", "gift_card_value", "jd_bean_value", "unit_price",
                       "review", "tags", "repurchase", "source", "purchase_history",
                       "product_group", "flavor_name", "expiry_date", "shelf_life",
                       "ingredients", "nutrition", "health_score", "health_level", "health_reason",
                       "visibility", "share_note"]
            for f in allowed:
                if f in body and body[f] is not None:
                    v = body[f]
                    if f == "visibility":
                        v = "private" if str(v).lower() == "private" else "public"
                    upd.append(f"{f} = ?")
                    vals.append(v)
            if upd:
                conn.execute(f"UPDATE shop_items SET {', '.join(upd)} WHERE id=? AND user_id=?",
                             [*vals, item_id, user["id"]])
            # 图片：body 传的是**最终保留的路径数组**，被移除的磁盘文件同步清理
            removed_files = []
            if body.get("images") is not None:
                new_json = images_to_json(body.get("images"))
                if new_json is not None:
                    old_list = _load_images(row["images"])
                    new_list = _load_images(new_json)
                    removed_files = [p for p in old_list if p not in new_list]
                    conn.execute("UPDATE shop_items SET images=? WHERE id=? AND user_id=?",
                                 (new_json, item_id, user["id"]))
            # 购买记录：编辑时同步「最近一次购买」（或 body.purchase_id 指定的那次）。
            # 商品档案（名称/品牌/成分/评价）改的是 items，购买事实改的是 purchases。
            p_fields = {k: body[k] for k in PURCHASE_COLS
                        if k in body and body[k] is not None and body[k] != ""}
            if p_fields:
                pid = body.get("purchase_id")
                prow = None
                if pid:
                    prow = conn.execute(
                        "SELECT id FROM shop_purchases WHERE id=? AND item_id=? AND user_id=?",
                        (int(pid), item_id, user["id"])).fetchone()
                if prow is None:
                    prow = conn.execute(
                        "SELECT id FROM shop_purchases WHERE item_id=? AND user_id=? "
                        "ORDER BY purchase_date DESC, id DESC LIMIT 1",
                        (item_id, user["id"])).fetchone()
                if "purchase_date" in p_fields:
                    p_fields["purchase_date"] = _norm_date(p_fields["purchase_date"])
                if prow:
                    sets = ", ".join(f"{c} = ?" for c in p_fields)
                    conn.execute(f"UPDATE shop_purchases SET {sets} WHERE id=?",
                                 [*p_fields.values(), prow["id"]])
                else:
                    psql, pvals = build_purchase_sql(user["id"], item_id, p_fields)
                    conn.execute(psql, pvals)
            # 扩展表：
            # - 品类未变 → 增量更新，请求体未提交的字段保留原值
            # - 品类变了 → 迁移：删旧扩展行，在新扩展表按提交字段建行
            # 扩展表更新不再依赖「是否传了 category」：
            # 旧实现在只改 nutrition_analysis / eating_method 等扩展字段时
            # 整段被跳过，表现为「update 返回 ok 但页面/接口仍是旧值」。
            new_cat = body.get("category")
            eff_cat = new_cat or row["category"] or "其他"
            old_ext = shop.CAT_TO_EXT.get(row["category"] or "其他")
            target_ext = shop.CAT_TO_EXT.get(eff_cat)
            if new_cat is not None and old_ext and target_ext and old_ext != target_ext:
                # 品类迁移：旧扩展行整体丢弃，按新品类重建
                conn.execute(f"DELETE FROM {old_ext} WHERE item_id=?", (item_id,))
                ext_insert(conn, item_id, eff_cat, body)
            else:
                ext_update(conn, item_id, eff_cat, body)
            conn.commit()
            # 改了某个口味的营养/配料后，同组其它缺表成员的继承分要跟着变
            health_group.align_one(conn, item_id)
        finally:
            conn.close()
        if removed_files:
            delete_image_files(removed_files)
        hs_row = None
        try:
            _c = connect()
            hs_row = _c.execute(
                "SELECT health_score, health_level FROM shop_items WHERE id=?",
                (item_id,)).fetchone()
            _c.close()
        except Exception:
            pass
        self._send(200, {"ok": True, "updated": item_id,
                         "health_score": hs_row["health_score"] if hs_row else None,
                         "health_level": hs_row["health_level"] if hs_row else None,
                         "images_removed": len(removed_files),
                         "site": refresh_site()})

    @require_user
    def _handle_sync_site(self, _user):
        """手动触发 site/data.js 重建（MCP 的 sync_site 工具走这里）。"""
        self._send(200, refresh_site())

    @require_user
    def _handle_delete(self, user):
        body = self._read_json()
        if not body or not body.get("id"):
            return self._send(400, {"ok": False, "error": "缺少 id"})
        item_id = int(body["id"])
        conn = connect()
        try:
            row = conn.execute("SELECT id, images FROM shop_items WHERE id=? AND user_id=?",
                               (item_id, user["id"])).fetchone()
            if not row:
                return self._send(403, {"ok": False, "error": "记录不存在或无权限"})
            doomed = _load_images(row["images"])
            conn.execute("DELETE FROM shop_purchases WHERE item_id=? AND user_id=?", (item_id, user["id"]))
            for t in shop.EXT_SCHEMAS:
                conn.execute(f"DELETE FROM {shop.ext_table(t)} WHERE item_id=?", (item_id,))
            conn.execute("DELETE FROM shop_items WHERE id=?", (item_id,))
            conn.commit()
        finally:
            conn.close()
        delete_image_files(doomed)
        self._send(200, {"ok": True, "deleted": item_id, "site": refresh_site()})

    # ---- 删除单条购买记录（误记的这一次） ----
    @require_user
    def _handle_purchase_delete(self, user):
        """删掉某一次的购买记录，商品档案保留。

        删完后若还有剩余购买，items 上的「最近一次购买」缓存同步刷新为最新那条；
        若一条不剩，则把缓存留在原样（商品本身仍存在，只是暂时没有购买记录）。
        """
        body = self._read_json() or {}
        pid = body.get("id")
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return self._send(400, {"ok": False, "error": "缺少 id"})
        item_id, last = None, None
        conn = connect()
        try:
            row = conn.execute(
                "SELECT p.id, p.item_id FROM shop_purchases p "
                "JOIN shop_items i ON i.id = p.item_id "
                "WHERE p.id=? AND p.user_id=? AND i.user_id=?",
                (pid, user["id"], user["id"])).fetchone()
            if not row:
                return self._send(403, {"ok": False, "error": "购买记录不存在或无权限"})
            item_id = row["item_id"]
            conn.execute("DELETE FROM shop_purchases WHERE id=?", (pid,))
            last = conn.execute(
                "SELECT * FROM shop_purchases WHERE item_id=? ORDER BY purchase_date DESC, id DESC LIMIT 1",
                (item_id,)).fetchone()
            if last:
                sets = ["purchase_date = ?", "price = ?", "currency = ?", "quantity = ?",
                        "unit_price = ?", "original_price = ?", "paid_price = ?",
                        "gift_card_value = ?", "jd_bean_value = ?", "channel = ?", "place = ?"]
                vals = [last["purchase_date"], last["price"], last["currency"], last["quantity"],
                        last["unit_price"], last["original_price"], last["paid_price"],
                        last["gift_card_value"], last["jd_bean_value"], last["channel"], last["place"]]
                conn.execute(f"UPDATE shop_items SET {', '.join(sets)} WHERE id=?", [*vals, item_id])
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True, "deleted": pid, "item_id": item_id,
                         "purchase_count": (last is not None)})

    # ---- 本地 OCR 预览（不保存、不调用模型 API） ----
    @require_user
    def _handle_ocr(self, user):
        """OCR 预览。images=base64 数组，或 paths=已归档的相对路径数组。"""
        body = self._read_json() or {}
        imgs = body.get("images") or []
        paths = body.get("paths") or []
        if not imgs and not paths:
            return self._send(400, {"ok": False, "error": "缺少 images 或 paths"})
        if len(imgs) + len(paths) > 20:
            return self._send(400, {"ok": False, "error": "单次最多 20 张图片"})
        targets, temp_paths = [], []
        try:
            # 已归档图片：直接用磁盘上的文件，无需重新传输
            for p in paths:
                t = _abs_image(p)
                if t and t.is_file():
                    targets.append(t)
            for i, raw in enumerate(imgs):
                if not isinstance(raw, str):
                    continue
                if "," in raw:
                    raw = raw.split(",", 1)[1]
                try:
                    img_bytes = base64.b64decode(raw)
                except Exception:
                    continue
                if not img_bytes:
                    continue
                tmp = _tmp_image_path(img_bytes, "ocr", i)
                temp_paths.append(tmp)
                targets.append(tmp)
            if not targets:
                return self._send(400, {"ok": False, "error": "没有可识别的图片"})
            ocr = local_ocr.ocr_fields([str(t) for t in targets])
            hs = health_score.score_food(
                ocr.get("nutrition"), ocr.get("ingredients"),
                ocr.get("additive_count"), ocr.get("additives"),
            )
            fields = {k: v for k, v in ocr.items() if k not in ("ocr_text", "additive_count", "additives")}
            self._send(200, {"ok": True, "fields": fields, "health": hs})
        finally:
            for t in temp_paths:
                t.unlink(missing_ok=True)

    # ---- 多图本地 OCR 上传（不调用任何模型 API） ----
    @require_user
    def _handle_upload(self, user):
        body = self._read_json()
        if not body:
            return self._send(400, {"ok": False, "error": "请求体为空"})
        imgs = body.get("images") or []
        if not imgs and body.get("image_base64"):  # 兼容旧单图格式
            imgs = [body["image_base64"]]
        if not imgs:
            return self._send(400, {"ok": False, "error": "缺少 images（base64 或已归档路径）"})
        if len(imgs) > 20:
            return self._send(400, {"ok": False, "error": "单次最多 20 张图片"})

        # images 里可能混着两种：已归档路径（前端先调 /api/images 上传过）和 base64。
        # 已归档的不要再存一遍，直接用磁盘文件；只有 base64 才落盘。
        pre_paths = []
        b64_items = []
        for raw in imgs:
            if isinstance(raw, str) and raw.strip().lstrip("/").startswith("images/") \
                    and _abs_image(raw) and _abs_image(raw).is_file():
                pre_paths.append(raw.strip().lstrip("/"))
            else:
                b64_items.append(raw)

        filenames = body.get("filenames") or []
        tmp_paths, tmp_names = [], []
        try:
            for i, raw in enumerate(b64_items):
                if not isinstance(raw, str):
                    continue
                if "," in raw:
                    raw = raw.split(",", 1)[1]
                try:
                    img_bytes = base64.b64decode(raw)
                except Exception:
                    continue
                if not img_bytes:
                    continue
                tmp_paths.append(_tmp_image_path(img_bytes, "upload", i))
                tmp_names.append(filenames[i] if isinstance(filenames, list)
                                 and i < len(filenames) else "")
            if not tmp_paths and not pre_paths:
                return self._send(400, {"ok": False, "error": "图片解码失败或内容为空"})

            ocr_targets = [str(ROOT / p) for p in pre_paths] + [str(t) for t in tmp_paths]

            # 1) 逐张本地 OCR + 规则解析（零模型 API）
            ocr = local_ocr.ocr_fields(ocr_targets)

            # 2) 本地健康评分（纯规则）
            hs = health_score.score_food(
                ocr.get("nutrition"),
                ocr.get("ingredients"),
                ocr.get("additive_count"),
                ocr.get("additives"),
            )

            # 3) 用户显式提交的字段优先于 OCR 结果（全部字段可手动编辑）
            fields = {}
            editable = ["name", "brand", "category", "subcategory", "price", "currency",
                        "quantity", "channel", "place", "rating", "original_price",
                        "paid_price", "gift_card_value", "jd_bean_value", "unit_price",
                        "review", "tags", "repurchase", "source", "purchase_date",
                        "produced_date", "expiry_date", "shelf_life", "ingredients",
                        "manufacturer", "flavor_name", "product_group",
                        "visibility", "share_note"]
            for k in editable:
                v = body.get(k)
                if v is not None and v != "":
                    fields[k] = v

            # 4) OCR 结果填充未提供字段
            pdate = fields.get("purchase_date") or ocr.get("purchase_date") or __import__("datetime").date.today().isoformat()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", pdate):
                pdate = __import__("datetime").date.today().isoformat()
            name = fields.get("name") or ocr.get("name") or "未识别商品"
            name = str(name)[:200]
            fields.setdefault("purchase_date", pdate)
            fields.setdefault("name", name)
            fields.setdefault("category", ocr.get("category"))
            fields.setdefault("brand", ocr.get("brand"))
            fields.setdefault("price", ocr.get("price"))
            fields.setdefault("quantity", ocr.get("quantity"))
            fields.setdefault("expiry_date", ocr.get("expiry_date"))
            fields.setdefault("shelf_life", ocr.get("shelf_life"))
            fields.setdefault("produced_date", ocr.get("produced_date"))
            fields.setdefault("ingredients", ocr.get("ingredients"))

            # 5) 图片归档（运行目录 images/<日期>/）；已归档的直接沿用
            stored = shop.store_images([str(t) for t in tmp_paths], pdate, name,
                                       src_names=tmp_names) if tmp_paths else []
            images = pre_paths + stored
            fields["images"] = json.dumps(images, ensure_ascii=False)

            # 6) 营养与健康评分结果随记录保存
            if ocr.get("nutrition"):
                fields["nutrition"] = json.dumps(ocr["nutrition"], ensure_ascii=False)
            # 没营养也没配料时 score_food 返回 None：不能硬取 hs["score"]，
            # 否则一张没有营养表的照片（拍货架、拍条码）会让整个上传 500
            apply_health(fields, hs)

            conn = connect()
            try:
                sql, vals = build_add_sql(user["id"], fields)
                cur = conn.execute(sql, vals)
                ext_insert(conn, cur.lastrowid, fields.get("category"), fields)
                psql, pvals = build_purchase_sql(user["id"], cur.lastrowid, fields)
                conn.execute(psql, pvals)
                conn.commit()
                item_id = cur.lastrowid
            finally:
                conn.close()
            self._send(200, {
                "ok": True, "id": item_id,
                "record": {
                    "name": name, "category": fields.get("category"),
                    "brand": fields.get("brand"), "price": fields.get("price"),
                    "health_score": fields.get("health_score"),
                    "health_level": fields.get("health_level"),
                },
                "ocr": {
                    "fields": {k: v for k, v in ocr.items() if k != "ocr_text"},
                    "health": hs,
                },
            })
        finally:
            for t in tmp_paths:
                t.unlink(missing_ok=True)

    # ---- 图片预上传（第一步就存下来，不和记录绑定） ----
    @require_user
    def _handle_images_upload(self, user):
        """把图片归档到 images/YYYY-MM/ 并返回路径，不创建记录。

        前端流程：第一步选好图就先传上来 → 用户补完字段保存时，把返回的路径
        作为 images 传给 /api/add 或 /api/update。这样编辑记录也能追加图片，
        而且中途放弃保存只会留下孤儿文件，不会产生空记录。
        """
        body = self._read_json() or {}
        imgs = body.get("images") or []
        if not imgs:
            return self._send(400, {"ok": False, "error": "缺少 images"})
        if len(imgs) > 20:
            return self._send(400, {"ok": False, "error": "单次最多 20 张图片"})
        report = []
        saved = save_uploaded_images(imgs, body.get("purchase_date"), body.get("name"), report,
                                     body.get("filenames"))
        if not saved:
            return self._send(400, {"ok": False, "error": "图片解码失败或内容为空"})
        payload = {"ok": True, "images": saved}
        converted = [r for r in report if r.get("action") == "converted"]
        unconverted = [r["path"] for r in report if r.get("action") == "kept_original"]
        if converted:
            # HEIC/HEIF 转 JPEG 的张数：前端用来提示「已自动转换」
            payload["converted"] = len(converted)
        if unconverted:
            # 转码失败、按原格式保留下来的文件（扩展名如实是 .heic/.avif）
            payload["unconverted"] = unconverted
        self._send(200, payload)

    # ---- 删除单张图片 ----
    @require_user
    def _handle_image_delete(self, user):
        """删单张图片。带 item_id 时同时从该记录的 images 里摘掉。"""
        body = self._read_json() or {}
        path = str(body.get("path") or "").strip()
        if not path:
            return self._send(400, {"ok": False, "error": "缺少 path"})
        if _abs_image(path) is None:
            return self._send(400, {"ok": False, "error": "路径不合法"})
        item_id = body.get("item_id")
        remaining = None
        if item_id:
            try:
                item_id = int(item_id)
            except (TypeError, ValueError):
                return self._send(400, {"ok": False, "error": "item_id 不合法"})
            conn = connect()
            try:
                row = conn.execute("SELECT images FROM shop_items WHERE id=? AND user_id=?",
                                   (item_id, user["id"])).fetchone()
                if not row:
                    return self._send(403, {"ok": False, "error": "记录不存在或无权限"})
                cur_imgs = _load_images(row["images"])
                remaining = [p for p in cur_imgs if p != path]
                conn.execute("UPDATE shop_items SET images=? WHERE id=? AND user_id=?",
                             (json.dumps(remaining, ensure_ascii=False), item_id, user["id"]))
                conn.commit()
            finally:
                conn.close()
        removed = delete_image_files([path])
        self._send(200, {"ok": True, "removed": removed, "images": remaining})

    # ---- 旋转单张图片（照片方向反了，手工纠正） ----
    @require_user
    def _handle_image_rotate(self, user):
        """原地旋转 images/ 下的一张图片，相对路径不变，记录无需改动。

        为什么必须写盘：详情大图、公开广场、OCR 读的都是磁盘原文件，
        只在编辑弹窗里用 CSS 转个角度，保存后看到的还是歪的。
        sips -r 正数顺时针、负数逆时针；它按像素重写，不残留 EXIF
        orientation，浏览器不会二次旋转。
        """
        body = self._read_json() or {}
        path = str(body.get("path") or "").strip()
        target = _abs_image(path)
        if target is None:
            return self._send(400, {"ok": False, "error": "路径不合法"})
        if not target.is_file():
            return self._send(404, {"ok": False, "error": "图片不存在"})
        try:
            degrees = int(body.get("degrees", 90))
        except (TypeError, ValueError):
            return self._send(400, {"ok": False, "error": "degrees 不合法"})
        if degrees % 90 != 0:
            return self._send(400, {"ok": False, "error": "只支持 90 度的整数倍"})
        degrees %= 360
        if not degrees:
            return self._send(200, {"ok": True, "path": path, "degrees": 0})
        # 先转到同目录临时文件再原子替换：中途失败不会留下半张图
        tmp = target.with_name(f".{target.stem}.rot{secrets.token_hex(4)}{target.suffix}")
        try:
            r = subprocess.run(["sips", "-r", str(degrees), str(target), "--out", str(tmp)],
                               capture_output=True, timeout=30)
            if r.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
                err = (r.stderr or b"").decode("utf-8", "replace").strip()
                return self._send(500, {"ok": False,
                                        "error": "旋转失败：" + (err or "该格式不支持旋转")})
            os.replace(tmp, target)
        except subprocess.TimeoutExpired:
            return self._send(500, {"ok": False, "error": "旋转超时"})
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        self._send(200, {"ok": True, "path": path, "degrees": degrees,
                         "size": target.stat().st_size})

    # ---- 设置（仅保留非模型配置项） ----
    def _handle_settings_post(self):
        user = get_user(self)
        if not user:
            return self._send(401, {"ok": False, "error": "未登录"})
        body = self._read_json() or {}
        conn = connect()
        try:
            if user["is_admin"]:
                for key in ("allow_register",):
                    if key in body and body[key] is not None:
                        set_setting(conn, key, str(body[key]).strip())
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True})

    # ---- 退出登录 ----
    def _handle_logout(self):
        """清掉登录 Cookie。

        两个要点：
        1. Cookie 是 HttpOnly 的，**JS 根本删不掉**——必须在服务端下发 Max-Age=0，
           否则点了「退出」页面跳走了，Cookie 还在，一刷新又登录回来了。
        2. 不作废 token。这个 token 同时是 CLI / skill 用的 API Token，
           网页退出不应该把命令行那边一起踢下线。
        """
        self._send(200, {"ok": True}, extra_headers={
            "Set-Cookie": auth.session_cookie("", max_age=0),
        })

    # ---- MCP 端点（JSON-RPC over HTTP） ----
    def _mcp_api(self, method, path, payload=None, timeout=30):
        """进程内回环调用自己的 /api/*。

        为什么走回环而不是直接查库：MCP 与网页必须共用**同一条**鉴权与校验链路，
        否则很容易出现「网页改了校验、MCP 还是老逻辑」的漂移。多一次本机请求，
        换来的是行为完全一致，这个交易划算。
        """
        port = self.server.server_port
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api{path}",
                                     data=data, method=method)
        # 透传调用方的凭据：Bearer 优先，其次 Cookie
        auth = self.headers.get("Authorization")
        if auth:
            req.add_header("Authorization", auth)
        cookie = self.headers.get("Cookie")
        if cookie:
            req.add_header("Cookie", cookie)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                return json.loads(body)
            except Exception:
                return {"ok": False, "error": f"HTTP {e.code}: {body[:200]}"}

    @require_mcp_user
    def _handle_mcp(self, user):
        """MCP JSON-RPC 入口。

        支持单条与批量消息；通知类（无 id）返回 202 且不回 body。
        鉴权与其它接口一致：Bearer 或 Cookie，且必须是启用状态的账号。

        0.8.0：协议实现在 shared.mcp_core（与水电费侧共用一份），本方法只负责
        HTTP 层——读 body、批量拆分、按需回 JSON 或 SSE。
        """
        body = self._read_json()
        if body is None:
            return self._send(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": "请求体不是合法 JSON"}})
        if isinstance(body, list):
            out = []
            for item in body:
                resp = mcp_tools.handle(item, self._mcp_api)
                if resp is not None:
                    out.append(resp)
            if mcp_core.wants_sse(self.headers.get("Accept")):
                return self._send_sse(out)
            return self._send(200, out)
        resp = mcp_tools.handle(body, self._mcp_api)
        if resp is None:
            return self._send(202, {"ok": True})
        if mcp_core.wants_sse(self.headers.get("Accept")):
            return self._send_sse(resp)
        self._send(200, resp)

    def _send_sse(self, payload):
        """SSE 回包（仅当 MCP_SSE=1 且客户端 Accept 含 text/event-stream）。

        默认关闭：0.7.2 及以前一律回 application/json，为不改变既有客户端行为，
        SSE 需要显式打开（见 docs/MCP.md）。
        """
        http_util.send_bytes(self, 200, mcp_core.sse_frame(payload), "text/event-stream",
                             extra_headers={"Cache-Control": "no-store"})

    # ---- 修改自己的密码 ----
    @require_user
    def _handle_change_password(self, user):
        body = self._read_json() or {}
        old_pw = str(body.get("old_password") or "")
        new_pw = str(body.get("new_password") or "")
        if not old_pw or not new_pw:
            return self._send(400, {"ok": False, "error": "缺少 old_password / new_password"})
        if not verify_password(user["password_hash"], old_pw):
            return self._send(403, {"ok": False, "error": "原密码不正确"})
        err = check_password_strength(new_pw)
        if err:
            return self._send(400, {"ok": False, "error": err})
        if new_pw.lower() == user["username"].lower():
            return self._send(400, {"ok": False, "error": "密码不能与用户名相同"})
        if old_pw == new_pw:
            return self._send(400, {"ok": False, "error": "新密码不能与原密码相同"})
        # 改密后轮换 token：旧会话立即失效（安全默认）
        new_token = secrets.token_hex(TOKEN_BYTES)
        conn = connect()
        try:
            conn.execute("UPDATE user_users SET password_hash=?, token=? WHERE id=?",
                         (hash_password(new_pw), new_token, user["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True, "token": new_token}, extra_headers={
            "Set-Cookie": auth.session_cookie(new_token),
        })

    # ---- 重置自己的 API Key（0.6.31：与会话 token 解耦后，这里是唯一轮换入口） ----
    @require_user
    def _handle_reset_token(self, user):
        new_token = secrets.token_hex(TOKEN_BYTES)
        new_apikey = secrets.token_hex(TOKEN_BYTES)
        conn = connect()
        try:
            # 主动重置视为吊销：会话 token 与 apikey 一起换新
            conn.execute("UPDATE user_users SET token=?, apikey=? WHERE id=?",
                         (new_token, new_apikey, user["id"]))
            conn.commit()
        finally:
            conn.close()
        self._send(200, {"ok": True, "token": new_token, "apikey": new_apikey}, extra_headers={
            "Set-Cookie": auth.session_cookie(new_token),
        })

    # ---- MCP API Key 管理（一用户多把，UUID4）----
    @require_user
    def _handle_apikeys_list(self, user):
        self._send(200, {"ok": True, "keys": list_mcp_keys(user["id"])})

    @require_user
    def _handle_apikeys_create(self, user):
        body = self._read_json() or {}
        key, name = create_mcp_key(user["id"], body.get("name"))
        # 明文在此返回；同时列表（/api/apikeys）也给完整值，网页可随时查看与复制
        self._send(200, {"ok": True, "api_key": key, "name": name,
                         "note": "已创建，可随时在列表查看并复制完整 Key"})

    @require_user
    def _handle_apikeys_delete(self, user):
        body = self._read_json() or {}
        ok, msg = delete_mcp_key(user["id"], body.get("id"))
        if not ok:
            return self._send(400, {"ok": False, "error": msg})
        # 0.7.1：Key 全站通用，吊销必须同时打到水电费进程 —— 否则它那侧 60s
        # 正向缓存还会放行。best-effort：失败不影响吊销结果，最多晚一分钟失效。
        purge_utility_apikey_cache()
        self._send(200, {"ok": True, "message": msg})

    # ---- 管理员：用户管理（启停 / 设管理员 / 重置密码 / 删除） ----
    @require_user
    @require_admin
    def _handle_user_admin(self, user, action):
        body = self._read_json() or {}
        try:
            target_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            return self._send(400, {"ok": False, "error": "缺少有效 id"})
        if not target_id:
            return self._send(400, {"ok": False, "error": "缺少 id"})
        conn = connect()
        try:
            t = conn.execute("SELECT * FROM user_users WHERE id=?", (target_id,)).fetchone()
            if not t:
                return self._send(404, {"ok": False, "error": "用户不存在"})
            t = dict(t)
            is_self = (t["id"] == user["id"])

            if action == "active":
                # 不能停用自己，避免把自己锁在外面
                if is_self and not body.get("active"):
                    return self._send(400, {"ok": False, "error": "不能停用自己的账号"})
                active = 1 if body.get("active") else 0
                conn.execute("UPDATE user_users SET is_active=? WHERE id=?", (active, target_id))
                conn.commit()
                return self._send(200, {"ok": True, "id": target_id, "is_active": active})

            if action == "admin":
                if is_self and not body.get("admin"):
                    return self._send(400, {"ok": False, "error": "不能取消自己的管理员权限"})
                if not body.get("admin"):
                    # 至少保留一个管理员
                    n = conn.execute(
                        "SELECT COUNT(*) FROM user_users WHERE is_admin=1 AND COALESCE(is_active,1)=1"
                    ).fetchone()[0]
                    if t["is_admin"] and n <= 1:
                        return self._send(400, {"ok": False, "error": "至少保留一名管理员"})
                adm = 1 if body.get("admin") else 0
                conn.execute("UPDATE user_users SET is_admin=? WHERE id=?", (adm, target_id))
                conn.commit()
                return self._send(200, {"ok": True, "id": target_id, "is_admin": adm})

            if action == "password":
                new_pw = str(body.get("new_password") or "")
                err = check_password_strength(new_pw)
                if err:
                    return self._send(400, {"ok": False, "error": err})
                if new_pw.lower() == t["username"].lower():
                    return self._send(400, {"ok": False, "error": "密码不能与用户名相同"})
                # 重置密码同时换 token，强制该用户重新登录
                conn.execute("UPDATE user_users SET password_hash=?, token=? WHERE id=?",
                             (hash_password(new_pw), secrets.token_hex(TOKEN_BYTES), target_id))
                conn.commit()
                return self._send(200, {"ok": True, "id": target_id})

            if action == "delete":
                # 一级删除 = 移入回收站（软删除）：保留全部数据，只断开登录
                if is_self:
                    return self._send(400, {"ok": False, "error": "不能删除自己的账号"})
                if t.get("deleted_at"):
                    return self._send(400, {"ok": False, "error": "该用户已在回收站"})
                if t["is_admin"]:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM user_users WHERE is_admin=1 AND deleted_at IS NULL"
                    ).fetchone()[0]
                    if n <= 1:
                        return self._send(400, {"ok": False, "error": "至少保留一名管理员"})
                conn.execute(
                    "UPDATE user_users SET deleted_at=?, is_active=0, "
                    "token=? WHERE id=?", (now_str(), secrets.token_hex(TOKEN_BYTES), target_id))
                conn.commit()
                return self._send(200, {"ok": True, "id": target_id, "deleted": True})

            if action == "restore":
                # 从回收站恢复：回到正常状态（管理员可再单独停用）
                if not t.get("deleted_at"):
                    return self._send(400, {"ok": False, "error": "该用户不在回收站"})
                conn.execute(
                    "UPDATE user_users SET deleted_at=NULL, is_active=1, token=? WHERE id=?",
                    (secrets.token_hex(TOKEN_BYTES), target_id))
                conn.commit()
                return self._send(200, {"ok": True, "id": target_id, "restored": True})

            if action == "purge":
                # 二级删除 = 从回收站永久删除：**必须先软删**，防止一步误删
                if is_self:
                    return self._send(400, {"ok": False, "error": "不能删除自己的账号"})
                if not t.get("deleted_at"):
                    return self._send(400, {"ok": False,
                                            "error": "请先移入回收站，再从回收站永久删除"})
                if t["is_admin"]:
                    n = conn.execute(
                        "SELECT COUNT(*) FROM user_users WHERE is_admin=1 AND deleted_at IS NULL"
                    ).fetchone()[0]
                    if n <= 0:
                        return self._send(400, {"ok": False, "error": "至少保留一名管理员"})
                rows = conn.execute("SELECT id, images FROM shop_items WHERE user_id=?",
                                    (target_id,)).fetchall()
                doomed = []
                for r in rows:
                    try:
                        doomed.extend(json.loads(r["images"] or "[]"))
                    except (json.JSONDecodeError, TypeError):
                        pass
                for et in shop.EXT_SCHEMAS:
                    conn.execute(f"DELETE FROM {shop.ext_table(et)} WHERE item_id IN "
                                 f"(SELECT id FROM shop_items WHERE user_id=?)", (target_id,))
                conn.execute("DELETE FROM shop_items WHERE user_id=?", (target_id,))
                conn.execute("DELETE FROM user_users WHERE id=?", (target_id,))
                conn.commit()
                removed = delete_image_files(doomed)
                return self._send(200, {"ok": True, "id": target_id,
                                        "purged": True, "images_removed": removed})

            return self._send(400, {"ok": False, "error": f"未知操作: {action}"})
        finally:
            conn.close()


def mask_key(k: str) -> str:
    if not k:
        return ""
    return k[:5] + "***" + k[-4:] if len(k) > 12 else "***"


def now_str():
    """跨后端统一的时间字面量 'YYYY-MM-DD HH:MM:SS'（SQLite / MySQL 同格式）。

    业务 SQL 一律用 ? 传本值：SQLite 的 datetime('now','localtime') 与 MySQL 的
    NOW() 属于方言，写进 SQL 就只能靠 db.py 翻译；改用参数后同一份 SQL 两库通用。
    """
    return __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---- MCP API Key（mcp_apikeys，UUID4；0.6.35）----
# 与 user_users.apikey 解耦：一个用户可持有多把 key，网页可增删；落库持久，重启不丢。
# 与水电费子系统采用**同一套表结构、同一套接口语义**。

def _fmt_dt(v):
    """DB 时间列 -> 字符串（MySQL 返回 datetime，json 不可直接序列化）"""
    if v is None:
        return None
    return v.strftime("%Y-%m-%d %H:%M:%S") if hasattr(v, "strftime") else str(v)


def list_mcp_keys(user_id):
    """本人 Key 列表：返回**完整明文** api_key（网页需要可复制，不再"仅创建时可见"）。

    安全边界：本函数只按 user_id 查本人数据，仅供 GET /api/apikeys（登录态、本人）
    调用；管理员查看他人资料的脱敏逻辑在 _handle_users_list 内独立实现（用
    mask_key），不经过这里，因此不受影响。
    """
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, name, api_key, is_active, created_at, last_used FROM user_mcp_apikeys "
            "WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            full = d.get("api_key") or ""
            out.append({
                "id": d.get("id"),
                "name": d.get("name") or "",
                "api_key": full,
                "prefix": mask_key(full),
                "is_active": int(d.get("is_active") or 0),
                "created_at": _fmt_dt(d.get("created_at")),
                "last_used": _fmt_dt(d.get("last_used")),
            })
        return out
    finally:
        conn.close()


def create_mcp_key(user_id, name=None):
    # 生成逻辑统一在 shared.auth（UUID4，格式与历史 Key 一致）
    key = auth.new_uuid4_apikey()
    name = (name or "").strip()[:64] or ("key-" + key[:8])
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO user_mcp_apikeys(user_id, name, api_key, is_active, created_at) "
            "VALUES (?,?,?,1,?)", (user_id, name, key, now_str()))
        conn.commit()
    finally:
        conn.close()
    return key, name


def delete_mcp_key(user_id, key_id):
    try:
        key_id = int(key_id)
    except (TypeError, ValueError):
        return False, "缺少有效 id"
    conn = connect()
    try:
        row = conn.execute("SELECT id FROM user_mcp_apikeys WHERE id=? AND user_id=?",
                           (key_id, user_id)).fetchone()
        if row is None:
            return False, "Key 不存在或无权操作"
        conn.execute("DELETE FROM user_mcp_apikeys WHERE id=? AND user_id=?", (key_id, user_id))
        conn.commit()
    finally:
        conn.close()
    return True, "已删除"


def wait_for_db(max_wait=90, interval=3):
    """启动阶段等待数据库就绪（0.8.5）。

    踩坑：2026-12-31 13:46 系统升级重启，mysqld 比 supervisord 晚十几秒起来，
    主站在此期间连续 `Can't connect to MySQL server ... Connection refused`
    直接退出，撞满 startretries=3 进入 supervisor 的 FATAL 状态。
    **FATAL 之后 supervisor 不再自动拉起**，8787 持续无监听，用户侧看到的就是
    成片的 502（nginx 报 connect() failed）。

    开机顺序与依赖慢启动是常态，启动阶段做有限退避等待，超时才退出交给
    supervisor 重试——这样「数据库比应用晚起」不再是致命故障。
    """
    deadline = time.time() + max_wait
    attempt = 0
    while True:
        attempt += 1
        try:
            conn = db.connect()
            conn.close()
            if attempt > 1:
                print(f"[startup] 数据库已就绪（第 {attempt} 次尝试，等约 "
                      f"{attempt * interval}s）", flush=True)
            return
        except Exception as e:
            if time.time() >= deadline:
                raise
            print(f"[startup] 数据库未就绪（第 {attempt} 次）：{e}；{interval}s 后重试",
                  file=sys.stderr, flush=True)
            time.sleep(interval)


def main():
    log_util.install()  # 日志行首加时间戳，便于区分当前运行与历史异常
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=(8786 if ROLE == "auth" else 8787))
    args = ap.parse_args()
    wait_for_db()
    # 运行时进程默认不跑 DDL：建表/补列由 scripts/dailylog_migrate.py 用管理凭据
    # 执行，业务账号只做 DML，最小权限才真正落地。
    created = None
    if not (os.environ.get("DAILYLOG_SKIP_SCHEMA") or "").strip():
        created = ensure_schema()
    if created:
        name, pw = created
        bar = "=" * 62
        print(bar, file=sys.stderr)
        print("  首次部署：已自动创建默认管理员（否则没有账号能登录进来）", file=sys.stderr)
        print(f"  用户名: {name}", file=sys.stderr)
        print(f"  密  码: {pw}", file=sys.stderr)
        print("  以上信息同时写入 data/INITIAL_ADMIN.txt（权限 0600）", file=sys.stderr)
        print("  登录后请立刻修改密码，并删除该文件。", file=sys.stderr)
        print(bar, file=sys.stderr)
    print(f"dailylog-{ROLE} v{version_info.get_version()} listening on 127.0.0.1:{args.port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
