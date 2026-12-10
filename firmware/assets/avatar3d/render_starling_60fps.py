#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 毛绒小棕（Starling）466x466 原生 60 FPS 电影级分层骨骼连续变形渲染管线（V2）。

核心架构突破：
  1. Live2D / 皮克斯 2.5D 分层柔体骨骼解耦：
     - 将 12 张 1024P 原画按冰青色度 + 解剖圆弧精确拆分为「独立左耳柔体层」「独立右耳柔体层
       （含唤醒态高翘右耳专属层）」「连续头身躯干主层（含耳根无缝衔接重叠边）」；
     - 双耳在独立纯黑画布上先绕耳根枢轴做二阶鞭梢柔性弯曲甩摆（±20° 零折叠、零浮空毛团、
       零波浪豁口、零眼角脸颊拉伸），再完整继承头部歪头/点头/凑近与全身呼吸挤压拉伸；
     - 合成时由圆润毛茸茸的头身主层软羽化压在双耳耳根前侧，呈现真 3D 立体遮挡层次；
  2. 2x 超采样（932x932）48x48 弹性网格 + Lanczos 一步抗锯齿下采样至 466x466，
     源头保边精修、取消逐帧振铃锐化，兼得根根分明的微绒毛锐度与极高 BBDV01 差分压缩比；
  3. 皮克斯级「起势 -> 歪头甩耳 -> 卖萌微停 -> 二次回弹」节奏曲线与 60 FPS 生物动力学微表情，
     5 个循环剪辑严格 C1 首尾无缝闭环，庆祝态单次蓄力纵跃爆发。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
ASSETS_DIR = AVATAR3D_DIR.parent
DEFAULT_SRC_DIR = ASSETS_DIR / "src" / "starling"

# 7 态原生 60 FPS 三段式剪辑规划（61 帧姿态谱 + 16 帧眨眼 + 4 三段式循环 + 1 庆祝）：
# - (clip_name, render_frames, is_loop, intro_frames, outro_frames)
# - idle (61 帧全独立关键帧, ~2.53 MiB) + idle_blink (16 帧, ~0.45 MiB) 共 ~2.98 MiB，
#   100% 全部落入微雪 1.75C 前 3.875 MiB 24-bit 硬件 MMU 零拷贝直读区间！
# - 4 个循环态统一为「起势(Intro) -> 核心无缝闭环循环(Loop) -> 收势(Outro)」三段式结构，
#   首尾帧与 idle #30 全局中立基准姿态像素级严丝合缝，打包总计 469 帧 <= 19.00 MiB。
CLIP_SPECS_60FPS: tuple[tuple[str, int, bool, int, int], ...] = (
    ("idle", 61, False, 0, 0),
    ("idle_blink", 16, False, 0, 0),
    ("waking", 76, True, 12, 12),
    ("working", 94, True, 12, 12),
    ("making_something", 78, True, 10, 10),
    ("waiting_for_subagents", 70, True, 12, 12),
    ("milestone_level_up", 70, False, 0, 0),
)

# 唯一全局中立基准姿态常量（严格锁定 idle #30，供全动作起势/收势像素级严丝合缝对齐）
NEUTRAL_SMILE_W = 0.24
NEUTRAL_GLOW_COLOR: tuple[int, int, int] = (165, 238, 255)
NEUTRAL_GLOW_INTENSITY = 0.16
NEUTRAL_CHIN_LIFT = 0.06
NEUTRAL_EYE_TWINKLE = 0.14

# 0.805 构图比例：圆屏内饱满大气、大歪头大甩耳耳尖 100% 完整舒展零裁切，四周 AMOLED 纯黑深邃
CONTENT_SCALE = 0.805
CONTENT_OFFSET_Y = 0.014


def _map_pt(x_src: float, y_src: float) -> tuple[float, float]:
    """将 1024x1024 原图归一化坐标映射至构图后画布归一化坐标。"""
    return (
        0.5 + (x_src - 0.5) * CONTENT_SCALE,
        0.5 + (y_src - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y,
    )


STAR_CENTER = _map_pt(0.497, 0.800)
LEFT_EYE_C = _map_pt(0.352, 0.426)
RIGHT_EYE_C = _map_pt(0.647, 0.429)
NECK_PIVOT = _map_pt(0.500, 0.672)
BODY_ANCHOR = _map_pt(0.500, 0.785)
L_EAR_PIVOT = _map_pt(0.242, 0.278)
R_EAR_PIVOT = _map_pt(0.758, 0.278)
R_EAR_UP_PIVOT = _map_pt(0.688, 0.236)
CURL_PIVOT = _map_pt(0.500, 0.258)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _smoothstep_scalar(e0: float, e1: float, x: float) -> float:
    if e1 == e0:
        return 0.0 if x < e0 else 1.0
    t = _clamp01((x - e0) / (e1 - e0))
    return t * t * (3.0 - 2.0 * t)


def _smoothstep_np(e0: float, e1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _pulse(u: float, start: float, end: float) -> float:
    """在区间 [start, end] 内返回 C1 连续平滑钟形脉冲（首尾及导数均归零）。"""
    if u <= start or u >= end:
        return 0.0
    t = (u - start) / (end - start)
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * t)


def _trapezoid(u: float, t0: float, t1: float, t2: float, t3: float) -> float:
    """C1 平滑梯形包络（支持卖萌短暂停韵与自然音节停顿）。"""
    if u <= t0 or u >= t3:
        return 0.0
    if u < t1:
        return _smoothstep_scalar(t0, t1, u)
    if u <= t2:
        return 1.0
    return 1.0 - _smoothstep_scalar(t2, t3, u)


def _cyclic_pulse(u: float, start: float, end: float) -> float:
    """支持跨 0/1 边界无缝回绕的周期平滑钟形脉冲，保障滞后甩耳严格 C1 闭环。"""
    span = end - start
    if span <= 1e-6:
        return 0.0
    d = (u - start) % 1.0
    if d >= span:
        return 0.0
    t = d / span
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * t)


def _cyclic_trapezoid(u: float, t0: float, t1: float, t2: float, t3: float) -> float:
    """支持跨 0/1 边界无缝回绕的周期平滑梯形波。"""
    span = t3 - t0
    if span <= 1e-6:
        return 0.0
    d = (u - t0) % 1.0
    if d >= span:
        return 0.0
    return _trapezoid(t0 + d, t0, t1, t2, t3)


def _blink_curve(u: float, center: float, half_span: float = 0.055) -> tuple[float, float]:
    """真实生物动力学眨眼权重 (w_half, w_full)：闭眼快、全闭微停、睁眼柔顺。"""
    t0 = center - half_span * 0.85
    t_cs = center - half_span * 0.22
    t_ce = center + half_span * 0.16
    t1 = center + half_span * 1.15
    if u <= t0 or u >= t1:
        return 0.0, 0.0
    if u < t_cs:
        p = (u - t0) / max(1e-6, t_cs - t0)
        if p < 0.52:
            return _smoothstep_scalar(0.0, 0.52, p), 0.0
        wf = _smoothstep_scalar(0.52, 1.0, p)
        return 1.0 - wf, wf
    if u <= t_ce:
        return 0.0, 1.0
    p = (u - t_ce) / max(1e-6, t1 - t_ce)
    if p < 0.45:
        wf = 1.0 - _smoothstep_scalar(0.0, 0.45, p)
        return 1.0 - wf, wf
    return 1.0 - _smoothstep_scalar(0.45, 1.0, p), 0.0


@dataclass(frozen=True)
class WarpParams:
    """单帧分层骨骼连续弹性变形参数。"""

    bob_y: float = 0.0
    sway_x: float = 0.0
    stretch: float = 0.0
    breath: float = 0.0
    head_tilt_deg: float = 0.0
    head_nod_y: float = 0.0
    head_shift_x: float = 0.0
    head_zoom: float = 0.0
    left_ear_deg: float = 0.0
    left_ear_whip_deg: float = 0.0
    right_ear_deg: float = 0.0
    right_ear_whip_deg: float = 0.0
    right_ear_scale: float = 1.0
    right_ear_shift_x: float = 0.0
    right_ear_shift_y: float = 0.0
    right_ear_raised: bool = False
    curl_deg: float = 0.0
    pendant_lift: float = 0.0
    cheek_puff: float = 0.0
    fur_wave_phase: float = 0.0
    fur_wave_amp: float = 0.0


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_color(
    c0: tuple[int, int, int], c1: tuple[int, int, int], t: float
) -> tuple[int, int, int]:
    tt = _clamp01(t)
    return (
        int(round(c0[0] + (c1[0] - c0[0]) * tt)),
        int(round(c0[1] + (c1[1] - c0[1]) * tt)),
        int(round(c0[2] + (c1[2] - c0[2]) * tt)),
    )


def _lerp_warp_params(
    p0: WarpParams, p1: WarpParams, t: float, *, right_ear_raised: bool = False
) -> WarpParams:
    """对两组分层骨骼连续变形参数做线性插值（支持起势/收势严格 C1 衔接）。"""
    tt = _clamp01(t)
    return WarpParams(
        bob_y=_lerp(p0.bob_y, p1.bob_y, tt),
        sway_x=_lerp(p0.sway_x, p1.sway_x, tt),
        stretch=_lerp(p0.stretch, p1.stretch, tt),
        breath=_lerp(p0.breath, p1.breath, tt),
        head_tilt_deg=_lerp(p0.head_tilt_deg, p1.head_tilt_deg, tt),
        head_nod_y=_lerp(p0.head_nod_y, p1.head_nod_y, tt),
        head_shift_x=_lerp(p0.head_shift_x, p1.head_shift_x, tt),
        head_zoom=_lerp(p0.head_zoom, p1.head_zoom, tt),
        left_ear_deg=_lerp(p0.left_ear_deg, p1.left_ear_deg, tt),
        left_ear_whip_deg=_lerp(p0.left_ear_whip_deg, p1.left_ear_whip_deg, tt),
        right_ear_deg=_lerp(p0.right_ear_deg, p1.right_ear_deg, tt),
        right_ear_whip_deg=_lerp(p0.right_ear_whip_deg, p1.right_ear_whip_deg, tt),
        right_ear_scale=_lerp(p0.right_ear_scale, p1.right_ear_scale, tt),
        right_ear_shift_x=_lerp(p0.right_ear_shift_x, p1.right_ear_shift_x, tt),
        right_ear_shift_y=_lerp(p0.right_ear_shift_y, p1.right_ear_shift_y, tt),
        right_ear_raised=right_ear_raised,
        curl_deg=_lerp(p0.curl_deg, p1.curl_deg, tt),
        pendant_lift=_lerp(p0.pendant_lift, p1.pendant_lift, tt),
        cheek_puff=_lerp(p0.cheek_puff, p1.cheek_puff, tt),
        fur_wave_phase=p1.fur_wave_phase,
        fur_wave_amp=_lerp(p0.fur_wave_amp, p1.fur_wave_amp, tt),
    )


NEUTRAL_PARAMS = WarpParams(cheek_puff=0.32 * NEUTRAL_SMILE_W)


def _build_neutral_base_img(
    anchors: dict[str, Image.Image], masks: dict[str, Image.Image]
) -> Image.Image:
    """构造与 idle #30 逐像素完全一致的全局中立基准微表情底图。"""
    img = _blend_masked(
        anchors["master"], anchors["smile_deep"], masks["face_lower"], NEUTRAL_SMILE_W * 0.85
    )
    img = _blend_masked(img, anchors["smile_deep"], masks["eyes"], NEUTRAL_SMILE_W * 0.25)
    img = _blend_masked(img, anchors["smile_deep"], masks["pendant"], NEUTRAL_SMILE_W * 0.45)
    return img


def _build_black_level_lut() -> np.ndarray:
    """清理原图黑底极微弱暗噪（<=6 归零，7..18 平滑过渡），保留细腻逆光绒毛。"""
    lut = np.arange(256, dtype=np.float32)
    lut[:7] = 0.0
    mid = (lut >= 7) & (lut < 18)
    t = (lut[mid] - 6.0) / 12.0
    lut[mid] = np.round(18.0 * t * t)
    return lut.astype(np.uint8)


