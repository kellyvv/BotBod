#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 通用声明式 466x466 原生 60 FPS 2.5D 分层柔体骨骼与轮廓对齐渲染管线。

核心技术特点：
  1. 声明式配置驱动（char.json）：统一适配任意原创角色（如星腮小绒 Lumi），零硬编码坐标；
  2. 真隐藏底层无缝拆件（吸收 Keshin2D 隐藏层补全范式）：
     - 优先加载独立清绘纯头身底图 head_clean.png，精确差分提取左右独立活动部件（发光星羽腮）；
     - 活动部件根部自动向脸内延展 20+ 像素并由毛绒头身层压前合成，大幅甩摆零黑缝、零毛刺；
  3. 局部轮廓对齐防重影（吸收 Keshin2D 关键轮廓对位思路）：
     - 眨眼与口型在局部包围框内先做平滑垂直轮廓对位变形再加权融合，
       彻底消灭半闭眼双层重眼皮与半张口双唇重影；
  4. 全局中立基准 idle #30 严丝合缝 + 4 大循环态三段式衔接 + 像素级零误差硬断言。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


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


def _smoothstep_scalar(e0: float, e1: float, x: float) -> float:
    if e1 == e0:
        return 0.0 if x < e0 else 1.0
    t = _clamp01((x - e0) / (e1 - e0))
    return t * t * (3.0 - 2.0 * t)


def _smoothstep_np(e0: float, e1: float, x: np.ndarray) -> np.ndarray:
    t = np.clip((x - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _pulse(u: float, start: float, end: float) -> float:
    if u <= start or u >= end:
        return 0.0
    t = (u - start) / (end - start)
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * t)


def _trapezoid(u: float, t0: float, t1: float, t2: float, t3: float) -> float:
    if u <= t0 or u >= t3:
        return 0.0
    if u < t1:
        return _smoothstep_scalar(t0, t1, u)
    if u <= t2:
        return 1.0
    return 1.0 - _smoothstep_scalar(t2, t3, u)


def _cyclic_pulse(u: float, start: float, end: float) -> float:
    span = end - start
    if span <= 1e-6:
        return 0.0
    d = (u - start) % 1.0
    if d >= span:
        return 0.0
    t = d / span
    return 0.5 - 0.5 * math.cos(2.0 * math.pi * t)


def _cyclic_trapezoid(u: float, t0: float, t1: float, t2: float, t3: float) -> float:
    span = t3 - t0
    if span <= 1e-6:
        return 0.0
    d = (u - t0) % 1.0
    if d >= span:
        return 0.0
    return _trapezoid(t0 + d, t0, t1, t2, t3)


def _blink_curve(u: float, center: float, half_span: float = 0.055) -> tuple[float, float]:
    """真实生物动力学眨眼权重 (w_half, w_full)：闭眼轻快、全闭微停、睁眼柔缓。"""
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


def _ease_out_back(t: float, overshoot: float = 1.35) -> float:
    """皮克斯级弹性过冲缓出曲线（用于耳机/礼帽落戴、笔记本滑升与金盾弹出）。"""
    x = _clamp01(t)
    c3 = overshoot + 1.0
    return 1.0 + c3 * ((x - 1.0) ** 3) + overshoot * ((x - 1.0) ** 2)


def _fill_holes_mask(mask_bool: np.ndarray) -> np.ndarray:
    """实心填充二值掩码所有内部封闭孔洞（防止乌黑豆豆眼或同色道具中心透空）。"""
    h, w = mask_bool.shape
    small = (
        np.asarray(
            Image.fromarray(mask_bool.astype(np.uint8) * 255).resize(
                (256, 256), Image.Resampling.NEAREST
            )
        )
        > 127
    )
    sh, sw = small.shape
    outside = np.zeros((sh, sw), dtype=bool)
    q: deque[tuple[int, int]] = deque()
    for x in range(sw):
        if not small[0, x]:
            outside[0, x] = True
            q.append((0, x))
        if not small[sh - 1, x]:
            outside[sh - 1, x] = True
            q.append((sh - 1, x))
    for y in range(sh):
        if not small[y, 0] and not outside[y, 0]:
            outside[y, 0] = True
            q.append((y, 0))
        if not small[y, sw - 1] and not outside[y, sw - 1]:
            outside[y, sw - 1] = True
            q.append((y, sw - 1))
    while q:
        cy, cx = q.popleft()
        for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
            if 0 <= ny < sh and 0 <= nx < sw and not outside[ny, nx] and not small[ny, nx]:
                outside[ny, nx] = True
                q.append((ny, nx))
    filled_small = ~outside
    return (
        np.asarray(
            Image.fromarray(filled_small.astype(np.uint8) * 255).resize(
                (w, h), Image.Resampling.BILINEAR
            ),
            dtype=np.float32,
        )
        / 255.0
    )


def _morph_close_np(mask_f32: np.ndarray, size: int = 11) -> np.ndarray:
    im = Image.fromarray(np.clip(np.round(mask_f32 * 255.0), 0, 255).astype(np.uint8), mode="L")
    im = im.filter(ImageFilter.MaxFilter(size=size)).filter(ImageFilter.MinFilter(size=size))
    return np.asarray(im, dtype=np.float32) / 255.0


def _morph_open_np(mask_f32: np.ndarray, size: int = 5) -> np.ndarray:
    im = Image.fromarray(np.clip(np.round(mask_f32 * 255.0), 0, 255).astype(np.uint8), mode="L")
    im = im.filter(ImageFilter.MinFilter(size=size)).filter(ImageFilter.MaxFilter(size=size))
    return np.asarray(im, dtype=np.float32) / 255.0


@dataclass(frozen=True)
class CharRig:
    """从 char.json 加载的完整角色骨架、构图与配色参数。"""

    pack_id: str
    src_dir: Path
    dynamic_props: bool
    content_scale: float
    content_offset_y: float
    clean_base_file: str
    head_ellipse_src: tuple[float, float, float, float]
    wing_v_range_src: tuple[float, float, float, float]
    inward_root_extend_px: int
    fill_body_holes: bool
    star_center: tuple[float, float]
    left_eye: tuple[float, float]
    right_eye: tuple[float, float]
    mouth: tuple[float, float]
    neck: tuple[float, float]
    body_anchor: tuple[float, float]
    left_wing: tuple[float, float]
    right_wing: tuple[float, float]
    curl: tuple[float, float]
    left_eye_src: tuple[float, float]
    right_eye_src: tuple[float, float]
    mouth_src: tuple[float, float]
    eye_box_half_src: tuple[float, float]
    mouth_box_half_src: tuple[float, float]
    eyes_mask_ellipses_src: tuple[tuple[float, float, float, float], ...]
    mouth_cheeks_ellipse_src: tuple[float, float, float, float]
    face_lower_ellipse_src: tuple[float, float, float, float]
    pendant_ellipse_src: tuple[float, float, float, float]
    wing_ref_len: float
    blink_upper_shift_src: float
    blink_half_shift_src: float
    mouth_oh_shift_src: float
    mouth_ah_shift_src: float
    neutral_smile_w: float
    neutral_glow_color: tuple[int, int, int]
    neutral_glow_intensity: float
    neutral_chin_lift: float
    neutral_eye_twinkle: float
    theme_colors: dict[str, tuple[int, int, int]]
    clip_specs: tuple[tuple[str, int, bool, int, int], ...]
    has_wings: bool = True
    single_eye: bool = False
    black_fg_range: tuple[float, float] = (10.0, 32.0)
    neck_blend_v_src: tuple[float, float] = (0.575, 0.690)
    curl_v_range_src: tuple[float, float] = (0.320, 0.385)
    pendant_v_range_src: tuple[float, float, float, float] = (0.58, 0.65, 0.76, 0.84)
    cheek_v_range_src: tuple[float, float, float, float] = (0.49, 0.55, 0.59, 0.65)
    props_config: dict[str, Any] | None = None

    def map_pt(self, x_src: float, y_src: float) -> tuple[float, float]:
        return (
            0.5 + (x_src - 0.5) * self.content_scale,
            0.5 + (y_src - 0.5) * self.content_scale + self.content_offset_y,
        )

    def map_len(self, d_src: float) -> float:
        return d_src * self.content_scale


def load_char_rig(cfg_path: Path) -> CharRig:
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    src_dir = (cfg_path.parent / raw.get("src_dir", ".")).resolve()
    comp = raw["composition"]
    scale = float(comp["content_scale"])
    off_y = float(comp["content_offset_y"])

    def mp(pt: list[float]) -> tuple[float, float]:
        return (0.5 + (float(pt[0]) - 0.5) * scale, 0.5 + (float(pt[1]) - 0.5) * scale + off_y)

    pv = raw["pivots_src"]
    rg = raw["regions_src"]
    cb = raw["clean_base"]
    ca = raw["contour_align"]
    neu = raw["neutral"]
    colors = {k: (int(v[0]), int(v[1]), int(v[2])) for k, v in raw["theme_colors"].items()}
    clips = tuple((str(c[0]), int(c[1]), bool(c[2]), int(c[3]), int(c[4])) for c in raw["clips"])

    wv = cb.get("wing_v_range_src", [0.15, 0.22, 0.555, 0.595])
    bfg = cb.get("black_fg_range", [10.0, 32.0])
    nbv = pv.get("neck_blend_v", [0.575, 0.690])
    cvr = rg.get("curl_v_range", [0.320, 0.385])
    pvr = rg.get("pendant_v_range", [0.58, 0.65, 0.76, 0.84])
    ckr = rg.get("cheek_v_range", [0.49, 0.55, 0.59, 0.65])
    return CharRig(
        pack_id=str(raw["pack_id"]),
        src_dir=src_dir,
        dynamic_props=bool(raw.get("dynamic_props", False)),
        content_scale=scale,
        content_offset_y=off_y,
        clean_base_file=str(cb["file"]),
        head_ellipse_src=tuple(float(v) for v in cb["head_ellipse_src"]),  # type: ignore[arg-type]
        wing_v_range_src=(float(wv[0]), float(wv[1]), float(wv[2]), float(wv[3])),
        inward_root_extend_px=int(cb.get("inward_root_extend_px", 20)),
        fill_body_holes=bool(cb.get("fill_body_holes", False)),
        star_center=mp(pv["star_center"]),
        left_eye=mp(pv["left_eye"]),
        right_eye=mp(pv["right_eye"]),
        mouth=mp(pv["mouth"]),
        neck=mp(pv["neck"]),
        body_anchor=mp(pv["body_anchor"]),
        left_wing=mp(pv["left_wing"]),
        right_wing=mp(pv["right_wing"]),
        curl=mp(pv["curl"]),
        left_eye_src=(float(pv["left_eye"][0]), float(pv["left_eye"][1])),
        right_eye_src=(float(pv["right_eye"][0]), float(pv["right_eye"][1])),
        mouth_src=(float(pv["mouth"][0]), float(pv["mouth"][1])),
        eye_box_half_src=(float(rg["eye_box_half"][0]), float(rg["eye_box_half"][1])),
        mouth_box_half_src=(float(rg["mouth_box_half"][0]), float(rg["mouth_box_half"][1])),
        eyes_mask_ellipses_src=tuple(
            (float(e[0]), float(e[1]), float(e[2]), float(e[3])) for e in rg["eyes_mask_ellipses"]
        ),
        mouth_cheeks_ellipse_src=tuple(float(v) for v in rg["mouth_cheeks_ellipse"]),  # type: ignore[arg-type]
        face_lower_ellipse_src=tuple(float(v) for v in rg["face_lower_ellipse"]),  # type: ignore[arg-type]
        pendant_ellipse_src=tuple(float(v) for v in rg["pendant_ellipse"]),  # type: ignore[arg-type]
        wing_ref_len=float(rg.get("wing_ref_len", 0.24)),
        blink_upper_shift_src=float(ca.get("blink_upper_shift_src", 0.022)),
        blink_half_shift_src=float(ca.get("blink_half_shift_src", 0.015)),
        mouth_oh_shift_src=float(ca.get("mouth_oh_shift_src", 0.011)),
        mouth_ah_shift_src=float(ca.get("mouth_ah_shift_src", 0.018)),
        neutral_smile_w=float(neu["smile_w"]),
        neutral_glow_color=(
            int(neu["glow_color"][0]),
            int(neu["glow_color"][1]),
            int(neu["glow_color"][2]),
        ),
        neutral_glow_intensity=float(neu["glow_intensity"]),
        neutral_chin_lift=float(neu["chin_lift"]),
        neutral_eye_twinkle=float(neu["eye_twinkle"]),
        theme_colors=colors,
        clip_specs=clips,
        has_wings=bool(cb.get("has_wings", True)),
        single_eye=bool(raw.get("single_eye", False)),
        black_fg_range=(float(bfg[0]), float(bfg[1])),
        neck_blend_v_src=(float(nbv[0]), float(nbv[1])),
        curl_v_range_src=(float(cvr[0]), float(cvr[1])),
        pendant_v_range_src=(float(pvr[0]), float(pvr[1]), float(pvr[2]), float(pvr[3])),
        cheek_v_range_src=(float(ckr[0]), float(ckr[1]), float(ckr[2]), float(ckr[3])),
        props_config=raw.get("props_config"),
    )


@dataclass(frozen=True)
class WarpParams:
    """单帧分层柔体骨骼连续变形参数。"""

    bob_y: float = 0.0
    sway_x: float = 0.0
    stretch: float = 0.0
    breath: float = 0.0
    head_tilt_deg: float = 0.0
    head_nod_y: float = 0.0
    head_shift_x: float = 0.0
    head_zoom: float = 0.0
    left_wing_deg: float = 0.0
    left_wing_whip_deg: float = 0.0
    left_wing_fan: float = 0.0
    right_wing_deg: float = 0.0
    right_wing_whip_deg: float = 0.0
    right_wing_fan: float = 0.0
    curl_deg: float = 0.0
    pendant_lift: float = 0.0
    cheek_puff: float = 0.0
    wave_phase: float = 0.0
    wave_amp: float = 0.0


def _lerp_warp_params(p0: WarpParams, p1: WarpParams, t: float) -> WarpParams:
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
        left_wing_deg=_lerp(p0.left_wing_deg, p1.left_wing_deg, tt),
        left_wing_whip_deg=_lerp(p0.left_wing_whip_deg, p1.left_wing_whip_deg, tt),
        left_wing_fan=_lerp(p0.left_wing_fan, p1.left_wing_fan, tt),
        right_wing_deg=_lerp(p0.right_wing_deg, p1.right_wing_deg, tt),
        right_wing_whip_deg=_lerp(p0.right_wing_whip_deg, p1.right_wing_whip_deg, tt),
        right_wing_fan=_lerp(p0.right_wing_fan, p1.right_wing_fan, tt),
        curl_deg=_lerp(p0.curl_deg, p1.curl_deg, tt),
        pendant_lift=_lerp(p0.pendant_lift, p1.pendant_lift, tt),
        cheek_puff=_lerp(p0.cheek_puff, p1.cheek_puff, tt),
        wave_phase=p1.wave_phase,
        wave_amp=_lerp(p0.wave_amp, p1.wave_amp, tt),
    )


def _build_black_level_lut() -> np.ndarray:
    """清理源图黑底极微弱暗噪（<=7 归零，8..18 平滑过渡），保留细腻逆光绒毛。"""
    lut = np.arange(256, dtype=np.float32)
    lut[:8] = 0.0
    mid = (lut >= 8) & (lut < 18)
    t = (lut[mid] - 7.0) / 11.0
    lut[mid] = np.round(18.0 * t * t)
    return lut.astype(np.uint8)


