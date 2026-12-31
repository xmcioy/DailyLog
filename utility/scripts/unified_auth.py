#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UtilityLog 统一用户体系桥接层（0.7.0 monorepo 单入口）

背景
----
0.7.0 起 ShoppingLog 与 UtilityLog 合并为一个站点（单域名 + 顶部双 Tab），
**唯一用户源是 ShoppingLog 的 users 表**（MySQL ``shoppinglog.users``）。
UtilityLog 不再持有登录凭据，也不再提供注册/登录页面。

为什么走 HTTP 而不是跨库 JOIN
-----------------------------
运行时账号 ``ul_app`` 只有 ``utilitylog.*`` 权限，读不到 ``shoppinglog.users``；
为了统一认证去要 ``shoppinglog`` 的库权限，等于把两个子系统的数据边界打通，
风险远大于收益。两个进程本来就跑在同一台机器的回环地址上（8787 / 8099），
所以把「校验身份」委托给 ShoppingLog 自己完成，它查自己的 users 表：

* 会话 token：``GET {base}/api/me`` + ``Cookie: dailylog_token=<token>``
* 用户名密码（Basic 兼容通道）：``POST {base}/api/auth/verify-password``，
  仅接受回环地址 + 共享密钥 ``X-Internal-Token``

身份映射
--------
业务层（families / bills / family_members 的 ``user_id``）需要一个稳定的
整数 id。本模块在每次认证成功时把 ``(统一 id, username)`` 写进本地
``unified_users`` 映射表（幂等 upsert），因此**不需要**任何跨库读权限，
也不依赖迁移脚本是否已经跑过；迁移脚本负责把历史数据的 id 一次性对齐。