def _make_circular_vignette_np(
    size: int, r_inner: float = 0.905, r_outer: float = 0.965
) -> np.ndarray:
    """圆形纯黑安全区羽化遮罩 [0, 1]，确保圆外严零且底胸绒温柔渐隐。"""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cx = (size - 1) * 0.5
    cy = (size - 1) * 0.5
    inv_r = 1.0 / (size * 0.5)
    nx = (xx - cx) * inv_r
    ny = (yy - cy) * inv_r
    rad = np.hypot(nx, ny)
    circ_fade = 1.0 - _smoothstep_np(r_inner, r_outer, rad)
    v_norm = yy / float(size - 1)
    bot_fade = 1.0 - _smoothstep_np(0.840, 0.952, v_norm)
    val = circ_fade * (0.20 + 0.80 * bot_fade)
    val = np.where(rad >= r_outer, 0.0, val)
    return np.clip(val, 0.0, 1.0).astype(np.float32)


def _make_ellipse_mask_pil(
    size: int,
    ellipses: list[tuple[float, float, float, float]],
    blur_ratio: float = 0.022,
) -> Image.Image:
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


def _blur_mask_np(mask: np.ndarray, radius_px: float) -> np.ndarray:
    im = Image.fromarray(np.clip(np.round(mask * 255.0), 0, 255).astype(np.uint8), mode="L")
    im = im.filter(ImageFilter.GaussianBlur(radius=max(0.5, radius_px)))
    return np.asarray(im, dtype=np.float32) / 255.0


