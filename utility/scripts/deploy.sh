#!/usr/bin/env bash
# ============================================================
# UtilityLog 一键部署 / 升级脚本（0.4.1）
#
# 两种模式：
#   install  首次部署：解析 MySQL 连接 → 建库建表 → 同步源码到运行目录
#            → 生成 db_config.json → 配置并加载 launchd → 启动并验证
#   upgrade  升级：git pull 拉最新源码 → 同步源码到运行目录（排除运行数据与凭据）
#            → 幂等 schema 变更 + 数据迁移 → 重启服务 → 验证 → 端到端回归
#
# 设计要点：
#   - 数据与程序分离：程序（源码）与运行数据（data/ images/ 凭据/日志）分目录，
#     升级只替换程序，不触碰运行数据与凭据。
#   - 变量尽量用 $HOME 与环境变量，不硬编码用户路径。
#   - 幂等：重复执行 install / upgrade 均安全。
#   - 必须验证可用才允许发布：先 HTTP 探活，再用临时数据跑端到端回归
#     （UL_SKIP_E2E=1 可跳过，但不推荐）。
#   - launchd 不可用时（无 GUI 会话上下文的 SSH / CI / 自动化环境）
#     自动回退为独立后台进程，保证服务真的起来了而不是谎报成功。
#
# 用法：
#   ./deploy.sh install          # 首次部署（需 root 密码建库建用户）
#   ./deploy.sh upgrade          # 升级（git pull + 同步 + 重启）
# 环境变量（均可覆盖默认值）：
#   UL_MONOREPO_DIR  UL_REPO_DIR  UL_APP_DIR  UL_DB_NAME  UL_DB_USER  UL_DB_PASS
#   UL_SHOPLOG_AUTH_BASE  UL_INTERNAL_AUTH_TOKEN  UL_SHOPLOG_CONFIG
#   UL_MYSQL_HOST  UL_MYSQL_PORT  UL_MYSQL_ROOT_USER  UL_MYSQL_ROOT_PASS
#   UL_AUTH_PORT  UL_NGINX_PORT
# ============================================================
set -euo pipefail

# 公共部署函数（Python 解释器 / supervisord 判活 / 健康探针）：0.8.0 与主站共用一份
_UL_DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../shared/deploy_common.sh
. "$_UL_DEPLOY_DIR/../../shared/deploy_common.sh"
DC_TAG="deploy-utility"

# ---------- 路径与环境（$HOME 推导，不硬编码用户名） ----------
# 0.7.0 起本子系统并入了 ShoppingLog 的 monorepo，源码位置从
# $HOME/project/UtilityLog 变成 $HOME/project/DailyLog/utility。
# 0.8.1 起老独立仓库已删除，回退分支同时移除：路径不对时直接报错，
# 而不是悄悄跑起一份可能已经过期的老代码（那样最难排查）。
MONOREPO_DIR="${UL_MONOREPO_DIR:-$HOME/project/DailyLog}"
REPO_DIR="${UL_REPO_DIR:-$MONOREPO_DIR/utility}"
if [ ! -f "$REPO_DIR/auth_server.py" ]; then
  echo "[deploy-error] 未找到 $REPO_DIR/auth_server.py" >&2
  echo "[deploy-error] 源码已并入 monorepo（$MONOREPO_DIR/utility），独立仓库 ~/project/UtilityLog 已废弃" >&2
  echo "[deploy-error] 如源码在别处，请显式指定：UL_REPO_DIR=/path/to/ShoppingLog/utility bash scripts/deploy.sh" >&2
  exit 1
fi
APP_DIR="${UL_APP_DIR:-$HOME/myapp/dailylog/util}"

# ---------- Python 解释器（0.6.1：全链路统一 3.14） ----------
# ⚠️ 服务托管（supervisord / launchd / 独立进程）、迁移脚本、单元测试、E2E
#    必须使用同一个解释器。历史上 ini/plist 各自写死 /usr/bin/python3（系统 3.9），
#    导致「代码按 3.14 写、服务仍跑 3.9」的分裂状态 —— 统一从 resolve_python 取。
# 优先级：UL_PYTHON 显式指定 > uv 管理的 cpython-3.14 > PATH 上的 python3.14 > 系统 python3
resolve_python() {
  # 策略统一在 shared/deploy_common.sh：UL_PYTHON 显式指定 > uv 的 cpython-3.14
  # > PATH 上的 python3.14 > Marvis 内置 runtime > 系统 python3。
  dc_resolve_python "" "${UL_PYTHON:-}"
}
PY="$(resolve_python)"
# launchd 标签由当前用户名派生（可用 UL_LAUNCHD_LABEL 覆盖），不硬编码具体用户名
LAUNCHD_LABEL="${UL_LAUNCHD_LABEL:-com.$(id -un).utility-auth}"
PLIST="$HOME/Library/LaunchAgents/$LAUNCHD_LABEL.plist"

DB_NAME="${UL_DB_NAME:-dailylog}"
DB_USER="${UL_DB_USER:-ul_app}"
DB_PASS="${UL_DB_PASS:-}"
MYSQL_HOST="${UL_MYSQL_HOST:-127.0.0.1}"
MYSQL_PORT="${UL_MYSQL_PORT:-9306}"
MYSQL_ROOT_USER="${UL_MYSQL_ROOT_USER:-root}"
MYSQL_ROOT_PASS="${UL_MYSQL_ROOT_PASS:-}"
AUTH_PORT="${UL_AUTH_PORT:-8099}"
NGINX_PORT="${UL_NGINX_PORT:-8088}"
# 独立进程模式（launchd 不可用时）的 PID 记录文件
PIDFILE="$APP_DIR/.auth_server.pid"

