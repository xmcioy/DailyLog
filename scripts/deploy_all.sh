#!/bin/bash
# =============================================================================
# 统一部署入口（0.8.0）
#
# 0.7.x 之前部署要靠人记住「先跑哪个脚本、哪个模式」：
#   · 主站        bash scripts/deploy.sh            （默认 upgrade）
#   · 水电费      bash utility/scripts/deploy.sh upgrade
# 两个脚本各自做解释器探测、supervisor 判活、健康检查，还各自有 install 分支，
# 顺序错了就出现「主站升了、水电费还是旧代码」的半升级状态。
#
# 本脚本按**依赖顺序**把两件事串起来，并在最后做一次联合复核：
#   1. 主站 dailylog-shop（唯一身份源，必须先在）
#   2. 水电费 dailylog-util（依赖主站的回环内部端点做鉴权）
#   3. 联合健康检查：两服务存活 + 版本一致 + 单入口（8088）两个 Tab + 两站 MCP 鉴权
#
# 用法:
#   bash scripts/deploy_all.sh                 # 部署/升级两个服务（默认）
#   bash scripts/deploy_all.sh --check-only    # 只做联合复核，不动任何服务
#   bash scripts/deploy_all.sh --skip-utility  # 只部署主站（排障用）
#
# 环境变量（可选）:
#   SHOPLOG_SRC / SHOPLOG_APP / SHOPLOG_PORT   同 scripts/deploy.sh
#   SHOPLOG_API_TOKEN                          MCP 冒烟用的长期 API Key（有则做真实 initialize）
#   SHOPLOG_WEB_PORT                           单入口端口，默认 8088
#   UL_SKIP_E2E=1                              跳过水电费侧的 e2e 回归（仅排障）
#
# 退出码：0 全部通过；非 0 表示某一步失败（脚本会在失败处停下并打印原因）
# =============================================================================
set -euo pipefail

_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$_SELF_DIR/.." && pwd)"
# shellcheck source=../shared/deploy_common.sh
. "$SRC/shared/deploy_common.sh"
DC_TAG="deploy-all"

APP="${SHOPLOG_APP:-$HOME/myapp/dailylog/shop}"
APP_AUTH="${DAILYLOG_AUTH_APP:-$HOME/myapp/dailylog/auth}"
APP_UTIL="${UL_APP:-$HOME/myapp/dailylog/util}"
SHOP_PORT="${SHOPLOG_PORT:-8787}"
UTIL_PORT="${UL_AUTH_PORT:-8099}"
WEB_PORT="${SHOPLOG_WEB_PORT:-8088}"

PY="$(dc_resolve_python "" "${SHOPLOG_PY:-}")" || dc_die "找不到可用的 python3"
EXPECT_V="$(cat "$SRC/VERSION" 2>/dev/null || echo "")"

CHECK_ONLY=0
SKIP_UTILITY=0
for arg in "$@"; do
  case "$arg" in
    --check-only)   CHECK_ONLY=1 ;;
    --skip-utility) SKIP_UTILITY=1 ;;
    -h|--help)      sed -n '1,40p' "$0"; exit 0 ;;
    *) dc_die "未知参数: ${arg}（支持 --check-only / --skip-utility）" ;;
  esac
done

# ---------- 0. 预检（只读） ----------
[ -d "$SRC/shared" ] || dc_die "缺少公共层目录: $SRC/shared"
[ -f "$SRC/scripts/deploy.sh" ] || dc_die "缺少 scripts/deploy.sh"
[ -f "$SRC/utility/scripts/deploy.sh" ] || dc_die "缺少 utility/scripts/deploy.sh"

sup_mode="$(dc_sup_mode)"
dc_log "源码: $SRC"
dc_log "源码版本: ${EXPECT_V:-<缺失>}"
dc_log "托管方式: supervisord=${sup_mode}（dailylog-auth=$(dc_sup_prog_state dailylog-auth || true) dailylog-shop=$(dc_sup_prog_state dailylog-shop || true) dailylog-util=$(dc_sup_prog_state dailylog-util || true)）"
case "$sup_mode" in
  alive) ;;
  dead)  dc_warn "supervisord 配置存在但进程没在跑：两个 deploy.sh 会回退到 launchd / 独立进程" ;;
  none)  dc_warn "未检测到 supervisord：两个 deploy.sh 会回退到 launchd / 独立进程" ;;
esac

