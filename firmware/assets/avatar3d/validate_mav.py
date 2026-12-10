#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 3D 动画包（BBAV01 / MAVPK01 / MAVPK02）纯 Python 自主离线校验器。

支持两层严格零外部依赖门控校验：
  1. 静态容器校验：检验自主魔数与兼容魔数（BBAV01 / MAVPK01 / MAVPK02）、总字节数、
     分辨率/帧率/时长边界、coverage 位掩码、四重 IEEE CRC32（头、载荷、剪辑、单帧）、
     AUD 4 字节起始码前缀、首帧 SPS/PPS/IDR 完整性以及 IDLE 循环标志。
  2. 纯 Python 比特流深度校验（--verify-stream）：不依赖任何外部 C 模块，直接解析全部
     剪辑与单帧 Annex-B NAL 结构及 H.264 SPS 指数哥伦布参数集，核验 SPS 编码宽高与头部
     声明精确一致、参考帧上限符合端侧低内存契约，并执行循环剪辑双轮游标复位核验。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import struct
import sys
import zlib
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
ASSETS_DIR = AVATAR3D_DIR.parent

BBAV_MAGIC = b"BBAV01\x00\x00"
MAV_MAGIC = b"MAVPK01\x00"
MAV_HD_MAGIC = b"MAVPK02\x00"

MAX_PACK_BYTES = 1024 * 1024
MAX_FRAME_BYTES = 32768
MAX_HD_FRAME_BYTES = 49152
MAX_EDGE_V1 = 240
MAX_EDGE_V2 = 384
MAX_CLIPS = 6
MAX_CLIP_FRAMES = 240
HEADER_STRUCT = struct.Struct("<8sIHHHHII32sI")
CLIP_STRUCT = struct.Struct("<HHIII")
FRAME_STRUCT = struct.Struct("<II")

CLIP_KINDS: tuple[str, ...] = (
    "idle",
    "waking",
    "working",
    "making_something",
    "waiting_for_subagents",
    "milestone_level_up",
)

DEFAULT_MAV_FILES: tuple[Path, ...] = (
    ASSETS_DIR / "dist" / "bod_capsule_3d.mav",
    ASSETS_DIR / "dist" / "starling_fluff_hd.mav",
)

_NAL_START_RE = re.compile(rb"\x00\x00(?:\x00)?\x01")
_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134})


