#!/usr/bin/env bash
# BotBod 零配置一键快速启动脚本（严格兼容 macOS / Linux 的 GNU Bash 3.2）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 默认运行参数（均可通过命令行标志覆盖）
MODE=""
DATA_DIR="${HOME:-/tmp}/.botbod"
HTTP_PORT="8080"
HTTP_PORT_EXPLICIT=0
MCP_PORT="8081"
MCP_PORT_EXPLICIT=0
TUNNEL_TOKEN=""
TUNNEL_TOKEN_EXPLICIT=0
PUBLIC_URL=""
PUBLIC_URL_EXPLICIT=0
DRY_RUN=0
NO_BROWSER=0
INIT_ONLY=0
PYTHON_BIN=""

# 内部状态追踪
TMP_FILES=()
HUB_PID=""
HEALTH_TIMEOUT_S="${BOTBOD_HEALTH_TIMEOUT_S:-30}"

err() {
  printf '错误：%s\n' "$*" >&2
}

info() {
  printf '%s\n' "$*"
}

usage() {
  cat <<'EOF'
Usage: quickstart.sh [OPTIONS]
用法: quickstart.sh [选项]

说明:
  面向普通用户的 BotBod 一键零配置快速启动脚本。
  首次运行会自动在数据目录生成高熵配网 HMAC 密钥与 Ed25519 OAuth 公私钥对，
  并写入安全权限（0600）的 botbod.env；再次运行自动幂等复用已有密钥，绝不覆盖用户配置。

选项:
  --mode local|docker      运行模式（默认自动探测：优先本地 .venv/Python 环境，其次 Docker Compose）
  --data-dir DIR           本地数据与密钥持久化目录（默认: $HOME/.botbod）
  --port PORT              中枢 HTTP 与内置控制台端口（默认: 8080）
  --mcp-port PORT          远端物理 MCP 服务端口（默认: 8081）
  --tunnel-token TOKEN     可选 Cloudflare 加密隧道令牌（Docker 模式下自动启用 --profile tunnel）
  --public-url URL         可选公网对外访问基础地址（如 https://hub.example.com）
  --python PATH            可选指定 >=3.12 的 Python 解释器路径（默认自动探测）
  --dry-run                仅执行预检并打印完整执行计划，绝不创建或修改任何文件
  --init-only              仅执行目录与密钥初始化并写入 botbod.env，不拉起服务进程
  --no-browser             启动就绪后不自动打开系统浏览器
  -h, --help               显示本帮助信息并退出

示例:
  ./deploy/quickstart.sh
  ./deploy/quickstart.sh --dry-run
  ./deploy/quickstart.sh --mode local --port 8080 --no-browser
  ./deploy/quickstart.sh --mode docker --tunnel-token "<YOUR_TUNNEL_TOKEN>" --public-url "https://hub.example.com"
EOF
}

cleanup_on_exit() {
  local exit_code=$?
  local f
  if [ "${#TMP_FILES[@]}" -gt 0 ]; then
    for f in "${TMP_FILES[@]}"; do
      if [ -n "$f" ] && [ -e "$f" ]; then
        rm -f "$f" 2>/dev/null || true
      fi
    done
  fi
  return "$exit_code"
}

handle_signal() {
  if [ -n "$HUB_PID" ] && kill -0 "$HUB_PID" 2>/dev/null; then
    info ""
    info "正在优雅停止 BotBod 中枢服务 (PID=${HUB_PID})..."
    kill -TERM "$HUB_PID" 2>/dev/null || true
    wait "$HUB_PID" 2>/dev/null || true
  fi
  exit 0
}

trap cleanup_on_exit EXIT
trap handle_signal INT TERM

require_option_arg() {
  local opt_name="$1"
  local remaining="$2"
  local opt_val="${3-}"
  if [ "$remaining" -lt 2 ]; then
    err "选项 ${opt_name} 缺少参数值"
    usage >&2
    exit 2
  fi
  if [ -z "$opt_val" ]; then
    err "选项 ${opt_name} 的参数值不能为空"
    usage >&2
    exit 2
  fi
}

require_nonempty_inline_arg() {
  local opt_name="$1"
  local opt_val="$2"
  if [ -z "$opt_val" ]; then
    err "选项 ${opt_name} 的参数值不能为空"
    usage >&2
    exit 2
  fi
}

