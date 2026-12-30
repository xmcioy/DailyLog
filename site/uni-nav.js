/* ============================================================================
 * site/uni-nav.js —— 全站统一顶栏（两个子系统共用这一份）
 *
 * 背景：ShoppingLog 与 UtilityLog 是同一个网站的两个 Tab，共用一套用户、一套
 * 登录态、一套 MCP 凭据。所以「Tab + 用户信息 + 设置 + 登录/退出」只该有**一条**
 * 顶栏，挂在最上面，各页面不再各自实现用户区。
 *
 * 为什么放在主站静态目录、用绝对路径 /uni-nav.js 引用：
 *   站点是单入口，/uni-nav.js 永远由主站 root 提供；/utility/ 下的页面也用同一
 *   个绝对路径加载，于是全站只有这一个文件需要维护。
 *
 * 行为约定（0.7.2）：
 *   1. 左侧站点名 + 两个 Tab；当前 Tab 按 location.pathname 高亮。
 *   2. 右侧用户区来自 GET /api/me（同域 Cookie）。401 或任何请求失败一律按
 *      **未登录**渲染，绝不弹窗报错。
 *   3. 未登录只显示「登录」；登录页 / 注册页不显示用户区（否则会出现指向自身的
 *      「登录」按钮）。
 *   4. 设置：购物 Tab 优先触发页面内的 #settingsBtn（打开主站设置弹窗），没有就
 *      调 window.openSettings()，再没有就回首页；水电费 Tab 直接跳
 *      /utility/settings.html。
 *   5. 退出：POST /api/logout（主站唯一登出入口，服务端下发 Max-Age=0 才能清掉
 *      HttpOnly Cookie），然后回 /login.html。不走 /utility/logout。
 *   6. 只注入一条：页面里已有 #uniNav 就不再插；不改动页面自己的 header 内容。
 *   7. z-index 取 40：低于主站设置弹窗(95)、明细弹窗(90)、toast(80) 与水电费
 *      弹窗(50)，高于页面内容（sticky 工具条是 20）。移动端 ≤600px 收成一行，
 *      站点名隐藏，用户名省略号，触控高度 36px。
 * ==========================================================================*/
