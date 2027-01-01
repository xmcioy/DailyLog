#!/bin/bash
# =============================================================================
# 两个服务的只读状态巡检（0.8.0）
#
# 以前查状态要分别跑：supervisorctl status dailylog-shop / dailylog-util、curl 两个端口、
# 再手工 curl 一次 MCP —— 而且「到底哪一站是旧版本」经常没人确认。
# 本脚本只读（不 restart、不 kill、不写任何文件），一条命令给出全貌：
#
#   · supervisord 托管状态与进程号
#   · 端口监听（8787 / 8099 / 8088；8089 旧入口 0.8 起下线，非 false 即残留监听）
#   · 版本（源码 VERSION / 主站 /api/version / 单入口 /api/version）
#   · 单入口两个 Tab 与统一登录页可达性
#   · 两站 MCP 鉴权（无 Key 时验 401；有 Key 时验 initialize）
#
# 用法:
#   bash scripts/status.sh            # 人类可读
#   bash scripts/status.sh --json     # 机器可读（喂监控/CI）
#
# 环境变量：SHOPLOG_PORT(8787) UL_AUTH_PORT(8099) SHOPLOG_WEB_PORT(8088)
#           UL_NGINX_PORT(8089) SHOPLOG_API_TOKEN（可选，用于 MCP 真实调用）
# =============================================================================
set -uo pipefail

_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$_SELF_DIR/.." && pwd)"
# shellcheck source=../shared/deploy_common.sh
. "$SRC/shared/deploy_common.sh"
DC_TAG="status"

SHOP_PORT="${SHOPLOG_PORT:-8787}"
UTIL_PORT="${UL_AUTH_PORT:-8099}"
WEB_PORT="${SHOPLOG_WEB_PORT:-8088}"
NGINX_PORT="${UL_NGINX_PORT:-8089}"
AS_JSON=0
[ "${1:-}" = "--json" ] && AS_JSON=1

PY="$(dc_resolve_python "" "${SHOPLOG_PY:-}")" || PY="$(command -v python3 || echo /usr/bin/python3)"
EXPECT_V="$(cat "$SRC/VERSION" 2>/dev/null || echo "")"

sup_state() { dc_sup_prog_state "$1"; }
sup_pid()   { dc_sup pid "$1" 2>/dev/null || echo ""; }
port_bool() { dc_port_listening "$1" && echo true || echo false; }
http_code() { curl -s -o /dev/null -m 3 -w '%{http_code}' "$1" 2>/dev/null || echo 000; }

SHOP_STATE="$(sup_state dailylog-shop || true)"
UTIL_STATE="$(sup_state dailylog-util || true)"
SHOP_PID="$(sup_pid dailylog-shop || true)"
UTIL_PID="$(sup_pid dailylog-util || true)"

SHOP_VER="$(dc_json_field "$(curl -s -m 3 "http://127.0.0.1:${SHOP_PORT}/api/version" 2>/dev/null || true)" version "$PY")"
WEB_VER="$(dc_json_field "$(curl -s -m 3 "http://127.0.0.1:${WEB_PORT}/api/version" 2>/dev/null || true)" version "$PY")"
UTIL_ME_CODE="$(http_code "http://127.0.0.1:${UTIL_PORT}/api/me")"
UTIL_TAB_CODE="$(http_code "http://127.0.0.1:${WEB_PORT}/utility/")"
LOGIN_CODE="$(http_code "http://127.0.0.1:${WEB_PORT}/login.html")"
HEAD_UTIL="$(curl -s -I -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:${WEB_PORT}/utility/" 2>/dev/null || echo 000)"

INIT_BODY='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"status","version":"1"}}}'
mcp_status() {
  local url="$1"
  if [ -n "${SHOPLOG_API_TOKEN:-}" ]; then
    local body
    body="$(curl -s -m 10 -X POST "$url" -H "Authorization: Bearer $SHOPLOG_API_TOKEN" \
      -H "Content-Type: application/json" -d "$INIT_BODY" 2>/dev/null || true)"
    local v; v="$(dc_json_field "$body" "result.serverInfo.version" "$PY")"
    if [ -n "$v" ]; then echo "ok(${v})"; else echo "fail"; fi
  else
    local code; code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' -X POST "$url" \
      -H "Authorization: Bearer probe-invalid-token" -H "Content-Type: application/json" \
      -d "$INIT_BODY" 2>/dev/null || echo 000)"
    if [ "$code" = "401" ]; then echo "auth-ok(401)"; else echo "http-${code}"; fi
  fi
}
MCP_SHOP="$(mcp_status "http://127.0.0.1:${SHOP_PORT}/api/mcp")"
MCP_UTIL="$(mcp_status "http://127.0.0.1:${UTIL_PORT}/api/mcp")"
MCP_WEB_SHOP="$(mcp_status "http://127.0.0.1:${WEB_PORT}/api/mcp")"
MCP_WEB_UTIL="$(mcp_status "http://127.0.0.1:${WEB_PORT}/utility/api/mcp")"

