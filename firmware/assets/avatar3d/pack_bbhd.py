#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod BBHD01「466x466 点对点视网膜超清底图 + 30 FPS 局部热区引擎」打包与同源预览器。

核心流水线：
  1. 从 1024x1024 像素锁齐的 Starling 锚点原图出发，统一执行圆形安全区归一、
     黑电平净化、微绒毛保边锐化与圆形纯黑门控，生成 466x466 视网膜基准图；
  2. 使用经过零鬼影验证的解剖学羽化分区遮罩，将 11 组微表情预融合到 466x466
     主底图/倾听底图后裁出紧致偶对齐矩形热区，连同完整 BASE_MASTER / BASE_WAKING 底图，
     统一压缩为静态 WebP 或 4:2:0 Baseline JPEG，封装为带三重 IEEE CRC32 的 BBHD01 容器；
  3. 编译并调用固件同源 C11 引擎（botbod_bbhd_engine.c），以 30 FPS 完整渲染
     6 大状态共 438 帧（含实时音频对口型、旋转金光星环与垂直整数行呼吸偏移），
     输出 466x466@30fps 高清 MP4、320x320@30fps 丝滑 GIF、3x2 466p 圆屏总览图
     及结构化 manifest 清单。
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
ASSETS_DIR = AVATAR3D_DIR.parent
REPO_ROOT = ASSETS_DIR.parent.parent
DEFAULT_SRC_DIR = ASSETS_DIR / "src" / "starling"
DEFAULT_OUT_DIR = ASSETS_DIR / "dist"
DEFAULT_BUILD_DIR = ASSETS_DIR / "build" / "bbhd_preview"
def resolve_bbhd_engine_paths(repo_root: Path = REPO_ROOT) -> tuple[Path, Path]:
    """解析真机同源 BBHD01 C11 引擎源码与头文件目录（纯自主 firmware/botbod-esp32 组件）。"""
    comp_dir = repo_root / "firmware" / "botbod-esp32" / "components" / "botbod_bbhd"
    return (
        comp_dir / "src" / "botbod_bbhd_engine.c",
        comp_dir / "include",
    )


ENGINE_SRC_PATH, ENGINE_INC_DIR = resolve_bbhd_engine_paths(REPO_ROOT)

BBHD_MAGIC = b"BBHD01\x00\x00"
BBHD_HEADER_BYTES = 64
BBHD_LAYER_HDR_BYTES = 24
BBHD_MAX_PACK_BYTES = 1024 * 1024
BBHD_MAX_EDGE = 466
BBHD_MAX_LAYERS = 16
BBHD_FLAG_BASE_FULL = 1 << 0
BBHD_CODEC_WEBP = "webp"
BBHD_CODEC_JPEG = "jpeg"
BBHD_SUPPORTED_CODECS: tuple[str, ...] = (BBHD_CODEC_WEBP, BBHD_CODEC_JPEG)

# 图层枚举（与 botbod_bbhd_engine.h 逐一严格对齐）
LAYER_SPECS: tuple[tuple[int, str, bool], ...] = (
    (0, "base_master", True),
    (1, "base_waking", True),
    (2, "smile_deep", False),
    (3, "blink_half", False),
    (4, "blink", False),
    (5, "work_left", False),
    (6, "work_right", False),
    (7, "speak_oh", False),
    (8, "speak_ah", False),
    (9, "approval", False),
    (10, "celebrate", False),
    (11, "waking_blink_half", False),
    (12, "waking_blink", False),
)

# 6 态演艺预览编排（严格 30 FPS，总计 438 帧 / 14.6 秒）
STATE_SPECS: tuple[tuple[int, str, str, int, int], ...] = (
    # (state_id, clip_name, badge_label, n_frames, keyframe_idx)
    (0, "idle", "IDLE / SOFT SMILE 466P", 90, 22),
    (1, "waking", "WAKING / LISTEN EAR 466P", 60, 22),
    (2, "working", "WORKING / STARGAZE 466P", 96, 62),
    (3, "making_something", "SPEAKING / LIVE LIP-SYNC", 72, 24),
    (4, "waiting_for_subagents", "APPROVAL / AMBER SHIELD", 72, 24),
    (5, "milestone_level_up", "CELEBRATE / CRESCENT JOY", 48, 22),
)

