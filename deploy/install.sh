#!/usr/bin/env bash
# BotBod 边缘设备与 Linux 宿主机一键部署及预检脚本（严格兼容 GNU Bash 3.2）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 默认运行参数（均可通过命令行标志覆盖）
SUBCOMMAND="install"
SUBCOMMAND_SET=0
DRY_RUN=0
STRICT_SECRETS=0
SKIP_VENV=0
ENV_FILE=""
DATA_DIR="/var/lib/botbod"
LOG_DIR="/var/log/botbod"
PREFIX_DIR="/opt/botbod"
SERVICE_DIR="/etc/systemd/system"
CONFIG_DIR="/etc/botbod"
SERVICE_USER="botbod"
PYTHON_BIN=""
WHEELHOUSE_DIR=""

# 临时文件与新建路径清理列表（用于异常中断时保证零半成品）
TMP_FILES=()
CREATED_FILES=()
CREATED_DIRS=()
INSTALL_COMMITTED=0

dir_recorded_in_created() {
  local target="$1"
  local existing
  if [ "${#CREATED_DIRS[@]}" -eq 0 ]; then
    return 1
  fi
  for existing in "${CREATED_DIRS[@]}"; do
    if [ "$existing" = "$target" ]; then
      return 0
    fi
  done
  return 1
}

cleanup_on_exit() {
  local exit_code=$?
  local f d idx
  if [ "${#TMP_FILES[@]}" -gt 0 ]; then
    for f in "${TMP_FILES[@]}"; do
      if [ -n "$f" ] && [ -e "$f" ]; then
        rm -f "$f" 2>/dev/null || true
      fi
    done
  fi
  if [ "$exit_code" -ne 0 ] && [ "$INSTALL_COMMITTED" -eq 0 ]; then
    if [ "${#CREATED_FILES[@]}" -gt 0 ]; then
      idx=$(( ${#CREATED_FILES[@]} - 1 ))
      while [ "$idx" -ge 0 ]; do
        f="${CREATED_FILES[$idx]}"
        if [ -n "$f" ] && [ -f "$f" ]; then
          rm -f "$f" 2>/dev/null || true
        fi
        idx=$((idx - 1))
      done
    fi
    if [ "${#CREATED_DIRS[@]}" -gt 0 ]; then
      idx=$(( ${#CREATED_DIRS[@]} - 1 ))
      while [ "$idx" -ge 0 ]; do
        d="${CREATED_DIRS[$idx]}"
        if [ -n "$d" ] && [ -d "$d" ]; then
          rm -rf "$d" 2>/dev/null || true
        fi
        idx=$((idx - 1))
      done
    fi
  fi
  return "$exit_code"
}
trap cleanup_on_exit EXIT

usage() {
  cat <<'EOF'
Usage: install.sh [SUBCOMMAND] [OPTIONS]
用法: install.sh [子命令] [选项]

子命令（默认为 install）:
  install            执行完整预检、目录准备、虚拟环境初始化、配置写入与系统服务安装
  check | preflight  仅执行环境变量与数据目录可写性预检，不写入系统目录
  install-service    仅写入环境配置文件与系统服务单元
  docker-up          执行环境变量预检并通过容器编排拉起服务

选项:
  --dry-run                仅执行预检并打印完整执行计划，不修改任何系统目录或文件
  -e, --env-file PATH      指定环境变量配置文件路径（不回退 .env.example）
  --data-dir PATH          数据持久化目录（默认: /var/lib/botbod）
  --log-dir PATH           运行时日志目录（默认: /var/log/botbod）
  --prefix PATH            程序安装前缀目录（默认: /opt/botbod）
  --service-dir PATH       系统服务单元目录（默认: /etc/systemd/system）
  --config-dir PATH        系统配置文件目录（默认: /etc/botbod）
  --service-user USER      服务运行系统用户名称（默认: botbod）
  --python PATH            指定 >=3.12 的 Python 解释器路径（默认自动探测）
  --wheelhouse DIR         指定离线 wheelhouse 目录用于离线安装依赖
  --skip-venv              显式跳过虚拟环境创建与依赖安装（仅限离线预配置渲染）
  --strict-secrets         拒绝示例占位符密钥（正式上线强校验）
  -h, --help               显示本帮助信息并退出

必需环境变量:
  BOTBOD_HTTP_HOST
  BOTBOD_HTTP_PORT
  BOTBOD_MCP_PORT
  BOTBOD_DB_PATH
  BOTBOD_AUDIT_LEDGER_PATH
  BOTBOD_PROVISIONING_HMAC_SECRET
  BOTBOD_OAUTH_PUBLIC_KEY
EOF
}

err() {
  printf '错误：%s\n' "$*" >&2
}

info() {
  printf '%s\n' "$*"
}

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
      install|check|preflight|install-service|docker-up)
        if [ "$SUBCOMMAND_SET" -eq 1 ]; then
          err "检测到多余的位置参数或重复子命令: $1"
          usage >&2
          exit 2
        fi
        SUBCOMMAND="$1"
        SUBCOMMAND_SET=1
        shift
        ;;
      --dry-run)
        DRY_RUN=1
        shift
        ;;
      --strict-secrets)
        STRICT_SECRETS=1
        shift
        ;;
      --skip-venv)
        SKIP_VENV=1
        shift
        ;;
      -e|--env-file)
        require_option_arg "$1" "$#" "${2-}"
        ENV_FILE="$2"
        shift 2
        ;;
      --env-file=*)
        require_nonempty_inline_arg "--env-file" "${1#--env-file=}"
        ENV_FILE="${1#--env-file=}"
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
      --log-dir)
        require_option_arg "$1" "$#" "${2-}"
        LOG_DIR="$2"
        shift 2
        ;;
      --log-dir=*)
        require_nonempty_inline_arg "--log-dir" "${1#--log-dir=}"
        LOG_DIR="${1#--log-dir=}"
        shift
        ;;
      --prefix)
        require_option_arg "$1" "$#" "${2-}"
        PREFIX_DIR="$2"
        shift 2
        ;;
      --prefix=*)
        require_nonempty_inline_arg "--prefix" "${1#--prefix=}"
        PREFIX_DIR="${1#--prefix=}"
        shift
        ;;
      --service-dir)
        require_option_arg "$1" "$#" "${2-}"
        SERVICE_DIR="$2"
        shift 2
        ;;
      --service-dir=*)
        require_nonempty_inline_arg "--service-dir" "${1#--service-dir=}"
        SERVICE_DIR="${1#--service-dir=}"
        shift
        ;;
      --config-dir)
        require_option_arg "$1" "$#" "${2-}"
        CONFIG_DIR="$2"
        shift 2
        ;;
      --config-dir=*)
        require_nonempty_inline_arg "--config-dir" "${1#--config-dir=}"
        CONFIG_DIR="${1#--config-dir=}"
        shift
        ;;
      --service-user)
        require_option_arg "$1" "$#" "${2-}"
        SERVICE_USER="$2"
        shift 2
        ;;
      --service-user=*)
        require_nonempty_inline_arg "--service-user" "${1#--service-user=}"
        SERVICE_USER="${1#--service-user=}"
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
      --wheelhouse)
        require_option_arg "$1" "$#" "${2-}"
        WHEELHOUSE_DIR="$2"
        shift 2
        ;;
      --wheelhouse=*)
        require_nonempty_inline_arg "--wheelhouse" "${1#--wheelhouse=}"
        WHEELHOUSE_DIR="${1#--wheelhouse=}"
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
        err "未知参数或子命令: $1"
        usage >&2
        exit 2
        ;;
    esac
  done
}

