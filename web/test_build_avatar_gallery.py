# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 60 FPS 角色画廊与双模式受 NVS 保护刷机清单构建器单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from web.build_avatar_gallery import BB_MEDIA_OFFSET, build_gallery


def _seed_board_dir(board_dir: Path) -> None:
    board_dir.mkdir(parents=True, exist_ok=True)
    for name, sz in (
        ("bootloader.bin", 21296),
        ("partition-table.bin", 3072),
        ("ota_data_initial.bin", 8192),
        ("botbod-esp32.bin", 204800),
    ):
        (board_dir / name).write_bytes(b"\x5a" * sz)
    base_manifest = {
        "name": "BotBod Test 1.75C",
        "version": "0.2.0",
        "new_install_prompt_erase": True,
        "new_install_improv_wait_time": 0,
        "min_flash_bytes": 32636928,
        "builds": [
            {
                "chipFamily": "ESP32-S3",
                "parts": [
                    {"path": "bootloader.bin", "offset": 0, "size": 21296},
                    {"path": "partition-table.bin", "offset": 0x10000, "size": 3072},
                    {"path": "ota_data_initial.bin", "offset": 0x1D000, "size": 8192},
                    {"path": "botbod-esp32.bin", "offset": 0x20000, "size": 204800},
                ],
            }
        ],
    }
    (board_dir / "manifest.json").write_text(json.dumps(base_manifest), encoding="utf-8")


def test_build_gallery_generates_nvs_safe_dual_manifests_and_catalog(tmp_path: Path) -> None:
    var_dir = tmp_path / "var"
    board_dir = tmp_path / "web" / "botbod-waveshare-s3-175c"
    _seed_board_dir(board_dir)

    (var_dir / "demo_frames" / "idle").mkdir(parents=True)
    Image.new("RGB", (466, 466), (40, 120, 220)).save(
        var_dir / "demo_frames" / "idle" / "frame_0030.png"
    )
    Image.new("RGB", (1600, 900), (20, 30, 40)).save(var_dir / "demo_sheet.png")
    bbdv_bytes = b"BBDV01" + b"\x00" * 4090
    (var_dir / "demo_466.bbdv").write_bytes(bbdv_bytes)
    (var_dir / "demo_466_manifest.json").write_text(
        json.dumps(
            {
                "width": 466,
                "height": 466,
                "fps": 60,
                "clip_count": 7,
                "frame_count": 469,
                "max_frame_bytes": 24000,
                "compression_ratio": 22.5,
                "mmu_3875mib_hit": {"hit_frames": 210},
                "c_verified": {"verified_frames": 469},
            }
        ),
        encoding="utf-8",
    )

    specs = (
        {
            "pack_id": "demo-blob",
            "bbdv_name": "demo_466.bbdv",
            "manifest_name": "demo_466_manifest.json",
            "frames_dir": "demo_frames",
            "preview_sheet": "demo_sheet.png",
            "name_zh": "测试精灵",
            "name_en": "Demo",
            "series": "classic7",
            "tags_zh": ["测试"],
            "tags_en": ["Test"],
            "tagline_zh": "测试用",
            "tagline_en": "Demo tagline",
            "accent": "#68d8ff",
        },
        {
            "pack_id": "missing-pack",
            "bbdv_name": "not_exist.bbdv",
            "manifest_name": "not_exist.json",
            "frames_dir": "missing_frames",
            "preview_sheet": "missing.png",
            "name_zh": "缺失项",
            "name_en": "Missing",
            "series": "classic7",
            "tags_zh": [],
            "tags_en": [],
            "tagline_zh": "",
            "tagline_en": "",
            "accent": "#ffffff",
        },
    )

    catalog = build_gallery(var_dir=var_dir, board_dir=board_dir, specs=specs)
    assert catalog["avatar_count"] == 1
    assert catalog["fw_size_bytes"] == 21296 + 3072 + 8192 + 204800
    assert catalog["fw_size_mb"] > 0
    entry = catalog["avatars"][0]
    assert entry["pack_id"] == "demo-blob"
    assert entry["size_bytes"] == len(bbdv_bytes)
    assert entry["c_verified_frames"] == 469
    assert entry["est_full_flash_sec"] >= entry["est_flash_sec"] + 5
    assert (board_dir / entry["thumb"]).is_file()
    assert (board_dir / entry["sheet"]).is_file()

    media_manifest = json.loads((board_dir / entry["media_manifest"]).read_text(encoding="utf-8"))
    assert media_manifest["new_install_prompt_erase"] is False
    assert media_manifest["builds"][0]["parts"] == [
        {"path": "../demo_466.bbdv", "offset": BB_MEDIA_OFFSET, "size": len(bbdv_bytes)}
    ]

    full_manifest = json.loads((board_dir / entry["full_manifest"]).read_text(encoding="utf-8"))
    assert full_manifest["new_install_prompt_erase"] is True
    assert len(full_manifest["builds"][0]["parts"]) == 5


def test_build_gallery_rejects_missing_base_manifest(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        build_gallery(var_dir=tmp_path / "var", board_dir=tmp_path / "missing_board")


def test_build_gallery_rejects_unverified_or_oversized_pack(tmp_path: Path) -> None:
    var_dir = tmp_path / "var"
    var_dir.mkdir(parents=True)
    board_dir = tmp_path / "web" / "botbod-waveshare-s3-175c"
    _seed_board_dir(board_dir)
    (var_dir / "bad_466.bbdv").write_bytes(b"BBDV01" + b"\x00" * 1024)

    bad_spec = (
        {
            "pack_id": "bad-pack",
            "bbdv_name": "bad_466.bbdv",
            "manifest_name": "bad_466_manifest.json",
            "frames_dir": "bad_frames",
            "preview_sheet": "bad_sheet.png",
            "name_zh": "异常包",
            "name_en": "Bad",
            "series": "classic7",
            "tags_zh": [],
            "tags_en": [],
            "tagline_zh": "",
            "tagline_en": "",
            "accent": "#ffffff",
        },
    )

    # 1. 缺少打包校验清单必须硬拦截
    with pytest.raises(FileNotFoundError, match="打包校验清单"):
        build_gallery(var_dir=var_dir, board_dir=board_dir, specs=bad_spec)

    # 2. C11 校验帧数不足必须硬拦截
    (var_dir / "bad_466_manifest.json").write_text(
        json.dumps({"frame_count": 469, "c_verified": {"verified_frames": 468}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="未通过全帧 C11 校验"):
        build_gallery(var_dir=var_dir, board_dir=board_dir, specs=bad_spec)

    # 3. 超过 19 MiB 媒体分区上限必须硬拦截
    (var_dir / "bad_466_manifest.json").write_text(
        json.dumps({"frame_count": 469, "c_verified": {"verified_frames": 469}}),
        encoding="utf-8",
    )
    with (var_dir / "bad_466.bbdv").open("wb") as f:
        f.truncate(19 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="体积越界"):
        build_gallery(var_dir=var_dir, board_dir=board_dir, specs=bad_spec)