def _build_ear_split_masks_ss(
    img_ss: Image.Image, *, waking_mode: bool = False, celebrate_mode: bool = False
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """在 932x932 超采样画布构造像素级分层掩码：(body_alpha, left_ear_alpha, right_ear_alpha)。

    关键细节：
      - 双耳与头身躯干手臂严格分离，手臂外缘零误切；
      - 耳根上方 (v_loc < 0.38) 独立耳朵图层略向头内伸入 2.5%，合成时由毛绒头身压在其上，
        大甩耳 ±20° 绝不露黑缝，而中下脸颊侧严格止于耳颊边缘绝不拖带脸颊暖色。
    """
    arr = np.asarray(img_ss, dtype=np.float32)
    h, w, _ = arr.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u = xx / float(w)
    v = yy / float(h)
    # 还原回 1024P 原图归一化坐标空间
    u_loc = (u - 0.5) / CONTENT_SCALE + 0.5
    v_loc = (v - CONTENT_OFFSET_Y - 0.5) / CONTENT_SCALE + 0.5

    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    maxc = np.maximum(np.maximum(r, g), b)
    bluish = (b - r) / (maxc + 14.0)
    blue_prob = _smoothstep_np(-0.01, 0.08, bluish)

    # 精准头颅与双肩躯干保护椭圆（刀尖走耳-臂天然纯黑倒三角缝隙正中央 |u-0.5|=0.282，两不相侵）
    face_d = np.hypot((u_loc - 0.500) / 0.288, (v_loc - 0.456) / 0.236)
    body_d = np.hypot((u_loc - 0.500) / 0.298, (v_loc - 0.848) / 0.224)
    not_body = _smoothstep_np(0.95, 1.06, body_d)
    arm_guard = _smoothstep_np(0.65, 0.74, v_loc) * (
        1.0 - _smoothstep_np(0.242, 0.282, np.abs(u_loc - 0.50))
    )
    not_body = not_body * (1.0 - arm_guard)

    # 仅耳根上方 (v_loc < 0.44) 允许独立耳层向头内多伸入 3.5%，由毛绒头身层压前零灰沟零黑缝
    root_zone = 1.0 - _smoothstep_np(0.34, 0.46, v_loc)
    face_d_root = np.hypot((u_loc - 0.500) / 0.232, (v_loc - 0.456) / 0.214)

    # celebrate 原图耳后零星金色星尘不归入耳朵层（避免甩耳时星尘整团贴着耳朵摆）
    sparkle_suppress = 1.0
    if celebrate_mode:
        warm_gold = _smoothstep_np(0.06, 0.18, (r - b) / (maxc + 10.0))
        sparkle_suppress = 1.0 - warm_gold * _smoothstep_np(0.56, 0.66, v_loc)

    # 左冰青垂耳（精确提取耳朵本体）
    l_cut = (
        (1.0 - _smoothstep_np(0.255, 0.300, u_loc))
        * _smoothstep_np(0.17, 0.25, v_loc)
        * (1.0 - _smoothstep_np(0.84, 0.93, v_loc))
        * _smoothstep_np(0.95, 1.05, face_d)
        * not_body
    )
    l_outer = (
        _smoothstep_np(1.05, 1.12, face_d)
        * (u_loc < 0.285).astype(np.float32)
        * (v_loc > 0.16).astype(np.float32)
        * (v_loc < 0.89).astype(np.float32)
        * not_body
    )
    l_cut = np.clip(l_cut * (0.25 + 0.75 * blue_prob) + l_outer, 0.0, 1.0) * sparkle_suppress

    l_root_ext = (
        (1.0 - _smoothstep_np(0.295, 0.355, u_loc))
        * _smoothstep_np(0.14, 0.22, v_loc)
        * root_zone
        * _smoothstep_np(0.90, 1.02, face_d_root)
    )
    l_ext = np.maximum(l_cut, l_root_ext)

    # 右耳（普通垂耳 vs 唤醒高翘右耳）
    if not waking_mode:
        r_cut = (
            _smoothstep_np(0.700, 0.745, u_loc)
            * _smoothstep_np(0.17, 0.25, v_loc)
            * (1.0 - _smoothstep_np(0.84, 0.93, v_loc))
            * _smoothstep_np(0.95, 1.05, face_d)
            * not_body
        )
        r_outer = (
            _smoothstep_np(1.05, 1.12, face_d)
            * (u_loc > 0.715).astype(np.float32)
            * (v_loc > 0.16).astype(np.float32)
            * (v_loc < 0.89).astype(np.float32)
            * not_body
        )
        r_cut = np.clip(r_cut * (0.25 + 0.75 * blue_prob) + r_outer, 0.0, 1.0) * sparkle_suppress
        r_root_ext = (
            _smoothstep_np(0.645, 0.705, u_loc)
            * _smoothstep_np(0.14, 0.22, v_loc)
            * root_zone
            * _smoothstep_np(0.90, 1.02, face_d_root)
        )
        r_ext = np.maximum(r_cut, r_root_ext)
    else:
        r_cut = (
            _smoothstep_np(0.660, 0.718, u_loc)
            * _smoothstep_np(0.04, 0.10, v_loc)
            * (1.0 - _smoothstep_np(0.45, 0.53, v_loc))
            * _smoothstep_np(0.96, 1.07, face_d)
        )
        r_outer = (
            _smoothstep_np(1.07, 1.15, face_d)
            * (u_loc > 0.655).astype(np.float32)
            * (v_loc > 0.04).astype(np.float32)
            * (v_loc < 0.52).astype(np.float32)
        )
        r_cut = np.clip(r_cut * (0.40 + 0.60 * blue_prob) + r_outer, 0.0, 1.0)
        r_root_ext = (
            _smoothstep_np(0.615, 0.680, u_loc)
            * _smoothstep_np(0.05, 0.13, v_loc)
            * (1.0 - _smoothstep_np(0.32, 0.42, v_loc))
            * _smoothstep_np(0.88, 1.01, face_d_root)
        )
        r_ext = np.maximum(r_cut, r_root_ext)

    # 柔和羽化接缝，保证耳根与头颅侧缘绒毛自然融合，零灰沟零硬边
    l_cut_clean = _blur_mask_np(l_cut, w * 0.0055)
    r_cut_clean = _blur_mask_np(r_cut, w * 0.0055)
    l_ext = _blur_mask_np(l_ext, w * 0.0045)
    r_ext = _blur_mask_np(r_ext, w * 0.0045)

    # 头身主层不透明度：严格除去双耳外露区并按前景亮度软羽化（黑底处透明露出背后双耳）
    fg = _smoothstep_np(5.0, 20.0, maxc)
    body_alpha = np.clip((1.0 - np.maximum(l_cut_clean, r_cut_clean)) * fg, 0.0, 1.0)
    return body_alpha, l_ext, r_ext


def _make_rgba_layer(rgb_img: Image.Image, alpha_f32: np.ndarray) -> Image.Image:
    """将 RGB 图像与 [0, 1] 浮点 Alpha 组合成预乘纯净边缘的 RGBA 图层。"""
    rgb = np.asarray(rgb_img, dtype=np.float32)
    a = np.clip(alpha_f32, 0.0, 1.0)
    # 预乘避免双三次重采样时从透明黑底或被裁切区渗入杂色边
    out = np.empty((rgb.shape[0], rgb.shape[1], 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(np.round(rgb * a[:, :, None]), 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip(np.round(a * 255.0), 0, 255).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def _prepare_anchor_ss(
    path: Path, ss_size: int, black_lut: np.ndarray, vignette_ss: np.ndarray
) -> Image.Image:
    """将 1024x1024 原图源头轻微保边精修、黑电平净化后置入 932x932 超采样画布。"""
    with Image.open(path) as raw:
        arr = np.asarray(raw.convert("RGB"), dtype=np.uint8)
    cleaned = Image.fromarray(black_lut[arr], mode="RGB")
    # 仅在源头母版执行一次温和保边微绒毛精修（杜绝逐帧锐化放大的时域振铃闪烁！）
    cleaned = cleaned.filter(ImageFilter.UnsharpMask(radius=0.85, percent=24, threshold=3))

    scaled_edge = int(round(ss_size * CONTENT_SCALE))
    resized = cleaned.resize((scaled_edge, scaled_edge), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (ss_size, ss_size), (0, 0, 0))
    ox = (ss_size - scaled_edge) // 2
    oy = (ss_size - scaled_edge) // 2 + int(round(ss_size * CONTENT_OFFSET_Y))
    canvas.paste(resized, (ox, oy))

    c_arr = np.asarray(canvas, dtype=np.float32) * vignette_ss[:, :, None]
    return Image.fromarray(np.clip(np.round(c_arr), 0, 255).astype(np.uint8), mode="RGB")


def _blend_masked(
    base: Image.Image, target: Image.Image, mask: Image.Image, weight: float
) -> Image.Image:
    w = _clamp01(weight)
    if w <= 0.002:
        return base
    if w >= 0.998:
        return Image.composite(target, base, mask)
    scaled_mask = mask.point(lambda p: int(round(p * w)))
    return Image.composite(target, base, scaled_mask)


def _coords_to_mesh(
    xs: np.ndarray, ys: np.ndarray, size: int, grid_n: int
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    mesh: list[tuple[tuple[int, int, int, int], tuple[float, ...]]] = []
    edges_i = [int(round(k * size / grid_n)) for k in range(grid_n + 1)]
    for iy in range(grid_n):
        y0, y1 = edges_i[iy], edges_i[iy + 1]
        for ix in range(grid_n):
            x0, x1 = edges_i[ix], edges_i[ix + 1]
            quad = (
                float(xs[iy, ix]),
                float(ys[iy, ix]),
                float(xs[iy + 1, ix]),
                float(ys[iy + 1, ix]),
                float(xs[iy + 1, ix + 1]),
                float(ys[iy + 1, ix + 1]),
                float(xs[iy, ix + 1]),
                float(ys[iy, ix + 1]),
            )
            mesh.append(((x0, y0, x1, y1), quad))
    return mesh


def _apply_body_head_inv(
    u: np.ndarray, v: np.ndarray, params: WarpParams, *, rigid_head: bool
) -> tuple[np.ndarray, np.ndarray]:
    """公共的全身挤压拉伸 + 呼吸 + 头部绕颈枢歪头/点头/凑近逆向变换。

    rigid_head=True 用于独立双耳层（双耳完整随头部刚性继承歪头点头，零撕裂）；
    rigid_head=False 用于头身主层（颈肩处平滑过渡至胸腔，胸底部自然锚定防露底）。
    """
    ax, ay = BODY_ANCHOR
    sx = 1.0 - 0.50 * params.stretch
    sy = 1.0 + params.stretch
    # 底沿渐隐区 (v > 0.85) 平滑锚定，避免底胸半黑阴影无谓晃动
    w_move = 1.0 if rigid_head else (1.0 - _smoothstep_np(0.84, 0.96, v))
    du = (u - ax - params.sway_x * w_move) / (1.0 + (sx - 1.0) * w_move)
    dv = (v - ay - params.bob_y * w_move) / (1.0 + (sy - 1.0) * w_move)
    su = ax + du
    sv = ay + dv

    if abs(params.breath) > 1e-5:
        w_chest = _smoothstep_np(0.32, 0.66, sv) * (1.0 - _smoothstep_np(0.84, 0.95, sv))
        if rigid_head:
            sv = sv - params.breath * 0.008 * (0.78 - sv)
        else:
            su = su - params.breath * 0.013 * (su - 0.5) * (0.35 + 0.65 * w_chest)
            sv = sv - params.breath * 0.010 * (0.78 - sv) * (1.0 - _smoothstep_np(0.85, 0.95, sv))

    if (
        abs(params.head_tilt_deg) > 1e-4
        or abs(params.head_nod_y) > 1e-5
        or abs(params.head_shift_x) > 1e-5
        or abs(params.head_zoom) > 1e-5
    ):
        px, py = NECK_PIVOT
        rad = math.radians(params.head_tilt_deg)
        cos_a = math.cos(-rad)
        sin_a = math.sin(-rad)
        inv_zoom = 1.0 / (1.0 + params.head_zoom)
        dx = (su - px - params.head_shift_x) * inv_zoom
        dy = (sv - py - params.head_nod_y) * inv_zoom
        rx = dx * cos_a - dy * sin_a + px
        ry = dx * sin_a + dy * cos_a + py
        if rigid_head:
            su, sv = rx, ry
        else:
            v_src = (sv - CONTENT_OFFSET_Y - 0.5) / CONTENT_SCALE + 0.5
            w_head = 1.0 - _smoothstep_np(0.585, 0.725, v_src)
            su = su + (rx - su) * w_head
            sv = sv + (ry - sv) * w_head

    return su, sv


def _build_body_head_mesh(
    size: int, params: WarpParams, grid_n: int = 44
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """头身主层（不含双耳）连续弹性变形网格：全身呼吸、自然歪头、奶油卷毛轻颤、双爪星核与微鼓双颊。"""
    lin = np.linspace(0.0, 1.0, grid_n + 1, dtype=np.float64)
    u, v = np.meshgrid(lin, lin)
    su, sv = _apply_body_head_inv(u, v, params, rigid_head=False)

    u_loc = (su - 0.5) / CONTENT_SCALE + 0.5
    v_loc = (sv - CONTENT_OFFSET_Y - 0.5) / CONTENT_SCALE + 0.5

    # 头顶奶油卷毛弹性摇曳
    if abs(params.curl_deg) > 1e-4:
        cpx, cpy = CURL_PIVOT
        w_curl = (
            (1.0 - _smoothstep_np(0.205, 0.295, v_loc))
            * (1.0 - _smoothstep_np(0.140, 0.260, np.abs(u_loc - 0.5)))
        )
        dx = su - cpx
        dy = sv - cpy
        tip = np.clip((0.285 - v_loc) / 0.215, 0.0, 1.0)
        ang = math.radians(params.curl_deg) * (tip * tip)
        c = np.cos(-ang)
        sn = np.sin(-ang)
        rx = dx * c - dy * sn + cpx
        ry = dx * sn + dy * c + cpy
        su = su + (rx - su) * w_curl
        sv = sv + (ry - sv) * w_curl

    # 胸前双爪捧星核弹性起伏
    if abs(params.pendant_lift) > 1e-5:
        w_p = (
            _smoothstep_np(0.66, 0.77, v_loc)
            * (1.0 - _smoothstep_np(0.89, 0.96, v_loc))
            * (1.0 - _smoothstep_np(0.16, 0.30, np.abs(u_loc - 0.5)))
        )
        sv = sv - params.pendant_lift * w_p

    # 开口大笑/说话双颊柔软微鼓
    if abs(params.cheek_puff) > 1e-5:
        w_cheek = (
            _smoothstep_np(0.45, 0.54, v_loc)
            * (1.0 - _smoothstep_np(0.61, 0.69, v_loc))
            * _smoothstep_np(0.08, 0.16, np.abs(u_loc - 0.5))
            * (1.0 - _smoothstep_np(0.24, 0.32, np.abs(u_loc - 0.5)))
        )
        su = su - params.cheek_puff * 0.015 * np.sign(u_loc - 0.5) * w_cheek
        sv = sv + params.cheek_puff * 0.007 * w_cheek

    return _coords_to_mesh(su * size, sv * size, size, grid_n)


def _build_ear_mesh(
    size: int,
    params: WarpParams,
    *,
    side: str,
    grid_n: int = 36,
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """独立左/右耳柔体骨骼变形网格（全局单射、零权重衰减折叠、零浮空毛团、零波浪豁口）。"""
    lin = np.linspace(0.0, 1.0, grid_n + 1, dtype=np.float64)
    u, v = np.meshgrid(lin, lin)
    # 1. 先完整继承全身呼吸与头部刚性歪头/点头/凑近
    su, sv = _apply_body_head_inv(u, v, params, rigid_head=True)

    # 2. 再绕耳根枢轴施加全局连续平滑弯曲旋转（无外缘衰减截断，数学上严格单射不折叠！）
    if side == "left":
        px, py = L_EAR_PIVOT
        deg_root = params.left_ear_deg
        deg_whip = params.left_ear_whip_deg
        sign = 1.0  # 正角：左耳顺时针向外向上轻扬甩开
        ref_len = 0.42
        wave_off = 0.0
    else:
        if params.right_ear_raised:
            px, py = R_EAR_UP_PIVOT
            ref_len = 0.27
        else:
            px, py = R_EAR_PIVOT
            ref_len = 0.42
        deg_root = params.right_ear_deg
        deg_whip = params.right_ear_whip_deg
        sign = -1.0  # 正角：右耳逆时针向外向上轻扬甩开（与左耳严格镜像）
        wave_off = 0.45

    dx = su - px
    dy = sv - py
    dist = np.hypot(dx, dy)
    # 距离单调平滑饱和到 1.0（绝不掉回 0，彻底消灭任何折叠克隆伪影！）
    s = _smoothstep_np(0.015, ref_len, dist)
    ang = sign * (
        math.radians(deg_root) * (0.42 + 0.58 * s)
        + math.radians(deg_whip) * (s * s)
    )
    if abs(params.fur_wave_amp) > 1e-5:
        ang = ang + sign * params.fur_wave_amp * np.sin(
            params.fur_wave_phase - 5.0 * s + wave_off
        ) * (s * s)

    c = np.cos(-ang)
    sn = np.sin(-ang)
    inv_sc = 1.0
    sh_x = 0.0
    sh_y = 0.0
    if side == "right":
        sc = max(0.55, min(1.35, params.right_ear_scale))
        inv_sc = 1.0 / sc
        sh_x = params.right_ear_shift_x
        sh_y = params.right_ear_shift_y
    dx_s = (dx - sh_x) * inv_sc
    dy_s = (dy - sh_y) * inv_sc
    rx = dx_s * c - dy_s * sn + px
    ry = dx_s * sn + dy_s * c + py
    return _coords_to_mesh(rx * size, ry * size, size, grid_n)


def _forward_track_pt(
    pt: tuple[float, float], params: WarpParams, *, is_head: bool
) -> tuple[float, float]:
    x, y = pt
    if is_head:
        px, py = NECK_PIVOT
        rad = math.radians(params.head_tilt_deg)
        c, s = math.cos(rad), math.sin(rad)
        z = 1.0 + params.head_zoom
        dx = (x - px) * z
        dy = (y - py) * z
        x = dx * c - dy * s + px + params.head_shift_x
        y = dx * s + dy * c + py + params.head_nod_y
    else:
        y += params.pendant_lift
    ax, ay = BODY_ANCHOR
    sx = 1.0 - 0.50 * params.stretch
    sy = 1.0 + params.stretch
    x = ax + (x - ax) * sx + params.sway_x
    y = ay + (y - ay) * sy + params.bob_y
    return x, y


def _add_radial_glow_np(
    accum: np.ndarray,
    center: tuple[float, float],
    radius_norm: float,
    color: tuple[int, int, int],
    intensity: float,
    power: float = 2.2,
) -> None:
    if intensity <= 0.002:
        return
    size = accum.shape[0]
    cx = center[0] * size
    cy = center[1] * size
    rad_px = max(1.5, radius_norm * size)
    x0 = max(0, int(cx - rad_px) - 1)
    x1 = min(size, int(cx + rad_px) + 2)
    y0 = max(0, int(cy - rad_px) - 1)
    y1 = min(size, int(cy + rad_px) + 2)
    if x1 <= x0 or y1 <= y0:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1].astype(np.float32)
    d = np.hypot(xx - cx, yy - cy) / rad_px
    mask = d < 1.0
    falloff = np.where(mask, np.power(np.clip(1.0 - d, 0.0, 1.0), power) * intensity, 0.0)
    col = np.array(color, dtype=np.float32)
    accum[y0:y1, x0:x1, :] += falloff[:, :, None] * col[None, None, :]


def _draw_sparkle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    arm: float,
    color: tuple[int, int, int],
) -> None:
    if arm < 1.1:
        return
    r = max(1, int(round(arm)))
    core = max(1, int(round(arm * 0.28)))
    dim = (color[0] // 2, color[1] // 2, color[2] // 2)
    draw.line((cx - r, cy, cx + r, cy), fill=dim, width=1)
    draw.line((cx, cy - r, cx, cy + r), fill=dim, width=1)
    draw.ellipse((cx - core, cy - core, cx + core, cy + core), fill=color)


def _draw_amber_shield_np(
    size: int,
    center: tuple[float, float],
    phase: float,
    pulse: float,
    *,
    scale_mult: float = 1.0,
    alpha_mult: float = 1.0,
) -> np.ndarray | None:
    if alpha_mult <= 0.005 or scale_mult <= 0.05:
        return None
    layer = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx = center[0] * size
    cy = center[1] * size
    base_r = size * (0.135 + 0.011 * pulse) * scale_mult
    rot = phase * math.pi * 2.0 / 3.0
    c_main = (
        int((112 + 50 * pulse) * alpha_mult),
        int((78 + 35 * pulse) * alpha_mult),
        int((18 + 14 * pulse) * alpha_mult),
    )
    c_fine = (
        int((74 + 30 * pulse) * alpha_mult),
        int((50 + 22 * pulse) * alpha_mult),
        int((12 + 10 * pulse) * alpha_mult),
    )
    for sign, scale, col in ((1.0, 1.0, c_main), (-1.0, 0.89, c_fine)):
        pts = [
            (
                cx + math.cos(sign * rot + k * (math.pi / 3.0)) * base_r * scale,
                cy + math.sin(sign * rot + k * (math.pi / 3.0)) * base_r * scale,
            )
            for k in range(6)
        ]
        pts.append(pts[0])
        draw.line(pts, fill=col, width=2)
    ring_r = base_r * 1.07
    draw.ellipse((cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r), outline=c_fine, width=1)
    return np.asarray(layer.filter(ImageFilter.GaussianBlur(radius=0.85)), dtype=np.float32)


def _apply_finish_466(
    frame_466: Image.Image,
    *,
    vignette_466: np.ndarray,
    params: WarpParams,
    glow_color: tuple[int, int, int],
    glow_intensity: float,
    chin_lift: float = 0.0,
    eye_twinkle: float = 0.0,
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] | None = None,
    extra_add_np: np.ndarray | None = None,
) -> Image.Image:
    """在 466x466 成品上叠加追踪光晕与微粒（无逐帧振铃锐化，兼得通透锐度与极高时域压缩比）。"""
    size = frame_466.size[0]
    add = np.zeros((size, size, 3), dtype=np.float32)

    star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
    _add_radial_glow_np(add, star_pt, 0.175, glow_color, glow_intensity, power=2.3)

    if chin_lift > 0.005:
        chin_pt = _forward_track_pt(
            (STAR_CENTER[0], STAR_CENTER[1] - 0.108), params, is_head=True
        )
        _add_radial_glow_np(add, chin_pt, 0.148, glow_color, chin_lift, power=2.6)

    if eye_twinkle > 0.005:
        for base_eye in (
            (LEFT_EYE_C[0] - 0.016, LEFT_EYE_C[1] - 0.018),
            (RIGHT_EYE_C[0] - 0.016, RIGHT_EYE_C[1] - 0.018),
        ):
            ep = _forward_track_pt(base_eye, params, is_head=True)
            _add_radial_glow_np(add, ep, 0.025, (215, 245, 255), eye_twinkle, power=2.8)

    if sparkles:
        sp_layer = Image.new("RGB", (size, size), (0, 0, 0))
        sp_draw = ImageDraw.Draw(sp_layer)
        for sx, sy, arm, col in sparkles:
            if math.hypot((sx - 0.5) * 2.0, (sy - 0.5) * 2.0) <= 0.89:
                _draw_sparkle(sp_draw, sx * size, sy * size, arm, col)
        sp_soft = sp_layer.filter(ImageFilter.GaussianBlur(radius=0.6))
        add += np.asarray(sp_layer, dtype=np.float32) + np.asarray(sp_soft, dtype=np.float32)

    if extra_add_np is not None:
        add += extra_add_np

    base = np.asarray(frame_466, dtype=np.float32)
    add_c = np.clip(add, 0.0, 255.0)
    screened = 255.0 - ((255.0 - base) * (255.0 - add_c)) / 255.0
    screened *= vignette_466[:, :, None]
    return Image.fromarray(np.clip(np.round(screened), 0, 255).astype(np.uint8), mode="RGB")


def _apply_blink_layer(
    img: Image.Image,
    blink_half: Image.Image,
    blink_full: Image.Image,
    eye_mask: Image.Image,
    w_half: float,
    w_full: float,
) -> Image.Image:
    if w_half > 0.005:
        img = _blend_masked(img, blink_half, eye_mask, w_half)
    if w_full > 0.005:
        img = _blend_masked(img, blink_full, eye_mask, w_full)
    return img


def _neutral_frame_spec(
    anchors: dict[str, Image.Image], masks: dict[str, Image.Image]
) -> tuple[Image.Image, str, WarpParams, dict[str, Any]]:
    return _build_neutral_base_img(anchors, masks), "master", NEUTRAL_PARAMS, _neutral_finish()


def _neutral_finish() -> dict[str, Any]:
    return {
        "glow_color": NEUTRAL_GLOW_COLOR,
        "glow_intensity": NEUTRAL_GLOW_INTENSITY,
        "chin_lift": NEUTRAL_CHIN_LIFT,
        "eye_twinkle": NEUTRAL_EYE_TWINKLE,
        "sparkles": [],
        "extra_add_np": None,
        "layer_blend": None,
    }


def _draw_waking_rings_np(
    edge: int,
    star_pt: tuple[float, float],
    u_ring: float,
    alpha_scale: float,
) -> np.ndarray | None:
    if alpha_scale <= 0.005:
        return None
    ring_layer = Image.new("RGB", (edge, edge), (0, 0, 0))
    rdraw = ImageDraw.Draw(ring_layer)
    cx, cy = star_pt[0] * edge, star_pt[1] * edge
    for k in range(2):
        rp = (u_ring * 2.0 + k * 0.5) % 1.0
        rr = edge * (0.085 + 0.105 * rp)
        fade = (1.0 - rp) * (0.35 + 0.65 * math.sin(rp * math.pi)) * alpha_scale
        rc = (int(50 * fade), int(152 * fade), int(198 * fade))
        rdraw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=rc, width=2)
    return np.asarray(
        ring_layer.filter(ImageFilter.GaussianBlur(radius=1.3)), dtype=np.float32
    )


def _eval_waking_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    edge: int,
    *,
    include_blink: bool = True,
    ring_alpha: float = 1.0,
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    waking = anchors["waking"]
    smile_deep = anchors["smile_deep"]
    blink_half = anchors["blink_half"]
    blink = anchors["blink"]

    smile_w = 0.5 - 0.5 * math.cos(tau)
    img = _blend_masked(waking, smile_deep, masks["face_lower"], smile_w * 0.45)
    w_bh, w_bf = _blink_curve(u, center=0.72, half_span=0.075) if include_blink else (0.0, 0.0)
    if include_blink:
        img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)

    pulse = 0.5 + 0.5 * math.sin(tau * 2.0 - 0.4)
    twitch1 = _cyclic_pulse(u, 0.08, 0.44)
    twitch2 = _cyclic_pulse(u, 0.48, 0.86)
    params = WarpParams(
        bob_y=-0.010 * math.sin(tau) - 0.005,
        sway_x=0.008 * (0.5 + 0.5 * math.sin(tau - 0.25)),
        stretch=0.016 * (twitch1 + 0.7 * twitch2),
        breath=0.72 * math.sin(tau * 2.0),
        head_tilt_deg=4.2 + 2.8 * (0.5 + 0.5 * math.sin(tau - 0.35)),
        head_nod_y=-0.005 * twitch1,
        head_shift_x=0.010 + 0.005 * math.sin(tau - 0.35),
        head_zoom=0.020 + 0.014 * (0.5 - 0.5 * math.cos(tau)),
        left_ear_deg=11.0 * twitch1 + 7.0 * twitch2,
        left_ear_whip_deg=6.0 * _cyclic_pulse(u, 0.14, 0.52),
        right_ear_deg=14.0 * twitch1 + 11.5 * twitch2 - 4.0,
        right_ear_whip_deg=(
            8.5 * _cyclic_pulse(u, 0.12, 0.48) + 6.5 * _cyclic_pulse(u, 0.52, 0.90)
        ),
        right_ear_raised=True,
        curl_deg=-8.5 * twitch1 - 6.0 * twitch2,
        pendant_lift=-0.006 * pulse,
        cheek_puff=0.25 * smile_w + 0.32 * NEUTRAL_SMILE_W * (1.0 - smile_w),
        fur_wave_phase=tau * 2.0,
        fur_wave_amp=0.020,
    )
    star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
    extra_add_np = _draw_waking_rings_np(edge, star_pt, u, ring_alpha)
    finish = {
        "glow_color": (96, 238, 255),
        "glow_intensity": 0.20 + 0.22 * pulse,
        "chin_lift": 0.08 + 0.10 * pulse,
        "eye_twinkle": (1.0 - max(w_bh, w_bf)) * (0.14 + 0.12 * pulse),
        "sparkles": [],
        "extra_add_np": extra_add_np,
        "layer_blend": None,
    }
    return img, params, finish


def _eval_working_sparkles(
    star_pt: tuple[float, float], u_sp: float, alpha_scale: float
) -> list[tuple[float, float, float, tuple[int, int, int]]]:
    if alpha_scale <= 0.005:
        return []
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
    for k in range(6):
        p = (u_sp + k / 6.0) % 1.0
        ang = p * 2.0 * math.pi + k * 1.05
        rx = 0.075 + 0.092 * p
        sx = star_pt[0] + math.cos(ang) * rx
        sy = star_pt[1] - 0.03 - 0.140 * p + math.sin(ang) * 0.024
        alpha_p = math.sin(p * math.pi) * alpha_scale
        col = (
            int((148 + 64 * (k % 2)) * alpha_p),
            int((215 - 28 * (k % 2)) * alpha_p),
            int(255 * alpha_p),
        )
        sparkles.append((sx, sy, 2.8 * alpha_p, col))
    return sparkles


def _eval_working_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    work_l = anchors["working_left"]
    work_r = anchors["working_right"]
    blink_half = anchors["blink_half"]
    blink = anchors["blink"]

    w_bh1, w_bf1 = _blink_curve(u, center=0.46, half_span=0.065)
    w_bh2, w_bf2 = _blink_curve(u, center=0.91, half_span=0.058)
    w_bh = max(w_bh1, w_bh2)
    w_bf = max(w_bf1, w_bf2)

    if u < 0.45:
        img = work_l
    elif u < 0.47:
        img = Image.blend(work_l, work_r, _clamp01((u - 0.45) / 0.02))
    elif u < 0.90:
        img = work_r
    elif u < 0.92:
        img = Image.blend(work_r, work_l, _clamp01((u - 0.90) / 0.02))
    else:
        img = work_l
    img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)

    swirl = 0.5 + 0.5 * math.sin(tau * 2.0)
    # 在 u=0 处自然停留在凝眸左上 + 温柔左倾稳态，与起势/收势一次眨眼转眸无缝衔接
    hold_l = _cyclic_trapezoid(u, 0.89, 0.98, 0.34, 0.48)
    hold_r = _cyclic_trapezoid(u, 0.46, 0.58, 0.80, 0.92)
    tilt = -5.4 * hold_l + 5.4 * hold_r
    l_ear = 13.5 * _cyclic_pulse(u, 0.92, 0.44 + 1.0) - 7.5 * _cyclic_pulse(u, 0.48, 0.90)
    r_ear = -7.5 * _cyclic_pulse(u, 0.92, 0.44 + 1.0) + 13.5 * _cyclic_pulse(u, 0.48, 0.90)
    params = WarpParams(
        bob_y=-0.008 * math.sin(tau),
        sway_x=-0.008 * hold_l + 0.008 * hold_r,
        stretch=0.011 * math.sin(tau * 2.0),
        breath=0.68 * math.sin(tau),
        head_tilt_deg=tilt,
        head_nod_y=0.006 * math.sin(tau * 2.0 - 0.4),
        head_shift_x=-0.010 * hold_l + 0.010 * hold_r,
        left_ear_deg=l_ear,
        left_ear_whip_deg=(
            6.5 * _cyclic_pulse(u, 0.96, 0.46 + 1.0) - 4.2 * _cyclic_pulse(u, 0.54, 0.92)
        ),
        right_ear_deg=r_ear,
        right_ear_whip_deg=(
            -4.2 * _cyclic_pulse(u, 0.96, 0.46 + 1.0) + 6.5 * _cyclic_pulse(u, 0.54, 0.92)
        ),
        curl_deg=7.5 * _cyclic_pulse(u, 0.94, 0.42 + 1.0) - 7.5 * _cyclic_pulse(u, 0.50, 0.88),
        pendant_lift=-0.005 * swirl,
        cheek_puff=0.32 * NEUTRAL_SMILE_W,
        fur_wave_phase=tau * 2.0,
        fur_wave_amp=0.018,
    )
    star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
    finish = {
        "glow_color": (142, 198, 255),
        "glow_intensity": 0.20 + 0.19 * swirl,
        "chin_lift": 0.08 + 0.09 * swirl,
        "eye_twinkle": (1.0 - max(w_bh, w_bf)) * (0.12 + 0.08 * swirl),
        "sparkles": _eval_working_sparkles(star_pt, u, 1.0),
        "extra_add_np": None,
        "layer_blend": None,
    }
    return img, params, finish


def _eval_making_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    master = anchors["master"]
    smile_deep = anchors["smile_deep"]
    blink_half = anchors["blink_half"]
    blink = anchors["blink"]
    speak_oh = anchors["speak_oh"]
    speak_ah = anchors["speak_ah"]

    syllables: tuple[tuple[float, float, str], ...] = (
        (0.04, 0.24, "ah"),
        (0.28, 0.44, "oh"),
        (0.48, 0.69, "ah"),
        (0.74, 0.92, "oh"),
    )
    w_oh = 0.0
    w_ah = 0.0
    energy = 0.0
    for s0, s1, kind in syllables:
        if s0 <= u <= s1:
            dur = s1 - s0
            env = _trapezoid(u, s0, s0 + dur * 0.18, s1 - dur * 0.18, s1)
            if kind == "ah":
                w_ah = _smoothstep_scalar(0.35, 0.72, env)
                w_oh = max(0.0, env - w_ah) * 0.85
                energy = env
            else:
                w_oh = env
                energy = 0.65 * env
            break

    smile_w = 0.42 * (1.0 - energy)
    img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w)
    img = _blend_masked(img, smile_deep, masks["eyes"], NEUTRAL_SMILE_W * 0.25 * (1.0 - energy))
    img = _blend_masked(img, smile_deep, masks["pendant"], NEUTRAL_SMILE_W * 0.45 * (1.0 - energy))
    if w_oh > 0.02:
        img = _blend_masked(img, speak_oh, masks["mouth_cheeks"], w_oh)
    if w_ah > 0.02:
        img = _blend_masked(img, speak_ah, masks["mouth_cheeks"], w_ah)

    w_bh, w_bf = _blink_curve(u, center=0.72, half_span=0.068)
    img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)

    tilt = 5.4 * math.sin(tau) + 1.2 * math.sin(2.0 * tau - 0.5)
    ear_beat = 13.5 * math.sin(tau * 2.0 - 0.55)
    params = WarpParams(
        bob_y=-0.009 * math.sin(tau * 2.0) - 0.005 * energy,
        sway_x=0.008 * math.sin(tau),
        stretch=0.013 * math.sin(tau * 2.0) + 0.012 * energy,
        breath=0.58 * math.sin(tau * 2.0) + 0.38 * energy,
        head_tilt_deg=tilt,
        head_nod_y=0.009 * energy + 0.004 * math.sin(tau * 2.0),
        head_shift_x=0.008 * math.sin(tau),
        head_zoom=0.009 * energy,
        left_ear_deg=ear_beat + 4.0 * math.sin(tau - 0.35),
        left_ear_whip_deg=7.5 * math.sin(tau * 2.0 - 1.05),
        right_ear_deg=ear_beat - 4.0 * math.sin(tau - 0.35),
        right_ear_whip_deg=7.5 * math.sin(tau * 2.0 - 1.05),
        curl_deg=-8.5 * math.cos(tau * 2.0 - 0.45),
        pendant_lift=-0.006 * energy,
        cheek_puff=0.72 * energy + 0.32 * NEUTRAL_SMILE_W * (1.0 - energy),
        fur_wave_phase=tau * 2.0,
        fur_wave_amp=0.022,
    )
    finish = {
        "glow_color": (188, 240, 232),
        "glow_intensity": 0.17 + 0.21 * energy,
        "chin_lift": 0.07 + 0.11 * energy,
        "eye_twinkle": (1.0 - max(w_bh, w_bf)) * (0.14 + 0.08 * energy),
        "sparkles": [],
        "extra_add_np": None,
        "layer_blend": None,
    }
    return img, params, finish


