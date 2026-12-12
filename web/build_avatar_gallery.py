#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 466x466 60 FPS 角色画廊与双模式受 NVS 保护刷机清单构建脚本。

功能：
  1. 汇聚全部已通过 C11 校验的 466P 60 FPS BBDV01 角色媒体包；
  2. 同步 .bbdv 至 web/firmware/<board>/，并导出圆屏封面图与 7 态连拍预览图；
  3. 为每套角色自动生成两份经过 validate_manifest_dict 严格 NVS 保护校验的刷机清单：
     - 极速热刷清单（*-media.manifest.json）：仅写 0xC20000 bb_media 分区，
       new_install_prompt_erase=false，免重编换装且绝不擦除固件、Wi-Fi 与配对 NVS；
     - 完整安装清单（*-full.manifest.json）：标准五分片跳过 NVS [0x11000, 0x1D000)，
       供新板首次直刷；
  4. 输出 avatars/catalog.json 驱动 web/avatars.html 网页卡片画廊。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from PIL import Image

WEB_DIR = Path(__file__).resolve().parent
if str(WEB_DIR) not in sys.path:
    sys.path.insert(0, str(WEB_DIR))

from make_manifest import validate_manifest_dict  # noqa: E402

BB_MEDIA_OFFSET = 0xC20000  # 12713984
BB_MEDIA_MAX_BYTES = 19 * 1024 * 1024  # 19 MiB 媒体分区硬上限
WAVESHARE_175C_PT_OFFSET = 0x10000
WAVESHARE_175C_NVS_RANGES = [(0x11000, 0x1D000)]
FLASH_THROUGHPUT_MIB_PER_SEC = 0.148  # 微雪 1.75C USB-Serial-JTAG 921600bps 实测有效写入速率

