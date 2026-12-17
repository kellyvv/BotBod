#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 BotBod Contributors
#
# BotBod Skydive 原生常驻 Swift 桥接核构建脚本。
# 仅依赖 macOS 系统框架与 swiftc，零第三方依赖。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_DIR="${SCRIPT_DIR}/build"
OUTPUT_BIN="${BUILD_DIR}/botbod-skydive-host"

BUILD_MODE="release"
DO_CLEAN=0
BUILD_REQUESTED=0

for arg in "$@"; do
  case "${arg}" in
    --debug)
      BUILD_MODE="debug"
      BUILD_REQUESTED=1
      ;;
    --clean)
      DO_CLEAN=1
      ;;
    -h|--help)
      echo "用法: $0 [--debug] [--clean]"
      echo "  --debug  以调试模式编译（关闭优化并保留调试符号）"
      echo "  --clean  清理 build/ 目录（未指定 --debug 时清理后直接退出）"
      exit 0
      ;;
    *)
      echo "错误: 未知参数 '${arg}'" >&2
      exit 2
      ;;
  esac
done

if [[ "${DO_CLEAN}" -eq 1 ]]; then
  rm -rf "${BUILD_DIR}"
  echo "已清理构建目录: ${BUILD_DIR}"
  if [[ "${BUILD_REQUESTED}" -eq 0 ]]; then
    exit 0
  fi
fi

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "错误: botbod-skydive-host 仅支持在 macOS (Darwin) 上编译。" >&2
  exit 1
fi

if ! command -v swiftc >/dev/null 2>&1; then
  echo "错误: 未找到 swiftc，请先安装 Xcode 或 Command Line Tools。" >&2
  exit 1
fi

SOURCES=(
  "${SCRIPT_DIR}/Protocol.swift"
  "${SCRIPT_DIR}/HostGuard.swift"
  "${SCRIPT_DIR}/DesktopSession.swift"
  "${SCRIPT_DIR}/ReplyChannel.swift"
  "${SCRIPT_DIR}/main.swift"
)

for src in "${SOURCES[@]}"; do
  if [[ ! -f "${src}" ]]; then
    echo "错误: 缺少源文件 ${src}" >&2
    exit 1
  fi
done

OPT_FLAGS=(-O)
if [[ "${BUILD_MODE}" == "debug" ]]; then
  OPT_FLAGS=(-Onone -g)
fi

mkdir -p "${BUILD_DIR}"

echo "正在编译 botbod-skydive-host (${BUILD_MODE})..."
TMP_BIN="${OUTPUT_BIN}.tmp.$$"
trap 'rm -f "${TMP_BIN}"' EXIT
swiftc \
  -swift-version 5 \
  "${OPT_FLAGS[@]}" \
  -module-name BotBodSkydiveHost \
  -o "${TMP_BIN}" \
  "${SOURCES[@]}" \
  -framework Foundation \
  -framework AppKit \
  -framework ApplicationServices \
  -framework Security \
  -framework Carbon

chmod +x "${TMP_BIN}"
# 使用原子重命名替换目标文件，避免覆盖正在运行的 Mach-O 镜像导致 SIGKILL
mv -f "${TMP_BIN}" "${OUTPUT_BIN}"
SHA256="$(shasum -a 256 "${OUTPUT_BIN}" | awk '{print $1}')"

echo "编译完成:"
echo "  路径: ${OUTPUT_BIN}"
echo "  模式: ${BUILD_MODE}"
echo "  SHA-256: ${SHA256}"
