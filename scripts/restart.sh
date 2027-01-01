#!/bin/bash
# =============================================================================
# 重启两个服务（0.8.0）
#
# 与 deploy_all.sh 的区别：**不做**代码同步/迁移/schema/单测，只重启进程并复核。
# 适合「改了配置文件」「进程假死」「换端口」这类不需要重新部署的场景。
#
# 用法:
#   bash scripts/restart.sh                # 两个都重启（主站先、水电费后）
#   bash scripts/restart.sh dailylog-auth  # 只重启用户体系
#   bash scripts/restart.sh dailylog-shop  # 只重启购物
#   bash scripts/restart.sh dailylog-util  # 只重启水电费
#   （兼容旧名 shoppinglog / utilitylog）
#   bash scripts/restart.sh --no-wait      # 只下重启命令，不等健康检查
#
# 顺序必须主站在前：水电费启动后要拿主站的回环内部端点做鉴权，
# 主站没起来时水电费能起但所有页面都会 401/302 抖动。
#
# 退出码：0 全部就绪；非 0 表示某个服务没等到健康
# =============================================================================
set -uo pipefail

_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "$_SELF_DIR/.." && pwd)"
# shellcheck source=../shared/deploy_common.sh
. "$SRC/shared/deploy_common.sh"
DC_TAG="restart"

SHOP_PORT="${SHOPLOG_PORT:-8787}"
UTIL_PORT="${UL_AUTH_PORT:-8099}"
AUTH_PORT="${DAILYLOG_AUTH_PORT:-8786}"

TARGETS=()
WAIT=1
for arg in "$@"; do
  case "$arg" in
    --no-wait) WAIT=0 ;;
    shoppinglog|utilitylog) TARGETS+=("$arg") ;;
    -h|--help) sed -n '1,25p' "$0"; exit 0 ;;
    *) dc_die "未知参数: ${arg}（可选 shoppinglog / utilitylog / --no-wait）" ;;
  esac
done
if [ "${#TARGETS[@]}" -eq 0 ]; then
  TARGETS=(dailylog-auth dailylog-shop dailylog-util)
fi

mode="$(dc_sup_mode)"
[ "$mode" = "alive" ] || dc_die "supervisord 不可用（mode=${mode}）：请用 bash scripts/deploy_all.sh 走完整部署链路"

restart_one() {
  local prog="$1" port state
  local kind=""
  case "$prog" in
    dailylog-auth|auth)              prog="dailylog-auth"; kind="auth"; port="${AUTH_PORT:-8786}" ;;
    shoppinglog|dailylog-shop|shop)  prog="dailylog-shop"; kind="shop"; port="$SHOP_PORT" ;;
    utilitylog|dailylog-util|util)   prog="dailylog-util"; kind="util"; port="$UTIL_PORT" ;;
  esac
  state="$(dc_sup_prog_state "$prog" || true)"
  if [ -z "$state" ]; then
    dc_die "${prog} 未被 supervisord 纳管（conf.d/${prog}.ini 缺失？先跑 deploy_all.sh）"
  fi
  dc_log "重启 ${prog}（原状态 ${state}，端口 ${port}）"
  dc_sup restart "$prog" >/dev/null 2>&1 || dc_warn "supervisorctl restart ${prog} 返回非 0，继续等健康检查"
  if [ "$WAIT" = "1" ]; then
    case "$kind" in
      auth)
        dc_wait_http_code "$port" "/api/me" 401 20 1 \
          || dc_die "${prog} 重启后 /api/me 未返回 401：tail -50 ${DAILYLOG_AUTH_APP:-$HOME/myapp/dailylog/auth}/logs/server.log" ;;
      shop)
        dc_wait_http "http://127.0.0.1:${port}/api/health" 15 2 \
          || dc_die "${prog} 重启后健康检查失败：tail -50 ${SHOPLOG_APP:-$HOME/myapp/dailylog/shop}/logs/server.log" ;;
      util)
        dc_wait_http_code "$port" "/api/me" 401 20 1 \
          || dc_die "${prog} 重启后 /api/me 未返回 401：tail -50 ${UL_APP_DIR:-$HOME/myapp/dailylog/util}/auth_server.log" ;;
    esac
    dc_log "${prog} 已就绪（状态 $(dc_sup_prog_state "$prog" || true)）"
  fi
}

for t in "${TARGETS[@]}"; do
  restart_one "$t"
done

if [ "$WAIT" = "1" ]; then
  PY="$(dc_resolve_python "" "${SHOPLOG_PY:-}")" || PY="$(command -v python3 || echo /usr/bin/python3)"
  v="$(dc_json_field "$(curl -s -m 3 "http://127.0.0.1:${SHOP_PORT}/api/version" 2>/dev/null || true)" version "$PY")"
  dc_log "主站版本: ${v:-<空>}（源码 VERSION=$(cat "$SRC/VERSION" 2>/dev/null || echo '?')）"
  dc_log "RESTART_OK ${TARGETS[*]}"
fi
