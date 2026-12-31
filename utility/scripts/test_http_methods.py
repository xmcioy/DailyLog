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
