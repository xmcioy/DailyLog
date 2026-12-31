#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一认证基础件（0.8.0）

合并前同一套逻辑存在两份实现：

======  ==================================  ==============================
能力    scripts/server.py                   utility/auth_server.py + utility.py
======  ==================================  ==============================
密码    hash_password / verify_password    utility.py 里的同名函数
Cookie  COOKIE_NAME / Set-Cookie 拼接       COOKIE_NAME / set_session_cookie
请求解  cookie_from_request / bearer_...    current_user 内部各写一遍
内部通  _internal_guard（回环+密钥）        _internal_ok（回环+密钥）
======  ==================================  ==============================

两份实现的细节已经漂移过（Cookie 属性、302 是否带 Content-Length 等），
本模块把它们固定成一份，**行为与 0.7.2 线上完全一致**：

* 密码哈希产物 3 段 ``pbkdf2_sha256$salt$hash``（120000 次迭代）
* 校验兼容 4 段 ``pbkdf2_sha256$iters$salt$hash``（UtilityLog 老账号），
  iters 上限 200 万，防止畸形哈希把 CPU 打满
* 会话 Cookie 名 ``shopping_token``、``Path=/``（两个 Tab 共用一份登录态）
* 旧 ``ul_token`` 只作为「需要清理的历史 Cookie」保留，不再参与鉴权
"""

import hashlib
import hmac
import re
import secrets
import uuid

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
# DailyLog 统一会话 Cookie（0.9.0 起）。
# 历史名只用于读取过渡与清理，不再新签发：
#   shopping_token 0.8.x 及以前的购物/水电费共用名
#   ul_token       0.6.x 及以前 UtilityLog 自己的会话名
COOKIE_NAME = "dailylog_token"
LEGACY_COOKIE_NAMES = ("shopping_token", "ul_token")
COOKIE_MAX_AGE = 15552000   # 180 天
TOKEN_BYTES = 32
SESSION_LIFE = 15552000     # 与 COOKIE_MAX_AGE 对齐（本地会话记录的有效期）

PBKDF2_ALGO = "pbkdf2_sha256"
PBKDF2_ITERS = 120_000
PBKDF2_MAX_ITERS = 2_000_000   # 上限：畸形的 4 段哈希不许把 CPU 拖死

LOOPBACK_ADDRS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


# --------------------------------------------------------------------------
# 密码哈希
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """生成密码哈希：``pbkdf2_sha256$salt$hash``（3 段，120000 次迭代）。"""
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERS)
    return f"{PBKDF2_ALGO}${salt}${h.hex()}"


def verify_password(password_hash: str, password: str) -> bool:
    """校验 PBKDF2 哈希，兼容两种历史格式。

    * 3 段（本仓库 hash_password 产物）：``pbkdf2_sha256$salt$hash``，迭代 120000
    * 4 段（UtilityLog 老账号）：``pbkdf2_sha256$iters$salt$hash``

    两种格式都必须能登录，否则历史 utility 账号在合并后的登录页会被判为密码错误。
    """
    if not password_hash or password is None:
        return False
    try:
        parts = password_hash.split("$")
        if not parts or parts[0] != PBKDF2_ALGO:
            return False
        if len(parts) == 3:
            _, salt, hx = parts
            iters = PBKDF2_ITERS
        elif len(parts) == 4:
            _, iters_s, salt, hx = parts
            iters = int(iters_s)
            if iters <= 0 or iters > PBKDF2_MAX_ITERS:
                return False
        else:
            return False
        h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), iters)
        return hmac.compare_digest(h.hex(), hx)
    except Exception:
        return False


def check_password_strength(pw, min_len=8, max_len=128):
    """密码复杂度校验（返回错误文案；通过返回 None）。策略与主站一致。"""
    if not isinstance(pw, str):
        return "密码格式错误"
    if len(pw) < min_len:
        return f"密码至少 {min_len} 位"
    if len(pw) > max_len:
        return f"密码最多 {max_len} 位"
    kinds = 0
    if re.search(r"[A-Za-z]", pw):
        kinds += 1
    if re.search(r"\d", pw):
        kinds += 1
    if re.search(r"[^A-Za-z0-9]", pw):
        kinds += 1
    if kinds < 2:
        return "密码需包含字母、数字、符号中的至少两类"
    if len(set(pw)) == 1:
        return "密码不能为重复字符"
    return None


# --------------------------------------------------------------------------
# 会话 token / API Key
# --------------------------------------------------------------------------
def new_session_token() -> str:
    """网页会话 token（登录即轮换，写 user_users.token）。"""
    return secrets.token_hex(TOKEN_BYTES)


def new_apikey() -> str:
    """长期 API Key。

    格式保持 0.7.x 不变（``secrets.token_hex(32)`` → 64 位十六进制），
    因为它是已经发出去、写在用户 MCP 配置里的长期凭据，换格式没有收益只有风险。
    UUID4 版本见 :func:`new_uuid4_apikey`。
    """
    return secrets.token_hex(TOKEN_BYTES)


def new_uuid4_apikey() -> str:
    """UUID4 形式的 MCP API Key。

    与 0.7.x 线上已有 Key 的格式**完全一致**：``str(uuid.uuid4())``（带连字符的 36 字符）。
    换格式等于让新旧 Key 长得不一样，排障时徒增困惑，没有任何收益。
    """
    return str(uuid.uuid4())


def mask_key(key, keep=4):
    """凭据打码（日志 / API 回显用）。"""
    if not key:
        return ""
    s = str(key)
    if len(s) <= keep * 2:
        return "*" * len(s)
    return s[:keep] + "*" * (len(s) - keep * 2) + s[-keep:]


# --------------------------------------------------------------------------
# Cookie
# --------------------------------------------------------------------------
def session_cookie(token, max_age=COOKIE_MAX_AGE, path="/") -> str:
    """Set-Cookie 值（统一属性：Path=/; HttpOnly; SameSite=Lax）。"""
    return f"{COOKIE_NAME}={token}; Path={path}; HttpOnly; SameSite=Lax; Max-Age={max_age}"


def clear_session_cookie_headers(prefix="/utility") -> list:
    """过期统一 Cookie 的 Set-Cookie 头列表。

    同时清掉历史 ``ul_token``（以及曾经写在子路径下的同名 Cookie），
    否则老浏览器里残留的 ul_token 会让人误以为「还在登录状态」。
    """
    out = [f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0",
           f"{COOKIE_NAME}=; Path={prefix}/; HttpOnly; SameSite=Lax; Max-Age=0"]
    for n in LEGACY_COOKIE_NAMES:
        out.append(f"{n}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
    return out


# --------------------------------------------------------------------------
# 请求解析
# --------------------------------------------------------------------------
def _header(handler, name):
    """兼容 Handler / headers dict 两种入参。"""
    headers = getattr(handler, "headers", handler)
    try:
        return headers.get(name) or ""
    except Exception:
        return ""


def bearer_from_request(handler):
    """只取 ``Authorization: Bearer`` 的值（MCP / CLI / skill 通道）。"""
    auth = _header(handler, "Authorization")
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    return None


def cookie_from_request(handler, name=COOKIE_NAME):
    """只取网页会话 Cookie 的值（浏览器通道）。"""
    cookies = _header(handler, "Cookie")
    m = re.search(rf"{re.escape(name)}=([^;]+)", cookies)
    return m.group(1) if m else None


def token_from_request(handler):
    """Bearer 优先、再看 Cookie（REST 脚本既可以用登录 token，也可以用 apikey）。"""
    return bearer_from_request(handler) or cookie_from_request(handler)


def basic_auth_from_request(handler):
    """解析 ``Authorization: Basic``，返回 (user, pass) 或 None。

    UtilityLog 历史上支持用「用户名+API Key」走 Basic 调用 CLI 接口，
    0.7.0 统一凭据后仍保留这个通道（口令即主站 apikey）。
    """
    import base64
    auth = _header(handler, "Authorization")
    if not auth.lower().startswith("basic "):
        return None
    try:
        raw = base64.b64decode(auth.split(" ", 1)[1].strip()).decode("utf-8", "replace")
    except Exception:
        return None
    if ":" not in raw:
        return None
    user, _, pwd = raw.partition(":")
    return user, pwd


# --------------------------------------------------------------------------
# 内部通道（回环 + 共享密钥）
# --------------------------------------------------------------------------
def is_loopback(remote_addr) -> bool:
    return (remote_addr or "") in LOOPBACK_ADDRS


def internal_guard(handler, expected_token):
    """内部通道三重防线：回环来源 + 通道已配置 + 常量时间比对密钥。

    返回 ``None`` 表示放行；否则返回拒绝原因（调用方决定回 403 还是布尔）：

    * ``"forbidden"`` 来源不是回环，或密钥不匹配
    * ``"disabled"``  对端没配置共享密钥（通道整体关闭）

    只做判定、不写响应——两侧的 403 文案各自不同（主站返回 JSON，网关返回
    bool 让上层拼自己的文案），公共层不替调用方决定错误体。
    """
    remote = getattr(handler, "client_address", None) or ("",)
    if not is_loopback(remote[0] if remote else ""):
        return "forbidden"
    expect = expected_token() if callable(expected_token) else expected_token
    if not expect:
        return "disabled"
    got = _header(handler, "X-Internal-Token") or ""
    if not hmac.compare_digest(got, str(expect)):
        return "forbidden"
    return None
