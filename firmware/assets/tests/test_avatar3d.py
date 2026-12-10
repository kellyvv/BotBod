# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 原创 3D 动画包（BBHD01 / BBAV01 / MAV）、纯自主比特流校验与非 GPL 编码器单测。"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

sys.dont_write_bytecode = True

ASSETS_DIR = Path(__file__).resolve().parent.parent
AVATAR3D_DIR = ASSETS_DIR / "avatar3d"
DIST_DIR = ASSETS_DIR / "dist"
REPO_ROOT = ASSETS_DIR.parent.parent

if str(AVATAR3D_DIR) not in sys.path:
    sys.path.insert(0, str(AVATAR3D_DIR))

from pack_bbhd import (  # noqa: E402
    _DECODE_CB_TYPE,
    _FREE_CB_TYPE,
    BBHD_CODEC_JPEG,
    BBHD_CODEC_WEBP,
    BBHD_HEADER_BYTES,
    STATE_SPECS,
    BbhdValidationError,
    _check_frame_metrics,
    _compile_engine_shared_lib,
    _CTypesEngine,
    _CTypesPack,
    _CTypesPose,
    _CTypesSurface,
    _rgb565_buf_to_image,
    _rgb888_to_rgb565_bytes,
    build_bbhd_pack_bytes,
    build_starling_layers,
    resolve_bbhd_engine_paths,
    validate_bbhd_pack_bytes,
)
from pack_mav import (  # noqa: E402
    ALLOWED_NON_GPL_ENCODERS,
    build_bitrate_ladder,
    build_mav_pack_bytes,
    build_quality_ladder,
    default_display_name_for_pack,
    detect_non_gpl_encoder,
    resolve_ffmpeg,
    split_and_normalize_access_units,
)
from validate_mav import (  # noqa: E402
    CLIP_STRUCT,
    FRAME_STRUCT,
    HEADER_STRUCT,
    MAX_PACK_BYTES,
    MavValidationError,
    validate_mav_bytes,
    validate_mav_file,
    verify_mav_bitstream,
)
from validate_mav import main as validate_mav_main  # noqa: E402


def _recompute_mav_crcs(buf: bytearray) -> bytes:
    """重新计算载荷 CRC32 与头部 CRC32（不修改单个剪辑/帧内部校验）。"""
    struct.pack_into("<I", buf, 24, zlib.crc32(buf[64:]) & 0xFFFFFFFF)
    struct.pack_into("<I", buf, 60, zlib.crc32(buf[:60]) & 0xFFFFFFFF)
    return bytes(buf)


def _extract_clip0_units(mav_bytes: bytes, limit: int = 3) -> list[bytes]:
    """从合法动画包中提取第 0 个剪辑（idle）的前若干帧访问单元用于格式往返测试。"""
    offset = HEADER_STRUCT.size
    _kind, _flags, frames, _cbytes, _ccrc = CLIP_STRUCT.unpack_from(mav_bytes, offset)
    offset += CLIP_STRUCT.size
    units: list[bytes] = []
    for _ in range(min(frames, limit)):
        au_len, _au_crc = FRAME_STRUCT.unpack_from(mav_bytes, offset)
        offset += FRAME_STRUCT.size
        units.append(mav_bytes[offset : offset + au_len])
        offset += au_len
    return units


def test_bod_capsule_3d_artifacts_present_and_no_symlinks() -> None:
    """核验 3D 角色胶囊灵体 Bod 全部实体交付产物齐备且零符号链接。"""
    expected = (
        DIST_DIR / "bod_capsule_3d.mav",
        DIST_DIR / "bod_capsule_3d_preview.mp4",
        DIST_DIR / "bod_capsule_3d_preview.gif",
        DIST_DIR / "bod_capsule_3d_contact_sheet.png",
        DIST_DIR / "bod_capsule_3d_manifest.json",
    )
    for fp in expected:
        assert fp.is_file(), f"缺少 3D 交付资产: {fp}"
        assert not fp.is_symlink(), f"禁止出现符号链接: {fp}"
        assert fp.stat().st_size > 0

    manifest = json.loads((DIST_DIR / "bod_capsule_3d_manifest.json").read_text(encoding="utf-8"))
    assert manifest["license"] == "Apache-2.0"
    assert manifest["pack_id"] == "bod-capsule"
    assert manifest["encoder_backend"] in ALLOWED_NON_GPL_ENCODERS
    assert manifest["stream_verified"]["stream_ok"] is True

    raw_mav = (DIST_DIR / "bod_capsule_3d.mav").read_bytes()
    assert 800_000 <= len(raw_mav) <= 920_000, (
        f"V2 动画包应吃满 800-920 KB 红利区间，实际 {len(raw_mav)} B"
    )
    assert len(raw_mav) <= MAX_PACK_BYTES
    assert manifest["mav"]["pack_sha256"] == hashlib.sha256(raw_mav).hexdigest()

    meta = validate_mav_bytes(raw_mav)
    assert meta["format"] == "MAVPK01"
    assert meta["width"] == 240
    assert meta["height"] == 240
    assert meta["fps"] == 20
    assert meta["clip_count"] == 6
    assert meta["coverage"] == 63
    assert meta["total_frames"] == 296
    assert meta["total_duration_ms"] == 14800
    assert meta["max_frame_bytes"] <= 32768
    assert meta["clips"][0]["name"] == "idle" and meta["clips"][0]["loop"] is True
    assert meta["clips"][4]["name"] == "waiting_for_subagents" and meta["clips"][4]["loop"] is True
    assert meta["clips"][5]["name"] == "milestone_level_up" and meta["clips"][5]["loop"] is False