def _make_circular_vignette_np(
    size: int, r_inner: float = 0.942, r_outer: float = 0.985
) -> np.ndarray:
    """圆形纯黑安全区羽化遮罩 [0, 1]，确保圆外严零。"""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cx = (size - 1) * 0.5
    cy = (size - 1) * 0.5
    inv_r = 1.0 / (size * 0.5)
    rad = np.hypot((xx - cx) * inv_r, (yy - cy) * inv_r)
    circ_fade = 1.0 - _smoothstep_np(r_inner, r_outer, rad)
    val = np.where(rad >= r_outer, 0.0, circ_fade)
    return np.clip(val, 0.0, 1.0).astype(np.float32)


def _make_ellipse_mask_pil(
    size: int,
    ellipses: list[tuple[float, float, float, float]],
    blur_ratio: float = 0.018,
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


def _find_anchor_file(src_dir: Path, stem: str) -> Path:
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        p = src_dir / f"{stem}{ext}"
        if p.is_file():
            return p
    raise FileNotFoundError(f"未找到锚点原画: {src_dir}/{stem}.(png|jpg)")


def _prepare_anchor_ss(
    path: Path, rig: CharRig, ss_size: int, black_lut: np.ndarray, vignette_ss: np.ndarray
) -> Image.Image:
    """将 1024P 原画温和保边精修、黑电平净化后按声明式比例精准置入超采样画布。"""
    with Image.open(path) as raw:
        arr = np.asarray(raw.convert("RGB"), dtype=np.uint8)
    cleaned = Image.fromarray(black_lut[arr], mode="RGB")
    cleaned = cleaned.filter(ImageFilter.UnsharpMask(radius=0.80, percent=22, threshold=3))

    scaled_edge = int(round(ss_size * rig.content_scale))
    resized = cleaned.resize((scaled_edge, scaled_edge), Image.Resampling.LANCZOS)

    ox = (ss_size - scaled_edge) // 2
    oy = (ss_size - scaled_edge) // 2 + int(round(ss_size * rig.content_offset_y))

    # 安全裁切粘贴（支持 content_scale > 1.0 时居中放大无越界）
    canvas = Image.new("RGB", (ss_size, ss_size), (0, 0, 0))
    canvas.paste(resized, (ox, oy))
    c_arr = np.asarray(canvas, dtype=np.float32) * vignette_ss[:, :, None]
    return Image.fromarray(np.clip(np.round(c_arr), 0, 255).astype(np.uint8), mode="RGB")


def _extend_wing_root_inward(
    rgb_f32: np.ndarray, alpha_f32: np.ndarray, clean_fg: np.ndarray, *, side: str, steps: int
) -> tuple[np.ndarray, np.ndarray]:
    """将独立星羽内侧根部向脸内平滑延展若干像素（合成时完全被毛绒头身层压盖，大甩摆零黑缝）。"""
    h, w, _ = rgb_f32.shape
    premul = rgb_f32 * alpha_f32[:, :, None]
    a = alpha_f32.copy()
    # 左侧星羽向右(+x)伸入头内，右侧星羽向左(-x)伸入头内
    dx = 1 if side == "left" else -1
    allow = (clean_fg > 0.25).astype(np.float32)

    for _ in range(max(1, steps)):
        if dx > 0:
            src_rgb = np.pad(premul[:, :-1, :], ((0, 0), (1, 0), (0, 0)), mode="constant")
            src_a = np.pad(a[:, :-1], ((0, 0), (1, 0)), mode="constant")
        else:
            src_rgb = np.pad(premul[:, 1:, :], ((0, 0), (0, 1), (0, 0)), mode="constant")
            src_a = np.pad(a[:, 1:], ((0, 0), (0, 1)), mode="constant")
        # 轻微垂直平滑，避免根部延展出横向条纹
        src_rgb = (
            0.25 * np.roll(src_rgb, -1, axis=0)
            + 0.50 * src_rgb
            + 0.25 * np.roll(src_rgb, 1, axis=0)
        )
        src_a = 0.25 * np.roll(src_a, -1, axis=0) + 0.50 * src_a + 0.25 * np.roll(src_a, 1, axis=0)

        need = np.clip((src_a - a) * allow, 0.0, 1.0)
        if float(need.max()) < 1e-4:
            break
        fill_rgb = np.where(
            src_a[:, :, None] > 1e-3, src_rgb / np.maximum(src_a[:, :, None], 1e-3), 0.0
        )
        new_a = np.clip(a + need, 0.0, 1.0)
        premul = premul + fill_rgb * (new_a - a)[:, :, None]
        a = new_a

    # 在根部最内端平滑淡出，防止极深位置露头
    a = _blur_mask_np(a, 0.8)
    out_rgb = np.where(a[:, :, None] > 1e-3, premul / np.maximum(a[:, :, None], 1e-3), 0.0)
    return np.clip(out_rgb, 0.0, 255.0), np.clip(a, 0.0, 1.0)


def _make_premul_rgba(rgb_f32: np.ndarray, alpha_f32: np.ndarray) -> Image.Image:
    a = np.clip(alpha_f32, 0.0, 1.0)
    out = np.empty((rgb_f32.shape[0], rgb_f32.shape[1], 4), dtype=np.uint8)
    out[:, :, :3] = np.clip(np.round(rgb_f32 * a[:, :, None]), 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip(np.round(a * 255.0), 0, 255).astype(np.uint8)
    return Image.fromarray(out, mode="RGBA")


def _extract_clean_split_layers(
    anchor_ss: Image.Image,
    head_clean_ss: Image.Image,
    rig: CharRig,
    *,
    extra_body_alpha: np.ndarray | None = None,
) -> dict[str, Any]:
    """基于真实清绘隐藏底层 head_clean 精确拆分：纯毛绒头身压前掩码与根部内延左右附肢层。"""
    a_rgb = np.asarray(anchor_ss, dtype=np.float32)
    c_rgb = np.asarray(head_clean_ss, dtype=np.float32)
    h, w, _ = a_rgb.shape

    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u_loc = (xx / float(w) - 0.5) / rig.content_scale + 0.5
    v_loc = (yy / float(h) - rig.content_offset_y - 0.5) / rig.content_scale + 0.5

    # 1. 从真实隐藏底图获取无黑底暗晕、可选内部实心填洞（保护黑豆眼不透空）的头身不透明度
    c_max = c_rgb.max(axis=2)
    fg_lo, fg_hi = rig.black_fg_range
    clean_fg_base = _smoothstep_np(fg_lo, fg_hi, c_max)
    if rig.fill_body_holes:
        clean_fg_base = np.maximum(clean_fg_base, _fill_holes_mask(clean_fg_base > 0.25))

    if not rig.has_wings:
        # 无独立侧耳/侧翼的角色（如宇航员/机甲/雕塑）：保留完整平滑头身，左右附肢层置空防裁切
        a_max = a_rgb.max(axis=2)
        body_fg = np.maximum(clean_fg_base, _smoothstep_np(fg_lo, fg_hi, a_max))
        if rig.fill_body_holes:
            body_fg = np.maximum(body_fg, _fill_holes_mask(body_fg > 0.25))
        if extra_body_alpha is not None:
            body_fg = np.maximum(body_fg, extra_body_alpha)
        zeros_f = np.zeros((h, w), dtype=np.float32)
        zeros_rgb = np.zeros((h, w, 3), dtype=np.float32)
        empty_rgba = _make_premul_rgba(zeros_rgb, zeros_f)
        return {
            "clean_fg": body_fg,
            "side_wing_seam": zeros_f,
            "rim_repair_w": zeros_f,
            "head_clean_rgb": c_rgb,
            "left_rgba": empty_rgba,
            "right_rgba": empty_rgba,
            "left_alpha_vis": zeros_f,
            "right_alpha_vis": zeros_f,
        }

    hx, hy, hrx, hry = rig.head_ellipse_src
    head_d = np.hypot((u_loc - hx) / hrx, (v_loc - hy) / hry)
    wv0, wv1, wv2, wv3 = rig.wing_v_range_src
    wing_v = _smoothstep_np(wv0, wv1, v_loc) * (1.0 - _smoothstep_np(wv2, wv3, v_loc))
    side_wing_seam = (
        _smoothstep_np(0.125, 0.165, np.abs(u_loc - 0.5))
        * wing_v
        * _smoothstep_np(0.84, 0.96, head_d)
    )
    # 仅在左右与附肢紧贴的接缝处剔除黑底暗灰晕，其余保留原绒毛
    clean_fg_tight = _blur_mask_np(_smoothstep_np(56.0, 118.0, c_max), max(1.6, w * 0.0022))
    if rig.fill_body_holes:
        clean_fg_tight = np.maximum(clean_fg_tight, _fill_holes_mask(clean_fg_tight > 0.35))
    clean_fg = clean_fg_base * (1.0 - side_wing_seam) + clean_fg_tight * side_wing_seam

    # 头身边缘附肢接缝带：用清绘圆脸毛绒色封口，避免在道具区域覆盖真实道具
    clean_eroded = _blur_mask_np(clean_fg, max(2.8, w * 0.0045))
    rim_repair_w = np.clip((clean_fg_base - clean_eroded) * 2.8, 0.0, 1.0) * side_wing_seam
    rim_repair_w = _blur_mask_np(rim_repair_w, max(1.5, w * 0.0024))
    if extra_body_alpha is not None:
        clean_fg = np.maximum(clean_fg, extra_body_alpha)
        rim_repair_w = rim_repair_w * (1.0 - np.clip(extra_body_alpha * 1.6, 0.0, 1.0))

    # 2. 提取左右独立附肢（如星羽腮或毛绒小圆耳），排除前景道具区域防误拆
    a_max = a_rgb.max(axis=2)
    anchor_fg = _smoothstep_np(8.0, 24.0, a_max)
    outside_head = _smoothstep_np(0.86, 1.00, head_d)

    diff_mag = np.abs(a_rgb - c_rgb).max(axis=2)
    wing_raw = (
        anchor_fg
        * wing_v
        * outside_head
        * np.maximum(
            1.0 - clean_fg_base,
            _smoothstep_np(22.0, 48.0, diff_mag) * _smoothstep_np(0.94, 1.06, head_d),
        )
    )
    if extra_body_alpha is not None:
        wing_raw = wing_raw * (1.0 - np.clip(extra_body_alpha * 1.4, 0.0, 1.0))
    wing_raw = _smoothstep_np(0.08, 0.22, np.clip(wing_raw, 0.0, 1.0)) * np.clip(wing_raw, 0.0, 1.0)

    l_alpha_raw = wing_raw * (1.0 - _smoothstep_np(0.40, 0.46, u_loc))
    r_alpha_raw = wing_raw * _smoothstep_np(0.54, 0.60, u_loc)

    # 根部向头内平滑延展，合成时由无暗晕头身压前遮盖，甩摆零黑缝
    ext_steps = max(22, int(round((rig.inward_root_extend_px + 6) * (w / 932.0))))
    l_rgb_ext, l_alpha_ext = _extend_wing_root_inward(
        a_rgb, l_alpha_raw, clean_fg_base, side="left", steps=ext_steps
    )
    r_rgb_ext, r_alpha_ext = _extend_wing_root_inward(
        a_rgb, r_alpha_raw, clean_fg_base, side="right", steps=ext_steps
    )

    return {
        "clean_fg": clean_fg,
        "side_wing_seam": side_wing_seam,
        "rim_repair_w": rim_repair_w,
        "head_clean_rgb": c_rgb,
        "left_rgba": _make_premul_rgba(l_rgb_ext, l_alpha_ext),
        "right_rgba": _make_premul_rgba(r_rgb_ext, r_alpha_ext),
        "left_alpha_vis": l_alpha_raw,
        "right_alpha_vis": r_alpha_raw,
    }


def _extract_solid_prop_alpha(
    prop_rgb: np.ndarray,
    ref_rgb: np.ndarray,
    region_mask: np.ndarray,
    *,
    diff_lo: float = 16.0,
    diff_hi: float = 34.0,
    close_sz: int = 13,
    open_sz: int = 5,
    fill_holes: bool = True,
    chroma_boost: float = 0.0,
    suppress_warm_fur: bool = False,
) -> np.ndarray:
    """从同位局部编辑锚点与母版精准差分提取实心无洞独立道具不透明度掩码。"""
    d_l2 = np.linalg.norm(prop_rgb - ref_rgb, axis=2) / 1.732
    if chroma_boost > 0.0:
        cool_p = _smoothstep_np(-8.0, 8.0, prop_rgb[:, :, 2] - prop_rgb[:, :, 0])
        cool_r = _smoothstep_np(-8.0, 8.0, ref_rgb[:, :, 2] - ref_rgb[:, :, 0])
        d_l2 = d_l2 + chroma_boost * np.clip(cool_p - cool_r, 0.0, 1.0)
    fg = _smoothstep_np(10.0, 26.0, prop_rgb.max(axis=2))
    ref_bg = 1.0 - _smoothstep_np(10.0, 26.0, ref_rgb.max(axis=2))
    raw = region_mask * fg * np.maximum(ref_bg, _smoothstep_np(diff_lo, diff_hi, d_l2))
    if suppress_warm_fur:
        # 过滤紧挨冷色银白/冰蓝道具边缘带出的暖杏羊羔毛残边
        warm_fur = _smoothstep_np(14.0, 28.0, prop_rgb[:, :, 0] - prop_rgb[:, :, 2]) * (
            1.0 - ref_bg
        )
        raw = raw * (1.0 - 0.85 * warm_fur)
    closed = _morph_close_np(raw, size=close_sz)
    if fill_holes:
        solid = np.maximum(closed, _fill_holes_mask(closed > 0.35) * region_mask * fg)
    else:
        solid = closed
    cleaned = _morph_open_np(solid, size=open_sz)
    sharp_core = raw * _smoothstep_np(32.0, 56.0, d_l2)
    out = np.maximum(cleaned, sharp_core) * region_mask * fg
    return _blur_mask_np(np.clip(out, 0.0, 1.0), 1.0)


def _extract_dynamic_prop_layers(
    anchors: dict[str, Image.Image], rig: CharRig
) -> dict[str, dict[str, Any]]:
    """提取五大动态任务道具独立预乘 RGBA 图层与外轮廓掩码（供弹性进出场与头身免裁切使用）。"""
    m_rgb = np.asarray(anchors["master"], dtype=np.float32)
    h, w, _ = m_rgb.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    u = (xx / float(w) - 0.5) / rig.content_scale + 0.5
    v = (yy / float(h) - rig.content_offset_y - 0.5) / rig.content_scale + 0.5

    if rig.props_config:
        # 声明式道具提取分支：支持不同体型、色调与构图角色精确独立提取各任务道具
        pcfg = rig.props_config
        f_ell = pcfg.get("face_exclude_ellipse_uv")
        if f_ell and len(f_ell) == 4:
            fx, fy, frx, fry = (float(x) for x in f_ell)
            face_excl_decl = _smoothstep_np(
                0.85, 1.05, np.hypot((u - fx) / max(1e-4, frx), (v - fy) / max(1e-4, fry))
            )
        else:
            face_excl_decl = np.ones((h, w), dtype=np.float32)

        def _rect_mask(rect: list[float], pad: float = 0.022) -> np.ndarray:
            u0, v0, u1, v1 = (float(x) for x in rect)
            return (
                _smoothstep_np(u0, u0 + pad, u)
                * (1.0 - _smoothstep_np(u1 - pad, u1, u))
                * _smoothstep_np(v0, v0 + pad, v)
                * (1.0 - _smoothstep_np(v1 - pad, v1, v))
            )

        props_decl: dict[str, dict[str, Any]] = {}
        prop_specs = (
            ("waking_headset", "waking", "head"),
            ("working_headphones", "working", "head"),
            ("working_laptop", "working", "body"),
            ("approval_shield", "approval", "body"),
            ("celebrate_hat", "celebrate", "head"),
        )
        for pname, anchor_key, default_follow in prop_specs:
            item = pcfg.get(pname)
            if not item or anchor_key not in anchors:
                continue
            p_rgb = np.asarray(anchors[anchor_key], dtype=np.float32)
            reg = _rect_mask(item["rect_uv"], pad=float(item.get("pad_uv", 0.022)))
            if bool(item.get("exclude_face", False)):
                reg = reg * face_excl_decl
            if bool(item.get("gold_boost", False)):
                d_l2 = np.linalg.norm(p_rgb - m_rgb, axis=2) / 1.732
                gold = _smoothstep_np(38.0, 74.0, p_rgb[:, :, 0] - p_rgb[:, :, 2])
                fg_p = _smoothstep_np(12.0, 28.0, p_rgb.max(axis=2))
                raw_p = reg * fg_p * np.maximum(
                    _smoothstep_np(
                        float(item.get("diff_lo", 22.0)), float(item.get("diff_hi", 44.0)), d_l2
                    ),
                    gold * _smoothstep_np(14.0, 32.0, d_l2),
                )
                closed_p = _morph_close_np(raw_p, size=int(item.get("close_sz", 13)))
                solid_p = (
                    np.maximum(closed_p, _fill_holes_mask(closed_p > 0.36) * reg * fg_p)
                    if bool(item.get("fill_holes", True))
                    else closed_p
                )
                p_alpha = _blur_mask_np(
                    _morph_open_np(solid_p, size=int(item.get("open_sz", 5))), 1.0
                )
            else:
                p_alpha = _extract_solid_prop_alpha(
                    p_rgb,
                    m_rgb,
                    reg,
                    diff_lo=float(item.get("diff_lo", 16.0)),
                    diff_hi=float(item.get("diff_hi", 32.0)),
                    close_sz=int(item.get("close_sz", 11)),
                    open_sz=int(item.get("open_sz", 3)),
                    fill_holes=bool(item.get("fill_holes", True)),
                    chroma_boost=float(item.get("chroma_boost", 0.0)),
                    suppress_warm_fur=bool(item.get("suppress_warm_fur", False)),
                )
            piv = item["pivot_uv"]
            props_decl[pname] = {
                "rgba": _make_premul_rgba(p_rgb, p_alpha),
                "alpha": p_alpha,
                "pivot": rig.map_pt(float(piv[0]), float(piv[1])),
                "follow": str(item.get("follow", default_follow)),
            }
        return props_decl

    face_excl = 1.0 - (
        1.0 - _smoothstep_np(0.11, 0.145, np.hypot((u - 0.500) / 1.25, (v - 0.448) / 0.85))
    )
    props: dict[str, dict[str, Any]] = {}

    # 1. 唤醒薄荷青无线耳麦
    wk_rgb = np.asarray(anchors["waking"], dtype=np.float32)
    wk_reg = (
        _smoothstep_np(0.20, 0.23, v)
        * (1.0 - _smoothstep_np(0.54, 0.57, v))
        * _smoothstep_np(0.28, 0.31, u)
        * (1.0 - _smoothstep_np(0.74, 0.77, u))
    )
    wk_a = _extract_solid_prop_alpha(
        wk_rgb,
        m_rgb,
        wk_reg * face_excl,
        diff_lo=16.0,
        diff_hi=32.0,
        close_sz=9,
        open_sz=3,
        fill_holes=False,
        chroma_boost=26.0,
        suppress_warm_fur=True,
    )
    props["waking_headset"] = {
        "rgba": _make_premul_rgba(wk_rgb, wk_a),
        "alpha": wk_a,
        "pivot": rig.map_pt(0.500, 0.320),
        "follow": "head",
    }

    # 2. 工作头戴大耳机 + 3. 迷你银色金属笔记本电脑
    if "working" in anchors:
        wo_rgb = np.asarray(anchors["working"], dtype=np.float32)
        hp_reg = (
            _smoothstep_np(0.20, 0.23, v)
            * (1.0 - _smoothstep_np(0.52, 0.55, v))
            * _smoothstep_np(0.23, 0.26, u)
            * (1.0 - _smoothstep_np(0.74, 0.77, u))
        )
        hp_a = _extract_solid_prop_alpha(
            wo_rgb,
            m_rgb,
            hp_reg * face_excl,
            diff_lo=16.0,
            diff_hi=32.0,
            close_sz=11,
            open_sz=3,
            fill_holes=False,
            chroma_boost=30.0,
            suppress_warm_fur=True,
        )
        props["working_headphones"] = {
            "rgba": _make_premul_rgba(wo_rgb, hp_a),
            "alpha": hp_a,
            "pivot": rig.map_pt(0.500, 0.340),
            "follow": "head",
        }

        lp_reg = (
            _smoothstep_np(0.56, 0.585, v)
            * (1.0 - _smoothstep_np(0.81, 0.85, v))
            * _smoothstep_np(0.22, 0.25, u)
            * (1.0 - _smoothstep_np(0.68, 0.72, u))
        )
        rh_warm = (
            _smoothstep_np(14.0, 28.0, wo_rgb[:, :, 0] - wo_rgb[:, :, 2])
            * _smoothstep_np(0.53, 0.58, u)
            * (1.0 - _smoothstep_np(0.71, 0.75, v))
        )
        lp_a = _extract_solid_prop_alpha(
            wo_rgb,
            m_rgb,
            lp_reg * (1.0 - rh_warm),
            diff_lo=15.0,
            diff_hi=30.0,
            close_sz=15,
            open_sz=5,
            fill_holes=True,
            chroma_boost=34.0,
            suppress_warm_fur=True,
        )
        props["working_laptop"] = {
            "rgba": _make_premul_rgba(wo_rgb, lp_a),
            "alpha": lp_a,
            "pivot": rig.map_pt(0.450, 0.700),
            "follow": "body",
        }

    # 4. 审批暖琥珀金星盾
    ap_rgb = np.asarray(anchors["approval"], dtype=np.float32)
    ap_reg = (
        _smoothstep_np(0.585, 0.605, v)
        * (1.0 - _smoothstep_np(0.765, 0.785, v))
        * _smoothstep_np(0.415, 0.432, u)
        * (1.0 - _smoothstep_np(0.568, 0.585, u))
    )
    ap_gold = _smoothstep_np(38.0, 72.0, ap_rgb[:, :, 0] - ap_rgb[:, :, 2])
    ap_raw = ap_reg * np.maximum(
        _smoothstep_np(28.0, 52.0, np.linalg.norm(ap_rgb - m_rgb, axis=2) / 1.732), ap_gold
    )
    ap_closed = _morph_close_np(ap_raw, size=13)
    ap_a = _blur_mask_np(
        _morph_open_np(np.maximum(ap_closed, _fill_holes_mask(ap_closed > 0.38) * ap_reg), size=5),
        1.0,
    )
    props["approval_shield"] = {
        "rgba": _make_premul_rgba(ap_rgb, ap_a),
        "alpha": ap_a,
        "pivot": rig.map_pt(0.498, 0.680),
        "follow": "body",
    }

    # 5. 欢呼派对圆锥礼帽
    ce_rgb = np.asarray(anchors["celebrate"], dtype=np.float32)
    ce_reg = (
        _smoothstep_np(0.08, 0.11, v)
        * (1.0 - _smoothstep_np(0.270, 0.290, v))
        * _smoothstep_np(0.455, 0.480, u)
        * (1.0 - _smoothstep_np(0.618, 0.642, u))
    )
    ce_a = _extract_solid_prop_alpha(
        ce_rgb,
        m_rgb,
        ce_reg,
        diff_lo=14.0,
        diff_hi=28.0,
        close_sz=15,
        open_sz=3,
        fill_holes=True,
    )
    props["celebrate_hat"] = {
        "rgba": _make_premul_rgba(ce_rgb, ce_a),
        "alpha": ce_a,
        "pivot": rig.map_pt(0.545, 0.245),
        "follow": "head",
    }
    return props


def _build_prop_mesh(
    size: int,
    params: WarpParams,
    rig: CharRig,
    *,
    pivot: tuple[float, float],
    follow: str,
    dx: float = 0.0,
    dy: float = 0.0,
    scale: float = 1.0,
    rot_deg: float = 0.0,
    grid_n: int = 24,
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """为独立前景道具构造刚性跟随（头或躯干）+ 弹性位移/缩放/旋落逆向变形网格。"""
    lin = np.linspace(0.0, 1.0, grid_n + 1, dtype=np.float64)
    u, v = np.meshgrid(lin, lin)
    su, sv = _apply_body_head_inv(u, v, params, rig, rigid_head=(follow == "head"))

    px, py = pivot
    inv_sc = 1.0 / max(0.20, scale)
    rad = math.radians(rot_deg)
    c, sn = math.cos(-rad), math.sin(-rad)
    rx0 = (su - px - dx) * inv_sc
    ry0 = (sv - py - dy) * inv_sc
    rx = rx0 * c - ry0 * sn + px
    ry = rx0 * sn + ry0 * c + py
    return _coords_to_mesh(rx * size, ry * size, size, grid_n)


def _build_body_rgba_from_expr(expr_ss: Image.Image, split_info: dict[str, Any]) -> Image.Image:
    """将动态表情合成图按无黑晕清绘头身轮廓裁剪，侧缘自动还原非预乘毛绒色彻底消除暗弧。"""
    e_rgb = np.asarray(expr_ss, dtype=np.float32)
    c_rgb = split_info["head_clean_rgb"]
    clean_fg = split_info["clean_fg"]
    rim_w = split_info["rim_repair_w"]
    seam = split_info["side_wing_seam"]

    blended = e_rgb * (1.0 - rim_w[:, :, None]) + c_rgb * rim_w[:, :, None]
    # 在星羽交界半透明毛绒边缘还原真实浅奶白色，抵消黑底渲染暗边避免压在粉色星羽前出黑线
    edge_zone = seam * np.clip(1.0 - clean_fg, 0.0, 1.0) * _smoothstep_np(0.02, 0.25, clean_fg)
    if float(edge_zone.max()) > 1e-3:
        lum = np.maximum(blended.max(axis=2, keepdims=True) / 255.0, 0.38)
        dehalo = np.clip(blended / np.power(lum, 0.55), 0.0, 255.0)
        blended = blended * (1.0 - edge_zone[:, :, None]) + dehalo * edge_zone[:, :, None]
    return _make_premul_rgba(blended, clean_fg)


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


def _warp_patch_vertical(
    patch_arr: np.ndarray, shift_px: float, *, focus_y: float = 0.42, sigma_y: float = 0.34
) -> np.ndarray:
    """对局部 RGB 图像块做高速 1D 平滑垂直轮廓对位变形（正值表示特征向下移动）。"""
    if abs(shift_px) < 0.08:
        return patch_arr
    ph, pw, _ = patch_arr.shape
    y_norm = np.linspace(0.0, 1.0, ph, dtype=np.float32)
    x_norm = np.linspace(0.0, 1.0, pw, dtype=np.float32)
    # 中心强、四周边缘严格归零，保证局部补丁四边严丝合缝无接缝（对极小浮点负值做零下界截断防 NaN）
    wy = np.exp(-0.5 * ((y_norm - focus_y) / sigma_y) ** 2) * np.maximum(
        0.0, np.sin(y_norm * math.pi)
    )
    wx = np.maximum(0.0, np.sin(x_norm * math.pi)) ** 1.2
    dy_map = shift_px * wy[:, None] * wx[None, :]

    yy = np.arange(ph, dtype=np.float32)[:, None] - dy_map
    yy = np.clip(yy, 0.0, ph - 1.001)
    y0 = np.floor(yy).astype(np.int32)
    y1 = np.minimum(y0 + 1, ph - 1)
    fy = (yy - y0)[:, :, None]
    xx = np.arange(pw, dtype=np.int32)[None, :]
    return patch_arr[y0, xx] * (1.0 - fy) + patch_arr[y1, xx] * fy


def _apply_contour_aligned_blink(
    img: Image.Image,
    blink_half: Image.Image,
    blink_full: Image.Image,
    rig: CharRig,
    w_half: float,
    w_full: float,
) -> Image.Image:
    """局部轮廓对齐眨眼融合：眨眼全过程上眼睑平滑下滑合拢，彻底根除半闭眼双层重眼皮。"""
    if w_half <= 0.004 and w_full <= 0.004:
        return img
    ss = img.size[0]
    base_arr = np.asarray(img, dtype=np.float32).copy()
    half_arr = np.asarray(blink_half, dtype=np.float32)
    full_arr = np.asarray(blink_full, dtype=np.float32)

    rx = int(round(rig.map_len(rig.eye_box_half_src[0]) * ss))
    ry = int(round(rig.map_len(rig.eye_box_half_src[1]) * ss))
    s_upper = rig.map_len(rig.blink_upper_shift_src) * ss
    s_half = rig.map_len(rig.blink_half_shift_src) * ss

    eye_centers = (rig.left_eye,) if rig.single_eye else (rig.left_eye, rig.right_eye)
    for eye_c in eye_centers:
        cx = int(round(eye_c[0] * ss))
        cy = int(round(eye_c[1] * ss))
        x0, x1 = max(0, cx - rx), min(ss, cx + rx)
        y0, y1 = max(0, cy - ry), min(ss, cy + ry)
        if x1 <= x0 + 4 or y1 <= y0 + 4:
            continue

        p_open = base_arr[y0:y1, x0:x1]
        p_half = half_arr[y0:y1, x0:x1]
        p_full = full_arr[y0:y1, x0:x1]

        if w_full <= 0.004:
            # 睁眼 <-> 半闭：睁眼上眼睑下压迎合半闭睫毛线，半闭微抬迎合睁眼线
            t = _clamp01(w_half)
            a_w = _warp_patch_vertical(p_open, +s_upper * t, focus_y=0.38, sigma_y=0.30)
            b_w = _warp_patch_vertical(
                p_half, -s_upper * 0.72 * (1.0 - t), focus_y=0.45, sigma_y=0.30
            )
            blended = a_w * (1.0 - t) + b_w * t
        elif w_half <= 0.004 and w_full >= 0.996:
            blended = p_full
        else:
            # 半闭 <-> 全闭：半闭眼皮平滑向下收合到全闭弯睫线
            t = _clamp01(w_full / max(1e-5, w_half + w_full))
            a_w = _warp_patch_vertical(p_half, +s_half * t, focus_y=0.46, sigma_y=0.28)
            b_w = _warp_patch_vertical(
                p_full, -s_half * 0.65 * (1.0 - t), focus_y=0.52, sigma_y=0.28
            )
            blended = a_w * (1.0 - t) + b_w * t

        # 椭圆软羽化融合回底图，保证眼眶周边绒毛零色差零接缝
        ph, pw = y1 - y0, x1 - x0
        yy, xx = np.mgrid[0:ph, 0:pw].astype(np.float32)
        d = np.hypot((xx - pw * 0.5) / (pw * 0.46), (yy - ph * 0.5) / (ph * 0.46))
        m = (1.0 - _smoothstep_np(0.58, 1.0, d))[:, :, None]
        base_arr[y0:y1, x0:x1] = p_open * (1.0 - m) + blended * m

    return Image.fromarray(np.clip(np.round(base_arr), 0, 255).astype(np.uint8), mode="RGB")


def _apply_contour_aligned_mouth(
    img: Image.Image,
    speak_oh: Image.Image,
    speak_ah: Image.Image,
    rig: CharRig,
    w_oh: float,
    w_ah: float,
) -> Image.Image:
    """局部轮廓对齐口型融合：下唇与下巴随张口度弹性下移迎合，消除半张口双唇重影。"""
    if w_oh <= 0.005 and w_ah <= 0.005:
        return img
    ss = img.size[0]
    base_arr = np.asarray(img, dtype=np.float32).copy()
    oh_arr = np.asarray(speak_oh, dtype=np.float32)
    ah_arr = np.asarray(speak_ah, dtype=np.float32)

    rx = int(round(rig.map_len(rig.mouth_box_half_src[0]) * ss))
    ry = int(round(rig.map_len(rig.mouth_box_half_src[1]) * ss))
    cx = int(round(rig.mouth[0] * ss))
    cy = int(round(rig.mouth[1] * ss))
    x0, x1 = max(0, cx - rx), min(ss, cx + rx)
    y0, y1 = max(0, cy - ry), min(ss, cy + ry)

    p_base = base_arr[y0:y1, x0:x1]
    p_oh = oh_arr[y0:y1, x0:x1]
    p_ah = ah_arr[y0:y1, x0:x1]
    s_oh = rig.map_len(rig.mouth_oh_shift_src) * ss
    s_ah = rig.map_len(rig.mouth_ah_shift_src) * ss

    cur = p_base
    if w_oh > 0.005:
        t = _clamp01(w_oh)
        b_w = _warp_patch_vertical(cur, +s_oh * t, focus_y=0.58, sigma_y=0.30)
        o_w = _warp_patch_vertical(p_oh, -s_oh * 0.65 * (1.0 - t), focus_y=0.58, sigma_y=0.30)
        cur = b_w * (1.0 - t) + o_w * t
    if w_ah > 0.005:
        t = _clamp01(w_ah)
        c_w = _warp_patch_vertical(cur, +s_ah * 0.72 * t, focus_y=0.60, sigma_y=0.32)
        a_w = _warp_patch_vertical(p_ah, -s_ah * 0.58 * (1.0 - t), focus_y=0.60, sigma_y=0.32)
        cur = c_w * (1.0 - t) + a_w * t

    ph, pw = y1 - y0, x1 - x0
    yy, xx = np.mgrid[0:ph, 0:pw].astype(np.float32)
    d = np.hypot((xx - pw * 0.5) / (pw * 0.47), (yy - ph * 0.5) / (ph * 0.47))
    m = (1.0 - _smoothstep_np(0.54, 1.0, d))[:, :, None]
    base_arr[y0:y1, x0:x1] = p_base * (1.0 - m) + cur * m
    return Image.fromarray(np.clip(np.round(base_arr), 0, 255).astype(np.uint8), mode="RGB")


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
    u: np.ndarray, v: np.ndarray, params: WarpParams, rig: CharRig, *, rigid_head: bool
) -> tuple[np.ndarray, np.ndarray]:
    """全身弹性挤压拉伸 + 胸腔呼吸 + 头部绕颈枢歪头/点头/凑近逆向变换。"""
    ax, ay = rig.body_anchor
    sx = 1.0 - 0.48 * params.stretch
    sy = 1.0 + params.stretch
    w_move = 1.0 if rigid_head else (1.0 - _smoothstep_np(0.84, 0.96, v))
    du = (u - ax - params.sway_x * w_move) / (1.0 + (sx - 1.0) * w_move)
    dv = (v - ay - params.bob_y * w_move) / (1.0 + (sy - 1.0) * w_move)
    su = ax + du
    sv = ay + dv

    if abs(params.breath) > 1e-5:
        w_chest = _smoothstep_np(0.38, 0.68, sv) * (1.0 - _smoothstep_np(0.84, 0.95, sv))
        if rigid_head:
            sv = sv - params.breath * 0.007 * (0.76 - sv)
        else:
            su = su - params.breath * 0.012 * (su - 0.5) * (0.35 + 0.65 * w_chest)
            sv = sv - params.breath * 0.009 * (0.76 - sv) * (1.0 - _smoothstep_np(0.85, 0.95, sv))

    if (
        abs(params.head_tilt_deg) > 1e-4
        or abs(params.head_nod_y) > 1e-5
        or abs(params.head_shift_x) > 1e-5
        or abs(params.head_zoom) > 1e-5
    ):
        px, py = rig.neck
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
            v_src = (sv - rig.content_offset_y - 0.5) / rig.content_scale + 0.5
            nb0, nb1 = rig.neck_blend_v_src
            w_head = 1.0 - _smoothstep_np(nb0, nb1, v_src)
            su = su + (rx - su) * w_head
            sv = sv + (ry - sv) * w_head

    return su, sv


def _build_body_head_mesh(
    size: int, params: WarpParams, rig: CharRig, grid_n: int = 44
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """头身主层（纯圆脸+小手+星露水滴）连续弹性变形网格。"""
    lin = np.linspace(0.0, 1.0, grid_n + 1, dtype=np.float64)
    u, v = np.meshgrid(lin, lin)
    su, sv = _apply_body_head_inv(u, v, params, rig, rigid_head=False)

    u_loc = (su - 0.5) / rig.content_scale + 0.5
    v_loc = (sv - rig.content_offset_y - 0.5) / rig.content_scale + 0.5

    # 头顶小卷毛/顶部装饰弹性摇曳
    if abs(params.curl_deg) > 1e-4:
        cpx, cpy = rig.curl
        cv0, cv1 = rig.curl_v_range_src
        w_curl = (1.0 - _smoothstep_np(cv0, cv1, v_loc)) * (
            1.0 - _smoothstep_np(0.085, 0.165, np.abs(u_loc - 0.5))
        )
        dx = su - cpx
        dy = sv - cpy
        tip = np.clip((cv1 - 0.010 - v_loc) / 0.145, 0.0, 1.0)
        ang = math.radians(params.curl_deg) * (tip * tip)
        c = np.cos(-ang)
        sn = np.sin(-ang)
        rx = dx * c - dy * sn + cpx
        ry = dx * sn + dy * c + cpy
        su = su + (rx - su) * w_curl
        sv = sv + (ry - sv) * w_curl

    # 胸前道具/挂饰弹性起伏
    if abs(params.pendant_lift) > 1e-5:
        pv0, pv1, pv2, pv3 = rig.pendant_v_range_src
        w_p = (
            _smoothstep_np(pv0, pv1, v_loc)
            * (1.0 - _smoothstep_np(pv2, pv3, v_loc))
            * (1.0 - _smoothstep_np(0.10, 0.21, np.abs(u_loc - 0.5)))
        )
        sv = sv - params.pendant_lift * w_p

    # 微笑/开口说话双颊微鼓弹性
    if abs(params.cheek_puff) > 1e-5:
        ck0, ck1, ck2, ck3 = rig.cheek_v_range_src
        w_cheek = (
            _smoothstep_np(ck0, ck1, v_loc)
            * (1.0 - _smoothstep_np(ck2, ck3, v_loc))
            * _smoothstep_np(0.055, 0.115, np.abs(u_loc - 0.5))
            * (1.0 - _smoothstep_np(0.155, 0.215, np.abs(u_loc - 0.5)))
        )
        su = su - params.cheek_puff * 0.011 * np.sign(u_loc - 0.5) * w_cheek
        sv = sv + params.cheek_puff * 0.005 * w_cheek

    return _coords_to_mesh(su * size, sv * size, size, grid_n)


def _build_wing_mesh(
    size: int, params: WarpParams, rig: CharRig, *, side: str, grid_n: int = 36
) -> list[tuple[tuple[int, int, int, int], tuple[float, ...]]]:
    """独立左/右星羽腮全局单射柔体骨骼网格：二阶鞭梢弯曲 + 羽簇优雅扇开，零折叠零残影。"""
    lin = np.linspace(0.0, 1.0, grid_n + 1, dtype=np.float64)
    u, v = np.meshgrid(lin, lin)
    su, sv = _apply_body_head_inv(u, v, params, rig, rigid_head=True)

    if side == "left":
        px, py = rig.left_wing
        deg_root = params.left_wing_deg
        deg_whip = params.left_wing_whip_deg
        fan = params.left_wing_fan
        sign = 1.0  # 正角：左星羽顺时针向外上方舒展扬起
        wave_off = 0.0
    else:
        px, py = rig.right_wing
        deg_root = params.right_wing_deg
        deg_whip = params.right_wing_whip_deg
        fan = params.right_wing_fan
        sign = -1.0  # 正角：右星羽逆时针向外上方舒展扬起（与左侧严格镜像）
        wave_off = 0.55

    dx = su - px
    dy = sv - py
    dist = np.hypot(dx, dy)
    ref_len = max(0.08, rig.map_len(rig.wing_ref_len))
    s = _smoothstep_np(0.010, ref_len, dist)

    # 三簇星羽自带扇形展开感（上羽微上翘、下羽微下展，令六簇羽毛宛如海葵轻呼吸绽放）
    vert_spread = np.clip(-dy / ref_len, -1.0, 1.0)
    ang = sign * (
        math.radians(deg_root) * (0.48 + 0.52 * s)
        + math.radians(deg_whip) * (s * s)
        + math.radians(fan) * vert_spread * s
    )
    if abs(params.wave_amp) > 1e-5:
        ang = ang + sign * params.wave_amp * np.sin(params.wave_phase - 5.2 * s + wave_off) * (
            s * s
        )

    c = np.cos(-ang)
    sn = np.sin(-ang)
    rx = dx * c - dy * sn + px
    ry = dx * sn + dy * c + py
    return _coords_to_mesh(rx * size, ry * size, size, grid_n)


def _forward_track_pt(
    pt: tuple[float, float], params: WarpParams, rig: CharRig, *, is_head: bool
) -> tuple[float, float]:
    x, y = pt
    if is_head:
        px, py = rig.neck
        rad = math.radians(params.head_tilt_deg)
        c, s = math.cos(rad), math.sin(rad)
        z = 1.0 + params.head_zoom
        dx = (x - px) * z
        dy = (y - py) * z
        x = dx * c - dy * s + px + params.head_shift_x
        y = dx * s + dy * c + py + params.head_nod_y
    else:
        y += params.pendant_lift
    ax, ay = rig.body_anchor
    sx = 1.0 - 0.48 * params.stretch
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
    falloff = np.where(d < 1.0, np.power(np.clip(1.0 - d, 0.0, 1.0), power) * intensity, 0.0)
    col = np.array(color, dtype=np.float32)
    accum[y0:y1, x0:x1, :] += falloff[:, :, None] * col[None, None, :]


def _draw_sparkle(
    draw: ImageDraw.ImageDraw, cx: float, cy: float, arm: float, color: tuple[int, int, int]
) -> None:
    if arm < 1.1:
        return
    r = max(1, int(round(arm)))
    core = max(1, int(round(arm * 0.28)))
    dim = (color[0] // 2, color[1] // 2, color[2] // 2)
    draw.line((cx - r, cy, cx + r, cy), fill=dim, width=1)
    draw.line((cx, cy - r, cx, cy + r), fill=dim, width=1)
    draw.ellipse((cx - core, cy - core, cx + core, cy + core), fill=color)


def _draw_waking_rings_np(
    edge: int,
    star_pt: tuple[float, float],
    u_ring: float,
    alpha_scale: float,
    ring_col: tuple[int, int, int],
) -> np.ndarray | None:
    if alpha_scale <= 0.005:
        return None
    ring_layer = Image.new("RGB", (edge, edge), (0, 0, 0))
    rdraw = ImageDraw.Draw(ring_layer)
    cx, cy = star_pt[0] * edge, star_pt[1] * edge
    for k in range(2):
        rp = (u_ring * 2.0 + k * 0.5) % 1.0
        rr = edge * (0.072 + 0.115 * rp)
        fade = (1.0 - rp) * (0.35 + 0.65 * math.sin(rp * math.pi)) * alpha_scale
        rc = (
            int(ring_col[0] * fade * 0.85),
            int(ring_col[1] * fade * 0.85),
            int(ring_col[2] * fade * 0.85),
        )
        rdraw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=rc, width=2)
    return np.asarray(ring_layer.filter(ImageFilter.GaussianBlur(radius=1.25)), dtype=np.float32)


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
    base_r = size * (0.128 + 0.011 * pulse) * scale_mult
    rot = phase * math.pi * 2.0 / 3.0
    c_main = (
        int((118 + 52 * pulse) * alpha_mult),
        int((82 + 36 * pulse) * alpha_mult),
        int((20 + 14 * pulse) * alpha_mult),
    )
    c_fine = (
        int((76 + 32 * pulse) * alpha_mult),
        int((52 + 24 * pulse) * alpha_mult),
        int((12 + 10 * pulse) * alpha_mult),
    )
    for sign, scale, col in ((1.0, 1.0, c_main), (-1.0, 0.88, c_fine)):
        pts = [
            (
                cx + math.cos(sign * rot + k * (math.pi / 3.0)) * base_r * scale,
                cy + math.sin(sign * rot + k * (math.pi / 3.0)) * base_r * scale,
            )
            for k in range(6)
        ]
        pts.append(pts[0])
        draw.line(pts, fill=col, width=2)
    ring_r = base_r * 1.08
    draw.ellipse((cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r), outline=c_fine, width=1)
    return np.asarray(layer.filter(ImageFilter.GaussianBlur(radius=0.85)), dtype=np.float32)


def _apply_finish_466(
    frame_466: Image.Image,
    *,
    vignette_466: np.ndarray,
    params: WarpParams,
    rig: CharRig,
    glow_color: tuple[int, int, int],
    glow_intensity: float,
    chin_lift: float = 0.0,
    eye_twinkle: float = 0.0,
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] | None = None,
    extra_add_np: np.ndarray | None = None,
) -> Image.Image:
    """在 466x466 成品上叠加追踪光晕与微粒（无逐帧振铃锐化，兼得绒毛锐度与高压缩比）。"""
    size = frame_466.size[0]
    add = np.zeros((size, size, 3), dtype=np.float32)

    star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
    _add_radial_glow_np(add, star_pt, 0.165, glow_color, glow_intensity, power=2.3)

    if chin_lift > 0.005:
        chin_pt = _forward_track_pt(
            (rig.star_center[0], rig.star_center[1] - 0.088), params, rig, is_head=True
        )
        _add_radial_glow_np(add, chin_pt, 0.138, glow_color, chin_lift, power=2.6)

    if eye_twinkle > 0.005:
        twinkle_pts = (
            ((rig.left_eye[0] - 0.008, rig.left_eye[1] - 0.010),)
            if rig.single_eye
            else (
                (rig.left_eye[0] - 0.012, rig.left_eye[1] - 0.014),
                (rig.right_eye[0] - 0.012, rig.right_eye[1] - 0.014),
            )
        )
        for base_eye in twinkle_pts:
            ep = _forward_track_pt(base_eye, params, rig, is_head=True)
            _add_radial_glow_np(add, ep, 0.022, (220, 248, 255), eye_twinkle, power=2.8)

    if sparkles:
        sp_layer = Image.new("RGB", (size, size), (0, 0, 0))
        sp_draw = ImageDraw.Draw(sp_layer)
        for sx, sy, arm, col in sparkles:
            if math.hypot((sx - 0.5) * 2.0, (sy - 0.5) * 2.0) <= 0.90:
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


def _neutral_params(rig: CharRig) -> WarpParams:
    return WarpParams(cheek_puff=0.30 * rig.neutral_smile_w)


def _neutral_finish(rig: CharRig) -> dict[str, Any]:
    return {
        "glow_color": rig.neutral_glow_color,
        "glow_intensity": rig.neutral_glow_intensity,
        "chin_lift": rig.neutral_chin_lift,
        "eye_twinkle": rig.neutral_eye_twinkle,
        "sparkles": [],
        "extra_add_np": None,
        "layer_blend": None,
    }


def _build_neutral_base_img(
    anchors: dict[str, Image.Image], masks: dict[str, Image.Image], rig: CharRig
) -> Image.Image:
    w = rig.neutral_smile_w
    img = _blend_masked(anchors["master"], anchors["smile_deep"], masks["face_lower"], w * 0.82)
    img = _blend_masked(img, anchors["smile_deep"], masks["eyes"], w * 0.22)
    img = _blend_masked(img, anchors["smile_deep"], masks["pendant"], w * 0.35)
    return img


def _neutral_frame_spec(
    anchors: dict[str, Image.Image], masks: dict[str, Image.Image], rig: CharRig
) -> tuple[Image.Image, str, WarpParams, dict[str, Any]]:
    return (
        _build_neutral_base_img(anchors, masks, rig),
        "master",
        _neutral_params(rig),
        _neutral_finish(rig),
    )


def _eval_waking_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    rig: CharRig,
    edge: int,
    *,
    include_blink: bool = True,
    ring_alpha: float = 1.0,
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    waking = anchors["waking"]
    smile_deep = anchors["smile_deep"]

    smile_w = 0.5 - 0.5 * math.cos(tau)
    img = _blend_masked(waking, smile_deep, masks["face_lower"], smile_w * 0.42)
    w_bh, w_bf = _blink_curve(u, center=0.72, half_span=0.075) if include_blink else (0.0, 0.0)
    if include_blink:
        img = _apply_contour_aligned_blink(
            img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
        )

    pulse = 0.5 + 0.5 * math.sin(tau * 2.0 - 0.4)
    twitch1 = _cyclic_pulse(u, 0.06, 0.44)
    twitch2 = _cyclic_pulse(u, 0.48, 0.88)
    params = WarpParams(
        bob_y=-0.010 * math.sin(tau) - 0.005,
        sway_x=0.008 * (0.5 + 0.5 * math.sin(tau - 0.25)),
        stretch=0.016 * (twitch1 + 0.72 * twitch2),
        breath=0.72 * math.sin(tau * 2.0),
        head_tilt_deg=4.8 + 2.8 * (0.5 + 0.5 * math.sin(tau - 0.35)),
        head_nod_y=-0.005 * twitch1,
        head_shift_x=0.009 + 0.005 * math.sin(tau - 0.35),
        head_zoom=0.018 + 0.012 * (0.5 - 0.5 * math.cos(tau)),
        left_wing_deg=7.5 * twitch1 + 5.0 * twitch2 - 2.0,
        left_wing_whip_deg=4.8 * _cyclic_pulse(u, 0.14, 0.52),
        left_wing_fan=3.0 * twitch1,
        # 唤醒态标志性灵动动作：右侧三簇星羽腮优雅高扬舒展 + 双频轻扇倾听（同源底层零重影！）
        right_wing_deg=14.5 + 9.5 * twitch1 + 7.5 * twitch2,
        right_wing_whip_deg=7.5 * _cyclic_pulse(u, 0.10, 0.48) + 5.8 * _cyclic_pulse(u, 0.52, 0.90),
        right_wing_fan=6.5 + 4.0 * twitch1,
        curl_deg=-8.5 * twitch1 - 6.0 * twitch2,
        pendant_lift=-0.006 * pulse,
        cheek_puff=0.26 * smile_w + 0.30 * rig.neutral_smile_w * (1.0 - smile_w),
        wave_phase=tau * 2.0,
        wave_amp=0.022,
    )
    star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
    extra_add_np = _draw_waking_rings_np(
        edge, star_pt, u, ring_alpha, rig.theme_colors["waking_ring"]
    )
    finish = {
        "glow_color": rig.theme_colors["waking_glow"],
        "glow_intensity": 0.22 + 0.22 * pulse,
        "chin_lift": 0.09 + 0.10 * pulse,
        "eye_twinkle": (1.0 - max(w_bh, w_bf)) * (0.15 + 0.12 * pulse),
        "sparkles": [],
        "extra_add_np": extra_add_np,
        "layer_blend": None,
    }
    return img, params, finish


def _eval_working_sparkles(
    star_pt: tuple[float, float], u_sp: float, alpha_scale: float, rig: CharRig
) -> list[tuple[float, float, float, tuple[int, int, int]]]:
    if alpha_scale <= 0.005:
        return []
    col_a = rig.theme_colors["working_sparkle_a"]
    col_b = rig.theme_colors["working_sparkle_b"]
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
    for k in range(6):
        p = (u_sp + k / 6.0) % 1.0
        ang = p * 2.0 * math.pi + k * 1.05
        rx = 0.072 + 0.092 * p
        sx = star_pt[0] + math.cos(ang) * rx
        sy = star_pt[1] - 0.025 - 0.135 * p + math.sin(ang) * 0.022
        alpha_p = math.sin(p * math.pi) * alpha_scale
        base_c = col_a if k % 2 == 0 else col_b
        col = (int(base_c[0] * alpha_p), int(base_c[1] * alpha_p), int(base_c[2] * alpha_p))
        sparkles.append((sx, sy, 2.8 * alpha_p, col))
    return sparkles


def _eval_working_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    rig: CharRig,
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    work_l = anchors["working_left"]
    work_r = anchors["working_right"]

    w_bh1, w_bf1 = _blink_curve(u, center=0.46, half_span=0.065)
    w_bh2, w_bf2 = _blink_curve(u, center=0.91, half_span=0.058)
    w_bh = max(w_bh1, w_bh2)
    w_bf = max(w_bf1, w_bf2)

    if u < 0.45:
        gaze_img = work_l
    elif u < 0.47:
        gaze_img = Image.blend(work_l, work_r, _clamp01((u - 0.45) / 0.02))
    elif u < 0.90:
        gaze_img = work_r
    elif u < 0.92:
        gaze_img = Image.blend(work_r, work_l, _clamp01((u - 0.90) / 0.02))
    else:
        gaze_img = work_l

    if rig.dynamic_props and "working" in anchors:
        # 潮玩动态变装模式：头戴银灰冰蓝大耳机 + 胸前敲迷你银色金属笔记本电脑，
        # 仅在豆豆眼框内柔和融入左右扫视屏幕神采，保持耳机压影与冰蓝下巴反光 100% 电影级真实
        img = _blend_masked(anchors["working"], gaze_img, masks["eyes"], 0.72)
    else:
        img = gaze_img

    img = _apply_contour_aligned_blink(
        img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
    )

    swirl = 0.5 + 0.5 * math.sin(tau * 2.0)
    typing_beat = 0.5 + 0.5 * math.sin(tau * 6.0)
    hold_l = _cyclic_trapezoid(u, 0.89, 0.98, 0.34, 0.48)
    hold_r = _cyclic_trapezoid(u, 0.46, 0.58, 0.80, 0.92)
    tilt = (-4.8 * hold_l + 4.8 * hold_r) if rig.dynamic_props else (-5.6 * hold_l + 5.6 * hold_r)
    l_w = 13.5 * _cyclic_pulse(u, 0.92, 0.44 + 1.0) - 7.0 * _cyclic_pulse(u, 0.48, 0.90)
    r_w = -7.0 * _cyclic_pulse(u, 0.92, 0.44 + 1.0) + 13.5 * _cyclic_pulse(u, 0.48, 0.90)
    params = WarpParams(
        bob_y=-0.008 * math.sin(tau) - (0.002 * typing_beat if rig.dynamic_props else 0.0),
        sway_x=-0.007 * hold_l + 0.007 * hold_r,
        stretch=0.011 * math.sin(tau * 2.0),
        breath=0.68 * math.sin(tau),
        head_tilt_deg=tilt,
        head_nod_y=0.006 * math.sin(tau * 2.0 - 0.4)
        + (0.004 * typing_beat if rig.dynamic_props else 0.0),
        head_shift_x=-0.008 * hold_l + 0.008 * hold_r,
        left_wing_deg=l_w,
        left_wing_whip_deg=6.5 * _cyclic_pulse(u, 0.96, 0.46 + 1.0)
        - 4.0 * _cyclic_pulse(u, 0.54, 0.92),
        left_wing_fan=4.2 * hold_l,
        right_wing_deg=r_w,
        right_wing_whip_deg=-4.0 * _cyclic_pulse(u, 0.96, 0.46 + 1.0)
        + 6.5 * _cyclic_pulse(u, 0.54, 0.92),
        right_wing_fan=4.2 * hold_r,
        curl_deg=7.8 * _cyclic_pulse(u, 0.94, 0.42 + 1.0) - 7.8 * _cyclic_pulse(u, 0.50, 0.88),
        pendant_lift=-0.005 * swirl - (0.004 * typing_beat if rig.dynamic_props else 0.0),
        cheek_puff=0.30 * rig.neutral_smile_w,
        wave_phase=tau * 2.0,
        wave_amp=0.020,
    )
    star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
    finish = {
        "glow_color": rig.theme_colors["working_glow"],
        "glow_intensity": 0.21 + 0.16 * swirl + (0.08 * typing_beat if rig.dynamic_props else 0.0),
        "chin_lift": 0.08 + 0.09 * swirl + (0.05 * typing_beat if rig.dynamic_props else 0.0),
        "eye_twinkle": (1.0 - max(w_bh, w_bf)) * (0.12 + 0.08 * swirl),
        "sparkles": _eval_working_sparkles(star_pt, u, 1.0, rig),
        "extra_add_np": None,
        "layer_blend": None,
    }
    return img, params, finish


def _eval_making_loop(
    u: float,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    rig: CharRig,
) -> tuple[Image.Image, WarpParams, dict[str, Any]]:
    tau = 2.0 * math.pi * u
    master = anchors["master"]
    smile_deep = anchors["smile_deep"]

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
                w_ah = _smoothstep_scalar(0.32, 0.72, env)
                w_oh = max(0.0, env - w_ah) * 0.85
                energy = env
            else:
                w_oh = env
                energy = 0.65 * env
            break

    smile_w = 0.40 * (1.0 - energy)
    img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w)
    img = _blend_masked(img, smile_deep, masks["eyes"], rig.neutral_smile_w * 0.22 * (1.0 - energy))
    img = _blend_masked(
        img, smile_deep, masks["pendant"], rig.neutral_smile_w * 0.35 * (1.0 - energy)
    )
    img = _apply_contour_aligned_mouth(
        img, anchors["speak_oh"], anchors["speak_ah"], rig, w_oh, w_ah
    )

    w_bh, w_bf = _blink_curve(u, center=0.72, half_span=0.068)
    img = _apply_contour_aligned_blink(
        img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
    )

    tilt = 5.4 * math.sin(tau) + 1.2 * math.sin(2.0 * tau - 0.5)
    wing_beat = 13.0 * math.sin(tau * 2.0 - 0.55)
    params = WarpParams(
        bob_y=-0.009 * math.sin(tau * 2.0) - 0.005 * energy,
        sway_x=0.008 * math.sin(tau),
        stretch=0.013 * math.sin(tau * 2.0) + 0.012 * energy,
        breath=0.58 * math.sin(tau * 2.0) + 0.38 * energy,
        head_tilt_deg=tilt,
        head_nod_y=0.008 * energy + 0.004 * math.sin(tau * 2.0),
        head_shift_x=0.008 * math.sin(tau),
        head_zoom=0.009 * energy,
        left_wing_deg=wing_beat + 4.2 * math.sin(tau - 0.35),
        left_wing_whip_deg=7.5 * math.sin(tau * 2.0 - 1.05),
        left_wing_fan=4.5 * energy,
        right_wing_deg=wing_beat - 4.2 * math.sin(tau - 0.35),
        right_wing_whip_deg=7.5 * math.sin(tau * 2.0 - 1.05),
        right_wing_fan=4.5 * energy,
        curl_deg=-8.5 * math.cos(tau * 2.0 - 0.45),
        pendant_lift=-0.006 * energy,
        cheek_puff=0.70 * energy + 0.30 * rig.neutral_smile_w * (1.0 - energy),
        wave_phase=tau * 2.0,
        wave_amp=0.024,
    )
    finish = {
        "glow_color": rig.theme_colors["making_glow"],
        "glow_intensity": 0.18 + 0.21 * energy,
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
    rig: CharRig,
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
        breath=0.74 * math.sin(tau * 2.0),
        head_tilt_deg=2.8 * math.sin(tau),
        head_nod_y=0.010 + 0.005 * pulse,
        head_shift_x=0.004 * math.sin(tau),
        head_zoom=0.016 + 0.008 * pulse,
        left_wing_deg=-3.5 + 7.5 * math.sin(tau * 2.0 - 0.45),
        left_wing_whip_deg=4.8 * math.sin(tau * 2.0 - 0.90),
        left_wing_fan=-2.5 + 3.5 * pulse,
        right_wing_deg=-3.5 - 7.5 * math.sin(tau * 2.0 - 0.45),
        right_wing_whip_deg=-4.8 * math.sin(tau * 2.0 - 0.90),
        right_wing_fan=-2.5 + 3.5 * pulse,
        curl_deg=-5.0 * math.cos(tau - 0.35),
        pendant_lift=-0.009 * pulse,
        cheek_puff=0.0,
        wave_phase=tau * 2.0,
        wave_amp=0.016,
    )
    star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
    extra_add_np = _draw_amber_shield_np(
        edge, star_pt, u, pulse, scale_mult=shield_scale, alpha_mult=shield_alpha
    )
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
    if shield_alpha > 0.005:
        for k in range(4):
            ang = tau + k * (math.pi * 0.5)
            rad = (0.140 + 0.012 * pulse) * shield_scale
            sx = star_pt[0] + math.cos(ang) * rad
            sy = star_pt[1] + math.sin(ang) * rad
            col = (int(255 * shield_alpha), int(208 * shield_alpha), int(88 * shield_alpha))
            sparkles.append((sx, sy, (2.4 + 1.1 * pulse) * shield_alpha, col))
    finish = {
        "glow_color": rig.theme_colors["approval_glow"],
        "glow_intensity": 0.21 + 0.24 * pulse,
        "chin_lift": 0.09 + 0.12 * pulse,
        "eye_twinkle": 0.14 + 0.10 * pulse,
        "sparkles": sparkles,
        "extra_add_np": extra_add_np,
        "layer_blend": None,
    }
    return anchors["approval"], params, finish


def _prop_motion_dy(rig: CharRig, prop_name: str, key: str, default: float) -> float:
    """读取声明式道具进退场垂直行程偏移，未配置时保持原有默认行程。"""
    if not rig.props_config:
        return default
    item = rig.props_config.get(prop_name)
    if not isinstance(item, dict) or key not in item:
        return default
    return float(item[key])


def _compose_frame_spec(
    clip_name: str,
    idx: int,
    n_frames: int,
    intro_frames: int,
    outro_frames: int,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    rig: CharRig,
    edge: int,
) -> tuple[Image.Image, str, WarpParams, dict[str, Any]]:
    """解算单帧微表情底图、星羽图层键名、分层骨骼参数与光影特效（严格三段式对齐）。"""
    master = anchors["master"]
    smile_deep = anchors["smile_deep"]
    celebrate = anchors["celebrate"]
    neu_p = _neutral_params(rig)

    if clip_name == "idle":
        # 61 帧全独立连续姿态谱（中位 idx=30 为 0° 全局唯一基准态）
        half = max(1.0, (n_frames - 1) * 0.5)
        p = (idx - half) / half
        ap = abs(p)
        l_out = 0.5 * (math.sqrt(p * p + 0.025) - p) - 0.5 * math.sqrt(0.025)
        r_out = 0.5 * (math.sqrt(p * p + 0.025) + p) - 0.5 * math.sqrt(0.025)
        norm_out = max(1e-6, 0.5 * (math.sqrt(1.025) + 1.0) - 0.5 * math.sqrt(0.025))
        l_out /= norm_out
        r_out /= norm_out

        smile_w = rig.neutral_smile_w + 0.54 * (ap * (0.65 + 0.35 * ap))
        img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w * 0.82)
        img = _blend_masked(img, smile_deep, masks["eyes"], smile_w * 0.22)
        img = _blend_masked(img, smile_deep, masks["pendant"], smile_w * 0.35)

        params = WarpParams(
            bob_y=0.008 * (p * p),
            sway_x=0.011 * p,
            stretch=-0.007 * (p * p),
            breath=0.18 * ap,
            head_tilt_deg=8.2 * p,
            head_nod_y=0.004 * (p * p),
            head_shift_x=0.013 * p,
            left_wing_deg=20.0 * l_out - 9.0 * r_out,
            left_wing_whip_deg=9.5 * l_out - 4.0 * r_out,
            left_wing_fan=5.5 * l_out - 2.5 * r_out,
            right_wing_deg=20.0 * r_out - 9.0 * l_out,
            right_wing_whip_deg=9.5 * r_out - 4.0 * l_out,
            right_wing_fan=5.5 * r_out - 2.5 * l_out,
            curl_deg=11.0 * p,
            pendant_lift=0.004 * (p * p),
            cheek_puff=0.30 * smile_w,
        )
        finish = {
            "glow_color": rig.neutral_glow_color,
            "glow_intensity": rig.neutral_glow_intensity + 0.12 * ap,
            "chin_lift": rig.neutral_chin_lift + 0.06 * ap,
            "eye_twinkle": rig.neutral_eye_twinkle + 0.06 * ap,
            "sparkles": [],
            "extra_add_np": None,
            "layer_blend": None,
        }
        return img, "master", params, finish

    if clip_name == "idle_blink":
        # 16 帧稳正自然眨眼（轮廓对齐零重眼皮，首尾与 idle #30 严丝合缝）
        if idx == 0 or idx == n_frames - 1:
            return _neutral_frame_spec(anchors, masks, rig)
        u_b = idx / float(max(1, n_frames - 1))
        img = _build_neutral_base_img(anchors, masks, rig)
        w_bh, w_bf = _blink_curve(u_b, center=0.44, half_span=0.38)
        img = _apply_contour_aligned_blink(
            img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
        )
        finish = _neutral_finish(rig)
        finish["eye_twinkle"] = (1.0 - max(w_bh, w_bf)) * rig.neutral_eye_twinkle
        return img, "master", neu_p, finish

    loop_frames = max(1, n_frames - intro_frames - outro_frames)

    if clip_name == "waking":
        # 唤醒倾听三段式（12 起势 + 52 核心循环 + 12 收势）
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks, rig)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_waking_loop(
                0.0, anchors, masks, rig, edge, include_blink=False, ring_alpha=0.0
            )
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
            u_ring = ((idx - intro_frames) / float(loop_frames)) % 1.0
            ring_alpha = _smoothstep_scalar(0.22, 1.0, p)
            if rig.dynamic_props:
                # 独立薄荷耳麦从上方弹性落戴到头上，归位后无缝交融到真实光影原画
                e_drop = _ease_out_back(_clamp01(p / 0.78), overshoot=1.30)
                prop_a = _smoothstep_scalar(0.05, 0.35, p) * (
                    1.0 - _smoothstep_scalar(0.75, 1.0, p)
                )
                settle_w = _smoothstep_scalar(0.70, 1.0, p)
                img = neutral_img
                lb_cfg: dict[str, Any] = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "waking",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "waking",
                    "wing_blend_w": settle_w,
                    "prop_overlays": [
                        {
                            "name": "waking_headset",
                            "dy": _prop_motion_dy(rig, "waking_headset", "intro_dy", -0.088)
                            * (1.0 - e_drop),
                            "alpha": prop_a,
                        }
                    ],
                }
            else:
                img = Image.blend(neutral_img, loop0_img, s)
                lb_cfg = {"wing_blend_key": "waking", "wing_blend_w": s}
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": _draw_waking_rings_np(
                    edge, star_pt, u_ring, ring_alpha, rig.theme_colors["waking_ring"]
                ),
                "layer_blend": lb_cfg,
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks, rig)
            q = 1.0 - (j + 1) / float(outro_frames)
            s = _smoothstep_scalar(0.0, 1.0, q)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_waking_loop(
                0.0, anchors, masks, rig, edge, include_blink=False, ring_alpha=0.0
            )
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
            u_ring = ((j + 1) / float(loop_frames)) % 1.0
            ring_alpha = _smoothstep_scalar(0.0, 0.78, q)
            if rig.dynamic_props:
                r_prog = 1.0 - q
                lift = _smoothstep_scalar(0.18, 1.0, r_prog)
                settle_w = _smoothstep_scalar(0.72, 1.0, q)
                prop_a = _smoothstep_scalar(0.08, 0.35, q) * (1.0 - settle_w)
                img = neutral_img
                lb_cfg = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "waking",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "waking",
                    "wing_blend_w": settle_w,
                    "prop_overlays": [
                        {
                            "name": "waking_headset",
                            "dy": _prop_motion_dy(rig, "waking_headset", "outro_dy", -0.085)
                            * lift,
                            "alpha": prop_a,
                        }
                    ],
                }
            else:
                img = Image.blend(neutral_img, loop0_img, s)
                lb_cfg = {"wing_blend_key": "waking", "wing_blend_w": s}
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": _draw_waking_rings_np(
                    edge, star_pt, u_ring, ring_alpha, rig.theme_colors["waking_ring"]
                ),
                "layer_blend": lb_cfg,
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_waking_loop(u_loop, anchors, masks, rig, edge)
        return img, "waking", params, finish

    if clip_name == "working":
        # 云端思考/戴耳机敲电脑三段式（12 起势 + 70 核心循环 + 12 收势）
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks, rig)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_working_loop(0.0, anchors, masks, rig)
            w_bh, w_bf = _blink_curve(p, center=0.45, half_span=0.25)
            gaze_w = _smoothstep_scalar(0.41, 0.48, p)
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
            u_sp = ((idx - intro_frames) / float(loop_frames)) % 1.0
            sp_alpha = _smoothstep_scalar(0.18, 1.0, p)
            if rig.dynamic_props and "working" in anchors:
                # 头戴大耳机从上方弹性戴落 + 迷你银色金属笔记本从下方滑升展开！
                base_gaze = _blend_masked(
                    neutral_img, anchors["working_left"], masks["eyes"], gaze_w * 0.72
                )
                img = _apply_contour_aligned_blink(
                    base_gaze, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
                )
                e_hp = _ease_out_back(_clamp01(p / 0.76), overshoot=1.35)
                e_lp = _ease_out_back(_clamp01((p - 0.08) / 0.72), overshoot=1.15)
                settle_w = _smoothstep_scalar(0.72, 1.0, p)
                hp_a = _smoothstep_scalar(0.04, 0.30, p) * (1.0 - settle_w)
                lp_a = _smoothstep_scalar(0.10, 0.38, p) * (1.0 - settle_w)
                lb_w: dict[str, Any] | None = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "working",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "working",
                    "wing_blend_w": settle_w,
                    "prop_overlays": [
                        {
                            "name": "working_headphones",
                            "dy": _prop_motion_dy(rig, "working_headphones", "intro_dy", -0.095)
                            * (1.0 - e_hp),
                            "alpha": hp_a,
                        },
                        {
                            "name": "working_laptop",
                            "dy": _prop_motion_dy(rig, "working_laptop", "intro_dy", +0.105)
                            * (1.0 - e_lp),
                            "scale": _lerp(0.84, 1.0, _clamp01(e_lp)),
                            "alpha": lp_a,
                        },
                    ],
                }
            else:
                img = Image.blend(neutral_img, loop0_img, gaze_w)
                img = _apply_contour_aligned_blink(
                    img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
                )
                lb_w = None
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": (1.0 - max(w_bh, w_bf))
                * _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": _eval_working_sparkles(star_pt, u_sp, sp_alpha, rig),
                "extra_add_np": None,
                "layer_blend": lb_w,
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks, rig)
            r = (j + 1) / float(outro_frames)
            q = 1.0 - r
            s = _smoothstep_scalar(0.0, 1.0, q)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_working_loop(0.0, anchors, masks, rig)
            w_bh, w_bf = _blink_curve(r, center=0.45, half_span=0.25)
            gaze_back = _smoothstep_scalar(0.41, 0.48, r)
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
            u_sp = ((j + 1) / float(loop_frames)) % 1.0
            sp_alpha = _smoothstep_scalar(0.0, 0.78, q)
            if rig.dynamic_props and "working" in anchors:
                base_gaze = _blend_masked(
                    neutral_img, anchors["working_left"], masks["eyes"], (1.0 - gaze_back) * 0.72
                )
                img = _apply_contour_aligned_blink(
                    base_gaze, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
                )
                settle_w = _smoothstep_scalar(0.72, 1.0, q)
                hp_lift = _smoothstep_scalar(0.20, 1.0, r)
                lp_drop = _smoothstep_scalar(0.14, 0.96, r)
                hp_a = _smoothstep_scalar(0.08, 0.34, q) * (1.0 - settle_w)
                lp_a = _smoothstep_scalar(0.12, 0.38, q) * (1.0 - settle_w)
                lb_w = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "working",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "working",
                    "wing_blend_w": settle_w,
                    "prop_overlays": [
                        {
                            "name": "working_headphones",
                            "dy": _prop_motion_dy(rig, "working_headphones", "outro_dy", -0.095)
                            * hp_lift,
                            "alpha": hp_a,
                        },
                        {
                            "name": "working_laptop",
                            "dy": _prop_motion_dy(rig, "working_laptop", "outro_dy", +0.105)
                            * lp_drop,
                            "scale": _lerp(1.0, 0.84, lp_drop),
                            "alpha": lp_a,
                        },
                    ],
                }
            else:
                img = Image.blend(loop0_img, neutral_img, gaze_back)
                img = _apply_contour_aligned_blink(
                    img, anchors["blink_half"], anchors["blink"], rig, w_bh, w_bf
                )
                lb_w = None
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": (1.0 - max(w_bh, w_bf))
                * _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": _eval_working_sparkles(star_pt, u_sp, sp_alpha, rig),
                "extra_add_np": None,
                "layer_blend": lb_w,
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_working_loop(u_loop, anchors, masks, rig)
        wk_key = "working" if (rig.dynamic_props and "working" in anchors) else "master"
        return img, wk_key, params, finish

    if clip_name == "making_something":
        # 温暖对话三段式（10 起势 + 58 核心循环 + 10 收势）
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks, rig)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            arc = math.sin(p * math.pi)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_making_loop(0.0, anchors, masks, rig)
            img = Image.blend(neutral_img, loop0_img, s)
            base_p = _lerp_warp_params(neu_p, loop0_p, s)
            params = WarpParams(
                bob_y=base_p.bob_y - 0.004 * arc,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch + 0.008 * arc,
                breath=base_p.breath + 0.32 * arc,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y - 0.006 * arc,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom + 0.006 * arc,
                left_wing_deg=base_p.left_wing_deg + 6.0 * arc,
                left_wing_whip_deg=base_p.left_wing_whip_deg + 2.8 * arc,
                left_wing_fan=base_p.left_wing_fan + 2.5 * arc,
                right_wing_deg=base_p.right_wing_deg + 6.0 * arc,
                right_wing_whip_deg=base_p.right_wing_whip_deg + 2.8 * arc,
                right_wing_fan=base_p.right_wing_fan + 2.5 * arc,
                curl_deg=base_p.curl_deg - 4.0 * arc,
                pendant_lift=base_p.pendant_lift - 0.003 * arc,
                cheek_puff=base_p.cheek_puff,
                wave_phase=base_p.wave_phase,
                wave_amp=base_p.wave_amp,
            )
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": None,
                "layer_blend": None,
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks, rig)
            q = 1.0 - (j + 1) / float(outro_frames)
            s = _smoothstep_scalar(0.0, 1.0, q)
            settle = math.sin(q * math.pi)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_making_loop(0.0, anchors, masks, rig)
            img = Image.blend(neutral_img, loop0_img, s)
            base_p = _lerp_warp_params(neu_p, loop0_p, s)
            params = WarpParams(
                bob_y=base_p.bob_y + 0.002 * settle,
                sway_x=base_p.sway_x,
                stretch=base_p.stretch - 0.004 * settle,
                breath=base_p.breath - 0.16 * settle,
                head_tilt_deg=base_p.head_tilt_deg,
                head_nod_y=base_p.head_nod_y + 0.003 * settle,
                head_shift_x=base_p.head_shift_x,
                head_zoom=base_p.head_zoom,
                left_wing_deg=base_p.left_wing_deg - 2.5 * settle,
                left_wing_whip_deg=base_p.left_wing_whip_deg - 1.5 * settle,
                left_wing_fan=base_p.left_wing_fan,
                right_wing_deg=base_p.right_wing_deg - 2.5 * settle,
                right_wing_whip_deg=base_p.right_wing_whip_deg - 1.5 * settle,
                right_wing_fan=base_p.right_wing_fan,
                curl_deg=base_p.curl_deg,
                pendant_lift=base_p.pendant_lift,
                cheek_puff=base_p.cheek_puff,
                wave_phase=base_p.wave_phase,
                wave_amp=base_p.wave_amp,
            )
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": [],
                "extra_add_np": None,
                "layer_blend": None,
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_making_loop(u_loop, anchors, masks, rig)
        return img, "master", params, finish

    if clip_name == "waiting_for_subagents":
        # 高危审批护主态三段式（12 起势 + 46 核心循环 + 12 收势）
        if intro_frames > 0 and idx < intro_frames:
            if idx == 0:
                return _neutral_frame_spec(anchors, masks, rig)
            p = idx / float(intro_frames)
            s = _smoothstep_scalar(0.0, 1.0, p)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_approval_loop(
                0.0, anchors, rig, edge, shield_scale=1.0, shield_alpha=0.0
            )
            img = Image.blend(neutral_img, loop0_img, s)
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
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
                    rad = (0.140 + 0.012 * pulse0 * s) * sh_scale
                    sx = star_pt[0] + math.cos(ang) * rad
                    sy = star_pt[1] + math.sin(ang) * rad
                    col = (int(255 * sh_alpha), int(208 * sh_alpha), int(88 * sh_alpha))
                    sh_sparkles.append((sx, sy, (2.4 + 1.1 * pulse0) * sh_alpha, col))
            if rig.dynamic_props:
                e_sh = _ease_out_back(_clamp01(p / 0.78), overshoot=1.35)
                settle_w = _smoothstep_scalar(0.72, 1.0, p)
                prop_a = _smoothstep_scalar(0.08, 0.36, p) * (1.0 - settle_w)
                img = neutral_img
                lb_ap: dict[str, Any] = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "approval",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "approval",
                    "wing_blend_w": s,
                    "prop_overlays": [
                        {
                            "name": "approval_shield",
                            "scale": _lerp(0.35, 1.0, e_sh),
                            "alpha": prop_a,
                        }
                    ],
                }
            else:
                img = Image.blend(neutral_img, loop0_img, s)
                lb_ap = {"wing_blend_key": "approval", "wing_blend_w": s}
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": sh_sparkles,
                "extra_add_np": extra_add_np,
                "layer_blend": lb_ap,
            }
            return img, "master", params, finish

        if outro_frames > 0 and idx >= intro_frames + loop_frames:
            j = idx - (intro_frames + loop_frames)
            if j == outro_frames - 1:
                return _neutral_frame_spec(anchors, masks, rig)
            q = 1.0 - (j + 1) / float(outro_frames)
            s = _smoothstep_scalar(0.0, 1.0, q)
            neutral_img = _build_neutral_base_img(anchors, masks, rig)
            loop0_img, loop0_p, loop0_f = _eval_approval_loop(
                0.0, anchors, rig, edge, shield_scale=1.0, shield_alpha=0.0
            )
            params = _lerp_warp_params(neu_p, loop0_p, s)
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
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
                    rad = (0.140 + 0.012 * pulse0 * s) * sh_scale
                    sx = star_pt[0] + math.cos(ang) * rad
                    sy = star_pt[1] + math.sin(ang) * rad
                    col = (int(255 * sh_alpha), int(208 * sh_alpha), int(88 * sh_alpha))
                    sh_sparkles.append((sx, sy, (2.4 + 1.1 * pulse0) * sh_alpha, col))
            if rig.dynamic_props:
                settle_w = _smoothstep_scalar(0.72, 1.0, q)
                shrink = _smoothstep_scalar(0.0, 0.85, q)
                prop_a = _smoothstep_scalar(0.06, 0.34, q) * (1.0 - settle_w)
                img = neutral_img
                lb_ap = {
                    "body_blend_img": loop0_img,
                    "body_blend_wing_key": "approval",
                    "body_blend_w": settle_w,
                    "wing_blend_key": "approval",
                    "wing_blend_w": s,
                    "prop_overlays": [
                        {
                            "name": "approval_shield",
                            "scale": _lerp(0.35, 1.0, shrink),
                            "alpha": prop_a,
                        }
                    ],
                }
            else:
                img = Image.blend(neutral_img, loop0_img, s)
                lb_ap = {"wing_blend_key": "approval", "wing_blend_w": s}
            finish = {
                "glow_color": _lerp_color(rig.neutral_glow_color, loop0_f["glow_color"], s),
                "glow_intensity": _lerp(rig.neutral_glow_intensity, loop0_f["glow_intensity"], s),
                "chin_lift": _lerp(rig.neutral_chin_lift, loop0_f["chin_lift"], s),
                "eye_twinkle": _lerp(rig.neutral_eye_twinkle, loop0_f["eye_twinkle"], s),
                "sparkles": sh_sparkles,
                "extra_add_np": extra_add_np,
                "layer_blend": lb_ap,
            }
            return img, "master", params, finish

        u_loop = (idx - intro_frames) / float(loop_frames)
        img, params, finish = _eval_approval_loop(u_loop, anchors, rig, edge)
        return img, "approval", params, finish

    if clip_name == "milestone_level_up":
        # 欢呼庆祝单次大戏（70 帧）：首尾与 idle #30 像素级零误差严丝合缝
        if idx == 0 or idx == n_frames - 1:
            return _neutral_frame_spec(anchors, masks, rig)
        u = idx / float(max(1, n_frames - 1))
        tau = 2.0 * math.pi * u
        neutral_img = _build_neutral_base_img(anchors, masks, rig)
        wing_key = "master"
        layer_blend: dict[str, Any] | None = None
        eye_open = 1.0

        if u < 0.08:
            t_in = _smoothstep_scalar(0.0, 0.08, u)
            smile_w = _lerp(rig.neutral_smile_w, 0.90, t_in)
            img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w * 0.82)
            img = _blend_masked(
                img, smile_deep, masks["eyes"], _lerp(rig.neutral_smile_w * 0.22, 0.45, t_in)
            )
            img = _blend_masked(
                img, smile_deep, masks["pendant"], _lerp(rig.neutral_smile_w * 0.35, 0.65, t_in)
            )
            joy = 0.24 * t_in
            eye_open = 1.0 - 0.15 * t_in
        elif u < 0.15:
            t_tr = (u - 0.08) / 0.07
            pre_img = _apply_contour_aligned_mouth(
                smile_deep, anchors["speak_oh"], anchors["speak_ah"], rig, 0.0, 0.95 * t_tr
            )
            pre_img = _apply_contour_aligned_blink(
                pre_img,
                anchors["blink_half"],
                anchors["blink"],
                rig,
                _smoothstep_scalar(0.0, 0.7, t_tr),
                0.0,
            )
            w_cel = _smoothstep_scalar(0.25, 1.0, t_tr)
            if rig.dynamic_props:
                # 派对小礼帽从头顶上方弹性旋落戴正，随后无缝并入弯月灿笑礼帽原画
                e_hat = _ease_out_back(_clamp01(t_tr / 0.80), overshoot=1.35)
                settle_c = _smoothstep_scalar(0.65, 1.0, t_tr)
                hat_a = _smoothstep_scalar(0.05, 0.35, t_tr) * (1.0 - settle_c)
                img = pre_img
                layer_blend = {
                    "body_blend_img": celebrate,
                    "body_blend_wing_key": "celebrate",
                    "body_blend_w": settle_c,
                    "wing_blend_key": "celebrate",
                    "wing_blend_w": w_cel,
                    "prop_overlays": [
                        {
                            "name": "celebrate_hat",
                            "dy": _prop_motion_dy(rig, "celebrate_hat", "intro_dy", -0.105)
                            * (1.0 - e_hat),
                            "rot_deg": -14.0 * (1.0 - e_hat),
                            "alpha": hat_a,
                        }
                    ],
                }
            else:
                img = Image.blend(pre_img, celebrate, w_cel)
                if w_cel > 0.005:
                    layer_blend = {"wing_blend_key": "celebrate", "wing_blend_w": w_cel}
            joy = 0.24 + 0.62 * _smoothstep_scalar(0.0, 1.0, t_tr)
            eye_open = max(0.0, 0.85 * (1.0 - t_tr))
        elif u < 0.76:
            sub = (u - 0.15) / 0.61
            img = celebrate
            wing_key = "celebrate"
            joy = 0.86 + 0.14 * math.sin(sub * math.pi)
            eye_open = 0.0
        elif u < 0.84:
            t_o1 = (u - 0.76) / 0.08
            post_img = _apply_contour_aligned_mouth(
                smile_deep, anchors["speak_oh"], anchors["speak_ah"], rig, 0.82 * (1.0 - t_o1), 0.0
            )
            post_img = _apply_contour_aligned_blink(
                post_img, anchors["blink_half"], anchors["blink"], rig, 0.0, 1.0
            )
            w_cel = 1.0 - _smoothstep_scalar(0.0, 0.75, t_o1)
            if rig.dynamic_props:
                settle_c = 1.0 - _smoothstep_scalar(0.0, 0.32, t_o1)
                hat_lift = _smoothstep_scalar(0.18, 1.0, t_o1)
                hat_a = (1.0 - settle_c) * (1.0 - _smoothstep_scalar(0.55, 1.0, t_o1))
                img = post_img
                layer_blend = {
                    "body_blend_img": celebrate,
                    "body_blend_wing_key": "celebrate",
                    "body_blend_w": settle_c,
                    "wing_blend_key": "celebrate",
                    "wing_blend_w": w_cel,
                    "prop_overlays": [
                        {
                            "name": "celebrate_hat",
                            "dy": _prop_motion_dy(rig, "celebrate_hat", "outro_dy", -0.105)
                            * hat_lift,
                            "rot_deg": 12.0 * hat_lift,
                            "alpha": hat_a,
                        }
                    ],
                }
            else:
                img = Image.blend(post_img, celebrate, w_cel)
                if w_cel > 0.005:
                    layer_blend = {"wing_blend_key": "celebrate", "wing_blend_w": w_cel}
            joy = 0.86 * (1.0 - 0.55 * _smoothstep_scalar(0.0, 1.0, t_o1))
            eye_open = 0.0
        elif u < 0.91:
            t_o2 = (u - 0.84) / 0.07
            img = _apply_contour_aligned_blink(
                smile_deep, anchors["blink_half"], anchors["blink"], rig, 1.0 - t_o2, 0.0
            )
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
        hop_y = 0.013 * squat - 0.028 * hop1 - 0.022 * hop2 + 0.007 * land
        stretch = -0.028 * squat + 0.036 * hop1 + 0.026 * hop2 - 0.011 * land

        wing_lift = 19.0 * _pulse(u, 0.16, 0.54) + 16.0 * _pulse(u, 0.47, 0.84) - 5.5 * squat
        wing_sway = 6.5 * math.sin(tau * 2.0 - 0.45) * joy
        params = WarpParams(
            bob_y=hop_y,
            sway_x=0.010 * math.sin(tau * 2.0) * joy,
            stretch=stretch,
            breath=0.85 * joy,
            head_tilt_deg=7.0 * math.sin(tau * 2.0) * joy,
            head_nod_y=-0.008 * (hop1 + hop2) + 0.006 * squat,
            head_shift_x=0.011 * math.sin(tau * 2.0) * joy,
            head_zoom=0.022 * (hop1 + hop2),
            left_wing_deg=wing_lift + wing_sway,
            left_wing_whip_deg=8.5 * math.sin(tau * 2.0 - 0.85) * joy + 5.5 * (hop1 + hop2),
            left_wing_fan=8.0 * joy,
            right_wing_deg=wing_lift - wing_sway,
            right_wing_whip_deg=-8.5 * math.sin(tau * 2.0 - 0.85) * joy + 5.5 * (hop1 + hop2),
            right_wing_fan=8.0 * joy,
            curl_deg=-11.5 * math.cos(tau * 2.0 - 0.35) * joy,
            pendant_lift=-0.009 * joy,
            cheek_puff=_lerp(0.30 * rig.neutral_smile_w, 0.82, _clamp01(joy)),
            wave_phase=tau * 4.0,
            wave_amp=0.026 * joy,
        )

        sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
        if joy > 0.20:
            star_pt = _forward_track_pt(rig.star_center, params, rig, is_head=False)
            prog = _clamp01((u - 0.10) / 0.72)
            col_a = rig.theme_colors["celebrate_sparkle_a"]
            col_b = rig.theme_colors["celebrate_sparkle_b"]
            for k in range(14):
                ang = k * (2.0 * math.pi / 14.0) + 0.22 + 0.36 * prog
                dist = 0.070 + 0.265 * ((prog + (k % 3) * 0.14) % 1.0)
                sx = star_pt[0] + math.cos(ang) * dist
                sy = star_pt[1] - 0.08 + math.sin(ang) * dist * 0.84
                fade = math.sin(prog * math.pi) * joy
                col = col_a if k % 2 == 0 else col_b
                tinted = (int(col[0] * fade), int(col[1] * fade), int(col[2] * fade))
                sparkles.append((sx, sy, 3.6 * fade, tinted))

        glow_mix = _clamp01(joy * 1.15)
        finish = {
            "glow_color": _lerp_color(
                rig.neutral_glow_color, rig.theme_colors["celebrate_glow"], glow_mix
            ),
            "glow_intensity": rig.neutral_glow_intensity + 0.34 * joy,
            "chin_lift": rig.neutral_chin_lift + 0.15 * joy,
            "eye_twinkle": rig.neutral_eye_twinkle * eye_open,
            "sparkles": sparkles,
            "extra_add_np": None,
            "layer_blend": layer_blend,
        }
        return img, wing_key, params, finish

    raise ValueError(f"未知剪辑类型: {clip_name}")