if [ "$AS_JSON" = "1" ]; then
  "$PY" - "$EXPECT_V" "$SHOP_STATE" "$SHOP_PID" "$UTIL_STATE" "$UTIL_PID" \
      "$SHOP_PORT" "$UTIL_PORT" "$WEB_PORT" "$NGINX_PORT" \
      "$SHOP_VER" "$WEB_VER" "$UTIL_ME_CODE" "$UTIL_TAB_CODE" "$LOGIN_CODE" "$HEAD_UTIL" \
      "$MCP_SHOP" "$MCP_UTIL" "$MCP_WEB_SHOP" "$MCP_WEB_UTIL" \
      "$(port_bool "$SHOP_PORT")" "$(port_bool "$UTIL_PORT")" "$(port_bool "$WEB_PORT")" "$(port_bool "$NGINX_PORT")" <<'PYEOF'
import json, sys
(a, shop_state, shop_pid, util_state, util_pid,
 p_shop, p_util, p_web, p_nginx,
 v_shop, v_web, util_me, util_tab, login, head_util,
 mcp_shop, mcp_util, mcp_web_shop, mcp_web_util,
 l_shop, l_util, l_web, l_nginx) = sys.argv[1:]
print(json.dumps({
    "source_version": a,
    "service": {
        "dailylog-shop": {"supervisor": shop_state, "pid": shop_pid, "port": int(p_shop), "listening": l_shop == "true"},
        "dailylog-util": {"supervisor": util_state, "pid": util_pid, "port": int(p_util), "listening": l_util == "true"},
    },
    "entry": {
        "web_port": int(p_web), "listening": l_web == "true",
        "nginx_port": int(p_nginx), "nginx_listening": l_nginx == "true",
        "login_page": login, "utility_tab": util_tab, "head_utility": head_util,
    },
    "version": {"source": a, "shopping_direct": v_shop, "via_entry": v_web},
    "mcp": {"shopping_direct": mcp_shop, "utility_direct": mcp_util,
            "shopping_via_entry": mcp_web_shop, "utility_via_entry": mcp_web_util},
}, ensure_ascii=False, indent=2))
PYEOF
  exit 0
fi

echo "=== 版本 ==="
echo "  源码 VERSION              : ${EXPECT_V:-<缺失>}"
echo "  主站 /api/version (:${SHOP_PORT}) : ${SHOP_VER:-<空>}"
echo "  单入口 /api/version (:${WEB_PORT}) : ${WEB_VER:-<空>}"
if [ -n "$EXPECT_V" ]; then
  [ "$SHOP_VER" = "$EXPECT_V" ] && echo "  一致性: 主站 OK" || echo "  一致性: 主站不一致（需重新部署）"
  [ "$WEB_VER" = "$EXPECT_V" ] && echo "  一致性: 单入口 OK" || echo "  一致性: 单入口不一致（nginx 反代或服务版本）"
fi

echo "=== supervisord ==="
echo "  supervisord        : $(dc_sup_mode)（conf=$(dc_sup_conf)）"
echo "  dailylog-shop      : ${SHOP_STATE:-<未纳管>} pid=${SHOP_PID:-?} port=${SHOP_PORT} $(port_bool "$SHOP_PORT")"
echo "  dailylog-util      : ${UTIL_STATE:-<未纳管>} pid=${UTIL_PID:-?} port=${UTIL_PORT} $(port_bool "$UTIL_PORT")"

echo "=== 端口 ==="
echo "  8787/主站  : ${SHOP_PORT} listening=$(port_bool "$SHOP_PORT")"
echo "  8099/水电费: ${UTIL_PORT} listening=$(port_bool "$UTIL_PORT")"
echo "  8088/单入口: ${WEB_PORT} listening=$(port_bool "$WEB_PORT")"
echo "  8089/旧入口: ${NGINX_PORT} listening=$(port_bool "$NGINX_PORT")（已下线，非 false 即有残留监听）"

echo "=== 两个 Tab 与统一登录 ==="
echo "  /login.html        : ${LOGIN_CODE}（期望 200）"
echo "  /utility/          : ${UTIL_TAB_CODE}（未登录期望 302）"
echo "  HEAD /utility/     : ${HEAD_UTIL}（期望非 501）"
echo "  水电费 /api/me     : ${UTIL_ME_CODE}（期望 401）"

echo "=== MCP 冒烟 ==="
echo "  购物直连 :${SHOP_PORT}/api/mcp        : ${MCP_SHOP}"
echo "  账单直连 :${UTIL_PORT}/api/mcp        : ${MCP_UTIL}"
echo "  购物单入口 :${WEB_PORT}/api/mcp       : ${MCP_WEB_SHOP}"
echo "  账单单入口 :${WEB_PORT}/utility/api/mcp : ${MCP_WEB_UTIL}"
[ -z "${SHOPLOG_API_TOKEN:-}" ] && echo "  （未设置 SHOPLOG_API_TOKEN：只验证未鉴权返回 401；设置后做真实 initialize）"
