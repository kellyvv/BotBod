#!/usr/bin/env bash
# Copyright (c) BotBod Contributors
# BotBod 立创·黄山派（SF32LB52-ULP / sf32lb52-lchspi-ulp）一键编译与安全烧录脚本
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${PROJ_ROOT}/../.." && pwd)"
SDK_DIR="${SIFLI_SDK_DIR:-$HOME/OpenSiFli/SiFli-SDK}"
BOARD="sf32lb52-lchspi-ulp"
MEDIA_ADDR="0x12400000"

DO_BUILD=1
DO_FLASH=0
DO_CLEAN=0
USE_COMPAT=0
PORT=""
MEDIA_BIN=""
BAUD="1000000"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --flash) DO_FLASH=1; shift ;;
        --flash-only) DO_BUILD=0; DO_FLASH=1; shift ;;
        --clean) DO_CLEAN=1; shift ;;
        --compat) USE_COMPAT=1; shift ;;
        --port) PORT="$2"; shift 2 ;;
        --baud) BAUD="$2"; shift 2 ;;
        --media) MEDIA_BIN="$2"; shift 2 ;;
        -h|--help)
            echo "用法: $0 [--flash|--flash-only] [--clean] [--compat] [--port /dev/cu.usbserial-xxx] [--baud 1000000] [--media path/to/avatar_388.bbdv]"
            exit 0
            ;;
        *)
            echo "未知参数: $1" >&2
            exit 1
            ;;
    esac
done

if [[ ! -f "${SDK_DIR}/export.sh" ]]; then
    echo "错误: 未找到 SiFli-SDK (${SDK_DIR}/export.sh)，请设置 SIFLI_SDK_DIR。" >&2
    exit 1
fi

# 加载 SiFli-SDK 工具链环境
pushd "${SDK_DIR}" >/dev/null
# shellcheck source=/dev/null
source ./export.sh >/dev/null
popd >/dev/null

BUILD_DIR="${PROJ_ROOT}/project/build_${BOARD}_hcpu"

if [[ ${DO_CLEAN} -eq 1 && -d "${BUILD_DIR}" ]]; then
    echo "=== 清理旧构建目录: ${BUILD_DIR} ==="
    rm -rf "${BUILD_DIR}"
fi

if [[ ${DO_BUILD} -eq 1 ]]; then
    echo "=== 开始编译 BotBod SF32LB52-ULP (${BOARD}) ==="
    pushd "${PROJ_ROOT}/project" >/dev/null
    scons --board="${BOARD}" -j8
    popd >/dev/null
    echo "=== 编译产物概览 ==="
    ls -lh "${BUILD_DIR}/main.bin" "${BUILD_DIR}/ftab/ftab.bin" "${BUILD_DIR}/bootloader/bootloader.bin" 2>/dev/null || \
        find "${BUILD_DIR}" -maxdepth 2 -name "*.bin" -exec ls -lh {} \;
fi

if [[ ${DO_FLASH} -eq 1 ]]; then
    if [[ -z "${PORT}" ]]; then
        PORT="$(ls /dev/cu.usbserial-* 2>/dev/null | head -n 1 || true)"
    fi
    if [[ -z "${PORT}" ]]; then
        echo "错误: 未检测到 /dev/cu.usbserial-* 串口设备，请检查 USB 连接或通过 --port 指定。" >&2
        exit 1
    fi

    SFTOOL_BIN="${HOME}/.local/bin/sftool"
    if [[ ! -x "${SFTOOL_BIN}" ]]; then
        SFTOOL_BIN="$(command -v sftool)"
    fi

    echo "=== 使用 ${SFTOOL_BIN} 烧录至 ${PORT} (baud=${BAUD}) ==="
    PARAM_JSON="${BUILD_DIR}/sftool_param.json"
    if [[ ! -f "${PARAM_JSON}" ]]; then
        echo "错误: 未找到 ${PARAM_JSON}，请先编译固件。" >&2
        exit 1
    fi

    SFTOOL_EXTRA=()
    if [[ ${USE_COMPAT} -eq 1 ]]; then
        SFTOOL_EXTRA+=(--compat true)
    fi

    # 烧录 ftab + bootloader + main（读取构建生成的精确地址表）
    pushd "${BUILD_DIR}" >/dev/null
    "${SFTOOL_BIN}" -c SF32LB52 -p "${PORT}" -b "${BAUD}" ${SFTOOL_EXTRA[@]+"${SFTOOL_EXTRA[@]}"} config "${PARAM_JSON}"
    popd >/dev/null

    if [[ -n "${MEDIA_BIN}" ]]; then
        if [[ ! -f "${MEDIA_BIN}" ]]; then
            echo "错误: 找不到媒体流文件 ${MEDIA_BIN}" >&2
            exit 1
        fi
        echo "=== 烧录 60 FPS BBDV01 角色媒体流至 ${MEDIA_ADDR} (${MEDIA_BIN}) ==="
        "${SFTOOL_BIN}" -c SF32LB52 -p "${PORT}" -b "${BAUD}" ${SFTOOL_EXTRA[@]+"${SFTOOL_EXTRA[@]}"} write_flash "${MEDIA_BIN}@${MEDIA_ADDR}"
    fi
    echo "=== 烧录完成 ==="
fi