parse_args() {
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --mode)
        require_option_arg "$1" "$#" "${2-}"
        MODE="$2"
        shift 2
        ;;
      --mode=*)
        require_nonempty_inline_arg "--mode" "${1#--mode=}"
        MODE="${1#--mode=}"
        shift
        ;;
      --data-dir)
        require_option_arg "$1" "$#" "${2-}"
        DATA_DIR="$2"
        shift 2
        ;;
      --data-dir=*)
        require_nonempty_inline_arg "--data-dir" "${1#--data-dir=}"
        DATA_DIR="${1#--data-dir=}"
        shift
        ;;
      --port)
        require_option_arg "$1" "$#" "${2-}"
        HTTP_PORT="$2"
        HTTP_PORT_EXPLICIT=1
        shift 2
        ;;
      --port=*)
        require_nonempty_inline_arg "--port" "${1#--port=}"
        HTTP_PORT="${1#--port=}"
        HTTP_PORT_EXPLICIT=1
        shift
        ;;
      --mcp-port)
        require_option_arg "$1" "$#" "${2-}"
        MCP_PORT="$2"
        MCP_PORT_EXPLICIT=1
        shift 2
        ;;
      --mcp-port=*)
        require_nonempty_inline_arg "--mcp-port" "${1#--mcp-port=}"
        MCP_PORT="${1#--mcp-port=}"
        MCP_PORT_EXPLICIT=1
        shift
        ;;
      --tunnel-token)
        require_option_arg "$1" "$#" "${2-}"
        TUNNEL_TOKEN="$2"
        TUNNEL_TOKEN_EXPLICIT=1
        shift 2
        ;;
      --tunnel-token=*)
        require_nonempty_inline_arg "--tunnel-token" "${1#--tunnel-token=}"
        TUNNEL_TOKEN="${1#--tunnel-token=}"
        TUNNEL_TOKEN_EXPLICIT=1
        shift
        ;;
      --public-url)
        require_option_arg "$1" "$#" "${2-}"
        PUBLIC_URL="$2"
        PUBLIC_URL_EXPLICIT=1
        shift 2
        ;;
      --public-url=*)
        require_nonempty_inline_arg "--public-url" "${1#--public-url=}"
        PUBLIC_URL="${1#--public-url=}"
        PUBLIC_URL_EXPLICIT=1
        shift
        ;;
      --python)
        require_option_arg "$1" "$#" "${2-}"
        PYTHON_BIN="$2"
        shift 2
        ;;
      --python=*)
        require_nonempty_inline_arg "--python" "${1#--python=}"
        PYTHON_BIN="${1#--python=}"
        shift
        ;;
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      --init-only)
        INIT_ONLY=1
        shift
        ;;
      --no-browser)
        NO_BROWSER=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      -*)
        err "未知选项参数: $1"
        usage >&2
        exit 2
        ;;
      *)
        err "不支持的位置参数: $1"
        usage >&2
        exit 2
        ;;
    esac
  done
}