# ---------- 1/2. 部署两个服务 ----------
if [ "$CHECK_ONLY" = "0" ]; then
  dc_log "① 部署主站 dailylog-shop（唯一身份源）"
  bash "$SRC/scripts/deploy.sh"

  if [ "$SKIP_UTILITY" = "0" ]; then
    dc_log "② 部署水电费 dailylog-util（依赖主站内部端点）"
    UL_MONOREPO_DIR="$SRC" UL_REPO_DIR="$SRC/utility" \
      bash "$SRC/utility/scripts/deploy.sh" upgrade
  fi
else
  dc_log "--check-only：跳过部署，只做复核"
fi

# ---------- 3. 联合健康检查 ----------
dc_log "③ 联合健康检查"

if ! dc_wait_http "http://127.0.0.1:${SHOP_PORT}/api/health" 10 1; then
  dc_die "主站 :${SHOP_PORT}/api/health 不可达（tail -50 $APP/logs/server.log 查原因）"
fi
v_shop="$(dc_http_field "http://127.0.0.1:${SHOP_PORT}/api/version" version "$PY")"
dc_log "主站 /api/version = ${v_shop:-<空>}"
[ -z "$EXPECT_V" ] || [ "$v_shop" = "$EXPECT_V" ] || dc_die "主站版本与源码 VERSION 不一致（${v_shop} ≠ ${EXPECT_V}）"

if [ "$SKIP_UTILITY" = "0" ]; then
  # 水电费侧没有独立版本端点：用 /api/me 的 401 证明网关在应答且鉴权链路活着
  if ! dc_wait_http_code "$UTIL_PORT" "/api/me" 401 20 1; then
    dc_die "水电费 :${UTIL_PORT}/api/me 未按预期返回 401（服务没起或鉴权链路异常）"
  fi
  dc_log "水电费 /api/me -> 401（网关在应答，鉴权链路正常）"
  u_ver="$("$PY" - <<'PYEOF' 2>/dev/null || true
import sys
sys.path.insert(0, "utility/scripts")
try:
    import utility
    print(getattr(utility, "__version__", ""))
except Exception:
    print("")
PYEOF
)"
  dc_log "水电费代码版本 utility.__version__ = ${u_ver:-<未知>}"
fi

# ---------- 4. 单入口（8088）两个 Tab ----------
if dc_port_listening "$WEB_PORT"; then
  code_root="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:${WEB_PORT}/api/version" || echo 000)"
  [ "$code_root" = "200" ] || dc_die "单入口 :${WEB_PORT}/api/version 返回 ${code_root}（期望 200）"
  v_web="$(dc_http_field "http://127.0.0.1:${WEB_PORT}/api/version" version "$PY")"
  [ -z "$EXPECT_V" ] || [ "$v_web" = "$EXPECT_V" ] || dc_die "8088 上版本 ${v_web} ≠ 源码 ${EXPECT_V}（nginx 反代未生效）"

  # 未登录访问水电费 Tab：应 302 到统一登录页；登录页本身应 200
  util_code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:${WEB_PORT}/utility/" || echo 000)"
  login_code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:${WEB_PORT}/login.html" || echo 000)"
  case "$util_code" in
    302|200) dc_log "单入口 /utility/ -> ${util_code}（未登录跳登录页或已可访问）" ;;
    *) dc_die "单入口 /utility/ 返回 ${util_code}（期望 302 或 200）" ;;
  esac
  [ "$login_code" = "200" ] || dc_die "单入口 /login.html 返回 ${login_code}（期望 200）"
  dc_log "单入口两个 Tab OK: 购物 / (api/version=200) + 水电费 /utility/=${util_code} + /login.html=200"

  # HEAD 修复复核：0.7.2 之前 HEAD /utility/ 会 501
  head_code="$(curl -s -I -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:${WEB_PORT}/utility/" || echo 000)"
  [ "$head_code" != "501" ] || dc_die "HEAD /utility/ 仍返回 501（shared.http 的 HEAD 支持没生效）"
  dc_log "HEAD /utility/ -> ${head_code}（不再 501）"
else
  dc_warn "单入口端口 ${WEB_PORT} 未监听，跳过单入口复核（不改 nginx，请确认反代是否在跑）"
fi