class MavValidationError(ValueError):
    """BBAV01 / MAV 动画包结构或比特流校验失败异常，附带机器可读错误码。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _crc32(data: bytes | memoryview) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def _split_annexb_nals(au: bytes) -> list[bytes]:
    """将单帧访问单元按 Annex-B 起始码切分为裸 NAL 字节列表。"""
    matches = list(_NAL_START_RE.finditer(au))
    if not matches or matches[0].start() != 0:
        raise MavValidationError("invalid_nal_framing", "访问单元起始码不合法")
    nals: list[bytes] = []
    for idx, match in enumerate(matches):
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(au)
        nal = au[start:end]
        if not nal:
            raise MavValidationError("empty_nal_unit", "访问单元包含空 NAL 单元")
        if nal[0] & 0x80:
            raise MavValidationError("invalid_nal_header", "NAL 头部 forbidden_zero_bit 非零")
        nals.append(nal)
    return nals


def _extract_nal_types(au: bytes) -> list[int]:
    types: list[int] = []
    for match in _NAL_START_RE.finditer(au):
        if match.end() < len(au):
            types.append(au[match.end()] & 0x1F)
    return types


def _ebsp_to_rbsp(payload: bytes) -> bytes:
    """移除 H.264 EBSP 中的防竞争字节 0x03（00 00 03 -> 00 00）。"""
    out = bytearray()
    zero_count = 0
    for byte in payload:
        if zero_count == 2 and byte == 0x03:
            zero_count = 0
            continue
        out.append(byte)
        if byte == 0x00:
            zero_count += 1
        else:
            zero_count = 0
    return bytes(out)


class _BitReader:
    """轻量纯 Python H.264 RBSP 位流与指数哥伦布解码器。"""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._bit_pos = 0
        self._total_bits = len(data) * 8

    def read_bit(self) -> int:
        if self._bit_pos >= self._total_bits:
            raise MavValidationError("truncated_sps_bitstream", "SPS 比特流提前截断")
        byte_val = self._data[self._bit_pos >> 3]
        bit = (byte_val >> (7 - (self._bit_pos & 7))) & 1
        self._bit_pos += 1
        return bit

    def read_bits(self, count: int) -> int:
        if count < 0 or self._bit_pos + count > self._total_bits:
            raise MavValidationError("truncated_sps_bitstream", "SPS 比特流读取越界")
        val = 0
        for _ in range(count):
            val = (val << 1) | self.read_bit()
        return val

    def read_ue(self) -> int:
        zeros = 0
        while self.read_bit() == 0:
            zeros += 1
            if zeros > 31:
                raise MavValidationError("invalid_sps_bitstream", "SPS 指数哥伦布编码溢出")
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.read_bits(zeros)

    def read_se(self) -> int:
        code_num = self.read_ue()
        return (code_num + 1) // 2 if (code_num & 1) else -(code_num // 2)


def _skip_scaling_list(reader: _BitReader, size_of_list: int) -> None:
    last_scale = 8
    next_scale = 8
    for _ in range(size_of_list):
        if next_scale != 0:
            delta_scale = reader.read_se()
            next_scale = (last_scale + delta_scale + 256) % 256
        last_scale = last_scale if next_scale == 0 else next_scale


def parse_h264_sps(nal: bytes) -> dict[str, int]:
    """纯 Python 解析 H.264 SPS NAL 单元，返回规格档位、参考帧数与编码宽高。"""
    if len(nal) < 4 or (nal[0] & 0x80) != 0 or (nal[0] & 0x1F) != 7:
        raise MavValidationError("invalid_sps_nal", "非法的 H.264 SPS NAL 头部")

    rbsp = _ebsp_to_rbsp(nal[1:])
    reader = _BitReader(rbsp)

    profile_idc = reader.read_bits(8)
    constraint_flags = reader.read_bits(8)
    level_idc = reader.read_bits(8)
    sps_id = reader.read_ue()

    chroma_format_idc = 1
    separate_colour_plane_flag = 0
    if profile_idc in _HIGH_PROFILES:
        chroma_format_idc = reader.read_ue()
        if chroma_format_idc == 3:
            separate_colour_plane_flag = reader.read_bit()
        reader.read_ue()  # bit_depth_luma_minus8
        reader.read_ue()  # bit_depth_chroma_minus8
        reader.read_bit()  # qpprime_y_zero_transform_bypass_flag
        if reader.read_bit():  # seq_scaling_matrix_present_flag
            matrix_count = 8 if chroma_format_idc != 3 else 12
            for idx in range(matrix_count):
                if reader.read_bit():
                    _skip_scaling_list(reader, 16 if idx < 6 else 64)

    reader.read_ue()  # log2_max_frame_num_minus4
    pic_order_cnt_type = reader.read_ue()
    if pic_order_cnt_type == 0:
        reader.read_ue()  # log2_max_pic_order_cnt_lsb_minus4
    elif pic_order_cnt_type == 1:
        reader.read_bit()  # delta_pic_order_always_zero_flag
        reader.read_se()  # offset_for_non_ref_pic
        reader.read_se()  # offset_for_top_to_bottom_field
        num_ref_in_cycle = reader.read_ue()
        for _ in range(num_ref_in_cycle):
            reader.read_se()

    max_num_ref_frames = reader.read_ue()
    reader.read_bit()  # gaps_in_frame_num_value_allowed_flag
    pic_width_in_mbs_minus1 = reader.read_ue()
    pic_height_in_map_units_minus1 = reader.read_ue()
    frame_mbs_only_flag = reader.read_bit()
    if not frame_mbs_only_flag:
        reader.read_bit()  # mb_adaptive_frame_field_flag
    reader.read_bit()  # direct_8x8_inference_flag

    crop_left = crop_right = crop_top = crop_bottom = 0
    if reader.read_bit():  # frame_cropping_flag
        crop_left = reader.read_ue()
        crop_right = reader.read_ue()
        crop_top = reader.read_ue()
        crop_bottom = reader.read_ue()

    coded_width = (pic_width_in_mbs_minus1 + 1) * 16
    coded_height = (2 - frame_mbs_only_flag) * (pic_height_in_map_units_minus1 + 1) * 16

    chroma_array_type = 0 if separate_colour_plane_flag else chroma_format_idc
    if chroma_array_type == 0:
        crop_unit_x = 1
        crop_unit_y = 2 - frame_mbs_only_flag
    elif chroma_array_type == 1:
        crop_unit_x = 2
        crop_unit_y = 2 * (2 - frame_mbs_only_flag)
    elif chroma_array_type == 2:
        crop_unit_x = 2
        crop_unit_y = 2 - frame_mbs_only_flag
    else:
        crop_unit_x = 1
        crop_unit_y = 2 - frame_mbs_only_flag

    display_width = coded_width - (crop_left + crop_right) * crop_unit_x
    display_height = coded_height - (crop_top + crop_bottom) * crop_unit_y
    if display_width <= 0 or display_height <= 0:
        raise MavValidationError("invalid_sps_dimensions", "SPS 裁剪后尺寸非法")

    return {
        "profile_idc": profile_idc,
        "constraint_flags": constraint_flags,
        "level_idc": level_idc,
        "sps_id": sps_id,
        "max_num_ref_frames": max_num_ref_frames,
        "coded_width": display_width,
        "coded_height": display_height,
    }


def _format_limits_for_magic(magic: bytes) -> tuple[str, int, int]:
    """根据容器魔数返回格式名、允许最大边长与单帧字节上限。"""
    if magic == BBAV_MAGIC:
        return "BBAV01", MAX_EDGE_V2, MAX_HD_FRAME_BYTES
    if magic == MAV_MAGIC:
        return "MAVPK01", MAX_EDGE_V1, MAX_FRAME_BYTES
    if magic == MAV_HD_MAGIC:
        return "MAVPK02", MAX_EDGE_V2, MAX_HD_FRAME_BYTES
    raise MavValidationError("invalid_magic", f"魔数不匹配: {magic!r}")


def validate_mav_bytes(
    data: bytes,
    *,
    expected_source: bytes | None = None,
) -> dict[str, Any]:
    """逐字段精确校验内存中的 BBAV01 / MAVPK01 / MAVPK02 二进制动画包。"""
    total_len = len(data)
    if total_len < HEADER_STRUCT.size or total_len > MAX_PACK_BYTES:
        raise MavValidationError("invalid_pack_size", f"包体长度越界: {total_len}")

    (
        magic,
        declared_size,
        width,
        height,
        fps,
        clip_count,
        declared_coverage,
        declared_payload_crc,
        source_bytes,
        declared_header_crc,
    ) = HEADER_STRUCT.unpack_from(data, 0)

    fmt_name, max_edge, max_frame_limit = _format_limits_for_magic(magic)
    if declared_size != total_len:
        raise MavValidationError(
            "invalid_declared_size",
            f"头部声明大小 {declared_size} 与实际文件大小 {total_len} 不一致",
        )
    if expected_source is not None:
        if len(expected_source) != 32 or source_bytes != expected_source:
            raise MavValidationError("source_mismatch", "32 字节 source 指纹不匹配")

    actual_header_crc = _crc32(memoryview(data)[:60])
    if declared_header_crc != actual_header_crc:
        raise MavValidationError("invalid_header_crc", "头部 CRC32 校验失败")

    actual_payload_crc = _crc32(memoryview(data)[64:])
    if declared_payload_crc != actual_payload_crc:
        raise MavValidationError("invalid_payload_crc", "载荷 CRC32 校验失败")

    if (
        width < 16
        or height < 16
        or width > max_edge
        or height > max_edge
        or (width % 16) != 0
        or (height % 16) != 0
    ):
        raise MavValidationError("invalid_dimensions", f"非法分辨率: {width}x{height}")
    if fps < 1 or fps > 24:
        raise MavValidationError("invalid_fps", f"非法帧率: {fps}")
    if clip_count < 1 or clip_count > MAX_CLIPS:
        raise MavValidationError("invalid_clip_count", f"非法剪辑数量: {clip_count}")

    offset = HEADER_STRUCT.size
    coverage = 0
    clips_meta: list[dict[str, Any]] = []
    total_frames = 0
    total_au_bytes = 0
    min_frame_size = MAX_PACK_BYTES
    max_frame_size = 0

    for _ in range(clip_count):
        if total_len - offset < CLIP_STRUCT.size:
            raise MavValidationError("truncated_clip_header", "剪辑头截断")
        kind, flags, frames, clip_bytes, clip_crc = CLIP_STRUCT.unpack_from(data, offset)
        offset += CLIP_STRUCT.size

        if kind >= MAX_CLIPS:
            raise MavValidationError("invalid_clip_kind", f"非法剪辑编号: {kind}")
        if flags > 1:
            raise MavValidationError("invalid_clip_flags", f"非法循环标志: {flags}")
        if frames < 1 or frames > MAX_CLIP_FRAMES:
            raise MavValidationError("invalid_frame_count", f"剪辑帧数越界: {frames}")
        if clip_bytes > total_len - offset:
            raise MavValidationError("truncated_clip_body", "剪辑载荷越界")
        if coverage & (1 << kind):
            raise MavValidationError("duplicate_clip_kind", f"重复剪辑编号: {kind}")
        if kind == 0 and flags != 1:
            raise MavValidationError("idle_must_loop", "IDLE 剪辑必须设置为循环 (flags=1)")

        clip_body = memoryview(data)[offset : offset + clip_bytes]
        if _crc32(clip_body) != clip_crc:
            raise MavValidationError("invalid_clip_crc", f"剪辑 {kind} CRC32 校验失败")

        coverage |= 1 << kind
        clip_end = offset + clip_bytes
        clip_min_au = MAX_PACK_BYTES
        clip_max_au = 0
        clip_au_total = 0

        for f_idx in range(frames):
            if clip_end - offset < FRAME_STRUCT.size:
                raise MavValidationError("truncated_frame_header", "帧头截断")
            au_len, au_crc = FRAME_STRUCT.unpack_from(data, offset)
            offset += FRAME_STRUCT.size

            if au_len < 6 or au_len > max_frame_limit or au_len > clip_end - offset:
                raise MavValidationError("invalid_frame_size", f"第 {f_idx} 帧长度非法: {au_len}")
            au = data[offset : offset + au_len]
            if _crc32(au) != au_crc:
                raise MavValidationError(
                    "invalid_frame_crc", f"剪辑 {kind} 第 {f_idx} 帧 CRC32 校验失败"
                )
            if not au.startswith(b"\x00\x00\x00\x01\x09"):
                raise MavValidationError(
                    "missing_aud_prefix",
                    f"剪辑 {kind} 第 {f_idx} 帧未以 4 字节起始码 AUD (00 00 00 01 09) 开头",
                )
            if f_idx == 0:
                nal_types = set(_extract_nal_types(au))
                if not {5, 7, 8}.issubset(nal_types):
                    raise MavValidationError(
                        "missing_keyframe_headers",
                        f"剪辑 {kind} 首帧缺少 SPS/PPS/IDR (实际 NAL={sorted(nal_types)})",
                    )

            offset += au_len
            clip_min_au = min(clip_min_au, au_len)
            clip_max_au = max(clip_max_au, au_len)
            clip_au_total += au_len
            min_frame_size = min(min_frame_size, au_len)
            max_frame_size = max(max_frame_size, au_len)

        if offset != clip_end:
            raise MavValidationError("clip_trailing_bytes", f"剪辑 {kind} 存在未消费尾部字节")

        total_frames += frames
        total_au_bytes += clip_au_total
        clips_meta.append(
            {
                "kind": kind,
                "name": CLIP_KINDS[kind],
                "loop": flags == 1,
                "frames": frames,
                "duration_ms": int(round(frames * 1000.0 / float(fps))),
                "bytes": clip_bytes,
                "min_frame_bytes": clip_min_au,
                "max_frame_bytes": clip_max_au,
                "avg_frame_bytes": int(round(clip_au_total / float(frames))),
                "crc32_hex": f"0x{clip_crc:08x}",
            }
        )

    if offset != total_len:
        raise MavValidationError("trailing_bytes", "文件末尾存在多余字节")
    if coverage != declared_coverage:
        raise MavValidationError("coverage_mismatch", "头部 coverage 位掩码与实际剪辑集合不一致")
    if not (coverage & 1):
        raise MavValidationError("missing_idle_clip", "缺少必需的 IDLE 剪辑")

    return {
        "format": fmt_name,
        "size_bytes": total_len,
        "width": width,
        "height": height,
        "fps": fps,
        "clip_count": clip_count,
        "coverage": coverage,
        "total_frames": total_frames,
        "total_duration_ms": int(round(total_frames * 1000.0 / float(fps))),
        "min_frame_bytes": min_frame_size,
        "max_frame_bytes": max_frame_size,
        "avg_frame_bytes": int(round(total_au_bytes / float(max(1, total_frames)))),
        "source_hex": source_bytes.hex(),
        "header_crc32_hex": f"0x{declared_header_crc:08x}",
        "payload_crc32_hex": f"0x{declared_payload_crc:08x}",
        "pack_sha256": hashlib.sha256(data).hexdigest(),
        "clips": clips_meta,
    }


def _read_regular_pack_bytes(path: Path) -> bytes:
    """安全读取磁盘动画包文件（拦阻符号链接、非常规文件与超限体积）。"""
    if path.is_symlink():
        raise MavValidationError("symlink_not_allowed", f"禁止符号链接: {path}")

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise MavValidationError("file_not_readable", str(exc)) from exc

    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise MavValidationError("input_not_regular_file", f"非常规文件: {path}")
        if st.st_size > MAX_PACK_BYTES:
            raise MavValidationError("invalid_pack_size", f"文件超过 1 MiB 上限: {st.st_size}")
        return handle.read(MAX_PACK_BYTES + 1)


def validate_mav_file(path: Path, *, expected_source: bytes | None = None) -> dict[str, Any]:
    """安全读取并校验磁盘上的单个 `.mav` / `.bbav` 文件。"""
    raw = _read_regular_pack_bytes(path)
    result = validate_mav_bytes(raw, expected_source=expected_source)
    result["path"] = path.as_posix()
    return result


def verify_mav_bitstream(target: Path | bytes) -> dict[str, Any]:
    """纯 Python 逐剪辑、逐帧深度解析验证 H.264 Annex-B 分帧、SPS 尺寸与循环完整性。"""
    raw = _read_regular_pack_bytes(target) if isinstance(target, Path) else target
    meta = validate_mav_bytes(raw)
    width = int(meta["width"])
    height = int(meta["height"])
    fps = int(meta["fps"])
    clip_count = int(meta["clip_count"])

    offset = HEADER_STRUCT.size
    verified_frames = 0
    loop_passes_verified = 0
    observed_profiles: set[int] = set()
    observed_levels: set[int] = set()
    max_ref_frames_seen = 0
    clip_reports: list[dict[str, Any]] = []

    for _ in range(clip_count):
        kind, flags, frames, clip_bytes, _clip_crc = CLIP_STRUCT.unpack_from(raw, offset)
        offset += CLIP_STRUCT.size
        clip_start = offset
        clip_end = clip_start + clip_bytes
        is_loop = flags == 1

        # 循环剪辑模拟固件两轮连续游标复位遍历，单次剪辑遍历一轮
        passes = 2 if is_loop else 1
        clip_sps_info: dict[str, int] | None = None
        clip_idr_count = 0

        for pass_idx in range(passes):
            cursor = clip_start
            for f_idx in range(frames):
                au_len, _au_crc = FRAME_STRUCT.unpack_from(raw, cursor)
                cursor += FRAME_STRUCT.size
                au = raw[cursor : cursor + au_len]
                cursor += au_len

                nals = _split_annexb_nals(au)
                nal_types = [nal[0] & 0x1F for nal in nals]
                if nal_types[0] != 9:
                    raise MavValidationError(
                        "missing_aud_prefix", f"剪辑 {kind} 第 {f_idx} 帧首 NAL 非 AUD(9)"
                    )

                has_slice = any(t in (1, 5) for t in nal_types)
                if not has_slice:
                    raise MavValidationError(
                        "missing_video_slice", f"剪辑 {kind} 第 {f_idx} 帧缺少有效视频条带"
                    )

                if f_idx == 0:
                    sps_nals = [nal for nal in nals if (nal[0] & 0x1F) == 7]
                    pps_nals = [nal for nal in nals if (nal[0] & 0x1F) == 8]
                    if not sps_nals or not pps_nals or 5 not in nal_types:
                        raise MavValidationError(
                            "missing_keyframe_headers",
                            f"剪辑 {kind} 首帧缺少 SPS/PPS/IDR 关键帧头部",
                        )
                    sps_info = parse_h264_sps(sps_nals[0])
                    if sps_info["coded_width"] != width or sps_info["coded_height"] != height:
                        raise MavValidationError(
                            "sps_dimensions_mismatch",
                            f"剪辑 {kind} SPS 尺寸 "
                            f"{sps_info['coded_width']}x{sps_info['coded_height']} "
                            f"与包头 {width}x{height} 不一致",
                        )
                    if sps_info["max_num_ref_frames"] > 1:
                        ref_cnt = sps_info["max_num_ref_frames"]
                        raise MavValidationError(
                            "sps_ref_frames_exceeded",
                            f"剪辑 {kind} 参考帧数 {ref_cnt} 超过单参考帧上限",
                        )
                    clip_sps_info = sps_info
                    observed_profiles.add(sps_info["profile_idc"])
                    observed_levels.add(sps_info["level_idc"])
                    max_ref_frames_seen = max(max_ref_frames_seen, sps_info["max_num_ref_frames"])

                if pass_idx == 0:
                    if 5 in nal_types:
                        clip_idr_count += 1
                    verified_frames += 1

            if cursor != clip_end:
                raise MavValidationError("clip_trailing_bytes", f"剪辑 {kind} 游标未对齐末尾")
            if pass_idx == 1:
                loop_passes_verified += 1

        assert clip_sps_info is not None
        clip_reports.append(
            {
                "kind": kind,
                "name": CLIP_KINDS[kind],
                "loop": is_loop,
                "frames": frames,
                "duration_ms": int(round(frames * 1000.0 / float(fps))),
                "idr_frames": clip_idr_count,
                "sps_profile_idc": clip_sps_info["profile_idc"],
                "sps_level_idc": clip_sps_info["level_idc"],
                "sps_max_ref_frames": clip_sps_info["max_num_ref_frames"],
                "coded_width": clip_sps_info["coded_width"],
                "coded_height": clip_sps_info["coded_height"],
            }
        )
        offset = clip_end

    return {
        "stream_ok": True,
        "format": meta["format"],
        "verified_frames": verified_frames,
        "loop_passes_verified": loop_passes_verified,
        "width": width,
        "height": height,
        "fps": fps,
        "coverage": int(meta["coverage"]),
        "total_duration_ms": int(meta["total_duration_ms"]),
        "sps_profiles": sorted(observed_profiles),
        "sps_levels": sorted(observed_levels),
        "max_ref_frames": max_ref_frames_seen,
        "min_frame_bytes": int(meta["min_frame_bytes"]),
        "max_frame_bytes": int(meta["max_frame_bytes"]),
        "clips": clip_reports,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="校验 BotBod 自主 3D 动画包（BBAV01 / MAVPK01 / MAVPK02）"
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="待校验的动画包路径列表（留空时默认校验 dist/ 下的 3D 动画包）",
    )
    parser.add_argument(
        "--verify-stream",
        action="store_true",
        help="附加纯 Python 逐帧 Annex-B NAL、SPS 编码分辨率与循环游标完整性深度校验",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    target_files = args.files if args.files else [p for p in DEFAULT_MAV_FILES if p.is_file()]
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for file_path in target_files:
        try:
            meta = validate_mav_file(file_path)
            if args.verify_stream:
                meta["stream_verified"] = verify_mav_bitstream(file_path)
            results.append(meta)
        except MavValidationError as exc:
            errors.append({"path": file_path.as_posix(), "error": exc.code, "detail": str(exc)})
        except OSError as exc:
            errors.append({"path": file_path.as_posix(), "error": "io_error", "detail": str(exc)})

    report = {
        "passed": len(errors) == 0 and len(target_files) > 0,
        "checked_count": len(target_files),
        "results": results,
        "errors": errors,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
