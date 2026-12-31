#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""0.7.2 全站统一顶栏端到端验证（真实浏览器渲染，非静态猜测）

拓扑（全部本机临时端口，不碰线上 8787/8099/8088/8089）：
    18088  单入口反代（模拟 docs/nginx.single-entry.conf.example 路由）
      ├─ /utility/... → 127.0.0.1:18099  (utility/auth_server.py，剥前缀)
      └─ 其余          → 127.0.0.1:18787  (scripts/server.py，主站 API)

数据：$E2E_WORK/e2e/{shop,util}/data/*.db 为生产库的只读副本（SQLite），
      生产 MySQL 只被 SELECT 过，未写入。

验证方法（说明清楚，免得被当成「静态断言糊过去」）：
  1. 用 Microsoft Edge 的 headless 模式 `--dump-dom` 拿**真实渲染后的 DOM**：
     uni-nav.js 在浏览器里执行完（含 /api/me 请求与 DOM 注入）后才有结论，
     因此「未登录显示登录」「登录后显示用户名」是实测而非文本匹配。
  2. 需要「已登录」态时，先用真实 POST /api/login 拿到 shopping_token，再经
     反代的测试垫片 /__e2e/login 种进浏览器 Cookie（垫片只在 E2E_ALLOW_LOGIN_SHIM=1
     时存在，生产部署不加载本文件），随后 302 到目标页。
  3. 点击类交互（顶栏「设置」打开主站设置弹窗、顶栏「退出登录」发出的请求）
     用同源 iframe 承载真实页面，由断言页在浏览器内直接 click 并读回结果。
"""
import html
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[2]
TEMP = Path(os.environ.get("E2E_WORK") or Path(tempfile.gettempdir()) / "e2e-0.7.2")
TEMP.mkdir(parents=True, exist_ok=True)
E2E = TEMP / "e2e"
SHOP_DB = E2E / "shop" / "data" / "shopping.db"
UTIL_DB = E2E / "util" / "data" / "utility.db"
UTIL_APP = E2E / "util"
OUTDIR = TEMP / "e2e-artifacts"
OUTDIR.mkdir(parents=True, exist_ok=True)
HARNESS = TEMP / "harness"
HARNESS.mkdir(parents=True, exist_ok=True)

HOST, PORT = "127.0.0.1", 18088
SHOP_PORT, UTIL_PORT = 18787, 18099
EDGE = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
TEST_PASSWORD = os.environ.get("E2E_TEST_PASSWORD") or ("E2e-" + secrets.token_urlsafe(9))
INTERNAL_TOKEN = "e2e-test-internal-token"
RESULTS = []
PROCS = []


# ------------------------------------------------------------------ 基础设施
def rec(step, name, expect, actual, ok, note=""):
    RESULTS.append({"step": step, "name": name, "expect": expect,
                    "actual": actual, "pass": bool(ok), "note": note})
    print(f"[{'PASS' if ok else 'FAIL'}] {step} {name}\n       期望: {expect}\n"
          f"       实际: {actual}" + (f"\n       备注: {note}" if note else ""), flush=True)
    return ok


def port_busy(port):
    s = socket.socket()
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def wait_port(port, timeout=25):
    end = time.time() + timeout
    while time.time() < end:
        if port_busy(port):
            return True
        time.sleep(0.3)
    return False


def run(cmd, env=None, cwd=None, timeout=300):
    e = os.environ.copy()
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=cwd or str(REPO), env=e, capture_output=True,
                          text=True, timeout=timeout)


def req(method, path, body=None, cookie=None, extra=None):
    c = http.client.HTTPConnection(HOST, PORT, timeout=20)
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(data))
    if cookie:
        headers["Cookie"] = cookie
    if extra:
        headers.update(extra)
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    raw = r.read()
    hdrs = r.getheaders()
    c.close()
    try:
        js = json.loads(raw.decode("utf-8"))
    except Exception:
        js = None
    return r.status, hdrs, raw.decode("utf-8", "replace"), js


def set_cookie(hdrs, name):
    for k, v in hdrs:
        if k.lower() == "set-cookie" and v.split(";")[0].startswith(name + "="):
            return v
    return ""


def dump_dom(url, timeout=90):
    """headless Edge 渲染后 dump 真实 DOM。"""
    profile = tempfile.mkdtemp(prefix="edge-e2e-", dir=str(TEMP))
    cmd = [EDGE, "--headless=new", "--disable-gpu", "--no-first-run",
           "--no-default-browser-check", "--disable-extensions",
           "--user-data-dir=" + profile, "--virtual-time-budget=6000",
           "--dump-dom", url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = p.stdout or ""
        if not out.strip():
            out = (p.stderr or "")[-500:]
        return out
    finally:
        shutil.rmtree(profile, ignore_errors=True)


def login_cookie():
    """真实登录，拿 shopping_token（返回 'shopping_token=xxx' 形式）。"""
    s, hdrs, _raw, js = req("POST", "/api/login",
                            body={"username": "xmcioy", "password": TEST_PASSWORD})
    sc = set_cookie(hdrs, "shopping_token")
    return s, (sc.split(";")[0] if sc else ""), js


def dom_of(path, token=None):
    """token 有值走登录垫片种 Cookie 后跳到 path，否则直接访问 path。"""
    if token:
        url = (f"http://{HOST}:{PORT}/__e2e/login?token={quote(token)}"
               f"&next={quote(path, safe='')}")
    else:
        url = f"http://{HOST}:{PORT}{path}"
    return dump_dom(url)


def has(dom, pat):
    return re.search(pat, dom, re.S) is not None


def attr_text(dom, marker):
    """取 <... data-uni-nav="marker" ...> 标签内文本（简单场景够用）。"""
    m = re.search(r'data-uni-nav="%s"[^>]*>([^<]*)<' % marker, dom, re.S)
    if m:
        return html.unescape(m.group(1)).strip()
    m = re.search(r'<[^>]*data-uni-nav="%s"[^>]*>([^<]*)<' % marker, dom, re.S)
    return html.unescape(m.group(1)).strip() if m else ""


def tag_of(dom, marker):
    m = re.search(r'<(\w+)[^>]*data-uni-nav="%s"' % marker, dom, re.S)
    return m.group(1).lower() if m else ""


def href_of(dom, marker):
    m = re.search(r'<a[^>]*data-uni-nav="%s"[^>]*href="([^"]*)"' % marker, dom, re.S)
    if not m:
        m = re.search(r'<a[^>]*href="([^"]*)"[^>]*data-uni-nav="%s"' % marker, dom, re.S)
    return html.unescape(m.group(1)) if m else ""


# ------------------------------------------------------------------ 准备
def seed_and_start():
    p = run([sys.executable, str(REPO / "docs" / "e2e" / "seed_test_db.py")],
            env={"E2E_WORK": str(TEMP)})
    ok_seed = p.returncode == 0 and SHOP_DB.is_file() and UTIL_DB.is_file()
    print(f"[seed] rc={p.returncode} shop={SHOP_DB.is_file()} util={UTIL_DB.is_file()}",
          flush=True)
    if not ok_seed:
        print((p.stdout or "")[-1500:], (p.stderr or "")[-1500:], flush=True)
        return False

    # 主站静态目录/图片软链（反代按 nginx root 的方式提供静态文件）
    for name in ("site", "images"):
        link = E2E / "shop" / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(REPO / name)

    shop_log = open(TEMP / "shop.log", "w")
    PROCS.append(subprocess.Popen(
        [sys.executable, "scripts/server.py", "--port", str(SHOP_PORT)],
        cwd=str(REPO), stdout=shop_log, stderr=subprocess.STDOUT,
        env={**os.environ, "SHOPLOG_ROOT": str(E2E / "shop"),
             "SHOPLOG_INTERNAL_TOKEN": INTERNAL_TOKEN}))

    util_log = open(TEMP / "util.log", "w")
    PROCS.append(subprocess.Popen(
        [sys.executable, "utility/auth_server.py"], cwd=str(REPO),
        stdout=util_log, stderr=subprocess.STDOUT,
        env={**os.environ, "UL_APP_DIR": str(UTIL_APP), "UL_DB": str(UTIL_DB),
             "UL_BACKEND": "sqlite", "UL_AUTH_PORT": str(UTIL_PORT),
             "UL_PUBLIC_PREFIX": "/utility",
             "UL_SHOPLOG_AUTH_BASE": f"http://127.0.0.1:{SHOP_PORT}",
             "UL_INTERNAL_AUTH_TOKEN": INTERNAL_TOKEN}))

    proxy_log = open(TEMP / "proxy.log", "w")
    PROCS.append(subprocess.Popen(
        [sys.executable, "docs/e2e/proxy.py"], cwd=str(REPO),
        stdout=proxy_log, stderr=subprocess.STDOUT,
        env={**os.environ, "E2E_ALLOW_LOGIN_SHIM": "1",
             "E2E_HARNESS_DIR": str(HARNESS)}))

    return wait_port(SHOP_PORT) and wait_port(UTIL_PORT) and wait_port(PORT)


def write_harness():
    """断言页：用同源 iframe 承载真实页面，在浏览器内 click 并读回结果。"""
    (HARNESS / "measure.html").write_text(MEASURE_HTML, encoding="utf-8")
    (HARNESS / "harness.html").write_text("""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>uni-nav harness</title></head>
<body>
<pre id="out">PENDING</pre>
<iframe id="f" style="width:1100px;height:800px;border:1px solid #ccc"></iframe>
<script>
(function(){
  var target = decodeURIComponent((location.hash || "").replace(/^#p=/, "")) || "/";
  var out = {target: target};
  var f = document.getElementById("f");
  f.src = target;
  f.onload = function(){ setTimeout(step1, 1200); };

  function step1(){
    var d;
    try { d = f.contentDocument; } catch(e) { return finish("cross-origin: " + e); }
    if (!d) return finish("no contentDocument");
    var nav = d.getElementById("uniNav");
    out.navCount = d.querySelectorAll("#uniNav").length;
    out.name = nav ? (nav.querySelector('[data-uni-nav="name"]')||{}).textContent || "" : "";

    // 设置
    var st = nav ? nav.querySelector('[data-uni-nav="settings"]') : null;
    out.settingsTag = st ? st.tagName : "none";
    out.dialogBefore = !!(d.getElementById("settingsModal") &&
                          d.getElementById("settingsModal").classList.contains("on"));
    if (st && st.tagName === "BUTTON") { st.click(); }
    setTimeout(function(){
      out.dialogAfter = !!(d.getElementById("settingsModal") &&
                           d.getElementById("settingsModal").classList.contains("on"));
      step2(d, nav);
    }, 600);
  }

  function step2(d, nav){
    // 退出：拦截 iframe 内的 fetch，只记录调用，避免页面真的跳走
    var calls = [];
    var w = f.contentWindow;
    var real = w.fetch;
    w.fetch = function(url, opt){
      calls.push({url: String(url), method: (opt && opt.method) || "GET",
                  cred: (opt && opt.credentials) || ""});
      return new Promise(function(){});         // 永不 resolve：不触发跳转
    };
    var lo = nav ? nav.querySelector('[data-uni-nav="logout"]') : null;
    out.logoutTag = lo ? lo.tagName : "none";
    if (lo) { lo.click(); }
    w.fetch = real;
    out.logoutCalls = calls;

    // 重复加载 uni-nav.js 不应二次注入
    var sc = d.createElement("script");
    sc.src = "/uni-nav.js";
    d.body.appendChild(sc);
    setTimeout(function(){
      out.navCountAfterReload = d.querySelectorAll("#uniNav").length;
      finish(null);
    }, 500);
  }

  function finish(err){
    if (err) out.error = String(err);
    document.getElementById("out").textContent =
      "RESULT:" + JSON.stringify(out);
  }
})();
</script>
</body></html>
""", encoding="utf-8")


MEASURE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>uni-nav measure</title></head>
<body style="margin:0">
<pre id="out">PENDING</pre>
<iframe id="f" style="border:0"></iframe>
<script>
(function(){
  var q = new URLSearchParams(location.hash.replace(/^#/, ""));
  var target = q.get("p") || "/";
  var width = parseInt(q.get("w") || "375", 10);
  var f = document.getElementById("f");
  f.style.width = width + "px";
  f.style.height = "720px";
  f.src = target;
  f.onload = function(){ setTimeout(run, 1500); };
  function rectOf(e){
    var b = e.getBoundingClientRect();
    return [Math.round(b.left), Math.round(b.right), Math.round(b.width), Math.round(b.height)];
  }
  function run(){
    var d = f.contentDocument, w = f.contentWindow, r = {};
    var nav = d.getElementById("uniNav");
    r.width = width; r.vw = w.innerWidth;
    r.navH = nav ? Math.round(nav.getBoundingClientRect().height) : 0;
    r.navW = nav ? Math.round(nav.getBoundingClientRect().width) : 0;
    r.brandVisible = false;
    var brand = nav && nav.querySelector(".uni-brand");
    if (brand) {
      var bb = brand.getBoundingClientRect();
      r.brandVisible = bb.width > 0 && w.getComputedStyle(brand).display !== "none";
      r.brand = rectOf(brand);
    }
    ["name","settings","logout","login","guest"].forEach(function(k){
      var e = nav && nav.querySelector('[data-uni-nav="' + k + '"]');
      if (!e) return;
      var rc = rectOf(e);
      rc.push(rc[0] >= 0 && rc[1] <= w.innerWidth + 0.5);   // 完全在视口内
      r[k] = rc;
    });
    r.docScrollW = d.documentElement.scrollWidth;
    document.getElementById("out").textContent = "RESULT:" + JSON.stringify(r);
  }
})();
</script></body></html>
"""


def measure(token, page, width):
    frag = "/__e2e/measure.html#p=" + quote(page, safe="") + "&w=" + str(width)
    url = (f"http://{HOST}:{PORT}/__e2e/login?token={quote(token)}"
           f"&next={quote(frag, safe='')}")
    dom = dump_dom(url, timeout=120)
    m = re.search(r"RESULT:(\{.*?\})</pre>", dom, re.S)
    if not m:
        return {}
    try:
        return json.loads(html.unescape(m.group(1)))
    except Exception:
        return {}


def harness(token, page):
    url = (f"http://{HOST}:{PORT}/__e2e/login?token={quote(token)}"
           f"&next={quote('/__e2e/harness.html#p=' + quote(page, safe=''), safe='')}")
    dom = dump_dom(url, timeout=120)
    m = re.search(r"RESULT:(\{.*?\})</pre>", dom, re.S)
    if not m:
        return {}
    try:
        return json.loads(html.unescape(m.group(1)))
    except Exception:
        return {}


MARK_GUEST = 'data-uni-nav="guest"'
MARK_LOGIN = 'data-uni-nav="login"'
MARK_NAME = 'data-uni-nav="name"'
MARK_LOGOUT = 'data-uni-nav="logout"'
MARK_SETTINGS = 'data-uni-nav="settings"'


def clean(dom):
    """去掉注释与 script/style 正文。

    dump-dom 会把注释和 JS 源码一起回显，而注释里完全可能写着「退出登录」这类
    字样（我们自己就在 0.7.2 的注释里解释过删了什么）。断言必须只看**真实渲染
    出来的节点文本**，否则数出来的次数没有意义。
    """
    dom = re.sub(r"<!--.*?-->", "", dom, flags=re.S)
    dom = re.sub(r"<script\b[^>]*>.*?</script>", "", dom, flags=re.S | re.I)
    dom = re.sub(r"<style\b[^>]*>.*?</style>", "", dom, flags=re.S | re.I)
    return dom


def count_text(dom, text):
    return len(re.findall(re.escape(text), clean(dom)))


# ------------------------------------------------------------------ 主流程
def main():
    print("=" * 72)
    print(f"0.7.2 统一顶栏端到端验证  起始 {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"浏览器: {EDGE}")
    print("=" * 72, flush=True)

    for port in (SHOP_PORT, UTIL_PORT, PORT):
        if port_busy(port):
            print(f"[中止] 端口 {port} 已被占用，可能有残留测试进程；"
                  f"请先停掉再跑（不会去杀线上 8787/8099/8088/8089）", flush=True)
            return 1

    if not seed_and_start():
        print("[中止] 测试库或服务未就绪", flush=True)
        return 1
    write_harness()

    # 测试副本里把 xmcioy 的口令重置成已知值（只改 SQLite 副本）
    import hashlib
    import sqlite3
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", TEST_PASSWORD.encode(), bytes.fromhex(salt), 120_000)
    c = sqlite3.connect(SHOP_DB)
    c.execute("UPDATE user_users SET password_hash=? WHERE username='xmcioy'",
              (f"pbkdf2_sha256${salt}${h.hex()}",))
    c.commit()
    c.close()

    # ---------------- A. 未登录 ----------------
    dom_home = clean(dom_of("/"))
    rec("A1", "未登录：购物 Tab 顶栏显示「登录」",
        'data-uni-nav="guest" 且按钮文案「登录」',
        f"tag={tag_of(dom_home,'guest')} text={attr_text(dom_home,'login')}",
        'data-uni-nav="guest"' in dom_home and attr_text(dom_home, "login") == "登录")
    href = href_of(dom_home, "login")
    rec("A2", "未登录：登录按钮跳统一登录页并带 next",
        "/login.html?next=%2F", href or "(空)",
        href == "/login.html?next=%2F")
    rec("A3", "未登录：顶栏不出现用户名/退出",
        '无 name、无 logout',
        f"name={attr_text(dom_home,'name') or '(无)'} logout={'有' if MARK_LOGOUT in dom_home else '无'}",
        'data-uni-nav="name"' not in dom_home and 'data-uni-nav="logout"' not in dom_home)

    dom_pub = clean(dom_of("/public.html"))
    rec("A4", "未登录：公开广场顶栏显示「登录」",
        'guest 态', f"guest={'有' if MARK_GUEST in dom_pub else '无'}",
        'data-uni-nav="guest"' in dom_pub)

    dom_login = clean(dom_of("/login.html"))
    rec("A5", "登录页不渲染用户区（不会出现指向自身的登录按钮）",
        "无 guest / login / user 节点，只有站点名",
        f"brand={'有' if 'uni-brand' in dom_login else '无'} "
        f"guest={'有' if MARK_GUEST in dom_login else '无'}",
        "uni-brand" in dom_login and 'data-uni-nav="guest"' not in dom_login
        and 'data-uni-nav="login"' not in dom_login)
    dom_reg = clean(dom_of("/register.html"))
    rec("A6", "注册页同样不渲染用户区",
        "无 guest / login 节点",
        f"guest={'有' if MARK_GUEST in dom_reg else '无'}",
        'data-uni-nav="guest"' not in dom_reg and 'data-uni-nav="login"' not in dom_reg)

    s, _h, _r, _j = req("GET", "/utility/")
    loc = dict((k.lower(), v) for k, v in _h).get("location", "")
    rec("A7", "未登录访问水电费 Tab 被送去统一登录页",
        "302 且 Location=/login.html?next=%2Futility%2F", f"{s} {loc}",
        s == 302 and loc == "/login.html?next=%2Futility%2F")

    # ---------------- B. 登录 ----------------
    st, cookie, js = login_cookie()
    token = cookie.split("=", 1)[1] if "=" in cookie else ""
    rec("B1", "统一账号真实登录主站", "200 且下发 shopping_token",
        f"{st} cookie={'有' if token else '无'} user={(js or {}).get('username')}",
        st == 200 and bool(token))

    dh = clean(dom_of("/", token))
    rec("B2", "登录后：购物 Tab 顶栏显示用户名",
        "data-uni-nav=name 文案 xmcioy",
        f"name={attr_text(dh,'name')!r}", attr_text(dh, "name") == "xmcioy")
    rec("B3", "登录后：购物 Tab 顶栏有「设置」「退出登录」",
        "settings=BUTTON, logout=BUTTON",
        f"settings={tag_of(dh,'settings')} logout={tag_of(dh,'logout')}",
        tag_of(dh, "settings") == "button" and tag_of(dh, "logout") == "button")
    rec("B4", "登录后：购物 Tab 顶栏不再显示「登录」按钮",
        "无 guest 节点", f"guest={'有' if MARK_GUEST in dh else '无'}",
        'data-uni-nav="guest"' not in dh)

    du = clean(dom_of("/utility/", token))
    rec("B5", "登录后：水电费 Tab 顶栏显示同一用户名",
        "name=xmcioy", f"name={attr_text(du,'name')!r}",
        attr_text(du, "name") == "xmcioy")
    uhref = href_of(du, "settings")
    rec("B6", "水电费 Tab：设置指向 /utility/settings.html",
        "A 标签 href=/utility/settings.html", f"{tag_of(du,'settings')} {uhref}",
        tag_of(du, "settings") == "a" and uhref == "/utility/settings.html")
    duc = clean(du)
    rec("B7", "水电费 Tab 旧用户区已移除（不会一页两套用户名）",
        "无 .userbar、无「欢迎，」",
        f"userbar={'有' if 'userbar' in duc else '无'} 欢迎={'有' if '欢迎，' in duc else '无'}",
        "userbar" not in duc and "欢迎，" not in duc)
    rec("B8", "水电费 Tab 顶部不再有第二个「退出登录」",
        "「退出登录」出现 1 次（仅顶栏）", f"count={count_text(du,'退出登录')}",
        count_text(du, "退出登录") == 1)

    ds = clean(dom_of("/utility/settings.html", token))
    rec("B9", "水电费设置页：退出链接已移除、当前账号仍在",
        "「退出登录」1 次且含「当前账号」",
        f"logout={count_text(ds,'退出登录')} whoami={'有' if '当前账号' in ds else '无'}",
        count_text(ds, "退出登录") == 1 and "当前账号" in ds)

    de = clean(dom_of("/expiry.html", token))
    rec("B10", "保质期页：顶栏显示用户名，页面无第二个退出入口",
        "name=xmcioy 且「退出登录」1 次",
        f"name={attr_text(de,'name')!r} logout={count_text(de,'退出登录')}",
        attr_text(de, "name") == "xmcioy" and count_text(de, "退出登录") == 1)

    # ---------------- C. 购物 Tab 页面内部一致性 ----------------
    rec("C1", "购物页可见的「设置」按钮已收进顶栏",
        "#settingsBtn 为隐藏节点（hidden + display:none）",
        "hidden 属性=" + ("有" if re.search(r'id="settingsBtn"[^>]*hidden', dh) else "无"),
        re.search(r'id="settingsBtn"[^>]*hidden', dh) is not None)
    rec("C2", "购物页设置弹窗内不再有「退出登录」",
        "无 id=logoutBtn",
        "logoutBtn=" + ("有" if 'id="logoutBtn"' in dh else "无"),
        'id="logoutBtn"' not in dh)

    # ---------------- D. 真实交互（浏览器里 click） ----------------
    h = harness(token, "/")
    rec("D1", "真实浏览器：顶栏「设置」点开主站设置弹窗",
        "点击前 off、点击后 on",
        f"before={h.get('dialogBefore')} after={h.get('dialogAfter')} "
        f"settingsTag={h.get('settingsTag')} err={h.get('error','')}",
        h.get("settingsTag") == "BUTTON" and h.get("dialogBefore") is False
        and h.get("dialogAfter") is True)
    calls = h.get("logoutCalls") or []
    call = calls[0] if calls else {}
    rec("D2", "真实浏览器：顶栏「退出登录」发出 POST /api/logout",
        "POST /api/logout 且 same-origin",
        f"{call.get('method','')} {call.get('url','')} cred={call.get('cred','')}",
        call.get("method") == "POST" and call.get("url") == "/api/logout"
        and call.get("cred") == "same-origin")
    rec("D3", "顶栏只注入一次（重复加载脚本不重复注入）",
        "navCount=1 且重载后仍为 1",
        f"{h.get('navCount')} → {h.get('navCountAfterReload')}",
        h.get("navCount") == 1 and h.get("navCountAfterReload") == 1)

    hu = harness(token, "/utility/")
    rec("D4", "真实浏览器：水电费 Tab 顶栏用户名与设置入口",
        "name=xmcioy 且 settings=A 指向设置页",
        f"name={hu.get('name')!r} settingsTag={hu.get('settingsTag')} "
        f"err={hu.get('error','')}",
        hu.get("name") == "xmcioy" and hu.get("settingsTag") == "A")

    # ---------------- D5-D7. 排版：移动端一行、触控高度、桌面站点名 ----------------
    m375 = measure(token, "/utility/", 375)
    fit375 = all(m375.get(k, [0, 0, 0, 0])[4] for k in ("name", "settings", "logout"))
    btn_h = [m375.get("settings", [0, 0, 0, 0])[3], m375.get("logout", [0, 0, 0, 0])[3]]
    rec("D5", "375px 宽：Tab+用户名+设置+退出登录 全部在视口内，按钮触控 ≥36px",
        "name/settings/logout 均 right ≤ 视口宽；两个按钮高度 ≥36px",
        f"vw={m375.get('vw')} name={m375.get('name')} settings={m375.get('settings')} "
        f"logout={m375.get('logout')} brandVisible={m375.get('brandVisible')}",
        fit375 and min(btn_h) >= 36 and m375.get("brandVisible") is False)

    m320 = measure(token, "/utility/", 320)
    rec("D6", "320px 宽：站点名与用户名让位，设置/退出仍可点",
        "brand 不可见、settings/logout 在视口内",
        f"vw={m320.get('vw')} settings={m320.get('settings')} logout={m320.get('logout')} "
        f"name={m320.get('name')}",
        m320.get("brandVisible") is False
        and m320.get("settings", [0, 0, 0, 0])[4] is True
        and m320.get("logout", [0, 0, 0, 0])[4] is True)

    m1280 = measure(token, "/", 1280)
    rec("D7", "桌面 1280px：站点名可见、顶栏单行（高度 ≤60px）",
        "brandVisible=True 且 navH ≤ 60",
        f"vw={m1280.get('vw')} brandVisible={m1280.get('brandVisible')} navH={m1280.get('navH')}",
        m1280.get("brandVisible") is True and 0 < m1280.get("navH", 999) <= 60)

    # ---------------- E. 退出语义 ----------------
    s, hdrs, _raw, _js = req("POST", "/api/logout", body={}, cookie=cookie)
    sc = set_cookie(hdrs, "shopping_token")
    rec("E1", "POST /api/logout 下发过期 Cookie",
        "200 且 Set-Cookie 含 shopping_token= 与 Max-Age=0",
        f"{s} {sc}", s == 200 and sc.startswith("shopping_token=;") and "Max-Age=0" in sc)

    s2, _h2, _r2, _j2 = req("GET", "/api/me", cookie="shopping_token=")
    rec("E2", "清除后的 Cookie 不再被认可", "401", str(s2), s2 == 401)

    dom_out = clean(dom_of("/"))
    rec("E3", "退出后购物 Tab 回到未登录态",
        "guest 态 + 登录按钮",
        f"guest={'有' if MARK_GUEST in dom_out else '无'} "
        f"text={attr_text(dom_out,'login')!r}",
        'data-uni-nav="guest"' in dom_out and attr_text(dom_out, "login") == "登录")
    dom_out2 = clean(dom_of("/public.html"))
    rec("E4", "退出后另一 Tab（公开广场）同样未登录态",
        "guest 态", f"guest={'有' if MARK_GUEST in dom_out2 else '无'}",
        'data-uni-nav="guest"' in dom_out2)

    # ---------------- F. 残留引用静态检查 ----------------
    src = {
        "site/index.html": (REPO / "site" / "index.html").read_text(encoding="utf-8"),
        "utility/site/index.html": (REPO / "utility" / "site" / "index.html").read_text(encoding="utf-8"),
        "utility/site/settings.html": (REPO / "utility" / "site" / "settings.html").read_text(encoding="utf-8"),
        "site/uni-nav.js": (REPO / "site" / "uni-nav.js").read_text(encoding="utf-8"),
    }
    bad = []
    if 'id="logoutBtn"' in src["site/index.html"]:
        bad.append("site/index.html 仍有 #logoutBtn 元素")
    if "getElementById(\"curUser\").textContent" in src["utility/site/index.html"]:
        bad.append("utility index 仍裸引用 #curUser")
    if '/utility/logout' in src["utility/site/settings.html"]:
        bad.append("utility settings 仍有 /utility/logout 链接")
    if 'class="userbar"' in src["utility/site/index.html"]:
        bad.append("utility index 仍有 userbar")
    if "settingsBtn').onclick" in src["site/index.html"]:
        bad.append("settingsBtn 绑定未做判空")
    rec("F1", "已删除元素不再被脚本裸引用（grep 无报错风险）",
        "无残留裸引用", "; ".join(bad) or "全部已判空/已删除", not bad)

    # utility 前端 401 仍指向统一登录页
    ok_login = ("/login.html?next=" in src["site/uni-nav.js"])
    rec("F2", "顶栏未登录跳转仍指向统一登录页", "含 /login.html?next=",
        "有" if ok_login else "无", ok_login)

    (OUTDIR / "uni-nav-harness.json").write_text(
        json.dumps({"home": h, "utility": hu}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    return dump()


def dump():
    ok = sum(1 for r in RESULTS if r["pass"])
    total = len(RESULTS)
    payload = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
               "host": f"{HOST}:{PORT}", "browser": Path(EDGE).name,
               "method": "headless Edge --dump-dom + 同源 iframe 真实点击",
               "total": total, "passed": ok, "results": RESULTS}
    p = OUTDIR / "e2e-nav-report.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=" * 72)
    print(f"合计 {total} 项，通过 {ok} 项，失败 {total - ok} 项")
    print("=" * 72)
    print(f"报告已写入 {p}", flush=True)
    return 0 if ok == total else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        for pr in PROCS:
            try:
                pr.terminate()
            except Exception:
                pass
        time.sleep(1)
        for pr in PROCS:
            try:
                pr.kill()
            except Exception:
                pass
    sys.exit(code)
