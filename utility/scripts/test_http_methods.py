#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP 方法级响应回归测试（0.8.2）

背景：两个子系统的 Handler 长期只实现了 GET / HEAD / POST，
``BaseHTTPRequestHandler`` 对未实现的方法（OPTIONS / PUT / DELETE /
PATCH / TRACE）直接回 ``501 Not Implemented``。CDN 预取、浏览器预连接、
监控探活都会发 OPTIONS，用户侧表现为「点页面莫名其妙 501」。

本测试起两个真实服务（独立临时目录、SQLite 后端，不碰生产库与生产 MySQL），
逐个方法探测，断言：
  · OPTIONS -> 204 且 Allow 头给出允许的方法
  · PUT / DELETE / PATCH -> 405 且带 Allow（语义正确，不再是 501）
  · 任何方法都不再返回 501

用法：
  python3 utility/scripts/test_http_methods.py [-v]
退出码：全部通过 0，任一失败 1。
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PY = sys.executable
ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
UTILITY_DIR = ROOT / "utility"
UTIL_SCRIPTS = UTILITY_DIR / "scripts"

FAILS = []
TOTAL = []


def check(name, cond, detail=""):
    TOTAL.append(name)
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  {detail}")
        FAILS.append(name)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def call(base, method, path="/"):
    """发请求，返回 (status, headers dict)。4xx/5xx 也返回而不是抛异常。"""
    req = urllib.request.Request(base + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)
    except Exception as e:                     # 连接被断等
        return None, {"error": str(e)}


def raw_status(base, method, path="/"):
    """用原始 socket 发任意方法，返回 (状态码, 响应头文本)。

    urllib 对 CONNECT 等方法有自己的处理，测不到服务端真实行为，所以这里手写报文。
    """
    host_port = base.replace("http://", "").split(":")
    host, port = host_port[0], int(host_port[1])
    try:
        conn = socket.create_connection((host, port), timeout=5)
    except Exception as e:
        return None, str(e)
    try:
        req = (f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
               f"Connection: close\r\n\r\n")
        conn.sendall(req.encode())
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 4096:
            chunk = conn.recv(1024)
            if not chunk:
                break
            data += chunk
    except Exception as e:
        return None, str(e)
    finally:
        conn.close()
    text = data.decode("latin-1", "replace")
    first = text.split("\r\n", 1)[0]
    parts = first.split()
    code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    return code, text


def wait_up(base, probe="/", tries=150):
    for _ in range(tries):
        code, _ = call(base, "GET", probe)
        if code is not None:
            return True
        time.sleep(0.1)
    return False


def probe_methods(label, base, path="/"):
    """对单个服务做方法矩阵探测。"""
    print(f"\n[{label}] {base}{path}")

    code, hdrs = call(base, "OPTIONS", path)
    check(f"{label} OPTIONS 不是 501", code != 501, f"实际 {code}")
    check(f"{label} OPTIONS -> 204", code == 204, f"实际 {code}")
    allow = (hdrs.get("Allow") or hdrs.get("allow") or "")
    check(f"{label} OPTIONS 带 Allow 且含 OPTIONS", "OPTIONS" in allow.upper(), f"Allow={allow!r}")
    check(f"{label} Allow 含 GET", "GET" in allow.upper(), f"Allow={allow!r}")

    for m in ("PUT", "DELETE", "PATCH"):
        code, hdrs = call(base, m, path)
        check(f"{label} {m} 不是 501", code != 501, f"实际 {code}")
        check(f"{label} {m} -> 405", code == 405, f"实际 {code}")
        allow = (hdrs.get("Allow") or hdrs.get("allow") or "")
        check(f"{label} {m} 带 Allow", "GET" in allow.upper(), f"Allow={allow!r}")

    code, _ = call(base, "HEAD", path)
    check(f"{label} HEAD 不是 501", code != 501, f"实际 {code}")

    # 兜底层：任何未列举的方法（WebDAV / 代理 / 自定义前缀）都不能再 501
    for m in ("PROPFIND", "CONNECT", "FOOBAR"):
        code, detail = raw_status(base, m, path)
        check(f"{label} {m} 不是 501", code != 501, f"实际 {code}")
        check(f"{label} {m} -> 405", code == 405, f"实际 {code}")