def _eval_approval_loop(
    u: float,
    anchors: dict[str, Image.Image],
    edge: int,
    *,
    shield_scale: float = 1.0,
    shield_alpha: float = 1.0,
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    pulse = 0.5 + 0.5 * math.sin(tau * 2.0 - 0.35)
    params = WarpParams(
        bob_y=-0.007 * math.sin(tau * 2.0),
        sway_x=0.004 * math.sin(tau),
        stretch=0.012 * math.sin(tau * 2.0),
        breath=0.75 * math.sin(tau * 2.0),
        head_tilt_deg=2.8 * math.sin(tau),
        head_nod_y=0.010 + 0.005 * pulse,
        head_shift_x=0.004 * math.sin(tau),
        head_zoom=0.016 + 0.008 * pulse,
        left_ear_deg=-3.5 + 7.5 * math.sin(tau * 2.0 - 0.45),
        left_ear_whip_deg=4.8 * math.sin(tau * 2.0 - 0.90),
        right_ear_deg=-3.5 - 7.5 * math.sin(tau * 2.0 - 0.45),
        right_ear_whip_deg=-4.8 * math.sin(tau * 2.0 - 0.90),
        curl_deg=-5.0 * math.cos(tau - 0.35),
        pendant_lift=-0.009 * pulse,
        cheek_puff=0.0,
        fur_wave_phase=tau * 2.0,
        fur_wave_amp=0.016,
    )
    star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
    extra_add_np = _draw_amber_shield_np(
        edge, star_pt, u, pulse, scale_mult=shield_scale, alpha_mult=shield_alpha
    )
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
    if shield_alpha > 0.005:
        for k in range(4):
            ang = tau + k * (math.pi * 0.5)
            rad = (0.145 + 0.012 * pulse) * shield_scale
            sx = star_pt[0] + math.cos(ang) * rad
            sy = star_pt[1] + math.sin(ang) * rad
            col = (
                int(255 * shield_alpha),
                int(206 * shield_alpha),
                int(86 * shield_alpha),
            )
            sparkles.append((sx, sy, (2.4 + 1.1 * pulse) * shield_alpha, col))
    finish = {
        "glow_color": (255, 188, 64),
        "glow_intensity": 0.20 + 0.24 * pulse,
        "chin_lift": 0.09 + 0.12 * pulse,
        "eye_twinkle": 0.14 + 0.10 * pulse,
        "sparkles": sparkles,
        "extra_add_np": extra_add_np,
        "layer_blend": None,
    }
    return anchors["approval"], params, finish


def _compose_frame_spec(
    clip_name: str,
    idx: int,
    n_frames: int,
    intro_frames: int,
    outro_frames: int,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    edge: int,
) -> tuple[Image.Image, str, WarpParams, dict[str, Any]]:
    """解算当帧微表情底图、耳朵图层键名、分层骨骼变形参数与光影参数（支持三段式起势/循环/收势）。"""
    master = anchors["master"]
    smile_deep = anchors["smile_deep"]
    blink_half = anchors["blink_half"]
    blink = anchors["blink"]
    speak_oh = anchors["speak_oh"]
    speak_ah = anchors["speak_ah"]
    celebrate = anchors["celebrate"]

    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
    ear_key = "master"

    if clip_name == "idle":
        # 陀螺仪物理驱动连续倾斜姿态谱（61 帧独立关键帧，中位 idx=30 为 0° 全局唯一基准态）
        half = max(1.0, (n_frames - 1) * 0.5)
        p = (idx - half) / half  # [-1.0, +1.0]
        ap = abs(p)

        l_out = 0.5 * (math.sqrt(p * p + 0.025) - p) - 0.5 * math.sqrt(0.025)
        r_out = 0.5 * (math.sqrt(p * p + 0.025) + p) - 0.5 * math.sqrt(0.025)
        norm_out = max(1e-6, 0.5 * (math.sqrt(1.025) + 1.0) - 0.5 * math.sqrt(0.025))
        l_out /= norm_out
        r_out /= norm_out

        smile_w = NEUTRAL_SMILE_W + 0.54 * (ap * (0.65 + 0.35 * ap))
        img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w * 0.85)
        img = _blend_masked(img, smile_deep, masks["eyes"], smile_w * 0.25)
        img = _blend_masked(img, smile_deep, masks["pendant"], smile_w * 0.45)

        params = WarpParams(
            bob_y=0.009 * (p * p),
            sway_x=0.012 * p,
            stretch=-0.008 * (p * p),
            breath=0.18 * ap,
            head_tilt_deg=8.4 * p,
            head_nod_y=0.004 * (p * p),
            head_shift_x=0.015 * p,
            left_ear_deg=21.5 * l_out - 10.0 * r_out,
            left_ear_whip_deg=10.5 * l_out - 4.2 * r_out,
            right_ear_deg=21.5 * r_out - 10.0 * l_out,
            right_ear_whip_deg=10.5 * r_out - 4.2 * l_out,
            curl_deg=11.5 * p,
            pendant_lift=0.004 * (p * p),
            cheek_puff=0.32 * smile_w,
            fur_wave_phase=0.0,
            fur_wave_amp=0.0,
        )
        finish = {
            "glow_color": NEUTRAL_GLOW_COLOR,
            "glow_intensity": NEUTRAL_GLOW_INTENSITY + 0.12 * ap,
            "chin_lift": NEUTRAL_CHIN_LIFT + 0.06 * ap,
            "eye_twinkle": NEUTRAL_EYE_TWINKLE + 0.06 * ap,
            "sparkles": sparkles,
            "extra_add_np": None,
            "layer_blend": None,
        }
        return img, ear_key, params, finish

    if clip_name == "idle_blink":
        # 静置稳正自然眨眼微序列（16 帧 / 267ms，首尾与 idle #30 逐像素完全一致）
        u_b = idx / float(max(1, n_frames - 1))
        img = _build_neutral_base_img(anchors, masks)
        w_bh, w_bf = _blink_curve(u_b, center=0.44, half_span=0.38)
        img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)

        finish = _neutral_finish()
        finish["eye_twinkle"] = (1.0 - max(w_bh, w_bf)) * NEUTRAL_EYE_TWINKLE
        return img, "master", NEUTRAL_PARAMS, finish

    loop_frames = max(1, n_frames - intro_frames - outro_frames)

    if clip_name == "waking":
        # 唤醒倾听三段式（12 起势 + 52 无缝核心循环 + 12 收势）：
        # 起势从 idle #30 温柔右歪、右耳在安全画幅内先耳根上拱且耳尖顺重力下折，
        # 在动势峰值与压低贴合的高翘耳同轴快速交接再弹性翘起，杜绝双耳重影与右边缘切平；
        # 收势声波渐隐、右耳顺重力原轨柔落回正至 idle #30。
        if intro_frames > 0 and idx < intro_frames:
            p = idx / float(intro_frames)
            if idx == 0:
                return _neutral_frame_spec(anchors, masks)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_waking_loop(
                0.0, anchors, masks, edge, include_blink=False, ring_alpha=0.0
            )
            s = _smoothstep_scalar(0.0, 1.0, p)
            w_body = _smoothstep_scalar(0.0, 0.88, p)
            # 极短 2 帧峰值动势同轴交接（仅 p=0.417 与 p=0.50 交接，交接轮廓紧贴零双耳残影）
            w_ear = _smoothstep_scalar(0.37, 0.52, p)
            base_p = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s, right_ear_raised=False)
            # 垂耳沿耳根上拱抬起 + 耳尖顺重力微下折 + 3D 透视微收短（全程 x<=0.95 绝不触右边界切平）
            lift_p = _smoothstep_scalar(0.0, 0.52, p)
            drop_r_deg = 24.0 * lift_p
            drop_r_whip = -16.0 * lift_p
            drop_r_scale = _lerp(1.0, 0.72, lift_p)
            drop_r_shx = -0.024 * lift_p
            drop_r_shy = -0.064 * lift_p
            params = WarpParams(
                bob_y=base_p.bob_y,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch,
                breath=base_p.breath,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_ear_deg=base_p.left_ear_deg,
                left_ear_whip_deg=base_p.left_ear_whip_deg,
                right_ear_deg=drop_r_deg,
                right_ear_whip_deg=drop_r_whip,
                right_ear_scale=drop_r_scale,
                right_ear_shift_x=drop_r_shx,
                right_ear_shift_y=drop_r_shy,
                right_ear_raised=False,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            # 高翘耳交接瞬间大幅压低贴合垂耳拱起位置，随后弹性甩起并带柔和回弹抵达 loop0
            up_progress = _smoothstep_scalar(0.36, 1.0, p)
            overshoot = 5.0 * math.sin(_clamp01((p - 0.56) / 0.44) * math.pi)
            raised_r_params = WarpParams(
                bob_y=base_p.bob_y,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch,
                breath=base_p.breath,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_ear_deg=base_p.left_ear_deg,
                left_ear_whip_deg=base_p.left_ear_whip_deg,
                right_ear_deg=_lerp(-44.0, loop0_p.right_ear_deg, up_progress) + overshoot,
                right_ear_whip_deg=(
                    _lerp(-18.0, loop0_p.right_ear_whip_deg, up_progress) + 0.45 * overshoot
                ),
                right_ear_scale=_lerp(0.88, 1.0, up_progress),
                right_ear_shift_x=_lerp(0.014, 0.0, up_progress),
                right_ear_shift_y=_lerp(0.042, 0.0, up_progress),
                right_ear_raised=True,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            ring_alpha = _smoothstep_scalar(0.25, 1.0, p)
            u_ring = ((idx - intro_frames) / float(loop_frames)) % 1.0
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": _draw_waking_rings_np(edge, star_pt, u_ring, ring_alpha),
                "layer_blend": {
                    "body_blend_img": loop0_img,
                    "body_blend_ear_key": "waking",
                    "body_blend_w": w_body,
                    "body_underfill_w": _smoothstep_scalar(0.0, 0.32, p),
                    "ear_blend_key": "waking",
                    "left_ear_blend_w": s,
                    "right_ear_blend_key": "waking",
                    "right_ear_blend_w": w_ear,
                    "right_ear_alt_params": raised_r_params,
                },
            }
            return neutral_img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks)
            q = 1.0 - (j + 1) / float(outro_frames)  # (0, 1) 从 Loop(0) 柔缓落回 idle #30
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_waking_loop(
                0.0, anchors, masks, edge, include_blink=False, ring_alpha=0.0
            )
            s = _smoothstep_scalar(0.0, 1.0, q)
            w_body = _smoothstep_scalar(0.08, 1.0, q)
            w_ear = _smoothstep_scalar(0.37, 0.52, q)
            base_p = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s, right_ear_raised=False)
            lift_q = _smoothstep_scalar(0.0, 0.52, q)
            drop_r_deg = 24.0 * lift_q
            drop_r_whip = -16.0 * lift_q
            drop_r_scale = _lerp(1.0, 0.72, lift_q)
            drop_r_shx = -0.024 * lift_q
            drop_r_shy = -0.064 * lift_q
            params = WarpParams(
                bob_y=base_p.bob_y,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch,
                breath=base_p.breath,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_ear_deg=base_p.left_ear_deg,
                left_ear_whip_deg=base_p.left_ear_whip_deg,
                right_ear_deg=drop_r_deg,
                right_ear_whip_deg=drop_r_whip,
                right_ear_scale=drop_r_scale,
                right_ear_shift_x=drop_r_shx,
                right_ear_shift_y=drop_r_shy,
                right_ear_raised=False,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            up_progress = _smoothstep_scalar(0.36, 1.0, q)
            raised_r_params = WarpParams(
                bob_y=base_p.bob_y,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch,
                breath=base_p.breath,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_ear_deg=base_p.left_ear_deg,
                left_ear_whip_deg=base_p.left_ear_whip_deg,
                right_ear_deg=_lerp(-44.0, loop0_p.right_ear_deg, up_progress),
                right_ear_whip_deg=_lerp(-18.0, loop0_p.right_ear_whip_deg, up_progress),
                right_ear_scale=_lerp(0.88, 1.0, up_progress),
                right_ear_shift_x=_lerp(0.014, 0.0, up_progress),
                right_ear_shift_y=_lerp(0.042, 0.0, up_progress),
                right_ear_raised=True,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            ring_alpha = _smoothstep_scalar(0.0, 0.78, q)
            u_ring = ((j + 1) / float(loop_frames)) % 1.0
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": _draw_waking_rings_np(edge, star_pt, u_ring, ring_alpha),
                "layer_blend": {
                    "body_blend_img": loop0_img,
                    "body_blend_ear_key": "waking",
                    "body_blend_w": w_body,
                    "body_underfill_w": _smoothstep_scalar(0.0, 0.32, q),
                    "ear_blend_key": "waking",
                    "left_ear_blend_w": s,
                    "right_ear_blend_key": "waking",
                    "right_ear_blend_w": w_ear,
                    "right_ear_alt_params": raised_r_params,
                },
            }
            return neutral_img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_waking_loop(u_loop, anchors, masks, edge)
        return img, "waking", params, finish

    if clip_name == "working":
        # 云端思考三段式（12 起势 + 70 无缝核心循环 + 12 收势）：
        # 起势借一次自然眨眼将视线由正视切向左上、头柔缓左倾、星尘缓缓升起；
        # 收势再借一次自然眨眼收回正视、头回正、星尘淡出至 idle #30。
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_working_loop(0.0, anchors, masks)
            w_bh, w_bf = _blink_curve(p, center=0.45, half_span=0.25)
            # 在全闭眼瞬间（p=0.41..0.48）无缝切换凝眸方向，睁眼即专注左上无瞳孔重影
            gaze_w = _smoothstep_scalar(0.41, 0.48, p)
            img = Image.blend(neutral_img, loop0_img, gaze_w)
            img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)
            params = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            u_sp = ((idx - intro_frames) / float(loop_frames)) % 1.0
            sp_alpha = _smoothstep_scalar(0.18, 1.0, p)
            ear_w = _smoothstep_scalar(0.25, 0.75, p)
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": (1.0 - max(w_bh, w_bf))
                * _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": _eval_working_sparkles(star_pt, u_sp, sp_alpha),
                "extra_add_np": None,
                "layer_blend": {
                    "ear_blend_key": "working_left",
                    "left_ear_blend_w": ear_w,
                    "right_ear_blend_key": "working_left",
                    "right_ear_blend_w": ear_w,
                },
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks)
            r = (j + 1) / float(outro_frames)  # (0, 1) 收势进度
            q = 1.0 - r
            s = _smoothstep_scalar(0.0, 1.0, q)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_working_loop(0.0, anchors, masks)
            w_bh, w_bf = _blink_curve(r, center=0.45, half_span=0.25)
            gaze_back = _smoothstep_scalar(0.41, 0.48, r)
            img = Image.blend(loop0_img, neutral_img, gaze_back)
            img = _apply_blink_layer(img, blink_half, blink, masks["eyes"], w_bh, w_bf)
            params = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            u_sp = ((j + 1) / float(loop_frames)) % 1.0
            sp_alpha = _smoothstep_scalar(0.0, 0.78, q)
            ear_w = _smoothstep_scalar(0.25, 0.75, q)
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": (1.0 - max(w_bh, w_bf))
                * _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": _eval_working_sparkles(star_pt, u_sp, sp_alpha),
                "extra_add_np": None,
                "layer_blend": {
                    "ear_blend_key": "working_left",
                    "left_ear_blend_w": ear_w,
                    "right_ear_blend_key": "working_left",
                    "right_ear_blend_w": ear_w,
                },
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_working_loop(u_loop, anchors, masks)
        return img, "working_left", params, finish

    if clip_name == "making_something":
        # 温暖对话三段式（10 起势 + 58 无缝核心循环 + 10 收势）：
        # 起势轻吸气微抬下巴、双耳微扬自然衔接第一音节张口；
        # 收势合唇微笑、双耳柔缓垂正至 idle #30。
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            arc = math.sin(p * math.pi)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_making_loop(0.0, anchors, masks)
            img = Image.blend(neutral_img, loop0_img, s)
            base_p = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            params = WarpParams(
                bob_y=base_p.bob_y - 0.004 * arc,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch + 0.008 * arc,
                breath=base_p.breath + 0.34 * arc,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y - 0.007 * arc,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom + 0.006 * arc,
                left_ear_deg=base_p.left_ear_deg + 6.5 * arc,
                left_ear_whip_deg=base_p.left_ear_whip_deg + 3.0 * arc,
                right_ear_deg=base_p.right_ear_deg + 6.5 * arc,
                right_ear_whip_deg=base_p.right_ear_whip_deg + 3.0 * arc,
                curl_deg=base_p.curl_deg - 4.0 * arc,
                pendant_lift=base_p.pendant_lift - 0.003 * arc,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": None,
                "layer_blend": None,
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks)
            q = 1.0 - (j + 1) / float(outro_frames)
            s = _smoothstep_scalar(0.0, 1.0, q)
            settle = math.sin(q * math.pi)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_making_loop(0.0, anchors, masks)
            img = Image.blend(neutral_img, loop0_img, s)
            base_p = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            params = WarpParams(
                bob_y=base_p.bob_y + 0.002 * settle,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch - 0.004 * settle,
                breath=base_p.breath - 0.16 * settle,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y + 0.003 * settle,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_ear_deg=base_p.left_ear_deg - 2.5 * settle,
                left_ear_whip_deg=base_p.left_ear_whip_deg - 1.5 * settle,
                right_ear_deg=base_p.right_ear_deg - 2.5 * settle,
                right_ear_whip_deg=base_p.right_ear_whip_deg - 1.5 * settle,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                fur_wave_phase=base_p.fur_wave_phase,
                fur_wave_amp=base_p.fur_wave_amp,
            )
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": None,
                "layer_blend": None,
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_making_loop(u_loop, anchors, masks)
        return img, "master", params, finish

    if clip_name == "waiting_for_subagents":
        # 高危审批护主态三段式（12 起势 + 46 无缝核心循环 + 12 收势）：
        # 起势眼神由柔转坚定、微俯首聚力、胸口光晕从冰蓝平滑渐变琥珀金、护盾由内向外放大展开；
        # 收势护盾收拢消散、色温柔回冰蓝、展颜回正至 idle #30。
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_approval_loop(
                0.0, anchors, edge, shield_scale=1.0, shield_alpha=0.0
            )
            params = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            u_sh = ((idx - intro_frames) / float(loop_frames)) % 1.0
            pulse0 = 0.5 + 0.5 * math.sin(-0.35)
            sh_scale = 0.30 + 0.70 * _smoothstep_scalar(0.10, 1.0, p)
            sh_alpha = _smoothstep_scalar(0.10, 0.92, p)
            extra_add_np = _draw_amber_shield_np(
                edge, star_pt, u_sh, pulse0 * s, scale_mult=sh_scale, alpha_mult=sh_alpha
            )
            sh_sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
            if sh_alpha > 0.005:
                tau_sh = 2.0 * math.pi * u_sh
                for k in range(4):
                    ang = tau_sh + k * (math.pi * 0.5)
                    rad = (0.145 + 0.012 * pulse0 * s) * sh_scale
                    sx = star_pt[0] + math.cos(ang) * rad
                    sy = star_pt[1] + math.sin(ang) * rad
                    col = (int(255 * sh_alpha), int(206 * sh_alpha), int(86 * sh_alpha))
                    sh_sparkles.append((sx, sy, (2.4 + 1.1 * pulse0) * sh_alpha, col))
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": sh_sparkles,
                "extra_add_np": extra_add_np,
                "layer_blend": {
                    "body_blend_img": loop0_img,
                    "body_blend_ear_key": "approval",
                    "body_blend_w": s,
                    "ear_blend_key": "approval",
                    "left_ear_blend_w": s,
                    "right_ear_blend_key": "approval",
                    "right_ear_blend_w": s,
                },
            }
            return neutral_img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks)
            q = 1.0 - (j + 1) / float(outro_frames)
            s = _smoothstep_scalar(0.0, 1.0, q)
            neutral_img = _build_neutral_base_img(anchors, masks)
            loop0_img, loop0_p, loop0_f = _eval_approval_loop(
                0.0, anchors, edge, shield_scale=1.0, shield_alpha=0.0
            )
            params = _lerp_warp_params(NEUTRAL_PARAMS, loop0_p, s)
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            u_sh = ((j + 1) / float(loop_frames)) % 1.0
            pulse0 = 0.5 + 0.5 * math.sin(-0.35)
            sh_scale = 0.30 + 0.70 * _smoothstep_scalar(0.0, 0.88, q)
            sh_alpha = _smoothstep_scalar(0.0, 0.80, q)
            extra_add_np = _draw_amber_shield_np(
                edge, star_pt, u_sh, pulse0 * s, scale_mult=sh_scale, alpha_mult=sh_alpha
            )
            sh_sparkles = []
            if sh_alpha > 0.005:
                tau_sh = 2.0 * math.pi * u_sh
                for k in range(4):
                    ang = tau_sh + k * (math.pi * 0.5)
                    rad = (0.145 + 0.012 * pulse0 * s) * sh_scale
                    sx = star_pt[0] + math.cos(ang) * rad
                    sy = star_pt[1] + math.sin(ang) * rad
                    col = (int(255 * sh_alpha), int(206 * sh_alpha), int(86 * sh_alpha))
                    sh_sparkles.append((sx, sy, (2.4 + 1.1 * pulse0) * sh_alpha, col))
            finish = {
                "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(NEUTRAL_GLOW_INTENSITY, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(NEUTRAL_CHIN_LIFT, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(NEUTRAL_EYE_TWINKLE, loop0_f["eye_twinkle"], s),
                "sparkles": sh_sparkles,
                "extra_add_np": extra_add_np,
                "layer_blend": {
                    "body_blend_img": loop0_img,
                    "body_blend_ear_key": "approval",
                    "body_blend_w": s,
                    "ear_blend_key": "approval",
                    "left_ear_blend_w": s,
                    "right_ear_blend_key": "approval",
                    "right_ear_blend_w": s,
                },
            }
            return neutral_img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_approval_loop(u_loop, anchors, edge)
        return img, "approval", params, finish

    if clip_name == "milestone_level_up":
        # 欢呼庆祝单次大戏（70 帧）：首帧 idx=0 与尾帧 idx=69 与 idle #30 像素级严丝合缝
        if idx == 0 or idx == n_frames - 1:
            return _neutral_frame_spec(anchors, masks)
        u = idx / float(max(1, n_frames - 1))
        tau = 2.0 * math.pi * u
        neutral_img = _build_neutral_base_img(anchors, masks)
        layer_blend: dict[str, Any] | None = None
        eye_open = 1.0

        if u < 0.08:
            t_in = _smoothstep_scalar(0.0, 0.08, u)
            smile_w = _lerp(NEUTRAL_SMILE_W, 0.90, t_in)
            img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w * 0.85)
            img = _blend_masked(
                img, smile_deep, masks["eyes"], _lerp(NEUTRAL_SMILE_W * 0.25, 0.45, t_in)
            )
            img = _blend_masked(
                img, smile_deep, masks["pendant"], _lerp(NEUTRAL_SMILE_W * 0.45, 0.65, t_in)
            )
            joy = 0.24 * t_in
            eye_open = 1.0 - 0.15 * t_in
        elif u < 0.15:
            t_tr = (u - 0.08) / 0.07
            pre_img = _blend_masked(smile_deep, speak_ah, masks["mouth_cheeks"], 0.95 * t_tr)
            pre_img = _blend_masked(
                pre_img, blink_half, masks["eyes"], _smoothstep_scalar(0.0, 0.7, t_tr)
            )
            w_cel = _smoothstep_scalar(0.25, 1.0, t_tr)
            img = pre_img
            if w_cel > 0.005:
                layer_blend = {
                    "body_blend_img": celebrate,
                    "body_blend_ear_key": "celebrate",
                    "body_blend_w": w_cel,
                    "ear_blend_key": "celebrate",
                    "left_ear_blend_w": w_cel,
                    "right_ear_blend_key": "celebrate",
                    "right_ear_blend_w": w_cel,
                }
            joy = 0.24 + 0.62 * _smoothstep_scalar(0.0, 1.0, t_tr)
            eye_open = max(0.0, 0.85 * (1.0 - t_tr))
        elif u < 0.76:
            sub = (u - 0.15) / 0.61
            img = celebrate
            ear_key = "celebrate"
            joy = 0.86 + 0.14 * math.sin(sub * math.pi)
            eye_open = 0.0
        elif u < 0.84:
            t_o1 = (u - 0.76) / 0.08
            post_img = _blend_masked(
                smile_deep, speak_oh, masks["mouth_cheeks"], 0.85 * (1.0 - t_o1)
            )
            post_img = _blend_masked(post_img, blink, masks["eyes"], 1.0)
            w_cel = 1.0 - _smoothstep_scalar(0.0, 0.75, t_o1)
            img = post_img
            if w_cel > 0.005:
                layer_blend = {
                    "body_blend_img": celebrate,
                    "body_blend_ear_key": "celebrate",
                    "body_blend_w": w_cel,
                    "ear_blend_key": "celebrate",
                    "left_ear_blend_w": w_cel,
                    "right_ear_blend_key": "celebrate",
                    "right_ear_blend_w": w_cel,
                }
            joy = 0.86 * (1.0 - 0.55 * _smoothstep_scalar(0.0, 1.0, t_o1))
            eye_open = 0.0
        elif u < 0.91:
            t_o2 = (u - 0.84) / 0.07
            img = _blend_masked(smile_deep, blink_half, masks["eyes"], 1.0 - t_o2)
            joy = 0.39 * (1.0 - 0.60 * t_o2)
            eye_open = 0.55 * t_o2
        else:
            t_o3 = _smoothstep_scalar(0.91, 1.0, u)
            img = Image.blend(smile_deep, neutral_img, t_o3)
            joy = 0.156 * (1.0 - t_o3)
            eye_open = _lerp(0.55, 1.0, t_o3)

        squat = _pulse(u, 0.0, 0.14)
        hop1 = _pulse(u, 0.11, 0.46)
        hop2 = _pulse(u, 0.43, 0.78) * 0.82
        land = _pulse(u, 0.76, 0.96) * 0.35
        hop_y = 0.014 * squat - 0.030 * hop1 - 0.023 * hop2 + 0.008 * land
        stretch = -0.030 * squat + 0.038 * hop1 + 0.028 * hop2 - 0.012 * land

        ear_lift = 18.0 * _pulse(u, 0.17, 0.54) + 15.0 * _pulse(u, 0.48, 0.84) - 5.5 * squat
        ear_sway = 7.0 * math.sin(tau * 2.0 - 0.45) * joy
        params = WarpParams(
            bob_y=hop_y,
            sway_x=0.011 * math.sin(tau * 2.0) * joy,
            stretch=stretch,
            breath=0.85 * joy,
            head_tilt_deg=7.2 * math.sin(tau * 2.0) * joy,
            head_nod_y=-0.009 * (hop1 + hop2) + 0.007 * squat,
            head_shift_x=0.012 * math.sin(tau * 2.0) * joy,
            head_zoom=0.024 * (hop1 + hop2),
            left_ear_deg=ear_lift + ear_sway,
            left_ear_whip_deg=9.0 * math.sin(tau * 2.0 - 0.85) * joy + 5.5 * (hop1 + hop2),
            right_ear_deg=ear_lift - ear_sway,
            right_ear_whip_deg=-9.0 * math.sin(tau * 2.0 - 0.85) * joy + 5.5 * (hop1 + hop2),
            curl_deg=-12.0 * math.cos(tau * 2.0 - 0.35) * joy,
            pendant_lift=-0.010 * joy,
            cheek_puff=_lerp(0.32 * NEUTRAL_SMILE_W, 0.82, _clamp01(joy)),
            fur_wave_phase=tau * 4.0,
            fur_wave_amp=0.026 * joy,
        )

        if joy > 0.20:
            star_pt = _forward_track_pt(STAR_CENTER, params, is_head=False)
            prog = _clamp01((u - 0.10) / 0.72)
            for k in range(12):
                ang = k * (2.0 * math.pi / 12.0) + 0.28 + 0.35 * prog
                dist = 0.075 + 0.265 * ((prog + (k % 3) * 0.14) % 1.0)
                sx = star_pt[0] + math.cos(ang) * dist
                sy = star_pt[1] - 0.10 + math.sin(ang) * dist * 0.86
                fade = math.sin(prog * math.pi) * joy
                col = (255, 224, 130) if k % 2 == 0 else (150, 242, 255)
                tinted = (int(col[0] * fade), int(col[1] * fade), int(col[2] * fade))
                sparkles.append((sx, sy, 3.6 * fade, tinted))

        glow_mix = _clamp01(joy * 1.15)
        finish = {
            "glow_color": _lerp_color(NEUTRAL_GLOW_COLOR, (218, 234, 170), glow_mix),
            "glow_intensity": NEUTRAL_GLOW_INTENSITY + 0.34 * joy,
            "chin_lift": NEUTRAL_CHIN_LIFT + 0.15 * joy,
            "eye_twinkle": NEUTRAL_EYE_TWINKLE * eye_open,
            "sparkles": sparkles,
            "extra_add_np": None,
            "layer_blend": layer_blend,
        }
        return img, ear_key, params, finish

    raise ValueError(f"未知剪辑类型: {clip_name}")


