#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UtilityLog 站点认证网关（0.7.0 单入口版：统一用户体系 + 子路径 /utility/）

0.7.0 起与 ShoppingLog 合并为同一站点（单域名 + 顶部双 Tab），
**唯一用户源是 ShoppingLog 的 users 表**，本进程不再签发登录态、不再提供
注册/登录页面；它只做两件事：向主站验证身份 + 服务 /utility/ 子路径下的业务。

监听 127.0.0.1:8099，nginx 以 /utility/ 前缀反代到此：
  - POST /mcp        MCP Streamable HTTP 端点（JSON-RPC 2.0，复用 MCP 工具层），
                     鉴权与普通 API 一致：Bearer <API Key> / Basic / Cookie
  - GET  /data.js    按当前会话用户动态导出数据（window.UTILITY_DATA = {...}）
  - GET  /api/...    业务 API（未登录 401，前端据此跳统一登录页）
  - 其它 GET         site/ 静态文件；未登录时页面 302 到 ShoppingLog /login.html，
                     静态资源（js/css/图片）回 401 以免把登录页塞进 <img>

认证通道（三条，全部指向统一 users 表）
  - Cookie：``shopping_token``（主站签发，Path=/ 所以 /utility/ 自动带上）；
            兼容读取旧 ``ul_token``，登录态本身由主站 /api/me 校验
  - Bearer：本库 mcp_apikeys / api_tokens 的长期 Key（scope=api）
  - Basic ：委托主站 /api/auth/verify-password 校验（回环 + 共享密钥）

凭据说明：
  - 仓库内不含任何真实密码；共享密钥走本地 auth_config.json / 环境变量
  - 后端：SQLite 默认 / MySQL 可选（UL_BACKEND + 运行目录 db_config.json）
  - 路径：静态模板取自源码 site/（随仓库），运行时数据（data/、db、日志、配置）位于
    运行目录 APP_DIR（UL_APP_DIR 优先 → UL_ROOT → 仓库根）
