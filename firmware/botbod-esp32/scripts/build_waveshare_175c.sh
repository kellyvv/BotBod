#!/usr/bin/env bash
# BotBod 纯自主 ESP32-S3 原生固件一键交叉编译与网页刷机包导出脚本
# 标杆硬件：微雪 Waveshare ESP32-S3-Touch-AMOLED-1.75C（botbod-waveshare-s3-175c）
# 零外部私有子模块，自动复用本机 ESP-IDF >= 6.0.3 或官方 Docker 镜像

set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)"
REPO_ROOT="$(cd -P "${PROJECT_DIR}/../.." && pwd -P)"

BOARD="botbod-waveshare-s3-175c"
BUILD_DIR="${PROJECT_DIR}/build/waveshare-s3-175c"
PACK_WEB=0
CLEAN_BUILD=0
MEDIA_BIN=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --board)
            BOARD="$2"
            shift 2
            ;;
        --build-dir)
            BUILD_DIR="$2"
            shift 2
            ;;
        --pack-web)
            PACK_WEB=1
            shift
            ;;
        --media-bin)
            MEDIA_BIN="$2"
            shift 2
            ;;
        --clean)
            CLEAN_BUILD=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
用法：
  build_waveshare_175c.sh [--board botbod-waveshare-s3-175c] [--build-dir DIR] [--pack-web] [--media-bin FILE] [--clean]
EOF
            exit 0
            ;;
        *)
            echo "[错误] 未知参数: $1" >&2
            exit 1
            ;;
    esac
done

if [[ "${CLEAN_BUILD}" -eq 1 && -d "${BUILD_DIR}" ]]; then
    rm -rf "${BUILD_DIR}"
fi

# 探测本机 ESP-IDF >= 6.0.3
RESOLVED_IDF=""
for cand in "${IDF_PATH:-}" "$HOME/esp/esp-idf-v6.0.3" "$HOME/esp/esp-idf" "/opt/esp-idf"; do
    if [[ -n "$cand" && -f "$cand/export.sh" ]]; then
        RESOLVED_IDF="$cand"
        break
    fi
done

if [[ -z "${RESOLVED_IDF}" ]]; then
    echo "[错误] 未找到本地 ESP-IDF 工具链，请设置 IDF_PATH 指向 ESP-IDF >= 6.0.3" >&2
    exit 2
fi

echo "[信息] 使用原生 ESP-IDF: ${RESOLVED_IDF}"
echo "[信息] 工程目录: ${PROJECT_DIR}"
echo "[信息] 构建输出: ${BUILD_DIR}"

# 关闭非必要联网更新组件，优先使用本地 managed_components
export IDF_COMPONENT_MANAGER=1
export IDF_COMPONENT_LOCAL_STORAGE_URL="${IDF_COMPONENT_LOCAL_STORAGE_URL:-}"

# shellcheck disable=SC1090
source "${RESOLVED_IDF}/export.sh" >/dev/null

mkdir -p "${BUILD_DIR}"
idf.py -C "${PROJECT_DIR}" -B "${BUILD_DIR}" -DIDF_TARGET=esp32s3 build

if [[ "${PACK_WEB}" -eq 1 ]]; then
    PY_BIN="${REPO_ROOT}/.venv/bin/python"
    if [[ ! -x "${PY_BIN}" ]]; then
        PY_BIN="python3"
    fi
    OUT_DIR="${REPO_ROOT}/web/firmware/${BOARD}"
    mkdir -p "${OUT_DIR}"
    echo "[信息] 正在导出并校验网页一键刷机包至: ${OUT_DIR}"
    if [[ -n "${MEDIA_BIN}" ]]; then
        "${PY_BIN}" "${REPO_ROOT}/web/make_manifest.py" \
            "${BUILD_DIR}" \
            "${OUT_DIR}" \
            "BotBod Waveshare ESP32-S3-Touch-AMOLED-1.75C" \
            --extra-part "0xC20000:${MEDIA_BIN}"
    else
        "${PY_BIN}" "${REPO_ROOT}/web/make_manifest.py" \
            "${BUILD_DIR}" \
            "${OUT_DIR}" \
            "BotBod Waveshare ESP32-S3-Touch-AMOLED-1.75C"
    fi
fi

echo "[完成] BotBod 纯自主 ESP32-S3 固件构建成功！"