# ---------------- 多进程工作池状态 ----------------
_WORKER_CTX: dict[str, Any] = {}


def _init_worker(src_dir_str: str, edge: int, ss_factor: int, grid_n: int) -> None:
    src_dir = Path(src_dir_str)
    ss_size = edge * ss_factor
    black_lut = _build_black_level_lut()
    vignette_ss = _make_circular_vignette_np(ss_size, r_inner=0.955, r_outer=0.992)
    vignette_466 = _make_circular_vignette_np(edge, r_inner=0.942, r_outer=0.985)

    required_names = (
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
    )
    anchors = {
        name: _prepare_anchor_ss(src_dir / f"{name}.jpg", ss_size, black_lut, vignette_ss)
        for name in required_names
    }
    masks = {
        "eyes": _make_ellipse_mask_pil(
            ss_size,
            [
                (LEFT_EYE_C[0], LEFT_EYE_C[1] - 0.004, 0.098, 0.082),
                (RIGHT_EYE_C[0], RIGHT_EYE_C[1] - 0.004, 0.098, 0.082),
            ],
            blur_ratio=0.020,
        ),
        "mouth_cheeks": _make_ellipse_mask_pil(
            ss_size,
            [
                (_map_pt(0.500, 0.565)[0], _map_pt(0.500, 0.565)[1], 0.205, 0.116),
            ],
            blur_ratio=0.025,
        ),
        "face_lower": _make_ellipse_mask_pil(
            ss_size,
            [
                (_map_pt(0.500, 0.545)[0], _map_pt(0.500, 0.545)[1], 0.238, 0.144),
            ],
            blur_ratio=0.028,
        ),
        "pendant": _make_ellipse_mask_pil(
            ss_size,
            [
                (STAR_CENTER[0], STAR_CENTER[1] - 0.024, 0.188, 0.182),
            ],
            blur_ratio=0.030,
        ),
    }

    # 为 5 种耳朵色温/形态预计算独立双耳 RGBA 图层与头身不透明度掩码（每进程只算一次）
    ear_sets: dict[str, dict[str, Any]] = {}
    for key, wk, cel in (
        ("master", False, False),
        ("waking", True, False),
        ("working_left", False, False),
        ("approval", False, False),
        ("celebrate", False, True),
    ):
        body_alpha, l_ext, r_ext = _build_ear_split_masks_ss(
            anchors[key], waking_mode=wk, celebrate_mode=cel
        )
        ear_sets[key] = {
            "body_alpha": body_alpha,
            "left_rgba": _make_rgba_layer(anchors[key], l_ext),
            "right_rgba": _make_rgba_layer(anchors[key], r_ext),
        }

    _WORKER_CTX.clear()
    _WORKER_CTX.update(
        {
            "edge": edge,
            "ss_size": ss_size,
            "grid_n": grid_n,
            "anchors": anchors,
            "masks": masks,
            "ear_sets": ear_sets,
            "vignette_466": vignette_466,
        }
    )


