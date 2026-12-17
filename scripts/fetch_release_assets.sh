#!/usr/bin/env bash
# 从 GitHub Releases 一键拉取 BotBod 预编译固件与 10 套 60 FPS 角色媒体流并做 SHA-256 校验
set -euo pipefail

REPO="${BOTBOD_REPO:-kellyvv/BotBod}"
TAG="${BOTBOD_RELEASE_TAG:-v0.4.3}"
WITH_SF32=0
WITH_SOURCES=0
WITH_WARDROBE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)
      REPO="$2"
      shift 2
      ;;
    --tag)
      TAG="$2"
      shift 2
      ;;
    --with-sf32)
      WITH_SF32=1
      shift
      ;;
    --with-sources)
      WITH_SOURCES=1
      shift
      ;;
    --with-wardrobe)
      WITH_WARDROBE=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
用法：bash scripts/fetch_release_assets.sh [选项]

选项：
  --repo <owner/name>   指定 GitHub 仓库（默认：kellyvv/BotBod）
  --tag <release-tag>   指定 Release 标签（默认：v0.4.3）
  --with-wardrobe       同时拉取 3 套 60 FPS 全身穿搭流（法式默剧装、亮黄小雨衣、雾蓝星空睡衣）至 var/wardrobe_outfits/
  --with-sf32           同时拉取立创·黄山派 SF32 388P 60 FPS 媒体流至 var/sf32/
  --with-sources        同时拉取 10 套原创角色底图压缩包并解压至 firmware/assets/src/
EOF
      exit 0
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BOARD_DIR="$ROOT_DIR/web/firmware/botbod-waveshare-s3-175c"
BASE_URL="https://github.com/${REPO}/releases/download/${TAG}"

mkdir -p "$BOARD_DIR"

ASSETS=(
  "bootloader.bin"
  "partition-table.bin"
  "ota_data_initial.bin"
  "botbod-esp32.bin"
  "astro_buddy_466.bbdv"
  "blackcat_vinyl_466.bbdv"
  "crystal_prism_466.bbdv"
  "fox_plush_466.bbdv"
  "jelly_blob_466.bbdv"
  "lumi_axolotl_466.bbdv"
  "mech_robot_466.bbdv"
  "mochi_plush_466.bbdv"
  "sage_philosopher_466.bbdv"
  "starling_fluff_466.bbdv"
)

download_file() {
  local name="$1"
  local dest="$2"
  echo "下载 ${name} ..."
  curl -fL --retry 3 --retry-delay 2 "${BASE_URL}/${name}" -o "${dest}.part"
  mv "${dest}.part" "${dest}"
}

TMP_SUMS="$(mktemp)"
TMP_TAR=""
trap 'rm -f "$TMP_SUMS" ${TMP_TAR:+"$TMP_TAR"}' EXIT
download_file "SHA256SUMS.txt" "$TMP_SUMS"

for item in "${ASSETS[@]}"; do
  download_file "$item" "$BOARD_DIR/$item"
done

verify_file() {
  local name="$1"
  local filepath="$2"
  local expected
  expected="$(awk -v target="$name" '$2 == target {print $1}' "$TMP_SUMS" | head -n 1)"
  if [ -z "$expected" ]; then
    echo "错误：SHA256SUMS.txt 中缺少 ${name} 校验条目，拒绝放行" >&2
    exit 1
  fi
  local actual
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$filepath" | awk '{print $1}')"
  else
    actual="$(shasum -a 256 "$filepath" | awk '{print $1}')"
  fi
  if [ "$actual" != "$expected" ]; then
    echo "校验失败：${name} 期望 ${expected}，实际 ${actual}" >&2
    exit 1
  fi
}

echo "正在执行 SHA-256 完整性校验..."
for item in "${ASSETS[@]}"; do
  verify_file "$item" "$BOARD_DIR/$item"
done

if [ "$WITH_WARDROBE" -eq 1 ]; then
  for outfit in french_mime raincoat pajamas; do
    mkdir -p "$ROOT_DIR/var/wardrobe_outfits/${outfit}"
    download_file "${outfit}_466.bbdv" "$ROOT_DIR/var/wardrobe_outfits/${outfit}/${outfit}_466.bbdv"
    verify_file "${outfit}_466.bbdv" "$ROOT_DIR/var/wardrobe_outfits/${outfit}/${outfit}_466.bbdv"
  done
fi

if [ "$WITH_SF32" -eq 1 ]; then
  mkdir -p "$ROOT_DIR/var/sf32"
  download_file "starling_fluff_388.bbdv" "$ROOT_DIR/var/sf32/starling_fluff_388.bbdv"
  download_file "starling_fluff_388_manifest.json" "$ROOT_DIR/var/sf32/starling_fluff_388_manifest.json"
  verify_file "starling_fluff_388.bbdv" "$ROOT_DIR/var/sf32/starling_fluff_388.bbdv"
  verify_file "starling_fluff_388_manifest.json" "$ROOT_DIR/var/sf32/starling_fluff_388_manifest.json"
fi

if [ "$WITH_SOURCES" -eq 1 ]; then
  SOURCES_NAME="botbod-avatar-sources-${TAG}.tar.gz"
  if ! awk -v target="$SOURCES_NAME" '$2 == target {found=1} END {exit !found}' "$TMP_SUMS"; then
    echo "错误：Release ${TAG} 的 SHA256SUMS.txt 未包含 ${SOURCES_NAME}，当前版本未附带底图源码压缩包" >&2
    exit 1
  fi
  TMP_TAR="$(mktemp)"
  download_file "$SOURCES_NAME" "$TMP_TAR"
  verify_file "$SOURCES_NAME" "$TMP_TAR"
  mkdir -p "$ROOT_DIR/firmware/assets/src"
  tar -xzf "$TMP_TAR" -C "$ROOT_DIR/firmware/assets/src"
  rm -f "$TMP_TAR"
fi

echo "全部 Release 资产拉取与 SHA-256 校验完成！运行以下命令即可本地打开网页刷机台："
echo "  python3 -m http.server 8000 --bind 127.0.0.1 --directory web"