def probe_keepalive_poison(base, label):
    """回归：错误响应不得污染长连接（0.8.30）。

    现场：``POST /api/mcp`` 带 body -> 401，但服务端在读取请求体之前就返回，
    ``Content-Length`` 声明的字节留在 socket 缓冲区；同一条连接上的下一个请求
    解析 requestline 时读到残留，method 变成未知值，落到 ``__getattr__`` 兜底
    返回 405。nginx ``upstream keepalive`` 复用连接，用户侧表现为「偶发 405」，
    ``deploy_all.sh`` 的自检也随机失败。

    断言：401 响应必须带 ``Connection: close``，且该连接上不可能再出现 405。
    """
    host_port = base.replace("http://", "").split(":")
    host, port = host_port[0], int(host_port[1])
    conn = socket.create_connection((host, port), timeout=5)
    conn.settimeout(5)
    try:
        body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
        req = (f"POST /api/mcp HTTP/1.1\r\nHost: {host}\r\n"
               f"Content-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        conn.sendall(req)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 8192:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        text = data.decode("latin-1", "replace")
        first = text.split("\r\n", 1)[0]
        parts = first.split()
        code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        check(f"{label} POST 带 body -> 401", code == 401, f"实际 {code}")
        check(f"{label} 401 带 Connection: close（脏连接不回池）",
              "connection: close" in text.lower(), text[:200])

        # 同连接再发一个请求：连接应已被服务端关闭，绝不能得到 405
        nxt = b""
        try:
            conn.sendall(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            nxt = conn.recv(4096)
        except Exception:
            nxt = b""
        nxt_first = (nxt.split(b"\r\n", 1)[0].decode("latin-1")
                     if nxt else "<connection closed>")
        check(f"{label} 401 之后同连接不复用脏请求（不得出现 405）",
              "405" not in nxt_first, nxt_first)
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="sl_http_methods_"))
    procs = []
    try:
        # ---------------- 水电费服务 ----------------
        app = tmp / "util"
        app.mkdir(parents=True)
        (app / "data").mkdir(parents=True, exist_ok=True)
        (app / "auth_config.json").write_text(json.dumps({
            "user": "probe", "pass": "probe",
            "auth_base": "http://127.0.0.1:1",       # 刻意指向不可达端口：只测方法层，不测鉴权
            "internal_token": "probe-token",
        }), encoding="utf-8")
        uport = free_port()
        env_u = dict(os.environ, UL_APP_DIR=str(app), UL_BACKEND="sqlite",
                     UL_AUTH_PORT=str(uport))
        env_u.pop("UL_ROOT", None)
        procs.append(subprocess.Popen(
            [PY, "auth_server.py"], cwd=str(UTILITY_DIR), env=env_u,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        ubase = f"http://127.0.0.1:{uport}"
        if not wait_up(ubase):
            check("水电费服务启动", False, "超时")
        else:
            probe_methods("utility", ubase, "/")
            probe_methods("utility/api", ubase, "/api/me")
            print("\n[keepalive] 错误响应不得污染长连接")
            probe_keepalive_poison(ubase, "utility")

        # ---------------- 主站服务 ----------------
        sapp = tmp / "shop"
        sapp.mkdir(parents=True)
        sport = free_port()
        env_s = dict(os.environ, SHOPLOG_ROOT=str(sapp), SHOPLOG_BACKEND="sqlite")
        procs.append(subprocess.Popen(
            [PY, "server.py", "--port", str(sport)], cwd=str(SCRIPTS), env=env_s,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        sbase = f"http://127.0.0.1:{sport}"
        if not wait_up(sbase, "/api/health"):
            check("主站服务启动", False, "超时")
        else:
            probe_methods("shopping", sbase, "/api/me")
            probe_methods("shopping", sbase, "/")
        # ---------------- 启动韧性：数据库不可达时应退避等待，而不是抢跑崩掉 ----------------
        # 现场：2026-12-31 13:46 系统升级重启，mysqld 比 supervisord 晚起十几秒，
        # 主站连续失败撞满 startretries 进入 supervisor FATAL（FATAL 后不再自动拉起），
        # 8787 长时间无监听，用户侧就是成片 502。
        print("\n[startup] 数据库不可达时的退避等待")
        dbfail = tmp / "dbfail"
        dbfail.mkdir(parents=True, exist_ok=True)
        (dbfail / "config.local.json").write_text(json.dumps({
            "db": {"engine": "mysql", "host": "127.0.0.1", "port": 1,
                   "user": "u", "password": "p", "database": "d", "charset": "utf8mb4"}
        }), encoding="utf-8")
        p2 = subprocess.Popen(
            [PY, "server.py", "--port", str(free_port())], cwd=str(SCRIPTS),
            env={**os.environ, "SHOPLOG_ROOT": str(dbfail)},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        time.sleep(7)
        still_alive = p2.poll() is None
        p2.terminate()
        try:
            out2 = p2.stdout.read() or ""
        except Exception:
            out2 = ""
        try:
            p2.wait(timeout=10)
        except Exception:
            p2.kill()
        check("DB 不可达时进程不退出（在等待而不是抢跑崩掉）", still_alive,
              "进程已提前退出")
        check("启动日志明确提示数据库未就绪", "数据库未就绪" in out2, out2[:200])

    finally:
        for p in procs:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                p.kill()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    total = len(TOTAL) or 1
    print("\n[test_http_methods] 通过 %d / %d" % (total - len(FAILS), total))
    if FAILS:
        for n in FAILS:
            print("  FAIL", n)
        return 1
    print("[test_http_methods] 全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