# ---------- supervisord 托管（0.5.5） ----------
# 本机统一用中心化 supervisord 托管各服务（与 ShoppingLog 同一约定）：
#   主配置 $HOME/myapp/supervisor/supervisord.conf，服务 ini 放 conf.d/*.ini，
#   9001 Web 面板，supervisord 自身由 launchd（com.<user>.supervisord）开机自启。
# deploy.sh 只负责：往 conf.d/ 写 dailylog-util.ini + reread/update/restart，
# 绝不另起第二个 supervisord 实例（否则两套托管抢 8099 端口）。
# 没有中心化 supervisord 的机器 → 回退 launchd → 独立守护进程链路。
SUP_CONF="${UL_SUPERVISOR_CONF:-$HOME/myapp/supervisor/supervisord.conf}"
SUP_PROG="dailylog-util"

# 找 supervisorctl：环境变量 > supervisor 自带的那个（uv 3.14） > PATH 上的
find_supctl() {
  # 实现统一在 shared/deploy_common.sh（环境变量 > uv 自带 > PATH）
  dc_find_supervisorctl
}

sup() {
  dc_sup "$@"
}

# 中心化 supervisord 是否活着（能应答 pid 查询）
supervisor_alive() {
  # 只认 supervisorctl pid（不能看全量 status 的返回码：STOPPED 会把整体置 3）
  dc_sup_alive
}

# 往 conf.d/ 写 dailylog-util.ini（仅在不存在时生成）
#
# 0.8.30：
#   · 程序名由 utilitylog 改为 dailylog-util —— 旧名会和改名后的 dailylog-util.ini
#     同时被纳管，两个进程抢同一个 8099，后起的那个必然进 BACKOFF。
#   · 已存在的 ini **不再覆盖**：那份配置含本机人工维护的内部共享密钥与源码仓 cwd，
#     部署脚本重写只会把它改坏。
#   · 首次生成时 cwd 指向源码仓 REPO_DIR（shared/ 在仓库根，以运行目录为 cwd 会
#     直接 ModuleNotFoundError: No module named 'shared'）。
write_supervisor_program() {
  local ini_dir ini tok extra
  ini_dir="$(dirname "$SUP_CONF")/conf.d"
  mkdir -p "$ini_dir"
  ini="$ini_dir/$SUP_PROG.ini"
  if [ -f "$ini" ]; then
    log "supervisord 配置已存在，保持不动: $ini"
    return 0
  fi
  tok=""
  if [ -f "$APP_DIR/auth_config.json" ]; then
    tok="$("$PY" -c 'import json,sys;print(json.load(open(sys.argv[1])).get("internal_token",""))' \
      "$APP_DIR/auth_config.json" 2>/dev/null || true)"
  fi
  extra=""
  [ -n "$tok" ] && extra=",DAILYLOG_INTERNAL_TOKEN=\"$tok\""
  cat > "$ini" <<EOF
; DailyLog 水电费服务（${SUP_PROG}）—— 监听 127.0.0.1:${AUTH_PORT}
; 数据/配置/图片: $APP_DIR ；源码（cwd）: ${REPO_DIR}（shared/ 在仓库根，必须以其为 cwd）
; 由 deploy.sh 首次生成；手动: supervisorctl -c $SUP_CONF restart ${SUP_PROG}
; 认证统一走 dailylog-auth（8786）；内部共享密钥在 $APP_DIR/auth_config.json

[program:${SUP_PROG}]
command=$PY auth_server.py
directory=$REPO_DIR
environment=DAILYLOG_UTIL_DIR="$APP_DIR",DAILYLOG_UTIL_PORT="${AUTH_PORT}",DAILYLOG_UTIL_BACKEND="mysql",DAILYLOG_UTIL_PREFIX="/utility",DAILYLOG_AUTH_BASE="${UL_SHOPLOG_AUTH_BASE:-http://127.0.0.1:8786}",PYTHONUNBUFFERED="1"$extra
autostart=true
autorestart=true
startsecs=3
startretries=20
stopsignal=TERM
stopwaitsecs=15
stopasgroup=true
killasgroup=true
stdout_logfile=$APP_DIR/auth_server.log
stdout_logfile_maxbytes=50MB
stdout_logfile_backups=3
redirect_stderr=true
EOF
  log "已写入 supervisord 服务配置: $ini"
}

# 同步源码时排除的运行时产物 / 凭据 / 日志（升级必须保留）
# 原则：运行目录只放「程序副本 + 运行数据 + 凭据」，
#       不放本机协作文件（AGENTS.md / .agent-sync/ / .workbuddy/）。
RSYNC_EXCLUDES=(
  --exclude='.git/'
  --exclude='data/'
  --exclude='images/'
  --exclude='entries/'
  --exclude='temp*'
  --exclude='site/data.js'
  --exclude='db_config.json'
  --exclude='auth_config.json'
  --exclude='backups/'   # 迁移/导入脚本的自动备份（0.8.0：--delete 会误删）
  --exclude='.auth_tokens.json'
  --exclude='.htpasswd'
  --exclude='*.log'
  --exclude='*.bak'
  --exclude='__pycache__/'
  --exclude='.DS_Store'
  --exclude='skill/'
  --exclude='.workbuddy/'
  --exclude='.agent-sync/'
  --exclude='AGENTS.md'
)

log()  { printf '\033[1;34m[deploy]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[deploy-warn]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[deploy-error]\033[0m %s\n' "$*" >&2; exit 1; }

need_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少命令: $1（请先安装）"; }

# 本地 HTTP 探测必须绕过代理：
# 环境里若设置了 HTTP_PROXY/http_proxy，curl 会把 127.0.0.1 的请求也发给代理，
# 结果拿到 502 而不是真实响应 —— 会让「服务不可用」的误判掩盖真正的问题。
http_code() {
  curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 8 \
    "http://127.0.0.1:$1$2" 2>/dev/null || echo 000
}