contains_newline_or_cr() {
  local s="$1"
  local nl=$'\n'
  local cr=$'\r'
  case "$s" in
    *"${nl}"*|*"${cr}"*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

validate_port() {
  local label="$1"
  local port_val="$2"
  if ! printf '%s' "$port_val" | grep -Eq '^[0-9]+$'; then
    err "${label} 必须为 1 至 65535 之间的整数，当前值: ${port_val}"
    exit 2
  fi
  if [ "$port_val" -lt 1 ] || [ "$port_val" -gt 65535 ]; then
    err "${label} 超出合法端口范围 (1-65535): ${port_val}"
    exit 2
  fi
}

validate_arguments() {
  if [ -n "$MODE" ] && [ "$MODE" != "local" ] && [ "$MODE" != "docker" ]; then
    err "无效的运行模式 --mode=${MODE}（仅支持 local 或 docker）"
    usage >&2
    exit 2
  fi

  if [ -z "$DATA_DIR" ] || contains_newline_or_cr "$DATA_DIR"; then
    err "数据目录 --data-dir 不能为空且不能包含换行符"
    exit 2
  fi
  while [ "${#DATA_DIR}" -gt 1 ] && [ "${DATA_DIR%/}" != "$DATA_DIR" ]; do
    DATA_DIR="${DATA_DIR%/}"
  done

  validate_port "主服务端口 (--port)" "$HTTP_PORT"
  validate_port "MCP 服务端口 (--mcp-port)" "$MCP_PORT"

  if [ -n "$PUBLIC_URL" ]; then
    if contains_newline_or_cr "$PUBLIC_URL"; then
      err "公网访问地址 --public-url 不能包含换行符"
      exit 2
    fi
    if ! printf '%s' "$PUBLIC_URL" | grep -Eq '^https?://[^[:space:]]+$'; then
      err "公网访问地址 --public-url 必须以 http:// 或 https:// 开头且不含空白字符: ${PUBLIC_URL}"
      exit 2
    fi
  fi

  if [ -n "$TUNNEL_TOKEN" ] && contains_newline_or_cr "$TUNNEL_TOKEN"; then
    err "隧道令牌 --tunnel-token 不能包含换行符"
    exit 2
  fi
}

# 判定目录是否真正可写（兼顾文件测试符与权限位）
dir_has_write_access() {
  local dir_path="$1"
  local perms_str perm_bits
  if [ ! -d "$dir_path" ] || [ ! -w "$dir_path" ]; then
    return 1
  fi
  perms_str="$(ls -ld "$dir_path" 2>/dev/null | awk '{print $1}')"
  if [ "${#perms_str}" -ge 10 ]; then
    perm_bits="${perms_str:1:9}"
    if [ "${perm_bits#*w}" = "$perm_bits" ]; then
      return 1
    fi
  fi
  return 0
}

find_existing_ancestor() {
  local path="$1"
  local cur="$path"
  while [ ! -e "$cur" ]; do
    if [ "$cur" = "/" ] || [ "$cur" = "." ]; then
      break
    fi
    local parent
    parent="$(dirname "$cur")"
    if [ "$parent" = "$cur" ]; then
      break
    fi
    cur="$parent"
  done
  printf '%s' "$cur"
}

check_data_dir_writable() {
  local ancestor
  if [ -e "$DATA_DIR" ]; then
    if [ ! -d "$DATA_DIR" ]; then
      err "数据目录路径已存在但不是目录: ${DATA_DIR}"
      exit 1
    fi
    if ! dir_has_write_access "$DATA_DIR"; then
      err "数据目录不可写（无写入权限）: ${DATA_DIR}"
      exit 1
    fi
    return 0
  fi

  ancestor="$(find_existing_ancestor "$DATA_DIR")"
  if [ ! -d "$ancestor" ] || ! dir_has_write_access "$ancestor"; then
    err "数据目录不可写（父级目录 ${ancestor} 无写入权限）: ${DATA_DIR}"
    exit 1
  fi
}

# 安全解析 .env 单行值（支持单双引号、转义以及行内注释，绝不 source 执行任意代码）
parse_env_value() {
  local raw="$1"
  local trimmed first_ch len i ch next_ch out=""
  trimmed="$(printf '%s' "$raw" | sed -e 's/^[[:space:]]*//')"
  len="${#trimmed}"
  if [ "$len" -eq 0 ]; then
    printf ''
    return 0
  fi

  first_ch="${trimmed:0:1}"
  if [ "$first_ch" = '"' ]; then
    i=1
    while [ "$i" -lt "$len" ]; do
      ch="${trimmed:$i:1}"
      if [ "$ch" = '\' ] && [ $((i + 1)) -lt "$len" ]; then
        next_ch="${trimmed:$((i + 1)):1}"
        if [ "$next_ch" = '"' ] || [ "$next_ch" = '\' ]; then
          out="${out}${next_ch}"
        else
          out="${out}\\${next_ch}"
        fi
        i=$((i + 2))
        continue
      fi
      if [ "$ch" = '"' ]; then
        printf '%s' "$out"
        return 0
      fi
      out="${out}${ch}"
      i=$((i + 1))
    done
    printf '%s' "$trimmed" | sed -e 's/[[:space:]]*$//'
    return 0
  elif [ "$first_ch" = "'" ]; then
    i=1
    while [ "$i" -lt "$len" ]; do
      ch="${trimmed:$i:1}"
      if [ "$ch" = "'" ]; then
        printf '%s' "$out"
        return 0
      fi
      out="${out}${ch}"
      i=$((i + 1))
    done
    printf '%s' "$trimmed" | sed -e 's/[[:space:]]*$//'
    return 0
  else
    i=0
    while [ "$i" -lt "$len" ]; do
      ch="${trimmed:$i:1}"
      if [ "$ch" = '#' ]; then
        if [ "$i" -eq 0 ]; then
          out=""
          break
        fi
        local prev_ch="${trimmed:$((i - 1)):1}"
        case "$prev_ch" in
          ' '|$'\t')
            break
            ;;
        esac
      fi
      out="${out}${ch}"
      i=$((i + 1))
    done
    printf '%s' "$out" | sed -e 's/[[:space:]]*$//'
    return 0
  fi
}

load_env_file_into_process() {
  local file_path="$1"
  local line key raw_val val

  if [ ! -f "$file_path" ] || [ ! -r "$file_path" ]; then
    err "环境配置文件不存在或不可读: ${file_path}"
    exit 1
  fi

  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in
      ''|'#'*)
        continue
        ;;
    esac
    line="$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//')"
    case "$line" in
      ''|'#'*)
        continue
        ;;
    esac
    case "$line" in
      export[[:space:]]*)
        line="${line#export}"
        line="$(printf '%s' "$line" | sed -e 's/^[[:space:]]*//')"
        ;;
    esac
    case "$line" in
      *=*)
        key="${line%%=*}"
        raw_val="${line#*=}"
        key="$(printf '%s' "$key" | sed -e 's/[[:space:]]*$//')"
        ;;
      *)
        continue
        ;;
    esac
    if ! printf '%s' "$key" | grep -Eq '^[A-Za-z_][A-Za-z0-9_]*$'; then
      continue
    fi
    val="$(parse_env_value "$raw_val")"
    export "${key}=${val}"
  done < "$file_path"
}

