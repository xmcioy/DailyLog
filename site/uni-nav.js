/* ============================================================================
 * site/uni-nav.js —— 统一入口顶部导航（两个子系统共用一份）
 *
 * 背景：ShoppingLog 与 UtilityLog 现在是同一个网站的两个 Tab，共用一套用户
 * 体系与登录态。两个子系统各自的页面（/ 与 /utility/）都要显示这一排 Tab，
 * 所以在浏览器里动态注入，而不是三份 HTML 各抄一段。
 *
 * 为什么放在主站静态目录、用绝对路径 /uni-nav.js 引用：
 *   站点是单入口，/uni-nav.js 永远由主站 root 提供；/utility/ 下的页面也用
 *   同一个绝对路径加载，于是全站只有这一个文件需要维护。UtilityLog 自己的
 *   静态目录里不再保留副本，避免两边漂移。
 *
 * 约定：
 *   1. 只做展示与跳转，不读接口、不碰 Cookie，未登录也能正常渲染。
 *   2. Tab 高亮按 location.pathname 判断：/utility 开头算「水电费」，其余算
 *      「购物记录」。
 *   3. 已经在页面里手动放了 #uniNav 的话不再重复注入。
 * ==========================================================================*/
(function () {
  "use strict";

  if (window.__uniNavLoaded) return;
  window.__uniNavLoaded = true;

  var TABS = [
    { key: "shop", label: "购物记录", href: "/" },
    { key: "utility", label: "水电费", href: "/utility/" }
  ];

  function currentKey() {
    var p = location.pathname || "/";
    return p.indexOf("/utility") === 0 ? "utility" : "shop";
  }

  var css = [
    "#uniNav{position:sticky;top:0;z-index:90;display:flex;align-items:center;gap:6px;",
    "padding:0 16px;height:46px;background:#111827;border-bottom:1px solid #1f2937;",
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}",
    "#uniNav .uni-brand{color:#e5e7eb;font-size:13px;font-weight:600;margin-right:10px;letter-spacing:.3px;white-space:nowrap}",
    "#uniNav .uni-tab{display:inline-flex;align-items:center;height:32px;padding:0 14px;border-radius:8px;",
    "font-size:13.5px;color:#cbd5e1;text-decoration:none;white-space:nowrap;transition:background .15s,color .15s}",
    "#uniNav .uni-tab:hover{background:#1f2937;color:#fff}",
    "#uniNav .uni-tab.on{background:#374151;color:#fff;font-weight:600}",
    "#uniNav .uni-spacer{flex:1}",
    "#uniNav .uni-tip{color:#6b7280;font-size:12px;white-space:nowrap}",
    "@media (max-width:520px){#uniNav .uni-brand,#uniNav .uni-tip{display:none}}"
  ].join("");

  function mount() {
    if (document.getElementById("uniNav")) return;

    var st = document.createElement("style");
    st.id = "uni-nav-css";
    st.textContent = css;
    document.head.appendChild(st);

    var nav = document.createElement("div");
    nav.id = "uniNav";

    var brand = document.createElement("span");
    brand.className = "uni-brand";
    brand.textContent = "家庭账本";
    nav.appendChild(brand);

    var cur = currentKey();
    TABS.forEach(function (t) {
      var a = document.createElement("a");
      a.className = "uni-tab" + (t.key === cur ? " on" : "");
      a.href = t.href;
      a.textContent = t.label;
      if (t.key === cur) a.setAttribute("aria-current", "page");
      nav.appendChild(a);
    });

    var spacer = document.createElement("span");
    spacer.className = "uni-spacer";
    nav.appendChild(spacer);

    var tip = document.createElement("span");
    tip.className = "uni-tip";
    tip.textContent = "同一账号 · 同一登录态";
    nav.appendChild(tip);

    // body 自带 margin 的页面（各子系统样式不统一），这里统一插到最前面
    document.body.insertBefore(nav, document.body.firstChild);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