def _composite_premul_layers(
    left_rgba: Image.Image,
    right_rgba: Image.Image,
    body_rgba: Image.Image,
    prop_rgba_list: list[tuple[Image.Image, float]] | None = None,
) -> Image.Image:
    """真 3D 遮挡顺序：纯黑底 -> 独立左附肢 -> 独立右附肢 -> 毛绒头身压前 -> 独立任务道具前景。"""
    la = np.asarray(left_rgba, dtype=np.float32)
    ra = np.asarray(right_rgba, dtype=np.float32)
    ba = np.asarray(body_rgba, dtype=np.float32)
    wing_rgb = np.minimum(255.0, la[:, :, :3] + ra[:, :, :3])
    body_a = ba[:, :, 3:4] / 255.0
    comp = ba[:, :, :3] + wing_rgb * (1.0 - body_a)
    if prop_rgba_list:
        for prop_im, p_alpha in prop_rgba_list:
            if p_alpha <= 0.002:
                continue
            pa = np.asarray(prop_im, dtype=np.float32)
            a_eff = (pa[:, :, 3:4] / 255.0) * _clamp01(p_alpha)
            comp = pa[:, :, :3] * _clamp01(p_alpha) + comp * (1.0 - a_eff)
    return Image.fromarray(np.clip(np.round(comp), 0, 255).astype(np.uint8), mode="RGB")


