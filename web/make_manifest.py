#!/usr/bin/env python3
"""从 ESP-IDF 构建目录提取逐分区固件并生成受 NVS 保护的 ESP Web Tools 清单。

用法: make_manifest.py BUILD_DIR OUT_DIR NAME [--extra-part OFFSET:FILE ...]

所有分区镜像均按各自真实偏移逐片烧录（类比 idf.py flash），
严禁合并为单镜像，以免用 0xFF 填充 NVS 间隙并抹除设备配对与无线配置。
可选通过 --extra-part 追加只读高地址媒体分区（如 0xC20000 处的 466P 3D 动画流）。
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import sys
from pathlib import Path

# ESP-IDF 目标芯片 -> ESP Web Tools chipFamily 映射表
CHIP_FAMILIES = {
    "esp32": "ESP32",
    "esp32s2": "ESP32-S2",
    "esp32s3": "ESP32-S3",
    "esp32c2": "ESP32-C2",
    "esp32c3": "ESP32-C3",
    "esp32c5": "ESP32-C5",
    "esp32c6": "ESP32-C6",
    "esp32h2": "ESP32-H2",
    "esp32p4": "ESP32-P4",
}

DEFAULT_NVS_START = 0x9000
DEFAULT_NVS_END = 0xF000
PARTITION_TABLE_OFFSET = 0x8000
SUPPORTED_PARTITION_TABLE_OFFSETS = (0x8000, 0x10000)
MAX_BOOTLOADER_OFFSET = 0x1000

APP_DESC_OFFSET = 24 + 8
APP_DESC_MAGIC = 0xABCD5432


def _parse_int_offset(raw: object) -> int | None:
    """将整型或十六进制/十进制字符串偏移解析为非负整数。"""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text, 0)
        except ValueError:
            return None
        return val if val >= 0 else None
    return None


def _resolve_partition_table_offset(args: dict[str, object]) -> int:
    """从 flasher_args.json 解析分区表真实烧录偏移，默认回退 0x8000。"""
    pt_info = args.get("partition-table")
    if isinstance(pt_info, dict):
        parsed = _parse_int_offset(pt_info.get("offset"))
        if parsed is not None:
            return parsed
        pt_file = pt_info.get("file")
        flash_files = args.get("flash_files")
        if isinstance(pt_file, str) and isinstance(flash_files, dict):
            for off_raw, file_path in flash_files.items():
                if file_path == pt_file:
                    matched = _parse_int_offset(off_raw)
                    if matched is not None:
                        return matched
    return PARTITION_TABLE_OFFSET


def _resolve_pt_marker(
    parts: list[object],
    partition_table_offset: int | None = None,
) -> tuple[int | None, bool]:
    """解析并确认当前分片列表中的有效分区表偏移界标。"""
    offsets = [
        p.get("offset")
        for p in parts
        if isinstance(p, dict)
        and isinstance(p.get("offset"), int)
        and not isinstance(p.get("offset"), bool)
    ]
    if partition_table_offset is not None:
        return partition_table_offset, partition_table_offset in offsets

    if PARTITION_TABLE_OFFSET in offsets:
        return PARTITION_TABLE_OFFSET, True

    # 兼容 0x10000 分区表布局：存在 0x10000 分片且后面还有至少一个应用/数据分片
    if 0x10000 in offsets and any(off > 0x10000 for off in offsets):
        return 0x10000, True

    return None, False


def parse_partitions(table: bytes) -> list[dict[str, object]]:
    """解析 ESP-IDF 二进制分区表中全部有效分区条目。"""
    entries: list[dict[str, object]] = []
    for i in range(0, len(table) - 31, 32):
        magic, part_type, subtype, offset, size, raw_name, flags = struct.unpack_from(
            "<HBBII16sI", table, i
        )
        if magic != 0x50AA:
            break
        name = raw_name.split(b"\x00", 1)[0].decode("ascii", errors="replace")
        entries.append(
            {
                "name": name,
                "type": part_type,
                "subtype": subtype,
                "offset": offset,
                "size": size,
                "flags": flags,
            }
        )
    return entries


def partitions_end(table: bytes) -> int:
    """计算二进制分区表所有分区的最大末尾偏移，作为 min_flash_bytes 门槛。"""
    end = 0
    for entry in parse_partitions(table):
        end = max(end, int(entry["offset"]) + int(entry["size"]))
    return end


def parse_nvs_ranges(table: bytes) -> list[tuple[int, int]]:
    """从 ESP-IDF 二进制分区表中解析全部 NVS 数据分区区间 (start, end)。"""
    ranges: list[tuple[int, int]] = []
    for entry in parse_partitions(table):
        # 0x01 为数据分区类型，0x02 为 NVS 子类型
        if entry["type"] == 0x01 and entry["subtype"] == 0x02 and int(entry["size"]) > 0:
            off = int(entry["offset"])
            ranges.append((off, off + int(entry["size"])))
    return ranges


def app_version(image: bytes) -> str:
    """从 ESP-IDF 应用镜像头部 esp_app_desc_t 读取 ASCII 版本号。"""
    if len(image) < APP_DESC_OFFSET + 48 or image[0] != 0xE9:
        raise ValueError("不是有效的 ESP-IDF 应用镜像")
    (magic,) = struct.unpack_from("<I", image, APP_DESC_OFFSET)
    if magic != APP_DESC_MAGIC:
        raise ValueError("应用镜像缺少 esp_app_desc_t 描述段")
    raw = image[APP_DESC_OFFSET + 16 : APP_DESC_OFFSET + 48]
    version = raw.split(b"\0", 1)[0].decode("ascii")
    if not version:
        raise ValueError("应用镜像版本号为空")
    return version


def validate_manifest_dict(
    manifest: object,
    nvs_ranges: list[tuple[int, int]] | None = None,
    part_sizes: dict[str, int] | None = None,
    partition_table_offset: int | None = None,
) -> bool:
    """校验烧录清单字典：禁止单 0x0 合并镜像及与 NVS 分区重叠的写入。"""
    if not isinstance(manifest, dict):
        raise ValueError("清单根节点必须是字典对象")
    if manifest.get("new_install_improv_wait_time") != 0:
        raise ValueError("new_install_improv_wait_time 必须为 0")
    min_flash = manifest.get("min_flash_bytes")
    if not isinstance(min_flash, int) or isinstance(min_flash, bool) or min_flash <= 0:
        raise ValueError("min_flash_bytes 必须是正整数")
    builds = manifest.get("builds")
    if not isinstance(builds, list) or not builds:
        raise ValueError("builds 必须是非空列表")
    if partition_table_offset is not None:
        if (
            not isinstance(partition_table_offset, int)
            or isinstance(partition_table_offset, bool)
            or partition_table_offset < 0
        ):
            raise ValueError("partition_table_offset 必须是非负整数")

    # 始终保护默认 NVS 区间 [0x9000, 0xf000)，并合并合法自定义区间（与 JS 校验器完全对齐）
    protected: list[tuple[int, int]] = [(DEFAULT_NVS_START, DEFAULT_NVS_END)]
    if nvs_ranges:
        for start, end in nvs_ranges:
            if (
                isinstance(start, int)
                and not isinstance(start, bool)
                and isinstance(end, int)
                and not isinstance(end, bool)
                and start < end
            ):
                if (start, end) not in protected:
                    protected.append((start, end))

    for build in builds:
        if not isinstance(build, dict):
            raise ValueError("build 条目必须是字典")
        parts = build.get("parts")
        if not isinstance(parts, list) or not parts:
            raise ValueError("build.parts 必须是非空列表")

        seen_offsets: set[int] = set()
        for part in parts:
            if not isinstance(part, dict):
                raise ValueError("part 条目必须是字典")
            path = part.get("path")
            offset = part.get("offset")
            if not isinstance(path, str) or not path.strip():
                raise ValueError("part.path 必须是非空字符串")
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ValueError("part.offset 必须是非负整数")
            if offset >= min_flash:
                raise ValueError(
                    f"分片越界拦截：{path} 偏移 0x{offset:x} 超出 min_flash_bytes 0x{min_flash:x}"
                )
            if offset in seen_offsets:
                raise ValueError(f"分片区间重叠拦截：存在重复起始偏移 0x{offset:x}")
            seen_offsets.add(offset)

            size = part.get("size")
            if size is None and part_sizes and path in part_sizes:
                size = part_sizes[path]
            if size is not None:
                if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                    raise ValueError("part.size 必须是正整数")
                if offset + size > min_flash:
                    raise ValueError(
                        f"分片越界拦截：{path} [0x{offset:x}, 0x{offset + size:x}) "
                        f"超出 min_flash_bytes 0x{min_flash:x}"
                    )

        if len(parts) == 1 and parts[0].get("offset") == 0:
            raise ValueError("NVS 保护拦截：禁止使用单个 0x0 合并全片镜像")

        pt_offset, has_pt_marker = _resolve_pt_marker(parts, partition_table_offset)
        part_offsets = [p["offset"] for p in parts]
        all_parts: list[tuple[int, int | None, str]] = []

        for part in parts:
            path = part["path"]
            offset = part["offset"]
            size = part.get("size")
            if size is None and part_sizes and path in part_sizes:
                size = part_sizes[path]
            all_parts.append((offset, (offset + size) if size is not None else None, path))

            for nvs_start, nvs_end in protected:
                if nvs_start <= offset < nvs_end:
                    raise ValueError(
                        f"NVS 保护拦截：分片 {path} 偏移 0x{offset:x} "
                        f"落入受保护 NVS 区间 [0x{nvs_start:x}, 0x{nvs_end:x})"
                    )
                if size is not None:
                    if offset < nvs_end and (offset + size) > nvs_start:
                        raise ValueError(
                            f"NVS 保护拦截：分片 {path} [0x{offset:x}, 0x{offset + size:x}) "
                            f"与受保护 NVS 区间 [0x{nvs_start:x}, 0x{nvs_end:x}) 重叠"
                        )
                    continue

                if offset < nvs_start:
                    has_post_nvs = any(off >= nvs_end for off in part_offsets)
                    if not has_post_nvs:
                        raise ValueError(f"NVS 保护拦截：前导分片 {path} 缺少后续应用分区")
                    if not has_pt_marker or pt_offset is None:
                        raise ValueError(f"NVS 保护拦截：前导分片 {path} 缺少有效分区表界标")
                    if offset > pt_offset:
                        raise ValueError(
                            f"NVS 保护拦截：前导分片 {path} 偏移 0x{offset:x} 未限定安全尺寸"
                        )
                    if offset < pt_offset and nvs_start < pt_offset:
                        # 仅当 0x10000 分区表布局护航默认区间时放行标准引导区（<= 0x1000）
                        if not (
                            pt_offset == 0x10000
                            and nvs_start >= DEFAULT_NVS_START
                            and offset <= MAX_BOOTLOADER_OFFSET
                        ):
                            raise ValueError(
                                f"NVS 保护拦截：前导分片 {path} 缺少有效分区表界标"
                            )

        # 检查全部分片之间是否存在区间自重叠（含带尺寸分片覆盖后续无尺寸分片）
        all_parts.sort(
            key=lambda item: (item[0], item[1] if item[1] is not None else item[0], item[2])
        )
        for idx in range(1, len(all_parts)):
            prev_start, prev_end, prev_path = all_parts[idx - 1]
            curr_start, curr_end, curr_path = all_parts[idx]
            if prev_end is not None and prev_end > curr_start:
                curr_end_desc = f"0x{curr_end:x}" if curr_end is not None else "unknown"
                raise ValueError(
                    f"分片区间重叠拦截：{prev_path} [0x{prev_start:x}, 0x{prev_end:x}) "
                    f"与 {curr_path} [0x{curr_start:x}, {curr_end_desc}) 重叠"
                )

    return True


def _parse_extra_part_spec(spec: str) -> tuple[int, Path]:
    """解析 --extra-part OFFSET:FILE 参数并校验偏移与源文件存在性。"""
    if ":" not in spec:
        raise ValueError(f"--extra-part 参数格式必须为 OFFSET:FILE，收到: {spec}")
    off_str, path_str = spec.split(":", 1)
    offset = _parse_int_offset(off_str)
    if offset is None:
        raise ValueError(f"--extra-part 偏移无效: {off_str}")
    src_path = Path(path_str.strip())
    if not src_path.is_file():
        raise ValueError(f"--extra-part 源文件不存在: {src_path}")
    return offset, src_path


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="make_manifest.py",
        description="从 ESP-IDF 构建目录提取逐分区固件并生成受 NVS 保护的刷机清单。",
    )
    parser.add_argument("build_dir", type=Path, help="ESP-IDF 构建输出目录")
    parser.add_argument("out_dir", type=Path, help="刷机清单与镜像导出目录")
    parser.add_argument("name", type=str, help="设备固件显示名称")
    parser.add_argument(
        "--extra-part",
        action="append",
        default=[],
        metavar="OFFSET:FILE",
        help=(
            "可选追加只读分片（如 0xC20000:var/bod_capsule_466.bbdv），"
            "仍严格受 NVS 与重叠校验保护"
        ),
    )
    ns = parser.parse_args(sys.argv[1:])
    build, out, name = ns.build_dir, ns.out_dir, ns.name

    args = json.loads((build / "flasher_args.json").read_text(encoding="utf-8"))
    version = app_version((build / args["app"]["file"]).read_bytes())
    chip = args["extra_esptool_args"]["chip"]
    pt_offset = _resolve_partition_table_offset(args)

    table = (build / args["partition-table"]["file"]).read_bytes()
    partitions = parse_partitions(table)
    nvs_ranges = parse_nvs_ranges(table)
    flash_end = partitions_end(table)

    out.mkdir(parents=True, exist_ok=True)
    raw_items: list[tuple[int, str, Path, int]] = []
    seen_names: set[str] = set()
    for offset_str, file in args["flash_files"].items():
        off_int = _parse_int_offset(offset_str)
        if off_int is None:
            raise ValueError(f"flash_files 偏移无效: {offset_str}")
        dest = Path(file).name
        if dest in seen_names:
            raise ValueError(f"分片重名覆盖拦截：重复的导出文件名 {dest}")
        seen_names.add(dest)
        src_file = build / file
        file_size = src_file.stat().st_size
        if file_size <= 0:
            raise ValueError(f"固件分片 {dest} 字节大小必须为正整数")
        raw_items.append((off_int, dest, src_file, file_size))

    for spec in ns.extra_part:
        off_int, src_file = _parse_extra_part_spec(spec)
        dest = src_file.name
        if dest in seen_names:
            raise ValueError(f"附加分片重名覆盖拦截：{dest} 与已有分片重名")
        file_size = src_file.stat().st_size
        if file_size <= 0:
            raise ValueError(f"附加分片 {dest} 字节大小必须为正整数")
        end_int = off_int + file_size
        if end_int > flash_end:
            raise ValueError(
                f"附加分片越界拦截：{dest} [0x{off_int:x}, 0x{end_int:x}) "
                f"超出分区表上限 0x{flash_end:x}"
            )
        # 检查是否命中受保护 NVS 分区或跨出单一真实非 NVS 分区边界
        for nvs_start, nvs_end in [(DEFAULT_NVS_START, DEFAULT_NVS_END), *nvs_ranges]:
            if off_int < nvs_end and end_int > nvs_start:
                raise ValueError(
                    f"NVS 保护拦截：附加分片 {dest} [0x{off_int:x}, 0x{end_int:x}) "
                    f"与受保护 NVS 区间 [0x{nvs_start:x}, 0x{nvs_end:x}) 重叠"
                )
        matched_part = None
        for part in partitions:
            p_off = int(part["offset"])
            p_end = p_off + int(part["size"])
            if off_int >= p_off and end_int <= p_end:
                matched_part = part
                break
        if matched_part is None:
            raise ValueError(
                f"附加分片分区边界拦截：{dest} [0x{off_int:x}, 0x{end_int:x}) "
                "未完整落在分区表任一合法分区边界内"
            )
        if matched_part["type"] == 0x01 and matched_part["subtype"] == 0x02:
            raise ValueError(
                f"NVS 保护拦截：附加分片 {dest} 禁止写入 NVS 分区 {matched_part['name']}"
            )
        if matched_part["type"] == 0x00:
            raise ValueError(
                f"附加分片分区边界拦截：{dest} 禁止写入应用程序分区 {matched_part['name']}"
            )
        mp_off = int(matched_part["offset"])
        mp_end = mp_off + int(matched_part["size"])
        for base_off, base_dest, _base_src, base_sz in raw_items:
            if base_off < mp_end and (base_off + base_sz) > mp_off:
                raise ValueError(
                    f"附加分片分区冲突拦截：{dest} 与已有分片 {base_dest} 落入同一分区 "
                    f"{matched_part['name']} [0x{mp_off:x}, 0x{mp_end:x})"
                )
        seen_names.add(dest)
        raw_items.append((off_int, dest, src_file, file_size))

    raw_items.sort(key=lambda item: (item[0], item[1]))
    parts: list[dict[str, object]] = []
    part_sizes: dict[str, int] = {}
    max_part_end = 0
    for off_int, dest, _src_file, file_size in raw_items:
        part_sizes[dest] = file_size
        parts.append({"path": dest, "offset": off_int, "size": file_size})
        max_part_end = max(max_part_end, off_int + file_size)

    # min_flash_bytes 始终代表分区表与全部导出分片共同要求的最低物理闪存容量
    min_flash_bytes = max(flash_end, max_part_end)

    manifest = {
        "name": name,
        "version": version,
        "new_install_prompt_erase": True,
        "new_install_improv_wait_time": 0,
        "min_flash_bytes": min_flash_bytes,
        "builds": [{"chipFamily": CHIP_FAMILIES[chip], "parts": parts}],
    }
    validate_manifest_dict(
        manifest,
        nvs_ranges=nvs_ranges,
        part_sizes=part_sizes,
        partition_table_offset=pt_offset,
    )
    for _off_int, dest, src_file, _file_size in raw_items:
        shutil.copyfile(src_file, out / dest)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