# 解析 .env 值：支持单双引号、转义、引号内 # 保留以及引号外行内 # 注释与尾部空白剥离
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

# 安全读取环境变量文件（不直接 source，避免执行任意指令）
load_env_file() {
  local file_path="$1"
  local line key raw_val val

  if [ ! -f "$file_path" ] || [ ! -r "$file_path" ]; then
    err "指定的环境配置文件不存在或不可读: ${file_path}"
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
    # 仅在当前进程未显式声明该变量时从配置文件注入（保留外部显式覆写）
    if ! env_is_declared "$key"; then
      export "${key}=${val}"
    fi
  done < "$file_path"
}

env_is_declared() {
  local var_name="$1"
  local marker
  eval "marker=\${${var_name}+SET}"
  [ "$marker" = "SET" ]
}

get_env_value() {
  local var_name="$1"
  eval "printf '%s' \"\${${var_name}-}\""
}

is_blank_or_empty() {
  local s="$1"
  local stripped
  stripped="$(printf '%s' "$s" | tr -d '[:space:]')"
  [ -z "$stripped" ]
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

validate_required_env() {
  local required_vars=(
    "BOTBOD_HTTP_HOST"
    "BOTBOD_HTTP_PORT"
    "BOTBOD_MCP_PORT"
    "BOTBOD_DB_PATH"
    "BOTBOD_AUDIT_LEDGER_PATH"
    "BOTBOD_PROVISIONING_HMAC_SECRET"
    "BOTBOD_OAUTH_PUBLIC_KEY"
  )
  local missing=()
  local var_name val

  for var_name in "${required_vars[@]}"; do
    val="$(get_env_value "$var_name")"
    if is_blank_or_empty "$val"; then
      missing+=("$var_name")
    fi
  done

  if [ "${#missing[@]}" -gt 0 ]; then
    for var_name in "${missing[@]}"; do
      err "缺少必需环境变量（或值为纯空白）: ${var_name}"
    done
    err "请通过 --env-file 指定完整配置文件或在当前环境中导出上述全部必需变量。"
    exit 1
  fi

  if [ "$STRICT_SECRETS" -eq 1 ]; then
    local hmac_secret oauth_key
    hmac_secret="$(get_env_value "BOTBOD_PROVISIONING_HMAC_SECRET")"
    oauth_key="$(get_env_value "BOTBOD_OAUTH_PUBLIC_KEY")"

    case "$hmac_secret" in
      REPLACE_WITH_*)
        err "严格校验失败：BOTBOD_PROVISIONING_HMAC_SECRET 仍为占位符"
        exit 1
        ;;
    esac
    case "$oauth_key" in
      REPLACE_WITH_*)
        err "严格校验失败：BOTBOD_OAUTH_PUBLIC_KEY 仍为占位符"
        exit 1
        ;;
    esac
  fi
}