python_meets_min_version() {
  local py_cmd="$1"
  if [ -z "$py_cmd" ] || [ ! -x "$py_cmd" ]; then
    return 1
  fi
  "$py_cmd" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1
}

python_is_py3() {
  local py_cmd="$1"
  if [ -z "$py_cmd" ] || [ ! -x "$py_cmd" ]; then
    return 1
  fi
  "$py_cmd" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1
}

probe_python_312() {
  local cand resolved
  if [ -n "$PYTHON_BIN" ]; then
    if [ -x "$PYTHON_BIN" ]; then
      resolved="$PYTHON_BIN"
    else
      resolved="$(command -v "$PYTHON_BIN" 2>/dev/null || true)"
    fi
    if python_meets_min_version "$resolved"; then
      printf '%s' "$resolved"
      return 0
    fi
    return 1
  fi

  local candidates=(
    "${PROJECT_ROOT}/.venv/bin/python"
    "${PROJECT_ROOT}/.venv/bin/python3"
  )
  for cand in python3.12 python3.13 python3 python; do
    resolved="$(command -v "$cand" 2>/dev/null || true)"
    if [ -n "$resolved" ]; then
      candidates+=("$resolved")
    fi
  done

  for cand in "${candidates[@]}"; do
    if python_meets_min_version "$cand"; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}

probe_any_python3() {
  local py312 cand resolved
  py312="$(probe_python_312 || true)"
  if [ -n "$py312" ]; then
    printf '%s' "$py312"
    return 0
  fi
  for cand in python3 python; do
    resolved="$(command -v "$cand" 2>/dev/null || true)"
    if python_is_py3 "$resolved"; then
      printf '%s' "$resolved"
      return 0
    fi
  done
  return 1
}

docker_compose_available() {
  command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1
}

uvicorn_available_for_python() {
  local py_cmd="$1"
  if [ -z "$py_cmd" ]; then
    return 1
  fi
  local py_dir
  py_dir="$(dirname "$py_cmd")"
  if [ -x "${py_dir}/uvicorn" ]; then
    return 0
  fi
  if "$py_cmd" -c 'import uvicorn' >/dev/null 2>&1; then
    return 0
  fi
  return 1
}

detect_effective_mode() {
  if [ -n "$MODE" ]; then
    printf '%s' "$MODE"
    return 0
  fi

  local py312
  py312="$(probe_python_312 || true)"
  if [ -n "$py312" ] && uvicorn_available_for_python "$py312"; then
    printf 'local'
    return 0
  fi

  if docker_compose_available; then
    printf 'docker'
    return 0
  fi

  # 若本地有 .venv 或 Python 3.12 但缺 uvicorn，仍默认指示 local 以便给出精准指引
  if [ -n "$py312" ]; then
    printf 'local'
    return 0
  fi

  printf 'local'
}

generate_hex_secret_32() {
  local py_cmd secret=""
  py_cmd="$(probe_any_python3 || true)"
  if [ -n "$py_cmd" ]; then
    secret="$("$py_cmd" -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null || true)"
  fi
  if [ -z "$secret" ] && command -v openssl >/dev/null 2>&1; then
    secret="$(openssl rand -hex 32 2>/dev/null || true)"
  fi
  secret="$(printf '%s' "$secret" | tr 'A-F' 'a-f' | tr -d '[:space:]')"
  if ! printf '%s' "$secret" | grep -Eq '^[0-9a-f]{64}$'; then
    err "无法生成 64 位十六进制随机密钥，请确保系统已安装 Python 3 或 openssl"
    exit 1
  fi
  printf '%s' "$secret"
}

derive_public_from_private_pem() {
  local priv_path="$1"
  local pub_path="$2"
  local secrets_dir py_cmd tmp_pub derived=0
  secrets_dir="$(dirname "$pub_path")"
  tmp_pub="$(umask 077 && mktemp "${secrets_dir}/.oauth_pub.tmp.XXXXXX")"
  TMP_FILES+=("$tmp_pub")

  py_cmd="$(probe_any_python3 || true)"
  if [ -n "$py_cmd" ]; then
    if "$py_cmd" - "$priv_path" "$tmp_pub" <<'PYEOF' >/dev/null 2>&1
import pathlib, sys
from cryptography.hazmat.primitives import serialization

priv_bytes = pathlib.Path(sys.argv[1]).read_bytes()
priv_key = serialization.load_pem_private_key(priv_bytes, password=None)
pub_pem = priv_key.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
pathlib.Path(sys.argv[2]).write_bytes(pub_pem)
PYEOF
    then
      derived=1
    fi
  fi

  if [ "$derived" -eq 0 ] && command -v openssl >/dev/null 2>&1; then
    if openssl pkey -in "$priv_path" -pubout -out "$tmp_pub" >/dev/null 2>&1; then
      derived=1
    fi
  fi

  if [ "$derived" -eq 0 ] || [ ! -s "$tmp_pub" ]; then
    err "无法从既有私钥派生 OAuth 公钥，请确保已安装 cryptography 或 openssl"
    exit 1
  fi

  chmod 0600 "$tmp_pub"
  mv -f "$tmp_pub" "$pub_path"
  chmod 0600 "$pub_path"
}

