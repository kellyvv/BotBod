#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod BBDV01「466x466 电影级 3D 全身招牌动画差分流」打包与同源 C11 校验器。

流水线：
  1. 读取 Blender Cycles 渲染的原生 466x466 无损 PNG 序列帧；
  2. 执行圆屏纯黑安全区门控（r >= 0.945 归零）与黑电平净化，量化为小端 RGB565；
  3. 对连续差分帧施加视觉无损 1-LSB 抗光追随机抖动滤波（内部维护精确重建参考帧，零累积漂移）；
  4. 编码为极速字节码流（SKIP / RUN / LIT / EXT_SKIP），计算每帧偶对齐脏矩形与双重 IEEE CRC32；
  5. 编译并调用固件同源 C11 解码器（botbod_bbdv.c）对全部帧逐像素往返核验，确保 0 像素误差。
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
ASSETS_DIR = AVATAR3D_DIR.parent
REPO_ROOT = ASSETS_DIR.parent.parent

BBDV_MAGIC = b"BBDV01\x00\x00"
BBDV_HEADER_BYTES = 64
BBDV_CLIP_DESC_BYTES = 16
BBDV_FRAME_DESC_BYTES = 24
BBDV_CLIP_LOOP = 1 << 0
BBDV_CLIP_SEAMLESS_LOOP = 1 << 1
BBDV_CLIP_POSE_AXIS = 1 << 2
BBDV_CLIP_THREE_STAGE = 1 << 3
BBDV_FRAME_KEYFRAME = 1 << 0
BBDV_FRAME_BC1 = 1 << 1
BBDV_MAX_PACK_BYTES = 19 * 1024 * 1024
BBDV_MAX_FRAME_BYTES = 512 * 1024
BBDV_MAX_CLIPS = 24
BBDV_MAX_FRAMES = 4096

# 与 botbod_bbhd_state_t 及 render_bod_capsule.py 对齐的 6 态剪辑映射
CLIP_ORDER: tuple[tuple[int, str, bool], ...] = (
    (0, "idle", True),
    (1, "waking", True),
    (2, "working", True),
    (3, "making_something", True),
    (4, "waiting_for_subagents", True),
    (5, "milestone_level_up", False),
)

# 扩容后的活体精灵多变动作与互动扩展槽位默认映射（7..15，16..23 可通过 clips_meta.json 自由扩展）
EXTENDED_CLIP_ORDER: tuple[tuple[int, str, bool], ...] = (
    (7, "idle_wave", False),
    (8, "idle_curious", False),
    (9, "idle_stretch", False),
    (10, "idle_bounce", False),
    (11, "touch_pet", False),
    (12, "alert_startle", False),
    (13, "flip_dizzy", False),
    (14, "work_coffee", False),
    (15, "work_ponder", False),
)


class BbdvValidationError(ValueError):
    """BBDV01 容器或帧校验错误。"""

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


def _build_circle_mask(w: int, h: int, r_outer: float = 0.945) -> np.ndarray:
    """生成圆屏外环纯黑门控布尔掩码（True 表示有效圆内区域）。"""
    yy, xx = np.mgrid[0:h, 0:w]
    cx = (w - 1) * 0.5
    cy = (h - 1) * 0.5
    nx = (xx - cx) / (w * 0.5)
    ny = (yy - cy) / (h * 0.5)
    return (nx * nx + ny * ny) < (r_outer * r_outer)


def _png_to_clean_rgb8(
    path: Path,
    *,
    edge: int,
    circle_mask: np.ndarray,
    black_floor: int = 6,
) -> np.ndarray:
    """读取 PNG、按圆屏安全区与暗电平净化，返回 (edge, edge, 3) uint8 RGB 数组。"""
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        if rgb.size != (edge, edge):
            rgb = rgb.resize((edge, edge), Image.Resampling.LANCZOS)
        arr = np.asarray(rgb, dtype=np.uint8)
    dark = (
        (arr[:, :, 0] <= black_floor)
        & (arr[:, :, 1] <= black_floor)
        & (arr[:, :, 2] <= black_floor)
    )
    keep = circle_mask & (~dark)
    return np.where(keep[:, :, None], arr, 0).astype(np.uint8)


def _rgb565_to_rgb8_f32(u16: np.ndarray) -> np.ndarray:
    r = ((u16 >> 11) & 0x1F).astype(np.int32)
    g = ((u16 >> 5) & 0x3F).astype(np.int32)
    b = (u16 & 0x1F).astype(np.int32)
    r8 = (r << 3) | (r >> 2)
    g8 = (g << 2) | (g >> 4)
    b8 = (b << 3) | (b >> 2)
    return np.stack([r8, g8, b8], axis=-1).astype(np.float32)


def _bc1_palette_u16(c0: np.ndarray, c1: np.ndarray) -> np.ndarray:
    """与 C11 解码器逐比特完全一致的 4 色 RGB565 调色板：(N, 4) uint16。"""
    r0 = ((c0 >> 11) & 0x1F).astype(np.uint32)
    g0 = ((c0 >> 5) & 0x3F).astype(np.uint32)
    b0 = (c0 & 0x1F).astype(np.uint32)
    r1 = ((c1 >> 11) & 0x1F).astype(np.uint32)
    g1 = ((c1 >> 5) & 0x3F).astype(np.uint32)
    b1 = (c1 & 0x1F).astype(np.uint32)
    r2 = (2 * r0 + r1 + 1) // 3
    g2 = (2 * g0 + g1 + 1) // 3
    b2 = (2 * b0 + b1 + 1) // 3
    r3 = (r0 + 2 * r1 + 1) // 3
    g3 = (g0 + 2 * g1 + 1) // 3
    b3 = (b0 + 2 * b1 + 1) // 3
    c2 = ((r2 << 11) | (g2 << 5) | b2).astype(np.uint16)
    c3 = ((r3 << 11) | (g3 << 5) | b3).astype(np.uint16)
    return np.stack([c0.astype(np.uint16), c1.astype(np.uint16), c2, c3], axis=1)