# ---------------- 多进程工作池状态 ----------------
_WORKER_CTX: dict[str, Any] = {}


def _init_worker(cfg_path_str: str, edge: int, ss_factor: int, grid_n: int) -> None:
    rig = load_char_rig(Path(cfg_path_str))
    ss_size = edge * ss_factor
    black_lut = _build_black_level_lut()
    vignette_ss = _make_circular_vignette_np(ss_size, r_inner=0.955, r_outer=0.992)
    vignette_466 = _make_circular_vignette_np(edge, r_inner=0.942, r_outer=0.985)

    anchor_names = (
        "master",
        "smile_deep",
        "blink_half",
        "blink",
        "waking",
        "working_left",
        "working_right",
        "speak_oh",
        "speak_ah",
        "approval",
        "celebrate",
    )
    anchors = {
        name: _prepare_anchor_ss(
            _find_anchor_file(rig.src_dir, name), rig, ss_size, black_lut, vignette_ss
        )
        for name in anchor_names
    }
    if rig.dynamic_props:
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            wp = rig.src_dir / f"working{ext}"
            if wp.is_file():
                anchors["working"] = _prepare_anchor_ss(wp, rig, ss_size, black_lut, vignette_ss)
                break
    head_clean_ss = _prepare_anchor_ss(
        rig.src_dir / rig.clean_base_file, rig, ss_size, black_lut, vignette_ss
    )

    def _map_ell(e: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        cx, cy = rig.map_pt(e[0], e[1])
        return (cx, cy, rig.map_len(e[2]), rig.map_len(e[3]))

    masks = {
        "eyes": _make_ellipse_mask_pil(
            ss_size, [_map_ell(e) for e in rig.eyes_mask_ellipses_src], blur_ratio=0.018
        ),
        "mouth_cheeks": _make_ellipse_mask_pil(
            ss_size, [_map_ell(rig.mouth_cheeks_ellipse_src)], blur_ratio=0.022
        ),
        "face_lower": _make_ellipse_mask_pil(
            ss_size, [_map_ell(rig.face_lower_ellipse_src)], blur_ratio=0.024
        ),
        "pendant": _make_ellipse_mask_pil(
            ss_size, [_map_ell(rig.pendant_ellipse_src)], blur_ratio=0.024
        ),
    }

    prop_layers: dict[str, dict[str, Any]] = {}
    if rig.dynamic_props:
        prop_layers = _extract_dynamic_prop_layers(anchors, rig)

    # 每个状态提取头身与附肢层时，把该状态专属道具外轮廓并入头身保护区，绝不误裁礼帽/耳机/笔记本
    extra_by_key: dict[str, np.ndarray | None] = {"master": None}
    if rig.dynamic_props:
        if "waking_headset" in prop_layers:
            extra_by_key["waking"] = prop_layers["waking_headset"]["alpha"]
        if "approval_shield" in prop_layers:
            extra_by_key["approval"] = prop_layers["approval_shield"]["alpha"]
        if "celebrate_hat" in prop_layers:
            extra_by_key["celebrate"] = prop_layers["celebrate_hat"]["alpha"]
        if "working" in anchors:
            hp_a = prop_layers.get("working_headphones", {}).get("alpha")
            lp_a = prop_layers.get("working_laptop", {}).get("alpha")
            if hp_a is not None and lp_a is not None:
                extra_by_key["working"] = np.maximum(hp_a, lp_a)
            elif hp_a is not None:
                extra_by_key["working"] = hp_a
            elif lp_a is not None:
                extra_by_key["working"] = lp_a

    wing_sets: dict[str, dict[str, Any]] = {}
    keys_to_split = ["master", "waking", "approval", "celebrate"]
    if "working" in anchors:
        keys_to_split.append("working")
    for key in keys_to_split:
        wing_sets[key] = _extract_clean_split_layers(
            anchors[key], head_clean_ss, rig, extra_body_alpha=extra_by_key.get(key)
        )

    _WORKER_CTX.clear()
    _WORKER_CTX.update(
        {
            "rig": rig,
            "edge": edge,
            "ss_size": ss_size,
            "grid_n": grid_n,
            "anchors": anchors,
            "masks": masks,
            "wing_sets": wing_sets,
            "prop_layers": prop_layers,
            "vignette_466": vignette_466,
        }
    )


def _render_single_task(task: tuple[str, int, int, int, int, str]) -> tuple[str, int, int, float]:
    clip_name, idx, n_frames, intro_frames, outro_frames, out_path_str = task
    rig: CharRig = _WORKER_CTX["rig"]
    edge: int = _WORKER_CTX["edge"]
    ss_size: int = _WORKER_CTX["ss_size"]
    grid_n: int = _WORKER_CTX["grid_n"]
    anchors: dict[str, Image.Image] = _WORKER_CTX["anchors"]
    masks: dict[str, Image.Image] = _WORKER_CTX["masks"]
    wing_sets: dict[str, dict[str, Any]] = _WORKER_CTX["wing_sets"]
    prop_layers: dict[str, dict[str, Any]] = _WORKER_CTX["prop_layers"]
    vignette_466: np.ndarray = _WORKER_CTX["vignette_466"]

    img_ss, wing_key, params, finish = _compose_frame_spec(
        clip_name, idx, n_frames, intro_frames, outro_frames, anchors, masks, rig, edge
    )
    wset = wing_sets[wing_key]
    lb: dict[str, Any] | None = finish.get("layer_blend")

    body_rgba_src = _build_body_rgba_from_expr(img_ss, wset)
    if lb and lb.get("body_blend_img") is not None:
        bw = _clamp01(float(lb.get("body_blend_w", 0.0)))
        if bw > 0.002:
            b_wset = wing_sets[str(lb.get("body_blend_wing_key", wing_key))]
            body_b = _build_body_rgba_from_expr(lb["body_blend_img"], b_wset)
            body_rgba_src = body_b if bw >= 0.998 else Image.blend(body_rgba_src, body_b, bw)

    body_mesh = _build_body_head_mesh(ss_size, params, rig, grid_n=grid_n)
    body_warped = body_rgba_src.transform(
        (ss_size, ss_size), Image.Transform.MESH, body_mesh, resample=Image.Resampling.BICUBIC
    )

    wing_grid = max(28, (grid_n * 3) // 4)
    l_mesh = _build_wing_mesh(ss_size, params, rig, side="left", grid_n=wing_grid)
    r_mesh = _build_wing_mesh(ss_size, params, rig, side="right", grid_n=wing_grid)
    left_warped = wset["left_rgba"].transform(
        (ss_size, ss_size), Image.Transform.MESH, l_mesh, resample=Image.Resampling.BICUBIC
    )
    right_warped = wset["right_rgba"].transform(
        (ss_size, ss_size), Image.Transform.MESH, r_mesh, resample=Image.Resampling.BICUBIC
    )

    if lb and lb.get("wing_blend_key"):
        ww = _clamp01(float(lb.get("wing_blend_w", 0.0)))
        if ww > 0.002:
            alt = wing_sets[str(lb["wing_blend_key"])]
            l_alt = alt["left_rgba"].transform(
                (ss_size, ss_size), Image.Transform.MESH, l_mesh, resample=Image.Resampling.BICUBIC
            )
            r_alt = alt["right_rgba"].transform(
                (ss_size, ss_size), Image.Transform.MESH, r_mesh, resample=Image.Resampling.BICUBIC
            )
            left_warped = l_alt if ww >= 0.998 else Image.blend(left_warped, l_alt, ww)
            right_warped = r_alt if ww >= 0.998 else Image.blend(right_warped, r_alt, ww)

    prop_warped_list: list[tuple[Image.Image, float]] = []
    if lb and lb.get("prop_overlays"):
        for po in lb["prop_overlays"]:
            p_alpha = _clamp01(float(po.get("alpha", 0.0)))
            pname = str(po["name"])
            if p_alpha <= 0.002 or pname not in prop_layers:
                continue
            pinfo = prop_layers[pname]
            pmesh = _build_prop_mesh(
                ss_size,
                params,
                rig,
                pivot=pinfo["pivot"],
                follow=pinfo["follow"],
                dx=float(po.get("dx", 0.0)),
                dy=float(po.get("dy", 0.0)),
                scale=float(po.get("scale", 1.0)),
                rot_deg=float(po.get("rot_deg", 0.0)),
                grid_n=24,
            )
            p_im = pinfo["rgba"].transform(
                (ss_size, ss_size), Image.Transform.MESH, pmesh, resample=Image.Resampling.BICUBIC
            )
            prop_warped_list.append((p_im, p_alpha))

    comp_ss = _composite_premul_layers(left_warped, right_warped, body_warped, prop_warped_list)
    frame_out = (
        comp_ss.resize((edge, edge), Image.Resampling.LANCZOS) if ss_size != edge else comp_ss
    )
    final_img = _apply_finish_466(
        frame_out,
        vignette_466=vignette_466,
        params=params,
        rig=rig,
        glow_color=finish["glow_color"],
        glow_intensity=finish["glow_intensity"],
        chin_lift=finish["chin_lift"],
        eye_twinkle=finish["eye_twinkle"],
        sparkles=finish["sparkles"],
        extra_add_np=finish["extra_add_np"],
    )
    final_img.save(Path(out_path_str), format="PNG", compress_level=3)

    arr = np.asarray(final_img, dtype=np.uint8)
    nz = arr.max(axis=2) > 8
    ys, xs = np.where(nz)
    if len(ys) == 0:
        return out_path_str, edge, 0, 0.0
    half = edge * 0.5
    max_r = float(np.hypot((xs - half) / half, (ys - half) / half).max())
    return out_path_str, int(ys.min()), int(ys.max()), max_r


def export_greenscreen_sheet(
    cfg_path: Path, out_path: Path, edge: int = 466, ss_factor: int = 2
) -> None:
    """将实际进入渲染器的头身层与带根部内延的左右星羽层铺到纯绿幕 #00FF00 导出终检长图。"""
    rig = load_char_rig(cfg_path)
    ss_size = edge * ss_factor
    black_lut = _build_black_level_lut()
    vignette_ss = _make_circular_vignette_np(ss_size, r_inner=0.955, r_outer=0.992)
    master_ss = _prepare_anchor_ss(
        _find_anchor_file(rig.src_dir, "master"), rig, ss_size, black_lut, vignette_ss
    )
    head_clean_ss = _prepare_anchor_ss(
        rig.src_dir / rig.clean_base_file, rig, ss_size, black_lut, vignette_ss
    )
    wset = _extract_clean_split_layers(master_ss, head_clean_ss, rig)
    body_rgba = _build_body_rgba_from_expr(master_ss, wset)

    # 额外合成一帧大角度甩摆（右星羽 +22° 高扬、左星羽 -12°），验证根部零黑缝！
    p_test = WarpParams(
        head_tilt_deg=7.5,
        left_wing_deg=-12.0,
        right_wing_deg=22.0,
        right_wing_whip_deg=9.0,
        right_wing_fan=7.0,
    )
    b_w = body_rgba.transform(
        (ss_size, ss_size),
        Image.Transform.MESH,
        _build_body_head_mesh(ss_size, p_test, rig, 44),
        resample=Image.Resampling.BICUBIC,
    )
    l_w = wset["left_rgba"].transform(
        (ss_size, ss_size),
        Image.Transform.MESH,
        _build_wing_mesh(ss_size, p_test, rig, side="left", grid_n=32),
        resample=Image.Resampling.BICUBIC,
    )
    r_w = wset["right_rgba"].transform(
        (ss_size, ss_size),
        Image.Transform.MESH,
        _build_wing_mesh(ss_size, p_test, rig, side="right", grid_n=32),
        resample=Image.Resampling.BICUBIC,
    )
    comp_test = _composite_premul_layers(l_w, r_w, b_w)
    comp_a = np.clip((np.asarray(comp_test, dtype=np.float32).max(axis=2) - 5.0) / 18.0, 0.0, 1.0)

    def _to_green_tile(rgba_im: Image.Image, cell: int) -> Image.Image:
        arr = np.asarray(rgba_im.resize((cell, cell), Image.Resampling.LANCZOS), dtype=np.float32)
        a = arr[:, :, 3:4] / 255.0
        # 预乘 RGB 直接叠加 (1 - a) * 纯绿
        out = arr[:, :, :3] + np.array([0.0, 255.0, 0.0], dtype=np.float32) * (1.0 - a)
        return Image.fromarray(np.clip(np.round(out), 0, 255).astype(np.uint8), mode="RGB")

    cell = 384
    sheet = Image.new("RGB", (cell * 4, cell), (16, 18, 22))
    draw = ImageDraw.Draw(sheet)
    tiles = [
        ("1. body_clean (front)", _to_green_tile(body_rgba, cell)),
        ("2. left_gill (+22px root)", _to_green_tile(wset["left_rgba"], cell)),
        ("3. right_gill (+22px root)", _to_green_tile(wset["right_rgba"], cell)),
        (
            "4. pose_test (+22deg swing)",
            Image.fromarray(
                np.clip(
                    np.asarray(
                        comp_test.resize((cell, cell), Image.Resampling.LANCZOS), dtype=np.float32
                    )
                    * (
                        np.asarray(
                            Image.fromarray((comp_a * 255).astype(np.uint8)).resize((cell, cell)),
                            dtype=np.float32,
                        )
                        / 255.0
                    )[:, :, None]
                    + np.array([0.0, 255.0, 0.0], dtype=np.float32)
                    * (
                        1.0
                        - (
                            np.asarray(
                                Image.fromarray((comp_a * 255).astype(np.uint8)).resize(
                                    (cell, cell)
                                ),
                                dtype=np.float32,
                            )
                            / 255.0
                        )[:, :, None]
                    ),
                    0,
                    255,
                ).astype(np.uint8),
                mode="RGB",
            ),
        ),
    ]
    for i, (lbl, tile) in enumerate(tiles):
        ox = i * cell
        sheet.paste(tile, (ox, 0))
        draw.rectangle((ox + 6, 6, ox + 220, 26), fill=(0, 0, 0))
        draw.text((ox + 12, 10), lbl, fill=(255, 255, 255))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path)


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
    """逐像素硬核验各动作首尾帧与 idle 中位基准帧严格 0 像素误差。"""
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
    cfg_path: Path,
    out_dir: Path,
    *,
    edge: int = 466,
    ss_factor: int = 2,
    grid_n: int = 44,
    workers: int | None = None,
    preview_sheet: Path | None = None,
    greenscreen_out: Path | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    rig = load_char_rig(cfg_path)
    clip_specs = rig.clip_specs

    if greenscreen_out is not None:
        export_greenscreen_sheet(cfg_path, greenscreen_out, edge=edge, ss_factor=ss_factor)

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
    global_min_y = edge
    global_max_y = 0
    global_max_r = 0.0

    if max_workers == 1:
        _init_worker(str(cfg_path), edge, ss_factor, grid_n)
        for t in tasks:
            _, y0, y1, mr = _render_single_task(t)
            global_min_y = min(global_min_y, y0)
            global_max_y = max(global_max_y, y1)
            global_max_r = max(global_max_r, mr)
    else:
        with ProcessPoolExecutor(
            max_workers=max_workers,
            initializer=_init_worker,
            initargs=(str(cfg_path), edge, ss_factor, grid_n),
        ) as ex:
            for _, y0, y1, mr in ex.map(_render_single_task, tasks, chunksize=4):
                global_min_y = min(global_min_y, y0)
                global_max_y = max(global_max_y, y1)
                global_max_r = max(global_max_r, mr)

    clips_meta_payload: dict[str, Any] = {
        "pack_id": rig.pack_id,
        "active_y_bounds": [global_min_y, global_max_y],
        "max_norm_radius": round(global_max_r, 4),
        "clips": {},
    }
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
        "pack_id": rig.pack_id,
        "edge": edge,
        "ss_factor": ss_factor,
        "grid_n": grid_n,
        "workers": max_workers,
        "total_frames": len(tasks),
        "elapsed_sec": round(elapsed, 2),
        "active_y_bounds": [global_min_y, global_max_y],
        "max_norm_radius": round(global_max_r, 4),
        "neutral_anchor_max_diff": anchor_diffs,
        "greenscreen_audit": str(greenscreen_out) if greenscreen_out else None,
        "preview_sheet": sheet_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BotBod 通用声明式 466x466 原生 60 FPS 分层骨骼 + 轮廓对齐渲染器"
    )
    parser.add_argument(
        "--char-config", type=Path, required=True, help="角色声明式配置 char.json 路径"
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="输出 PNG 序列帧根目录")
    parser.add_argument("--edge", type=int, default=466, help="输出边长（默认 466）")
    parser.add_argument("--ss-factor", type=int, default=2, help="超采样倍率（默认 2，即 932P）")
    parser.add_argument("--grid-n", type=int, default=44, help="头身弹性网格密度（默认 44x44）")
    parser.add_argument("--workers", type=int, default=0, help="并发进程数（0 表示自动用满 CPU）")
    parser.add_argument(
        "--preview-sheet", type=Path, default=None, help="7 态三段式连拍检视长图路径"
    )
    parser.add_argument(
        "--export-greenscreen", type=Path, default=None, help="导出纯绿幕拆件与大甩摆实测长图"
    )
    args = parser.parse_args(argv)

    rep = render_all_60fps(
        args.char_config,
        args.out_dir,
        edge=args.edge,
        ss_factor=args.ss_factor,
        grid_n=args.grid_n,
        workers=args.workers or None,
        preview_sheet=args.preview_sheet,
        greenscreen_out=args.export_greenscreen,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