generate_ed25519_keypair() {
  local priv_path="$1"
  local pub_path="$2"
  local secrets_dir py_cmd tmp_priv tmp_pub generated=0
  secrets_dir="$(dirname "$priv_path")"

  tmp_priv="$(umask 077 && mktemp "${secrets_dir}/.oauth_priv.tmp.XXXXXX")"
  tmp_pub="$(umask 077 && mktemp "${secrets_dir}/.oauth_pub.tmp.XXXXXX")"
  TMP_FILES+=("$tmp_priv" "$tmp_pub")

  py_cmd="$(probe_any_python3 || true)"
  if [ -n "$py_cmd" ]; then
    if "$py_cmd" - "$tmp_priv" "$tmp_pub" <<'PYEOF' >/dev/null 2>&1
import pathlib, sys
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

priv_key = Ed25519PrivateKey.generate()
priv_pem = priv_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
pub_pem = priv_key.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
pathlib.Path(sys.argv[1]).write_bytes(priv_pem)
pathlib.Path(sys.argv[2]).write_bytes(pub_pem)
PYEOF
    then
      generated=1
    fi
  fi

  if [ "$generated" -eq 0 ] && command -v openssl >/dev/null 2>&1; then
    if openssl genpkey -algorithm ED25519 -out "$tmp_priv" >/dev/null 2>&1 \
      && openssl pkey -in "$tmp_priv" -pubout -out "$tmp_pub" >/dev/null 2>&1; then
      generated=1
    fi
  fi

  if [ "$generated" -eq 0 ] || [ ! -s "$tmp_priv" ] || [ ! -s "$tmp_pub" ]; then
    err "无法生成 Ed25519 OAuth 公私钥对，请确保 Python 已安装 cryptography 或系统已安装 OpenSSL 1.1.1+"
    exit 1
  fi

  chmod 0600 "$tmp_priv" "$tmp_pub"
  mv -f "$tmp_priv" "$priv_path"
  mv -f "$tmp_pub" "$pub_path"
  chmod 0600 "$priv_path" "$pub_path"
}

initialize_data_dir() {
  local env_file="${DATA_DIR}/botbod.env"
  local secrets_dir="${DATA_DIR}/secrets"
  local priv_key="${secrets_dir}/oauth_private.pem"
  local pub_key="${secrets_dir}/oauth_public.pem"

  mkdir -p "$DATA_DIR" "${DATA_DIR}/db" "${DATA_DIR}/audit" "$secrets_dir"
  chmod 0700 "$DATA_DIR" "$secrets_dir"

  if [ -f "$env_file" ]; then
    info "检测到已有环境配置文件，幂等复用现有密钥与配置（不覆盖）: ${env_file}"
    return 0
  fi

  if [ -f "$priv_key" ] && [ -s "$priv_key" ]; then
    chmod 0600 "$priv_key"
    if [ ! -f "$pub_key" ] || [ ! -s "$pub_key" ]; then
      info "检测到已有 OAuth 私钥但缺少公钥，正在自动派生公钥..."
      derive_public_from_private_pem "$priv_key" "$pub_key"
    else
      chmod 0600 "$pub_key"
    fi
  else
    info "正在生成 Ed25519 OAuth 公私钥对..."
    generate_ed25519_keypair "$priv_key" "$pub_key"
  fi

  info "正在生成高熵自主配网 HMAC 签名密钥..."
  local hmac_hex tmp_env
  hmac_hex="$(generate_hex_secret_32)"

  tmp_env="$(umask 077 && mktemp "${DATA_DIR}/.botbod.env.tmp.XXXXXX")"
  TMP_FILES+=("$tmp_env")

  cat > "$tmp_env" <<EOF
# BotBod 一键快速启动自动生成的环境配置文件（权限 0600，请勿提交至版本库）
BOTBOD_PROVISIONING_HMAC_SECRET=${hmac_hex}
BOTBOD_OAUTH_PUBLIC_KEY=${pub_key}
BOTBOD_BIND_ADDR=127.0.0.1
BOTBOD_HTTP_HOST=127.0.0.1
BOTBOD_HTTP_PORT=${HTTP_PORT}
BOTBOD_MCP_PORT=${MCP_PORT}
BOTBOD_WEB_PORT=8090
BOTBOD_CONFIG_FILE=
BOTBOD_DB_PATH=${DATA_DIR}/db/botbod.sqlite3
BOTBOD_AUDIT_LEDGER_PATH=${DATA_DIR}/audit/ledger.jsonl
BOTBOD_PLUGINS_DIR=${PROJECT_ROOT}/adapters
BOTBOD_APPROVAL_TIMEOUT_S=60
BOTBOD_DND_ENABLED=false
BOTBOD_CAMERA_AUTHORIZED_NODES=
BOTBOD_MEDIA_STUB_MODE=false
BOTBOD_DISABLE_PUBLIC_ENDPOINTS=0
BOTBOD_AUTO_BOOTSTRAP=true
BOTBOD_PUBLIC_BASE_URL=${PUBLIC_URL}
BOTBOD_CONSOLE_ENABLED=true
BOTBOD_CONSOLE_ALLOW_REMOTE=false
BOTBOD_CLOUDFLARE_TUNNEL_TOKEN=${TUNNEL_TOKEN}
EOF

  chmod 0600 "$tmp_env"
  mv -f "$tmp_env" "$env_file"
  chmod 0600 "$env_file"
  info "已完成零配置初始化，密钥与配置已安全写入: ${env_file}"
}