缓存
----
每个请求都打一次本机 HTTP 是可以接受的，但没必要：正向结果缓存 60s，
负向结果缓存 10s。日志里不会出现 token 明文。
"""

import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import db_backend

# ---------------------------------------------------------------- 配置

# 用户体系进程（dailylog-auth）地址；8787 是业务进程（dailylog-shop），不再直连它
DEFAULT_SHOPPING_BASE = "http://127.0.0.1:8786"
TIMEOUT = 5.0
POSITIVE_TTL = 60.0     # 认证成功缓存（秒）
NEGATIVE_TTL = 10.0     # 认证失败缓存（秒）

# 认证通道被 ShoppingLog 拒绝时的提示（与 auth_server 的 401 文案共用口径）
ERR_AUTH_SOURCE = "登录态由 ShoppingLog 统一提供，请访问 /login.html 重新登录"


def _auth_config_path():
    p = os.environ.get("DAILYLOG_UTIL_AUTH_CONFIG") or os.environ.get("UL_AUTH_CONFIG")
    if p:
        return Path(p)
    return db_backend.resolve_app_dir() / "auth_config.json"


def _auth_config():
    try:
        raw = json.loads(_auth_config_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def shopping_base():
    """ShoppingLog API 根地址（便于本地临时端口验证时覆盖）。

    配置文件有两种历史写法：嵌套 ``shoplog.base``（unified_auth 原生）与顶层
    ``auth_base``（deploy.sh 早期 write_auth_config 写的）。两种都认，避免部署
    脚本与运行时读法不一致导致「配了却读不到」。
    """
    v = (os.environ.get("DAILYLOG_AUTH_BASE") or os.environ.get("UL_SHOPLOG_AUTH_BASE") or "").strip()
    if v:
        return v.rstrip("/")
    raw = _auth_config()
    cfg = raw.get("shoplog") or {}
    v = str(cfg.get("base") or raw.get("auth_base") or "").strip()
    return (v or DEFAULT_SHOPPING_BASE).rstrip("/")


def internal_token():
    """回环互通共享密钥（两边配置文件都填同一个值；未配置则禁用该通道）。

    同样兼容嵌套 ``shoplog.internal_token`` 与顶层 ``internal_token``。
    """
    v = (os.environ.get("DAILYLOG_INTERNAL_TOKEN") or os.environ.get("UL_INTERNAL_AUTH_TOKEN") or "").strip()
    if v:
        return v
    raw = _auth_config()
    cfg = raw.get("shoplog") or {}
    return str(cfg.get("internal_token") or raw.get("internal_token") or "").strip()


def unified_login_url(next_path="/utility/"):
    """统一登录页地址（ShoppingLog 的 /login.html）。"""
    import urllib.parse as _up
    nxt = next_path or "/utility/"
    return "/login.html?next=" + _up.quote(nxt, safe="")


# ---------------------------------------------------------------- HTTP

def _warn_once(key, msg):
    """同类告警在进程内只打一次，避免 ShoppingLog 短暂不可用时刷爆日志。"""
    with _lock:
        if key in _warned:
            return
        _warned.add(key)
    try:
        print(f"[unified_auth] {msg}", file=sys.stderr, flush=True)
    except Exception:
        pass


_warned = set()


def _request_json(url, method="GET", headers=None, payload=None, timeout=TIMEOUT):
    """返回 (status, obj)；网络异常返回 (0, None)。"""
    body = None
    hdrs = {"Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:  # 连接被拒 / 超时
        _warn_once("conn:" + url, f"调用 ShoppingLog 认证接口失败({url}): {e}")
        return 0, None


def proxy_json(method, path, headers=None, body=b"", timeout=TIMEOUT):
    """把请求转发到主站同名路径，返回 (status, raw_body, content_type)。

    用于 API Key 管理这类「主站才是真相、本站只做门面」的端点：不解析、不改写
    响应体，状态码与 body 原样交给前端。网络失败返回 (0, b"", "")，由调用方决定
    是 502 还是别的状态 —— 绝不能伪装成 401，那会让用户以为 Key 失效。
    """
    import http.client
    import urllib.parse as _up

    u = _up.urlparse(shopping_base())
    if u.scheme not in ("http", "https"):
        return 0, b"", ""
    port = u.port or (443 if u.scheme == "https" else 80)
    conn_cls = (http.client.HTTPSConnection if u.scheme == "https"
                else http.client.HTTPConnection)
    prefix = u.path.rstrip("/")
    target = prefix + path
    conn = None
    try:
        conn = conn_cls(u.hostname or "127.0.0.1", port, timeout=timeout)
        conn.request(method, target, body=body or None, headers=dict(headers or {}))
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, raw, resp.getheader("Content-Type") or ""
    except Exception as e:
        _warn_once("proxy:" + target, f"转发到主站失败({target}): {e}")
        return 0, b"", ""
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _norm_user(obj):
    """把 ShoppingLog 返回的用户信息收敛成本模块的统一结构。"""
    if not isinstance(obj, dict):
        return None
    uid = obj.get("id")
    name = obj.get("username")
    if uid is None or not name:
        return None
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None
    return {
        "id": uid,
        "username": str(name),
        "display_name": obj.get("display_name") or str(name),
        "is_active": int(obj.get("is_active", 1) or 0) or 1,
    }


# ---------------------------------------------------------------- 缓存

_lock = threading.Lock()
_cache = {}     # key -> (expire_ts, value)


def _cache_get(key):
    now = time.time()
    with _lock:
        item = _cache.get(key)
        if not item:
            return False, None
        exp, val = item
        if exp < now:
            _cache.pop(key, None)
            return False, None
        return True, val


def _cache_put(key, value, ttl):
    with _lock:
        if len(_cache) > 2048:      # 简单防膨胀
            _cache.clear()
        _cache[key] = (time.time() + ttl, value)


def cache_clear():
    """测试用：清空缓存（换账号/临时端口验证时必须清）。"""
    with _lock:
        _cache.clear()


# ---------------------------------------------------------------- 身份校验

def verify_session(token):
    """校验会话 token（ShoppingLog 签发），返回统一用户 dict 或 None。"""
    if not token:
        return None
    key = "tok:" + token
    hit, val = _cache_get(key)
    if hit:
        return val
    status, obj = _request_json(
        shopping_base() + "/api/me",
        headers={"Cookie": f"dailylog_token={token}"},
    )
    if status == 200:
        user = _norm_user(obj if isinstance(obj, dict) else None)
        if user:
            remember(user)
            _cache_put(key, user, POSITIVE_TTL)
            return user
        _cache_put(key, None, NEGATIVE_TTL)
        return None
    if status == 0:
        # ShoppingLog 不可达：不缓存，让下一次请求立即重试
        return None
    _cache_put(key, None, NEGATIVE_TTL)
    return None


def verify_password(username, password):
    """校验用户名密码（Basic 兼容通道），返回统一用户 dict 或 None。"""
    if not username or password is None:
        return None
    sec = internal_token()
    if not sec:
        _warn_once(
            "no-internal-token",
            "未配置 shoplog.internal_token / UL_INTERNAL_AUTH_TOKEN，"
            "Basic 认证通道已禁用（Cookie / Bearer 通道不受影响）",
        )
        return None
    status, obj = _request_json(
        shopping_base() + "/api/auth/verify-password",
        method="POST",
        headers={"X-Internal-Token": sec},
        payload={"username": username, "password": password},
    )
    if status != 200 or not isinstance(obj, dict):
        return None
    user = _norm_user(obj.get("user"))
    if user:
        remember(user)
    return user


def verify_apikey(api_key):
    """校验长期 API Key（scope=api / MCP Key），返回统一用户 dict 或 None。

    0.7.1 起全站只有一套 MCP / CLI 长期凭据：主站 ``mcp_apikeys`` 是唯一真相，
    本进程的 ``mcp_apikeys`` / ``api_tokens(scope='api')`` 不再参与鉴权，只留档。
    正向缓存 60s、负向 10s，避免每个 MCP 请求都回环一次。

    缓存键用 key 的 sha256 摘要而非明文：内存里不留凭据本身，抓内存快照也无法
    直接拿到可用的 Key。
    """
    if not api_key:
        return None
    sec = internal_token()
    if not sec:
        _warn_once(
            "no-internal-token-apikey",
            "未配置 shoplog.internal_token / UL_INTERNAL_AUTH_TOKEN，"
            "Bearer(API Key) 通道已禁用（主站签发的 Key 无法校验）",
        )
        return None
    key = "ak:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    hit, val = _cache_get(key)
    if hit:
        return val
    status, obj = _request_json(
        shopping_base() + "/api/auth/verify-apikey",
        method="POST",
        headers={"X-Internal-Token": sec},
        payload={"api_key": api_key},
    )
    if status == 200 and isinstance(obj, dict):
        user = _norm_user(obj.get("user"))
        if user:
            remember(user)
            _cache_put(key, user, POSITIVE_TTL)
            return user
        _cache_put(key, None, NEGATIVE_TTL)
        return None
    if status == 0:
        # 主站不可达：不缓存，让下一次请求立即重试（否则一次抖动会封 10 秒）
        return None
    if status == 403:
        _warn_once(
            "internal-token-mismatch",
            "主站拒绝内部通道（403）：internal_token 两边不一致，API Key 校验全部失败",
        )
    _cache_put(key, None, NEGATIVE_TTL)
    return None


def change_password(username, old_password, new_password):
    """改密委托 ShoppingLog（唯一认证源），返回 (ok, message, new_token)。

    统一后 UtilityLog 的 users 表不是认证源，自己 UPDATE 密码等于改了一个
    没人读的字段——用户会以为改成功了却登不进去。因此这里必须回环调用主站，
    并沿用主站的密码强度与轮换策略；成功后本次调用方负责重新种 Cookie。
    """
    if not username:
        return False, "未登录", None
    sec = internal_token()
    if not sec:
        return False, "统一改密通道未配置（缺少 internal_token），请联系管理员", None
    status, obj = _request_json(
        shopping_base() + "/api/auth/change-password",
        method="POST",
        headers={"X-Internal-Token": sec},
        payload={"username": username, "old_password": old_password,
                 "new_password": new_password},
    )
    obj = obj if isinstance(obj, dict) else {}
    if status == 200 and obj.get("ok"):
        # 旧会话 token 已被主站轮换，缓存里的旧身份必须失效
        cache_clear()
        return True, "密码已修改，请重新登录", obj.get("token")
    msg = obj.get("error") or ""
    if status == 0:
        msg = "无法连接统一认证服务，请稍后再试"
    elif not msg:
        msg = "修改密码失败"
    return False, msg, None



# ---------------------------------------------------------------- 映射表

def remember(user):
    """把统一身份写入本地映射表（幂等；失败不影响认证结果）。"""
    if not user:
        return
    try:
        conn = db_backend.get_conn()
    except Exception:
        return
    try:
        _upsert(conn, user)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _upsert(conn, user):
    uid = int(user["id"])
    name = str(user["username"])
    disp = user.get("display_name") or name
    active = int(user.get("is_active", 1) or 0) or 1
    row = conn.execute("SELECT id FROM util_unified_users WHERE id=?", (uid,)).fetchone()
    if row is None:
        try:
            conn.execute(
                "INSERT INTO util_unified_users(id, username, display_name, is_active) VALUES (?,?,?,?)",
                (uid, name, disp, active),
            )
        except Exception:
            # 可能是 username 已被别的 id 占用（迁移前的历史映射），退化为更新
            conn.execute(
                "UPDATE util_unified_users SET display_name=?, is_active=? WHERE username=?",
                (disp, active, name),
            )
        return
    # 同一 username 若历史映射到别的 id，以 ShoppingLog 为准对齐
    conn.execute("DELETE FROM util_unified_users WHERE username=? AND id<>?", (name, uid))
    conn.execute(
        "UPDATE util_unified_users SET username=?, display_name=?, is_active=? WHERE id=?",
        (name, disp, active, uid),
    )


def unified_user_by_name(username):
    """按用户名取统一身份（先查映射表，再退回历史 users 表）。"""
    if not username:
        return None
    conn = db_backend.get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, display_name, is_active FROM util_unified_users WHERE username=?",
            (username,),
        ).fetchone()
        if row is not None:
            return dict(row)
        # 兜底：映射表还没被懒同步命中（例如迁移脚本尚未执行的历史账号）
        row = conn.execute(
            "SELECT id, username, display_name, is_active FROM user_users WHERE username=?",
            (username,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def unified_user_by_id(uid):
    if uid is None:
        return None
    conn = db_backend.get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, display_name, is_active FROM util_unified_users WHERE id=?",
            (int(uid),),
        ).fetchone()
        if row is not None:
            return dict(row)
        row = conn.execute(
            "SELECT id, username, display_name, is_active FROM user_users WHERE id=?",
            (int(uid),),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def list_unified_users(exclude_id=None, active_only=True):
    """统一用户清单（前端「共享给谁」用）。映射表为空时退回历史 users 表。"""
    conn = db_backend.get_conn()
    try:
        rows = conn.execute(
            "SELECT id, username, display_name, is_active FROM util_unified_users ORDER BY id"
        ).fetchall()
        if not rows:
            rows = conn.execute(
                "SELECT id, username, display_name, is_active FROM user_users ORDER BY id"
            ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        if active_only and not int(d.get("is_active") or 0):
            continue
        if exclude_id is not None and int(d["id"]) == int(exclude_id):
            continue
        d["display_name"] = d.get("display_name") or d.get("username")
        out.append(d)
    return out


def ensure_mapping_table(conn=None):
    """建映射表（幂等）。auth_server 启动时调用，迁移脚本也复用。"""
    own = conn is None
    if own:
        conn = db_backend.get_conn()
    try:
        if db_backend.get_backend() == "mysql":
            # 业务账号按前缀最小授权只有 DML，没有 CREATE；建表由管理凭据的
            # 迁移脚本负责。这里先探测存在性，避免每次启动都刷一条 1142。
            try:
                conn.execute("SELECT 1 FROM util_unified_users LIMIT 1").fetchone()
                return
            except Exception:
                pass
            conn.execute(
                "CREATE TABLE IF NOT EXISTS util_unified_users ("
                " id BIGINT NOT NULL,"
                " username VARCHAR(64) NOT NULL,"
                " display_name VARCHAR(128),"
                " is_active TINYINT NOT NULL DEFAULT 1,"
                " synced_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
                " PRIMARY KEY (id), UNIQUE KEY uq_unified_users_username (username)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
            )
        else:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS util_unified_users ("
                " id INTEGER PRIMARY KEY,"
                " username TEXT NOT NULL UNIQUE,"
                " display_name TEXT,"
                " is_active INTEGER NOT NULL DEFAULT 1,"
                " synced_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))"
                ")"
            )
        if own:
            conn.commit()
    finally:
        if own:
            conn.close()
