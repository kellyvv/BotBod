"""F30 纯自主零外部依赖视觉资产（BBPIX01 与 BBHD01）端到端黑盒测试套件。

覆盖用例清单（共 12 条）：
- F30 第 1 层（6 条）：
  - TC-F30-L1-01：运行 generate_avatar.py 生成 64x64 .bbpix 包且魔数 BBPIX01、双 CRC32 合法
  - TC-F30-L1-02：生成 96x96 .bbpix 包且文件字节数严格等于公式 64+2*P+2*W*H 且 <= 65536
  - TC-F30-L1-03：仓库分发包 botbod_{64,96,idle}.bbpix 均真实非符号链接并与 manifest.json 哈希一致
  - TC-F30-L1-04：确定性重编译零字节漂移且往返解码保留纯黑可见像素与半透明 Alpha 通道
  - TC-F30-L1-05：pixel_pack.py 零外部私有依赖且仓库分发目录无任何旧格式残留
  - TC-F30-L1-06：高清动态资产 starling_fluff_466.bbhd 与清单魔数 BBHD01、尺寸和哈希一致
- F30 第 2 层（6 条）：
  - TC-F30-L2-01：篡改 Header CRC32、Payload CRC32 或调色板越界索引均被 validate_pack 拦截
  - TC-F30-L2-02：全透明静态图像触发 empty_alpha 拒绝且不输出残损文件
  - TC-F30-L2-03：超高分辨率解压炸弹图像（>2048 像素边长）前置门控拦截
  - TC-F30-L2-04：多帧动图（动画 WebP/GIF）被严格拒绝（animated_image）
  - TC-F30-L2-05：符号链接输入或未传 --overwrite 覆写已有文件均安全失败
  - TC-F30-L2-06：边缘白底抠除选项与尾部多余字节注入均按契约处理
"""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from tests.e2e.fixtures.safe_samples import (
    BBPIX01_MAGIC,
    build_bbpix01_pack,
    inspect_bbpix01_pack,
)