(function () {
  "use strict";

  if (window.__uniNavLoaded) return;
  window.__uniNavLoaded = true;

  var TABS = [
    { key: "shop", label: "购物记录", href: "/" },
    { key: "utility", label: "水电费", href: "/utility/" }
  ];

  // 这两页本身就是未登录入口，右侧不渲染用户区
  var NO_USER_AREA = { "/login.html": 1, "/register.html": 1 };

  function path() {
    return location.pathname || "/";
  }

  function currentKey() {
    return path().indexOf("/utility") === 0 ? "utility" : "shop";
  }

  function isAuthPage() {
    return !!NO_USER_AREA[path()];
  }

  function loginHref() {
    var next = path() + (location.search || "");
    return "/login.html?next=" + encodeURIComponent(next);
  }

  var css = [
    "#uniNav{position:sticky;top:0;z-index:40;display:flex;align-items:center;gap:8px;",
    "padding:0 14px;min-height:52px;background:#fff;color:#1f2937;",
    "border-bottom:1px solid #e5e7eb;box-shadow:0 1px 3px rgba(0,0,0,.05);",
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;",
    "white-space:nowrap;overflow:hidden}",
    "#uniNav .uni-brand{color:#111827;font-size:13.5px;font-weight:700;letter-spacing:.3px;",
    "white-space:nowrap;flex:0 0 auto}",
    "#uniNav .uni-tabs{display:flex;align-items:center;gap:4px;flex:0 0 auto}",
    "#uniNav .uni-tab{display:inline-flex;align-items:center;justify-content:center;height:36px;",
    "padding:0 12px;border-radius:9px;font-size:13.5px;color:#4b5563;text-decoration:none;",
    "white-space:nowrap;flex:0 0 auto}",
    "#uniNav .uni-tab:hover{background:#f3f4f6;color:#111827}",
    "#uniNav .uni-tab.on{background:#eef2ff;color:#4338ca;font-weight:600}",
    "#uniNav .uni-spacer{flex:1 1 auto;min-width:4px}",
    "#uniNav .uni-user{display:flex;align-items:center;gap:6px;flex:0 1 auto;min-width:0}",
    "#uniNav .uni-name{font-size:13px;color:#374151;max-width:180px;overflow:hidden;",
    "text-overflow:ellipsis;white-space:nowrap;flex:0 1 auto;min-width:0}",
    "#uniNav .uni-act{display:inline-flex;align-items:center;justify-content:center;height:36px;",
    "padding:0 12px;border-radius:9px;border:1px solid #e5e7eb;background:#fff;color:#374151;",
    "font-size:13px;font-family:inherit;line-height:1;text-decoration:none;cursor:pointer;",
    "flex:0 0 auto}",
    "#uniNav .uni-act:hover{background:#f9fafb;color:#111827}",
    "#uniNav .uni-act.primary{background:#2563eb;border-color:#2563eb;color:#fff}",
    "#uniNav .uni-act.primary:hover{background:#1d4ed8}",
    /* 深色页面（主站深色模式）下换成深底浅字，两套背景都读得清 */
    "html[data-theme=\"dark\"] #uniNav{background:#111827;color:#e5e7eb;border-bottom-color:#1f2937;",
    "box-shadow:0 1px 3px rgba(0,0,0,.4)}",
    "html[data-theme=\"dark\"] #uniNav .uni-brand{color:#f9fafb}",
    "html[data-theme=\"dark\"] #uniNav .uni-tab{color:#cbd5e1}",
    "html[data-theme=\"dark\"] #uniNav .uni-tab:hover{background:#1f2937;color:#fff}",
    "html[data-theme=\"dark\"] #uniNav .uni-tab.on{background:#374151;color:#fff}",
    "html[data-theme=\"dark\"] #uniNav .uni-name{color:#d1d5db}",
    "html[data-theme=\"dark\"] #uniNav .uni-act{background:#1f2937;border-color:#374151;color:#e5e7eb}",
    "html[data-theme=\"dark\"] #uniNav .uni-act:hover{background:#374151;color:#fff}",
    "html[data-theme=\"dark\"] #uniNav .uni-act.primary{background:#3b82f6;border-color:#3b82f6;color:#fff}",
    /* 移动端：站点名让位给 Tab 与用户区，始终一行不换行。
       375px 宽下要同时容下「两个 Tab + 用户名 + 设置 + 退出登录」，
       所以按钮收边距、用户名优先被压缩（ellipsis），触控高度仍保持 36px。 */
    "@media (max-width:600px){",
    "#uniNav{padding:0 6px;gap:3px;min-height:50px}",
    "#uniNav .uni-brand{display:none}",
    "#uniNav .uni-tabs{gap:2px}",
    "#uniNav .uni-tab{padding:0 8px;font-size:12.5px;height:36px}",
    "#uniNav .uni-user{gap:4px;min-width:0;flex:1 1 auto;justify-content:flex-end}",
    "#uniNav .uni-name{flex:1 1 auto;min-width:0;max-width:18vw;font-size:12px}",
    "#uniNav .uni-act{padding:0 8px;font-size:12px;height:36px}",
    "}",
    "@media (max-width:360px){#uniNav .uni-name{display:none}}",
  ].join("");

  function injectCss() {
    if (document.getElementById("uni-nav-css")) return;
    var st = document.createElement("style");
    st.id = "uni-nav-css";
    st.textContent = css;
    document.head.appendChild(st);
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }

  // ---- 设置入口：购物 Tab 打开主站设置弹窗，水电费 Tab 跳设置页 ----
  function openSettings() {
    if (currentKey() === "utility") {
      location.href = "/utility/settings.html";
      return;
    }
    var btn = document.getElementById("settingsBtn");
    if (btn) { btn.click(); return; }
    if (typeof window.openSettings === "function") { window.openSettings(); return; }
    location.href = "/";
  }

  // ---- 退出：主站是唯一登出入口（Cookie 是 HttpOnly，必须服务端下发过期头） ----
  function doLogout() {
    var done = function () { location.href = "/login.html"; };
    try {
      fetch("/api/logout", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: "{}"
      }).then(done, done);
    } catch (e) {
      done();
    }
  }

  function buildUserArea(user) {
    var box = el("div", "uni-user");
    box.setAttribute("data-uni-nav", "user");

    var name = el("span", "uni-name", user.display_name || user.username || "");
    name.title = user.username || "";
    name.setAttribute("data-uni-nav", "name");
    box.appendChild(name);

    // 水电费 Tab：设置是真链接（不依赖 JS，脚本出错也能进设置页）；
    // 购物 Tab：设置是按钮，点了打开主站设置弹窗
    var set;
    if (currentKey() === "utility") {
      set = el("a", "uni-act", "设置");
      set.href = "/utility/settings.html";
    } else {
      set = el("button", "uni-act", "设置");
      set.type = "button";
      set.addEventListener("click", openSettings);
    }
    set.setAttribute("data-uni-nav", "settings");
    box.appendChild(set);

    var out = el("button", "uni-act", "退出登录");
    out.type = "button";
    out.setAttribute("data-uni-nav", "logout");
    out.addEventListener("click", doLogout);
    box.appendChild(out);

    return box;
  }

  function buildLoginArea() {
    var box = el("div", "uni-user");
    box.setAttribute("data-uni-nav", "guest");
    var a = el("a", "uni-act primary", "登录");
    a.href = loginHref();
    a.setAttribute("data-uni-nav", "login");
    box.appendChild(a);
    return box;
  }

  function mount() {
    if (document.getElementById("uniNav")) return;
    if (!document.body) return;

    injectCss();

    var nav = el("div", "");
    nav.id = "uniNav";
    nav.setAttribute("role", "navigation");
    nav.setAttribute("data-uni-nav", currentKey());

    nav.appendChild(el("span", "uni-brand", "家庭账本"));

    var tabs = el("div", "uni-tabs");
    var cur = currentKey();
    TABS.forEach(function (t) {
      var a = el("a", "uni-tab" + (t.key === cur ? " on" : ""), t.label);
      a.href = t.href;
      a.setAttribute("data-tab", t.key);
      if (t.key === cur) a.setAttribute("aria-current", "page");
      tabs.appendChild(a);
    });
    nav.appendChild(tabs);

    nav.appendChild(el("span", "uni-spacer"));

    document.body.insertBefore(nav, document.body.firstChild);

    // 登录页 / 注册页：只留站点名与 Tab，不渲染用户区（否则会出现一个指向自身的
    // 「登录」按钮），也不发 /api/me 请求。
    if (isAuthPage()) return;

    // 用户区先按未登录态占位，拿到 /api/me 结果再整体替换，避免布局跳动
    var slot = buildLoginArea();
    nav.appendChild(slot);

    var req;
    try {
      req = fetch("/api/me", {
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      });
    } catch (e) {
      return;   // 老浏览器没有 fetch：保持未登录态
    }

    req.then(function (r) {
      // 401 / 403 / 5xx 一律当未登录处理：不弹窗、不打断页面
      if (!r || !r.ok) return null;
      return r.json().catch(function () { return null; });
    }).then(function (me) {
      if (!me || !me.ok || !(me.username || me.display_name)) return;
      var fresh = buildUserArea(me);
      nav.replaceChild(fresh, slot);
    }).catch(function () { /* 网络失败：维持未登录态 */ });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