python_meets_min_version() {
  local py_cmd="$1"
  if [ -z "$py_cmd" ] || [ ! -x "$py_cmd" ]; then
    return 1
  fi
  "$py_cmd" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' >/dev/null 2>&1
}

resolve_python_bin() {
  local cand resolved
  if [ -n "$PYTHON_BIN" ]; then
    if [ -x "$PYTHON_BIN" ]; then
      resolved="$PYTHON_BIN"
    else
      resolved="$(command -v "$PYTHON_BIN" 2>/dev/null || true)"
    fi
    if ! python_meets_min_version "$resolved"; then
      err "指定的 Python 解释器不可用或版本低于 3.12: ${PYTHON_BIN}"
      exit 1
    fi
    PYTHON_BIN="$resolved"
    return 0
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
      PYTHON_BIN="$cand"
      return 0
    fi
  done
  return 1
}

# 判定已存在目录是否真正具备写入权限（同时检查文件测试符与权限位写标志）
dir_has_write_access() {
  local dir_path="$1"
  local perms_str perm_bits

  if [ ! -d "$dir_path" ]; then
    return 1
  fi
  if [ ! -w "$dir_path" ]; then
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
    cur="$(dirname "$cur")"
  done
  printf '%s' "$cur"
}

check_dir_writable() {
  local target_dir="$1"
  local label="$2"
  local ancestor

  if [ -z "$target_dir" ]; then
    err "${label} 路径不能为空"
    return 1
  fi

  if [ -e "$target_dir" ]; then
    if [ ! -d "$target_dir" ]; then
      err "${label} 已存在但不是目录: ${target_dir}"
      return 1
    fi
    if ! dir_has_write_access "$target_dir"; then
      err "${label} 不可写（无写入权限）: ${target_dir}"
      return 1
    fi
    return 0
  fi

  ancestor="$(find_existing_ancestor "$target_dir")"
  if [ ! -d "$ancestor" ] || ! dir_has_write_access "$ancestor"; then
    err "${label} 不可写（祖先目录 ${ancestor} 无写入权限）: ${target_dir}"
    return 1
  fi
  return 0
}