# 状态码 + Location（统一登录入口验证用：未登录页面请求应 302 到 /login.html?next=...）
# 输出 "code<TAB>location"，缺 Location 时只有 code。
http_code_loc() {
  curl -s --noproxy '*' -o /dev/null -D - -w '%{http_code}' --max-time 8 \
    "http://127.0.0.1:$1$2" 2>/dev/null \
    | tr -d '\r' | awk 'BEGIN{c="000";l=""}
        /^HTTP\//{c=$2}
        /^[Ll]ocation:/{sub(/^[Ll]ocation:[ \t]*/,"");l=$0}
        END{print c"\t"l}'
}

# POST 版状态码（MCP 端点验证用：未鉴权 POST /mcp 期望 401）
post_code() {
  curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 8 \
    -X POST -H 'Content-Type: application/json' -d '{}' \
    "http://127.0.0.1:$1$2" 2>/dev/null || echo 000
}

# 仅探测 TCP 端口是否可连（不依赖 curl）
port_open() {
  "$PY" -c "
import socket,sys
s=socket.socket(); s.settimeout(1.0)
try:
    s.connect(('127.0.0.1', int(sys.argv[1]))); sys.exit(0)
except Exception:
    sys.exit(1)
finally:
    s.close()
" "$1"
}

# 探测 mysql 客户端（PATH 可能不含 /opt/homebrew/bin）
detect_mysql() {
  local c
  for c in "$(command -v mysql 2>/dev/null)" /opt/homebrew/bin/mysql /usr/local/bin/mysql /usr/bin/mysql; do
    [ -x "$c" ] && { MYSQL_CLI="$c"; return 0; }
  done
  die "未找到 mysql 客户端，请安装（brew install mysql）"
}
MYSQL_CLI=""

# 确保运行解释器（$PY，3.14）具备运行依赖
ensure_python_deps() {
  if ! "$PY" -c "import pymysql" >/dev/null 2>&1; then
    log "安装 python 依赖 pymysql（用户级）..."
    "$PY" -m pip install --user --quiet pymysql || die "pymysql 安装失败"
  fi
  "$PY" -c "import pymysql" >/dev/null 2>&1 || die "pymysql 仍不可用，请手动安装"
  # pypdf 是「账单上传识别」的可选依赖（0.5.0）：缺失时功能降级提示，不阻塞部署
  if ! "$PY" -c "import pypdf" >/dev/null 2>&1; then
    log "安装 python 可选依赖 pypdf（账单 PDF 识别）..."
    "$PY" -m pip install --user --quiet pypdf \
      || warn "pypdf 安装失败，网页上传 PDF 识别不可用（图片识别不受影响）"
  fi
}

usage() {
  cat <<'EOF'
UtilityLog deploy.sh 0.5.4

用法:
  ./deploy.sh install    首次部署（建库建表 + 安装程序 + 配置服务 + 验证 + 端到端回归）
  ./deploy.sh upgrade    升级（git pull + 同步程序 + schema 变更与迁移
                          + 重启 + 验证 + 端到端回归）

服务托管优先级（0.5.4）：supervisord（已装则自动接管，supervisorctl status dailylog-util
可查状态）→ launchd → 独立守护进程。supervisord 自身的开机自启 plist 由 upgrade
自动生成到 ~/Library/LaunchAgents/，注册命令见升级输出提示。

升级/部署的硬性顺序：先跑本脚本且看到「全部通过 ✅」，再提交源码。
未经验证的版本不得发布。

环境变量:
  UL_MONOREPO_DIR       合并后的仓库根（默认 $HOME/project/DailyLog）
  UL_REPO_DIR           本源码目录（默认 $UL_MONOREPO_DIR/utility）
  UL_SHOPLOG_AUTH_BASE  统一认证主站地址（默认 http://127.0.0.1:8787）
  UL_INTERNAL_AUTH_TOKEN 内部共享密钥（默认从主站 config.local.json 读取）
  UL_SHOPLOG_CONFIG     主站运行配置路径（默认 $HOME/myapp/dailylog/shop/config.local.json）
  UL_APP_DIR            运行目录（默认 $HOME/myapp/dailylog/util）
  UL_DB_NAME            数据库名（默认 dailylog）
  UL_DB_USER            低权限应用账号（默认 ul_app）
  UL_DB_PASS            应用账号密码（install 未指定则自动生成）
  UL_MYSQL_HOST          MySQL 主机（默认 127.0.0.1）
  UL_MYSQL_PORT          MySQL 端口（默认 9306）
  UL_MYSQL_ROOT_USER    MySQL 管理账号（默认 root）
  UL_MYSQL_ROOT_PASS    MySQL 管理密码（install 必填，交互输入或环境变量）
  UL_AUTH_PORT          auth_server 监听端口（默认 8099）
  UL_NGINX_PORT         nginx 单入口端口（默认 8088，仅用于验证）
  UL_SKIP_E2E           设为 1 可跳过端到端回归（仅限排障，默认不跳过）
EOF
}

# ---------- 工具函数 ----------

mysql_root() {
  # 用管理账号执行 SQL（密码从环境变量或交互输入）
  if [ -z "$MYSQL_ROOT_PASS" ]; then
    read -rsp "请输入 MySQL $MYSQL_ROOT_USER 密码: " MYSQL_ROOT_PASS
    echo
  fi
  MYSQL_PWD="$MYSQL_ROOT_PASS" "$MYSQL_CLI" -h"$MYSQL_HOST" -P"$MYSQL_PORT" -u"$MYSQL_ROOT_USER" "$@"
}

mysql_app() {
  MYSQL_PWD="$DB_PASS" "$MYSQL_CLI" -h"$MYSQL_HOST" -P"$MYSQL_PORT" -u"$DB_USER" "$@"
}