def test_bod_capsule_3d_bitstream_integrity_and_cli(capsys: pytest.CaptureFixture[str]) -> None:
    """使用纯 Python 自主校验器核验 Bod 全部 296 帧 NAL 分帧、SPS 尺寸与循环游标复位。"""
    mav_path = DIST_DIR / "bod_capsule_3d.mav"
    stream_res = verify_mav_bitstream(mav_path)
    assert stream_res["stream_ok"] is True
    assert stream_res["verified_frames"] == 296
    assert stream_res["loop_passes_verified"] == 5
    assert stream_res["width"] == 240
    assert stream_res["height"] == 240
    assert stream_res["fps"] == 20
    assert stream_res["coverage"] == 63
    assert stream_res["total_duration_ms"] == 14800
    assert stream_res["max_ref_frames"] <= 1
    assert stream_res["sps_profiles"] == [66]

    rc = validate_mav_main([str(mav_path), "--verify-stream"])
    captured = capsys.readouterr()
    assert rc == 0
    report = json.loads(captured.out)
    assert report["passed"] is True
    assert report["results"][0]["stream_verified"]["verified_frames"] == 296
    assert report["results"][0]["stream_verified"]["loop_passes_verified"] == 5


def test_bbav01_autonomous_format_roundtrip_and_sps_mismatch() -> None:
    """验证自主 BBAV01 容器头打包、往返解析以及 SPS 分辨率失配拦截。"""
    raw_mav = (DIST_DIR / "bod_capsule_3d.mav").read_bytes()
    idle_units = _extract_clip0_units(raw_mav, limit=4)
    source = hashlib.sha256(b"botbod-bbav01-unit-test").digest()

    bbav_pack = build_mav_pack_bytes(
        source=source,
        clips={"idle": idle_units},
        edge=240,
        fps=20,
        container_format="bbav01",
    )
    assert bbav_pack[:8] == b"BBAV01\x00\x00"

    meta = validate_mav_bytes(bbav_pack, expected_source=source)
    assert meta["format"] == "BBAV01"
    assert meta["width"] == 240
    assert meta["height"] == 240
    assert meta["total_frames"] == len(idle_units)
    assert meta["total_duration_ms"] == int(round(len(idle_units) * 1000.0 / 20.0))

    stream_res = verify_mav_bitstream(bbav_pack)
    assert stream_res["stream_ok"] is True
    assert stream_res["format"] == "BBAV01"
    assert stream_res["verified_frames"] == len(idle_units)
    assert stream_res["loop_passes_verified"] == 1

    # 反例：篡改头部声明分辨率为 256x256（合法 16 倍数但与 SPS 240x240 冲突）必须拒收
    bad_dim_pack = bytearray(bbav_pack)
    struct.pack_into("<HH", bad_dim_pack, 12, 256, 256)
    with pytest.raises(MavValidationError) as exc_sps:
        verify_mav_bitstream(_recompute_mav_crcs(bad_dim_pack))
    assert exc_sps.value.code == "sps_dimensions_mismatch"