会话 token 持久化于 api_tokens 表（绑定 user_id）；user_id 已与统一 users.id 对齐
"""
import base64
import email.parser
import email.policy
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
import db_backend  # noqa: E402

APP_DIR = db_backend.resolve_app_dir()
DB_PATH = os.environ.get("UL_DB", str(APP_DIR / "data" / "utility.db"))
ROOT = Path(__file__).resolve().parent / "site"   # 源码静态模板（随仓库）
SCRIPTS = str(Path(__file__).resolve().parent / "scripts")
sys.path.insert(0, SCRIPTS)  # 幂等
from utility import __version__, dump_json  # noqa: E402
import mcp_server  # noqa: E402  （MCP 工具层：/mcp 端点复用其 handle() 与工具声明）
import bill_parser  # noqa: E402  （0.5.0 账单上传识别）
import unified_auth  # noqa: E402  （0.7.0 统一用户体系桥接：向 ShoppingLog 校验身份）

# 会话 Cookie：主站签发、两站共用。Path=/ 保证 /utility/ 请求自动携带。
COOKIE_NAME = "shopping_token"
# 兼容旧站遗留的独立 Cookie：只读不写，读取后由主站校验其 token 是否仍有效
LEGACY_COOKIE_NAMES = ("ul_token",)
COOKIE_MAX_AGE = 15552000  # 180 天
SESSION_LIFE = 180 * 24 * 3600

# 本站对外暴露的路径前缀（nginx：/utility/ → 127.0.0.1:8099/）。
# 进程内的重定向目标必须带上它，否则浏览器会被送到主站的根路径。
PUBLIC_PREFIX = (os.environ.get("UL_PUBLIC_PREFIX") or "/utility").rstrip("/")

_lock = threading.Lock()


def public_path(path=""):
    """把进程内路径（如 /settings.html）转成浏览器可见的 /utility/... 路径。"""
    p = "/" + str(path or "").lstrip("/")
    return PUBLIC_PREFIX + p if p != "/" else PUBLIC_PREFIX + "/"


def get_conn():
    return db_backend.get_conn()


# ---------------- 建表（auth 相关，按后端方言） ----------------

def ensure_auth_tables():
    """确保 api_tokens / user_settings / mcp_apikeys / unified_users 存在（启动时调用）

    注意：本地 ``users`` 表自 0.7.0 起**不再是认证源**（认证统一走 ShoppingLog）。
    这里仍保留它的 DDL，只是为了让老库升级时表结构一致、历史数据可查；
    新登录不会往里写任何数据。
    """
    conn = get_conn()
    try:
        if db_backend.get_backend() == "mysql":
            ddl = """
            CREATE TABLE IF NOT EXISTS users (
                id BIGINT NOT NULL AUTO_INCREMENT,
                username VARCHAR(64) NOT NULL,
                password_hash VARCHAR(512) NOT NULL,
                display_name VARCHAR(128),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                is_active TINYINT NOT NULL DEFAULT 1,
                PRIMARY KEY (id), UNIQUE KEY uq_users_username (username)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS api_tokens (
                id BIGINT NOT NULL AUTO_INCREMENT,
                user_id BIGINT NOT NULL,
                token VARCHAR(255) NOT NULL,
                scope VARCHAR(32) NOT NULL DEFAULT 'bill:write',
                expires_at VARCHAR(32),
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_used VARCHAR(32),
                PRIMARY KEY (id), UNIQUE KEY uq_api_tokens_token (token)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id BIGINT NOT NULL PRIMARY KEY,
                model_api_base VARCHAR(512),
                model_api_key TEXT,
                model_name VARCHAR(128),
                theme VARCHAR(16) DEFAULT 'light',
                updated_at VARCHAR(32)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            CREATE TABLE IF NOT EXISTS mcp_apikeys (
                id BIGINT NOT NULL AUTO_INCREMENT,
                user_id BIGINT NOT NULL,
                name VARCHAR(64) NOT NULL,
                api_key VARCHAR(64) NOT NULL,
                is_active TINYINT NOT NULL DEFAULT 1,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_used DATETIME,
                PRIMARY KEY (id),
                UNIQUE KEY uq_mcp_apikeys_key (api_key),
                KEY idx_mcp_apikeys_user (user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
            """
        else:
            ddl = """
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name  TEXT,
                created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                is_active     INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS api_tokens (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL REFERENCES users(id),
                token      TEXT NOT NULL UNIQUE,
                scope      TEXT NOT NULL DEFAULT 'bill:write',
                expires_at TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                last_used  TEXT
            );
            CREATE TABLE IF NOT EXISTS user_settings (
                user_id         INTEGER PRIMARY KEY REFERENCES users(id),
                model_api_base  TEXT,
                model_api_key   TEXT,
                model_name      TEXT,
                theme           TEXT DEFAULT 'light',
                updated_at      TEXT
            );
            CREATE TABLE IF NOT EXISTS mcp_apikeys (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    INTEGER NOT NULL REFERENCES users(id),
                name       TEXT NOT NULL,
                api_key    TEXT NOT NULL UNIQUE,
                is_active  INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                last_used  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_apikeys_user ON mcp_apikeys(user_id);
            """
        conn.executescript(ddl)
        conn.commit()
    finally:
        conn.close()
    # 0.7.0：统一身份映射表（与上面的方言 DDL 分开建，走统一封装）
    try:
        unified_auth.ensure_mapping_table()
    except Exception as e:
        print(f"[auth] 建 unified_users 失败: {e}", file=sys.stderr, flush=True)


# ---------------- 用户与 Token 存取 ----------------
# 0.7.0 起用户表只有一份（shoppinglog.users）。本进程不再持有 password_hash，
# 也不再提供 hash_password / verify_password / create_user —— 保留一份「本地校验」
# 只会诱导后来者写出「在 utilitylog 库改密码」这种改了却不生效的代码。
# 需要用户信息一律用 unified_auth.unified_user_by_id / _by_name / list_unified_users。


def issue_token(user_id, scope="session"):
    token = secrets.token_urlsafe(32)
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO api_tokens(user_id, token, scope, expires_at) VALUES (?,?,?,?)",
            (user_id, token, scope,
             time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + SESSION_LIFE))))
        conn.commit()
        conn.close()
    return token


def revoke_token(token):
    if not token:
        return
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM api_tokens WHERE token=?", (token,))
        conn.commit()
        conn.close()


# ---------------- 长期 API Key（供技能 / 外部脚本调用）----------------
#
# 与网页 session 区分：session 存在同一张 api_tokens 表但 scope='session'、
# 带过期时间；API key 为 scope='api' 且不过期。
# 重置 API key 只删 scope='api' 的记录，不会把用户从网页踢下线。

API_SCOPE = "api"


def issue_api_token(user_id):
    """为指定用户新建一个长期 API key（scope='api'，不过期）"""
    token = secrets.token_urlsafe(32)
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO api_tokens(user_id, token, scope, expires_at) VALUES (?,?,?,NULL)",
            (user_id, token, API_SCOPE))
        conn.commit()
        conn.close()
    return token


def list_api_tokens(user_id):
    """列出该用户的 API key（不含明文，只给前缀与元信息）"""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, token, created_at, last_used FROM api_tokens "
            "WHERE user_id=? AND scope=? ORDER BY id DESC",
            (user_id, API_SCOPE)).fetchall()
        out = []
        for r in rows:
            t = r["token"] or ""
            out.append({
                "id": r["id"],
                # 只展示前缀，避免完整凭据出现在页面/日志/截图里
                "prefix": (t[:6] + "…" + t[-4:]) if len(t) > 12 else "…",
                "created_at": r["created_at"],
                "last_used": r["last_used"],
            })
        return out
    finally:
        conn.close()


def reset_api_token(user_id):
    """吊销该用户全部 API key 并新建一个，返回明文（仅此一次可见）"""
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM api_tokens WHERE user_id=? AND scope=?",
                     (user_id, API_SCOPE))
        conn.commit()
        conn.close()
    return issue_api_token(user_id)


# ---------------- MCP 长期 API Key（本地 mcp_apikeys 表，UUID4）----------------
#
# ⚠️ 0.7.1 起本表**不再参与鉴权**：全站长期凭据的唯一真相是主站的
# shoppinglog.mcp_apikeys（Bearer 走 unified_auth.verify_apikey，
# /api/apikeys* 端点代理到主站）。这里保留读写函数只做两件事：
#   ① 老数据留档，便于人工核对与回滚；② import_local_apikeys.py 读源数据。
# 所以看到本文件里还有这些函数，不等于水电费还能自己发 key —— 别再给它接回
# 鉴权路径，否则「一处吊销、两边失效」的保证就破了。

def _mask_key(k):
    k = k or ""
    return (k[:8] + "…" + k[-4:]) if len(k) > 14 else "…"


def list_mcp_keys(user_id):
    """本人 Key 列表：返回**完整明文** api_key（网页需要可复制，不再"仅创建时可见"）。

    安全边界：本函数只按 user_id 查本人数据，仅供 GET /api/apikeys（登录态、本人）
    调用；他人 Key 不经过这里（家庭共享只共享账单，不共享凭据），因此不存在
    借列表接口拿到别人 Key 的路径。
    """
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, name, api_key, is_active, created_at, last_used FROM mcp_apikeys "
            "WHERE user_id=? ORDER BY id DESC", (user_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            full = d.get("api_key") or ""
            out.append({
                "id": d.get("id"),
                "name": d.get("name") or "",
                "api_key": full,              # 明文：仅供本人页面渲染 + 复制
                "prefix": _mask_key(full),    # 脱敏：兼容旧前端 / 日志展示
                "is_active": int(d.get("is_active") or 0),
                "created_at": d.get("created_at"),
                "last_used": d.get("last_used"),
            })
        return out
    finally:
        conn.close()


def create_mcp_key(user_id, name=None):
    """新建一把 UUID4 格式的 MCP key，返回 (明文, name)；明文仅此一次可见"""
    key = str(uuid.uuid4())
    name = (name or "").strip()[:64] or ("key-" + key[:8])
    with _lock:
        conn = get_conn()
        try:
            conn.execute(
                "INSERT INTO mcp_apikeys(user_id, name, api_key, is_active, created_at) "
                "VALUES (?,?,?,1,?)",
                (user_id, name, key, _now_str()))
            conn.commit()
        finally:
            conn.close()
    return key, name


def delete_mcp_key(user_id, key_id):
    """删除（吊销）一把 key；只允许操作自己的 key。返回 (ok, message)"""
    try:
        key_id = int(key_id)
    except (TypeError, ValueError):
        return False, "缺少有效 id"
    with _lock:
        conn = get_conn()
        try:
            row = conn.execute("SELECT id FROM mcp_apikeys WHERE id=? AND user_id=?",
                               (key_id, user_id)).fetchone()
            if row is None:
                return False, "Key 不存在或无权操作"
            conn.execute("DELETE FROM mcp_apikeys WHERE id=? AND user_id=?", (key_id, user_id))
            conn.commit()
        finally:
            conn.close()
    return True, "已删除"


def change_password(username, old_password, new_password):
    """修改密码（0.7.0：统一用户体系）。

    密码的唯一权威副本在 ShoppingLog users 表，因此这里只做转发：本地改一个
    没人读的字段等于假成功。返回 (ok, message, new_token)；
    new_token 非空时由调用方用统一 Cookie 重新种下（主站改密会轮换 token）。
    """
    return unified_auth.change_password(username, old_password, new_password)


def token_user(token, scopes=None):
    """token -> (user_id, username)；无效 / 停用 / scope 不符返回 None

    scopes=None 表示不限制 scope（仅供内部确认 token 是否存在时使用）；
    网页 Cookie 只接受 scope='session'，API / MCP 的 Bearer 接受 scope='api'。

    0.7.0：``api_tokens.user_id`` / ``mcp_apikeys.user_id`` 已与统一 users.id
    对齐（迁移脚本负责历史数据），因此这里 JOIN 的是本地 ``unified_users``
    映射表；映射表缺这一行时回退查历史 ``users`` 表（迁移前的老库）。
    """
    if not token:
        return None
    conn = get_conn()
    try:
        scope_clause = ""
        args = [token, _now_str()]
        if scopes:
            scope_clause = " AND t.scope IN (%s)" % ",".join("?" * len(scopes))
            args += list(scopes)
        row = conn.execute(
            "SELECT t.user_id FROM api_tokens t WHERE t.token=? "
            "AND (t.expires_at IS NULL OR t.expires_at > ?)" + scope_clause,
            tuple(args)).fetchone()
        if row is not None:
            user = unified_auth.unified_user_by_id(row["user_id"])
            # 账号停用后，已签发的 token 立即失效
            if not user or not int(user.get("is_active") or 0):
                return None
            conn.execute("UPDATE api_tokens SET last_used=? WHERE token=?", (_now_str(), token))
            conn.commit()
            return int(user["id"]), user["username"]
        # 0.7.1：不再回退查本地 mcp_apikeys —— 长期 Key 的唯一真相是主站
        # （见 auth_from_bearer -> unified_auth.verify_apikey）。本地表只留档，
        # 若这里仍接受，吊销后的 Key 还能从水电费侧进来，统一凭据就名存实亡了。
        return None
    finally:
        conn.close()



# ---------------- 鉴权 ----------------

# 网页会话 token 的 scope；API Key 走 Bearer，见 API_SCOPE
SESSION_SCOPES = ("session",)
# Bearer 通道：0.7.1 起**只认主站签发的长期 Key**（unified_auth.verify_apikey），
# 本地的 api_tokens / mcp_apikeys 都不再参与 Bearer 鉴权。
# 0.5.6 起就不接受 scope='session'：会话 token 会随登录轮换/过期，一旦被当成
# API Key 填进 MCP 配置，就表现为「时好时坏 401」。两个值必须严格分离。
# 常量保留只为文档化历史语义，新代码不要再传它去查库。
BEARER_SCOPES = ("api",)

# 401 文案：点名 API Key，并明确「不要重试，让用户提供新的」，
# 否则调用方（AI 客户端）只会笼统报鉴权失败然后反复重试。
ERR_INVALID_APIKEY = (
    "API Key 无效：Bearer 必须填网页「设置」里签发的长期 API Key（scope=api），"
    "不能用登录会话 token。请让用户提供新的 API Key 后更新配置，不要重复重试。"
)


def auth_from_cookie(headers):
    """Cookie 通道：优先统一 ``shopping_token``，其次兼容旧 ``ul_token``。

    统一后 Cookie 由主站签发/校验，因此会话 token 必须先交给 ShoppingLog
    ``/api/me`` 验一遍（走 unified_auth 的 60s 缓存）；本地 api_tokens 表只保留
    scope='api' 的长期 Key 与历史遗留会话，把「谁说我登录了」的唯一裁判权交给主站。
    """
    cookie = headers.get("Cookie", "")
    vals = {}
    for part in cookie.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        vals[k.strip()] = v.strip()
    candidates = [vals.get(COOKIE_NAME, "")]
    candidates += [vals.get(n, "") for n in LEGACY_COOKIE_NAMES]
    for token in candidates:
        if not token:
            continue
        user = unified_auth.verify_session(token)
        if user and int(user.get("is_active") or 0):
            return int(user["id"]), user["username"]
        # 回退：本地历史会话 token（0.7.0 之前签发、尚未被主站接管的老会话）
        hit = token_user(token, SESSION_SCOPES)
        if hit:
            return hit
    return None


def auth_from_bearer(headers):
    """Bearer 通道：**只认主站签发的长期 Key**（0.7.1 全站一套凭据）。

    本地 ``mcp_apikeys`` / ``api_tokens(scope='api')`` 自 0.7.1 起不再作为鉴权源
    （导入脚本已把它们收编进主站，本地只留档）。好处是「一处吊销、两边同时失效」
    天然成立，不需要两边各维护一份吊销状态。
    """
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth.split(" ", 1)[1].strip()
    if not token:
        return None
    user = unified_auth.verify_apikey(token)
    if user and int(user.get("is_active") or 0):
        return int(user["id"]), user["username"]
    return None


def auth_from_basic(headers):
    """Basic 通道：用户名密码交给 ShoppingLog 校验（本进程无密码副本）。"""
    auth = headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return None
    try:
        raw = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
        u, p = raw.split(":", 1)
    except Exception:
        return None
    user = unified_auth.verify_password(u, p)
    # is_active：停用账号不得通过 Basic 通道登录（verify_password 内部已判一次，
    # 这里再判一次是为了防「通道被替换成只查用户名」这类未来改动）
    if not user or not int(user.get("is_active") or 0):
        return None
    return int(user["id"]), user["username"]


def _internal_ok(handler):
    """内部通道校验：回环来源 + X-Internal-Token 常量时间比较（与主站同一套）。"""
    import hmac
    remote = (handler.client_address[0] if handler.client_address else "") or ""
    if remote not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return False
    expect = unified_auth.internal_token()
    if not expect:
        return False
    got = handler.headers.get("X-Internal-Token") or ""
    return hmac.compare_digest(got, expect)


def current_user(headers):
    """按 Cookie / Bearer / Basic 依次鉴权，返回 (user_id, username) 或 None"""
    return (auth_from_cookie(headers)
            or auth_from_bearer(headers)
            or auth_from_basic(headers))


def unauth_error(headers):
    """鉴权失败时的文案。

    带 Bearer 说明调用方用的是 API Key 通道 → 必须点名 API Key 并说明别重试；
    否则才回笼统的「未登录」。
    """
    auth = headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return ERR_INVALID_APIKEY
    return "未登录：请先登录，或携带 Authorization: Bearer <API Key>"


# ---------------- 页面与静态服务 ----------------

def send_login_page(handler, next_path=None):
    """未登录页面请求 → 302 到统一登录页（ShoppingLog 的 /login.html?next=...）。

    0.7.0 起本站**没有**自己的登录页：一个站点一套账号，登录入口只保留一个，
    否则用户会遇到「在 A 页登录、到 B 页又要再登一次」的割裂。
    这里用 302 而不是渲染表单，是为了让地址栏停在登录页、登录后能回到原位置。
    """
    target = unified_auth.unified_login_url(next_path or handler.path or "/utility/")
    handler.send_response(302)
    handler.send_header("Location", target)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    # 302 必须显式给 Content-Length（哪怕是 0）：缺这个头时部分客户端会一直等
    # body 直到超时，表现为「页面卡住不跳转」。
    handler.send_header("Content-Length", "0")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()


def send_data_js(handler, uid, username):
    data = dump_json(username)
    row = unified_auth.unified_user_by_id(uid)
    data["user"] = {
        "id": uid,
        "username": username,
        "display_name": (row or {}).get("display_name") or username,
    }
    js = "window.UTILITY_DATA = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";"
    body = js.encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "application/javascript; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _now_str():
    """跨后端统一时间字面量：SQLite 与 MySQL 都按 'YYYY-MM-DD HH:MM:SS' 存取。

    业务 SQL 一律用 ? 传本值，禁止在 SQL 里写 datetime('now','localtime') / NOW()，
    这样才能同一份 SQL 同时跑 SQLite 与 MySQL（无需方言翻译）。
    """
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _json_default(o):
    """json.dumps 兜底：datetime → 'YYYY-MM-DD HH:MM:SS'，其余转字符串"""
    import datetime as _dt
    if isinstance(o, (_dt.datetime, _dt.date)):
        return o.isoformat(sep=" ") if isinstance(o, _dt.datetime) else o.isoformat()
    return str(o)


def _is_within(path, root):
    """判断 path 是否位于 root 之内（含 root 本身）。

    不能用 str.startswith()：站点目录名为 `site` 时，兄弟目录 `site_backup/`
    同样满足前缀匹配，会被路径穿越绕过。用 os.path.commonpath 做真实边界判断。
    """
    try:
        return os.path.commonpath([str(path), str(root)]) == str(root)
    except ValueError:
        # 不同盘符 / 相对与绝对路径混用时无法比较，视为越界
        return False


# 允许读取的额外根目录（运行期产物所在处，不在站点目录内）
# 账单截图放在 <APP_DIR>/images/，站点通过 site/images 软链访问。
# 软链指向站点目录之外，若按解析后的真实路径做边界检查会被误判越界，
# 故这里显式白名单化 —— 只放行 images 目录，不放开整个运行目录。
EXTRA_ROOTS = (APP_DIR / "images",)


def _decode_path(raw):
    """URL 路径解码：把 %XX 转成原始字符。

    必须解码，否则中文文件名（账单截图如「202610-水费-…jpg」）无法命中磁盘文件。
    解码后仍由 serve_static 做边界检查，因此 %2e%2e%2f 这类编码过的穿越
    会在解码后被 normpath 折叠并被 _is_within 拦下。
    """
    try:
        return urllib.parse.unquote(raw, errors="strict")
    except (UnicodeDecodeError, ValueError):
        return raw


def serve_static(handler, path):
    # 路径规范化，防 ../ 跳出
    norm = os.path.normpath(_decode_path(path).lstrip("/"))
    # 用 abspath 而非 resolve()：保留软链结构，才能识别 site/images → images/ 的映射
    full = Path(os.path.abspath(ROOT / norm))
    # 边界检查基于「未解析软链」的路径 + 软链目标的白名单，二者取其一通过即可
    roots = [ROOT.resolve()] + [r.resolve() for r in EXTRA_ROOTS if r.exists()]
    if not any(_is_within(full, r) for r in roots):
        handler.send_error(404)
        return
    if not full.exists() or full.is_dir():
        handler.send_error(404)
        return
    # 软链目标还需单独校验：确保最终落在白名单内（防 site/images 软链被指到别处）
    real = full.resolve()
    if not any(_is_within(real, r) for r in roots):
        handler.send_error(404)
        return
    import mimetypes
    ctype = mimetypes.guess_type(str(full))[0] or "application/octet-stream"
    body = full.read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    if full.suffix in (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico"):
        handler.send_header("Cache-Control", "public, max-age=604800")
    elif full.suffix == ".js":
        handler.send_header("Cache-Control", "no-cache, must-revalidate")
    handler.end_headers()
    handler.wfile.write(body)


def set_session_cookie(handler, token):
    """写统一会话 Cookie（名字与主站一致，Path=/ 使两个 Tab 共用一份登录态）。"""
    handler.send_header("Set-Cookie",
                        f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={COOKIE_MAX_AGE}")


def clear_session_cookie_headers():
    """过期统一 Cookie 的 Set-Cookie 头（同时清掉历史 ul_token，避免残留生效）。"""
    out = [f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
           f"{COOKIE_NAME}=; Path={PUBLIC_PREFIX}/; HttpOnly; SameSite=Lax; Max-Age=0"]
    for n in LEGACY_COOKIE_NAMES:
        out.append(f"{n}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
    return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _read_form(self):
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            self.close_connection = True
            self.send_error(400, "invalid Content-Length")
            return {}
        # 负数会让 rfile.read(-1) 阻塞到 EOF，占住工作线程；
        # 超长时不消费 body 会导致请求走私（残留字节被当作下一个请求解析）
        if length < 0 or length > 65536:
            self.close_connection = True
            self.send_error(413, "Content-Length out of range")
            return {}
        raw = self.rfile.read(length) if length else b""
        try:
            return urllib.parse.parse_qs(raw.decode("utf-8"))
        except Exception:
            return {}

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_logout(self):
        """退出登录：删本地会话记录 + 清统一 Cookie，回统一登录页。

        主站 users.token 无法由本站直接改（不是一个库），但它在下一次
        /api/me 校验时仍是有效的 —— 所以这里至少要保证：
        ① 本地 api_tokens 里的历史会话被删除；② 浏览器 Cookie 被清掉。
        用户下次访问任何页面都会被网关判定未登录，效果等同退出。
        """
        cookie = self.headers.get("Cookie", "")
        for part in cookie.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            if k.strip() == COOKIE_NAME or k.strip() in LEGACY_COOKIE_NAMES:
                revoke_token(v.strip())
        self.send_response(302)
        self.send_header("Location", unified_auth.unified_login_url("/utility/"))
        self.send_header("Content-Length", "0")
        for h in clear_session_cookie_headers():
            self.send_header("Set-Cookie", h)
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?")[0]

        # 账单上传识别 / 手工录入（0.5.0，需登录；在 _read_form 之前处理，
        # 因为它们分别是 multipart 与 JSON body）
        if path == "/api/bills/upload":
            user = current_user(self.headers)
            if not user:
                self._json_err(unauth_error(self.headers), 401)
                return
            self._handle_bill_upload(user[0], user[1])
            return
        if path == "/api/bills":
            user = current_user(self.headers)
            if not user:
                self._json_err(unauth_error(self.headers), 401)
                return
            self._handle_bill_save(user[1])
            return
        # 保存前探测重复：该家庭当月该费种是否已有账单（0.5.3）
        if path == "/api/bills/check":
            user = current_user(self.headers)
            if not user:
                self._json_err(unauth_error(self.headers), 401)
                return
            self._handle_bill_check(user[1])
            return

        # 内部：清空凭据校验缓存（0.7.1）。主站吊销 Key 后 best-effort 调这里，
        # 让「购物 Tab 里删掉」也立刻在本站生效，而不是等 60s 正向缓存过期。
        # 只接受回环来源 + 共享密钥，且只做清缓存这一件无副作用的事。
        if path == "/api/internal/purge-apikey-cache":
            if not _internal_ok(self):
                self._json_err("forbidden", 403)
                return
            unified_auth.cache_clear()
            self._json({"ok": True, "purged": True})
            return

        # MCP API Key 管理（0.7.1）：薄代理到主站同名接口，本站不再读写本地表。
        # 必须在 _read_form / _handle_api_post 之前，body 还没被消费才能原样转发。
        if path in ("/api/apikeys", "/api/apikeys/delete"):
            user = current_user(self.headers)
            if not user:
                self._json_err(unauth_error(self.headers), 401)
                return
            self._proxy_to_shopping("POST", path, purge_on_write=(path == "/api/apikeys/delete"))
            return

        # MCP Streamable HTTP 端点（与前端共用 8089 端口，鉴权同 API）
        # 0.7.1：同时接受 /mcp（本站历史对外路径 /utility/mcp）与 /api/mcp
        # （与主站路径一致，客户端两站可共用同一套 URL 规则）。
        if path in ("/mcp", "/api/mcp"):
            self._handle_mcp()
            return

        # 用户管理 / 共享管理 API（需登录）
        # /api/mcp 已在上面按 MCP 端点处理（0.7.1 别名），不会掉进这里的
        # 「未知接口」兜底 —— 若将来调整顺序，务必保持 MCP 分支在前。
        if path.startswith("/api/"):
            user = current_user(self.headers)
            if not user:
                self._json_err(unauth_error(self.headers), 401)
                return
            self._handle_api_post(path, user[0], user[1])
            return

        if path not in ("/logout", "/login", "/register"):
            self.send_error(404)
            return

        # 0.7.0：本站不再有独立登录/注册。旧的 /login、/register 只保留一个
        # 「指路」动作（302 到统一登录页），避免浏览器书签/旧页面表单提交后
        # 拿到 404 或 200 空页那种莫名行为。
        if path in ("/login", "/register"):
            self._redirect(unified_auth.unified_login_url("/utility/"))
            return

        # /logout：清掉统一 Cookie 与会话（主站与本站共用购物车会话名）
        self._handle_logout()
        return

    # ---------------- 用户管理 / 家庭共享 API ----------------
    # 全部要求已登录（Cookie / Bearer / Basic 任一通道）。
    # 响应一律 JSON；失败用相应 HTTP 状态码，便于前端区分。

    def _json(self, obj, status=200):
        # MySQL 后端返回的 DATETIME 是 datetime 对象，SQLite 是字符串 ——
        # 直接用 json.dumps 会在 MySQL 下抛 TypeError（SQLite 环境测不出来）。
        # 这里统一兜底序列化，保证双后端行为一致。
        body = json.dumps(obj, ensure_ascii=False, default=_json_default).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_err(self, msg, status=400):
        self._json({"ok": False, "error": msg}, status)

    # ---------------- API Key 管理端点：薄代理到主站（0.7.1）----------------
    # 全站一套凭据后，`/api/apikeys*` 的真相在主站。这里只做转发，不落本地表，
    # 好处是「前端路径不动」「旧 8089 入口与单入口行为一致」「只有一处签发/吊销」。
    #
    # 唯一不走"原样"的地方：body 若是 form-urlencoded，先转成 JSON 再发 ——
    # 主站的同名接口只吃 JSON（前端历史上用表单发）。前端因此无需改动。

    def _proxy_to_shopping(self, method, path, purge_on_write=False):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        body = b""
        if method == "POST":
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len else 0
            except (TypeError, ValueError):
                self.close_connection = True
                self.send_error(400, "invalid Content-Length")
                return
            if length < 0 or length > 65536:
                self.close_connection = True
                self.send_error(413, "Content-Length out of range")
                return
            body = self.rfile.read(length) if length else b""
            if body and ctype == "application/x-www-form-urlencoded":
                try:
                    form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
                    body = json.dumps({k: (v[0] if v else "") for k, v in form.items()},
                                      ensure_ascii=False).encode("utf-8")
                except Exception:
                    pass

        fwd = {}
        for h in ("Cookie", "Authorization", "X-Internal-Token"):
            v = self.headers.get(h)
            if v:
                fwd[h] = v
        fwd["Accept"] = "application/json"
        if body:
            fwd["Content-Type"] = "application/json"

        status, rbody, rctype = unified_auth.proxy_json(method, path, fwd, body)
        if status == 0:
            # 主站不可达：明确 502，不要把「管理面暂时不可用」伪装成 401
            return self._json_err("主站暂时不可达，API Key 管理不可用，请稍后重试", 502)
        if purge_on_write and status == 200:
            # 吊销成功了：本进程的 60s 正向缓存必须立刻清掉，否则刚删的 Key
            # 还能在这里继续用最多一分钟 —— 那与「任一处吊销即时生效」矛盾。
            unified_auth.cache_clear()
        self.send_response(status)
        self.send_header("Content-Type", rctype or "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(rbody)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(rbody)

    # ---------------- MCP Streamable HTTP 端点 ----------------
    # 复用 scripts/mcp_server.py 的工具层（同一份工具声明与实现），
    # 鉴权复用 current_user 三通道。已认证用户名强制覆盖工具参数里的
    # user 字段（防止登录用户冒充他人），见 mcp_server.set_request_user。

    MCP_MAX_BODY = 1 << 20  # 1MB，JSON-RPC 消息足够大，防滥用

    def _mcp_202(self):
        # 全部为通知（无 id）→ 202 Accepted 无响应体（Streamable HTTP 规范）
        self.send_response(202)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_mcp(self):
        user = current_user(self.headers)
        if not user:
            self._json_err(unauth_error(self.headers), 401)
            return

        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            self.close_connection = True
            self._json_err("invalid Content-Length", 400)
            return
        if length < 0 or length > self.MCP_MAX_BODY:
            self.close_connection = True
            self._json_err("Content-Length out of range", 413)
            return
        raw = self.rfile.read(length) if length else b""

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            self._json({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": f"解析失败: {e}"}}, 400)
            return

        if not isinstance(payload, (dict, list)):
            self._json({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "无效请求"}},
                       400)
            return

        mcp_server.set_request_user(user[1])
        try:
            if isinstance(payload, list):
                # JSON-RPC batch（MCP Streamable HTTP 允许）
                responses = []
                for msg in payload:
                    if not isinstance(msg, dict):
                        continue
                    try:
                        r = mcp_server.handle(msg)
                    except Exception:
                        traceback.print_exc()
                        r = {"jsonrpc": "2.0", "id": msg.get("id"),
                             "error": {"code": -32603, "message": "内部错误"}}
                    if r is not None:
                        responses.append(r)
                if responses:
                    self._json(responses)
                else:
                    self._mcp_202()
            else:
                try:
                    r = mcp_server.handle(payload)
                except Exception:
                    traceback.print_exc()
                    r = {"jsonrpc": "2.0", "id": payload.get("id"),
                         "error": {"code": -32603, "message": "内部错误"}}
                if r is None:
                    self._mcp_202()
                else:
                    self._json(r)
        finally:
            mcp_server.set_request_user(None)

    def _handle_api_get(self, path, uid, username):
        import utility as U

        if path == "/api/me":
            row = unified_auth.unified_user_by_id(uid)
            user = ({"id": int(row["id"]), "username": row["username"],
                     "display_name": row.get("display_name") or row["username"]}
                    if row else {"id": uid, "username": username})
            self._json({"ok": True, "user": user})
            return

        if path == "/api/tokens":
            toks = list_api_tokens(uid)
            # 新注册的用户还没有 API Key。与其让设置页空着、逼用户猜要「重置」，
            # 首次访问时直接签发一把，并把明文随这次响应一并返回（仅此一次）。
            # 列表接口平时只回前缀，绝不回明文 —— 明文只在这一条路径上出现。
            plaintext = None
            if not toks:
                plaintext = reset_api_token(uid)
                toks = list_api_tokens(uid)
            self._json({"ok": True, "tokens": toks,
                        "one_time_plaintext": plaintext})
            return

        if path == "/api/apikeys":
            # MCP 长期 API Key 列表（0.7.1）：代理到主站，本地 mcp_apikeys 只留档。
            # 前端路径不变，旧 8089 入口与将来单入口行为一致。
            self._proxy_to_shopping("GET", path)
            return

        if path == "/api/families":
            try:
                fams = U.list_families(username)
            except SystemExit:
                fams = []
            # 标注当前用户对该家庭的可管理性（仅拥有者可增删成员）
            for f in fams:
                f["can_manage_members"] = (f.get("role") == "owner")
            self._json({"ok": True, "families": fams})
            return

        # /api/families/<id>/members
        m = re.match(r"^/api/families/(\d+)/members$", path)
        if m:
            try:
                rows = U.list_family_members(int(m.group(1)), username)
            except SystemExit:
                rows = []
            if not rows:
                self._json_err("家庭不存在或你不是该家庭成员", 404)
                return
            self._json({"ok": True, "members": rows})
            return

        if path == "/api/users":
            # 供共享时选择目标用户；只暴露用户名，不含任何凭据。
            # 0.7.0：用户清单来自统一身份映射表（shoppinglog.users 的镜像），
            # 本地历史 users 表只在映射表还没同步到时兜底。
            rows = unified_auth.list_unified_users(exclude_id=uid, active_only=True)
            self._json({"ok": True,
                        "users": [{"username": r["username"],
                                   "display_name": r.get("display_name") or r["username"]}
                                  for r in rows]})
            return

        self._json_err("未知接口", 404)

    # ---------------- 账单上传识别 / 手工录入（0.5.0） ----------------
    # 行业惯例：两步式 —— 先上传解析出「草稿」（不落库），人工核对后确认入库；
    # 确认入口 POST /api/bills 同时服务手工录入，复用 MCP 工具层做校验与 upsert。

    UPLOAD_MAX = 20 << 20  # 20MB
    IMAGE_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                  "webp": "image/webp", "gif": "image/gif"}

    def _read_raw(self, limit):
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            self.close_connection = True
            self._json_err("invalid Content-Length", 400)
            return None
        if length <= 0 or length > limit:
            self.close_connection = True
            self._json_err(f"请求体大小超出限制（> {limit // (1 << 20)}MB）", 413)
            return None
        return self.rfile.read(length)

    def _parse_multipart(self, body):
        """解析 multipart/form-data，返回 (fields, files)。

        用标准库 email 包解析：浏览器上传的二进制 part 无 CTE，
        get_payload(decode=True) 会原样返回字节（base64/QP 则自动解码）。
        """
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            return None, None
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode("latin-1") +
            b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
        fields, files = {}, []
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            filename = part.get_filename()
            if filename:
                files.append({"filename": filename, "data": payload})
            else:
                fields[name or ""] = payload.decode("utf-8", "replace").strip()
        return fields, files

    def _handle_bill_upload(self, uid, username):
        body = self._read_raw(self.UPLOAD_MAX)
        if body is None:
            return
        fields, files = self._parse_multipart(body)
        if fields is None:
            self._json_err("Content-Type 必须为 multipart/form-data", 400)
            return
        if not files:
            self._json_err("缺少文件字段", 400)
            return
        f = files[0]
        suffix = f["filename"].rsplit(".", 1)[-1].lower() \
            if "." in f["filename"] else ""
        safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_",
                      f["filename"]).strip() or "bill"
        dest_dir = Path(APP_DIR) / "images" / "uploads"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe}"
        dest.write_bytes(f["data"])
        image_rel = f"uploads/{dest.name}"
        print(f"[upload] user={username} file={dest.name} "
              f"size={len(f['data'])}", flush=True)

        draft = bill_parser.parse_bill_file(str(dest), f["filename"])
        if draft.get("message") == "__IMAGE__":
            # 图片：本地不做 OCR，尝试设置页配置的视觉模型（OpenAI 兼容）
            draft["message"] = "图片账单："
            row = None
            conn = get_conn()
            try:
                row = conn.execute(
                    "SELECT model_api_base, model_api_key, model_name "
                    "FROM user_settings WHERE user_id=?", (uid,)).fetchone()
            finally:
                conn.close()
            model_conf = dict(row) if row else {}
            if model_conf.get("model_api_base") and model_conf.get("model_api_key"):
                fields = bill_parser.parse_image_via_model(
                    str(dest), model_conf["model_api_base"],
                    model_conf["model_api_key"], model_conf.get("model_name"),
                    self.IMAGE_MIME.get(suffix, "image/png"))
                if fields:
                    btype = fields.pop("bill_type", None) or fields.pop("type", None)
                    draft["bill"] = fields
                    draft["bill_type"] = btype if btype in (
                        "water", "electric", "gas") else None
                    core = fields.get("month") and fields.get("usage") is not None \
                        and fields.get("amount") is not None
                    draft["parse_ok"] = bool(core and btype)
                    draft["confidence"] = "medium"
                    draft["message"] = ("模型识别完成，请核对后保存" if draft["parse_ok"]
                                        else "模型已识别部分字段，请补全后保存")
                else:
                    draft["message"] = ("模型识别失败，请手工填写后保存"
                                        "（附件已保存，可对照填写）")
            else:
                draft["message"] = ("图片暂不能本地识别：可在「设置 → 模型 API」配置视觉"
                                    "模型后自动识别，或对照图片手工填写（附件已保存）")

        self._json({"ok": True, "file": image_rel, "draft": draft})

    def _handle_bill_check(self, username):
        """探测该家庭当月该费种是否已有账单（0.5.3，供前端保存前确认）"""
        body = self._read_raw(8192)
        if body is None:
            return
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            self._json_err(f"JSON 解析失败: {e}", 400)
            return
        if not isinstance(data, dict):
            self._json_err("请求体必须是 JSON 对象", 400)
            return
        family = (data.get("family") or "").strip()
        month = (data.get("month") or "").strip()
        btype = (data.get("type") or "").strip()
        if not (family and month and btype):
            self._json_err("缺少 family / month / type")
            return
        import utility as U
        row = U.get_existing_bill(family, month, btype, username)
        if row is None:
            self._json({"ok": True, "exists": False})
            return
        self._json({"ok": True, "exists": True, "existing": {
            "id": row.get("id"), "type": row.get("type"),
            "family": row.get("family"), "month": row.get("month"),
            "usage": row.get("usage"), "amount": row.get("amount"),
            "created_at": str(row.get("created_at") or ""),
        }})

    def _handle_bill_save(self, username):
        """确认入库：JSON body（add_bill 兼容字段）→ 复用 MCP 工具层校验 + upsert

        0.5.3 起不再静默 upsert：保存前先探测该家庭当月该费种是否已有账单，
        命中且未带 confirm_overwrite 时返回 409 + 既有记录摘要，由前端请用户
        确认「覆盖 / 合并 / 取消」后再重新提交。覆盖语义：
          confirm_overwrite + replace=true  → 整单覆盖（未传字段置 NULL）
          confirm_overwrite（无 replace）   → 合并保存（未传字段保留旧值）
        """
        body = self._read_raw(256 * 1024)
        if body is None:
            return
        try:
            args = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            self._json_err(f"JSON 解析失败: {e}", 400)
            return
        if not isinstance(args, dict):
            self._json_err("请求体必须是 JSON 对象", 400)
            return
        args.pop("user", None)  # 网页通道一律以已登录用户入库，防冒充

        # 重复探测：命中则先请用户确认，不直接覆盖
        family = str(args.get("family") or "").strip()
        month = str(args.get("month") or "").strip()
        btype = str(args.get("type") or "").strip()
        if family and month and btype and not args.get("confirm_overwrite"):
            import utility as U
            row = U.get_existing_bill(family, month, btype, username)
            if row is not None:
                tlabel = {"water": "水费", "electric": "电费", "gas": "燃气费"}.get(
                    btype, btype)
                self._json({
                    "ok": False,
                    "duplicate": True,
                    "error": (f"该家庭 {month} 已有一条{tlabel}账单"
                              f"（金额 {row.get('amount') if row.get('amount') is not None else '未知'}），"
                              f"请确认是否覆盖"),
                    "existing": {
                        "id": row.get("id"), "type": row.get("type"),
                        "family": row.get("family"), "month": row.get("month"),
                        "usage": row.get("usage"), "amount": row.get("amount"),
                        "created_at": str(row.get("created_at") or ""),
                    },
                }, 409)
                return
        args.pop("confirm_overwrite", None)

        mcp_server.set_request_user(username)
        try:
            result = mcp_server.tool_add_bill(args)
        finally:
            mcp_server.set_request_user(None)
        text = result["content"][0]["text"] if result.get("content") else ""
        if result.get("isError"):
            self._json_err(text or "录入失败", 400)
            return
        saved = None
        try:
            saved = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            pass
        self._json({"ok": True, "message": "已保存", "bill": saved})

    def _handle_api_post(self, path, uid, username):
        import utility as U

        # 新建家庭（JSON {name}；网页上传流程里「新建家庭」也用这个接口）
        if path == "/api/families":
            body = self._read_raw(8192)
            if body is None:
                return
            try:
                data = json.loads(body.decode("utf-8"))
                name = (data.get("name") or "").strip()
            except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
                name = ""
            if not name:
                self._json_err("缺少家庭名 name")
                return
            try:
                result = U.add_family(name, username)
            except SystemExit:
                self._json_err(f"家庭「{name}」已存在或名称不合法", 400)
                return
            created = result[1] if isinstance(result, (list, tuple)) else None
            if not created:
                self._json_err(f"家庭「{name}」已存在", 400)
                return
            self._json({"ok": True, "family": name})
            return

        form = self._read_form()

        def field(k):
            return (form.get(k) or [""])[0].strip()

        if path == "/api/tokens/reset":
            token = reset_api_token(uid)
            # 明文只在此次响应中返回，之后页面只显示前缀
            self._json({"ok": True, "token": token,
                        "note": "请立即复制保存，之后无法再查看完整值"})
            return

        # /api/apikeys 与 /api/apikeys/delete 已在 do_POST 入口代理到主站（0.7.1），
        # 这里保留不可达时的兜底提示，避免有人把代理提前 return 掉后静默走本地表。
        if path in ("/api/apikeys", "/api/apikeys/delete"):
            self._json_err("API Key 由主站统一管理，请先在主站登录后操作", 502)
            return

        if path == "/api/password":
            # 0.7.0：改密转发给 ShoppingLog（唯一认证源）。成功后主站会轮换会话
            # token，这里用新 token 重新种统一 Cookie，用户改完密码不必再登一次；
            # 拿不到新 token（例如主站不可达）时退化为清 Cookie 强制重登。
            ok, msg, new_token = change_password(username, field("old"), field("new"))
            if not ok:
                self._json_err(msg, 400)
                return
            body = json.dumps({"ok": True, "message": msg},
                              ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if new_token:
                set_session_cookie(self, new_token)
            else:
                self.send_header("Set-Cookie",
                                 f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
            self.end_headers()
            self.wfile.write(body)
            return

        m = re.match(r"^/api/families/(\d+)/members$", path)
        if m:
            target = field("username")
            if not target:
                self._json_err("缺少 username")
                return
            try:
                ok, msg = U.share_family(int(m.group(1)), target, username)
            except SystemExit:
                ok, msg = False, "无权操作"
            if not ok:
                self._json_err(msg, 400)
                return
            self._json({"ok": True, "message": msg})
            return

        m = re.match(r"^/api/families/(\d+)/members/remove$", path)
        if m:
            target = field("username")
            if not target:
                self._json_err("缺少 username")
                return
            try:
                ok, msg = U.unshare_family(int(m.group(1)), target, username)
            except SystemExit:
                ok, msg = False, "无权操作"
            if not ok:
                self._json_err(msg, 400)
                return
            self._json({"ok": True, "message": msg})
            return

        self._json_err("未知接口", 404)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/mcp", "/api/mcp"):
            # MCP 只支持 POST（SSE 流式响应暂不提供）
            self.send_response(405)
            self.send_header("Allow", "POST")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/login", "/login.html", "/register", "/register.html"):
            # 统一入口后本站没有独立登录/注册页：一律指到 ShoppingLog 的 /login.html
            self._redirect(unified_auth.unified_login_url("/utility/"))
            return
        if path in ("/logout", "/logout.html"):
            self._handle_logout()
            return
        user = current_user(self.headers)
        if user:
            uid, username = user
            if path == "/data.js":
                send_data_js(self, uid, username)
                return
            if path.startswith("/api/"):
                self._handle_api_get(path, uid, username)
                return
            serve_static(self, path if path != "/" else "/index.html")
            return
        # 未登录：API 一律 401 JSON；脚本/数据类 401；页面类回登录页
        if path.startswith("/api/"):
            self._json_err(unauth_error(self.headers), 401)
            return
        if path.endswith((".js", ".json", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css")):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="UtilityLog Private"')
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            # 0.7.0：不再有本站登录页，302 到统一登录页（带 next 回跳）
            send_login_page(self, public_path(path))


class UtilityHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer 的 accept 队列默认只有 5，
    多用户同时打开看板（每页多个 /data.js + 图片请求）会触发内核 RST 重置连接。
    提到 128 后实测 80 并发全部成功。"""

    request_queue_size = 128
    daemon_threads = True


if __name__ == "__main__":
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    ensure_auth_tables()
    # 端口可用 UL_AUTH_PORT 覆盖（跨平台部署常见：Windows/服务器上 8099 可能被占用）
    port = int(os.environ.get("UL_AUTH_PORT") or 8099)
    server = UtilityHTTPServer(("127.0.0.1", port), Handler)
    # 版本号单一来源：scripts/utility.py 的 __version__（0.5.2 起，避免多处各写各的）
    print(f"UtilityLog auth gateway ({__version__}, backend={db_backend.get_backend()}) "
          f"listening on 127.0.0.1:{port}", flush=True)
    server.serve_forever()