sync_source() {
  # 源码 → 运行目录；排除运行数据 / 凭据 / 日志
  mkdir -p "$APP_DIR"
  log "同步源码到运行目录: $APP_DIR"
  rsync -a --delete "${RSYNC_EXCLUDES[@]}" "$REPO_DIR/" "$APP_DIR/"
}

link_images() {
  # 站点静态模板在运行目录的 site/ 下，账单截图在运行目录的 images/ 下。
  # 用软链把 site/images 指向 images/，使网页里的 images/<YYYY-MM>/xxx.jpg 可访问。
  # 软链是运行期产物，不随源码入库（.gitignore 已排除 site/images）。
  local site_dir="$APP_DIR/site" img_dir="$APP_DIR/images"
  mkdir -p "$site_dir" "$img_dir"
  if [ -L "$site_dir/images" ]; then
    local cur
    cur=$(readlink "$site_dir/images")
    if [ "$cur" = "$img_dir" ]; then
      log "site/images 软链已就绪"
      return 0
    fi
    rm -f "$site_dir/images"
  elif [ -e "$site_dir/images" ]; then
    # 是真实目录而非软链：备份后重建，避免覆盖用户已有数据
    warn "site/images 是真实目录（非软链），已备份为 site/images.bak-*"
    mv "$site_dir/images" "$site_dir/images.bak-$(date '+%Y%m%d%H%M%S')"
  fi
  ln -s "$img_dir" "$site_dir/images"
  log "已创建软链: site/images -> $img_dir"
}

write_db_config() {
  cat > "$APP_DIR/db_config.json" <<EOF
{
  "backend": "mysql",
  "mysql": {
    "host": "$MYSQL_HOST",
    "port": $MYSQL_PORT,
    "user": "$DB_USER",
    "password": "$DB_PASS",
    "database": "$DB_NAME",
    "charset": "utf8mb4"
  }
}
EOF
  chmod 600 "$APP_DIR/db_config.json"
  log "已生成运行目录 db_config.json（权限 600）"
}

write_auth_config() {
  # 统一认证（0.7.0）：UtilityLog 不再自己认证，改为校验 ShoppingLog 的用户与会话。
  # 需要的两样东西都写进运行目录的 auth_config.json（权限 600，**不入库**）：
  #   auth_base    主站地址，固定回环，不走公网
  #   internal_token 回环内部通道共享密钥，必须与 ShoppingLog 侧
  #                 （config.local.json 的 internal_auth_token 或环境变量
  #                 SHOPLOG_INTERNAL_TOKEN）完全一致
  # 幂等：文件已存在且含 internal_token 时不覆盖，避免每次 upgrade 都换密钥
  # 以至于和主站失配；要轮换请显式传 UL_INTERNAL_AUTH_TOKEN。
  local cfg="$APP_DIR/auth_config.json" base token
  base="${UL_SHOPLOG_AUTH_BASE:-http://127.0.0.1:8787}"

  if [ -n "${UL_INTERNAL_AUTH_TOKEN:-}" ]; then
    token="$UL_INTERNAL_AUTH_TOKEN"
  elif [ -f "$cfg" ]; then
    token=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('internal_token',''))" "$cfg" 2>/dev/null || true)
  fi
  if [ -z "${token:-}" ]; then
    # 优先复用主站已经配好的密钥，两边天然一致
    local shopcfg="${UL_SHOPLOG_CONFIG:-$HOME/myapp/dailylog/shop/config.local.json}"
    if [ -f "$shopcfg" ]; then
      token=$("$PY" -c "import json,sys;print(json.load(open(sys.argv[1])).get('internal_auth_token',''))" "$shopcfg" 2>/dev/null || true)
    fi
  fi
  if [ -z "${token:-}" ]; then
    token=$("$PY" -c "import secrets;print(secrets.token_urlsafe(32))")
    warn "主站未配置 internal_auth_token，已为本次部署生成临时密钥（仅写入 ${cfg}）"
    warn "需在主站 config.local.json 里补上同名的 internal_auth_token，否则统一登录校验会返回 403"
  fi

  # 增量合并而不是整文件覆盖：auth_config.json 里还可能有 user/pass（历史字段）
  # 或人工补的键，覆盖写会让它们在下次 upgrade 时无声消失。
  # 同时写嵌套 shoplog.{base,internal_token}（unified_auth 原生读法）与顶层
  # auth_base/internal_token（旧读法/人工排查便利），两种读法都能取到。
  "$PY" - "$cfg" "$base" "$token" <<'PYEOF'
import json, os, sys
path, base, token = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        data = {}
except Exception:
    data = {}
shop = data.get("shoplog")
if not isinstance(shop, dict):
    shop = {}
shop["base"] = base
shop["internal_token"] = token
data["shoplog"] = shop
data["auth_base"] = base
data["internal_token"] = token
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
    f.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PYEOF
  chmod 600 "$cfg"
  log "已写入统一认证配置 ${cfg}（auth_base=${base}，密钥不进日志/仓库）"
}

write_plist() {
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>$LAUNCHD_LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$APP_DIR/auth_server.py</string>
    </array>
    <key>WorkingDirectory</key><string>$APP_DIR</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>UL_APP_DIR</key><string>$APP_DIR</string>
        <key>UL_BACKEND</key><string>mysql</string>
    </dict>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><true/>
    <key>StandardOutPath</key><string>$APP_DIR/auth_server.log</string>
    <key>StandardErrorPath</key><string>$APP_DIR/auth_server.log</string>
</dict>
</plist>
EOF
  chmod 644 "$PLIST"
  log "已生成 launchd plist: ${PLIST}（程序指向运行目录，实现程序/数据分离）
      ⚠️ 本机若已用中心化 supervisord 托管（~/myapp/supervisor），此 plist 无需注册，
      注册了会与 supervisord 抢 ${AUTH_PORT} 端口（二选一）"
}