def _encode_bc1_blocks_vec(
    rgb_blocks_f32: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """向量化 PCA + 最小二乘端点精修 BC1 4x4 块编码器（画质 ~38~39 dB 且零硬件除法）。"""
    n_blk = rgb_blocks_f32.shape[0]
    if n_blk == 0:
        empty16 = np.empty((0,), dtype="<u2")
        empty32 = np.empty((0,), dtype="<u4")
        return empty16, empty16, empty32, np.empty((0, 16), dtype="<u2")

    mean = rgb_blocks_f32.mean(axis=1, keepdims=True)
    centered = rgb_blocks_f32 - mean
    cov = np.einsum("nki,nkj->nij", centered, centered)
    v = np.broadcast_to(
        np.array([0.299, 0.587, 0.114], dtype=np.float32), (n_blk, 3)
    ).copy()
    for _ in range(3):
        nv = np.einsum("nij,nj->ni", cov, v)
        norm = np.linalg.norm(nv, axis=1, keepdims=True)
        v = np.where(norm > 1e-5, nv / np.maximum(norm, 1e-5), v)
    proj = np.einsum("nki,ni->nk", centered, v)
    idx_n = np.arange(n_blk)
    c0_f = rgb_blocks_f32[idx_n, np.argmax(proj, axis=1)].copy()
    c1_f = rgb_blocks_f32[idx_n, np.argmin(proj, axis=1)].copy()

    def to565(cf: np.ndarray) -> np.ndarray:
        r = np.clip(np.round(cf[:, 0] * (31.0 / 255.0)), 0, 31).astype(np.uint16)
        g = np.clip(np.round(cf[:, 1] * (63.0 / 255.0)), 0, 63).astype(np.uint16)
        b = np.clip(np.round(cf[:, 2] * (31.0 / 255.0)), 0, 31).astype(np.uint16)
        return ((r << 11) | (g << 5) | b).astype("<u2")

    # 1 轮最小二乘端点精修（根据初始 2-bit 索引解 2x2 正规方程更新最优端点色，显著提升毛发 PSNR）
    w_lut = np.array([1.0, 0.0, 2.0 / 3.0, 1.0 / 3.0], dtype=np.float32)

    def fit_indices(
        c0_u: np.ndarray, c1_u: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        pal16 = _bc1_palette_u16(c0_u, c1_u)
        pal_rgb = _rgb565_to_rgb8_f32(pal16)  # (N, 4, 3)
        diff = rgb_blocks_f32[:, :, None, :] - pal_rgb[:, None, :, :]
        dist = diff[:, :, :, 0] ** 2 * 2.0 + diff[:, :, :, 1] ** 2 * 4.0 + diff[:, :, :, 2] ** 2
        best = np.argmin(dist, axis=2)  # (N, 16)
        err = np.take_along_axis(dist, best[:, :, None], axis=2).sum(axis=(1, 2))
        return pal16, best, err

    c0 = to565(c0_f)
    c1 = to565(c1_f)
    pal16, best, err0 = fit_indices(c0, c1)

    alpha = w_lut[best]  # (N, 16)
    beta = 1.0 - alpha
    aa = np.sum(alpha * alpha, axis=1)
    bb = np.sum(beta * beta, axis=1)
    ab = np.sum(alpha * beta, axis=1)
    det = aa * bb - ab * ab
    valid = det > 1e-3
    if np.any(valid):
        ax_sum = np.einsum("nk,nkc->nc", alpha, rgb_blocks_f32)
        bx_sum = np.einsum("nk,nkc->nc", beta, rgb_blocks_f32)
        inv_d = np.where(valid, 1.0 / np.maximum(det, 1e-3), 0.0)[:, None]
        nc0_f = (bb[:, None] * ax_sum - ab[:, None] * bx_sum) * inv_d
        nc1_f = (aa[:, None] * bx_sum - ab[:, None] * ax_sum) * inv_d
        nc0 = np.where(valid, to565(nc0_f), c0)
        nc1 = np.where(valid, to565(nc1_f), c1)
        npal16, nbest, err1 = fit_indices(nc0, nc1)
        better = err1 < err0
        c0 = np.where(better, nc0, c0).astype("<u2")
        c1 = np.where(better, nc1, c1).astype("<u2")
        pal16 = np.where(better[:, None], npal16, pal16)
        best = np.where(better[:, None], nbest, best)

    recon16 = pal16[idx_n[:, None], best].astype("<u2")
    shifts = (np.arange(16, dtype=np.uint32) * 2)[None, :]
    bits_u32 = np.sum(best.astype(np.uint32) << shifts, axis=1).astype("<u4")
    return c0, c1, bits_u32, recon16


def _pack_bc1_opstream(
    op_kind: np.ndarray,
    blk_c0: np.ndarray,
    blk_c1: np.ndarray,
    blk_bits: np.ndarray,
) -> bytes:
    """将块级操作码数组（0=SKIP, 1=ZERO, 2=BC1）序列化为极速 BC1 字节流。"""
    n_total = int(op_kind.size)
    out = bytearray()
    i = 0
    bc1_cursor = 0
    while i < n_total:
        kind = int(op_kind[i])
        j = i + 1
        while j < n_total and int(op_kind[j]) == kind:
            j += 1
        run_len = j - i
        if kind == 0:
            rem = run_len
            while rem > 0:
                if rem <= 128:
                    out.append(rem - 1)
                    rem = 0
                else:
                    step = min(rem, 65535)
                    out.append(0xFF)
                    out.extend(struct.pack("<H", step))
                    rem -= step
        elif kind == 1:
            rem = run_len
            while rem > 0:
                step = min(rem, 64)
                out.append(0x80 | (step - 1))
                rem -= step
        else:
            rem = run_len
            while rem > 0:
                step = min(rem, 63)
                out.append(0xC0 | (step - 1))
                c_slice = blk_c0[bc1_cursor : bc1_cursor + step]
                d_slice = blk_c1[bc1_cursor : bc1_cursor + step]
                b_slice = blk_bits[bc1_cursor : bc1_cursor + step]
                packed = np.empty(step, dtype=[("c0", "<u2"), ("c1", "<u2"), ("bits", "<u4")])
                packed["c0"] = c_slice
                packed["c1"] = d_slice
                packed["bits"] = b_slice
                out.extend(packed.tobytes())
                bc1_cursor += step
                rem -= step
        i = j
    return bytes(out)


def encode_bc1_frame(
    rgb8_2d: np.ndarray,
    ref_blocks_u16: np.ndarray | None,
    *,
    rmse_thresh: float = 3.0,
    roi_blk_mask: np.ndarray | None = None,
    roi_rmse_thresh: float = 1.6,
    ref_bc1_tuple: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
    ref_src_blocks_f32: np.ndarray | None = None,
    force_exact_u16_blocks: np.ndarray | None = None,
    force_exact_bc1_tuple: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> tuple[bytes, tuple[int, int, int, int], np.ndarray, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """将单帧 466x466 RGB8 编码为 BC1 4x4 块级差分字节流，返回载荷、偶对齐脏矩形与精确重建块。"""
    h, w, _ = rgb8_2d.shape
    bw = (w + 3) // 4
    bh = (h + 3) // 4
    ph, pw = bh * 4, bw * 4

    pad = np.zeros((ph, pw, 3), dtype=np.float32)
    pad[:h, :w, :] = rgb8_2d.astype(np.float32)
    blks_f32 = pad.reshape(bh, 4, bw, 4, 3).transpose(0, 2, 1, 3, 4).reshape(-1, 16, 3)
    n_blk = bw * bh

    is_kf = ref_blocks_u16 is None
    if force_exact_u16_blocks is not None and force_exact_bc1_tuple is not None:
        assert ref_blocks_u16 is not None
        # 无缝闭环尾帧：精确还原至第 0 帧的 BC1 重建结果（0 比特漂移！）
        diff_blk = np.any(force_exact_u16_blocks != ref_blocks_u16, axis=1)
        is_zero_target = np.all(force_exact_u16_blocks == 0, axis=1)
        op_kind = np.zeros(n_blk, dtype=np.uint8)
        op_kind[diff_blk & is_zero_target] = 1
        bc1_mask = diff_blk & (~is_zero_target)
        op_kind[bc1_mask] = 2
        f_c0, f_c1, f_bits = force_exact_bc1_tuple
        payload = _pack_bc1_opstream(op_kind, f_c0[bc1_mask], f_c1[bc1_mask], f_bits[bc1_mask])
        out_u16 = force_exact_u16_blocks.copy()
        dirty = _bc1_dirty_rect(diff_blk, bw, bh, w, h, is_kf=False)
        return payload, dirty, out_u16, force_exact_bc1_tuple

    nz_cur = np.any(blks_f32 > 0.5, axis=(1, 2))
    if is_kf:
        op_kind = np.zeros(n_blk, dtype=np.uint8)
        op_kind[nz_cur] = 2
        c0_nz, c1_nz, bits_nz, rec_nz = _encode_bc1_blocks_vec(blks_f32[nz_cur])
        out_u16 = np.zeros((n_blk, 16), dtype="<u2")
        out_u16[nz_cur] = rec_nz
        full_c0 = np.zeros(n_blk, dtype="<u2")
        full_c1 = np.zeros(n_blk, dtype="<u2")
        full_bits = np.zeros(n_blk, dtype="<u4")
        full_c0[nz_cur] = c0_nz
        full_c1[nz_cur] = c1_nz
        full_bits[nz_cur] = bits_nz
        payload = _pack_bc1_opstream(op_kind, c0_nz, c1_nz, bits_nz)
        return payload, (0, 0, w & ~1, h & ~1), out_u16, (full_c0, full_c1, full_bits)

    assert ref_blocks_u16 is not None
    # 优先与产生当前屏幕像素时的无损源块对比，消除静态毛绒块因 BC1 固有量化误差
    # 导致的每帧无效重编；未提供 ref_src_blocks_f32 时兼容退化为与重建块对比。
    cmp_ref_f32 = (
        ref_src_blocks_f32
        if ref_src_blocks_f32 is not None
        else _rgb565_to_rgb8_f32(ref_blocks_u16)
    )
    nz_ref = np.any(ref_blocks_u16 != 0, axis=1)
    blk_rmse = np.sqrt(np.mean((blks_f32 - cmp_ref_f32) ** 2, axis=(1, 2)))
    if roi_blk_mask is not None:
        th_arr = np.where(roi_blk_mask, min(rmse_thresh, roi_rmse_thresh), rmse_thresh)
    else:
        th_arr = rmse_thresh
    need = (blk_rmse > th_arr) | (nz_cur != nz_ref)
    to_zero = need & (~nz_cur)
    to_bc1 = need & nz_cur

    c0_raw, c1_raw, bits_raw, rec_raw = _encode_bc1_blocks_vec(blks_f32[to_bc1])
    # 零损失去冗余：若重编后的 BC1 像素与当前屏幕块逐比特一致，直接踢回 SKIP 零重传
    to_bc1_idx = np.flatnonzero(to_bc1)
    if to_bc1_idx.size > 0:
        real_chg = np.any(rec_raw != ref_blocks_u16[to_bc1_idx], axis=1)
        keep_idx = to_bc1_idx[real_chg]
        c0_u = c0_raw[real_chg]
        c1_u = c1_raw[real_chg]
        bits_u = bits_raw[real_chg]
        rec_u = rec_raw[real_chg]
    else:
        keep_idx = to_bc1_idx
        c0_u, c1_u, bits_u, rec_u = c0_raw, c1_raw, bits_raw, rec_raw

    op_kind = np.zeros(n_blk, dtype=np.uint8)
    op_kind[to_zero] = 1
    if keep_idx.size > 0:
        op_kind[keep_idx] = 2

    out_u16 = ref_blocks_u16.copy()
    if np.any(to_zero):
        out_u16[to_zero] = 0
    if keep_idx.size > 0:
        out_u16[keep_idx] = rec_u

    if ref_src_blocks_f32 is not None:
        if np.any(to_zero):
            ref_src_blocks_f32[to_zero] = 0.0
        if keep_idx.size > 0:
            ref_src_blocks_f32[keep_idx] = blks_f32[keep_idx]

    effective_need = to_zero.copy()
    if keep_idx.size > 0:
        effective_need[keep_idx] = True

    payload = _pack_bc1_opstream(op_kind, c0_u, c1_u, bits_u)
    dirty = _bc1_dirty_rect(effective_need, bw, bh, w, h, is_kf=False)
    if ref_bc1_tuple is not None:
        full_c0 = ref_bc1_tuple[0].copy()
        full_c1 = ref_bc1_tuple[1].copy()
        full_bits = ref_bc1_tuple[2].copy()
        if np.any(to_zero):
            full_c0[to_zero] = 0
            full_c1[to_zero] = 0
            full_bits[to_zero] = 0
        if keep_idx.size > 0:
            full_c0[keep_idx] = c0_u
            full_c1[keep_idx] = c1_u
            full_bits[keep_idx] = bits_u
        return payload, dirty, out_u16, (full_c0, full_c1, full_bits)
    return payload, dirty, out_u16, (c0_u, c1_u, bits_u)


def _bc1_dirty_rect(
    changed_blk: np.ndarray, bw: int, bh: int, w: int, h: int, *, is_kf: bool
) -> tuple[int, int, int, int]:
    if is_kf:
        return (0, 0, w & ~1, h & ~1)
    idxs = np.nonzero(changed_blk)[0]
    if idxs.size == 0:
        return (0, 0, 0, 0)
    bxs = idxs % bw
    bys = idxs // bw
    x0 = int(bxs.min()) * 4
    y0 = int(bys.min()) * 4
    x1 = min(w, (int(bxs.max()) + 1) * 4)
    y1 = min(h, (int(bys.max()) + 1) * 4)
    x0 &= ~1
    y0 &= ~1
    x1 = min(w, (x1 + 1) & ~1)
    y1 = min(h, (y1 + 1) & ~1)
    return (x0, y0, max(0, x1 - x0), max(0, y1 - y0))


def _bc1_blocks_to_u16_2d(blocks_u16: np.ndarray, w: int, h: int) -> np.ndarray:
    bw = (w + 3) // 4
    bh = (h + 3) // 4
    full = blocks_u16.reshape(bh, bw, 4, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)
    return np.ascontiguousarray(full[:h, :w], dtype="<u2")


def png_to_rgb565_u16(
    path: Path,
    *,
    edge: int,
    circle_mask: np.ndarray,
    black_floor: int = 6,
) -> np.ndarray:
    """将 466x466 无损 PNG 净化黑电平并量化为小端 RGB565 uint16 二维数组。"""
    with Image.open(path) as im:
        rgb = im.convert("RGB")
        if rgb.size != (edge, edge):
            rgb = rgb.resize((edge, edge), Image.Resampling.LANCZOS)
        arr = np.asarray(rgb, dtype=np.uint8)

    # 暗电平净化：三通道均 <= black_floor 的纯黑背景噪点直接归零，显著提升 SKIP 压缩比
    dark = (
        (arr[:, :, 0] <= black_floor)
        & (arr[:, :, 1] <= black_floor)
        & (arr[:, :, 2] <= black_floor)
    )
    keep = circle_mask & (~dark)

    r = np.where(keep, arr[:, :, 0], 0).astype(np.uint16)
    g = np.where(keep, arr[:, :, 1], 0).astype(np.uint16)
    b = np.where(keep, arr[:, :, 2], 0).astype(np.uint16)
    px = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    return np.ascontiguousarray(px, dtype="<u2")


def _build_roi_protect_mask(w: int, h: int) -> np.ndarray:
    """生成 466P 居中角色五官（双眼睫毛、鼻嘴）与胸口星核核心保护布尔掩码。"""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u = xx / float(w)
    v = yy / float(h)
    # 眼睛与嘴部五官核心区 + 胸口星核宝石核心区
    eyes_mouth = (((u - 0.50) / 0.23) ** 2 + ((v - 0.49) / 0.16) ** 2) <= 1.0
    pendant = (((u - 0.50) / 0.13) ** 2 + ((v - 0.76) / 0.12) ** 2) <= 1.0
    return eyes_mouth | pendant


def apply_temporal_denoise(
    cur: np.ndarray,
    ref: np.ndarray,
    *,
    thresh_rb: int = 1,
    thresh_g: int = 2,
    roi_mask: np.ndarray | None = None,
    roi_thresh_rb: int = 1,
    roi_thresh_g: int = 2,
) -> np.ndarray:
    """对连续差分帧施加视觉无损 RGB565 抗微抖动滤波（零累积误差，可选五官核心区严控）。"""
    if thresh_rb <= 0 and thresh_g <= 0:
        return cur

    cr = ((cur >> 11) & 0x1F).astype(np.int16)
    cg = ((cur >> 5) & 0x3F).astype(np.int16)
    cb = (cur & 0x1F).astype(np.int16)

    rr = ((ref >> 11) & 0x1F).astype(np.int16)
    rg = ((ref >> 5) & 0x3F).astype(np.int16)
    rb = (ref & 0x1F).astype(np.int16)

    dr = np.abs(cr - rr)
    dg = np.abs(cg - rg)
    db = np.abs(cb - rb)

    # 纯黑到非黑或非黑到纯黑的边界始终精确保留，不模糊轮廓
    same_black_state = (cur == 0) == (ref == 0)
    if roi_mask is None:
        close = same_black_state & (dr <= thresh_rb) & (dg <= thresh_g) & (db <= thresh_rb)
    else:
        trb_map = np.where(roi_mask, min(thresh_rb, roi_thresh_rb), thresh_rb)
        tg_map = np.where(roi_mask, min(thresh_g, roi_thresh_g), thresh_g)
        close = same_black_state & (dr <= trb_map) & (dg <= tg_map) & (db <= trb_map)
    return np.where(close, ref, cur).astype("<u2")


def encode_bbdv_frame(
    cur_2d: np.ndarray,
    ref_2d: np.ndarray | None,
) -> tuple[bytes, tuple[int, int, int, int]]:
    """将单帧编码为 BBDV01 字节码流，同时返回偶对齐脏矩形 (x, y, w, h)。"""
    h, w = cur_2d.shape
    is_keyframe = ref_2d is None
    if is_keyframe:
        same_2d = cur_2d == 0
        dirty_rect = (0, 0, w & ~1, h & ~1)
    else:
        same_2d = cur_2d == ref_2d
        diff_mask = ~same_2d
        ys, xs = np.nonzero(diff_mask)
        if xs.size == 0:
            dirty_rect = (0, 0, 0, 0)
        else:
            x0 = int(xs.min()) & ~1
            y0 = int(ys.min()) & ~1
            x1 = min(w, (int(xs.max()) + 2) & ~1)
            y1 = min(h, (int(ys.max()) + 2) & ~1)
            dirty_rect = (x0, y0, max(0, x1 - x0), max(0, y1 - y0))

    flat = cur_2d.ravel()
    same = same_2d.ravel()
    n_total = int(flat.size)

    # 使用 numpy 一次性找出所有同/异切换边界，避免 Python 逐像素遍历 217,156 次
    changes = np.empty(n_total + 1, dtype=bool)
    changes[0] = True
    changes[-1] = True
    changes[1:-1] = same[1:] != same[:-1]
    bounds = np.flatnonzero(changes)

    out = bytearray()
    raw_bytes = flat.tobytes()

    for seg_idx in range(bounds.size - 1):
        s0 = int(bounds[seg_idx])
        s1 = int(bounds[seg_idx + 1])
        seg_len = s1 - s0
        if same[s0]:
            rem = seg_len
            while rem > 0:
                if rem > 128:
                    chunk = min(rem, 65535)
                    out.append(0xFF)
                    out.append(chunk & 0xFF)
                    out.append((chunk >> 8) & 0xFF)
                    rem -= chunk
                else:
                    out.append(rem - 1)
                    rem = 0
            continue

        # 变化段内部再做同色游程切分（RUN vs LIT）
        sub = flat[s0:s1]
        if seg_len == 1:
            out.append(0xC0)
            off = s0 * 2
            out.extend(raw_bytes[off : off + 2])
            continue

        sub_chg = np.empty(seg_len + 1, dtype=bool)
        sub_chg[0] = True
        sub_chg[-1] = True
        sub_chg[1:-1] = sub[1:] != sub[:-1]
        r_bounds = np.flatnonzero(sub_chg)

        lit_start = -1
        lit_end = -1

        def _flush_lit() -> None:
            nonlocal lit_start, lit_end
            if lit_start < 0:
                return
            pos = lit_start
            while pos < lit_end:
                chunk = min(63, lit_end - pos)
                out.append(0xC0 | (chunk - 1))
                out.extend(raw_bytes[pos * 2 : (pos + chunk) * 2])
                pos += chunk
            lit_start = -1
            lit_end = -1

        for r_idx in range(r_bounds.size - 1):
            r0 = int(r_bounds[r_idx])
            r1 = int(r_bounds[r_idx + 1])
            rlen = r1 - r0
            g0 = s0 + r0
            if rlen >= 3:
                _flush_lit()
                val = int(sub[r0])
                lo = val & 0xFF
                hi = (val >> 8) & 0xFF
                rem = rlen
                while rem > 0:
                    chunk = min(64, rem)
                    out.append(0x80 | (chunk - 1))
                    out.append(lo)
                    out.append(hi)
                    rem -= chunk
            else:
                if lit_start < 0:
                    lit_start = g0
                lit_end = g0 + rlen
        _flush_lit()

    return bytes(out), dirty_rect


def build_bbdv_pack_bytes(
    *,
    pack_id: str,
    width: int,
    height: int,
    fps: int,
    clips: list[dict[str, Any]],
    frames: list[dict[str, Any]],
    mmu_hot_intro: int = 0,
    dedup_payloads: bool = True,
) -> bytes:
    """封装剪辑表、帧索引表与各帧载荷为 BBDV01 二进制容器（支持去重与 MMU 热点前置）。"""
    clip_count = len(clips)
    frame_count = len(frames)
    if clip_count == 0 or frame_count == 0:
        raise BbdvValidationError("empty_pack", "剪辑表与帧列表不能为空")
    if clip_count > BBDV_MAX_CLIPS:
        raise BbdvValidationError(
            "too_many_clips", f"剪辑槽位数 {clip_count} 超出上限 {BBDV_MAX_CLIPS}"
        )
    if frame_count > BBDV_MAX_FRAMES:
        raise BbdvValidationError(
            "too_many_frames", f"总帧数 {frame_count} 超出上限 {BBDV_MAX_FRAMES}"
        )

    frame_table_offset = BBDV_HEADER_BYTES + clip_count * BBDV_CLIP_DESC_BYTES
    data_offset = frame_table_offset + frame_count * BBDV_FRAME_DESC_BYTES

    clip_table = bytearray()
    for c in clips:
        cflags = int(c["flags"])
        if cflags & BBDV_CLIP_THREE_STAGE:
            loop_s = int(c["loop_start_rel"])
            loop_e = int(c["loop_end_rel"])
            tail_u32 = (loop_s & 0xFFFF) | ((loop_e & 0xFFFF) << 16)
        else:
            tail_u32 = 0
        clip_table.extend(
            struct.pack(
                "<HHIII",
                int(c["state_id"]),
                cflags,
                int(c["start_frame"]),
                int(c["frame_count"]),
                tail_u32,
            )
        )

    # 规划物理载荷写出顺序：若 mmu_hot_intro > 0，则在 idle(0) 与 idle_blink(6)
    # 之后紧接排入各活跃剪辑起势前 mmu_hot_intro 帧，完整落入前 3.875 MiB MMU 零拷贝区。
    write_order: list[int] = []
    placed = [False] * frame_count
    if mmu_hot_intro > 0:
        for st_prio in (0, 6):
            for c in clips:
                if int(c["state_id"]) == st_prio:
                    sf = int(c["start_frame"])
                    fc = int(c["frame_count"])
                    for idx in range(sf, sf + fc):
                        if not placed[idx]:
                            write_order.append(idx)
                            placed[idx] = True
        for rel in range(mmu_hot_intro):
            for c in clips:
                st = int(c["state_id"])
                if st in (0, 6):
                    continue
                sf = int(c["start_frame"])
                fc = int(c["frame_count"])
                if rel < fc:
                    idx = sf + rel
                    if not placed[idx]:
                        write_order.append(idx)
                        placed[idx] = True
    for idx in range(frame_count):
        if not placed[idx]:
            write_order.append(idx)
            placed[idx] = True

    frame_offsets = [0] * frame_count
    payload_blob = bytearray()
    payload_to_offset: dict[bytes, int] = {}
    max_frame_bytes = 0
    cur_off = data_offset

    for idx in write_order:
        payload: bytes = frames[idx]["payload"]
        plen = len(payload)
        if plen == 0 or plen > BBDV_MAX_FRAME_BYTES:
            raise BbdvValidationError("invalid_frame_size", f"单帧载荷尺寸异常: {plen} B")
        max_frame_bytes = max(max_frame_bytes, plen)
        if dedup_payloads and payload in payload_to_offset:
            frame_offsets[idx] = payload_to_offset[payload]
        else:
            frame_offsets[idx] = cur_off
            if dedup_payloads:
                payload_to_offset[payload] = cur_off
            payload_blob.extend(payload)
            cur_off += plen

    frame_table = bytearray()
    for idx, f in enumerate(frames):
        payload = f["payload"]
        plen = len(payload)
        crc = zlib.crc32(payload) & 0xFFFFFFFF
        dx, dy, dw, dh = f["dirty"]
        frame_table.extend(
            struct.pack(
                "<IIIHHHHHH",
                frame_offsets[idx],
                plen,
                crc,
                int(f["flags"]),
                int(dx),
                int(dy),
                int(dw),
                int(dh),
                0,
            )
        )

    total_bytes = cur_off
    if total_bytes > BBDV_MAX_PACK_BYTES:
        limit_mib = BBDV_MAX_PACK_BYTES // (1024 * 1024)
        raise BbdvValidationError(
            "pack_too_large",
            f"BBDV01 总体积 {total_bytes} B 超出 {limit_mib} MiB 分区上限",
        )

    table_crc32 = zlib.crc32(bytes(clip_table) + bytes(frame_table)) & 0xFFFFFFFF
    tag_bytes = pack_id.encode("ascii")[:16].ljust(16, b"\x00")
    header_prefix = (
        struct.pack(
            "<8sIHHHHIIIII",
            BBDV_MAGIC,
            total_bytes,
            width,
            height,
            fps,
            clip_count,
            frame_count,
            max_frame_bytes,
            frame_table_offset,
            data_offset,
            table_crc32,
        )
        + tag_bytes
        + struct.pack("<I", 0)
    )
    assert len(header_prefix) == 60
    header_crc32 = zlib.crc32(header_prefix) & 0xFFFFFFFF
    header = header_prefix + struct.pack("<I", header_crc32)
    assert len(header) == BBDV_HEADER_BYTES

    return header + bytes(clip_table) + bytes(frame_table) + bytes(payload_blob)


def compile_bbdv_c_lib(build_dir: Path) -> Path:
    """编译固件同源 C11 BBDV01 解码器共享库用于逐帧零误差往返校验。"""
    comp_dir = REPO_ROOT / "firmware" / "botbod-esp32" / "components" / "botbod_bbhd"
    inc_dir = comp_dir / "include"
    src_bbdv = comp_dir / "src" / "botbod_bbdv.c"
    src_bbhd = comp_dir / "src" / "botbod_bbhd_engine.c"
    build_dir.mkdir(parents=True, exist_ok=True)
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    lib_path = build_dir / f"libbotbod_bbdv{ext}"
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
        str(src_bbdv),
        str(src_bbhd),
        "-lm",
        "-o",
        str(lib_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"编译同源 C11 BBDV01 解码库失败:\n{proc.stderr}")
    return lib_path


def verify_bbdv_with_c_decoder(
    pack_bytes: bytes,
    expected_frames: list[np.ndarray],
    build_dir: Path,
) -> dict[str, Any]:
    """用固件同源 C11 解码器完整解析并逐帧比对全部像素，同时实测主机解帧耗时。"""
    lib_path = compile_bbdv_c_lib(build_dir)
    lib = ctypes.CDLL(str(lib_path))

    class _ClipDesc(ctypes.Structure):
        _fields_ = [
            ("state_id", ctypes.c_uint16),
            ("flags", ctypes.c_uint16),
            ("start_frame", ctypes.c_uint32),
            ("frame_count", ctypes.c_uint32),
            ("loop_start_rel", ctypes.c_uint16),
            ("loop_end_rel", ctypes.c_uint16),
        ]

    class _FrameDesc(ctypes.Structure):
        _fields_ = [
            ("data_offset", ctypes.c_uint32),
            ("data_bytes", ctypes.c_uint32),
            ("data_crc32", ctypes.c_uint32),
            ("flags", ctypes.c_uint16),
            ("dirty_x", ctypes.c_uint16),
            ("dirty_y", ctypes.c_uint16),
            ("dirty_w", ctypes.c_uint16),
            ("dirty_h", ctypes.c_uint16),
        ]

    class _Header(ctypes.Structure):
        _fields_ = [
            ("total_bytes", ctypes.c_uint32),
            ("width", ctypes.c_uint16),
            ("height", ctypes.c_uint16),
            ("fps", ctypes.c_uint16),
            ("clip_count", ctypes.c_uint16),
            ("frame_count", ctypes.c_uint32),
            ("max_frame_bytes", ctypes.c_uint32),
            ("frame_table_offset", ctypes.c_uint32),
            ("data_offset", ctypes.c_uint32),
            ("table_crc32", ctypes.c_uint32),
            ("pack_id", ctypes.c_char * 17),
            ("clips", _ClipDesc * BBDV_MAX_CLIPS),
        ]

    read_cb_t = ctypes.CFUNCTYPE(
        ctypes.c_bool, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p
    )

    lib.botbod_bbdv_open.argtypes = [
        read_cb_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(_Header),
        ctypes.POINTER(_FrameDesc),
        ctypes.c_size_t,
    ]
    lib.botbod_bbdv_open.restype = ctypes.c_bool

    lib.botbod_bbdv_decode_frame_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint16,
        ctypes.c_bool,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint16,
    ]
    lib.botbod_bbdv_decode_frame_ex.restype = ctypes.c_bool

    buf = (ctypes.c_uint8 * len(pack_bytes)).from_buffer_copy(pack_bytes)
    buf_addr = ctypes.addressof(buf)

    def _mem_read(off: int, dst: int, n: int, _ctx: int) -> bool:
        if off + n > len(pack_bytes):
            return False
        ctypes.memmove(dst, buf_addr + off, n)
        return True

    cb = read_cb_t(_mem_read)
    hdr = _Header()
    max_f = len(expected_frames)
    fdescs = (_FrameDesc * max_f)()
    if not lib.botbod_bbdv_open(cb, None, len(pack_bytes), ctypes.byref(hdr), fdescs, max_f):
        raise BbdvValidationError("c_open_failed", "同源 C11 botbod_bbdv_open 校验失败")

    if hdr.frame_count != len(expected_frames):
        raise BbdvValidationError("frame_count_mismatch", "C11 解析帧数不匹配")

    fb = np.zeros((hdr.height, hdr.width), dtype="<u2")
    fb_ptr = fb.ctypes.data

    t0 = time.perf_counter()
    for idx in range(hdr.frame_count):
        fd = fdescs[idx]
        ok = lib.botbod_bbdv_decode_frame_ex(
            buf_addr + fd.data_offset,
            fd.data_bytes,
            fd.flags,
            True,
            fd.data_crc32,
            fb_ptr,
            hdr.width,
            hdr.height,
        )
        if not ok:
            raise BbdvValidationError("c_decode_failed", f"第 {idx} 帧 C11 解码失败")
        if not np.array_equal(fb, expected_frames[idx]):
            diff_cnt = int(np.count_nonzero(fb != expected_frames[idx]))
            raise BbdvValidationError(
                "pixel_mismatch",
                f"第 {idx} 帧 C11 解码结果与编码参考帧存在 {diff_cnt} 像素差异",
            )
    dt_ms = (time.perf_counter() - t0) * 1000.0
    # 额外验证所有无缝闭环循环剪辑（兼容经典全段闭环与三段式起势/循环/收势闭环）
    seamless_checked = 0
    three_stage_checked = 0
    for c_idx in range(hdr.clip_count):
        clip = hdr.clips[c_idx]
        if (clip.flags & BBDV_CLIP_THREE_STAGE) and (clip.flags & BBDV_CLIP_SEAMLESS_LOOP):
            sf = clip.start_frame
            ls = sf + clip.loop_start_rel
            le = sf + clip.loop_end_rel
            if not np.array_equal(expected_frames[le], expected_frames[ls]):
                raise BbdvValidationError(
                    "three_stage_loop_mismatch",
                    f"三段式剪辑 {clip.state_id} 循环闭环尾帧与循环首帧不一致",
                )
            # 1. 验证循环回绕：从 loop_end_rel 直跳 loop_start_rel + 1 零误差
            fb[:, :] = expected_frames[le]
            fd_next = fdescs[ls + 1]
            ok_wrap = lib.botbod_bbdv_decode_frame_ex(
                buf_addr + fd_next.data_offset,
                fd_next.data_bytes,
                fd_next.flags,
                True,
                fd_next.data_crc32,
                fb_ptr,
                hdr.width,
                hdr.height,
            )
            if not ok_wrap or not np.array_equal(fb, expected_frames[ls + 1]):
                raise BbdvValidationError(
                    "three_stage_wrap_mismatch",
                    f"三段式剪辑 {clip.state_id} 循环回绕续解存在像素误差",
                )
            # 2. 验证优雅收势衔接：从 loop_end_rel 顺次续解 Outro 首帧零误差
            fb[:, :] = expected_frames[le]
            fd_outro = fdescs[le + 1]
            ok_outro = lib.botbod_bbdv_decode_frame_ex(
                buf_addr + fd_outro.data_offset,
                fd_outro.data_bytes,
                fd_outro.flags,
                True,
                fd_outro.data_crc32,
                fb_ptr,
                hdr.width,
                hdr.height,
            )
            if not ok_outro or not np.array_equal(fb, expected_frames[le + 1]):
                raise BbdvValidationError(
                    "three_stage_outro_mismatch",
                    f"三段式剪辑 {clip.state_id} 收势首帧续解存在像素误差",
                )
            seamless_checked += 1
            three_stage_checked += 1
        elif (clip.flags & BBDV_CLIP_SEAMLESS_LOOP) and clip.frame_count >= 3:
            sf = clip.start_frame
            last_idx = sf + clip.frame_count - 1
            if not np.array_equal(expected_frames[last_idx], expected_frames[sf]):
                raise BbdvValidationError(
                    "seamless_loop_mismatch",
                    f"剪辑 {clip.state_id} 闭环尾帧与首帧不一致",
                )
            fb[:, :] = expected_frames[last_idx]
            fd1 = fdescs[sf + 1]
            ok1 = lib.botbod_bbdv_decode_frame_ex(
                buf_addr + fd1.data_offset,
                fd1.data_bytes,
                fd1.flags,
                True,
                fd1.data_crc32,
                fb_ptr,
                hdr.width,
                hdr.height,
            )
            if not ok1 or not np.array_equal(fb, expected_frames[sf + 1]):
                raise BbdvValidationError(
                    "seamless_loop_wrap_mismatch",
                    f"剪辑 {clip.state_id} 无缝回绕续解第 1 帧存在像素误差",
                )
            seamless_checked += 1

    return {
        "verified_frames": int(hdr.frame_count),
        "seamless_loop_clips_verified": seamless_checked,
        "three_stage_clips_verified": three_stage_checked,
        "host_total_decode_ms": round(dt_ms, 2),
        "host_avg_decode_us": round((dt_ms * 1000.0) / max(1, hdr.frame_count), 1),
    }


def pack_frames_dir(
    frames_root: Path,
    out_bbdv: Path,
    *,
    pack_id: str = "bod-capsule-3d",
    edge: int = 466,
    fps: int = 30,
    thresh_rb: int = 1,
    thresh_g: int = 2,
    black_floor: int = 6,
    circle_outer: float = 0.945,
    codec: str = "rle",
    bc1_rmse: float = 3.2,
    idle_pose_axis: bool = False,
    roi_protect: bool = False,
    smooth_loop_tail: int = 0,
    seamless_loop: bool = True,
    mmu_hot_intro: int = 8,
    verify_c: bool = True,
    manifest_out: Path | None = None,
) -> dict[str, Any]:
    """扫描 PNG 帧目录，编码为 BBDV01 差分流（支持 rle/bc1 与陀螺仪姿态轴）并校验。"""
    if codec not in ("rle", "bc1"):
        raise ValueError(f"不支持的编码模式: {codec}")
    circle_mask = _build_circle_mask(edge, edge, r_outer=circle_outer)
    roi_mask = _build_roi_protect_mask(edge, edge) if roi_protect else None
    roi_blk_mask: np.ndarray | None = None
    if codec == "bc1" and roi_mask is not None:
        bw = (edge + 3) // 4
        bh = (edge + 3) // 4
        pad_m = np.zeros((bh * 4, bw * 4), dtype=bool)
        pad_m[:edge, :edge] = roi_mask
        roi_blk_mask = np.any(
            pad_m.reshape(bh, 4, bw, 4).transpose(0, 2, 1, 3).reshape(-1, 16), axis=1
        )

    # 若存在 clips_meta.json 则自动读取三段式剪辑切分信息（起势/循环/收势帧数）与可选扩展槽位定义
    stage_meta_map: dict[str, dict[str, int]] = {}
    clip_meta_extra: dict[str, dict[str, Any]] = {}
    meta_file = frames_root / "clips_meta.json"
    if meta_file.is_file():
        raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if isinstance(raw_meta, dict):
            clips_obj = raw_meta.get("clips", raw_meta)
            if isinstance(clips_obj, dict):
                for cname, cinfo in clips_obj.items():
                    if isinstance(cinfo, dict):
                        clip_meta_extra[cname] = cinfo
                        intro_n = int(cinfo.get("intro_frames", 0))
                        outro_n = int(cinfo.get("outro_frames", 0))
                        loop_n = int(cinfo.get("loop_frames", 0))
                        if intro_n > 0 and outro_n > 0 and loop_n >= 2:
                            stage_meta_map[cname] = {
                                "intro_frames": intro_n,
                                "loop_frames": loop_n,
                                "outro_frames": outro_n,
                            }

    # 若存在 idle_blink 则紧随 idle 打包至 state_id=6，
    # 与 idle 一同落入前 3.875 MiB 硬件 MMU 零拷贝区；随后按序纳入 7..23 扩展活体剪辑槽位
    clip_plan: list[tuple[int, str, bool, bool]] = []
    used_names: set[str] = set()
    used_ids: set[int] = set()
    for state_id, clip_name, is_loop in CLIP_ORDER:
        is_pose_axis = bool(idle_pose_axis and clip_name == "idle")
        clip_plan.append((state_id, clip_name, (False if is_pose_axis else is_loop), is_pose_axis))
        used_names.add(clip_name)
        used_ids.add(state_id)
        if clip_name == "idle" and (frames_root / "idle_blink").is_dir():
            if list((frames_root / "idle_blink").glob("frame_*.png")):
                clip_plan.append((6, "idle_blink", False, False))
                used_names.add("idle_blink")
                used_ids.add(6)

    for ext_id, ext_name, ext_loop in EXTENDED_CLIP_ORDER:
        cdir = frames_root / ext_name
        if cdir.is_dir() and list(cdir.glob("frame_*.png")):
            cinfo = clip_meta_extra.get(ext_name, {})
            sid = int(cinfo.get("state_id", ext_id))
            loop_flag = bool(cinfo.get("is_loop", ext_loop))
            if sid in used_ids:
                raise BbdvValidationError(
                    "dup_clip_id", f"扩展剪辑 state_id={sid} 冲突: {ext_name}"
                )
            clip_plan.append((sid, ext_name, loop_flag, False))
            used_names.add(ext_name)
            used_ids.add(sid)

    # 支持在 clips_meta.json 中自定义追加其余 7..23 扩展剪辑
    extra_custom: list[tuple[int, str, bool]] = []
    for cname, cinfo in clip_meta_extra.items():
        if cname in used_names:
            continue
        if "state_id" not in cinfo:
            continue
        sid = int(cinfo["state_id"])
        if sid < 7 or sid >= BBDV_MAX_CLIPS:
            raise BbdvValidationError(
                "invalid_clip_id",
                f"扩展剪辑 {cname} state_id={sid} 超出 [7..{BBDV_MAX_CLIPS - 1}]",
            )
        cdir = frames_root / cname
        if cdir.is_dir() and list(cdir.glob("frame_*.png")):
            if sid in used_ids:
                raise BbdvValidationError("dup_clip_id", f"自定义剪辑 state_id={sid} 冲突: {cname}")
            extra_custom.append((sid, cname, bool(cinfo.get("is_loop", False))))
            used_names.add(cname)
            used_ids.add(sid)
    for sid, cname, loop_flag in sorted(extra_custom, key=lambda x: x[0]):
        clip_plan.append((sid, cname, loop_flag, False))

    clips_meta: list[dict[str, Any]] = []
    frames_meta: list[dict[str, Any]] = []
    expected_frames: list[np.ndarray] = []

    for state_id, clip_name, is_loop, is_pose_axis in clip_plan:
        clip_dir = frames_root / clip_name
        pngs = sorted(clip_dir.glob("frame_*.png"))
        if not pngs:
            raise BbdvValidationError("missing_clip_frames", f"未找到剪辑帧目录: {clip_dir}")

        stage_info = stage_meta_map.get(clip_name)
        is_three_stage = bool(
            is_loop
            and seamless_loop
            and not is_pose_axis
            and stage_info is not None
            and (
                stage_info["intro_frames"] + stage_info["loop_frames"] + stage_info["outro_frames"]
                == len(pngs)
            )
        )
        intro_n = stage_info["intro_frames"] if is_three_stage and stage_info else 0
        loop_n = stage_info["loop_frames"] if is_three_stage and stage_info else len(pngs)
        loop_anchor_idx = intro_n if is_three_stage else 0
        loop_last_png_idx = (intro_n + loop_n - 1) if is_three_stage else (len(pngs) - 1)

        start_idx = len(frames_meta)
        loop_u16: np.ndarray | None = None
        ref_2d: np.ndarray | None = None
        loop_bc1_blocks: np.ndarray | None = None
        loop_bc1_tuple: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        loop_src_blks: np.ndarray | None = None
        ref_bc1_blocks: np.ndarray | None = None
        ref_bc1_tuple: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        ref_src_blks: np.ndarray | None = None
        clip_bytes = 0
        loop_start_rel = 0
        loop_end_rel = 0

        bw_bc1 = (edge + 3) // 4
        bh_bc1 = (edge + 3) // 4

        for f_idx, png_path in enumerate(pngs):
            # 三段式剪辑的核心循环首帧（loop_anchor_idx）同步设为独立关键帧：
            # 1) 正常核心循环仍从 loop_end_rel 直跳 loop_start_rel+1，零额外开销；
            # 2) 工作态插播子动作（work_coffee / work_ponder）播完可直接跳回 loop_start_rel，
            #    绝对零像素漂移且借助跨帧内容去重与子动作第 0 帧共享同一载荷，0 体积膨胀！
            force_kf = (f_idx == 0) or is_pose_axis or (is_three_stage and f_idx == loop_anchor_idx)
            if codec == "bc1":
                rgb8 = _png_to_clean_rgb8(
                    png_path, edge=edge, circle_mask=circle_mask, black_floor=black_floor
                )
                if force_kf:
                    payload, dirty, cur_blks, f_tup = encode_bc1_frame(
                        rgb8, None, rmse_thresh=bc1_rmse, roi_blk_mask=roi_blk_mask
                    )
                    flags = BBDV_FRAME_KEYFRAME | BBDV_FRAME_BC1
                    pad_src = np.zeros((bh_bc1 * 4, bw_bc1 * 4, 3), dtype=np.float32)
                    pad_src[:edge, :edge, :] = rgb8.astype(np.float32)
                    ref_src_blks = (
                        pad_src.reshape(bh_bc1, 4, bw_bc1, 4, 3)
                        .transpose(0, 2, 1, 3, 4)
                        .reshape(-1, 16, 3)
                    )
                else:
                    assert ref_bc1_blocks is not None
                    eff_rmse = bc1_rmse
                    if is_loop and seamless_loop and smooth_loop_tail > 0:
                        if loop_anchor_idx <= f_idx <= loop_last_png_idx:
                            rem = loop_last_png_idx - f_idx
                            if rem < smooth_loop_tail:
                                eff_rmse = bc1_rmse * (
                                    0.35 + 0.65 * (rem / float(smooth_loop_tail))
                                )
                    payload, dirty, cur_blks, f_tup = encode_bc1_frame(
                        rgb8,
                        ref_bc1_blocks,
                        rmse_thresh=eff_rmse,
                        roi_blk_mask=roi_blk_mask,
                        ref_bc1_tuple=ref_bc1_tuple,
                        ref_src_blocks_f32=ref_src_blks,
                    )
                    flags = BBDV_FRAME_BC1
                ref_bc1_blocks = cur_blks
                ref_bc1_tuple = f_tup
                cur_u16 = _bc1_blocks_to_u16_2d(cur_blks, edge, edge)
                if f_idx == loop_anchor_idx:
                    loop_u16 = cur_u16
                    loop_bc1_blocks = cur_blks.copy()
                    loop_bc1_tuple = (f_tup[0].copy(), f_tup[1].copy(), f_tup[2].copy())
                    assert ref_src_blks is not None
                    loop_src_blks = ref_src_blks.copy()
            else:
                raw_u16 = png_to_rgb565_u16(
                    png_path, edge=edge, circle_mask=circle_mask, black_floor=black_floor
                )
                if force_kf:
                    cur_u16 = raw_u16
                    payload, dirty = encode_bbdv_frame(cur_u16, None)
                    flags = BBDV_FRAME_KEYFRAME
                else:
                    assert ref_2d is not None
                    eff_rb, eff_g = thresh_rb, thresh_g
                    # 对循环尾段线性收敛去抖阈值，分摊首尾量化残差并消除闭环回绕字节尖峰
                    if is_loop and seamless_loop and smooth_loop_tail > 0:
                        if loop_anchor_idx <= f_idx <= loop_last_png_idx:
                            remain = loop_last_png_idx - f_idx
                            if remain < smooth_loop_tail:
                                scale = remain / float(smooth_loop_tail)
                                eff_rb = int(round(thresh_rb * scale))
                                eff_g = int(round(thresh_g * scale))
                    cur_u16 = apply_temporal_denoise(
                        raw_u16,
                        ref_2d,
                        thresh_rb=eff_rb,
                        thresh_g=eff_g,
                        roi_mask=roi_mask,
                    )
                    payload, dirty = encode_bbdv_frame(cur_u16, ref_2d)
                    flags = 0
                ref_2d = cur_u16
                if f_idx == loop_anchor_idx:
                    loop_u16 = cur_u16.copy()

            expected_frames.append(cur_u16)
            frames_meta.append({"payload": payload, "flags": flags, "dirty": dirty})
            clip_bytes += len(payload)

            # 三段式剪辑在核心循环最后一帧之后立即插入精确闭环回绕差分帧，随后紧接 Outro 段
            if is_three_stage and f_idx == loop_last_png_idx and loop_u16 is not None:
                if codec == "bc1":
                    assert ref_bc1_blocks is not None
                    assert loop_bc1_blocks is not None
                    assert loop_bc1_tuple is not None
                    wrap_payload, wrap_dirty, wrap_blks, wrap_tup = encode_bc1_frame(
                        np.zeros((edge, edge, 3), dtype=np.uint8),
                        ref_bc1_blocks,
                        force_exact_u16_blocks=loop_bc1_blocks,
                        force_exact_bc1_tuple=loop_bc1_tuple,
                    )
                    wrap_flags = BBDV_FRAME_BC1
                    ref_bc1_blocks = wrap_blks
                    ref_bc1_tuple = wrap_tup
                    assert loop_src_blks is not None
                    ref_src_blks = loop_src_blks.copy()
                else:
                    assert ref_2d is not None
                    wrap_payload, wrap_dirty = encode_bbdv_frame(loop_u16, ref_2d)
                    wrap_flags = 0
                    ref_2d = loop_u16
                loop_start_rel = intro_n
                loop_end_rel = intro_n + loop_n
                expected_frames.append(loop_u16)
                frames_meta.append(
                    {"payload": wrap_payload, "flags": wrap_flags, "dirty": wrap_dirty}
                )
                clip_bytes += len(wrap_payload)

        clip_flags = (BBDV_CLIP_POSE_AXIS if is_pose_axis else (BBDV_CLIP_LOOP if is_loop else 0))
        clip_frame_cnt = len(frames_meta) - start_idx
        if is_three_stage:
            clip_flags |= BBDV_CLIP_SEAMLESS_LOOP | BBDV_CLIP_THREE_STAGE
        elif is_loop and seamless_loop and len(pngs) >= 2 and loop_u16 is not None:
            # 经典全段循环剪辑：末尾追加 F_{N-1}->F_0 闭环差分尾帧
            if codec == "bc1":
                assert ref_bc1_blocks is not None
                assert loop_bc1_blocks is not None
                assert loop_bc1_tuple is not None
                wrap_payload, wrap_dirty, _, _ = encode_bc1_frame(
                    np.zeros((edge, edge, 3), dtype=np.uint8),
                    ref_bc1_blocks,
                    force_exact_u16_blocks=loop_bc1_blocks,
                    force_exact_bc1_tuple=loop_bc1_tuple,
                )
                wrap_flags = BBDV_FRAME_BC1
            else:
                assert ref_2d is not None
                wrap_payload, wrap_dirty = encode_bbdv_frame(loop_u16, ref_2d)
                wrap_flags = 0
            expected_frames.append(loop_u16)
            frames_meta.append({"payload": wrap_payload, "flags": wrap_flags, "dirty": wrap_dirty})
            clip_bytes += len(wrap_payload)
            clip_frame_cnt += 1
            clip_flags |= BBDV_CLIP_SEAMLESS_LOOP

        clip_entry: dict[str, Any] = {
            "state_id": state_id,
            "name": clip_name,
            "flags": clip_flags,
            "start_frame": start_idx,
            "frame_count": clip_frame_cnt,
            "bytes": clip_bytes,
        }
        if is_three_stage:
            clip_entry["loop_start_rel"] = loop_start_rel
            clip_entry["loop_end_rel"] = loop_end_rel
        clips_meta.append(clip_entry)

    pack_bytes = build_bbdv_pack_bytes(
        pack_id=pack_id,
        width=edge,
        height=edge,
        fps=fps,
        clips=clips_meta,
        frames=frames_meta,
        mmu_hot_intro=mmu_hot_intro,
        dedup_payloads=True,
    )
    _atomic_write_bytes(out_bbdv, pack_bytes)

    kf_sizes = [len(f["payload"]) for f in frames_meta if f["flags"] & BBDV_FRAME_KEYFRAME]
    delta_sizes = [len(f["payload"]) for f in frames_meta if not (f["flags"] & BBDV_FRAME_KEYFRAME)]

    # 统计前 3.875 MiB（0x003E0000 B）24-bit 硬件 MMU 零拷贝区命中情况与内容去重节流
    mmu_limit_bytes = 0x003E0000
    ft_off = BBDV_HEADER_BYTES + len(clips_meta) * BBDV_CLIP_DESC_BYTES
    mmu_hit_clips: dict[str, int] = {}
    mmu_hit_total = 0
    raw_payload_sum = sum(len(f["payload"]) for f in frames_meta)
    data_off_pack = ft_off + len(frames_meta) * BBDV_FRAME_DESC_BYTES
    dedup_saved = max(0, (data_off_pack + raw_payload_sum) - len(pack_bytes))
    for c in clips_meta:
        sf = int(c["start_frame"])
        fc = int(c["frame_count"])
        hit_n = 0
        for rel in range(fc):
            off, plen = struct.unpack_from(
                "<II", pack_bytes, ft_off + (sf + rel) * BBDV_FRAME_DESC_BYTES
            )
            if off + plen <= mmu_limit_bytes:
                hit_n += 1
        mmu_hit_clips[str(c["name"])] = hit_n
        mmu_hit_total += hit_n

    c_ver: dict[str, Any] | None = None
    if verify_c:
        c_ver = verify_bbdv_with_c_decoder(
            pack_bytes, expected_frames, ASSETS_DIR / "build" / "bbdv_verify"
        )

    report: dict[str, Any] = {
        "format": "BBDV01",
        "pack_id": pack_id,
        "width": edge,
        "height": edge,
        "fps": fps,
        "total_bytes": len(pack_bytes),
        "total_mb": round(len(pack_bytes) / (1024.0 * 1024.0), 3),
        "pack_sha256": hashlib.sha256(pack_bytes).hexdigest(),
        "clip_count": len(clips_meta),
        "frame_count": len(frames_meta),
        "max_frame_bytes": max(len(f["payload"]) for f in frames_meta),
        "avg_keyframe_bytes": int(round(sum(kf_sizes) / max(1, len(kf_sizes)))),
        "avg_delta_bytes": int(round(sum(delta_sizes) / max(1, len(delta_sizes)))),
        "raw_uncompressed_mb": round(
            (len(frames_meta) * edge * edge * 2) / (1024.0 * 1024.0), 2
        ),
        "compression_ratio": round(
            (len(frames_meta) * edge * edge * 2) / max(1, len(pack_bytes)), 2
        ),
        "denoise": {"thresh_rb": thresh_rb, "thresh_g": thresh_g, "black_floor": black_floor},
        "dedup_saved_bytes": dedup_saved,
        "mmu_3875mib_hit": {
            "limit_bytes": mmu_limit_bytes,
            "hit_frames": mmu_hit_total,
            "by_clip": mmu_hit_clips,
        },
        "clips": clips_meta,
        "c_verified": c_ver,
    }
    if manifest_out is not None:
        manifest_out.parent.mkdir(parents=True, exist_ok=True)
        manifest_out.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 BotBod 466P 电影级 3D 差分流 (BBDV01)")
    parser.add_argument(
        "--frames-dir",
        type=Path,
        required=True,
        help="包含 6 个剪辑子目录的帧根目录",
    )
    parser.add_argument("--out", type=Path, required=True, help="输出 .bbdv 路径")
    parser.add_argument("--manifest", type=Path, default=None, help="可选输出统计清单 JSON 路径")
    parser.add_argument("--pack-id", default="bod-capsule-3d", help="外观包标识")
    parser.add_argument("--edge", type=int, default=466, help="目标边长（默认 466）")
    parser.add_argument("--fps", type=int, default=30, help="播放帧率（默认 30）")
    parser.add_argument("--thresh-rb", type=int, default=1, help="红蓝 5 位通道去抖阈值")
    parser.add_argument("--thresh-g", type=int, default=2, help="绿 6 位通道去抖阈值")
    parser.add_argument("--black-floor", type=int, default=6, help="纯黑背景暗电平净化阈值")
    parser.add_argument(
        "--circle-outer", type=float, default=0.945, help="圆屏纯黑安全区外半径比例"
    )
    parser.add_argument(
        "--codec",
        choices=("rle", "bc1"),
        default="rle",
        help="帧编码器：rle（像素级差分）或 bc1（4x4 块级 4 色超清差分，毛发高压缩）",
    )
    parser.add_argument(
        "--bc1-rmse", type=float, default=3.2, help="BC1 静止块跳过 RMSE 阈值（0..255）"
    )
    parser.add_argument(
        "--idle-pose-axis",
        action="store_true",
        help="将 idle 剪辑打包为全独立关键帧连续姿态谱（供陀螺仪双向 60 FPS 实时寻帧）",
    )
    parser.add_argument("--roi-protect", action="store_true", help="锁定五官与星核核心区严控精度")
    parser.add_argument(
        "--smooth-loop-tail",
        type=int,
        default=0,
        help="循环剪辑尾段平滑收敛帧数（消除闭环回绕尾帧字节尖峰）",
    )
    parser.add_argument(
        "--mmu-hot-intro",
        type=int,
        default=8,
        help="将各活跃剪辑起势前 N 帧前置排入 24-bit 硬件 MMU 零拷贝区（0 表示按原序）",
    )
    parser.add_argument("--no-c-verify", action="store_true", help="跳过同源 C11 逐帧核验")
    args = parser.parse_args(argv)

    rep = pack_frames_dir(
        args.frames_dir,
        args.out,
        pack_id=args.pack_id,
        edge=args.edge,
        fps=args.fps,
        thresh_rb=args.thresh_rb,
        thresh_g=args.thresh_g,
        black_floor=args.black_floor,
        circle_outer=args.circle_outer,
        codec=args.codec,
        bc1_rmse=args.bc1_rmse,
        idle_pose_axis=args.idle_pose_axis,
        roi_protect=args.roi_protect,
        smooth_loop_tail=args.smooth_loop_tail,
        mmu_hot_intro=args.mmu_hot_intro,
        verify_c=not args.no_c_verify,
        manifest_out=args.manifest,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