def _create_safe_png(
    path: Path,
    *,
    size: tuple[int, int] = (128, 128),
    bg: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> Path:
    img = Image.new("RGBA", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    draw.rounded_rectangle(
        (w // 6, h // 6, w - w // 6, h - h // 6), radius=12, fill=(37, 99, 235, 255)
    )
    draw.rectangle((w // 3, h // 3, w - w // 3, h // 2), fill=(0, 0, 0, 255))
    draw.ellipse((w // 3, h // 2, w - w // 3, h - h // 4), fill=(56, 189, 248, 160))
    img.save(path, format="PNG")
    return path


def _run_generator(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    script = repo_root / "firmware" / "assets" / "generate_avatar.py"
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )


# ==============================================================================
# F30 第 1 层：BBPIX01 与 BBHD01 纯自主视觉资产核心测试（6 条）
# ==============================================================================


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_01_generate_64x64_valid_bbpix_pack(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L1-01：运行 generate_avatar.py 输出 64x64 .bbpix 包且魔数、标志、双 CRC32 全合法。"""
    src_png = _create_safe_png(tmp_path / "src_64.png")
    out_pack = tmp_path / "avatar_64.bbpix"
    out_preview = tmp_path / "avatar_64_preview.png"

    res = _run_generator(
        repo_root,
        [
            "--input",
            str(src_png),
            "--output",
            str(out_pack),
            "--preview",
            str(out_preview),
            "--profile",
            "64",
            "--colors",
            "24",
        ],
    )
    assert res.returncode == 0, res.stderr or res.stdout
    raw = out_pack.read_bytes()
    assert raw[:8] == BBPIX01_MAGIC
    info = inspect_bbpix01_pack(raw)
    assert info["valid"] is True, info
    assert info["width"] == 64 and info["height"] == 64
    assert info["flags"] == 0 and info["capabilities"] == 15
    assert out_preview.is_file() and out_preview.stat().st_size > 0


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_02_generate_96x96_exact_size_formula(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L1-02：生成 96x96 .bbpix 包且字节数严格等于 64 + 2*palette + 2*W*H 且 <= 65536。"""
    src_png = _create_safe_png(tmp_path / "src_96.png")
    out_pack = tmp_path / "avatar_96.bbpix"

    res = _run_generator(
        repo_root,
        ["--input", str(src_png), "--output", str(out_pack), "--profile", "96", "--colors", "32"],
    )
    assert res.returncode == 0, res.stderr or res.stdout
    raw = out_pack.read_bytes()
    info = inspect_bbpix01_pack(raw)
    assert info["valid"] is True
    expected = 64 + 2 * info["palette_count"] + 2 * 96 * 96
    assert len(raw) == expected <= 65_536


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_03_dist_bbpix_assets_and_manifest_verified(repo_root: Path) -> None:
    """TC-F30-L1-03：仓库分发包 botbod_{64,96,idle}.bbpix 真实存在非软链且与清单哈希一致。"""
    dist_dir = repo_root / "firmware" / "assets" / "dist"
    manifest = json.loads((dist_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["license"] == "Apache-2.0"
    assert manifest["default_entry"] == "firmware/assets/dist/botbod_idle.bbpix"

    for key, filename in (
        ("64", "botbod_64.bbpix"),
        ("96", "botbod_96.bbpix"),
        ("idle", "botbod_idle.bbpix"),
    ):
        path = dist_dir / filename
        assert path.is_file(), f"缺少分发像素包: {path}"
        assert not path.is_symlink(), f"分发像素包严禁为符号链接: {path}"
        raw = path.read_bytes()
        info = inspect_bbpix01_pack(raw)
        assert info["valid"] is True, f"{filename} 校验失败: {info}"
        profile_meta = manifest["profiles"][key]
        assert profile_meta["format"] == "BBPIX01"
        assert hashlib.sha256(raw).hexdigest() == profile_meta["pack_sha256"]
        assert len(raw) == profile_meta["total_size"]

    # 默认待机入口应为 64 档位独立等字节副本
    assert (dist_dir / "botbod_idle.bbpix").read_bytes() == (
        dist_dir / "botbod_64.bbpix"
    ).read_bytes()


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_04_deterministic_compile_and_roundtrip_black_alpha(
    repo_root: Path,
) -> None:
    """TC-F30-L1-04：同一源图二次编译字节完全一致，往返解码保留纯黑像素与半透明 Alpha。"""
    assets_dir = str(repo_root / "firmware" / "assets")
    if assets_dir not in sys.path:
        sys.path.insert(0, assets_dir)
    import pixel_pack  # type: ignore[import-not-found]

    src_bytes = (repo_root / "firmware" / "assets" / "src" / "botbod_idle.png").read_bytes()
    c1 = pixel_pack.compile_image(src_bytes, profile=64, colors=24, dither=False)
    c2 = pixel_pack.compile_image(src_bytes, profile=64, colors=24, dither=False)
    assert c1.pack == c2.pack
    assert c1.preview_png == c2.preview_png

    decoded = pixel_pack.decode_pack(c1.pack)
    try:
        rgba = list(decoded.tobytes())
        pixels = [(rgba[i], rgba[i + 1], rgba[i + 2], rgba[i + 3]) for i in range(0, len(rgba), 4)]
        # 验证同时包含全透明背景、可见暗黑像素与半透明投影像素
        assert any(a == 0 for _, _, _, a in pixels)
        assert any(r == 0 and g == 0 and b == 0 and a == 255 for r, g, b, a in pixels)
        assert any(0 < a < 255 for _, _, _, a in pixels)
    finally:
        decoded.close()


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_05_zero_legacy_avatar_format_or_dependency(repo_root: Path) -> None:
    """TC-F30-L1-05：确认 pixel_pack.py 零外部私有依赖且分发目录无旧格式文件。"""
    assets_dir = repo_root / "firmware" / "assets"
    pixel_pack_src = (assets_dir / "pixel_pack.py").read_text(encoding="utf-8").lower()
    legacy_mod = "avatar" + "_pixel"
    legacy_ext = "." + "ms" + "pix"
    assert legacy_mod not in pixel_pack_src
    assert legacy_ext not in pixel_pack_src

    dist_dir = assets_dir / "dist"
    legacy_files = list(dist_dir.glob("*" + legacy_ext))
    assert not legacy_files, f"分发目录残留旧像素格式文件: {legacy_files}"


@pytest.mark.tier1
@pytest.mark.firmware_web
def test_tc_f30_l1_06_bbhd01_hd_avatar_asset_integrity(repo_root: Path) -> None:
    """TC-F30-L1-06：验证高清资产 starling_fluff_466.bbhd 与清单魔数、图层数和哈希一致。"""
    dist_dir = repo_root / "firmware" / "assets" / "dist"
    bbhd_path = dist_dir / "starling_fluff_466.bbhd"
    manifest_path = dist_dir / "starling_fluff_466_manifest.json"
    assert bbhd_path.is_file() and not bbhd_path.is_symlink()
    assert manifest_path.is_file()

    meta = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw = bbhd_path.read_bytes()
    assert meta["format"] == "BBHD01"
    assert raw[:6] == b"BBHD01"
    assert meta["width"] == 466 and meta["height"] == 466
    assert meta["layer_count"] == len(meta["layers"]) == 13
    assert len(raw) == meta["pack_bytes"]
    assert hashlib.sha256(raw).hexdigest() == meta["pack_sha256"]


# ==============================================================================
# F30 第 2 层：边界防护与畸形包对抗测试（6 条）
# ==============================================================================


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_01_corrupted_crc_and_out_of_range_index_rejected(repo_root: Path) -> None:
    """TC-F30-L2-01：篡改头 CRC32、载荷 CRC32 或调色板越界索引均被 validate_pack 拒收。"""
    assets_dir = str(repo_root / "firmware" / "assets")
    if assets_dir not in sys.path:
        sys.path.insert(0, assets_dir)
    import pixel_pack  # type: ignore[import-not-found]

    valid_pack = build_bbpix01_pack(width=64, height=64, palette_count=4)
    assert pixel_pack.validate_pack(valid_pack)["format"] == "BBPIX01"

    bad_hdr = build_bbpix01_pack(corrupt_header_crc=True)
    with pytest.raises(pixel_pack.AvatarError) as e1:
        pixel_pack.validate_pack(bad_hdr)
    assert e1.value.code == "invalid_pack_crc"

    bad_pay = build_bbpix01_pack(corrupt_payload_crc=True)
    with pytest.raises(pixel_pack.AvatarError) as e2:
        pixel_pack.validate_pack(bad_pay)
    assert e2.value.code == "invalid_pack_crc"

    bad_idx = build_bbpix01_pack(out_of_range_index=True)
    with pytest.raises(pixel_pack.AvatarError) as e3:
        pixel_pack.validate_pack(bad_idx)
    assert e3.value.code == "invalid_pack_index"


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_02_fully_transparent_image_rejected(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L2-02：全透明静态图触发 empty_alpha 拒绝且不生成残损输出文件。"""
    blank_png = tmp_path / "blank.png"
    Image.new("RGBA", (64, 64), (0, 0, 0, 0)).save(blank_png, format="PNG")
    out_pack = tmp_path / "should_not_exist.bbpix"

    res = _run_generator(repo_root, ["--input", str(blank_png), "--output", str(out_pack)])
    assert res.returncode == 2
    assert "empty_alpha" in res.stderr
    assert not out_pack.exists()


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_03_oversized_dimensions_decompression_bomb_rejected(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L2-03：超出 2048 像素边界的大尺寸源图被前置门控拒绝。"""
    huge_png = tmp_path / "huge.png"
    Image.new("RGB", (2049, 64), (10, 20, 30)).save(huge_png, format="PNG")
    out_pack = tmp_path / "huge.bbpix"

    res = _run_generator(repo_root, ["--input", str(huge_png), "--output", str(out_pack)])
    assert res.returncode == 2
    assert "image_dimensions_exceeded" in res.stderr
    assert not out_pack.exists()


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_04_animated_webp_rejected(repo_root: Path, tmp_path: Path) -> None:
    """TC-F30-L2-04：多帧动画 WebP 图像触发 animated_image 拒绝。"""
    f1 = Image.new("RGBA", (32, 32), (255, 0, 0, 255))
    f2 = Image.new("RGBA", (32, 32), (0, 255, 0, 255))
    anim_path = tmp_path / "anim.webp"
    buf = io.BytesIO()
    f1.save(buf, format="WEBP", save_all=True, append_images=[f2], duration=100, loop=0)
    anim_path.write_bytes(buf.getvalue())
    out_pack = tmp_path / "anim.bbpix"

    res = _run_generator(repo_root, ["--input", str(anim_path), "--output", str(out_pack)])
    assert res.returncode == 2
    assert "animated_image" in res.stderr


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_05_symlink_input_and_no_overwrite_guard(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L2-05：拒绝符号链接输入并在未指定 --overwrite 时拒绝覆写已有文件。"""
    real_png = _create_safe_png(tmp_path / "real.png")
    link_png = tmp_path / "link.png"
    link_png.symlink_to(real_png)
    out_pack = tmp_path / "out.bbpix"

    sym_res = _run_generator(repo_root, ["--input", str(link_png), "--output", str(out_pack)])
    assert sym_res.returncode == 2
    assert "input_not_regular_file" in sym_res.stderr

    ok_res = _run_generator(repo_root, ["--input", str(real_png), "--output", str(out_pack)])
    assert ok_res.returncode == 0
    no_ow = _run_generator(repo_root, ["--input", str(real_png), "--output", str(out_pack)])
    assert no_ow.returncode == 2


@pytest.mark.tier2
@pytest.mark.firmware_web
def test_tc_f30_l2_06_remove_white_background_and_trailing_bytes_rejected(
    repo_root: Path,
    tmp_path: Path,
) -> None:
    """TC-F30-L2-06：验证边缘白底抠除有效且尾部附加多余字节的非法包被拦截。"""
    assets_dir = str(repo_root / "firmware" / "assets")
    if assets_dir not in sys.path:
        sys.path.insert(0, assets_dir)
    import pixel_pack  # type: ignore[import-not-found]

    white_bg_png = _create_safe_png(tmp_path / "white_bg.png", bg=(255, 255, 255, 255))
    out_pack = tmp_path / "cutout.bbpix"
    res = _run_generator(
        repo_root,
        [
            "--input",
            str(white_bg_png),
            "--output",
            str(out_pack),
            "--remove-white-background",
        ],
    )
    assert res.returncode == 0, res.stderr
    decoded = pixel_pack.decode_pack(out_pack.read_bytes())
    try:
        # 四角像素应被抠除为完全透明
        assert decoded.getpixel((0, 0))[3] == 0
        assert decoded.getpixel((63, 63))[3] == 0
    finally:
        decoded.close()

    trailing_pack = build_bbpix01_pack(trailing_bytes=b"\x00\x01")
    with pytest.raises(pixel_pack.AvatarError):
        pixel_pack.validate_pack(trailing_pack)