# 等待服务端口就绪（进程启动 + 绑定端口需要时间）
wait_ready() {
  # 就绪判据：/api/me 返回 401（服务在应答、鉴权链路正常）。
  # 历史版本探 /login.html 是否 200 —— 0.7.0 统一登录后该路径固定 302，
  # 探针必然超时，会把「supervisord 已重启成功」误判为失败并转 standalone 启动。
  dc_wait_http_code "$AUTH_PORT" "/api/me" 401 40 0.5
}

# 停掉旧实例：supervisord 管理的 + launchd 管理的 + pidfile 记录的 + 仍占用端口的残留
stop_service() {
  # supervisord 托管中 → 先让它停 program（直接 kill 会被 autorestart 复活）
  if supervisor_alive && sup status "$SUP_PROG" >/dev/null 2>&1; then
    sup stop "$SUP_PROG" >/dev/null 2>&1 || true
    sleep 1
  fi

  launchctl bootout "gui/$UID/$LAUNCHD_LABEL" 2>/dev/null || true

  if [ -f "$PIDFILE" ]; then
    local oldpid
    oldpid=$(cat "$PIDFILE" 2>/dev/null || true)
    [ -n "${oldpid:-}" ] && kill "$oldpid" 2>/dev/null || true
    rm -f "$PIDFILE"
  fi

  # 兜底清理仍占用端口的进程（避免端口被占导致新实例起不来）
  local pids
  pids=$(lsof -ti "tcp:${AUTH_PORT}" 2>/dev/null || true)
  if [ -n "${pids:-}" ]; then
    kill $pids 2>/dev/null || true
    sleep 1
  fi
}

# 回退启动：在无 GUI 会话上下文的环境（SSH / CI / 自动化工具）里
# launchd 的 gui/$UID bootstrap 会直接失败（Input/output error），
# 此时仍需让服务可用 —— 用守护化后台进程兜底，而不是谎报成功或直接放弃。
#
# ⚠️ 必须走 ensure_service.sh 的双 fork + setsid：直接 nohup 起的进程会随
# 启动它的会话一起被回收（agent/CI 会话尤其明显），表现为「刚部署完是好的，
# 过一会儿就 502」。守护化后进程脱离会话，才能长期存活。
start_standalone() {
  warn "launchd 注册不可用（当前环境无 GUI 会话上下文），回退为独立守护进程"
  local ensure="$APP_DIR/scripts/ensure_service.sh"
  if [ ! -f "$ensure" ]; then
    warn "未找到 ${ensure}，退回普通后台启动（进程可能随会话被回收）"
    (
      cd "$APP_DIR"
      UL_APP_DIR="$APP_DIR" UL_BACKEND=mysql \
        nohup "$PY" auth_server.py >> "$APP_DIR/auth_server.log" 2>&1 &
      echo $! > "$PIDFILE"
    )
    sleep 1
    return 0
  fi
  ( cd "$APP_DIR" && UL_APP_DIR="$APP_DIR" UL_BACKEND=mysql bash "$ensure" ) \
    >> "$APP_DIR/auth_server.log" 2>&1 || true
  sleep 1
}

restart_service() {
  # ---- 0.5.5：中心化 supervisord 优先链路（与 ShoppingLog 同一约定） ----
  # rsync 已把新代码同步到运行目录，supervisorctl restart 即生效；
  # 绝不在这里另起第二个 supervisord —— 它自己由 launchd 负责拉活。
  if supervisor_alive; then
    write_supervisor_program
    if sup status "$SUP_PROG" >/dev/null 2>&1; then
      if sup restart "$SUP_PROG" >/dev/null 2>&1 && wait_ready; then
        log "服务已由 supervisord 重启并就绪（supervisorctl status $SUP_PROG 可查）"
        return 0
      fi
      warn "supervisord restart 未就绪，尝试 start；仍失败则转 launchd / 独立进程"
      sup start "$SUP_PROG" >/dev/null 2>&1 || true
      if wait_ready; then
        log "服务已由 supervisord 启动并就绪"
        return 0
      fi
      sup stop "$SUP_PROG" >/dev/null 2>&1 || true
    else
      # 首次纳管：先放掉占着端口的旧进程，否则 program 绑不上端口会一直重试
      stop_service
      sup reread >/dev/null 2>&1 || true
      sup update >/dev/null 2>&1 || true
      if wait_ready; then
        log "supervisord 已纳管 $SUP_PROG 并就绪（9001 面板可见）"
        return 0
      fi
      warn "supervisord 纳管后端口未就绪，转 launchd / 独立进程"
      sup stop "$SUP_PROG" >/dev/null 2>&1 || true
    fi
  elif [ -f "$SUP_CONF" ]; then
    warn "有 $SUP_CONF 但 supervisord 没在跑（应由 launchd 拉起），本次转 launchd / 独立进程"
  fi

  stop_service

  local boot_ok=0
  launchctl enable "gui/$UID/$LAUNCHD_LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$UID" "$PLIST" >/dev/null 2>&1 \
    || launchctl load "$PLIST" >/dev/null 2>&1 || true
  # launchctl load 就算失败也返回 0，不能拿它的退出码当结果；
  # 唯一可信的判据是「服务是否真的注册进了 launchd」。
  if launchctl print "gui/$UID/$LAUNCHD_LABEL" >/dev/null 2>&1; then
    boot_ok=1
  fi

  if [ "$boot_ok" -eq 1 ]; then
    if wait_ready; then
      log "launchd 服务已就绪: ${LAUNCHD_LABEL}"
      return 0
    fi
    warn "launchd 已注册但服务未在 ${AUTH_PORT} 就绪，改用独立进程启动"
    stop_service
  fi

  # 走到这里说明 launchd 这条路没走通 —— 必须让服务真的可用，不能假装成功
  # （否则就是「发布了不可用的程序」，违反项目铁律）
  if start_standalone && wait_ready; then
    # 变量名后紧跟中文时必须用 ${} 包裹：UTF-8 环境下 bash 会把后续字符
    # 当作变量名的一部分（$PIDFILE）会被解析成不存在的变量 → unbound variable
    log "服务已就绪（独立进程模式，PID $(cat "${PIDFILE}" 2>/dev/null)，已写入 ${PIDFILE}）"
    return 0
  fi

  die "服务启动失败，${AUTH_PORT} 端口未就绪。
      可能原因：launchd 无注册权限 + 独立进程无法拉起。
      手工排查（在真实终端里执行，那里有 GUI 会话上下文）：
        launchctl bootstrap gui/\$UID \"$PLIST\"
      或前台运行看报错：
        cd \"$APP_DIR\" && UL_APP_DIR=\"$APP_DIR\" UL_BACKEND=mysql \"$PY\" auth_server.py
      服务日志：$APP_DIR/auth_server.log"
}

