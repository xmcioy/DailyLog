#!/bin/bash
# =============================================================================
# 公共部署函数（0.8.0）
#
# 合并前这三段在两个 deploy.sh 里各写一份、细节还不一致：
#   · Python 解释器选择：主站按 PATH→候选列表挑；水电费侧按 uv 3.14 优先
#   · supervisord 判活：主站用 `supervisorctl pid`（踩过 `status` 全量返回码的坑），
#     水电费侧自己实现 supervisor_alive
#   · 健康检查探针：主站探 /api/health、水电费探 /login.html 是否 302，各自 sleep
#
# 现在统一到本文件，两个服务的 deploy.sh 以及顶层 deploy_all.sh / status.sh /
# restart.sh 都 source 它。约定：
#   · 只做「怎么判、怎么等」，不做业务决定（重启谁、部署哪个模式由调用方决定）
#   · 全部函数不 set -e 依赖，返回码语义明确：0 成功、非 0 失败
#   · 不打印彩色控制字符（日志会被 supervisor 收进文件，颜色码是噪声）
#
# 用法：
#   . "$(dirname "$0")/../shared/deploy_common.sh"     # 或绝对路径
#   PY="$(dc_resolve_python pymysql)" || dc_die "找不到带 pymysql 的解释器"
# =============================================================================

# ---------- 日志 ----------
dc_log()  { printf '[%s] %s\n' "${DC_TAG:-deploy}" "$*"; }
dc_warn() { printf '[%s] WARN: %s\n' "${DC_TAG:-deploy}" "$*" >&2; }
dc_die()  { printf '[%s] ERROR: %s\n' "${DC_TAG:-deploy}" "$*" >&2; exit 1; }

# 各服务的默认位置（可被环境变量覆盖，与 deploy.sh 的历史变量名保持一致）
DC_SUP_CONF_DEFAULT="${HOME}/myapp/supervisor/supervisord.conf"
DC_UV_PYTHON_GLOB="${HOME}/.local/share/uv/python"

# ---------- Python 解释器 ----------
# 全链路（服务托管 / 迁移脚本 / 单测 / e2e）必须用同一个解释器：
# 历史上 ini/plist 各自写死 /usr/bin/python3（系统 3.9），出现过
# 「代码按 3.14 写、服务跑 3.9」的分裂状态。
# 优先级：调用方显式传入（$1 或 UL_PYTHON/SHOPLOG_PY）> uv 管理的 3.14 > PATH 上的 python3.14
#         > Marvis 内置 runtime > /usr/bin/python3
# 需要 pymysql 时（MySQL 后端）逐个候选验证 `import pymysql`，都不满足则返回非 0。
dc_resolve_python() {
  local need="${1:-}"
  local explicit="${2:-${UL_PYTHON:-${SHOPLOG_PY:-}}}"
  local cands=() p
  if [ -n "$explicit" ]; then cands+=("$explicit"); fi
  for p in "$DC_UV_PYTHON_GLOB"/cpython-3.14*/bin/python3.14; do
    [ -x "$p" ] && cands+=("$p")
  done
  p="$(command -v python3.14 2>/dev/null || true)"
  [ -n "$p" ] && cands+=("$p")
  p="${HOME}/Library/Application Support/com.tencent.mac.marvis/components/MarvisAgent/Versions/1.0.0.10409/runtime/python311/bin/python3.11"
  [ -x "$p" ] && cands+=("$p")
  p="$(command -v python3.12 2>/dev/null || true)"
  [ -n "$p" ] && cands+=("$p")
  p="$(command -v python3 2>/dev/null || true)"
  [ -n "$p" ] && cands+=("$p")
  cands+=("/usr/bin/python3")

  local seen=""
  for p in "${cands[@]}"; do
    [ -n "$p" ] && [ -x "$p" ] || continue
    case " $seen " in *" $p "*) continue ;; esac
    seen="$seen $p"
    if [ -z "$need" ]; then
      printf '%s' "$p"; return 0
    fi
    if "$p" -c "import $need" >/dev/null 2>&1; then
      printf '%s' "$p"; return 0
    fi
  done
  return 1
}

# ---------- supervisord ----------
dc_sup_conf() { printf '%s' "${DC_SUP_CONF:-${SHOPLOG_SUPERVISOR_CONF:-${UL_SUPERVISOR_CONF:-$DC_SUP_CONF_DEFAULT}}}"; }