# 与 render_starling.py 完全一致的圆形安全区构图基准
CONTENT_SCALE = 0.875
CONTENT_OFFSET_Y = 0.014
STAR_CENTER = (0.497, 0.5 + (0.800 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y)
LEFT_EYE_C = (
    0.5 + (0.352 - 0.5) * CONTENT_SCALE,
    0.5 + (0.426 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y,
)
RIGHT_EYE_C = (
    0.5 + (0.647 - 0.5) * CONTENT_SCALE,
    0.5 + (0.429 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y,
)


class BbhdValidationError(ValueError):
    """BBHD01 容器格式、校验和或画质预算错误。"""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 == edge0:
        return 0.0 if x < edge0 else 1.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _build_black_level_lut() -> list[int]:
    """清理 JPEG 纯黑背景暗噪（<=6 归零，7..18 平滑过渡），保留最细逆光绒毛。"""
    lut: list[int] = []
    for i in range(256):
        if i <= 6:
            lut.append(0)
        elif i < 18:
            t = (i - 6) / 12.0
            lut.append(int(round(18.0 * (t * t))))
        else:
            lut.append(i)
    return lut


def _make_circular_vignette_mask(
    size: int, r_inner: float = 0.880, r_outer: float = 0.945
) -> Image.Image:
    """生成圆形 AMOLED 纯黑安全区羽化遮罩，确保 r >= 0.95 严格零亮度。"""
    mask = Image.new("L", (size, size), 0)
    px = mask.load()
    cx = (size - 1) * 0.5
    cy = (size - 1) * 0.5
    inv_r = 1.0 / (size * 0.5)
    for y in range(size):
        ny = (y - cy) * inv_r
        v_norm = y / float(size - 1)
        bot_fade = 1.0 - _smoothstep(0.84, 0.94, v_norm)
        for x in range(size):
            nx = (x - cx) * inv_r
            rad = math.hypot(nx, ny)
            circ_fade = 1.0 - _smoothstep(r_inner, r_outer, rad)
            val = circ_fade * (0.28 + 0.72 * bot_fade)
            if rad >= r_outer:
                val = 0.0
            px[x, y] = int(round(255.0 * _clamp01(val)))
    return mask


def _make_ellipse_mask(
    size: int,
    ellipses: list[tuple[float, float, float, float]],
    blur_ratio: float = 0.025,
) -> Image.Image:
    """按归一化中心与半轴生成柔和羽化遮罩。"""
    m = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(m)
    for cx, cy, rx, ry in ellipses:
        box = (
            int(round((cx - rx) * size)),
            int(round((cy - ry) * size)),
            int(round((cx + rx) * size)),
            int(round((cy + ry) * size)),
        )
        draw.ellipse(box, fill=255)
    return m.filter(ImageFilter.GaussianBlur(radius=max(1.0, size * blur_ratio)))


def _prepare_anchor_466(
    path: Path, size: int, black_lut: list[int], vignette: Image.Image
) -> Image.Image:
    """将 1024x1024 超清锚点原图缩放到 466x466 点对点视网膜安全区并做微绒毛保边锐化。"""
    with Image.open(path) as raw:
        rgb = raw.convert("RGB")
    cleaned = rgb.point(black_lut * 3)
    scaled_edge = int(round(size * CONTENT_SCALE))
    resized = cleaned.resize((scaled_edge, scaled_edge), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (size, size), (0, 0, 0))
    ox = (size - scaled_edge) // 2
    oy = (size - scaled_edge) // 2 + int(round(size * CONTENT_OFFSET_Y))
    canvas.paste(resized, (ox, oy))
    # 针对 466x466 点对点物理屏的细腻绒毛保边锐化
    sharpened = canvas.filter(ImageFilter.UnsharpMask(radius=0.75, percent=36, threshold=2))
    return Image.composite(sharpened, Image.new("RGB", (size, size), (0, 0, 0)), vignette)


def _blend_masked(
    base: Image.Image, target: Image.Image, mask: Image.Image, weight: float
) -> Image.Image:
    w = _clamp01(weight)
    if w <= 0.001:
        return base
    if w >= 0.999:
        return Image.composite(target, base, mask)
    scaled = mask.point(lambda p: int(round(p * w)))
    return Image.composite(target, base, scaled)


def _crop_seamless_patch(
    base: Image.Image,
    composite: Image.Image,
    *,
    diff_threshold: int = 3,
    pad: int = 6,
) -> tuple[int, int, int, int, Image.Image]:
    """根据预融合图与底图的真实差异自动裁出偶对齐紧致零接缝热区。"""
    w, h = base.size
    diff = ImageChops.difference(base, composite).convert("L")
    bin_mask = diff.point(lambda p: 255 if p >= diff_threshold else 0)
    bbox = bin_mask.getbbox()
    if bbox is None:
        raise BbhdValidationError("empty_patch", "局部热区与基准底图无有效视觉差异")
    x0 = max(0, (bbox[0] - pad) & ~1)
    y0 = max(0, (bbox[1] - pad) & ~1)
    x1 = min(w, (bbox[2] + pad + 1) & ~1)
    y1 = min(h, (bbox[3] + pad + 1) & ~1)
    # 保证偶数宽高的同时不越界
    if x1 <= x0:
        x1 = min(w, x0 + 2)
    if y1 <= y0:
        y1 = min(h, y0 + 2)
    patch = composite.crop((x0, y0, x1, y1))
    return x0, y0, x1 - x0, y1 - y0, patch


def _encode_opaque_webp(img: Image.Image, quality: int = 94) -> bytes:
    """编码为不透明高质量静态 WebP（兼容固件内置无 GPL libwebp）。"""
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="WEBP", quality=quality, method=6)
    data = buf.getvalue()
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise BbhdValidationError("invalid_webp", "Pillow 生成的 WebP 头不合法")
    return data


def _inspect_jpeg_payload(
    chunk: bytes,
    *,
    expected_w: int | None = None,
    expected_h: int | None = None,
) -> dict[str, Any]:
    """独立校验 4:2:0 Baseline DCT JPEG（SOI 0xFFD8 .. EOI 0xFFD9 + SOF0）。"""
    if len(chunk) < 12 or chunk[:2] != b"\xff\xd8" or chunk[-2:] != b"\xff\xd9":
        raise BbhdValidationError("invalid_jpeg", "JPEG 缺少合法 SOI(0xFFD8)/EOI(0xFFD9) 边界")

    pos = 2
    end = len(chunk) - 2
    seen_sof0 = False
    seen_sos = False
    sof_w = 0
    sof_h = 0
    sampling: list[tuple[int, int]] = []
    non_baseline_sofs = {
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }

    while pos < end:
        if chunk[pos] != 0xFF:
            raise BbhdValidationError("invalid_jpeg", f"JPEG 标记段边界异常: off={pos}")
        while pos < end and chunk[pos] == 0xFF:
            pos += 1
        if pos >= end:
            break
        marker = chunk[pos]
        pos += 1

        if marker in (0xD8, 0xD9):
            raise BbhdValidationError("invalid_jpeg", f"JPEG 标记序列异常: 0xFF{marker:02X}")
        if marker == 0x01 or (0xD0 <= marker <= 0xD7):
            continue
        if pos + 2 > end:
            raise BbhdValidationError("invalid_jpeg", "JPEG 标记段长度字段截断")

        seg_len = (chunk[pos] << 8) | chunk[pos + 1]
        if seg_len < 2 or pos + seg_len > end:
            raise BbhdValidationError("invalid_jpeg", f"JPEG 标记段越界: 0xFF{marker:02X}")

        if marker == 0xDA:
            seen_sos = True
            break
        if marker in non_baseline_sofs:
            raise BbhdValidationError(
                "jpeg_not_baseline",
                f"仅支持 Baseline DCT (SOF0) JPEG，检测到不兼容标记 0xFF{marker:02X}",
            )
        if marker == 0xC0:
            if seg_len < 8:
                raise BbhdValidationError("invalid_jpeg", "JPEG SOF0 长度非法")
            precision = chunk[pos + 2]
            sof_h, sof_w = struct.unpack_from(">HH", chunk, pos + 3)
            nf = chunk[pos + 7]
            if precision != 8 or nf != 3 or seg_len != 8 + 3 * nf:
                raise BbhdValidationError(
                    "invalid_jpeg",
                    f"JPEG SOF0 非标准 8-bit 3 通道格式 (prec={precision}, nf={nf})",
                )
            sampling = []
            for idx in range(nf):
                sf = chunk[pos + 8 + 3 * idx + 1]
                sampling.append((sf >> 4, sf & 0x0F))
            if expected_w is not None and sof_w != expected_w:
                raise BbhdValidationError(
                    "jpeg_dim_mismatch", f"JPEG 宽度 {sof_w} != 图层声明 {expected_w}"
                )
            if expected_h is not None and sof_h != expected_h:
                raise BbhdValidationError(
                    "jpeg_dim_mismatch", f"JPEG 高度 {sof_h} != 图层声明 {expected_h}"
                )
            if sampling != [(2, 2), (1, 1), (1, 1)]:
                raise BbhdValidationError(
                    "jpeg_not_420",
                    f"仅支持 4:2:0 色度抽样 Baseline JPEG，实际采样因子={sampling}",
                )
            seen_sof0 = True

        pos += seg_len

    if not seen_sof0 or not seen_sos:
        raise BbhdValidationError("invalid_jpeg", "JPEG 缺少完整 SOF0 或 SOS 扫描段")

    return {"width": sof_w, "height": sof_h, "subsampling": "4:2:0"}


def _encode_baseline_jpeg_420(img: Image.Image, quality: int = 92) -> bytes:
    """确定性编码为 4:2:0 Baseline DCT JPEG（适配 ESP32-S3 esp_new_jpeg SIMD 解码）。"""
    rgb = img.convert("RGB")
    buf = io.BytesIO()
    rgb.save(
        buf,
        format="JPEG",
        quality=quality,
        subsampling="4:2:0",
        progressive=False,
        optimize=True,
    )
    data = buf.getvalue()
    _inspect_jpeg_payload(data, expected_w=rgb.width, expected_h=rgb.height)
    return data


def _encode_layer_payload(img: Image.Image, *, codec: str, quality: int) -> bytes:
    if codec == BBHD_CODEC_WEBP:
        return _encode_opaque_webp(img, quality=quality)
    if codec == BBHD_CODEC_JPEG:
        return _encode_baseline_jpeg_420(img, quality=quality)
    raise BbhdValidationError("unsupported_codec", f"不支持的 BBHD01 图层编码: {codec}")


def _detect_and_validate_layer_payload(
    chunk: bytes, *, lid: int, expected_w: int, expected_h: int
) -> str:
    """自动识别并严格校验单个 BBHD01 图层载荷（静态 WebP 或 4:2:0 Baseline JPEG）。"""
    if len(chunk) >= 12 and chunk[:4] == b"RIFF" and chunk[8:12] == b"WEBP":
        return BBHD_CODEC_WEBP
    if len(chunk) >= 12 and chunk[:2] == b"\xff\xd8" and chunk[-2:] == b"\xff\xd9":
        _inspect_jpeg_payload(chunk, expected_w=expected_w, expected_h=expected_h)
        return BBHD_CODEC_JPEG
    raise BbhdValidationError(
        "layer_unsupported_codec",
        f"图层载荷既非合法 WebP 也非 4:2:0 Baseline JPEG: lid={lid}",
    )


def _measure_border_diff(
    base: Image.Image, layer: Image.Image, x: int, y: int
) -> float:
    """测量局部热区四条外边框与目标底图之间的最大 RGB 通道均值差异，验证零接缝。"""
    lw, lh = layer.size
    bpx = base.load()
    lpx = layer.load()
    total = 0.0
    count = 0
    for rx in range(lw):
        for ry in (0, lh - 1):
            br, bg, bb = bpx[x + rx, y + ry]
            lr, lg, lb = lpx[rx, ry]
            total += (abs(br - lr) + abs(bg - lg) + abs(bb - lb)) / 3.0
            count += 1
    for ry in range(1, lh - 1):
        for rx in (0, lw - 1):
            br, bg, bb = bpx[x + rx, y + ry]
            lr, lg, lb = lpx[rx, ry]
            total += (abs(br - lr) + abs(bg - lg) + abs(bb - lb)) / 3.0
            count += 1
    return total / float(max(1, count))


def build_starling_layers(
    src_dir: Path,
    *,
    edge: int = 466,
    base_quality: int = 92,
    patch_quality: int = 94,
    codec: str = BBHD_CODEC_WEBP,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """准备全部 13 层 466x466 点对点图层并压缩为静态 WebP 或 4:2:0 Baseline JPEG。"""
    if codec not in BBHD_SUPPORTED_CODECS:
        raise BbhdValidationError("unsupported_codec", f"不支持的编码格式: {codec}")
    anchor_names = (
        "master",
        "waking",
        "smile_deep",
        "blink_half",
        "blink",
        "working_left",
        "working_right",
        "speak_oh",
        "speak_ah",
        "approval",
        "celebrate",
    )
    missing = [n for n in anchor_names if not (src_dir / f"{n}.jpg").is_file()]
    if missing:
        raise FileNotFoundError(f"缺少 Starling 超清锚点原图: {missing}（目录: {src_dir}）")

    black_lut = _build_black_level_lut()
    vignette = _make_circular_vignette_mask(edge, r_inner=0.880, r_outer=0.945)
    anchors = {
        name: _prepare_anchor_466(src_dir / f"{name}.jpg", edge, black_lut, vignette)
        for name in anchor_names
    }

    # 解剖学羽化分区遮罩（沿用零鬼影验证几何）
    masks = {
        "eyes": _make_ellipse_mask(
            edge,
            [
                (LEFT_EYE_C[0], LEFT_EYE_C[1] - 0.004, 0.105, 0.088),
                (RIGHT_EYE_C[0], RIGHT_EYE_C[1] - 0.004, 0.105, 0.088),
            ],
            blur_ratio=0.022,
        ),
        "mouth_cheeks": _make_ellipse_mask(
            edge,
            [
                (0.500, 0.5 + (0.565 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y, 0.220, 0.125),
            ],
            blur_ratio=0.028,
        ),
        "face_lower": _make_ellipse_mask(
            edge,
            [
                (0.500, 0.5 + (0.545 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y, 0.255, 0.155),
            ],
            blur_ratio=0.032,
        ),
        "pendant": _make_ellipse_mask(
            edge,
            [
                (STAR_CENTER[0], STAR_CENTER[1] - 0.025, 0.205, 0.200),
            ],
            blur_ratio=0.035,
        ),
    }
    mask_face_and_pendant = ImageChops.lighter(
        ImageChops.lighter(masks["eyes"], masks["face_lower"]), masks["pendant"]
    )
    mask_celebrate = _make_ellipse_mask(
        edge,
        [
            (LEFT_EYE_C[0], LEFT_EYE_C[1] - 0.004, 0.122, 0.105),
            (RIGHT_EYE_C[0], RIGHT_EYE_C[1] - 0.004, 0.122, 0.105),
            (0.500, 0.5 + (0.555 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y, 0.275, 0.175),
            (STAR_CENTER[0], STAR_CENTER[1] - 0.025, 0.215, 0.210),
        ],
        blur_ratio=0.030,
    )

    base_master = anchors["master"]
    base_waking = anchors["waking"]

    # 9 张无缝预融合到 base_master 的高精微表情全图 + 2 张无缝预融合到 base_waking 的倾听眨眼全图
    smile_comp = _blend_masked(base_master, anchors["smile_deep"], masks["face_lower"], 0.90)
    smile_comp = _blend_masked(smile_comp, anchors["smile_deep"], masks["pendant"], 0.62)

    blink_half_comp = _blend_masked(base_master, anchors["blink_half"], masks["eyes"], 1.0)
    blink_comp = _blend_masked(base_master, anchors["blink"], masks["eyes"], 1.0)
    waking_blink_half_comp = _blend_masked(base_waking, anchors["blink_half"], masks["eyes"], 1.0)
    waking_blink_comp = _blend_masked(base_waking, anchors["blink"], masks["eyes"], 1.0)

    work_left_comp = _blend_masked(base_master, anchors["working_left"], masks["eyes"], 1.0)
    work_left_comp = _blend_masked(
        work_left_comp, anchors["working_left"], masks["face_lower"], 0.55
    )
    work_left_comp = _blend_masked(work_left_comp, anchors["working_left"], masks["pendant"], 0.85)

    work_right_comp = _blend_masked(base_master, anchors["working_right"], masks["eyes"], 1.0)
    work_right_comp = _blend_masked(
        work_right_comp, anchors["working_right"], masks["face_lower"], 0.55
    )
    work_right_comp = _blend_masked(
        work_right_comp, anchors["working_right"], masks["pendant"], 0.85
    )

    speak_oh_comp = _blend_masked(base_master, anchors["speak_oh"], masks["mouth_cheeks"], 1.0)
    speak_ah_comp = _blend_masked(base_master, anchors["speak_ah"], masks["mouth_cheeks"], 1.0)

    approval_comp = _blend_masked(
        base_master, anchors["approval"], mask_face_and_pendant, 1.0
    )
    celebrate_comp = _blend_masked(
        base_master, anchors["celebrate"], mask_celebrate, 1.0
    )

    composites: dict[int, tuple[Image.Image, Image.Image]] = {
        0: (base_master, base_master),
        1: (base_waking, base_waking),
        2: (base_master, smile_comp),
        3: (base_master, blink_half_comp),
        4: (base_master, blink_comp),
        5: (base_master, work_left_comp),
        6: (base_master, work_right_comp),
        7: (base_master, speak_oh_comp),
        8: (base_master, speak_ah_comp),
        9: (base_master, approval_comp),
        10: (base_master, celebrate_comp),
        11: (base_waking, waking_blink_half_comp),
        12: (base_waking, waking_blink_comp),
    }

    layers_out: list[dict[str, Any]] = []
    seam_metrics: dict[str, float] = {}

    for layer_id, name, is_full in LAYER_SPECS:
        target_base, comp = composites[layer_id]
        if is_full:
            x, y, w, h, patch = 0, 0, edge, edge, comp
            flags = BBHD_FLAG_BASE_FULL
            q = base_quality
        else:
            x, y, w, h, patch = _crop_seamless_patch(target_base, comp, diff_threshold=3, pad=6)
            flags = 0
            q = patch_quality
            border_diff = round(_measure_border_diff(target_base, patch, x, y), 3)
            seam_metrics[name] = border_diff
            if border_diff > 1.0:
                raise BbhdValidationError(
                    "seam_visible",
                    f"局部热区 {name} 四边色差 {border_diff} 超过 1.0 零接缝门控",
                )

        encoded_bytes = _encode_layer_payload(patch, codec=codec, quality=q)
        encoded_crc32 = zlib.crc32(encoded_bytes) & 0xFFFFFFFF
        layers_out.append(
            {
                "layer_id": layer_id,
                "name": name,
                "flags": flags,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "codec": codec,
                "payload": encoded_bytes,
                "payload_bytes": len(encoded_bytes),
                "payload_crc32": encoded_crc32,
                "webp": encoded_bytes,
                "webp_bytes": len(encoded_bytes),
                "webp_crc32": encoded_crc32,
                "psram_bytes": w * h * 2,
                "quality": q,
            }
        )

    return layers_out, seam_metrics


def build_bbhd_pack_bytes(
    *,
    pack_id: str,
    layers: list[dict[str, Any]],
    edge: int = 466,
    fps: int = 30,
    coverage: int = 0x3F,
) -> bytes:
    """将各层图像载荷（WebP 或 4:2:0 Baseline JPEG）打包为 BBHD01 容器并做全字节自检。"""
    if not (1 <= edge <= BBHD_MAX_EDGE):
        raise BbhdValidationError("invalid_edge", f"不支持的边长: {edge}")
    if not (1 <= fps <= 60):
        raise BbhdValidationError("invalid_fps", f"不支持的帧率: {fps}")
    if not (1 <= len(layers) <= BBHD_MAX_LAYERS):
        raise BbhdValidationError("invalid_layer_count", f"图层数量非法: {len(layers)}")

    h_src = hashlib.sha256()
    h_src.update(b"botbod-bbhd01-v1\x00")
    h_src.update(pack_id.encode("utf-8"))

    payload = bytearray()
    for layer in layers:
        raw_img = layer.get("payload", layer.get("webp"))
        if not isinstance(raw_img, (bytes, bytearray)):
            raise BbhdValidationError("missing_layer_payload", "图层缺少二进制图像载荷")
        raw_bytes = bytes(raw_img)
        wcrc = zlib.crc32(raw_bytes) & 0xFFFFFFFF
        lhdr = struct.pack(
            "<HHHHHHIII",
            int(layer["layer_id"]),
            int(layer["flags"]),
            int(layer["x"]),
            int(layer["y"]),
            int(layer["w"]),
            int(layer["h"]),
            len(raw_bytes),
            wcrc,
            0,
        )
        assert len(lhdr) == BBHD_LAYER_HDR_BYTES
        payload.extend(lhdr)
        payload.extend(raw_bytes)
        h_src.update(lhdr)
        h_src.update(hashlib.sha256(raw_bytes).digest())

    total_bytes = BBHD_HEADER_BYTES + len(payload)
    if total_bytes > BBHD_MAX_PACK_BYTES:
        raise BbhdValidationError(
            "pack_too_large", f"BBHD01 体积 {total_bytes} 超过 1 MiB 上限"
        )

    payload_crc = zlib.crc32(payload) & 0xFFFFFFFF
    source_sha256 = h_src.digest()
    hdr_prefix = struct.pack(
        "<8sIHHHHII32s",
        BBHD_MAGIC,
        total_bytes,
        edge,
        edge,
        fps,
        len(layers),
        coverage,
        payload_crc,
        source_sha256,
    )
    assert len(hdr_prefix) == 60
    header_crc = zlib.crc32(hdr_prefix) & 0xFFFFFFFF
    pack = hdr_prefix + struct.pack("<I", header_crc) + bytes(payload)
    validate_bbhd_pack_bytes(pack)
    return pack


def validate_bbhd_pack_bytes(
    data: bytes, *, expected_codec: str | None = None
) -> dict[str, Any]:
    """独立校验 BBHD01 容器全部字段、WebP/4:2:0 Baseline JPEG 载荷与三重 IEEE CRC32。"""
    if expected_codec is not None and expected_codec not in BBHD_SUPPORTED_CODECS:
        raise BbhdValidationError("unsupported_codec", f"不支持的期望编码: {expected_codec}")
    if len(data) < BBHD_HEADER_BYTES or len(data) > BBHD_MAX_PACK_BYTES:
        raise BbhdValidationError("invalid_size", f"容器大小非法: {len(data)}")
    if data[:8] != BBHD_MAGIC:
        raise BbhdValidationError("bad_magic", f"魔数不匹配: {data[:8]!r}")

    (
        _magic,
        total_bytes,
        width,
        height,
        fps,
        layer_count,
        coverage,
        payload_crc,
        source_sha256,
        header_crc,
    ) = struct.unpack("<8sIHHHHII32sI", data[:BBHD_HEADER_BYTES])

    if total_bytes != len(data):
        raise BbhdValidationError("size_mismatch", f"声明大小 {total_bytes} != 实际 {len(data)}")
    if (zlib.crc32(data[:60]) & 0xFFFFFFFF) != header_crc:
        raise BbhdValidationError("header_crc_mismatch", "头部 CRC32 校验失败")
    if (zlib.crc32(data[BBHD_HEADER_BYTES:]) & 0xFFFFFFFF) != payload_crc:
        raise BbhdValidationError("payload_crc_mismatch", "载荷 CRC32 校验失败")
    if width == 0 or height == 0 or width > BBHD_MAX_EDGE or height > BBHD_MAX_EDGE:
        raise BbhdValidationError("bad_dimensions", f"分辨率越界: {width}x{height}")
    if not (1 <= fps <= 60) or not (1 <= layer_count <= BBHD_MAX_LAYERS):
        raise BbhdValidationError("bad_meta", f"帧率或层数非法: fps={fps}, layers={layer_count}")

    off = BBHD_HEADER_BYTES
    seen_ids: set[int] = set()
    parsed_layers: list[dict[str, Any]] = []
    detected_codec: str | None = None
    for _ in range(layer_count):
        if len(data) - off < BBHD_LAYER_HDR_BYTES:
            raise BbhdValidationError("truncated_layer_hdr", "图层头截断")
        lid, flags, x, y, w, h, wbytes, wcrc, reserved = struct.unpack(
            "<HHHHHHIII", data[off : off + BBHD_LAYER_HDR_BYTES]
        )
        off += BBHD_LAYER_HDR_BYTES
        if reserved != 0 or lid in seen_ids or w == 0 or h == 0:
            raise BbhdValidationError("bad_layer_hdr", f"图层头非法: lid={lid}")
        if x + w > width or y + h > height or wbytes < 12 or off + wbytes > len(data):
            raise BbhdValidationError("layer_oob", f"图层越界: lid={lid}")
        if (flags & BBHD_FLAG_BASE_FULL) and (x != 0 or y != 0 or w != width or h != height):
            raise BbhdValidationError("bad_full_flag", f"全图标志尺寸不匹配: lid={lid}")
        chunk = data[off : off + wbytes]
        if (zlib.crc32(chunk) & 0xFFFFFFFF) != wcrc:
            raise BbhdValidationError("layer_crc_mismatch", f"图层 CRC32 失败: lid={lid}")
        layer_codec = _detect_and_validate_layer_payload(
            chunk, lid=lid, expected_w=w, expected_h=h
        )
        if detected_codec is None:
            detected_codec = layer_codec
        elif detected_codec != layer_codec:
            raise BbhdValidationError(
                "mixed_layer_codecs",
                f"同一 BBHD01 容器禁止混装不同编码: {detected_codec} vs {layer_codec} (lid={lid})",
            )
        seen_ids.add(lid)
        parsed_layers.append(
            {
                "layer_id": lid,
                "flags": flags,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "codec": layer_codec,
                "webp_offset": off,
                "webp_bytes": wbytes,
                "webp_crc32": wcrc,
            }
        )
        off += wbytes

    if off != len(data) or 0 not in seen_ids:
        raise BbhdValidationError("trailing_or_missing_base", "存在尾随垃圾字节或缺少主底图")
    if expected_codec is not None and detected_codec != expected_codec:
        raise BbhdValidationError(
            "codec_mismatch",
            f"期望编码 {expected_codec}，实际容器载荷编码 {detected_codec}",
        )

    return {
        "total_bytes": total_bytes,
        "width": width,
        "height": height,
        "fps": fps,
        "layer_count": layer_count,
        "coverage": coverage,
        "codec": detected_codec,
        "source_sha256": source_sha256.hex(),
        "layers": parsed_layers,
    }


# ---------------- 真机同源 C11 引擎桥接（ctypes 动态库） ----------------


class _CTypesLayerDesc(ctypes.Structure):
    _fields_ = [
        ("layer_id", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("x", ctypes.c_uint16),
        ("y", ctypes.c_uint16),
        ("w", ctypes.c_uint16),
        ("h", ctypes.c_uint16),
        ("webp_offset", ctypes.c_uint32),
        ("webp_bytes", ctypes.c_uint32),
        ("webp_crc32", ctypes.c_uint32),
    ]


class _CTypesPack(ctypes.Structure):
    _fields_ = [
        ("data", ctypes.c_void_p),
        ("size", ctypes.c_size_t),
        ("width", ctypes.c_uint16),
        ("height", ctypes.c_uint16),
        ("fps", ctypes.c_uint16),
        ("layer_count", ctypes.c_uint16),
        ("coverage", ctypes.c_uint32),
        ("source_sha256", ctypes.c_uint8 * 32),
        ("layers", _CTypesLayerDesc * BBHD_MAX_LAYERS),
    ]


class _CTypesDecodedLayer(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_uint16),
        ("y", ctypes.c_uint16),
        ("w", ctypes.c_uint16),
        ("h", ctypes.c_uint16),
        ("rgb565", ctypes.c_void_p),
    ]


class _CTypesRect(ctypes.Structure):
    _fields_ = [
        ("x0", ctypes.c_uint16),
        ("y0", ctypes.c_uint16),
        ("x1", ctypes.c_uint16),
        ("y1", ctypes.c_uint16),
        ("valid", ctypes.c_bool),
    ]


class _CTypesPose(ctypes.Structure):
    _fields_ = [
        ("state", ctypes.c_int),
        ("time_ms", ctypes.c_uint32),
        ("state_ms", ctypes.c_uint32),
        ("audio_level", ctypes.c_float),
        ("speaking_live", ctypes.c_bool),
        ("happy", ctypes.c_float),
    ]


class _CTypesSurface(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint16),
        ("height", ctypes.c_uint16),
        ("fps", ctypes.c_uint16),
        ("active_base_idx", ctypes.c_uint8),
        ("base_seeded", ctypes.c_bool),
        ("face_sig", ctypes.c_uint32),
        ("dirty", _CTypesRect),
        ("face_dirty", _CTypesRect),
        ("fx_dirty", _CTypesRect),
        ("eye_fx_dirty", _CTypesRect),
        ("prev_single_layer", ctypes.c_uint8),
    ]


class _CTypesEngine(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint16),
        ("height", ctypes.c_uint16),
        ("fps", ctypes.c_uint16),
        ("coverage", ctypes.c_uint32),
        ("layers", _CTypesDecodedLayer * len(LAYER_SPECS)),
        ("loaded", ctypes.c_bool),
        ("on_demand", ctypes.c_bool),
        ("pack", ctypes.c_void_p),
        ("decode_fn", ctypes.c_void_p),
        ("free_fn", ctypes.c_void_p),
        ("user_ctx", ctypes.c_void_p),
        ("cache_budget_bytes", ctypes.c_size_t),
        ("cache_used_bytes", ctypes.c_size_t),
        ("smooth_level", ctypes.c_float),
        ("quiet_ms", ctypes.c_uint32),
        ("heard_voice", ctypes.c_bool),
        ("last_time_ms", ctypes.c_uint32),
        ("last_state", ctypes.c_int),
    ]


_DECODE_CB_TYPE = ctypes.CFUNCTYPE(
    ctypes.c_bool,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_uint16,
    ctypes.c_uint16,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.c_void_p,
)
_FREE_CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)


def _compile_engine_shared_lib(build_dir: Path) -> Path:
    """将固件同源 botbod_bbhd_engine.c 编译为本机共享库供真实帧率与渲染验证。"""
    src_path, inc_dir = resolve_bbhd_engine_paths(REPO_ROOT)
    if not src_path.is_file():
        raise FileNotFoundError(f"未找到真机同源 BBHD01 引擎源码: {src_path}")
    build_dir.mkdir(parents=True, exist_ok=True)
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    lib_path = build_dir / f"libbotbod_bbhd_engine{ext}"
    flag_shared = "-dynamiclib" if sys.platform == "darwin" else "-shared"
    cmd = [
        "cc",
        "-std=c11",
        "-O2",
        "-Wall",
        "-Wextra",
        "-Werror",
        "-fPIC",
        flag_shared,
        "-I",
        str(inc_dir),
        str(src_path),
        "-lm",
        "-o",
        str(lib_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"编译真机同源 BBHD01 引擎失败:\n{proc.stderr}")
    return lib_path


def _rgb888_to_rgb565_bytes(rgb_bytes: bytes) -> bytearray:
    """将打包 RGB888 字节流无损量化为 ESP32 LVGL 小端 RGB565 缓冲。"""
    n_px = len(rgb_bytes) // 3
    out = bytearray(n_px * 2)
    j = 0
    for i in range(0, len(rgb_bytes), 3):
        r = rgb_bytes[i]
        g = rgb_bytes[i + 1]
        b = rgb_bytes[i + 2]
        v = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        out[j] = v & 0xFF
        out[j + 1] = (v >> 8) & 0xFF
        j += 2
    return out


def _rgb565_buf_to_image(
    buf_bytes: bytes, width: int, height: int, offset_y: int = 0
) -> Image.Image:
    """将小端 RGB565 缓冲还原为 RGB888 Image，并精确施加真机点对点整数行偏移。"""
    # 利用预计算 65536 项 RGB565->RGB888 查表，466x466 转换极快
    rgb_out = bytearray(width * height * 3)
    lut = _get_rgb565_to_rgb888_lut()
    row_src_bytes = width * 2
    row_dst_bytes = width * 3
    for dy in range(height):
        sy = dy - offset_y
        if sy < 0 or sy >= height:
            continue
        s_off = sy * row_src_bytes
        d_off = dy * row_dst_bytes
        row = buf_bytes[s_off : s_off + row_src_bytes]
        for x in range(width):
            px = row[2 * x] | (row[2 * x + 1] << 8)
            rgb_out[d_off + 3 * x : d_off + 3 * x + 3] = lut[px]
    return Image.frombytes("RGB", (width, height), bytes(rgb_out))


_RGB565_LUT: list[bytes] | None = None


def _get_rgb565_to_rgb888_lut() -> list[bytes]:
    global _RGB565_LUT
    if _RGB565_LUT is None:
        lut: list[bytes] = []
        for v in range(65536):
            r5 = (v >> 11) & 0x1F
            g6 = (v >> 5) & 0x3F
            b5 = v & 0x1F
            r8 = (r5 << 3) | (r5 >> 2)
            g8 = (g6 << 2) | (g6 >> 4)
            b8 = (b5 << 3) | (b5 >> 2)
            lut.append(bytes((r8, g8, b8)))
        _RGB565_LUT = lut
    return _RGB565_LUT


def _find_ffmpeg_with_non_gpl_h264() -> tuple[str, str]:
    """定位自带无 GPL H.264 编码器的 FFmpeg（优先 videotoolbox 或 libopenh264）。"""
    candidates = [
        "/opt/homebrew/opt/ffmpeg@4/bin/ffmpeg",
        shutil.which("ffmpeg") or "",
    ]
    for cand in candidates:
        if not cand or not Path(cand).is_file():
            continue
        proc = subprocess.run(
            [cand, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode != 0:
            continue
        for enc in ("h264_videotoolbox", "libopenh264"):
            if enc in proc.stdout:
                return cand, enc
    raise RuntimeError("未找到支持无 GPL H.264（h264_videotoolbox / libopenh264）的 FFmpeg")


def _check_frame_metrics(img: Image.Image) -> tuple[int, int, float]:
    """检查单帧四角最大亮度、r>=0.96 外环最大亮度及中心亮区均值（防黑帧与圆屏漏光）。"""
    w, h = img.size
    px = img.load()
    corners = (
        px[0, 0],
        px[w - 1, 0],
        px[0, h - 1],
        px[w - 1, h - 1],
        px[4, 4],
        px[w - 5, 4],
        px[4, h - 5],
        px[w - 5, h - 5],
    )
    max_corner = max(max(c) for c in corners)

    # 抽样检查圆屏外环 r >= 0.96
    cx = (w - 1) * 0.5
    cy = (h - 1) * 0.5
    rad_outer = w * 0.5 * 0.965
    max_ring = 0
    for deg in range(0, 360, 5):
        a = math.radians(deg)
        sx = max(0, min(w - 1, int(round(cx + math.cos(a) * rad_outer))))
        sy = max(0, min(h - 1, int(round(cy + math.sin(a) * rad_outer))))
        c = px[sx, sy]
        m = max(c)
        if m > max_ring:
            max_ring = m

    # 中心 30% 亮区平均亮度
    c0 = int(w * 0.35)
    c1 = int(w * 0.65)
    total = 0
    cnt = 0
    for y in range(c0, c1, 4):
        for x in range(c0, c1, 4):
            r, g, b = px[x, y]
            total += r + g + b
            cnt += 3
    return max_corner, max_ring, total / float(max(1, cnt))


def render_c_engine_previews(
    pack_bytes: bytes,
    *,
    build_dir: Path,
    mp4_path: Path,
    gif_path: Path,
    contact_sheet_path: Path,
    fps: int = 30,
) -> dict[str, Any]:
    """用真机同源 C11 引擎以 30 FPS 完整跑完 6 态 438 帧并生成 MP4/GIF/圆屏总览图。"""
    lib_path = _compile_engine_shared_lib(build_dir)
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

    pack_buf = (ctypes.c_uint8 * len(pack_bytes)).from_buffer_copy(pack_bytes)
    parsed = _CTypesPack()
    if not lib.botbod_bbhd_parse_pack(
        ctypes.cast(pack_buf, ctypes.c_void_p), len(pack_bytes), ctypes.byref(parsed)
    ):
        raise RuntimeError("真机 C11 解析器拒绝了刚打包的 BBHD01 容器")

    held_buffers: dict[int, ctypes.Array[ctypes.c_uint8]] = {}

    def _decode_cb(
        webp_ptr: int,
        webp_len: int,
        exp_w: int,
        exp_h: int,
        out_ptr_ptr: Any,
        _ctx: int,
    ) -> bool:
        raw = ctypes.string_at(webp_ptr, webp_len)
        with Image.open(io.BytesIO(raw)) as im:
            rgb = im.convert("RGB")
            if rgb.size != (exp_w, exp_h):
                return False
            rgb565 = _rgb888_to_rgb565_bytes(rgb.tobytes())
        arr = (ctypes.c_uint8 * len(rgb565)).from_buffer(rgb565)
        addr = ctypes.addressof(arr)
        held_buffers[addr] = arr
        out_ptr_ptr[0] = addr
        return True

    def _free_cb(ptr: int, _ctx: int) -> None:
        held_buffers.pop(ptr, None)

    c_decode_cb = _DECODE_CB_TYPE(_decode_cb)
    c_free_cb = _FREE_CB_TYPE(_free_cb)

    eng = _CTypesEngine()
    surf = _CTypesSurface()
    if not lib.botbod_bbhd_engine_load(
        ctypes.byref(eng), ctypes.byref(parsed), c_decode_cb, c_free_cb, None
    ):
        raise RuntimeError("真机 C11 引擎加载 BBHD01 全部图像图层失败")

    w, h = int(parsed.width), int(parsed.height)
    lib.botbod_bbhd_surface_reset(ctypes.byref(surf), w, h, fps)
    fb_arr = (ctypes.c_uint8 * (w * h * 2))()
    fb_ptr = ctypes.addressof(fb_arr)

    frames_dir = build_dir / "frames_466"
    if frames_dir.exists():
        shutil.rmtree(frames_dir)
    frames_dir.mkdir(parents=True, exist_ok=True)

    render_us_list: list[float] = []
    max_corner_all = 0
    max_ring_all = 0
    min_center_luma = 255.0
    keyframes: list[tuple[str, str, Image.Image]] = []

    global_frame = 0
    dt_ms = 1000.0 / float(fps)
    try:
        for state_id, clip_name, badge_label, n_frames, kf_idx in STATE_SPECS:
            for f_i in range(n_frames):
                state_ms = int(round(f_i * dt_ms))
                time_ms = int(round(global_frame * dt_ms))

                # 模拟真实 30 FPS 音频能量曲线（倾听麦克风脉冲 / 说话音节包络）
                audio_lvl = 0.0
                speaking_live = False
                if state_id == 1:
                    audio_lvl = 0.20 + 0.55 * (0.5 + 0.5 * math.sin(state_ms * 0.008))
                elif state_id == 3:
                    speaking_live = True
                    # 模拟清晰自然的话语音节起落与停顿
                    env = (
                        0.50
                        + 0.45 * math.sin(state_ms * 0.015)
                        + 0.25 * math.sin(state_ms * 0.037)
                    )
                    pause_gate = 0.0 if (920 <= state_ms <= 1220) else 1.0
                    audio_lvl = _clamp01(env * pause_gate)

                pose = _CTypesPose(
                    state=state_id,
                    time_ms=time_ms,
                    state_ms=state_ms,
                    audio_level=audio_lvl,
                    speaking_live=speaking_live,
                    happy=0.0,
                )
                out_off_y = ctypes.c_int(0)
                t0 = time.perf_counter()
                ok = lib.botbod_bbhd_engine_render_frame(
                    ctypes.byref(eng),
                    ctypes.byref(surf),
                    fb_ptr,
                    ctypes.byref(pose),
                    ctypes.byref(out_off_y),
                )
                elapsed_us = (time.perf_counter() - t0) * 1e6
                if not ok:
                    raise RuntimeError(f"C11 引擎渲染失败: state={clip_name}, frame={f_i}")
                render_us_list.append(elapsed_us)

                img = _rgb565_buf_to_image(bytes(fb_arr), w, h, offset_y=int(out_off_y.value))
                mc, mr, cluma = _check_frame_metrics(img)
                max_corner_all = max(max_corner_all, mc)
                max_ring_all = max(max_ring_all, mr)
                min_center_luma = min(min_center_luma, cluma)

                if f_i == kf_idx:
                    keyframes.append((clip_name, badge_label, img.copy()))

                img.save(
                    frames_dir / f"frame_{global_frame:04d}.png",
                    format="PNG",
                    compress_level=2,
                )
                global_frame += 1
    finally:
        lib.botbod_bbhd_engine_unload(ctypes.byref(eng), c_free_cb, None)

    if held_buffers:
        raise RuntimeError(f"C11 引擎卸载后仍存在 {len(held_buffers)} 块未释放内存")

    if max_corner_all > 16:
        raise BbhdValidationError("corner_not_black", f"四角亮度超标: {max_corner_all} > 16")
    if max_ring_all > 24:
        raise BbhdValidationError("ring_overflow", f"圆屏外环溢出亮斑: {max_ring_all} > 24")
    if min_center_luma < 12.0:
        raise BbhdValidationError("black_frame", f"存在疑似黑帧，中心亮度={min_center_luma:.2f}")

    # 1. 生成 466x466 @ 30 FPS 高画质 MP4 与 320x320 @ 30 FPS 丝滑 GIF
    ffmpeg_bin, encoder = _find_ffmpeg_with_non_gpl_h264()
    with tempfile.TemporaryDirectory(prefix="botbod-bbhd-prev-") as tmp_str:
        tmp = Path(tmp_str)
        tmp_mp4 = tmp / "preview.mp4"
        mp4_cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-framerate",
            str(fps),
            "-i",
            str(frames_dir / "frame_%04d.png"),
            "-an",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            encoder,
            "-b:v",
            "2600k",
            "-movflags",
            "+faststart",
            str(tmp_mp4),
        ]
        proc_mp4 = subprocess.run(mp4_cmd, capture_output=True, text=True, check=False, timeout=180)
        if proc_mp4.returncode != 0:
            raise RuntimeError(f"导出 466p@30fps MP4 失败: {proc_mp4.stderr}")
        _atomic_write_bytes(mp4_path, tmp_mp4.read_bytes())

        palette_png = tmp / "palette.png"
        tmp_gif = tmp / "preview.gif"
        gif_vf = f"fps={fps},scale=320:320:flags=lanczos"
        subprocess.run(
            [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-i",
                str(tmp_mp4),
                "-vf",
                f"{gif_vf},palettegen=max_colors=256:stats_mode=diff",
                str(palette_png),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        subprocess.run(
            [
                ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-v",
                "error",
                "-y",
                "-i",
                str(tmp_mp4),
                "-i",
                str(palette_png),
                "-lavfi",
                f"{gif_vf}[x];[x][1:v]paletteuse=dither=sierra2_4a",
                "-loop",
                "0",
                str(tmp_gif),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        _atomic_write_bytes(gif_path, tmp_gif.read_bytes())

    # 2. 生成 3x2 466x466 原生清晰度圆屏总览图（1:1 零缩水展示 466p 微绒毛质感）
    tile_px = w
    pad = 28
    cols, rows = 3, 2
    sheet_w = cols * tile_px + (cols + 1) * pad
    sheet_h = rows * (tile_px + 38) + (rows + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (8, 10, 16))
    draw = ImageDraw.Draw(sheet)

    circle_mask = Image.new("L", (tile_px, tile_px), 0)
    ImageDraw.Draw(circle_mask).ellipse((4, 4, tile_px - 5, tile_px - 5), fill=255)

    for idx, (clip_name, badge_label, kf_img) in enumerate(keyframes[:6]):
        c = idx % cols
        r = idx // cols
        x0 = pad + c * (tile_px + pad)
        y0 = pad + r * (tile_px + 38 + pad)
        sheet.paste(kf_img, (x0, y0), circle_mask)
        ring_col = (245, 168, 36) if clip_name == "waiting_for_subagents" else (58, 198, 224)
        draw.ellipse(
            (x0 + 3, y0 + 3, x0 + tile_px - 4, y0 + tile_px - 4), outline=ring_col, width=4
        )
        draw.text(
            (x0 + tile_px // 2 - len(badge_label) * 3, y0 + tile_px + 12),
            badge_label,
            fill=(230, 240, 250),
        )

    with tempfile.TemporaryDirectory(prefix="botbod-bbhd-sheet-") as tmp_str:
        tmp_sheet = Path(tmp_str) / "sheet.png"
        sheet.save(tmp_sheet, format="PNG", optimize=True)
        _atomic_write_bytes(contact_sheet_path, tmp_sheet.read_bytes())

    avg_us = sum(render_us_list) / float(max(1, len(render_us_list)))
    peak_us = max(render_us_list) if render_us_list else 0.0
    return {
        "total_preview_frames": global_frame,
        "preview_fps": fps,
        "host_c_engine_avg_us": round(avg_us, 1),
        "host_c_engine_peak_us": round(peak_us, 1),
        "max_corner_luma": max_corner_all,
        "max_outer_ring_luma": max_ring_all,
        "min_center_luma": round(min_center_luma, 2),
        "preview_mp4": mp4_path.name,
        "preview_mp4_bytes": mp4_path.stat().st_size,
        "preview_gif": gif_path.name,
        "preview_gif_bytes": gif_path.stat().st_size,
        "contact_sheet_png": contact_sheet_path.name,
        "contact_sheet_bytes": contact_sheet_path.stat().st_size,
        "encoder_used": encoder,
    }


def pack_starling_bbhd(
    *,
    src_dir: Path = DEFAULT_SRC_DIR,
    out_dir: Path = DEFAULT_OUT_DIR,
    build_dir: Path = DEFAULT_BUILD_DIR,
    pack_id: str = "starling-fluff",
    display_name: str = "Starling Fluff 466 HD",
    stem: str = "starling_fluff_466",
    edge: int = 466,
    fps: int = 30,
    base_quality: int = 92,
    patch_quality: int = 94,
    codec: str = BBHD_CODEC_WEBP,
    skip_preview: bool = False,
    write_manifest: bool = True,
) -> dict[str, Any]:
    """完整执行 466x466@30fps BBHD01 打包（WebP / 4:2:0 Baseline JPEG）、C11 同源预览与清单落盘。"""
    layers, seam_metrics = build_starling_layers(
        src_dir,
        edge=edge,
        base_quality=base_quality,
        patch_quality=patch_quality,
        codec=codec,
    )
    pack_bytes = build_bbhd_pack_bytes(
        pack_id=pack_id, layers=layers, edge=edge, fps=fps, coverage=0x3F
    )
    parsed = validate_bbhd_pack_bytes(pack_bytes, expected_codec=codec)

    out_dir.mkdir(parents=True, exist_ok=True)
    bbhd_path = out_dir / f"{stem}.bbhd"
    manifest_path = out_dir / f"{stem}_manifest.json"
    mp4_path = out_dir / f"{stem}_preview.mp4"
    gif_path = out_dir / f"{stem}_preview.gif"
    sheet_path = out_dir / f"{stem}_contact_sheet.png"

    _atomic_write_bytes(bbhd_path, pack_bytes)

    preview_info: dict[str, Any] = {}
    if not skip_preview:
        preview_info = render_c_engine_previews(
            pack_bytes,
            build_dir=build_dir,
            mp4_path=mp4_path,
            gif_path=gif_path,
            contact_sheet_path=sheet_path,
            fps=fps,
        )

    psram_layers_bytes = sum(int(item["psram_bytes"]) for item in layers)
    psram_double_buf_bytes = edge * edge * 2 * 2

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "format": "BBHD01",
        "codec": codec,
        "pack_id": pack_id,
        "display_name": display_name,
        "pack_file": bbhd_path.name,
        "pack_bytes": len(pack_bytes),
        "pack_sha256": hashlib.sha256(pack_bytes).hexdigest(),
        "source_sha256": parsed["source_sha256"],
        "width": edge,
        "height": edge,
        "fps": fps,
        "coverage": parsed["coverage"],
        "layer_count": len(layers),
        "psram_layers_bytes": psram_layers_bytes,
        "psram_double_buffer_bytes": psram_double_buf_bytes,
        "psram_total_bytes": psram_layers_bytes + psram_double_buf_bytes,
        "seam_border_diff": seam_metrics,
        "layers": [
            {
                "layer_id": item["layer_id"],
                "name": item["name"],
                "full_frame": bool(item["flags"] & BBHD_FLAG_BASE_FULL),
                "x": item["x"],
                "y": item["y"],
                "w": item["w"],
                "h": item["h"],
                "webp_bytes": item["webp_bytes"],
                "psram_bytes": item["psram_bytes"],
                "quality": item["quality"],
            }
            for item in layers
        ],
        "states": [
            {
                "state_id": sid,
                "name": cname,
                "preview_frames": nf,
                "keyframe_index": kfi,
            }
            for sid, cname, _label, nf, kfi in STATE_SPECS
        ],
        "preview": preview_info,
    }
    if write_manifest:
        _atomic_write_bytes(
            manifest_path,
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
    return manifest


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="打包 Starling 466x466@30fps BBHD01 点对点视网膜超清局部热区包并生成同源预览"
    )
    parser.add_argument("--src-dir", type=Path, default=DEFAULT_SRC_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR)
    parser.add_argument("--pack-id", default="starling-fluff")
    parser.add_argument("--display-name", default="Starling Fluff 466 HD")
    parser.add_argument("--stem", default="starling_fluff_466")
    parser.add_argument("--edge", type=int, default=466)
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--base-quality", type=int, default=92)
    parser.add_argument("--patch-quality", type=int, default=94)
    parser.add_argument("--codec", choices=BBHD_SUPPORTED_CODECS, default=BBHD_CODEC_WEBP)
    parser.add_argument("--skip-preview", action="store_true")
    parser.add_argument("--no-manifest", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    manifest = pack_starling_bbhd(
        src_dir=args.src_dir,
        out_dir=args.out_dir,
        build_dir=args.build_dir,
        pack_id=args.pack_id,
        display_name=args.display_name,
        stem=args.stem,
        edge=args.edge,
        fps=args.fps,
        base_quality=args.base_quality,
        patch_quality=args.patch_quality,
        codec=args.codec,
        skip_preview=args.skip_preview,
        write_manifest=not args.no_manifest,
    )
    print(
        json.dumps(
            {
                "pack_file": manifest["pack_file"],
                "codec": manifest["codec"],
                "pack_bytes": manifest["pack_bytes"],
                "width": manifest["width"],
                "height": manifest["height"],
                "fps": manifest["fps"],
                "layer_count": manifest["layer_count"],
                "psram_total_mb": round(manifest["psram_total_bytes"] / (1024 * 1024), 2),
                "seam_border_diff": manifest["seam_border_diff"],
                "preview": manifest["preview"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