print_dry_run_plan() {
  local effective_mode="$1"
  local env_file="${DATA_DIR}/botbod.env"
  local py312 compose_ok="不可用"
  py312="$(probe_python_312 || true)"
  if docker_compose_available; then
    compose_ok="可用"
  fi

  info "================ BotBod 一键快速启动执行计划（模拟运行） ================"
  info "运行模式:          ${effective_mode}$([ -z "$MODE" ] && printf '（自动探测）' || printf '（用户指定）')"
  info "工作区根目录:      ${PROJECT_ROOT}"
  info "数据持久化目录:    ${DATA_DIR}（目标权限 0700）"
  info "环境配置文件:      ${env_file}（目标权限 0600）"
  info "主服务与控制台端口: ${HTTP_PORT}"
  info "MCP 服务端口:      ${MCP_PORT}"
  info "内置控制台地址:    http://127.0.0.1:${HTTP_PORT}/"
  if [ -n "$PUBLIC_URL" ]; then
    info "公网访问基础地址:  ${PUBLIC_URL}"
  else
    info "公网访问基础地址:  <未设置>"
  fi
  if [ -n "$TUNNEL_TOKEN" ]; then
    info "Cloudflare 隧道:   已提供令牌（Docker 模式下自动附加 --profile tunnel）"
  else
    info "Cloudflare 隧道:   未启用"
  fi
  info "自动打开浏览器:    $([ "$NO_BROWSER" -eq 1 ] && printf '禁用 (--no-browser)' || printf '启用')"
  info "环境探测摘要:      Python>=3.12=${py312:-未检测到} | Docker Compose=${compose_ok}"
  info "计划执行步骤:"
  if [ -f "$env_file" ]; then
    info "  1. 检测到已有 ${env_file}，幂等复用现有密钥与配置，不覆盖用户文件"
  else
    info "  1. 创建目录 ${DATA_DIR}/{db,audit,secrets}（0700），自动生成 64 位十六进制配网 HMAC 密钥与 Ed25519 OAuth 公私钥对（0600），并写入 ${env_file}"
  fi
  if [ "$INIT_ONLY" -eq 1 ]; then
    info "  2. 已启用 --init-only，仅完成目录与密钥初始化，不启动服务进程"
  elif [ "$effective_mode" = "local" ]; then
    info "  2. 校验 Python >= 3.12 与 uvicorn 环境，启动 uvicorn botbod_hub.app:create_app --factory"
    info "  3. 等待 http://127.0.0.1:${HTTP_PORT}/healthz 就绪并输出控制台访问地址"
  else
    if [ -n "$TUNNEL_TOKEN" ]; then
      info "  2. 执行 docker compose -f ${SCRIPT_DIR}/docker-compose.yml --env-file ${env_file} --profile tunnel up -d --build"
    else
      info "  2. 执行 docker compose -f ${SCRIPT_DIR}/docker-compose.yml --env-file ${env_file} up -d --build"
    fi
    info "  3. 输出控制台访问地址与容器编排运维提示"
  fi
  info "========================================================================="
  info "模拟运行完成：未对文件系统执行任何修改。"
}

open_browser_if_allowed() {
  local url="$1"
  if [ "$NO_BROWSER" -eq 1 ]; then
    return 0
  fi
  if command -v open >/dev/null 2>&1; then
    open "$url" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$url" >/dev/null 2>&1 || true
  fi
}

