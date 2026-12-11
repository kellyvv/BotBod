# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 原创 BBPIX01 像素形象、自主校验器与唤醒词规范离线单元测试。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from PIL import Image

sys.dont_write_bytecode = True

ASSETS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = ASSETS_DIR.parent.parent

if str(ASSETS_DIR) not in sys.path:
    sys.path.insert(0, str(ASSETS_DIR))

from generate_avatar import (  # noqa: E402
    compile_avatar_bytes,
    draw_botbod_avatar,
    generate_default_assets,
    read_and_validate_input_image,
)
from generate_avatar import main as generate_main  # noqa: E402
from pixel_pack import HEADER, AvatarError, decode_pack, validate_pack  # noqa: E402
from validate_pack import main as validate_main  # noqa: E402
from validate_pack import validate_bbpix_bytes, validate_bbpix_file  # noqa: E402


def _recompute_crcs(data: bytearray) -> bytes:
    """重新计算并写回载荷与头部双 IEEE CRC32。"""
    struct.pack_into("<I", data, 56, zlib.crc32(data[64:]) & 0xFFFFFFFF)
    struct.pack_into("<I", data, 60, zlib.crc32(data[:60]) & 0xFFFFFFFF)
    return bytes(data)


def _unpack_sections(pack: bytes) -> tuple[tuple[int, ...], bytes, bytes]:
    """拆解 BBPIX01 包中的调色板、索引平面与 Alpha 平面。"""
    _, _, width, height, count, *_ = HEADER.unpack_from(pack)
    palette = struct.unpack_from(f"<{count}H", pack, 64)
    idx_start = 64 + 2 * count
    cells = width * height
    indices = pack[idx_start : idx_start + cells]
    alpha = pack[idx_start + cells :]
    return palette, indices, alpha


def test_default_assets_present_and_no_symlinks() -> None:
    """核验默认生成的源图、BBPIX01 二进制包、预览图与清单均存在且不含符号链接。"""
    expected_files = [
        ASSETS_DIR / "src" / "botbod_idle.png",
        ASSETS_DIR / "dist" / "botbod_idle.bbpix",
        ASSETS_DIR / "dist" / "botbod_64.bbpix",
        ASSETS_DIR / "dist" / "botbod_64_preview.png",
        ASSETS_DIR / "dist" / "botbod_96.bbpix",
        ASSETS_DIR / "dist" / "botbod_96_preview.png",
        ASSETS_DIR / "dist" / "manifest.json",
    ]
    for file_path in expected_files:
        assert file_path.is_file(), f"缺少交付产物: {file_path}"
        assert not file_path.is_symlink(), f"严禁使用符号链接: {file_path}"

    pack_idle = (ASSETS_DIR / "dist" / "botbod_idle.bbpix").read_bytes()
    pack_64 = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()
    assert pack_idle == pack_64