def test_mav_validator_negative_edge_cases(tmp_path: Path) -> None:
    """全面反例测试：魔数、总长、四重 CRC32、IDLE 非循环、分辨率、帧率、AUD 前缀与符号链接。"""
    valid = (DIST_DIR / "bod_capsule_3d.mav").read_bytes()

    # 1. 截断过短与超 1 MiB 拒收
    with pytest.raises(MavValidationError) as exc_short:
        validate_mav_bytes(valid[:63])
    assert exc_short.value.code == "invalid_pack_size"

    with pytest.raises(MavValidationError) as exc_big:
        validate_mav_bytes(b"\x00" * (MAX_PACK_BYTES + 1))
    assert exc_big.value.code == "invalid_pack_size"

    # 2. 魔数破坏
    bad_magic = bytearray(valid)
    bad_magic[0] = ord("X")
    with pytest.raises(MavValidationError) as exc_magic:
        validate_mav_bytes(bytes(bad_magic))
    assert exc_magic.value.code == "invalid_magic"

    # 3. 头部声明长度失配
    with pytest.raises(MavValidationError) as exc_sz:
        validate_mav_bytes(valid + b"\x00")
    assert exc_sz.value.code == "invalid_declared_size"

    # 4. 头部 CRC32 翻转与载荷 CRC32 翻转
    bad_hcrc = bytearray(valid)
    bad_hcrc[60] ^= 0xFF
    with pytest.raises(MavValidationError) as exc_hcrc:
        validate_mav_bytes(bytes(bad_hcrc))
    assert exc_hcrc.value.code == "invalid_header_crc"

    bad_pcrc = bytearray(valid)
    bad_pcrc[24] ^= 0x01
    struct.pack_into("<I", bad_pcrc, 60, zlib.crc32(bad_pcrc[:60]) & 0xFFFFFFFF)
    with pytest.raises(MavValidationError) as exc_pcrc:
        validate_mav_bytes(bytes(bad_pcrc))
    assert exc_pcrc.value.code == "invalid_payload_crc"

    # 5. 非法分辨率（非 16 倍数）与非法帧率（25 fps）
    bad_dim = bytearray(valid)
    struct.pack_into("<H", bad_dim, 12, 230)
    with pytest.raises(MavValidationError) as exc_dim:
        validate_mav_bytes(_recompute_mav_crcs(bad_dim))
    assert exc_dim.value.code == "invalid_dimensions"

    bad_fps = bytearray(valid)
    struct.pack_into("<H", bad_fps, 16, 25)
    with pytest.raises(MavValidationError) as exc_fps:
        validate_mav_bytes(_recompute_mav_crcs(bad_fps))
    assert exc_fps.value.code == "invalid_fps"

    # 6. IDLE 剪辑 flags=0（必须循环）
    bad_idle_loop = bytearray(valid)
    struct.pack_into("<H", bad_idle_loop, 66, 0)
    with pytest.raises(MavValidationError) as exc_loop:
        validate_mav_bytes(_recompute_mav_crcs(bad_idle_loop))
    assert exc_loop.value.code == "idle_must_loop"

    # 7. 剪辑 CRC32 破坏
    bad_clip_crc = bytearray(valid)
    bad_clip_crc[76] ^= 0x01
    with pytest.raises(MavValidationError) as exc_ccrc:
        validate_mav_bytes(_recompute_mav_crcs(bad_clip_crc))
    assert exc_ccrc.value.code == "invalid_clip_crc"

    # 8. 单帧 CRC32 破坏（重算剪辑与载荷/头 CRC 使检查直达帧级 CRC）
    bad_frame_crc = bytearray(valid)
    clip0_bytes = struct.unpack_from("<I", bad_frame_crc, 72)[0]
    bad_frame_crc[88] ^= 0x01  # 第 0 帧首字节偏移 = 64 + 16 + 8
    struct.pack_into(
        "<I",
        bad_frame_crc,
        76,
        zlib.crc32(bad_frame_crc[80 : 80 + clip0_bytes]) & 0xFFFFFFFF,
    )
    with pytest.raises(MavValidationError) as exc_fcrc:
        validate_mav_bytes(_recompute_mav_crcs(bad_frame_crc))
    assert exc_fcrc.value.code == "invalid_frame_crc"

    # 9. source 指纹失配
    with pytest.raises(MavValidationError) as exc_src:
        validate_mav_bytes(valid, expected_source=b"\x00" * 32)
    assert exc_src.value.code == "source_mismatch"

    # 10. 符号链接输入被文件级校验拦截
    sym_mav = tmp_path / "link.mav"
    os.symlink(DIST_DIR / "bod_capsule_3d.mav", sym_mav)
    with pytest.raises(MavValidationError) as exc_sym:
        validate_mav_file(sym_mav)
    assert exc_sym.value.code == "symlink_not_allowed"

    # 11. 缺少 AUD 的裸流必须拒绝
    with pytest.raises(MavValidationError) as exc_aud:
        split_and_normalize_access_units(b"\x00\x00\x00\x01\x67\x42\x00\x1e")
    assert exc_aud.value.code == "missing_aud_prefix"