check_healthz_once() {
  local url="$1"
  local py_cmd="$2"
  if [ -n "$py_cmd" ]; then
    "$py_cmd" - "$url" <<'PYEOF' >/dev/null 2>&1
import sys, urllib.request
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(sys.argv[1], timeout=2) as resp:
        raise SystemExit(0 if resp.status == 200 else 1)
except Exception:
    raise SystemExit(1)
PYEOF
    return $?
  fi
  if command -v curl >/dev/null 2>&1; then
    curl --noproxy '*' -fsS --max-time 2 "$url" >/dev/null 2>&1
    return $?
  fi
  return 1
}

wait_for_healthz() {
  local url="$1"
  local pid="$2"
  local py_cmd="$3"
  local max_ticks=$((HEALTH_TIMEOUT_S * 2))
  local tick=0

  if [ "$max_ticks" -lt 2 ]; then
    max_ticks=2
  fi

  while [ "$tick" -lt "$max_ticks" ]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 2
    fi
    if check_healthz_once "$url" "$py_cmd"; then
      return 0
    fi
    sleep 0.5
    tick=$((tick + 1))
  done
  return 1
}

run_local_mode() {
  local env_file="${DATA_DIR}/botbod.env"
  local py_cmd py_dir uvicorn_bin=""

  py_cmd="$(probe_python_312 || true)"
  if [ -z "$py_cmd" ]; then
    err "未检测到 Python >= 3.12 环境，请先安装 Python 3.12+ 或通过 --mode docker 运行"
    exit 1
  fi

  py_dir="$(dirname "$py_cmd")"
  if [ -x "${py_dir}/uvicorn" ]; then
    uvicorn_bin="${py_dir}/uvicorn"
  elif "$py_cmd" -c 'import uvicorn' >/dev/null 2>&1; then
    uvicorn_bin=""
  elif [ -z "$PYTHON_BIN" ] && command -v uvicorn >/dev/null 2>&1; then
    uvicorn_bin="$(command -v uvicorn)"
  else
    err "当前 Python 环境未安装 uvicorn（${py_cmd}），请先安装项目依赖或切换至 --mode docker"
    exit 1
  fi

  load_env_file_into_process "$env_file"

  if [ "$HTTP_PORT_EXPLICIT" -eq 1 ]; then
    export BOTBOD_HTTP_PORT="$HTTP_PORT"
  fi
  if [ "$MCP_PORT_EXPLICIT" -eq 1 ]; then
    export BOTBOD_MCP_PORT="$MCP_PORT"
  fi
  if [ "$PUBLIC_URL_EXPLICIT" -eq 1 ]; then
    export BOTBOD_PUBLIC_BASE_URL="$PUBLIC_URL"
  fi
  if [ "$TUNNEL_TOKEN_EXPLICIT" -eq 1 ]; then
    export BOTBOD_CLOUDFLARE_TUNNEL_TOKEN="$TUNNEL_TOKEN"
  fi

  local effective_host="${BOTBOD_HTTP_HOST:-127.0.0.1}"
  local effective_port="${BOTBOD_HTTP_PORT:-$HTTP_PORT}"
  local effective_public="${BOTBOD_PUBLIC_BASE_URL:-}"
  local effective_tunnel="${BOTBOD_CLOUDFLARE_TUNNEL_TOKEN:-}"
  local probe_host="$effective_host"
  if [ "$probe_host" = "0.0.0.0" ] || [ "$probe_host" = "::" ]; then
    probe_host="127.0.0.1"
  fi
  local health_url="http://${probe_host}:${effective_port}/healthz"
  local console_url="http://${probe_host}:${effective_port}/"

  local repo_pythonpath="${PROJECT_ROOT}/hub/src:${PROJECT_ROOT}/adapters/_sdk/src:${PROJECT_ROOT}"
  if [ -n "${PYTHONPATH:-}" ]; then
    export PYTHONPATH="${repo_pythonpath}:${PYTHONPATH}"
  else
    export PYTHONPATH="${repo_pythonpath}"
  fi

  info "正在使用本地模式启动 BotBod 中枢 (${py_cmd})..."
  if [ -n "$uvicorn_bin" ]; then
    "$uvicorn_bin" botbod_hub.app:create_app --factory \
      --host "$effective_host" --port "$effective_port" &
  else
    "$py_cmd" -m uvicorn botbod_hub.app:create_app --factory \
      --host "$effective_host" --port "$effective_port" &
  fi
  HUB_PID=$!

  local wait_rc=0
  wait_for_healthz "$health_url" "$HUB_PID" "$py_cmd" || wait_rc=$?
  if [ "$wait_rc" -eq 2 ]; then
    err "BotBod 中枢进程启动后异常提前退出，请检查上方日志输出。"
    exit 1
  elif [ "$wait_rc" -ne 0 ]; then
    err "等待中枢健康检查就绪超时 (${health_url})，正在停止服务进程..."
    kill -TERM "$HUB_PID" 2>/dev/null || true
    wait "$HUB_PID" 2>/dev/null || true
    exit 1
  fi

  info "========================================================================="
  info "BotBod 中枢已就绪！"
  info "  控制台访问地址: ${console_url}"
  info "  健康检查端点:   ${health_url}"
  info "  数据与密钥目录: ${DATA_DIR}"
  info "  环境配置文件:   ${env_file}"
  if [ -n "$effective_public" ]; then
    info "  公网访问地址:   ${effective_public}"
  fi
  if [ -n "$effective_tunnel" ]; then
    info "  隧道提示:       已提供 Cloudflare 隧道令牌；如需自动拉起加密隧道边车，请使用 --mode docker"
  fi
  info "  按 Ctrl+C 可优雅停止服务。"
  info "========================================================================="

  open_browser_if_allowed "$console_url"

  wait "$HUB_PID"
  HUB_PID=""
}