def _composite_premul_layers(
    left_rgba: Image.Image, right_rgba: Image.Image, body_rgba: Image.Image
) -> Image.Image:
    """将预乘 RGBA 图层按真 3D 遮挡顺序（纯黑底 -> 左耳 -> 右耳 -> 毛绒头身压前）无杂边合成。"""
    la = np.asarray(left_rgba, dtype=np.float32)
    ra = np.asarray(right_rgba, dtype=np.float32)
    ba = np.asarray(body_rgba, dtype=np.float32)

    # 双耳相加（左右空间不重叠，安全取最大/预乘叠加）
    ear_rgb = np.minimum(255.0, la[:, :, :3] + ra[:, :, :3])
    # 预乘 Alpha Over：body 覆盖在双耳之前，自然遮挡耳根过渡边，零黑缝零白边
    body_a = ba[:, :, 3:4] / 255.0
    comp = ba[:, :, :3] + ear_rgb * (1.0 - body_a)
    return Image.fromarray(np.clip(np.round(comp), 0, 255).astype(np.uint8), mode="RGB")


def _render_single_task(task: tuple[str, int, int, int, int, str]) -> str:
    clip_name, idx, n_frames, intro_frames, outro_frames, out_path_str = task
    edge: int = _WORKER_CTX["edge"]
    ss_size: int = _WORKER_CTX["ss_size"]
    grid_n: int = _WORKER_CTX["grid_n"]
    anchors: dict[str, Image.Image] = _WORKER_CTX["anchors"]
    masks: dict[str, Image.Image] = _WORKER_CTX["masks"]
    ear_sets: dict[str, dict[str, Any]] = _WORKER_CTX["ear_sets"]
    vignette_466: np.ndarray = _WORKER_CTX["vignette_466"]

    img_ss, ear_key, params, finish = _compose_frame_spec(
        clip_name, idx, n_frames, intro_frames, outro_frames, anchors, masks, edge
    )
    eset = ear_sets[ear_key]
    lb: dict[str, Any] | None = finish.get("layer_blend")

    # 1. 构造头身预乘 RGBA 层（跨形态无残耳双层混合 + 抬耳露颊绒毛补全）并做头身网格变形
    body_rgba_src = _make_rgba_layer(img_ss, eset["body_alpha"])
    if lb and lb.get("body_blend_img") is not None:
        bw = _clamp01(float(lb.get("body_blend_w", 0.0)))
        uf_w = _clamp01(float(lb.get("body_underfill_w", 0.0)))
        if bw > 0.002 or uf_w > 0.002:
            b_key = str(lb.get("body_blend_ear_key", ear_key))
            body_rgba_b = _make_rgba_layer(lb["body_blend_img"], ear_sets[b_key]["body_alpha"])
            if uf_w > 0.002:
                # 当垂耳抬离右脸颊时，用目标图完整的奶油毛绒脸颊边缘补全原遮挡处，彻底消灭耳颊暗缝
                aa = np.asarray(body_rgba_src, dtype=np.float32)
                bb = np.asarray(body_rgba_b, dtype=np.float32)
                a_norm = aa[:, :, 3:4] / 255.0
                # 在 aa 已覆盖区按 bw 融合；在 aa 透明的露颊边缘区按 max(bw, uf_w) 补齐
                eff_w = bw + (1.0 - a_norm) * max(0.0, uf_w - bw)
                mixed = aa * (1.0 - eff_w) + bb * eff_w
                body_rgba_src = Image.fromarray(
                    np.clip(np.round(mixed), 0, 255).astype(np.uint8), mode="RGBA"
                )
            else:
                body_rgba_src = (
                    body_rgba_b if bw >= 0.998 else Image.blend(body_rgba_src, body_rgba_b, bw)
                )
    body_mesh = _build_body_head_mesh(ss_size, params, grid_n=grid_n)
    body_warped = body_rgba_src.transform(
        (ss_size, ss_size), Image.Transform.MESH, body_mesh, resample=Image.Resampling.BICUBIC
    )

    # 2. 独立左耳、右耳分别做全局单射柔体骨骼弯曲变形（支持垂耳->高翘耳双骨骼无缝交叉过渡）
    ear_grid = max(28, (grid_n * 3) // 4)
    l_mesh = _build_ear_mesh(ss_size, params, side="left", grid_n=ear_grid)
    r_mesh = _build_ear_mesh(ss_size, params, side="right", grid_n=ear_grid)
    left_warped = eset["left_rgba"].transform(
        (ss_size, ss_size), Image.Transform.MESH, l_mesh, resample=Image.Resampling.BICUBIC
    )
    if lb and lb.get("ear_blend_key"):
        lw = _clamp01(float(lb.get("left_ear_blend_w", 0.0)))
        if lw > 0.002:
            l_alt = ear_sets[str(lb["ear_blend_key"])]["left_rgba"].transform(
                (ss_size, ss_size), Image.Transform.MESH, l_mesh, resample=Image.Resampling.BICUBIC
            )
            left_warped = l_alt if lw >= 0.998 else Image.blend(left_warped, l_alt, lw)

    if lb and lb.get("right_ear_blend_key"):
        rw = _clamp01(float(lb.get("right_ear_blend_w", 0.0)))
        r_key_b = str(lb["right_ear_blend_key"])
        r_alt_params: WarpParams | None = lb.get("right_ear_alt_params")
        r_mesh_b = (
            _build_ear_mesh(ss_size, r_alt_params, side="right", grid_n=ear_grid)
            if r_alt_params is not None
            else r_mesh
        )
        if rw <= 0.002:
            right_warped = eset["right_rgba"].transform(
                (ss_size, ss_size), Image.Transform.MESH, r_mesh, resample=Image.Resampling.BICUBIC
            )
        elif rw >= 0.998:
            right_warped = ear_sets[r_key_b]["right_rgba"].transform(
                (ss_size, ss_size),
                Image.Transform.MESH,
                r_mesh_b,
                resample=Image.Resampling.BICUBIC,
            )
        else:
            r_a = eset["right_rgba"].transform(
                (ss_size, ss_size),
                Image.Transform.MESH,
                r_mesh,
                resample=Image.Resampling.BICUBIC,
            )
            r_b = ear_sets[r_key_b]["right_rgba"].transform(
                (ss_size, ss_size),
                Image.Transform.MESH,
                r_mesh_b,
                resample=Image.Resampling.BICUBIC,
            )
            right_warped = Image.blend(r_a, r_b, rw)
    else:
        right_warped = eset["right_rgba"].transform(
            (ss_size, ss_size), Image.Transform.MESH, r_mesh, resample=Image.Resampling.BICUBIC
        )

    # 3. 932P 真 3D 遮挡合成 -> 一步 Lanczos 抗锯齿下采样至 466P -> 追踪光影收尾
    comp_ss = _composite_premul_layers(left_warped, right_warped, body_warped)
    frame_out = (
        comp_ss.resize((edge, edge), Image.Resampling.LANCZOS) if ss_size != edge else comp_ss
    )
    final_img = _apply_finish_466(
        frame_out,
        vignette_466=vignette_466,
        params=params,
        glow_color=finish["glow_color"],
        glow_intensity=finish["glow_intensity"],
        chin_lift=finish["chin_lift"],
        eye_twinkle=finish["eye_twinkle"],
        sparkles=finish["sparkles"],
        extra_add_np=finish["extra_add_np"],
    )
    final_img.save(Path(out_path_str), format="PNG", compress_level=3)
    return out_path_str


def build_contact_sheet(
    frames_root: Path,
    clip_specs: tuple[tuple[str, int, bool, int, int], ...],
    sheet_path: Path,
    cols: int = 8,
    cell_size: int = 233,
) -> Path:
    rows = len(clip_specs)
    pad = 8
    label_h = 26
    w = cols * cell_size + (cols + 1) * pad
    h = rows * (cell_size + label_h) + (rows + 1) * pad
    sheet = Image.new("RGB", (w, h), (14, 16, 22))
    draw = ImageDraw.Draw(sheet)

    for r, (clip_name, n_frames, _loop, intro_n, outro_n) in enumerate(clip_specs):
        y0 = pad + r * (cell_size + label_h + pad)
        clip_dir = frames_root / clip_name
        if intro_n > 0 and outro_n > 0 and cols == 8:
            loop_end = n_frames - outro_n
            sample_idxs = [
                0,
                max(1, intro_n // 2),
                intro_n,
                intro_n + (loop_end - intro_n) // 3,
                intro_n + (2 * (loop_end - intro_n)) // 3,
                loop_end,
                loop_end + max(1, outro_n // 2),
                n_frames - 1,
            ]
        else:
            sample_idxs = [
                min(n_frames - 1, int(round(c * (n_frames - 1) / max(1, cols - 1))))
                for c in range(cols)
            ]
        for c, f_idx in enumerate(sample_idxs):
            x0 = pad + c * (cell_size + pad)
            fp = clip_dir / f"frame_{f_idx:04d}.png"
            if fp.is_file():
                with Image.open(fp) as im:
                    thumb = im.resize((cell_size, cell_size), Image.Resampling.LANCZOS)
                sheet.paste(thumb, (x0, y0 + label_h))
            tag = ""
            if intro_n > 0 and outro_n > 0:
                if f_idx < intro_n:
                    tag = " [In]"
                elif f_idx >= n_frames - outro_n:
                    tag = " [Out]"
                else:
                    tag = " [Lp]"
            draw.text((x0 + 6, y0 + 5), f"{clip_name} #{f_idx}{tag}", fill=(205, 220, 240))

    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(sheet_path, format="PNG", compress_level=4)
    return sheet_path


def _verify_neutral_anchors(
    out_dir: Path, clip_specs: tuple[tuple[str, int, bool, int, int], ...]
) -> dict[str, int]:
    """逐像素核验各动作起势首帧与收势末帧与 idle #30 全局基准姿态严格零偏差。"""
    idle_spec = next((s for s in clip_specs if s[0] == "idle"), None)
    if idle_spec is None:
        return {}
    center_idx = (idle_spec[1] - 1) // 2
    ref_path = out_dir / "idle" / f"frame_{center_idx:04d}.png"
    with Image.open(ref_path) as im:
        ref_arr = np.asarray(im.convert("RGB"), dtype=np.int16)

    max_diffs: dict[str, int] = {}
    for clip_name, n_frames, _loop, _intro_n, _outro_n in clip_specs:
        if clip_name == "idle":
            continue
        for tag, f_idx in (("first", 0), ("last", n_frames - 1)):
            fp = out_dir / clip_name / f"frame_{f_idx:04d}.png"
            with Image.open(fp) as im:
                cur_arr = np.asarray(im.convert("RGB"), dtype=np.int16)
            diff = int(np.max(np.abs(cur_arr - ref_arr)))
            max_diffs[f"{clip_name}_{tag}"] = diff
            if diff != 0:
                raise RuntimeError(
                    f"基准姿态对齐校验失败: {clip_name} #{f_idx} 与 idle #{center_idx} "
                    f"最大像素差={diff}"
                )
    return max_diffs


def render_all_60fps(
    src_dir: Path,
    out_dir: Path,
    *,
    edge: int = 466,
    ss_factor: int = 2,
    grid_n: int = 44,
    workers: int | None = None,
    clip_specs: tuple[tuple[str, int, bool, int, int], ...] = CLIP_SPECS_60FPS,
    preview_sheet: Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    tasks: list[tuple[str, int, int, int, int, str]] = []
    for clip_name, n_frames, _loop, intro_n, outro_n in clip_specs:
        cdir = out_dir / clip_name
        cdir.mkdir(parents=True, exist_ok=True)
        for old in cdir.glob("frame_*.png"):
            old.unlink()
        for idx in range(n_frames):
            tasks.append(
                (clip_name, idx, n_frames, intro_n, outro_n, str(cdir / f"frame_{idx:04d}.png"))
            )

    max_workers = workers or max(1, min(os.cpu_count() or 4, 16))
    if max_workers == 1:
        _init_worker(str(src_dir), edge, ss_factor, grid_n)
        for t in tasks:
            _render_single_task(t)
    else:
        with ProcessPoolExecutor(
            max_workers=max_workers,
            initializer=_init_worker,
            initargs=(str(src_dir), edge, ss_factor, grid_n),
        ) as ex:
            for _ in ex.map(_render_single_task, tasks, chunksize=4):
                pass

    # 写出三段式剪辑切分元数据供 pack_bbdv.py 自动装配 loop_start_rel / loop_end_rel
    clips_meta_payload: dict[str, Any] = {"clips": {}}
    for clip_name, n_frames, is_loop, intro_n, outro_n in clip_specs:
        clips_meta_payload["clips"][clip_name] = {
            "total_frames": n_frames,
            "is_loop": is_loop,
            "intro_frames": intro_n,
            "loop_frames": n_frames - intro_n - outro_n,
            "outro_frames": outro_n,
        }
    (out_dir / "clips_meta.json").write_text(
        json.dumps(clips_meta_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    anchor_diffs = _verify_neutral_anchors(out_dir, clip_specs)

    sheet_out = None
    if preview_sheet is not None:
        sheet_out = str(build_contact_sheet(out_dir, clip_specs, preview_sheet))

    elapsed = time.perf_counter() - t0
    return {
        "edge": edge,
        "ss_factor": ss_factor,
        "grid_n": grid_n,
        "workers": max_workers,
        "total_frames": len(tasks),
        "elapsed_sec": round(elapsed, 2),
        "clips": clips_meta_payload["clips"],
        "neutral_anchor_max_diff": anchor_diffs,
        "preview_sheet": sheet_out,
    }


def _parse_clip_counts(raw: str | None) -> tuple[tuple[str, int, bool, int, int], ...]:
    if not raw:
        return CLIP_SPECS_60FPS
    parts = [int(x.strip()) for x in raw.split(",") if x.strip()]
    if len(parts) != len(CLIP_SPECS_60FPS):
        raise ValueError(f"--clip-counts 需提供 {len(CLIP_SPECS_60FPS)} 个逗号分隔帧数")
    out: list[tuple[str, int, bool, int, int]] = []
    for (name, _old_cnt, loop, intro_n, outro_n), cnt in zip(CLIP_SPECS_60FPS, parts, strict=True):
        if intro_n > 0 and outro_n > 0 and cnt < intro_n + outro_n + 2:
            raise ValueError(f"三段式剪辑 {name} 总帧数 {cnt} 过小")
        out.append((name, cnt, loop, intro_n, outro_n))
    return tuple(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="渲染毛绒小棕（Starling）466x466 原生 60 FPS 分层骨骼全身连续变形帧序列"
    )
    parser.add_argument(
        "--src-dir", type=Path, default=DEFAULT_SRC_DIR, help="12 张 1024P 原图目录"
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="输出 PNG 序列帧根目录")
    parser.add_argument("--edge", type=int, default=466, help="输出边长（默认 466）")
    parser.add_argument("--ss-factor", type=int, default=2, help="超采样倍率（默认 2，即 932P）")
    parser.add_argument("--grid-n", type=int, default=44, help="头身弹性网格密度（默认 44x44）")
    parser.add_argument("--workers", type=int, default=0, help="并发进程数（0 表示自动用满 CPU）")
    parser.add_argument(
        "--clip-counts",
        type=str,
        default=None,
        help="可选覆盖 6 态帧数（逗号分隔，如 120,76,104,80,68,68）",
    )
    parser.add_argument(
        "--preview-sheet",
        type=Path,
        default=None,
        help="可选导出 6 态连拍检视长图路径",
    )
    args = parser.parse_args(argv)

    specs = _parse_clip_counts(args.clip_counts)
    rep = render_all_60fps(
        args.src_dir,
        args.out_dir,
        edge=args.edge,
        ss_factor=args.ss_factor,
        grid_n=args.grid_n,
        workers=args.workers or None,
        clip_specs=specs,
        preview_sheet=args.preview_sheet,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
