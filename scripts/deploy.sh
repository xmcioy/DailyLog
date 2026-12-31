#!/bin/bash
# =============================================================================
# ShoppingLog 一键部署/升级脚本
#   程序源码: $HOME/project/DailyLog   （git 仓库，仅代码与文档）
#   运行数据: $HOME/myapp/dailylog/shop   （配置/数据库/图片/日志，升级不触碰）
#
# 用法:
#   bash scripts/deploy.sh                升级（默认）：拉取后重启本地服务，数据不动
#   bash scripts/deploy.sh --install      首次部署：建运行目录/生成配置/初始化MySQL/启动
#   bash scripts/deploy.sh --init-db      初始化 MySQL 库与专属用户（需 MYSQL_ROOT_PASS）
#   bash scripts/deploy.sh --restart      同默认升级
#
# 环境变量（可选）:
#   SHOPLOG_SRC      源码目录    默认 $HOME/project/DailyLog
#   SHOPLOG_APP      运行目录    默认 $HOME/myapp/dailylog/shop
#   SHOPLOG_PORT     服务端口    默认 8787
#   SHOPLOG_PY       解释器路径  默认 PATH 上的 python3（MySQL 模式必须装 pymysql）
#   MYSQL_ROOT_PASS  MySQL root 密码（仅 --init-db 需要）
# =============================================================================
set -euo pipefail

# 公共部署函数：Python 解释器选择 / supervisord 判活 / 健康探针（0.8.0 三处合一）
_DEPLOY_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../shared/deploy_common.sh
. "$_DEPLOY_SELF_DIR/../shared/deploy_common.sh"
DC_TAG="deploy"

SRC="${SHOPLOG_SRC:-$HOME/project/DailyLog}"
APP="${SHOPLOG_APP:-$HOME/myapp/dailylog/shop}"
PORT="${SHOPLOG_PORT:-8787}"
PY="${SHOPLOG_PY:-$(command -v python3 || echo python3)}"

log() { echo "[deploy] $*"; }
die() { echo "[deploy] ERROR: $*" >&2; exit 1; }

# ---------- 前置校验 ----------
[ -d "$SRC" ]            || die "源码目录不存在: $SRC"
[ -f "$SRC/scripts/server.py" ] || die "未找到 scripts/server.py，请确认源码路径: $SRC"
[ -f "$SRC/config.example.json" ] || die "缺少 config.example.json"

# ---------- 读取运行配置（JSON 解析，缺文件则回退默认） ----------
read_cfg() {
  "$PY" - "$APP/config.local.json" <<'PYEOF'
import json, sys
try:
    cfg = json.load(open(sys.argv[1]))["db"]
except Exception:
    cfg = {}
print(cfg.get("engine", "sqlite"))
print(cfg.get("host", "127.0.0.1"))
print(cfg.get("port", "3306"))
print(cfg.get("user", ""))
print(cfg.get("password", ""))
print(cfg.get("database", "shoppinglog"))
PYEOF
}

ENGINE=sqlite; DB_HOST=127.0.0.1; DB_PORT=3306; DB_USER=""; DB_PASS=""; DB_NAME="shoppinglog"
if [ -f "$APP/config.local.json" ]; then
  read -r ENGINE DB_HOST DB_PORT DB_USER DB_PASS DB_NAME < <(read_cfg)
fi

# ---------- 模式: --init-db（建库/建专属用户；表由程序启动时自动创建） ----------
if [ "${1:-}" = "--init-db" ]; then
  [ "$ENGINE" = "mysql" ] || die "当前 engine=${ENGINE}，无需初始化 MySQL"
  [ -n "${MYSQL_ROOT_PASS:-}" ] || die "需要 MYSQL_ROOT_PASS（MySQL root 密码）"
  [ -n "$DB_USER" ] || die "config.local.json 缺少 db.user"
  [ -n "$DB_PASS" ] || die "config.local.json 缺少 db.password"
  MYSQL="$(command -v mysql || echo /opt/homebrew/bin/mysql)"
  MYSQL_PWD="$MYSQL_ROOT_PASS" "$MYSQL" -h"$DB_HOST" -P"$DB_PORT" -uroot <<SQL 2>/dev/null