is_system_protected_path() {
  local path="$1"
  case "$path" in
    /etc|/etc/*|/opt|/opt/*|/var|/var/*|/usr|/usr/*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

preflight_write_permissions() {
  local mode="$1"
  local targets=()
  local labels=()
  local idx path label
  local uid

  uid="$(id -u)"

  if [ "$mode" = "install" ]; then
    targets=("$DATA_DIR" "$LOG_DIR" "$PREFIX_DIR" "$CONFIG_DIR" "$SERVICE_DIR")
    labels=("数据目录 (--data-dir)" "日志目录 (--log-dir)" "程序目录 (--prefix)" "配置目录 (--config-dir)" "服务目录 (--service-dir)")
  elif [ "$mode" = "install-service" ]; then
    targets=("$DATA_DIR" "$LOG_DIR" "$CONFIG_DIR" "$SERVICE_DIR")
    labels=("数据目录 (--data-dir)" "日志目录 (--log-dir)" "配置目录 (--config-dir)" "服务目录 (--service-dir)")
  fi

  if [ -d "${CONFIG_DIR}/botbod.env" ]; then
    err "目标配置文件路径已是目录，拒绝覆盖为文件: ${CONFIG_DIR}/botbod.env"
    exit 1
  fi
  if [ -d "${SERVICE_DIR}/botbod-hub.service" ]; then
    err "目标服务单元路径已是目录，拒绝覆盖为文件: ${SERVICE_DIR}/botbod-hub.service"
    exit 1
  fi

  idx=0
  while [ "$idx" -lt "${#targets[@]}" ]; do
    path="${targets[$idx]}"
    label="${labels[$idx]}"
    if ! check_dir_writable "$path" "$label"; then
      if [ "$uid" -ne 0 ] && is_system_protected_path "$path"; then
        err "当前为非特权用户（uid=${uid}），向系统目录写入需要管理员权限；请使用 sudo 重新运行，或通过 --prefix / --config-dir / --service-dir / --data-dir / --log-dir 指定可写的用户目录。"
      else
        err "前置权限校验未通过，未对文件系统做任何修改（零半成品残留）。"
      fi
      exit 1
    fi
    idx=$((idx + 1))
  done
}

mask_secret() {
  local val="$1"
  if [ -z "$val" ]; then
    printf '<空>'
    return 0
  fi
  case "$val" in
    REPLACE_WITH_*)
      printf '<未替换占位符:%s>' "$val"
      return 0
      ;;
  esac
  printf '<已配置，长度=%s>' "${#val}"
}

resolve_compose_env_file() {
  if [ -n "$ENV_FILE" ]; then
    printf '%s' "$ENV_FILE"
  elif [ -f "${PWD}/.env" ]; then
    printf '%s' "${PWD}/.env"
  elif [ -f "${SCRIPT_DIR}/.env" ]; then
    printf '%s' "${SCRIPT_DIR}/.env"
  else
    printf ''
  fi
}

print_execution_plan() {
  local uid compose_env
  uid="$(id -u)"
  compose_env="$(resolve_compose_env_file)"

  info "================ BotBod 部署执行计划（模拟运行） ================"
  info "子命令:            ${SUBCOMMAND}"
  info "当前用户标识:      uid=${uid}（目标服务用户: ${SERVICE_USER}）"
  info "工作区根目录:      ${PROJECT_ROOT}"
  info "环境配置文件:      ${ENV_FILE:-<来自当前进程环境或工作目录 .env>}"
  info "程序安装目录:      ${PREFIX_DIR}"
  info "数据持久化目录:    ${DATA_DIR}"
  info "运行时日志目录:    ${LOG_DIR}"
  info "系统配置目录:      ${CONFIG_DIR}"
  info "系统服务单元目录:  ${SERVICE_DIR}"
  if [ "$SUBCOMMAND" = "install" ]; then
    if [ "$SKIP_VENV" -eq 1 ]; then
      info "虚拟环境模式:      已启用 --skip-venv（跳过虚拟环境初始化与依赖安装）"
    else
      info "虚拟环境路径:      ${PREFIX_DIR}/.venv（Python: ${PYTHON_BIN:-自动探测 >=3.12}）"
      if [ -n "$WHEELHOUSE_DIR" ]; then
        info "离线 Wheel 源:     ${WHEELHOUSE_DIR}"
      fi
    fi
  fi
  info "核心配置摘要:"
  info "  - 监听地址端口:  $(get_env_value BOTBOD_HTTP_HOST):$(get_env_value BOTBOD_HTTP_PORT) (MCP: $(get_env_value BOTBOD_MCP_PORT))"
  info "  - 数据库路径:    $(get_env_value BOTBOD_DB_PATH)"
  info "  - 审计账本路径:  $(get_env_value BOTBOD_AUDIT_LEDGER_PATH)"
  info "  - 配网 HMAC:     $(mask_secret "$(get_env_value BOTBOD_PROVISIONING_HMAC_SECRET)")"
  info "  - OAuth 公钥:    $(mask_secret "$(get_env_value BOTBOD_OAUTH_PUBLIC_KEY)")"
  info "计划执行步骤:"
  if [ "$SUBCOMMAND" = "docker-up" ]; then
    info "  1. 校验环境变量与容器编排配置 (${SCRIPT_DIR}/docker-compose.yml)"
    if [ -n "$compose_env" ]; then
      info "  2. 透传 --env-file ${compose_env} 执行容器镜像构建并拉起非特权容器服务 botbod-hub"
    else
      info "  2. 使用当前进程环境变量执行容器镜像构建并拉起非特权容器服务 botbod-hub"
    fi
  else
    info "  1. 创建数据与日志目录: ${DATA_DIR}/{db,audit,registry,sockets} 与 ${LOG_DIR}"
    if [ "$SUBCOMMAND" = "install" ]; then
      if [ "$SKIP_VENV" -eq 1 ]; then
        info "  2. 安装运行时代码与契约至 ${PREFIX_DIR}（跳过虚拟环境创建）"
      else
        info "  2. 安装运行时代码与契约至 ${PREFIX_DIR} 并初始化 Python 3.12 虚拟环境 (${PREFIX_DIR}/.venv)"
      fi
    fi
    info "  3. 原子写入环境配置文件 ${CONFIG_DIR}/botbod.env (权限 0600)"
    info "  4. 单遍渲染并写入服务单元文件 ${SERVICE_DIR}/botbod-hub.service"
    info "  5. 重载系统服务管理器配置（若系统存在 systemctl）"
  fi
  if [ "$uid" -ne 0 ]; then
    if ! check_dir_writable "$PREFIX_DIR" "程序目录" >/dev/null 2>&1 \
      || ! check_dir_writable "$LOG_DIR" "日志目录" >/dev/null 2>&1 \
      || ! check_dir_writable "$CONFIG_DIR" "配置目录" >/dev/null 2>&1 \
      || ! check_dir_writable "$SERVICE_DIR" "服务目录" >/dev/null 2>&1; then
      info "提示：当前非特权用户对部分默认系统目录无写权限；正式执行安装需使用 sudo 或改用用户可写路径参数。"
    fi
  fi
  info "==================================================================="
  info "模拟运行完成：未对文件系统执行任何修改。"
}

ensure_dir_tracked() {
  local target_dir="$1"
  local cur="$target_dir"
  local pending=()
  local idx parent

  if [ -d "$target_dir" ]; then
    return 0
  fi
  if [ -e "$target_dir" ]; then
    err "路径已存在但不是目录: ${target_dir}"
    exit 1
  fi

  while [ ! -e "$cur" ]; do
    pending+=("$cur")
    if [ "$cur" = "/" ] || [ "$cur" = "." ]; then
      break
    fi
    parent="$(dirname "$cur")"
    if [ "$parent" = "$cur" ]; then
      break
    fi
    cur="$parent"
  done

  if [ -e "$cur" ] && [ ! -d "$cur" ]; then
    err "父路径已存在但不是目录: ${cur}"
    exit 1
  fi

  idx=$(( ${#pending[@]} - 1 ))
  while [ "$idx" -ge 0 ]; do
    local seg="${pending[$idx]}"
    if [ ! -d "$seg" ]; then
      mkdir "$seg"
      if ! dir_recorded_in_created "$seg"; then
        CREATED_DIRS+=("$seg")
      fi
    fi
    idx=$((idx - 1))
  done
}

copy_file_tracked() {
  local src_file="$1"
  local dest_file="$2"
  local existed=0

  if [ -d "$dest_file" ]; then
    err "目标路径是已存在目录，拒绝覆盖为文件: ${dest_file}"
    exit 1
  fi
  if [ -e "$dest_file" ]; then
    existed=1
  fi
  cp -f "$src_file" "$dest_file"
  if [ "$existed" -eq 0 ]; then
    CREATED_FILES+=("$dest_file")
  fi
}

copy_tree_contents() {
  local src_dir="$1"
  local dest_dir="$2"
  local rel_path src_item dest_item

  ensure_dir_tracked "$dest_dir"

  while IFS= read -r -d '' rel_path; do
    rel_path="${rel_path#./}"
    if [ -z "$rel_path" ] || [ "$rel_path" = "." ]; then
      continue
    fi
    src_item="${src_dir}/${rel_path}"
    dest_item="${dest_dir}/${rel_path}"
    if [ -d "$src_item" ]; then
      ensure_dir_tracked "$dest_item"
    elif [ -f "$src_item" ]; then
      ensure_dir_tracked "$(dirname "$dest_item")"
      copy_file_tracked "$src_item" "$dest_item"
    fi
  done < <(
    cd "$src_dir" && find . -mindepth 1 \
      \( -name '__pycache__' -o -name '.pytest_cache' -o -name '.ruff_cache' -o -name '.mypy_cache' -o -name '.venv' \) -prune \
      -o -print0
  )
}

write_atomic_file() {
  local target_file="$1"
  local mode="$2"
  local content_tmp existed=0

  if [ -d "$target_file" ]; then
    err "目标路径是已存在目录，拒绝覆写为文件: ${target_file}"
    exit 1
  fi
  if [ -e "$target_file" ]; then
    existed=1
  fi

  content_tmp="$(mktemp "${target_file}.tmp.XXXXXX")"
  TMP_FILES+=("$content_tmp")
  cat > "$content_tmp"
  chmod "$mode" "$content_tmp"
  mv -f "$content_tmp" "$target_file"
  if [ "$existed" -eq 0 ]; then
    CREATED_FILES+=("$target_file")
  fi
}

render_env_file() {
  local dest_file="${CONFIG_DIR}/botbod.env"
  local var_list=(
    "BOTBOD_CONFIG_FILE"
    "BOTBOD_HTTP_HOST"
    "BOTBOD_HTTP_PORT"
    "BOTBOD_MCP_PORT"
    "BOTBOD_DB_PATH"
    "BOTBOD_AUDIT_LEDGER_PATH"
    "BOTBOD_PLUGINS_DIR"
    "BOTBOD_PROVISIONING_HMAC_SECRET"
    "BOTBOD_OAUTH_PUBLIC_KEY"
    "BOTBOD_APPROVAL_TIMEOUT_S"
    "BOTBOD_DND_ENABLED"
    "BOTBOD_CAMERA_AUTHORIZED_NODES"
    "BOTBOD_MEDIA_STUB_MODE"
    "BOTBOD_DISABLE_PUBLIC_ENDPOINTS"
  )
  local var_name val buf_tmp

  # 写入前先校验所有变量值不含真实换行或回车，防止破坏 env 文件键值对格式
  for var_name in "${var_list[@]}"; do
    if env_is_declared "$var_name"; then
      val="$(get_env_value "$var_name")"
      if contains_newline_or_cr "$val"; then
        err "环境变量 ${var_name} 包含非法换行符或回车符，拒绝写入配置文件 ${dest_file}"
        exit 1
      fi
    fi
  done

  buf_tmp="$(mktemp "${dest_file}.buf.XXXXXX")"
  TMP_FILES+=("$buf_tmp")
  {
    printf '# 由 deploy/install.sh 生成的 BotBod 运行时环境变量文件\n'
    for var_name in "${var_list[@]}"; do
      if env_is_declared "$var_name"; then
        val="$(get_env_value "$var_name")"
        printf '%s=%s\n' "$var_name" "$val"
      fi
    done
  } > "$buf_tmp"
  write_atomic_file "$dest_file" "0600" < "$buf_tmp"
}

render_service_unit() {
  local src_unit="${SCRIPT_DIR}/botbod-hub.service"
  local dest_unit="${SERVICE_DIR}/botbod-hub.service"
  local line exec_val buf_tmp

  if [ ! -f "$src_unit" ]; then
    err "缺少服务单元模板文件: ${src_unit}"
    exit 1
  fi

  # 单遍逐行精确替换，彻底杜绝链式 sed 导致的路径串扰与分隔符冲突；通过临时缓冲文件避免管道子 Shell 丢失状态
  buf_tmp="$(mktemp "${dest_unit}.buf.XXXXXX")"
  TMP_FILES+=("$buf_tmp")
  {
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line%$'\r'}"
      case "$line" in
        User=*)
          printf 'User=%s\n' "$SERVICE_USER"
          ;;
        Group=*)
          printf 'Group=%s\n' "$SERVICE_USER"
          ;;
        WorkingDirectory=*)
          printf 'WorkingDirectory=%s\n' "$PREFIX_DIR"
          ;;
        EnvironmentFile=*)
          printf 'EnvironmentFile=%s/botbod.env\n' "$CONFIG_DIR"
          ;;
        ExecStart=*)
          exec_val="${line#ExecStart=}"
          case "$exec_val" in
            /opt/botbod*)
              exec_val="${PREFIX_DIR}${exec_val#/opt/botbod}"
              ;;
          esac
          printf 'ExecStart=%s\n' "$exec_val"
          ;;
        ReadWritePaths=*)
          printf 'ReadWritePaths=%s %s\n' "$DATA_DIR" "$LOG_DIR"
          ;;
        *)
          printf '%s\n' "$line"
          ;;
      esac
    done < "$src_unit"
  } > "$buf_tmp"
  write_atomic_file "$dest_unit" "0644" < "$buf_tmp"
}

install_venv_and_deps() {
  local venv_dir="${PREFIX_DIR}/.venv"
  local venv_py="${venv_dir}/bin/python"
  local third_party_list=()
  local dep_line plugin_dir

  if ! resolve_python_bin; then
    err "未找到版本 >= 3.12 的 Python 解释器；请安装 Python 3.12+、通过 --python 指定路径，或传 --skip-venv 跳过虚拟环境初始化。"
    exit 1
  fi

  if [ -n "$WHEELHOUSE_DIR" ] && [ ! -d "$WHEELHOUSE_DIR" ]; then
    err "指定的 --wheelhouse 目录不存在或不是目录: ${WHEELHOUSE_DIR}"
    exit 1
  fi

  if [ -e "$venv_dir" ] && [ ! -d "$venv_dir" ]; then
    err "虚拟环境目标路径已存在但不是目录: ${venv_dir}"
    exit 1
  fi

  if [ ! -d "$venv_dir" ]; then
    if ! dir_recorded_in_created "$venv_dir"; then
      CREATED_DIRS+=("$venv_dir")
    fi
    if [ -z "$WHEELHOUSE_DIR" ] && command -v uv >/dev/null 2>&1; then
      uv venv --offline --seed --python "$PYTHON_BIN" "$venv_dir" >/dev/null 2>&1 \
        || "$PYTHON_BIN" -m venv "$venv_dir"
    else
      "$PYTHON_BIN" -m venv "$venv_dir"
    fi
  fi

  if [ ! -x "$venv_py" ]; then
    err "虚拟环境创建失败，未生成 Python 可执行文件: ${venv_py}"
    exit 1
  fi

  # 合并提取根工程、hub、adapters/_sdk 及全部适配器声明的三方依赖
  while IFS= read -r dep_line; do
    if [ -n "$dep_line" ]; then
      third_party_list+=("$dep_line")
    fi
  done < <(
    "$venv_py" -c '
import pathlib, re, sys, tomllib
prefix = pathlib.Path(sys.argv[1])
files = []
for candidate in [prefix / "pyproject.toml", prefix / "hub" / "pyproject.toml", prefix / "adapters" / "_sdk" / "pyproject.toml"]:
    if candidate.is_file():
        files.append(candidate)
adapters_dir = prefix / "adapters"
if adapters_dir.is_dir():
    for candidate in sorted(adapters_dir.glob("*/pyproject.toml")):
        if candidate not in files:
            files.append(candidate)
local_names = set()
deps = []
seen = set()
for f in files:
    data = tomllib.loads(f.read_text(encoding="utf-8"))
    proj = data.get("project", {})
    name = proj.get("name")
    if name:
        local_names.add(re.sub(r"[-_.]+", "-", name).lower())
    for dep in proj.get("dependencies", []):
        if dep not in seen:
            seen.add(dep)
            deps.append(dep)
for d in deps:
    pkg = re.sub(r"[-_.]+", "-", re.split(r"[<>=!~;\[\s]", d, 1)[0]).lower()
    if pkg not in local_names:
        print(d)
' "$PREFIX_DIR"
  )

  if [ -n "$WHEELHOUSE_DIR" ]; then
    if [ "${#third_party_list[@]}" -gt 0 ]; then
      if ! "$venv_py" -m pip install --no-cache-dir --no-index --find-links "$WHEELHOUSE_DIR" "${third_party_list[@]}"; then
        err "离线安装三方依赖失败（wheelhouse: ${WHEELHOUSE_DIR}）"
        exit 1
      fi
    fi
    local pip_local_args=(install --no-cache-dir --no-index --find-links "$WHEELHOUSE_DIR" --no-deps)
    if "$venv_py" -c 'import setuptools' >/dev/null 2>&1; then
      pip_local_args+=(--no-build-isolation)
    fi
    if [ -f "${PREFIX_DIR}/hub/pyproject.toml" ]; then
      if ! "$venv_py" -m pip "${pip_local_args[@]}" "${PREFIX_DIR}/hub"; then
        err "离线安装 hub 本地包失败"
        exit 1
      fi
    fi
    if [ -f "${PREFIX_DIR}/adapters/_sdk/pyproject.toml" ]; then
      if ! "$venv_py" -m pip "${pip_local_args[@]}" "${PREFIX_DIR}/adapters/_sdk"; then
        err "离线安装 adapters/_sdk 本地包失败"
        exit 1
      fi
    fi
    if [ -d "${PREFIX_DIR}/adapters" ]; then
      for plugin_dir in "${PREFIX_DIR}/adapters"/*; do
        if [ -d "$plugin_dir" ] && [ "$(basename "$plugin_dir")" != "_sdk" ] && [ -f "$plugin_dir/pyproject.toml" ]; then
          if ! "$venv_py" -m pip "${pip_local_args[@]}" "$plugin_dir"; then
            err "离线安装适配器包失败: ${plugin_dir}"
            exit 1
          fi
        fi
      done
    fi
  else
    if command -v uv >/dev/null 2>&1; then
      if [ "${#third_party_list[@]}" -gt 0 ]; then
        if ! uv pip install --python "$venv_py" "${third_party_list[@]}"; then
          err "安装运行时三方依赖失败，正在触发回滚"
          exit 1
        fi
      fi
      if [ -f "${PREFIX_DIR}/hub/pyproject.toml" ]; then
        uv pip install --python "$venv_py" --no-deps "${PREFIX_DIR}/hub" || { err "安装 hub 本地包失败"; exit 1; }
      fi
      if [ -f "${PREFIX_DIR}/adapters/_sdk/pyproject.toml" ]; then
        uv pip install --python "$venv_py" --no-deps "${PREFIX_DIR}/adapters/_sdk" || { err "安装 adapters/_sdk 本地包失败"; exit 1; }
      fi
      if [ -d "${PREFIX_DIR}/adapters" ]; then
        for plugin_dir in "${PREFIX_DIR}/adapters"/*; do
          if [ -d "$plugin_dir" ] && [ "$(basename "$plugin_dir")" != "_sdk" ] && [ -f "$plugin_dir/pyproject.toml" ]; then
            uv pip install --python "$venv_py" --no-deps "$plugin_dir" || { err "安装适配器包失败: ${plugin_dir}"; exit 1; }
          fi
        done
      fi
    else
      if [ "${#third_party_list[@]}" -gt 0 ]; then
        if ! "$venv_py" -m pip install --no-cache-dir "${third_party_list[@]}"; then
          err "安装运行时三方依赖失败，正在触发回滚"
          exit 1
        fi
      fi
      if [ -f "${PREFIX_DIR}/hub/pyproject.toml" ]; then
        "$venv_py" -m pip install --no-cache-dir --no-deps "${PREFIX_DIR}/hub" || { err "安装 hub 本地包失败"; exit 1; }
      fi
      if [ -f "${PREFIX_DIR}/adapters/_sdk/pyproject.toml" ]; then
        "$venv_py" -m pip install --no-cache-dir --no-deps "${PREFIX_DIR}/adapters/_sdk" || { err "安装 adapters/_sdk 本地包失败"; exit 1; }
      fi
      if [ -d "${PREFIX_DIR}/adapters" ]; then
        for plugin_dir in "${PREFIX_DIR}/adapters"/*; do
          if [ -d "$plugin_dir" ] && [ "$(basename "$plugin_dir")" != "_sdk" ] && [ -f "$plugin_dir/pyproject.toml" ]; then
            "$venv_py" -m pip install --no-cache-dir --no-deps "$plugin_dir" || { err "安装适配器包失败: ${plugin_dir}"; exit 1; }
          fi
        done
      fi
    fi
  fi

  if [ ! -x "${venv_dir}/bin/uvicorn" ]; then
    err "虚拟环境缺少可执行文件 ${venv_dir}/bin/uvicorn，拒绝交付残缺安装结果"
    exit 1
  fi
}

execute_install() {
  ensure_dir_tracked "${DATA_DIR}"
  ensure_dir_tracked "${DATA_DIR}/db"
  ensure_dir_tracked "${DATA_DIR}/audit"
  ensure_dir_tracked "${DATA_DIR}/registry"
  ensure_dir_tracked "${DATA_DIR}/sockets"
  ensure_dir_tracked "${LOG_DIR}"
  ensure_dir_tracked "${CONFIG_DIR}"
  ensure_dir_tracked "${SERVICE_DIR}"

  if [ "$SUBCOMMAND" = "install" ]; then
    ensure_dir_tracked "${PREFIX_DIR}"
    if [ -f "${PROJECT_ROOT}/pyproject.toml" ]; then
      copy_file_tracked "${PROJECT_ROOT}/pyproject.toml" "${PREFIX_DIR}/pyproject.toml"
    fi
    if [ -d "${PROJECT_ROOT}/spec" ]; then
      copy_tree_contents "${PROJECT_ROOT}/spec" "${PREFIX_DIR}/spec"
    fi
    if [ -d "${PROJECT_ROOT}/hub" ]; then
      copy_tree_contents "${PROJECT_ROOT}/hub" "${PREFIX_DIR}/hub"
    fi
    if [ -d "${PROJECT_ROOT}/adapters" ]; then
      copy_tree_contents "${PROJECT_ROOT}/adapters" "${PREFIX_DIR}/adapters"
    fi
    if [ "$SKIP_VENV" -eq 0 ]; then
      install_venv_and_deps
    fi
  fi

  render_env_file
  render_service_unit
  INSTALL_COMMITTED=1

  info "安装完成："
  info "  - 数据目录：${DATA_DIR}"
  info "  - 日志目录：${LOG_DIR}"
  if [ "$SUBCOMMAND" = "install" ]; then
    info "  - 程序目录：${PREFIX_DIR}"
    if [ "$SKIP_VENV" -eq 0 ]; then
      info "  - 虚拟环境：${PREFIX_DIR}/.venv"
    fi
  fi
  info "  - 配置文件：${CONFIG_DIR}/botbod.env"
  info "  - 服务单元：${SERVICE_DIR}/botbod-hub.service"
  if command -v systemctl >/dev/null 2>&1; then
    info "可执行以下命令重载并启动服务："
    info "  sudo systemctl daemon-reload && sudo systemctl enable --now botbod-hub.service"
  fi
}

execute_docker_up() {
  local compose_env
  if ! command -v docker >/dev/null 2>&1; then
    err "未检测到 docker 命令，请先安装 Docker 引擎与 Compose 插件"
    exit 1
  fi
  compose_env="$(resolve_compose_env_file)"
  if docker compose version >/dev/null 2>&1; then
    if [ -n "$compose_env" ]; then
      docker compose -f "${SCRIPT_DIR}/docker-compose.yml" --env-file "${compose_env}" up -d --build
    else
      docker compose -f "${SCRIPT_DIR}/docker-compose.yml" up -d --build
    fi
  elif command -v docker-compose >/dev/null 2>&1; then
    if [ -n "$compose_env" ]; then
      docker-compose -f "${SCRIPT_DIR}/docker-compose.yml" --env-file "${compose_env}" up -d --build
    else
      docker-compose -f "${SCRIPT_DIR}/docker-compose.yml" up -d --build
    fi
  else
    err "未检测到 docker compose 或 docker-compose 命令"
    exit 1
  fi
}

main() {
  parse_args "$@"

  # 加载环境配置（仅加载显式 --env-file 或默认 .env，绝不静默回退 .env.example）
  if [ -n "$ENV_FILE" ]; then
    load_env_file "$ENV_FILE"
  elif [ -f "${PWD}/.env" ]; then
    load_env_file "${PWD}/.env"
  elif [ -f "${SCRIPT_DIR}/.env" ]; then
    load_env_file "${SCRIPT_DIR}/.env"
  fi

  # 预检阶段一：必需环境变量完整校验
  validate_required_env

  # 预检阶段二：数据挂载目录可写性校验（无论是否启用 --dry-run 均强制拦截不可写目录）
  if ! check_dir_writable "$DATA_DIR" "数据挂载目录 (--data-dir)"; then
    exit 1
  fi

  # 模拟运行前若涉及 install 且未跳过 venv，尝试预先探测 Python 路径（非强制失败，便于在无 Python 3.12 环境下仍能预览计划）
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ "$SUBCOMMAND" = "install" ] && [ "$SKIP_VENV" -eq 0 ] && [ -n "$PYTHON_BIN" ]; then
      resolve_python_bin
    elif [ "$SUBCOMMAND" = "install" ] && [ "$SKIP_VENV" -eq 0 ]; then
      resolve_python_bin || true
    fi
    print_execution_plan
    exit 0
  fi

  # 仅预检模式
  if [ "$SUBCOMMAND" = "check" ] || [ "$SUBCOMMAND" = "preflight" ]; then
    info "预检通过：全部必需环境变量已配置且数据挂载目录可写 (${DATA_DIR})。"
    exit 0
  fi

  # 容器编排模式
  if [ "$SUBCOMMAND" = "docker-up" ]; then
    execute_docker_up
    exit 0
  fi

  # 写入型子命令前置权限门控（必须在创建任何目录或文件前完成，保证零半成品残留）
  preflight_write_permissions "$SUBCOMMAND"
  execute_install
}

main "$@"