# 10 套 466x466 60 FPS 角色元数据（7 套经典灵动原型 + 3 套 BotBod 原创首发）
AVATAR_CATALOG_SPECS: tuple[dict[str, Any], ...] = (
    {
        "pack_id": "jelly-blob",
        "bbdv_name": "jelly_blob_466.bbdv",
        "manifest_name": "jelly_blob_466_manifest.json",
        "frames_dir": "jelly_60fps_frames",
        "preview_sheet": "jelly_60fps_seamless_preview.png",
        "name_zh": "果冻怪",
        "name_en": "Jelly",
        "series": "classic7",
        "tags_zh": ["晶透水感", "Q弹小手", "道具变装"],
        "tags_en": ["Translucent", "Bouncy Arms", "Dynamic Props"],
        "tagline_zh": "满载气泡的冰蓝透明果冻体，柔体小手轻摆与全套变装道具丝滑衔接。",
        "tagline_en": (
            "Sparkling icy-blue translucent jelly blob with bouncy side arms "
            "and 60 FPS dynamic props."
        ),
        "accent": "#68d8ff",
    },
    {
        "pack_id": "fox-plush",
        "bbdv_name": "fox_plush_466.bbdv",
        "manifest_name": "fox_plush_466_manifest.json",
        "frames_dir": "fox_60fps_frames",
        "preview_sheet": "fox_60fps_seamless_preview.png",
        "name_zh": "小狐狸",
        "name_en": "Fox",
        "series": "classic7",
        "tags_zh": ["暖橘毛绒", "柔体双耳", "道具变装"],
        "tags_en": ["Plush Fur", "Flex Ears", "Dynamic Props"],
        "tagline_zh": "暖橘白针织毛绒小狐狸，双尖耳独立柔体大甩摆，弯月笑眼治愈满满。",
        "tagline_en": (
            "Warm ginger plush fox with independent flexible ears, lively blink "
            "and party hat celebration."
        ),
        "accent": "#ff9e58",
    },
    {
        "pack_id": "blackcat-vinyl",
        "bbdv_name": "blackcat_vinyl_466.bbdv",
        "manifest_name": "blackcat_vinyl_466_manifest.json",
        "frames_dir": "blackcat_60fps_frames",
        "preview_sheet": "blackcat_60fps_seamless_preview.png",
        "name_zh": "小黑猫",
        "name_en": "Black Cat",
        "series": "classic7",
        "tags_zh": ["哑光潮玩", "柔体猫耳", "傲娇反差"],
        "tags_en": ["Matte Vinyl", "Flex Ears", "Stoic Cute"],
        "tagline_zh": "银紫轮廓光哑光黑猫手办，大黄眼斜睨敲电脑，欢呼时反差大笑。",
        "tagline_en": (
            "Matte-vinyl black cat with expressive yellow eyes, independent cat ears "
            "and stoic-to-joyful charm."
        ),
        "accent": "#c09cff",
    },
    {
        "pack_id": "mech-robot",
        "bbdv_name": "mech_robot_466.bbdv",
        "manifest_name": "mech_robot_466_manifest.json",
        "frames_dir": "robot_60fps_frames",
        "preview_sheet": "robot_60fps_seamless_preview.png",
        "name_zh": "小机器人",
        "name_en": "Robot",
        "series": "classic7",
        "tags_zh": ["复古机甲", "光学快门", "声波均衡"],
        "tags_en": ["Retro Mecha", "Optic Shutter", "Audio EQ"],
        "tagline_zh": "军绿战损重甲小机器人，独眼机械快门眨眼，说话时胸甲亮起青色声波均衡条。",
        "tagline_en": (
            "Weathered olive mecha with mechanical optic shutter blink and glowing "
            "chest audio equalizer."
        ),
        "accent": "#6ce5a8",
    },
    {
        "pack_id": "astro-buddy",
        "bbdv_name": "astro_buddy_466.bbdv",
        "manifest_name": "astro_buddy_466_manifest.json",
        "frames_dir": "astro_60fps_frames",
        "preview_sheet": "astro_60fps_seamless_preview.png",
        "name_zh": "宇航员",
        "name_en": "Astronaut",
        "series": "classic7",
        "tags_zh": ["星际科幻", "琥珀面罩", "道具变装"],
        "tags_en": ["Sci-Fi", "Amber Visor", "Dynamic Props"],
        "tagline_zh": "珠光白太空服配暖金透明面罩，发光豆豆眼与太空通讯耳麦星际值守。",
        "tagline_en": (
            "Glossy white astronaut with glowing eyes inside an amber visor and "
            "space comms gear."
        ),
        "accent": "#ffcb6b",
    },
    {
        "pack_id": "crystal-prism",
        "bbdv_name": "crystal_prism_466.bbdv",
        "manifest_name": "crystal_prism_466_manifest.json",
        "frames_dir": "crystal_60fps_frames",
        "preview_sheet": "crystal_60fps_seamless_preview.png",
        "name_zh": "水晶人",
        "name_en": "Crystal",
        "series": "classic7",
        "tags_zh": ["钻石棱镜", "虹彩折射", "道具变装"],
        "tags_en": ["Diamond Prism", "Iridescent", "Dynamic Props"],
        "tagline_zh": "多面体璀璨棱镜晶体小人，纯黑圆屏上绽放梦幻七彩虹光与灵动晶臂。",
        "tagline_en": (
            "Multi-faceted rainbow crystal figurine sparkling vividly against "
            "pitch-black AMOLED."
        ),
        "accent": "#b5a8ff",
    },
    {
        "pack_id": "sage-philosopher",
        "bbdv_name": "sage_philosopher_466.bbdv",
        "manifest_name": "sage_philosopher_466_manifest.json",
        "frames_dir": "philosopher_60fps_frames",
        "preview_sheet": "philosopher_60fps_seamless_preview.png",
        "name_zh": "哲学家",
        "name_en": "Philosopher",
        "series": "classic7",
        "tags_zh": ["古希腊雕塑", "书卷画笔", "反差变装"],
        "tags_en": ["Sculpted Clay", "Scroll & Stylus", "Dynamic Props"],
        "tagline_zh": "月桂冠卷须古希腊哲学家，一手执卷一手戴大耳机写代码，自带奇妙反差萌。",
        "tagline_en": (
            "Laurel-crowned classical philosopher switching smoothly from parchment "
            "scroll to headphones and laptop."
        ),
        "accent": "#8bb8ff",
    },
    {
        "pack_id": "mochi-plush",
        "bbdv_name": "mochi_plush_466.bbdv",
        "manifest_name": "mochi_plush_466_manifest.json",
        "frames_dir": "mochi_60fps_frames",
        "preview_sheet": "mochi_60fps_seamless_preview.png",
        "name_zh": "软云豆",
        "name_en": "Mochi",
        "series": "botbod",
        "tags_zh": ["BotBod 原创", "羊羔毛绒", "道具变装"],
        "tags_en": ["BotBod Original", "Lambswool", "Dynamic Props"],
        "tagline_zh": "奶杏色羊羔毛软萌小团子，率先搭载全套五大弹性进出场任务道具。",
        "tagline_en": (
            "Cream lambswool BotBod original featuring the full five-prop elastic "
            "choreography."
        ),
        "accent": "#ffd4a8",
    },
    {
        "pack_id": "lumi-axolotl",
        "bbdv_name": "lumi_axolotl_466.bbdv",
        "manifest_name": "lumi_axolotl_466_manifest.json",
        "frames_dir": "lumi_60fps_frames",
        "preview_sheet": "lumi_60fps_seamless_preview.png",
        "name_zh": "星腮小绒",
        "name_en": "Lumi",
        "series": "botbod",
        "tags_zh": ["BotBod 原创", "六簇星羽", "水光星露"],
        "tags_en": ["BotBod Original", "Star Gills", "Aqua Glow"],
        "tagline_zh": "手捧冰青星露水滴的治愈系六角恐龙，六簇发光星羽腮宛如海葵轻呼吸绽放。",
        "tagline_en": (
            "Healing axolotl companion cradling a glowing star droplet with six "
            "feathery animated gills."
        ),
        "accent": "#76f2eb",
    },
    {
        "pack_id": "starling-fluff",
        "bbdv_name": "starling_fluff_466.bbdv",
        "manifest_name": "starling_fluff_466_manifest.json",
        "frames_dir": "starling_60fps_frames",
        "preview_sheet": "starling_60fps_seamless_preview.png",
        "name_zh": "毛绒小棕",
        "name_en": "Starling",
        "series": "botbod",
        "tags_zh": ["BotBod 原创", "大甩垂耳", "旗舰母版"],
        "tags_en": ["BotBod Original", "Floppy Ears", "Flagship"],
        "tagline_zh": "BotBod 60 FPS 电影级柔体骨骼管线开山之作，经典垂耳切高翘耳零重影典范。",
        "tagline_en": (
            "The flagship BotBod plush companion that pioneered the 60 FPS "
            "soft-body BBDV01 pipeline."
        ),
        "accent": "#f6be78",
    },
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _copy_if_changed(src: Path, dst: Path) -> None:
    if dst.is_file() and dst.stat().st_size == src.stat().st_size:
        if _sha256_file(src) == _sha256_file(dst):
            return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _export_thumb_jpg(src_img: Path, dst_jpg: Path, max_w: int, quality: int = 86) -> None:
    with Image.open(src_img) as im:
        rgb = im.convert("RGB")
        if rgb.width > max_w:
            nh = max(1, int(round(rgb.height * (max_w / float(rgb.width)))))
            rgb = rgb.resize((max_w, nh), Image.Resampling.LANCZOS)
        dst_jpg.parent.mkdir(parents=True, exist_ok=True)
        rgb.save(dst_jpg, format="JPEG", quality=quality, optimize=True)


def build_gallery(
    *,
    var_dir: Path,
    board_dir: Path,
    specs: tuple[dict[str, Any], ...] = AVATAR_CATALOG_SPECS,
) -> dict[str, Any]:
    """构建角色画廊封面、双模式受 NVS 保护刷机清单与目录索引。"""
    base_manifest_path = board_dir / "manifest.json"
    if not base_manifest_path.is_file():
        raise FileNotFoundError(f"缺少板卡基础刷机清单: {base_manifest_path}")
    base_manifest = json.loads(base_manifest_path.read_text(encoding="utf-8"))
    fw_version = str(base_manifest["version"])
    min_flash_bytes = int(base_manifest["min_flash_bytes"])
    base_build = base_manifest["builds"][0]
    chip_family = str(base_build["chipFamily"])
    # 提取非媒体基础四分片（bootloader / partition-table / ota_data / app）并核对磁盘实测字节数
    fw_parts = [p for p in base_build["parts"] if int(p["offset"]) != BB_MEDIA_OFFSET]
    if len(fw_parts) < 4:
        raise ValueError(f"基础清单缺少标准四分片固件: {fw_parts}")
    for part in fw_parts:
        part_file = board_dir / str(part["path"])
        if not part_file.is_file():
            raise FileNotFoundError(f"基础清单引用了缺失的固件分片文件: {part_file}")
        actual_size = part_file.stat().st_size
        declared_size = int(part.get("size", -1))
        if declared_size != actual_size:
            raise ValueError(
                f"基础清单分片 {part['path']} 声明体积 ({declared_size}) "
                f"与磁盘实际 ({actual_size}) 不一致"
            )
    fw_size_bytes = sum(int(p.get("size", 0)) for p in fw_parts)
    fw_size_mb = round(fw_size_bytes / (1024.0 * 1024.0), 2)

    avatars_dir = board_dir / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    for spec in specs:
        pack_id = str(spec["pack_id"])
        bbdv_name = str(spec["bbdv_name"])
        src_bbdv = var_dir / bbdv_name
        dst_bbdv = board_dir / bbdv_name
        if src_bbdv.is_file():
            _copy_if_changed(src_bbdv, dst_bbdv)
        if not dst_bbdv.is_file():
            continue

        bbdv_size = dst_bbdv.stat().st_size
        if bbdv_size <= 0 or bbdv_size > BB_MEDIA_MAX_BYTES:
            raise ValueError(
                f"角色 {pack_id} 媒体流体积越界: {bbdv_size} 字节 (上限 {BB_MEDIA_MAX_BYTES})"
            )
        # 强制要求打包器遥测清单存在且通过全帧 C11 零误差核验，杜绝未校验包流入画廊
        pack_meta_path = var_dir / str(spec["manifest_name"])
        if not pack_meta_path.is_file():
            raise FileNotFoundError(f"缺少角色 {pack_id} 打包校验清单: {pack_meta_path}")
        pack_meta: dict[str, Any] = json.loads(pack_meta_path.read_text(encoding="utf-8"))
        frame_count = int(pack_meta.get("frame_count", 0))
        c_ver = pack_meta.get("c_verified") or {}
        c_verified_frames = int(c_ver.get("verified_frames", 0))
        if frame_count <= 0 or c_verified_frames != frame_count:
            raise ValueError(
                f"角色 {pack_id} 未通过全帧 C11 校验: {c_verified_frames}/{frame_count}"
            )

        # 导出圆屏封面图（优先取 idle #30 全局中立基准帧）
        thumb_rel = f"avatars/{pack_id}.jpg"
        idle_center = var_dir / str(spec["frames_dir"]) / "idle" / "frame_0030.png"
        if idle_center.is_file():
            _export_thumb_jpg(idle_center, board_dir / thumb_rel, max_w=466, quality=90)

        sheet_rel = f"avatars/{pack_id}-sheet.jpg"
        src_sheet = var_dir / str(spec["preview_sheet"])
        has_sheet = False
        if src_sheet.is_file():
            _export_thumb_jpg(src_sheet, board_dir / sheet_rel, max_w=1280, quality=84)
            has_sheet = True
        elif (board_dir / sheet_rel).is_file():
            has_sheet = True

        # 1. 极速热刷清单：仅写 0xC20000 媒体分区，严禁触发整片擦除，绝不触碰固件与 NVS
        media_manifest_rel = f"avatars/{pack_id}-media.manifest.json"
        media_manifest = {
            "name": f"BotBod 60FPS · {spec['name_en']} ({spec['name_zh']}) Avatar Pack",
            "version": fw_version,
            "new_install_prompt_erase": False,
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": min_flash_bytes,
            "builds": [
                {
                    "chipFamily": chip_family,
                    "parts": [
                        {
                            "path": f"../{bbdv_name}",
                            "offset": BB_MEDIA_OFFSET,
                            "size": bbdv_size,
                        }
                    ],
                }
            ],
        }
        validate_manifest_dict(
            media_manifest,
            nvs_ranges=WAVESHARE_175C_NVS_RANGES,
            part_sizes={f"../{bbdv_name}": bbdv_size},
            partition_table_offset=WAVESHARE_175C_PT_OFFSET,
        )
        (board_dir / media_manifest_rel).write_text(
            json.dumps(media_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        # 2. 完整五分片清单：固件四分片 + 该角色媒体流（供新板首次烧录，严格跳过 NVS）
        full_manifest_rel = f"avatars/{pack_id}-full.manifest.json"
        full_parts = [
            {"path": f"../{p['path']}", "offset": int(p["offset"]), "size": int(p["size"])}
            for p in fw_parts
        ]
        full_parts.append({"path": f"../{bbdv_name}", "offset": BB_MEDIA_OFFSET, "size": bbdv_size})
        full_parts.sort(key=lambda item: int(item["offset"]))
        full_manifest = {
            "name": f"BotBod 1.75C · {spec['name_en']} ({spec['name_zh']}) Full Firmware",
            "version": fw_version,
            "new_install_prompt_erase": True,
            "new_install_improv_wait_time": 0,
            "min_flash_bytes": min_flash_bytes,
            "builds": [{"chipFamily": chip_family, "parts": full_parts}],
        }
        validate_manifest_dict(
            full_manifest,
            nvs_ranges=WAVESHARE_175C_NVS_RANGES,
            part_sizes={str(p["path"]): int(p["size"]) for p in full_parts},
            partition_table_offset=WAVESHARE_175C_PT_OFFSET,
        )
        (board_dir / full_manifest_rel).write_text(
            json.dumps(full_manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        mmu_hit = pack_meta.get("mmu_3875mib_hit") or {}
        size_mb = round(bbdv_size / (1024.0 * 1024.0), 2)
        # 按微雪 1.75C 真机 USB-Serial-JTAG 921600bps 压缩写入实测速率 (~0.148 MiB/s) 估算耗时
        est_sec = max(10, int(round(size_mb / FLASH_THROUGHPUT_MIB_PER_SEC)))
        est_full_sec = max(
            est_sec + 5,
            int(round((size_mb + fw_size_mb) / FLASH_THROUGHPUT_MIB_PER_SEC)),
        )

        entries.append(
            {
                "pack_id": pack_id,
                "name_zh": spec["name_zh"],
                "name_en": spec["name_en"],
                "series": spec["series"],
                "tags_zh": list(spec["tags_zh"]),
                "tags_en": list(spec["tags_en"]),
                "tagline_zh": spec["tagline_zh"],
                "tagline_en": spec["tagline_en"],
                "accent": spec["accent"],
                "bbdv_file": bbdv_name,
                "media_offset": BB_MEDIA_OFFSET,
                "size_bytes": bbdv_size,
                "size_mb": size_mb,
                "est_flash_sec": est_sec,
                "est_full_flash_sec": est_full_sec,
                "width": int(pack_meta.get("width", 466)),
                "height": int(pack_meta.get("height", 466)),
                "fps": int(pack_meta.get("fps", 60)),
                "clip_count": int(pack_meta.get("clip_count", 7)),
                "frame_count": frame_count,
                "max_frame_bytes": int(pack_meta.get("max_frame_bytes", 0)),
                "compression_ratio": float(pack_meta.get("compression_ratio", 0.0)),
                "mmu_hit_frames": int(mmu_hit.get("hit_frames", 0)),
                "c_verified_frames": c_verified_frames,
                "sha256": str(pack_meta.get("pack_sha256") or _sha256_file(dst_bbdv)),
                "thumb": thumb_rel if (board_dir / thumb_rel).is_file() else "",
                "sheet": sheet_rel if has_sheet else "",
                "media_manifest": media_manifest_rel,
                "full_manifest": full_manifest_rel,
            }
        )

    catalog = {
        "schema_version": 1,
        "board": board_dir.name,
        "board_name": "Waveshare ESP32-S3-Touch-AMOLED-1.75C",
        "firmware_version": fw_version,
        "fw_size_bytes": fw_size_bytes,
        "fw_size_mb": fw_size_mb,
        "media_offset": BB_MEDIA_OFFSET,
        "media_offset_hex": f"0x{BB_MEDIA_OFFSET:X}",
        "nvs_range": [WAVESHARE_175C_NVS_RANGES[0][0], WAVESHARE_175C_NVS_RANGES[0][1]],
        "partition_table_offset": WAVESHARE_175C_PT_OFFSET,
        "min_flash_bytes": min_flash_bytes,
        "usb": ["303a:1001"],
        "avatar_count": len(entries),
        "avatars": entries,
    }
    (avatars_dir / "catalog.json").write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return catalog


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 BotBod 60 FPS 角色网页画廊与双模式刷机清单")
    parser.add_argument("--var-dir", type=Path, default=Path("var"), help="成品 .bbdv 与预览图目录")
    parser.add_argument(
        "--board-dir",
        type=Path,
        default=Path("web/firmware/botbod-waveshare-s3-175c"),
        help="目标板卡网页固件输出目录",
    )
    args = parser.parse_args(argv)
    cat = build_gallery(var_dir=args.var_dir, board_dir=args.board_dir)
    print(
        json.dumps(
            {
                "board": cat["board"],
                "firmware_version": cat["firmware_version"],
                "avatar_count": cat["avatar_count"],
                "packs": [
                    {
                        "pack_id": a["pack_id"],
                        "name_zh": a["name_zh"],
                        "size_mb": a["size_mb"],
                        "mmu_hit_frames": a["mmu_hit_frames"],
                        "c_verified_frames": a["c_verified_frames"],
                    }
                    for a in cat["avatars"]
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