apply_schema() {
  # 幂等建表。这里不能直接把 schema 整份喂给 mysql：
  # MySQL 对 ``CREATE TABLE IF NOT EXISTS`` **已存在的表** 仍然要校验 CREATE
  # 权限（以及外键语句要校验被引用表的 REFERENCES 权限），而 dailylog_util 在
  # 授权收敛后对个别 util_ 表没有 DDL 权限，整份执行必然撞 ERROR 1142 把部署
  # 打断。正确做法是先探测表存在性，只把**缺失表**的建表语句送去执行。
  log "执行幂等 schema（$APP_DIR/db/schema.mysql.sql，仅缺失表）"
  local existing
  existing="$(mysql_app -N -e "SELECT table_name FROM information_schema.tables WHERE table_schema='$DB_NAME'")"
  "$PY" - "$APP_DIR/db/schema.mysql.sql" "$existing" <<'PYEOF' | mysql_app "$DB_NAME"
import re
import sys
import pathlib

raw = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
present = {t.lower() for t in sys.argv[2].split()}

clean = "\n".join(l for l in raw.splitlines() if not l.strip().startswith("--"))
keep = []
for stmt in clean.split(";"):
    stmt = stmt.strip()
    if not stmt:
        continue
    m = re.match(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+`?(\w+)`?", stmt, re.I)
    if m and m.group(1).lower() in present:
        continue                      # 表已存在：跳过，避免无意义的 1142
    keep.append(stmt)

if not keep:
    sys.stderr.write("[schema] 所有表均已存在，跳过建表\n")
sys.stdout.write(";\n".join(keep) + (";\n" if keep else ""))
PYEOF
}

run_migration() {
  # $1=脚本文件名（相对 db/migrations/） $2=说明
  #
  # 迁移脚本属于「代码」，必须从**源码仓**执行：它 import shared.*，而 shared
  # 只在源码仓根下；运行目录（APP_DIR）只放数据 / 配置 / 日志，没有 shared。
  # 服务进程自身也是以源码仓 utility/ 为 cwd 启动的，这里保持一致。
  # UL_APP_DIR 仍指向运行目录，数据写入位置不变。
  local mig="$REPO_DIR/db/migrations/$1"
  if [ ! -f "$mig" ]; then
    log "跳过迁移（未找到 $1）"
    return 0
  fi
  log "执行迁移: $1（$2）"
  ( cd "$REPO_DIR" && UL_BACKEND=mysql UL_APP_DIR="$APP_DIR" \
      "$PY" "$mig" ) || die "迁移失败（$1），请检查后重试（数据未被破坏）"
}

apply_migrations() {
  # 数据迁移脚本（全部幂等；建表之外的字段/数据变更靠这里补齐）
  # 说明：schema 只建缺失的表，不会给已有表加列或回填数据 —— 那类变更必须走迁移脚本。
  # 新增迁移脚本时在这里按时间顺序登记一行，保持升级路径完整。
  #
  # ⚠️ 必须用 $PY（resolve_python 解析出的统一解释器）显式执行：PATH 里的 python3
  # 可能是其他发行版（Homebrew / pyenv / 工具自带），未必装了 pymysql；
  # 且服务托管用的正是同一解释器，迁移必须与运行时环境一致。
  run_migration "migrate_family_share.py" "family_members 回填"
  # 0.6.0：bill_tiers 子表 + base_amount/surcharge_amount/billing_mode 补列 + 历史 tier_detail 加价口径修正
  run_migration "migrate_bill_tiers.py" "阶梯分档表与金额口径"
  return 0
}

verify() {
  log "验证服务..."
  local login_code data_code api_code set_code mcp_code login_line login_loc
  login_line=$(http_code_loc "$AUTH_PORT" /login.html)
  login_code=${login_line%%	*}
  login_loc=${login_line#*	}
  data_code=$(http_code "$AUTH_PORT" /data.js)
  api_code=$(http_code "$AUTH_PORT" /api/me)
  set_code=$(http_code "$AUTH_PORT" /settings.html)
  mcp_code=$(post_code "$AUTH_PORT" /mcp)
  # 0.7.0 起全站只有一个登录入口（主站 /login.html），本服务不再渲染登录表单：
  # 未登录的页面请求一律 302 到 /login.html?next=<原始地址>。
  echo "  auth_server 直连 :${AUTH_PORT} /login.html    -> ${login_code} ${login_loc}（期望 302 到 /login.html?next=）"
  echo "  auth_server 直连 :${AUTH_PORT} /data.js       -> ${data_code}（期望 401）"
  echo "  auth_server 直连 :${AUTH_PORT} /api/me        -> ${api_code}（期望 401）"
  echo "  auth_server 直连 :${AUTH_PORT} /mcp(POST 未鉴权) -> ${mcp_code}（期望 401）"
  # settings.html 是页面，未登录按设计回统一登录页（302），不是 401。
  echo "  auth_server 直连 :${AUTH_PORT} /settings.html -> ${set_code}（期望 302，未登录回统一登录页）"
  if [ "$login_code" = "302" ] && [ "${login_loc#*/login.html?next=}" = "$login_loc" ]; then
    warn "未登录跳转目标不含 /login.html?next=（收到: ${login_loc:-<空>}），统一登录入口可能没接上"
  fi

  # 0.8.30：单入口架构下 nginx 是 8088，水电费走 /utility/ 前缀，MCP 端点为
  # /utility/api/mcp（旧 8089 独立站点已下线）。端口没在监听就跳过这段，
  # 不再刷一排 000000 假警告；单入口的完整联合验证在 deploy_all.sh --check-only。
  if [ "${NGINX_PORT}" != "${AUTH_PORT}" ] && port_open "${NGINX_PORT}"; then
    local ngx_code ngx_mcp_code ngx_big_code
    ngx_code=$(http_code "$NGINX_PORT" /utility/login.html)
    ngx_mcp_code=$(post_code "$NGINX_PORT" /utility/api/mcp)
    # 大 body 探测：账单上传的 PDF 可到 20MB，nginx client_max_body_size
    # 默认 1MB 会在应用层之前返回 413（未鉴权大 body 正常应先拿到 401）
    local bigf; bigf=$(mktemp)
    dd if=/dev/zero of="$bigf" bs=1048576 count=2 status=none
    ngx_big_code=$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 10 \
      -X POST -H 'Content-Type: application/json' --data-binary @"$bigf" \
      "http://127.0.0.1:$NGINX_PORT/utility/api/mcp" 2>/dev/null || echo 000)
    rm -f "$bigf"
    echo "  nginx 单入口 :${NGINX_PORT} /utility/login.html -> ${ngx_code}（期望 302 到统一登录页）"
    echo "  nginx 单入口 :${NGINX_PORT} /utility/api/mcp(POST 未鉴权) -> ${ngx_mcp_code}（期望 401）"
    echo "  nginx 单入口 :${NGINX_PORT} /utility/api/mcp(2MB 大body) -> ${ngx_big_code}（期望 401；413 = client_max_body_size 太小）"
    if [ "$ngx_code" != "302" ] && [ "$ngx_code" != "200" ]; then
      warn "nginx 单入口 /utility/login.html 返回 ${ngx_code}（期望 302 到统一登录页）"
    fi
    if [ "$ngx_mcp_code" != "401" ]; then
      warn "nginx 单入口 /utility/api/mcp 未返回 401（MCP HTTP 端点异常，请检查 auth_server 是否为新版）"
    fi
    if [ "$ngx_big_code" = "413" ]; then
      warn "client_max_body_size 过小：账单上传（≤20MB）会被 413 拦截，请在反代配置中加 client_max_body_size 25m"
    fi
  else
    log "未探测 nginx :${NGINX_PORT}（端口未监听，或与直连端口相同）——单入口验证见 deploy_all.sh --check-only"
  fi

  # 表检查按「核心表是否缺失」判定，不写死总数 —— 版本新增表时不会误报
  # 0.8.30：表名统一带 util_ 前缀（单库多前缀隔离后本服务只拥有 util_ 前缀）；
  # 旧的 users / api_tokens 已分别归主站 user_users 与废弃删除，不再计入。
  local missing
  missing=$(mysql_app -N -e "
    SELECT COUNT(*) FROM (
      SELECT 'util_families' t UNION ALL SELECT 'util_family_members'
      UNION ALL SELECT 'util_unified_users'
      UNION ALL SELECT 'util_bills_water' UNION ALL SELECT 'util_bills_electric' UNION ALL SELECT 'util_bills_gas'
    ) core
    WHERE core.t NOT IN (
      SELECT table_name FROM information_schema.tables WHERE table_schema='${DB_NAME}'
    )" 2>/dev/null || echo "N/A")
  echo "  MySQL ${DB_NAME} 核心表缺失数量 -> ${missing}（期望 0）"

  if [ "$login_code" != "302" ] || [ "$data_code" != "401" ] \
     || [ "$api_code" != "401" ] || [ "$set_code" != "302" ] \
     || [ "$mcp_code" != "401" ] \
     || [ "$missing" != "0" ]; then
    die "服务验证未通过，请检查 auth_server.log：${APP_DIR}/auth_server.log"
  fi
  log "验证通过 ✅"
}

run_unit_tests() {
  # 后端层单元测试（0.5.2 接入）：SQL 方言与后端选择优先级是纯函数测试，
  # 不需要数据库，但正是「不报错、结果不对」那类静默错误的回归防线。
  # 0.8.30：测试脚本属于「代码」，必须从源码仓 REPO_DIR 执行 —— 它 import
  # db_backend → shared.config，而运行目录 APP_DIR 是平铺副本，没有 shared/。
  local t="$REPO_DIR/scripts/test_db_backend.py"
  if [ ! -f "$t" ]; then
    warn "未找到 ${t}，跳过后端层单元测试"
    return 0
  fi
  log "后端层单元测试（test_db_backend）..."
  # 这组用例本身就在验证「后端选择优先级」，必须给它干净环境：外部注入
  # UL_BACKEND / UL_APP_DIR 会让「默认 sqlite」「环境变量优先」等用例误判。
  ( cd "$REPO_DIR" && env -u UL_BACKEND -u UL_APP_DIR -u UL_DB -u UL_DB_NAME "$PY" "$t" ) \
    || die "后端层单元测试未通过 —— 该版本不可发布"
}

# 端到端回归：端口在听不代表功能可用。
# 用临时用户/临时家庭/临时账单真跑一遍核心链路，无论成败都自动清理。
run_e2e() {
  if [ "${UL_SKIP_E2E:-0}" = "1" ]; then
    warn "已按 UL_SKIP_E2E=1 跳过端到端验证（不推荐）"
    return 0
  fi
  # 0.8.30：同 run_unit_tests，e2e 脚本从源码仓执行（依赖 shared/）。
  local e2e="$REPO_DIR/scripts/e2e_verify.py"
  if [ ! -f "$e2e" ]; then
    warn "未找到 ${e2e}，跳过端到端验证"
    return 0
  fi
  log "端到端回归验证（临时数据，跑完自动清理）..."
  ( cd "$REPO_DIR" && UL_BACKEND=mysql UL_APP_DIR="$APP_DIR" \
      UL_REPO_DIR="$REPO_DIR" UL_PY="$PY" "$PY" "$e2e" --no-server ) \
    || die "端到端验证未通过 —— 该版本不可发布，请修复后再升级"
}

# ---------- 首次部署 ----------
do_install() {
  need_cmd rsync
  need_cmd curl
  detect_mysql
  ensure_python_deps
  [ -d "$REPO_DIR" ] || die "源码仓库不存在: $REPO_DIR"
  [ -f "$REPO_DIR/auth_server.py" ] || die "$REPO_DIR 不是 UtilityLog 源码目录根（缺少 auth_server.py；monorepo 下应为 $MONOREPO_DIR/utility）"

  # 1) 解析 MySQL 连接信息（root 建库建用户）
  log "检查 MySQL $MYSQL_HOST:$MYSQL_PORT 可达性"
  if [ -z "$DB_PASS" ]; then
    DB_PASS=$(openssl rand -base64 24 | tr -d '/+=' | cut -c1-24)
    log "已为 $DB_USER 生成随机密码（保存在运行目录 db_config.json）"
  fi

  # 2) 建库建表（幂等）
  mysql_root <<SQL
CREATE DATABASE IF NOT EXISTS \`$DB_NAME\` DEFAULT CHARACTER SET utf8mb4;
CREATE USER IF NOT EXISTS '$DB_USER'@'localhost' IDENTIFIED BY '$DB_PASS';
CREATE USER IF NOT EXISTS '$DB_USER'@'127.0.0.1' IDENTIFIED BY '$DB_PASS';
CREATE USER IF NOT EXISTS '$DB_USER'@'%' IDENTIFIED BY '$DB_PASS';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'localhost';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'127.0.0.1';
GRANT ALL PRIVILEGES ON \`$DB_NAME\`.* TO '$DB_USER'@'%';
FLUSH PRIVILEGES;
SQL
  log "数据库 $DB_NAME 与账号 $DB_USER 就绪"

  # 3) 同步源码到运行目录（程序分离）
  sync_source

  # 3.1) 站点软链：site/images → 运行目录 images/（账单截图访问）
  link_images

  # 4) 生成 db_config.json
  write_db_config

  # 4.1) 生成统一认证配置（auth_config.json：主站地址 + 内部共享密钥）
  write_auth_config

  # 5) 幂等建表 + 数据迁移
  apply_schema
  apply_migrations

  # 6) 配置并加载 launchd
  write_plist
  restart_service

  # 7) 验证
  verify

  # 8) 单元测试 + 端到端回归
  run_unit_tests
  run_e2e

  log "首次部署完成。访问: http://127.0.0.1:${NGINX_PORT}/utility/"
}

# ---------- 升级模式 ----------
do_upgrade() {
  need_cmd rsync
  need_cmd curl
  detect_mysql
  ensure_python_deps
  [ -d "$REPO_DIR" ] || die "源码仓库不存在: $REPO_DIR"
  [ -f "$APP_DIR/db_config.json" ] || die "运行目录缺少 db_config.json，请先执行 install"

  # 从现有 db_config.json 读取连接信息（升级不需要 root 密码，保留原凭据）
  if [ -z "$DB_PASS" ]; then
    read_cfg() {
      python3 -c "import json,sys;print(json.load(open('$APP_DIR/db_config.json')).get('mysql',{}).get(sys.argv[1],''))" "$1"
    }
    DB_USER=$(read_cfg user)
    DB_PASS=$(read_cfg password)
    MYSQL_HOST=$(read_cfg host)
    MYSQL_PORT=$(read_cfg port)
    DB_NAME=$(read_cfg database)
    log "已从运行目录 db_config.json 读取 MySQL 连接信息（${DB_USER}@${MYSQL_HOST}:${MYSQL_PORT}/${DB_NAME}）"
  fi

  # 1) git pull 拉取最新源码（失败不阻塞，继续用本地源码）
  if [ -d "$REPO_DIR/.git" ]; then
    log "git pull 拉取最新源码..."
    ( cd "$REPO_DIR" && git pull --ff-only ) || warn "git pull 失败，继续使用本地源码"
  fi

  # 2) 同步源码到运行目录（排除运行数据与凭据 → 保留 myapp 运行数据）
  sync_source

  # 2.1) 站点软链：site/images → 运行目录 images/（账单截图访问）
  link_images

  # 2.2) 统一认证配置（已存在则保留既有密钥，不覆盖）
  write_auth_config

  # 3) 必要 schema 变更（幂等，不触碰数据）+ 数据迁移
  apply_schema
  apply_migrations

  # 4) 刷新 launchd plist（确保程序指向运行目录，实现程序/数据分离）
  write_plist

  # 5) 重启 launchd 服务
  restart_service

  # 6) 验证
  verify

  # 7) 单元测试 + 端到端回归：服务能响应 ≠ 功能可用。
  #    单元测试守 SQL 方言/后端选择这类纯函数，端到端用临时数据真跑一遍
  #    MCP、家庭共享、网页 API、upsert 语义，跑完自动清理。
  run_unit_tests
  run_e2e

  log "升级完成。myapp 运行数据与凭据已保留（data/ db_config.json .auth_tokens.json 等未覆盖）"
}

# ---------- 入口 ----------
case "${1:-}" in
  install) do_install ;;
  upgrade) do_upgrade ;;
  *) usage; exit 1 ;;
esac