def test_non_gpl_encoder_whitelist_guard_and_compliance() -> None:
    """验证打包工具仅允许非 GPL 编码后端、降码率阶梯单调递减，且全仓合规零违规。"""
    # 1. 非白名单编码器在调用 ffmpeg 之前即被硬拦截（任何环境必测）
    with pytest.raises(ValueError):
        detect_non_gpl_encoder("ffmpeg", preferred="mpeg4")
    with pytest.raises(ValueError):
        detect_non_gpl_encoder("ffmpeg", preferred="h263")

    # 2. 降码率重试阶梯对高/中/低目标码率均必须严格单调递减，非法码率硬拒绝
    for target in (500, 450, 260, 150, 120, 64):
        ladder = build_bitrate_ladder(target)
        assert ladder[0] == target
        assert all(a > b for a, b in zip(ladder, ladder[1:], strict=False)), ladder
        assert ladder[-1] >= 64
    for bad_br in (0, -100, 32, 5000):
        with pytest.raises(ValueError):
            build_bitrate_ladder(bad_br)

    # 2b. VideoToolbox 恒定画质重试阶梯严格单调递减，非法档位硬拒绝
    for target_q in (80, 76, 60, 32, 30):
        qladder = build_quality_ladder(target_q)
        assert qladder[0] == target_q
        assert all(a > b for a, b in zip(qladder, qladder[1:], strict=False)), qladder
        assert qladder[-1] >= 30
    for bad_q in (0, 29, 96, 100):
        with pytest.raises(ValueError):
            build_quality_ladder(bad_q)

    # 3. 本机存在带非 GPL 编码器的 ffmpeg 时实测自动探测返回白名单成员
    try:
        ffmpeg_bin = resolve_ffmpeg()
        selected = detect_non_gpl_encoder(ffmpeg_bin, preferred="auto")
    except RuntimeError:
        selected = None
    if selected is not None:
        assert selected in ALLOWED_NON_GPL_ENCODERS

    # 4. 多角色默认展示名推导（绝不硬编码为单角色）
    assert default_display_name_for_pack("starling-fluff") == "Starling Fluff HD"
    assert default_display_name_for_pack("bod-capsule") == "Bod Capsule 3D"
    assert default_display_name_for_pack("loomy-cloud") == "Loomy Cloud 3D"
    assert default_display_name_for_pack("pip_owl") == "Pip Owl 3D"

    # 5. 核对全仓五项合规门控零违规
    comp = subprocess.run(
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
    assert comp.returncode == 0, comp.stdout + comp.stderr
    payload = json.loads(comp.stdout)
    assert payload["passed"] is True
    assert payload["violations"] == []


def test_starling_fluff_hd_artifacts_bitstream_and_mavpk02_edges() -> None:
    """核验方向 2 超清包 Starling (320x320 MAVPK02) 全量资产、纯 Python 比特流校验与边界。"""
    expected = (
        DIST_DIR / "starling_fluff_hd.mav",
        DIST_DIR / "starling_fluff_hd_preview.mp4",
        DIST_DIR / "starling_fluff_hd_preview.gif",
        DIST_DIR / "starling_fluff_hd_contact_sheet.png",
        DIST_DIR / "starling_fluff_hd_manifest.json",
    )
    for fp in expected:
        assert fp.is_file(), f"缺少 Starling 超清交付资产: {fp}"
        assert not fp.is_symlink(), f"禁止出现符号链接: {fp}"
        assert fp.stat().st_size > 0

    # 校验 12 张实体超清锚点原图完整且零符号链接
    starling_src = ASSETS_DIR / "src" / "starling"
    for name in (
        "master",
        "smile_deep",
        "blink_half",
        "blink",
        "waking",
        "waking_mid",
        "working_left",
        "working_right",
        "speak_oh",
        "speak_ah",
        "approval",
        "celebrate",
    ):
        anchor = starling_src / f"{name}.jpg"
        assert anchor.is_file() and not anchor.is_symlink()

    manifest = json.loads(
        (DIST_DIR / "starling_fluff_hd_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["license"] == "Apache-2.0"
    assert manifest["pack_id"] == "starling-fluff"
    assert manifest["display_name"] == "Starling Fluff HD"
    assert manifest["encoder_backend"] in ALLOWED_NON_GPL_ENCODERS
    assert manifest["stream_verified"]["stream_ok"] is True

    raw_mav = (DIST_DIR / "starling_fluff_hd.mav").read_bytes()
    assert 450_000 <= len(raw_mav) <= 680_000, (
        f"Starling 超清包须兼顾画质红利与双包 4 MiB 应用分区预算，实际 {len(raw_mav)} B"
    )
    assert len(raw_mav) <= MAX_PACK_BYTES
    assert manifest["mav"]["pack_sha256"] == hashlib.sha256(raw_mav).hexdigest()

    meta = validate_mav_bytes(raw_mav)
    assert meta["format"] == "MAVPK02"
    assert meta["width"] == 320
    assert meta["height"] == 320
    assert meta["fps"] == 16
    assert meta["clip_count"] == 6
    assert meta["coverage"] == 63
    assert meta["total_frames"] == 164
    assert meta["total_duration_ms"] == 10250
    assert meta["max_frame_bytes"] <= 49152
    # 防首帧 IDR 过压糊化与循环呼吸闪烁回归：每剪辑首帧 IDR 须分配充足码流（>= 9 KiB）
    for clip_entry in meta["clips"]:
        assert clip_entry["max_frame_bytes"] >= 9_000, (
            f"剪辑 {clip_entry['name']} 首帧 IDR 过小 ({clip_entry['max_frame_bytes']} B)，"
            "存在循环接缝首帧糊化风险"
        )
    assert meta["clips"][0]["name"] == "idle" and meta["clips"][0]["loop"] is True
    assert meta["clips"][4]["name"] == "waiting_for_subagents" and meta["clips"][4]["loop"] is True
    assert meta["clips"][5]["name"] == "milestone_level_up" and meta["clips"][5]["loop"] is False

    # MAVPK02 协议边界反例：宽度超过 384 拒收；伪装为 MAVPK01 且宽 320 拒收
    over_v2 = bytearray(raw_mav)
    struct.pack_into("<H", over_v2, 12, 400)
    with pytest.raises(MavValidationError) as exc_v2:
        validate_mav_bytes(_recompute_mav_crcs(over_v2))
    assert exc_v2.value.code == "invalid_dimensions"

    downgraded_v1 = bytearray(raw_mav)
    downgraded_v1[0:8] = b"MAVPK01\x00"
    with pytest.raises(MavValidationError) as exc_v1:
        validate_mav_bytes(_recompute_mav_crcs(downgraded_v1))
    assert exc_v1.value.code == "invalid_dimensions"

    # 纯 Python 深度比特流解析校验全部 164 帧、SPS 320x320 与 5 路循环复位
    stream_res = verify_mav_bitstream(DIST_DIR / "starling_fluff_hd.mav")
    assert stream_res["stream_ok"] is True
    assert stream_res["verified_frames"] == 164
    assert stream_res["loop_passes_verified"] == 5
    assert stream_res["width"] == 320
    assert stream_res["height"] == 320
    assert stream_res["fps"] == 16
    assert stream_res["coverage"] == 63
    assert stream_res["max_ref_frames"] <= 1


def test_bbhd_engine_path_resolves_autonomous_esp32(tmp_path: Path) -> None:
    """验证 BBHD01 引擎路径解析严格指向纯自主 firmware/botbod-esp32 组件目录。"""
    resolved_src, resolved_inc = resolve_bbhd_engine_paths(REPO_ROOT)
    assert resolved_src.is_file()
    assert resolved_inc.is_dir()
    assert "botbod-esp32" in resolved_src.parts

    fake_repo = tmp_path / "repo"
    new_src = (
        fake_repo
        / "firmware"
        / "botbod-esp32"
        / "components"
        / "botbod_bbhd"
        / "src"
        / "botbod_bbhd_engine.c"
    )
    new_inc = fake_repo / "firmware" / "botbod-esp32" / "components" / "botbod_bbhd" / "include"
    new_src.parent.mkdir(parents=True, exist_ok=True)
    new_inc.mkdir(parents=True, exist_ok=True)
    new_src.write_text("/* new autonomous */\n", encoding="utf-8")
    src_new, inc_new = resolve_bbhd_engine_paths(fake_repo)
    assert src_new == new_src
    assert inc_new == new_inc


def test_starling_fluff_466_bbhd_artifacts_and_negative_edges() -> None:
    """核验 466x466@30fps 点对点视网膜 BBHD01 旗舰包全量资产、零接缝指标与反例拒签。"""
    expected = (
        DIST_DIR / "starling_fluff_466.bbhd",
        DIST_DIR / "starling_fluff_466_preview.mp4",
        DIST_DIR / "starling_fluff_466_preview.gif",
        DIST_DIR / "starling_fluff_466_contact_sheet.png",
        DIST_DIR / "starling_fluff_466_manifest.json",
    )
    for fp in expected:
        assert fp.is_file(), f"缺少 Starling 466p BBHD01 交付资产: {fp}"
        assert not fp.is_symlink(), f"禁止出现符号链接: {fp}"
        assert fp.stat().st_size > 0

    raw_bbhd = (DIST_DIR / "starling_fluff_466.bbhd").read_bytes()
    assert 120_000 <= len(raw_bbhd) <= 350_000, (
        f"BBHD01 466p 13 层包应极度紧凑（<350 KB），实际 {len(raw_bbhd)} B"
    )

    meta = validate_bbhd_pack_bytes(raw_bbhd)
    assert meta["width"] == 466
    assert meta["height"] == 466
    assert meta["fps"] == 30
    assert meta["layer_count"] == 13
    assert meta["coverage"] == 63

    manifest = json.loads(
        (DIST_DIR / "starling_fluff_466_manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["format"] == "BBHD01"
    assert manifest["pack_id"] == "starling-fluff"
    assert manifest["width"] == 466
    assert manifest["height"] == 466
    assert manifest["fps"] == 30
    assert manifest["layer_count"] == 13
    assert manifest["pack_sha256"] == hashlib.sha256(raw_bbhd).hexdigest()
    assert manifest["psram_total_bytes"] < 4 * 1024 * 1024
    # 全部局部热区四边与对应基准底图色差严格小于 1.0（绝对零接缝门控）
    assert len(manifest["seam_border_diff"]) == 11
    for layer_name, diff_val in manifest["seam_border_diff"].items():
        assert diff_val < 1.0, f"局部热区 {layer_name} 边界色差超标: {diff_val}"

    prev = manifest["preview"]
    assert prev["preview_fps"] == 30
    assert prev["total_preview_frames"] == 438
    assert prev["max_corner_luma"] <= 16
    assert prev["max_outer_ring_luma"] <= 24
    assert prev["min_center_luma"] >= 100.0

    # 反例矩阵：魔数、总长、头部 CRC、载荷 CRC、图层 CRC 与矩形越界必须全部拒签
    bad_magic = bytearray(raw_bbhd)
    bad_magic[0] = ord("X")
    with pytest.raises(BbhdValidationError) as exc_m:
        validate_bbhd_pack_bytes(bytes(bad_magic))
    assert exc_m.value.reason == "bad_magic"

    with pytest.raises(BbhdValidationError) as exc_sz:
        validate_bbhd_pack_bytes(raw_bbhd + b"\x00")
    assert exc_sz.value.reason == "size_mismatch"

    bad_hcrc = bytearray(raw_bbhd)
    bad_hcrc[60] ^= 0xFF
    with pytest.raises(BbhdValidationError) as exc_h:
        validate_bbhd_pack_bytes(bytes(bad_hcrc))
    assert exc_h.value.reason == "header_crc_mismatch"

    bad_pcrc = bytearray(raw_bbhd)
    bad_pcrc[-1] ^= 0x01
    with pytest.raises(BbhdValidationError) as exc_p:
        validate_bbhd_pack_bytes(bytes(bad_pcrc))
    assert exc_p.value.reason == "payload_crc_mismatch"

    # 篡改首层 WebP 数据并重算总载荷/头 CRC，验证单层 CRC 门控
    bad_lcrc = bytearray(raw_bbhd)
    bad_lcrc[BBHD_HEADER_BYTES + 24 + 16] ^= 0x01
    struct.pack_into("<I", bad_lcrc, 24, zlib.crc32(bad_lcrc[BBHD_HEADER_BYTES:]) & 0xFFFFFFFF)
    struct.pack_into("<I", bad_lcrc, 60, zlib.crc32(bad_lcrc[:60]) & 0xFFFFFFFF)
    with pytest.raises(BbhdValidationError) as exc_l:
        validate_bbhd_pack_bytes(bytes(bad_lcrc))
    assert exc_l.value.reason == "layer_crc_mismatch"

    # 篡改首层宽度为 467（越界）并重算总 CRC，验证边界校验
    bad_oob = bytearray(raw_bbhd)
    struct.pack_into("<H", bad_oob, BBHD_HEADER_BYTES + 8, 467)
    struct.pack_into("<I", bad_oob, 24, zlib.crc32(bad_oob[BBHD_HEADER_BYTES:]) & 0xFFFFFFFF)
    struct.pack_into("<I", bad_oob, 60, zlib.crc32(bad_oob[:60]) & 0xFFFFFFFF)
    with pytest.raises(BbhdValidationError) as exc_o:
        validate_bbhd_pack_bytes(bytes(bad_oob))
    assert exc_o.value.reason == "layer_oob"


def test_starling_fluff_466_jpg_bbhd_reproducible_and_validation(tmp_path: Path) -> None:
    """核验固件内嵌 4:2:0 Baseline JPEG 版 BBHD01 资产可确定性复现、三重 CRC32 与反例拒签。"""
    import ctypes
    import io

    from PIL import Image

    jpg_path = DIST_DIR / "starling_fluff_466_jpg.bbhd"
    assert jpg_path.is_file(), f"缺少 JPEG 版 BBHD01 固件资产: {jpg_path}"
    assert not jpg_path.is_symlink(), f"禁止出现符号链接: {jpg_path}"

    raw_jpg_bbhd = jpg_path.read_bytes()
    assert 120_000 <= len(raw_jpg_bbhd) <= 350_000, (
        f"4:2:0 Baseline JPEG 版 BBHD01 体积应在合理预算内，实际 {len(raw_jpg_bbhd)} B"
    )

    # 1. 全量解析与三重 IEEE CRC32 + 4:2:0 Baseline JPEG (0xFFD8..0xFFD9) 校验
    meta = validate_bbhd_pack_bytes(raw_jpg_bbhd, expected_codec=BBHD_CODEC_JPEG)
    assert meta["codec"] == BBHD_CODEC_JPEG
    assert meta["width"] == 466
    assert meta["height"] == 466
    assert meta["fps"] == 30
    assert meta["layer_count"] == 13
    assert meta["coverage"] == 63
    for layer in meta["layers"]:
        chunk = raw_jpg_bbhd[layer["webp_offset"] : layer["webp_offset"] + layer["webp_bytes"]]
        assert chunk[:2] == b"\xff\xd8" and chunk[-2:] == b"\xff\xd9"
        assert layer["codec"] == BBHD_CODEC_JPEG

    # 期望编码为 WebP 时必须显式拒绝 JPEG 包
    with pytest.raises(BbhdValidationError) as exc_cm:
        validate_bbhd_pack_bytes(raw_jpg_bbhd, expected_codec=BBHD_CODEC_WEBP)
    assert exc_cm.value.reason == "codec_mismatch"

    # 2. 确定性复现检验：由 pack_bbhd.py 现跑重算与仓库二进制 SHA-256 逐字节一致
    rebuilt_layers, seam_metrics = build_starling_layers(
        ASSETS_DIR / "src" / "starling",
        edge=466,
        base_quality=92,
        patch_quality=94,
        codec=BBHD_CODEC_JPEG,
    )
    assert len(seam_metrics) == 11
    rebuilt_bytes = build_bbhd_pack_bytes(
        pack_id="starling-fluff", layers=rebuilt_layers, edge=466, fps=30, coverage=0x3F
    )
    assert hashlib.sha256(rebuilt_bytes).hexdigest() == hashlib.sha256(raw_jpg_bbhd).hexdigest()

    # 3. 三重 CRC32 破坏与 JPEG 格式反例矩阵
    bad_hcrc = bytearray(raw_jpg_bbhd)
    bad_hcrc[60] ^= 0xAA
    with pytest.raises(BbhdValidationError) as exc_h:
        validate_bbhd_pack_bytes(bytes(bad_hcrc))
    assert exc_h.value.reason == "header_crc_mismatch"

    bad_pcrc = bytearray(raw_jpg_bbhd)
    bad_pcrc[-3] ^= 0x01
    with pytest.raises(BbhdValidationError) as exc_p:
        validate_bbhd_pack_bytes(bytes(bad_pcrc))
    assert exc_p.value.reason == "payload_crc_mismatch"

    # 单层载荷比特翻转但重算外层 CRC，验证图层级 CRC32 拦截
    bad_lcrc = bytearray(raw_jpg_bbhd)
    bad_lcrc[BBHD_HEADER_BYTES + 24 + 20] ^= 0x01
    struct.pack_into("<I", bad_lcrc, 24, zlib.crc32(bad_lcrc[BBHD_HEADER_BYTES:]) & 0xFFFFFFFF)
    struct.pack_into("<I", bad_lcrc, 60, zlib.crc32(bad_lcrc[:60]) & 0xFFFFFFFF)
    with pytest.raises(BbhdValidationError) as exc_l:
        validate_bbhd_pack_bytes(bytes(bad_lcrc))
    assert exc_l.value.reason == "layer_crc_mismatch"

    # 破坏 JPEG EOI 尾标（0xFFD9）并重算全部三重 CRC，验证编码魔数校验拦截
    bad_eoi = bytearray(raw_jpg_bbhd)
    l0 = meta["layers"][0]
    eoi_pos = l0["webp_offset"] + l0["webp_bytes"] - 1
    bad_eoi[eoi_pos] ^= 0x01
    l0_chunk = bad_eoi[l0["webp_offset"] : l0["webp_offset"] + l0["webp_bytes"]]
    struct.pack_into("<I", bad_eoi, BBHD_HEADER_BYTES + 16, zlib.crc32(l0_chunk) & 0xFFFFFFFF)
    struct.pack_into("<I", bad_eoi, 24, zlib.crc32(bad_eoi[BBHD_HEADER_BYTES:]) & 0xFFFFFFFF)
    struct.pack_into("<I", bad_eoi, 60, zlib.crc32(bad_eoi[:60]) & 0xFFFFFFFF)
    with pytest.raises(BbhdValidationError) as exc_eoi:
        validate_bbhd_pack_bytes(bytes(bad_eoi))
    assert exc_eoi.value.reason == "layer_unsupported_codec"

    # 反例：渐进式 JPEG（SOF2）与 4:4:4 JPEG 均必须拒绝
    sample_img = Image.new("RGB", (32, 32), (18, 92, 168))
    prog_buf = io.BytesIO()
    sample_img.save(prog_buf, format="JPEG", quality=85, subsampling="4:2:0", progressive=True)
    with pytest.raises(BbhdValidationError) as exc_prog:
        build_bbhd_pack_bytes(
            pack_id="bad-prog",
            layers=[
                {
                    "layer_id": 0,
                    "flags": 1,
                    "x": 0,
                    "y": 0,
                    "w": 32,
                    "h": 32,
                    "payload": prog_buf.getvalue(),
                }
            ],
            edge=32,
            fps=30,
        )
    assert exc_prog.value.reason == "jpeg_not_baseline"

    s444_buf = io.BytesIO()
    sample_img.save(s444_buf, format="JPEG", quality=92, subsampling="4:4:4", progressive=False)
    with pytest.raises(BbhdValidationError) as exc_444:
        build_bbhd_pack_bytes(
            pack_id="bad-444",
            layers=[
                {
                    "layer_id": 0,
                    "flags": 1,
                    "x": 0,
                    "y": 0,
                    "w": 32,
                    "h": 32,
                    "payload": s444_buf.getvalue(),
                }
            ],
            edge=32,
            fps=30,
        )
    assert exc_444.value.reason == "jpeg_not_420"

    # 反例：同一容器混装 WebP 与 JPEG 图层必须拒绝
    jpg420_buf = io.BytesIO()
    sample_img.save(jpg420_buf, format="JPEG", quality=90, subsampling="4:2:0", progressive=False)
    webp_buf = io.BytesIO()
    sample_img.save(webp_buf, format="WEBP", quality=90)
    with pytest.raises(BbhdValidationError) as exc_mix:
        build_bbhd_pack_bytes(
            pack_id="bad-mixed",
            layers=[
                {
                    "layer_id": 0,
                    "flags": 1,
                    "x": 0,
                    "y": 0,
                    "w": 32,
                    "h": 32,
                    "payload": jpg420_buf.getvalue(),
                },
                {
                    "layer_id": 1,
                    "flags": 1,
                    "x": 0,
                    "y": 0,
                    "w": 32,
                    "h": 32,
                    "payload": webp_buf.getvalue(),
                },
            ],
            edge=32,
            fps=30,
        )
    assert exc_mix.value.reason == "mixed_layer_codecs"

    # 4. 同源 C11 引擎真实解码 13 层 4:2:0 Baseline JPEG 并渲染 6 态关键帧，校验圆屏纯黑门控与零泄漏
    lib_path = _compile_engine_shared_lib(tmp_path / "bbhd_jpg_eng")
    lib = ctypes.CDLL(str(lib_path))
    lib.botbod_bbhd_parse_pack.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(_CTypesPack),
    ]
    lib.botbod_bbhd_parse_pack.restype = ctypes.c_bool
    lib.botbod_bbhd_engine_load.argtypes = [
        ctypes.POINTER(_CTypesEngine),
        ctypes.POINTER(_CTypesPack),
        _DECODE_CB_TYPE,
        _FREE_CB_TYPE,
        ctypes.c_void_p,
    ]
    lib.botbod_bbhd_engine_load.restype = ctypes.c_bool
    lib.botbod_bbhd_engine_unload.argtypes = [
        ctypes.POINTER(_CTypesEngine),
        _FREE_CB_TYPE,
        ctypes.c_void_p,
    ]
    lib.botbod_bbhd_engine_unload.restype = None
    lib.botbod_bbhd_surface_reset.argtypes = [
        ctypes.POINTER(_CTypesSurface),
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_uint16,
    ]
    lib.botbod_bbhd_surface_reset.restype = None
    lib.botbod_bbhd_engine_render_frame.argtypes = [
        ctypes.POINTER(_CTypesEngine),
        ctypes.POINTER(_CTypesSurface),
        ctypes.c_void_p,
        ctypes.POINTER(_CTypesPose),
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.botbod_bbhd_engine_render_frame.restype = ctypes.c_bool

    pack_buf = (ctypes.c_uint8 * len(raw_jpg_bbhd)).from_buffer_copy(raw_jpg_bbhd)
    parsed_c = _CTypesPack()
    assert lib.botbod_bbhd_parse_pack(
        ctypes.cast(pack_buf, ctypes.c_void_p), len(raw_jpg_bbhd), ctypes.byref(parsed_c)
    )
    held: dict[int, ctypes.Array[ctypes.c_uint8]] = {}

    def _dec_jpg(
        ptr: int, nbytes: int, exp_w: int, exp_h: int, out_ptr_ptr: object, _ctx: int
    ) -> bool:
        raw = ctypes.string_at(ptr, nbytes)
        with Image.open(io.BytesIO(raw)) as im:
            assert im.format == "JPEG"
            rgb = im.convert("RGB")
            if rgb.size != (exp_w, exp_h):
                return False
            rgb565 = _rgb888_to_rgb565_bytes(rgb.tobytes())
        arr = (ctypes.c_uint8 * len(rgb565)).from_buffer(rgb565)
        addr = ctypes.addressof(arr)
        held[addr] = arr
        out_ptr_ptr[0] = addr  # type: ignore[index]
        return True

    def _free_jpg(ptr: int, _ctx: int) -> None:
        held.pop(ptr, None)

    c_dec = _DECODE_CB_TYPE(_dec_jpg)
    c_free = _FREE_CB_TYPE(_free_jpg)
    eng = _CTypesEngine()
    surf = _CTypesSurface()
    assert lib.botbod_bbhd_engine_load(
        ctypes.byref(eng), ctypes.byref(parsed_c), c_dec, c_free, None
    )
    assert len(held) == 13
    try:
        lib.botbod_bbhd_surface_reset(ctypes.byref(surf), 466, 466, 30)
        fb = (ctypes.c_uint8 * (466 * 466 * 2))()
        fb_ptr = ctypes.addressof(fb)
        for state_id, _clip, _label, _nframes, kf_idx in STATE_SPECS:
            ms = int(round(kf_idx * (1000.0 / 30.0)))
            pose = _CTypesPose(
                state=state_id,
                time_ms=ms,
                state_ms=ms,
                audio_level=0.65 if state_id in (1, 3) else 0.0,
                speaking_live=(state_id == 3),
                happy=0.0,
            )
            off_y = ctypes.c_int(0)
            assert lib.botbod_bbhd_engine_render_frame(
                ctypes.byref(eng),
                ctypes.byref(surf),
                fb_ptr,
                ctypes.byref(pose),
                ctypes.byref(off_y),
            )
            img = _rgb565_buf_to_image(bytes(fb), 466, 466, offset_y=int(off_y.value))
            max_corner, max_ring, center_luma = _check_frame_metrics(img)
            assert max_corner <= 16, f"state={state_id} 四角漏光: {max_corner}"
            assert max_ring <= 24, f"state={state_id} 外环亮斑: {max_ring}"
            assert center_luma >= 100.0, f"state={state_id} 中心过暗: {center_luma}"
    finally:
        lib.botbod_bbhd_engine_unload(ctypes.byref(eng), c_free, None)
    assert held == {}, f"C11 引擎卸载后存在未释放 JPEG 层缓冲: {len(held)}"


def test_declarative_60fps_rigs_and_seven_avatars_complete() -> None:
    """校验 7 套新接入 60 FPS 角色的 char.json 声明式配置、锚点原画与扩展字段加载无误。"""
    import render_avatar_60fps

    expected_chars = (
        ("jelly", "jelly-blob", True, False),
        ("fox", "fox-plush", True, False),
        ("blackcat", "blackcat-vinyl", True, False),
        ("robot", "mech-robot", False, True),
        ("astro", "astro-buddy", False, False),
        ("crystal", "crystal-prism", True, False),
        ("philosopher", "sage-philosopher", False, False),
    )
    required_anchors = (
        "master",
        "head_clean",
        "smile_deep",
        "blink_half",
        "blink",
        "working_left",
        "working_right",
        "speak_oh",
        "speak_ah",
        "waking",
        "working",
        "approval",
        "celebrate",
    )
    for folder, exp_pack_id, exp_has_wings, exp_single_eye in expected_chars:
        char_dir = ASSETS_DIR / "src" / folder
        cfg_path = char_dir / "char.json"
        assert cfg_path.is_file(), f"缺少角色配置文件: {cfg_path}"
        rig = render_avatar_60fps.load_char_rig(cfg_path)
        assert rig.pack_id == exp_pack_id
        assert rig.dynamic_props is True
        assert rig.has_wings is exp_has_wings
        assert rig.single_eye is exp_single_eye
        assert isinstance(rig.props_config, dict)
        assert set(rig.props_config.keys()) >= {
            "waking_headset",
            "working_headphones",
            "working_laptop",
            "approval_shield",
            "celebrate_hat",
        }
        # 校验声明式安全行程参数生效且严守圆屏安全缩放，防顶部削帽与底部贴边
        assert 0.80 <= rig.content_scale <= 0.92, (
            f"{folder} 构图缩放超安全区间: {rig.content_scale}"
        )
        lp_out_dy = render_avatar_60fps._prop_motion_dy(rig, "working_laptop", "outro_dy", 0.105)
        hat_in_dy = render_avatar_60fps._prop_motion_dy(rig, "celebrate_hat", "intro_dy", -0.105)
        assert lp_out_dy <= 0.045
        assert hat_in_dy >= -0.070
        assert len(rig.clip_specs) == 7
        # 若本地已拉取 Release 原画底图包，则逐张强制核验 13 张锚点图完整且无符号链接
        if (char_dir / "master.png").exists():
            for stem in required_anchors:
                anchor = char_dir / f"{stem}.png"
                assert anchor.is_file() and not anchor.is_symlink(), f"缺少锚点图: {anchor}"

    # 回归核验已有原创角色 lumi 与 mochi 仍零回归兼容加载，且默认道具行程不变
    for legacy_folder, legacy_id in (("lumi", "lumi-axolotl"), ("mochi", "mochi-plush")):
        rig = render_avatar_60fps.load_char_rig(ASSETS_DIR / "src" / legacy_folder / "char.json")
        assert rig.pack_id == legacy_id
        assert rig.has_wings is True
        assert rig.single_eye is False
        assert rig.props_config is None
        legacy_dy = render_avatar_60fps._prop_motion_dy(rig, "working_laptop", "outro_dy", 0.105)
        assert legacy_dy == 0.105