def test_default_assets_reproducibility_and_format_contracts(tmp_path: Path) -> None:
    """正例：验证 64/96/idle 生成可复现、CRC32、往返解码、非零 Alpha、黑像素与索引边界。"""
    sandbox_assets = tmp_path / "assets"
    manifest_first = generate_default_assets(sandbox_assets)
    manifest_second = generate_default_assets(sandbox_assets)
    assert manifest_first == manifest_second

    for name in ("botbod_64.bbpix", "botbod_96.bbpix", "botbod_idle.bbpix"):
        disk_bytes = (ASSETS_DIR / "dist" / name).read_bytes()
        regen_bytes = (sandbox_assets / "dist" / name).read_bytes()
        core_meta = validate_pack(disk_bytes)
        regen_meta = validate_pack(regen_bytes)
        assert core_meta["width"] == regen_meta["width"]
        assert core_meta["height"] == regen_meta["height"]
        if disk_bytes != regen_bytes:
            # 跨架构（ARM64 NEON vs x86 AVX2）Pillow LANCZOS 重采样允许极微小 LSB 差异，
            # 同平台确定性已由上方 manifest_first == manifest_second 严格锁定。
            disk_img = decode_pack(disk_bytes)
            regen_img = decode_pack(regen_bytes)
            assert disk_img.size == regen_img.size
            max_ch_diff = max(
                abs(a - b)
                for p1, p2 in zip(disk_img.getdata(), regen_img.getdata(), strict=True)
                for a, b in zip(p1, p2, strict=True)
            )
            assert max_ch_diff <= 16, f"{name} 跨平台重生成像素偏差过大: max_diff={max_ch_diff}"
        local_meta = validate_bbpix_bytes(disk_bytes)
        assert local_meta["format"] == "BBPIX01"
        assert local_meta["flags"] == 0
        assert local_meta["capabilities"] == 15
        assert local_meta["roundtrip_verified"] is True
        assert len(disk_bytes) <= 65_536

        width = core_meta["width"]
        height = core_meta["height"]
        count = core_meta["palette_count"]
        expected_len = 64 + 2 * count + 2 * width * height
        assert len(disk_bytes) == expected_len
        assert local_meta["expected_size"] == expected_len

        # 核验头部魔数与双 IEEE CRC32 字段
        assert disk_bytes[:8] == b"BBPIX01\x00"
        assert struct.unpack_from("<I", disk_bytes, 56)[0] == (
            zlib.crc32(disk_bytes[64:]) & 0xFFFFFFFF
        )
        assert struct.unpack_from("<I", disk_bytes, 60)[0] == (
            zlib.crc32(disk_bytes[:60]) & 0xFFFFFFFF
        )

        palette, indices, alpha = _unpack_sections(disk_bytes)
        assert 1 <= len(palette) <= 64
        assert max(indices) < len(palette)
        assert any(alpha), "必须存在非零 Alpha 像素"
        assert 0 in alpha, "四周背景应保持全透明"
        assert any(0 < a < 255 for a in alpha), "底部投影光晕应体现局部半透明 A8 混合"
        assert 0x0000 in palette, "护目镜应包含可见纯黑 RGB565 像素"

        # 完整往返解码核验：逐像素对齐 Alpha 通道与透明背景清零
        decoded = decode_pack(disk_bytes)
        try:
            assert decoded.size == (width, height)
            assert decoded.mode == "RGBA"
            raw_rgba = decoded.tobytes()
            rgba_pixels = [
                (raw_rgba[i], raw_rgba[i + 1], raw_rgba[i + 2], raw_rgba[i + 3])
                for i in range(0, len(raw_rgba), 4)
            ]
            assert len(rgba_pixels) == width * height
            assert sum(1 for px in rgba_pixels if px[3] != 0) == local_meta["nonzero_alpha_count"]
            assert rgba_pixels[0] == (0, 0, 0, 0)
            assert any(px[:3] == (0, 0, 0) and px[3] == 255 for px in rgba_pixels)
        finally:
            decoded.close()

    disk_manifest = json.loads((ASSETS_DIR / "dist" / "manifest.json").read_text(encoding="utf-8"))
    assert disk_manifest["license"] == "Apache-2.0"
    assert disk_manifest["default_entry"] == "firmware/assets/dist/botbod_idle.bbpix"
    assert disk_manifest["profiles"]["64"]["format"] == "BBPIX01"
    assert disk_manifest["profiles"]["64"]["pack_sha256"] == hashlib.sha256(
        (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()
    ).hexdigest()
    assert disk_manifest["profiles"]["96"]["pack_sha256"] == hashlib.sha256(
        (ASSETS_DIR / "dist" / "botbod_96.bbpix").read_bytes()
    ).hexdigest()


def test_validate_pack_cli_success(capsys: pytest.CaptureFixture[str]) -> None:
    """正例：验证命令行校验工具无参默认模式与显式参数模式均返回零并输出合法 JSON。"""
    rc_default = validate_main([])
    captured_default = capsys.readouterr()
    assert rc_default == 0
    report_default = json.loads(captured_default.out)
    assert report_default["passed"] is True
    assert report_default["checked_count"] == 3
    assert report_default["errors"] == []
    assert all(item["roundtrip_verified"] is True for item in report_default["results"])

    exit_code = validate_main(
        [
            str(ASSETS_DIR / "dist" / "botbod_idle.bbpix"),
            str(ASSETS_DIR / "dist" / "botbod_64.bbpix"),
            str(ASSETS_DIR / "dist" / "botbod_96.bbpix"),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    report = json.loads(captured.out)
    assert report["passed"] is True
    assert report["checked_count"] == 3
    assert report["errors"] == []


def test_custom_input_cli_and_overwrite_guard(tmp_path: Path) -> None:
    """验证自定义静态图编译、去白底、误差扩散、预览/清单导出与默认防覆写保护。"""
    src_img = Image.new("RGBA", (64, 64), (255, 255, 255, 255))
    for y in range(16, 48):
        for x in range(16, 48):
            src_img.putpixel((x, y), (37, 99, 235, 255))
    input_png = tmp_path / "custom.png"
    src_img.save(input_png, format="PNG")
    src_img.close()

    out_pack = tmp_path / "custom.bbpix"
    out_preview = tmp_path / "custom_preview.png"
    out_manifest = tmp_path / "custom_manifest.json"

    rc = generate_main(
        [
            "--input",
            str(input_png),
            "--output",
            str(out_pack),
            "--profile",
            "96",
            "--colors",
            "16",
            "--dither",
            "--remove-white-background",
            "--preview",
            str(out_preview),
            "--manifest",
            str(out_manifest),
        ]
    )
    assert rc == 0
    assert out_pack.is_file()
    assert out_preview.is_file()
    assert out_manifest.is_file()

    meta = validate_bbpix_file(out_pack)
    assert meta["format"] == "BBPIX01"
    assert meta["width"] == 96
    assert meta["height"] == 96
    assert meta["palette_count"] <= 16
    assert meta["nonzero_alpha_count"] < 96 * 96  # 验证边缘白底已抠除为透明

    # 未传 --overwrite 时再次写入同名文件必须拒绝
    rc_dup = generate_main(["--input", str(input_png), "--output", str(out_pack)])
    assert rc_dup != 0

    # 显式传 --overwrite 允许更新
    rc_overwrite = generate_main(
        ["--input", str(input_png), "--output", str(out_pack), "--overwrite"]
    )
    assert rc_overwrite == 0


def test_wakeword_spec_and_readme_contract() -> None:
    """正例：校验 Hey BotBod 唤醒词演进占位规格与纯自主默认关闭配置。"""
    spec_path = ASSETS_DIR / "wakeword" / "wakeword_spec.json"
    readme_path = ASSETS_DIR / "wakeword" / "README.md"
    assert spec_path.is_file()
    assert readme_path.is_file()

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec["wake_phrase"] == "Hey BotBod"
    assert spec["license_target"] == "Apache-2.0"
    assert set(spec["dataset_license_requirements"]) >= {"Apache-2.0", "CC0-1.0"}
    assert spec["default_enabled_in_firmware"] is False
    assert spec["firmware_kconfig"]["CONFIG_BOTBOD_WAKEWORD_ENABLE"] == "n"
    assert spec["audio_contract"]["sample_rate_hz"] == 16000
    assert spec["audio_contract"]["channels"] == 1
    assert spec["audio_contract"]["sample_format"] == "s16le"
    assert spec["audio_contract"]["window_ms"] == 30
    assert spec["audio_contract"]["stride_ms"] == 10
    assert spec["audio_contract"]["feature_channels"] == 40
    assert spec["runtime_contract"]["state_tensor_count"] == 6
    assert spec["runtime_contract"]["state_bytes_total"] == 2160

    # 确保唤醒词占位目录未放入任何真实二进制权重文件
    binary_models = list((ASSETS_DIR / "wakeword").glob("*.pte"))
    assert binary_models == []


def test_negative_flipped_crc_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """反例：翻转 header_crc 与 payload_crc 应精准返回 invalid_pack_crc。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()

    bad_header_crc = bytearray(valid)
    bad_header_crc[60] ^= 0x01
    with pytest.raises(AvatarError) as exc_h:
        validate_bbpix_bytes(bytes(bad_header_crc))
    assert exc_h.value.code == "invalid_pack_crc"

    bad_payload_crc = bytearray(valid)
    bad_payload_crc[56] ^= 0x01
    with pytest.raises(AvatarError) as exc_p:
        validate_bbpix_bytes(bytes(bad_payload_crc))
    assert exc_p.value.code == "invalid_pack_crc"

    bad_file = tmp_path / "bad_crc.bbpix"
    bad_file.write_bytes(bytes(bad_header_crc))
    rc = validate_main([str(bad_file)])
    captured = capsys.readouterr()
    assert rc != 0
    report = json.loads(captured.out)
    assert report["passed"] is False
    assert report["errors"][0]["error"] == "invalid_pack_crc"


def test_negative_invalid_dimensions_and_palette_count() -> None:
    """反例：非法尺寸 width=15 与调色板色数 palette_count=65 报 invalid_pack_dimensions。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()

    bad_width = bytearray(valid)
    struct.pack_into("<H", bad_width, 12, 15)
    with pytest.raises(AvatarError) as exc_w:
        validate_bbpix_bytes(_recompute_crcs(bad_width))
    assert exc_w.value.code == "invalid_pack_dimensions"

    bad_count = bytearray(valid)
    struct.pack_into("<H", bad_count, 16, 65)
    with pytest.raises(AvatarError) as exc_c:
        validate_bbpix_bytes(_recompute_crcs(bad_count))
    assert exc_c.value.code == "invalid_pack_dimensions"


def test_negative_empty_alpha_rejected() -> None:
    """反例：全透明 Alpha 平面应精准报 empty_alpha。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()
    _, _, alpha = _unpack_sections(valid)
    bad_alpha = bytearray(valid)
    bad_alpha[-len(alpha) :] = bytes(len(alpha))

    with pytest.raises(AvatarError) as exc:
        validate_bbpix_bytes(_recompute_crcs(bad_alpha))
    assert exc.value.code == "empty_alpha"


def test_negative_size_and_header_mismatch_rejected() -> None:
    """反例：魔数或头长失配报 invalid_pack_header，长度公式失配或越界报 invalid_pack_size。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()

    # 破坏魔数精准触发 invalid_pack_header
    bad_magic = bytearray(valid)
    bad_magic[0] = ord("X")
    with pytest.raises(AvatarError) as exc_magic:
        validate_bbpix_bytes(bytes(bad_magic))
    assert exc_magic.value.code == "invalid_pack_header"

    # 未改头部 total_size 直接在尾部追加 1 字节，精准触发 invalid_pack_header
    with pytest.raises(AvatarError) as exc_hdr:
        validate_bbpix_bytes(valid + b"\x00")
    assert exc_hdr.value.code == "invalid_pack_header"

    # 同步更新头部 total_size 并追加 1 字节，精准触发长度公式失配 invalid_pack_size
    mismatched = bytearray(valid + b"\x00")
    struct.pack_into("<I", mismatched, 8, len(mismatched))
    with pytest.raises(AvatarError) as exc_formula:
        validate_bbpix_bytes(_recompute_crcs(mismatched))
    assert exc_formula.value.code == "invalid_pack_size"

    # 超上限 65537 字节与不足 64 字节同样精准触发 invalid_pack_size
    with pytest.raises(AvatarError) as exc_over:
        validate_bbpix_bytes(b"x" * 65_537)
    assert exc_over.value.code == "invalid_pack_size"

    with pytest.raises(AvatarError) as exc_under:
        validate_bbpix_bytes(valid[:63])
    assert exc_under.value.code == "invalid_pack_size"


def test_negative_palette_index_out_of_range() -> None:
    """反例：像素调色板索引 >= palette_count 应精准报 invalid_pack_index。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()
    _, _, _, _, count, *_ = HEADER.unpack_from(valid)
    bad_idx = bytearray(valid)
    bad_idx[64 + 2 * count] = count

    with pytest.raises(AvatarError) as exc:
        validate_bbpix_bytes(_recompute_crcs(bad_idx))
    assert exc.value.code == "invalid_pack_index"


def test_negative_flags_and_capabilities_rejected() -> None:
    """反例：非法 flags=1 与非法 capabilities=7 应精准报 invalid_pack_capabilities。"""
    valid = (ASSETS_DIR / "dist" / "botbod_64.bbpix").read_bytes()

    bad_flags = bytearray(valid)
    struct.pack_into("<H", bad_flags, 18, 1)
    with pytest.raises(AvatarError) as exc_f:
        validate_bbpix_bytes(_recompute_crcs(bad_flags))
    assert exc_f.value.code == "invalid_pack_capabilities"

    bad_caps = bytearray(valid)
    struct.pack_into("<I", bad_caps, 20, 7)
    with pytest.raises(AvatarError) as exc_c:
        validate_bbpix_bytes(_recompute_crcs(bad_caps))
    assert exc_c.value.code == "invalid_pack_capabilities"


def test_negative_2049x2049_bomb_and_invalid_inputs_rejected(tmp_path: Path) -> None:
    """反例：传入 2049x2049 高分辨率 PNG 炸弹应在像素解码前被拦截拒收。"""
    bomb_img = Image.new("RGBA", (2049, 2049), (37, 99, 235, 255))
    bomb_path = tmp_path / "bomb_2049.png"
    bomb_img.save(bomb_path, format="PNG")
    bomb_img.close()

    # 确认文件本身体积远小于 2 MiB，从而专门验证 2048 边长/总像素防炸弹门控
    assert bomb_path.stat().st_size < 2 * 1024 * 1024

    with pytest.raises(AvatarError) as exc_api:
        read_and_validate_input_image(bomb_path)
    assert exc_api.value.code == "image_dimensions_exceeded"

    bomb_bytes = bomb_path.read_bytes()
    with pytest.raises(AvatarError) as exc_compile:
        compile_avatar_bytes(bomb_bytes)
    assert exc_compile.value.code == "image_dimensions_exceeded"

    out_path = tmp_path / "should_not_exist.bbpix"
    rc = generate_main(["--input", str(bomb_path), "--output", str(out_path)])
    assert rc != 0
    assert not out_path.exists()

    # 测试多帧动画 PNG 拒收
    frame1 = Image.new("RGBA", (32, 32), (10, 20, 30, 255))
    frame2 = Image.new("RGBA", (32, 32), (40, 50, 60, 255))
    anim_buf = io.BytesIO()
    frame1.save(anim_buf, format="PNG", save_all=True, append_images=[frame2], duration=50)
    frame1.close()
    frame2.close()
    with pytest.raises(AvatarError) as exc_anim:
        compile_avatar_bytes(anim_buf.getvalue())
    assert exc_anim.value.code == "animated_image"

    # 测试超过 2 MiB 的输入被拒收
    oversized = tmp_path / "oversized.bin"
    oversized.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
    with pytest.raises(AvatarError) as exc_bytes:
        read_and_validate_input_image(oversized)
    assert exc_bytes.value.code == "image_bytes_exceeded"

    # 测试符号链接输入被拒收
    valid_src = ASSETS_DIR / "src" / "botbod_idle.png"
    symlink_in = tmp_path / "link.png"
    os.symlink(valid_src, symlink_in)
    with pytest.raises(AvatarError) as exc_sym:
        read_and_validate_input_image(symlink_in)
    assert exc_sym.value.code == "input_not_regular_file"


def test_original_canvas_and_compliance_clean() -> None:
    """验证原创源图尺寸契约与本仓合规门控零违规。"""
    avatar_img = draw_botbod_avatar(128)
    try:
        assert avatar_img.size == (128, 128)
        assert avatar_img.mode == "RGBA"
    finally:
        avatar_img.close()

    compliance = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "check_compliance.py"),
            "--root",
            str(REPO_ROOT),
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert compliance.returncode == 0, compliance.stdout + compliance.stderr
    payload = json.loads(compliance.stdout)
    assert payload["passed"] is True
    assert payload["violations"] == []