run_docker_mode() {
  local env_file="${DATA_DIR}/botbod.env"

  if ! command -v docker >/dev/null 2>&1; then
    err "未检测到 docker 命令，请先安装 Docker Desktop / Docker Engine，或改用 --mode local"
    exit 1
  fi
  if ! docker compose version >/dev/null 2>&1; then
    err "当前 Docker 环境未安装 Compose V2 插件（docker compose 不可用）"
    exit 1
  fi

  load_env_file_into_process "$env_file"

  if [ "$HTTP_PORT_EXPLICIT" -eq 1 ]; then
    export BOTBOD_HTTP_PORT="$HTTP_PORT"
  fi
  if [ "$MCP_PORT_EXPLICIT" -eq 1 ]; then
    export BOTBOD_MCP_PORT="$MCP_PORT"
  fi
  if [ "$PUBLIC_URL_EXPLICIT" -eq 1 ]; then
    export BOTBOD_PUBLIC_BASE_URL="$PUBLIC_URL"
  fi
  if [ "$TUNNEL_TOKEN_EXPLICIT" -eq 1 ]; then
    export BOTBOD_CLOUDFLARE_TUNNEL_TOKEN="$TUNNEL_TOKEN"
  fi

  # 若 BOTBOD_OAUTH_PUBLIC_KEY 指向宿主机本地公钥文件，则读取 PEM 文本透传给容器，避免挂载宿主机密钥目录
  local oauth_pub_val="${BOTBOD_OAUTH_PUBLIC_KEY:-}"
  if [ -n "$oauth_pub_val" ] && [ -f "$oauth_pub_val" ] && [ -r "$oauth_pub_val" ]; then
    export BOTBOD_OAUTH_PUBLIC_KEY="$(cat "$oauth_pub_val")"
  fi

  local effective_port="${BOTBOD_HTTP_PORT:-$HTTP_PORT}"
  local effective_public="${BOTBOD_PUBLIC_BASE_URL:-}"
  local effective_tunnel="${BOTBOD_CLOUDFLARE_TUNNEL_TOKEN:-}"
  local console_url="http://127.0.0.1:${effective_port}/"

  local compose_args=(
    compose
    -f "${SCRIPT_DIR}/docker-compose.yml"
    --env-file "${env_file}"
  )
  if [ -n "$effective_tunnel" ]; then
    compose_args+=(--profile tunnel)
  fi
  compose_args+=(up -d --build)

  info "正在通过 Docker Compose 启动 BotBod 容器服务..."
  docker "${compose_args[@]}"

  info "========================================================================="
  info "BotBod 容器服务已拉起！"
  info "  本地控制台地址: ${console_url}"
  info "  数据与密钥文件: ${env_file}"
  if [ -n "$effective_tunnel" ]; then
    info "  加密隧道边车:   已启用 botbod-tunnel (--profile tunnel)"
  fi
  if [ -n "$effective_public" ]; then
    info "  公网访问地址:   ${effective_public}"
  fi
  info "  查看容器状态:   docker compose -f deploy/docker-compose.yml ps"
  info "  停止并清理服务: docker compose -f deploy/docker-compose.yml down"
  info "========================================================================="

  open_browser_if_allowed "$console_url"
}

main() {
  parse_args "$@"
  validate_arguments
  check_data_dir_writable

  local effective_mode
  effective_mode="$(detect_effective_mode)"

  if [ "$DRY_RUN" -eq 1 ]; then
    print_dry_run_plan "$effective_mode"
    exit 0
  fi

  initialize_data_dir

  if [ "$INIT_ONLY" -eq 1 ]; then
    info "初始化完成（--init-only 模式已跳过服务进程拉起）。"
    exit 0
  fi

  if [ "$effective_mode" = "docker" ]; then
    run_docker_mode
  else
    run_local_mode
  fi
}

main "$@"
