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

    # 若当前刷机包目录已包含角色画廊清单（avatars/catalog.json），自动同步全部 20 份角色清单的固件分片大小与版本号并过 NVS 保护校验
    if [[ -f "${OUT_DIR}/avatars/catalog.json" ]]; then
        echo "[信息] 正在同步角色画廊刷机清单与固件分片大小: ${OUT_DIR}/avatars"
        "${PY_BIN}" - "${REPO_ROOT}" "${OUT_DIR}" <<'PY'
import json
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
out_dir = Path(sys.argv[2])
sys.path.insert(0, str(repo_root / "web"))
from make_manifest import validate_manifest_dict  # noqa: E402

base_manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
fw_version = str(base_manifest["version"])
min_flash_bytes = int(base_manifest["min_flash_bytes"])
chip_family = str(base_manifest["builds"][0]["chipFamily"])
fw_parts = list(base_manifest["builds"][0]["parts"])
fw_size_bytes = sum(int(p["size"]) for p in fw_parts)
fw_size_mb = round(fw_size_bytes / (1024.0 * 1024.0), 2)

catalog_path = out_dir / "avatars" / "catalog.json"
catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
nvs_range = catalog.get("nvs_range") or [0x11000, 0x1D000]
nvs_ranges = [(int(nvs_range[0]), int(nvs_range[1]))]
pt_offset = int(catalog.get("partition_table_offset") or 0x10000)

catalog["firmware_version"] = fw_version
catalog["fw_size_bytes"] = fw_size_bytes
catalog["fw_size_mb"] = fw_size_mb
catalog["min_flash_bytes"] = min_flash_bytes

for role in catalog.get("avatars", []):
    bbdv_name = str(role["bbdv_file"])
    bbdv_size = (out_dir / bbdv_name).stat().st_size
    media_offset = int(role.get("media_offset") or 0xC20000)
    size_mb = round(bbdv_size / (1024.0 * 1024.0), 2)
    est_sec = int(role.get("est_flash_sec") or max(10, int(round(size_mb / 0.148))))
    role["est_full_flash_sec"] = max(est_sec + 5, int(round((size_mb + fw_size_mb) / 0.148)))

    media_path = out_dir / role["media_manifest"]
    if media_path.is_file():
        mm = json.loads(media_path.read_text(encoding="utf-8"))
        mm["version"] = fw_version
        mm["min_flash_bytes"] = min_flash_bytes
        validate_manifest_dict(
            mm,
            nvs_ranges=nvs_ranges,
            part_sizes={f"../{bbdv_name}": bbdv_size},
            partition_table_offset=pt_offset,
        )
        media_path.write_text(json.dumps(mm, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    full_path = out_dir / role["full_manifest"]
    if full_path.is_file():
        fm = json.loads(full_path.read_text(encoding="utf-8"))
        fm["version"] = fw_version
        fm["min_flash_bytes"] = min_flash_bytes
        full_parts = [
            {"path": f"../{p['path']}", "offset": int(p["offset"]), "size": int(p["size"])}
            for p in fw_parts
        ]
        full_parts.append({"path": f"../{bbdv_name}", "offset": media_offset, "size": bbdv_size})
        full_parts.sort(key=lambda item: int(item["offset"]))
        fm["builds"] = [{"chipFamily": chip_family, "parts": full_parts}]
        validate_manifest_dict(
            fm,
            nvs_ranges=nvs_ranges,
            part_sizes={str(p["path"]): int(p["size"]) for p in full_parts},
            partition_table_offset=pt_offset,
        )
        full_path.write_text(json.dumps(fm, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

catalog_path.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
    fi
fi

echo "[完成] BotBod 纯自主 ESP32-S3 固件构建成功！"