# 找 supervisorctl：环境变量 > 与解释器同目录 > uv 里任意一个 > PATH
dc_find_supervisorctl() {
  local p
  p="${SHOPLOG_SUPERVISOR_CTL:-${UL_SUPERVISOR_CTL:-}}"
  # 显式指定即权威：指定了却不可执行，说明环境有问题，直接报「没找到」，
  # 不许悄悄退到另一个 supervisorctl（否则会连上不该连的 supervisord）。
  if [ -n "$p" ]; then
    if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
    return 1
  fi
  p="${HOME}/.local/share/uv/python/cpython-3.14-macos-aarch64-none/bin/supervisorctl"
  if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
  p="$(ls "$DC_UV_PYTHON_GLOB"/*/bin/supervisorctl 2>/dev/null | head -1 || true)"
  if [ -n "$p" ] && [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
  p="$(command -v supervisorctl 2>/dev/null || true)"
  if [ -n "$p" ] && [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
  return 1
}

# 执行 supervisorctl（自动补 -c；不带 -c 会因默认 server 需要认证而 401）
dc_sup() {
  local ctl conf
  ctl="$(dc_find_supervisorctl)" || return 1
  conf="$(dc_sup_conf)"
  "$ctl" -c "$conf" "$@"
}

# supervisord 是否活着：**只认 `supervisorctl pid`**。
# 绝对不要用 `supervisorctl status`（全量）的返回码判断：只要有一个 program 是
# STOPPED（本机 scan-9092 / scanconf-9094 平时就是 STOPPED），整体就返回 3，
# 看起来像「supervisor 不可用」，部署于是错误回退到 double-fork 抢端口。
dc_sup_alive() {
  [ -f "$(dc_sup_conf)" ] || return 1
  dc_find_supervisorctl >/dev/null 2>&1 || return 1
  dc_sup pid >/dev/null 2>&1
}

# 某 program 在 supervisor 里的状态（RUNNING/STOPPED/...）；未纳管或查询失败回空串。
# 未纳管时输出「<prog>: ERROR (no such process)」，所以不能只看返回码。
dc_sup_prog_state() {
  local prog="$1" out
  out="$(dc_sup status "$prog" 2>&1 || true)"
  case "$out" in
    *"no such process"*) return 0 ;;
  esac
  printf '%s\n' "$out" | awk -v p="$prog" '$1==p { print $2; exit }'
}

# 托管方式判定：alive（supervisord 在跑）/ dead（有配置但没跑）/ none（没装）
dc_sup_mode() {
  if ! dc_find_supervisorctl >/dev/null 2>&1 || [ ! -f "$(dc_sup_conf)" ]; then
    printf 'none'; return 0
  fi
  if dc_sup_alive; then printf 'alive'; else printf 'dead'; fi
}

# 重启一个 program：alive 时走 supervisorctl，否则交给调用方回退（standalone/launchd）
dc_sup_restart() {
  local prog="$1"
  dc_sup_alive || return 1
  dc_sup restart "$prog" >/dev/null 2>&1 || return 2   # 2 = 重启命令非 0（可能仍在启动）
  return 0
}

# ---------- 健康探针 ----------
# 等到某个 URL 返回 2xx/3xx（curl -f 判 4xx/5xx 失败）：tries × interval
dc_wait_http() {
  local url="$1" tries="${2:-15}" interval="${3:-2}" i=0
  while [ "$i" -lt "$tries" ]; do
    if curl -sf -m 3 "$url" >/dev/null 2>&1; then return 0; fi
    i=$((i + 1)); [ "$i" -lt "$tries" ] && sleep "$interval"
  done
  return 1
}

# 等到「本地端口 + 路径」返回指定状态码（用于水电费侧 302/401 这类语义检查）
dc_wait_http_code() {
  local port="$1" path="$2" expect="$3" tries="${4:-40}" interval="${5:-0.5}" i=0 code
  while [ "$i" -lt "$tries" ]; do
    code="$(curl -s -o /dev/null -m 3 -w '%{http_code}' "http://127.0.0.1:${port}${path}" 2>/dev/null || echo 000)"
    [ "$code" = "$expect" ] && return 0
    i=$((i + 1)); [ "$i" -lt "$tries" ] && sleep "$interval"
  done
  return 1
}

# 取 JSON 顶层字段（避免两次 curl；纯 grep 解析易被嵌套同名键骗到）
dc_json_field() {
  local json="$1" field="$2" py="${3:-}"
  [ -n "$py" ] || py="$(command -v python3 || echo /usr/bin/python3)"
  printf '%s' "$json" | "$py" -c 'import json,sys
field = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    print(""); raise SystemExit(0)
cur = data
for part in field.split("."):
    if isinstance(cur, dict):
        cur = cur.get(part)
    else:
        cur = None
        break
print("" if cur is None else cur)' "$field"
}

# 服务版本号（各服务的 /api/version 或 /health 结构不同，字段名由调用方给）
dc_http_field() {
  local url="$1" field="$2" py="${3:-}" body
  body="$(curl -s -m 5 "$url" 2>/dev/null || true)"
  dc_json_field "$body" "$field" "$py"
}

# 端口是否在监听（只读探测，不 kill 任何东西）
dc_port_listening() {
  local port="$1"
  [ -n "$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)" ]
}