CREATE DATABASE IF NOT EXISTS \`$DB_NAME\` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER IF NOT EXISTS '$DB_USER'@'%' IDENTIFIED BY '$DB_PASS';
CREATE USER IF NOT EXISTS '$DB_USER'@'localhost' IDENTIFIED BY '$DB_PASS';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'%';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'localhost';
FLUSH PRIVILEGES;
SQL
  log "MySQL 库/用户已就绪: $DB_NAME / ${DB_USER}（表结构由程序启动时自动创建）"
  exit 0
fi

# ---------- 模式: --install（首次部署） ----------
if [ "${1:-}" = "--install" ]; then
  log "首次部署，创建运行目录: $APP"
  mkdir -p "$APP/data" "$APP/images" "$APP/exports" "$APP/logs"
  if [ ! -f "$APP/config.local.json" ]; then
    cp "$SRC/config.example.json" "$APP/config.local.json"
    log "已生成 $APP/config.local.json，请按需编辑 db 配置后再启动"
  fi
  # 站点图片软链（源码不存图片；git 不跟踪此链接）
  if [ ! -e "$SRC/site/images" ]; then
    ln -s "$APP/images" "$SRC/site/images"
    log "已建立软链 site/images -> $APP/images"
  fi
  if [ "$ENGINE" = "mysql" ] && [ -n "${MYSQL_ROOT_PASS:-}" ]; then
    bash "$0" --init-db
  elif [ "$ENGINE" = "mysql" ]; then
    log "engine=mysql 且未提供 MYSQL_ROOT_PASS，跳过建库；可执行: MYSQL_ROOT_PASS=xxx bash scripts/deploy.sh --init-db"
  fi
fi

# ---------- 升级/重启服务 ----------
# 前置检查：MySQL 模式必须有 pymysql，否则一重启就把线上打挂（ModuleNotFoundError）。
# 解释器选择策略统一在 shared/deploy_common.sh（uv 3.14 优先——与 supervisor ini 里的
# command 一致，避免「部署脚本用 3.11、服务跑 3.14」；MySQL 还要求 import pymysql 通过）：
# PATH 上的 python3 未必装了这个包，dc_resolve_python 会逐个候选验证，都不行就中止。
if [ "$ENGINE" = "mysql" ]; then
  if ! PY="$(dc_resolve_python pymysql "")"; then
    die "engine=mysql 但找不到带 pymysql 的解释器。请先 'python3 -m pip install pymysql'，或用 SHOPLOG_PY 指定带该模块的解释器。"
  fi
  log "解释器: ${PY}（已确认带 pymysql）"
else
  if ! PY="$(dc_resolve_python "" "")"; then
    die "找不到可用的 python3 解释器"
  fi
fi

log "升级部署: 重启服务 (port $PORT)"

# 托管方式优先级：supervisor > LaunchAgent > 双 fork 守护进程。
# 本机统一用 supervisord 托管各服务（配置目录 $HOME/myapp/supervisor，
# 服务 ini 放 conf.d/），所以只要 supervisord 活着，就走 supervisorctl 重启，
# 不再自己 nohup/double-fork —— 否则会出现两个进程抢同一个端口、谁也不负责拉活。
#
# 探测规则（0.6.41 修正，别改回去）：
#   · supervisord 活着？→ `supervisorctl pid` 返回 0。**不要**用 `supervisorctl status`（全量）
#     的返回码：只要有别的程序是 STOPPED（本机的 scan-9092 / scanconf-9094 平时就是 STOPPED），
#     全量 status 返回 3，会被误判成"supervisor 不可用"而错误回退 double-fork 抢 8787 端口。
#   · 程序是否已纳管？→ 看 `supervisorctl status <PROG>` 的**输出首字段**是否为程序名
#     （未纳管输出 "<PROG>: ERROR (no such process)"，返回码 4）。
#   · 只有 supervisorctl/配置真的缺失，或 supervisord 真没在跑，才回退 double-fork，
#     并且两条回退提示要能区分「没找到 supervisor」与「supervisord 没在跑」。
LABEL="com.meria.shoppinglog"
DOMAIN="gui/$(id -u)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PROG="${DAILYLOG_SHOP_PROG:-dailylog-shop}"
AUTH_PROG="${DAILYLOG_AUTH_PROG:-dailylog-auth}"
SUP_CONF="${SHOPLOG_SUPERVISOR_CONF:-$HOME/myapp/supervisor/supervisord.conf}"
SUP_CTL="${SHOPLOG_SUPERVISOR_CTL:-}"
mkdir -p "$APP/logs"
cd "$SRC"

# supervisorctl / 判活 / 状态：实现统一在 shared/deploy_common.sh（0.8.0）
# 这里只保留本脚本沿用的变量名与函数名，避免大改调用点。
SUP_CTL="$(dc_find_supervisorctl || true)"
sup() { dc_sup "$@"; }
sup_alive() { dc_sup_alive; }
sup_prog_state() { dc_sup_prog_state "$PROG"; }

# 等健康检查通过（服务刚被拉起时给点时间，最多 ~30s）
wait_health() { dc_wait_http "http://127.0.0.1:$PORT/api/health" 15 2; }

if [ -z "$SUP_CTL" ] || [ ! -x "$SUP_CTL" ] || [ ! -f "$SUP_CONF" ]; then
  # 真的没有 supervisor：明确说清楚是"找不到工具/配置"，而不是"没在跑"
  # （注意用 if 而不是 `[ ] && log`：脚本开了 set -e，AND 列表整体返回假会直接把脚本带走）
  if [ -f "$SUP_CONF" ]; then
    log "提示: 找到 ${SUP_CONF}，但没找到可执行的 supervisorctl（PATH/环境变量都没有），本次按老方式启动"
  else
    log "提示: 没有 ${SUP_CONF}，本机未使用 supervisord 托管，本次按老方式启动"
  fi
  SUP_MODE="none"
elif sup_alive; then
  SUP_MODE="alive"
else
  SUP_MODE="dead"
  log "提示: 找到 supervisorctl 与 ${SUP_CONF}，但 supervisord 没在跑（supervisorctl pid 探测失败），本次按老方式启动"
fi

# 自检出口：SHOPLOG_DEPLOY_PROBE=1 时只打印探测结论就退出（供 run_tests.py 与人工排障用，
# 不 restart、不 kill、不落任何东西）。探测逻辑只有这一份，测试验的就是真实判据。
if [ "${SHOPLOG_DEPLOY_PROBE:-0}" = "1" ]; then
  printf 'sup_mode=%s\nprog_state=%s\n' "$SUP_MODE" "$(sup_prog_state)"
  exit 0
fi

if [ "$SUP_MODE" = "alive" ]; then
  MANAGED_BY="supervisor:$PROG"
  PROG_STATE="$(sup_prog_state)"
  if [ -n "$PROG_STATE" ]; then
    log "supervisor 托管中（${PROG} 当前 ${PROG_STATE}，supervisord pid $(sup pid 2>/dev/null || echo '?')），执行 supervisorctl restart $PROG"
    if ! sup restart "$PROG" >/dev/null 2>&1; then
      log "WARN: supervisorctl restart 返回非 0（可能还在启动），继续等健康检查"
    fi
  else
    # 首次纳管：先放掉占着 8787 的旧进程，否则新进程起不来会一直重试
    PID=$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)
    if [ -n "$PID" ]; then
      kill "$PID" 2>/dev/null || true
      sleep 2
      log "已停止旧进程 $PID"
    fi
    log "supervisord 在跑，但 ${PROG} 未纳管（无该 program 配置或刚改过 ini），执行 reread + update 纳管"
    sup reread >/dev/null 2>&1
    sup update >/dev/null 2>&1
    PROG_STATE="$(sup_prog_state)"
    if [ -n "$PROG_STATE" ]; then
      log "纳管完成：${PROG} 状态 ${PROG_STATE}"
    else
      die "supervisord 在跑，但 ${PROG} 仍未被纳管：请确认 $HOME/myapp/supervisor/conf.d/${PROG}.ini 存在且 [program:${PROG}] 的 command/directory 正确，然后重跑部署"
    fi
  fi
else
  MANAGED_BY="double-fork"
  PID=$(lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null || true)
  if [ -n "$PID" ]; then
    kill "$PID" 2>/dev/null || true
    sleep 1
    log "已停止旧进程 $PID"
  fi
  # 双 fork 守护进程：nohup 只忽略 SIGHUP，父进程组被回收时仍会被带走
  # （那样会出现"DEPLOY_OK 通过、两秒后服务没了"）
  SHOPLOG_ROOT="$APP" SHOPLOG_LOG="$APP/logs/server.log" SHOPLOG_CWD="$SRC" \
    "$PY" scripts/start_daemon.py scripts/server.py --port "$PORT" >/dev/null
  sleep 2
  if [ -f "$PLIST" ]; then
    log "提示: 检测到 ${PLIST}，本机已改用 supervisord 托管，$PLIST 可以删掉避免两套托管打架"
  fi
fi

# 同一份代码的另一个角色进程（dailylog-auth）也要重启，否则用户体系仍跑旧代码：
# 两个 program 都执行 scripts/server.py，只是 DAILYLOG_ROLE 不同。
if [ "$SUP_MODE" = "alive" ]; then
  AUTH_STATE="$(dc_sup_prog_state "$AUTH_PROG" || true)"
  if [ -n "$AUTH_STATE" ]; then
    log "同步重启 ${AUTH_PROG}（当前 ${AUTH_STATE}）"
    sup restart "$AUTH_PROG" >/dev/null 2>&1 || log "WARN: ${AUTH_PROG} 重启返回非 0（可能还在启动）"
    if dc_wait_http_code 8786 "/api/me" 401 20 1; then
      log "${AUTH_PROG} 已就绪（/api/me -> 401）"
    else
      log "WARN: ${AUTH_PROG} 重启后 /api/me 未按预期返回 401"
    fi
  else
    log "提示: ${AUTH_PROG} 未纳管，跳过同步重启"
  fi
fi

# 最终校验：supervisor 重启后进程可能还在起来，这里轮询而不是一锤子买卖
if wait_health; then
  log "DEPLOY_OK  http://127.0.0.1:$PORT/api/health （托管方式: ${MANAGED_BY}）"
else
  log "DEPLOY_FAIL 最近日志:"
  tail -20 "$APP/logs/server.log" >&2
  exit 1
fi

# ---------- 版本号核验（版本号唯一来源：$SRC/VERSION） ----------
EXPECT_V="$(cat "$SRC/VERSION" 2>/dev/null || echo "")"
GOT_V="$(curl -s "http://127.0.0.1:$PORT/api/version" | "$PY" -c 'import json,sys
try: print(json.load(sys.stdin).get("version",""))
except Exception: print("")')"
log "版本: 源码 VERSION=$EXPECT_V / 线上 /api/version=$GOT_V"
[ -n "$EXPECT_V" ] && [ "$EXPECT_V" = "$GOT_V" ] || die "线上版本与源码 VERSION 不一致（源码 $EXPECT_V ≠ 线上 ${GOT_V}），部署未生效"

# ---------- 对外端口（nginx 8088）复核：前端 + MCP 必须都能在 8088 取到 ----------
# 公网只转发 8088，所以前端页面和 MCP 端点都必须挂在 8088 上，否则域名访问不到。
WEB_PORT="${SHOPLOG_WEB_PORT:-8088}"
if ! curl -s -o /dev/null -m 3 "http://127.0.0.1:$WEB_PORT/" 2>/dev/null; then
  log "WARN: $WEB_PORT 无响应（nginx 未监听？），域名将访问不到前端与 MCP，请检查 nginx"
else
  V8088="$(curl -s -m 5 "http://127.0.0.1:$WEB_PORT/api/version" | "$PY" -c 'import json,sys
try: print(json.load(sys.stdin).get("version",""))
except Exception: print("")')"
  [ "$V8088" = "$EXPECT_V" ] || die "8088 上 /api/version=$V8088 与源码 $EXPECT_V 不一致（nginx 反代未生效）"

  # MCP：有 Token 就做真实 initialize，否则只验"端点没被 auth_request 302 吞掉"
  if [ -n "${SHOPLOG_API_TOKEN:-}" ]; then
    MCP_RES="$(curl -s -m 10 -X POST "http://127.0.0.1:$WEB_PORT/api/mcp" \
      -H "Authorization: Bearer $SHOPLOG_API_TOKEN" -H "Content-Type: application/json" \
      -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"deploy","version":"1"}}}')"
    MCP_V="$(printf '%s' "$MCP_RES" | "$PY" -c 'import json,sys
try: print(json.load(sys.stdin)["result"]["serverInfo"]["version"])
except Exception: print("")')"
    [ "$MCP_V" = "$EXPECT_V" ] || die "8088 上 /api/mcp 未返回正确版本（得到 '$MCP_V'），响应: ${MCP_RES:0:200}"
    log "8088 复核 OK: 前端 + /api/version + /api/mcp（MCP serverInfo v${MCP_V}）"
  else
    CODE="$(curl -s -o /tmp/shoplog_mcp_probe.txt -w '%{http_code}' -m 10 -X POST "http://127.0.0.1:$WEB_PORT/api/mcp" \
      -H "Authorization: Bearer probe-invalid-token" -H "Content-Type: application/json" \
      -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"deploy","version":"1"}}}' || echo 000)"
    if [ "$CODE" = "401" ]; then
      log "8088 复核 OK: 前端 + /api/version + /api/mcp 端点可达（无效 Token 正确返回 401 JSON，未被登录页 302 吞掉）"
    else
      die "8088 上 /api/mcp 异常：HTTP ${CODE}（期望 401 JSON；若为 302 说明被 auth_request 拦截，MCP 客户端会收到登录页 HTML）"
    fi
  fi
fi