# ---------- 5. MCP 冒烟：两个端点、同一把 Key ----------
INIT_BODY='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"deploy-all","version":"1"}}}'
mcp_probe() {
  local url="$1" label="$2" code v
  if [ -n "${SHOPLOG_API_TOKEN:-}" ]; then
    body="$(curl -s -m 10 -X POST "$url" -H "Authorization: Bearer $SHOPLOG_API_TOKEN" \
      -H "Content-Type: application/json" -d "$INIT_BODY" || true)"
    v="$(dc_json_field "$body" "result.serverInfo.version" "$PY")"
    [ -n "$v" ] || dc_die "$label MCP initialize 失败（响应: ${body:0:200}）"
    dc_log "$label MCP OK: serverInfo=${v}"
  else
    code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' -X POST "$url" \
      -H "Authorization: Bearer probe-invalid-token" -H "Content-Type: application/json" \
      -d "$INIT_BODY" || echo 000)"
    [ "$code" = "401" ] || dc_die "$label 无鉴权 MCP 应返回 401，实际 ${code}（若 302 说明被登录页拦截）"
    dc_log "$label MCP 端点可达（无效 Key -> 401 JSON）"
  fi
}
mcp_probe "http://127.0.0.1:${SHOP_PORT}/api/mcp" "购物侧直连"
if [ "$SKIP_UTILITY" = "0" ]; then
  mcp_probe "http://127.0.0.1:${UTIL_PORT}/api/mcp" "账单侧直连"
fi
if dc_port_listening "$WEB_PORT"; then
  mcp_probe "http://127.0.0.1:${WEB_PORT}/api/mcp" "购物侧单入口"
  [ "$SKIP_UTILITY" = "0" ] && mcp_probe "http://127.0.0.1:${WEB_PORT}/utility/api/mcp" "账单侧单入口"
fi

# ---------- 6. 数据库授权自检：按前缀逐表 GRANT ----------
# 单库靠表前缀隔离，漏 GRANT 只会在用户首次点击时抛 1142，所以部署必须主动核对：
# 每个账号对自己前缀下的**每张现存表**都要有写权限，对其他前缀只能只读。
dc_log "⑥ 数据库授权自检（前缀内可写 / 跨前缀只读）"
if [ -f "$SRC/scripts/check_db_grants.py" ]; then
  DAILYLOG_RUN_DIR="${DAILYLOG_RUN_DIR:-$HOME/myapp/dailylog}" \
  DAILYLOG_AUTH_CFG="${DAILYLOG_AUTH_CFG:-$APP_AUTH/config.local.json}" \
  DAILYLOG_SHOP_CFG="${DAILYLOG_SHOP_CFG:-$APP/config.local.json}" \
  DAILYLOG_UTIL_CFG="${DAILYLOG_UTIL_CFG:-$APP_UTIL/db_config.json}" \
    "$PY" "$SRC/scripts/check_db_grants.py" \
    || dc_die "数据库授权自检未通过：缺表/越权项见上方；修复方式为 root 执行 scripts/dailylog_p2_util_scope.sql"
  dc_log "授权自检通过（新增表后若报缺写权限，按前缀补 GRANT 或重跑 P2 脚本）"
else
  dc_warn "缺少 scripts/check_db_grants.py，跳过授权自检"
fi

# ---------- 7. 静态图片软链自检：site/images 必须可达 ----------
# 图片实体存运行目录（$APP/images、$APP_UTIL/images），对外由源码站点的 site/images
# 软链暴露：nginx 的 root 指向源码 site/，而运行目录与源码是分离的两处。
# 软链缺失或仍指向改名前的旧运行目录时，页面上的图片全部 404，但健康检查、
# 版本号、MCP 鉴权全都正常 —— 属于「部署通过但功能坏了」的静默故障，必须自检。
dc_log "⑦ 静态图片软链自检（site/images -> 运行目录 images）"
check_images_link() {
  local link="$1" target="$2" label="$3"
  if [ -d "$link" ]; then
    dc_log "$label 图片软链可达：${link} -> $(readlink "$link" 2>/dev/null || echo '(实体目录)')"
    return 0
  fi
  if [ "$CHECK_ONLY" = "1" ]; then
    dc_warn "$label 图片软链${link:+(断链: $link -> $(readlink "$link" 2>/dev/null || echo 无))}；去掉 --check-only 后部署会自动纠正为 $target"
    return 0
  fi
  if [ -L "$link" ]; then
    dc_warn "$label 图片软链断链（-> $(readlink "$link")），纠正为 $target"
  fi
  ln -sfn "$target" "$link" || dc_die "$label 图片软链创建失败：$link"
  [ -d "$link" ] || dc_die "$label 图片软链${link} 指向 $target 后仍不可达（运行目录是否存在？）"
  dc_log "$label 图片软链已就绪：${link} -> ${target}"
}
check_images_link "$SRC/site/images" "$APP/images" "购物"
if [ "$SKIP_UTILITY" = "0" ]; then
  check_images_link "$SRC/utility/site/images" "$APP_UTIL/images" "水电费"
fi

dc_log "DEPLOY_ALL_OK  版本 ${EXPECT_V}  ·  主站 :${SHOP_PORT}  ·  水电费 :${UTIL_PORT}  ·  单入口 :${WEB_PORT}"
