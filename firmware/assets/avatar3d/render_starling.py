#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 方向 2 皮克斯微绒生命体 Starling 超清 6 态动画渲染合成管线。

基于获批的 1024x1024 方向 2 定妆母版及像素锁齐的微表情锚点集，通过：
  1. 圆形 AMOLED 安全区构图归一与黑电平净化（四周绝对纯黑、耳尖零裁切）；
  2. 解剖学羽化分区遮罩驱动电影级微表情（3 阶真睫毛自然眨眼、温柔微笑呼吸波动、
     倾听翘耳微颤、凝眸左右思索、3 态真实说话口型、高危审批琥珀金护主、弯月笑眼欢呼）；
  3. 20x20 密集双三次物理弹性网格形变（呼吸胸廓起伏、头部轻盈微歪与点头、
     二阶相位滞后垂耳轻摆、头顶奶油卷毛微颤）；
  4. 物理级星核呼吸辉光、琥珀金几何星盾动态流转、细腻星尘微粒与保边微绒毛锐化；

导出 480x480 电影级 6 态无损 PNG 帧序列，供 pack_mav.py 封装为微雪 1.75C 原生
320x320 点对点超清 MAVPK02 动画包、480x480 高清 MP4、循环 GIF 与 6 态圆屏总览图。
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
ASSETS_DIR = AVATAR3D_DIR.parent
DEFAULT_SRC_DIR = ASSETS_DIR / "src" / "starling"

# 6 态剪辑帧数规划（16 fps，总计 164 帧 / 10.25 秒，精准契合双包内置 < 4 MiB 闪存预算）
# 说明：与 pack_mav.py 代表关键帧索引对齐，确保 3x2 总览图每格均展示最动人巅峰表情
CLIP_SPECS: tuple[tuple[str, int, bool], ...] = (
    ("idle", 32, True),
    ("waking", 24, True),
    ("working", 28, True),
    ("making_something", 28, True),
    ("waiting_for_subagents", 28, True),
    ("milestone_level_up", 24, False),
)

# 原始 1024x1024 母版缩放进 480x480 圆形安全区的统一比例与垂直微调
CONTENT_SCALE = 0.875
CONTENT_OFFSET_Y = 0.014

# 归一化后（映射到 480x480 画布）的精确解剖学基准坐标
STAR_CENTER = (0.497, 0.5 + (0.800 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y)
LEFT_EYE_C = (
    0.5 + (0.352 - 0.5) * CONTENT_SCALE,
    0.5 + (0.426 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y,
)
RIGHT_EYE_C = (
    0.5 + (0.647 - 0.5) * CONTENT_SCALE,
    0.5 + (0.429 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y,
)
NECK_PIVOT = (0.500, 0.5 + (0.675 - 0.5) * CONTENT_SCALE + CONTENT_OFFSET_Y)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 == edge0:
        return 0.0 if x < edge0 else 1.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _build_black_level_lut() -> list[int]:
    """清理 JPEG 黑底极微弱暗噪（<=6 归零，7..18 平滑过渡），保留最细逆光绒毛。"""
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
    size: int, r_inner: float = 0.885, r_outer: float = 0.945
) -> Image.Image:
    """生成圆形 AMOLED 纯黑安全区羽化遮罩，保障 r >= 0.95 严格零亮度且绒毛自然渐隐。"""
    mask = Image.new("L", (size, size), 0)
    px = mask.load()
    cx = (size - 1) * 0.5
    cy = (size - 1) * 0.5
    inv_r = 1.0 / (size * 0.5)
    for y in range(size):
        ny = (y - cy) * inv_r
        # 底部胸绒温柔收边，避免与圆底生硬切断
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
    """根据归一化中心与半轴 (cx, cy, rx, ry) 构造柔和羽化局部遮罩。"""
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
    radius = max(1.0, size * blur_ratio)
    return m.filter(ImageFilter.GaussianBlur(radius=radius))


def _make_radial_glow(
    size: int,
    center: tuple[float, float],
    radius_norm: float,
    color: tuple[int, int, int],
    intensity: float,
    power: float = 2.0,
) -> Image.Image:
    """生成用于柔光叠加的高精径向光晕图层。"""
    layer = Image.new("RGB", (size, size), (0, 0, 0))
    if intensity <= 0.001:
        return layer
    px = layer.load()
    cx = center[0] * size
    cy = center[1] * size
    rad_px = max(1.0, radius_norm * size)
    x0 = max(0, int(cx - rad_px) - 1)
    x1 = min(size - 1, int(cx + rad_px) + 1)
    y0 = max(0, int(cy - rad_px) - 1)
    y1 = min(size - 1, int(cy + rad_px) + 1)
    inv_r2 = 1.0 / (rad_px * rad_px)
    cr, cg, cb = color
    for y in range(y0, y1 + 1):
        dy = y - cy
        dy2 = dy * dy
        for x in range(x0, x1 + 1):
            dx = x - cx
            d2 = (dx * dx + dy2) * inv_r2
            if d2 >= 1.0:
                continue
            falloff = ((1.0 - math.sqrt(d2)) ** power) * intensity
            px[x, y] = (
                min(255, int(cr * falloff)),
                min(255, int(cg * falloff)),
                min(255, int(cb * falloff)),
            )
    return layer


def _prepare_anchor(
    path: Path, size: int, black_lut: list[int], vignette: Image.Image
) -> Image.Image:
    """将 1024x1024 超清原图统一缩放至圆形安全区画布并净化纯黑底。"""
    with Image.open(path) as raw:
        rgb = raw.convert("RGB")
    lut_rgb = black_lut * 3
    cleaned = rgb.point(lut_rgb)

    scaled_edge = int(round(size * CONTENT_SCALE))
    resized = cleaned.resize((scaled_edge, scaled_edge), Image.Resampling.LANCZOS)

    canvas = Image.new("RGB", (size, size), (0, 0, 0))
    ox = (size - scaled_edge) // 2
    oy = (size - scaled_edge) // 2 + int(round(size * CONTENT_OFFSET_Y))
    canvas.paste(resized, (ox, oy))
    return Image.composite(canvas, Image.new("RGB", (size, size), (0, 0, 0)), vignette)


def _blend_masked(
    base: Image.Image, target: Image.Image, mask: Image.Image, weight: float
) -> Image.Image:
    """按权重将目标图通过羽化遮罩精准融合到基准图。"""
    w = _clamp01(weight)
    if w <= 0.001:
        return base
    if w >= 0.999:
        return Image.composite(target, base, mask)
    scaled_mask = mask.point(lambda p: int(round(p * w)))
    return Image.composite(target, base, scaled_mask)


def _warp_starling(
    img: Image.Image,
    *,
    bob_y: float = 0.0,
    breath: float = 0.0,
    head_tilt_deg: float = 0.0,
    head_nod_y: float = 0.0,
    left_ear_sway: float = 0.0,
    right_ear_sway: float = 0.0,
    curl_sway: float = 0.0,
    pendant_lift: float = 0.0,
    grid_n: int = 20,
) -> Image.Image:
    """基于 20x20 连续弹性网格与双三次重采样，驱动呼吸、歪头、二阶垂耳轻摆与卷毛微颤。"""
    if (
        abs(bob_y) < 1e-4
        and abs(breath) < 1e-4
        and abs(head_tilt_deg) < 1e-4
        and abs(head_nod_y) < 1e-4
        and abs(left_ear_sway) < 1e-4
        and abs(right_ear_sway) < 1e-4
        and abs(curl_sway) < 1e-4
        and abs(pendant_lift) < 1e-4
    ):
        return img

    w, h = img.size
    rad = math.radians(head_tilt_deg)
    cos_a = math.cos(-rad)
    sin_a = math.sin(-rad)
    piv_x, piv_y = NECK_PIVOT

    def map_dst_to_src(u: float, v: float) -> tuple[float, float]:
        # 1. 整体轻盈悬浮与呼吸弹性
        su = u - breath * 0.010 * (u - 0.5)
        sv = v - bob_y - breath * 0.014 * (0.76 - v)

        # 2. 头部柔和歪头与点头（围绕颈部枢轴平滑衰减至胸肩，避免生硬切边）
        w_head = 1.0 - _smoothstep(0.56, 0.74, v)
        if w_head > 0.0 and (abs(head_tilt_deg) > 1e-4 or abs(head_nod_y) > 1e-4):
            dx = su - piv_x
            dy = sv - piv_y
            rx = dx * cos_a - dy * sin_a + piv_x
            ry = dx * sin_a + dy * cos_a + piv_y - head_nod_y
            su = su + (rx - su) * w_head
            sv = sv + (ry - sv) * w_head

        # 3. 左冰青垂耳柔性延迟摆动
        if abs(left_ear_sway) > 1e-4 and u < 0.34:
            wl = (
                (1.0 - _smoothstep(0.18, 0.33, u))
                * _smoothstep(0.24, 0.44, v)
                * (1.0 - _smoothstep(0.76, 0.90, v))
            )
            if wl > 0.0:
                tip_gain = _smoothstep(0.30, 0.72, v)
                su -= left_ear_sway * (0.012 + 0.022 * tip_gain) * wl
                sv += abs(left_ear_sway) * 0.008 * tip_gain * wl

        # 4. 右冰青垂耳柔性延迟摆动
        if abs(right_ear_sway) > 1e-4 and u > 0.66:
            wr = (
                _smoothstep(0.67, 0.82, u)
                * _smoothstep(0.16, 0.40, v)
                * (1.0 - _smoothstep(0.76, 0.90, v))
            )
            if wr > 0.0:
                tip_gain = _smoothstep(0.26, 0.72, v)
                su += right_ear_sway * (0.012 + 0.022 * tip_gain) * wr
                sv += abs(right_ear_sway) * 0.008 * tip_gain * wr

        # 5. 头顶奶油卷毛弹性轻颤
        if abs(curl_sway) > 1e-4 and v < 0.32:
            wc = (1.0 - _smoothstep(0.20, 0.31, v)) * (1.0 - _smoothstep(0.12, 0.28, abs(u - 0.5)))
            if wc > 0.0:
                su -= curl_sway * 0.012 * wc

        # 6. 胸前双手捧星核轻柔起伏
        if abs(pendant_lift) > 1e-4 and v > 0.62:
            wp = _smoothstep(0.64, 0.76, v) * (1.0 - _smoothstep(0.14, 0.30, abs(u - 0.5)))
            if wp > 0.0:
                sv -= pendant_lift * wp

        return (su * w, sv * h)

    # 预计算 (grid_n+1) x (grid_n+1) 顶点映射
    pts: list[list[tuple[float, float]]] = []
    for iy in range(grid_n + 1):
        v = iy / float(grid_n)
        row: list[tuple[float, float]] = []
        for ix in range(grid_n + 1):
            u = ix / float(grid_n)
            row.append(map_dst_to_src(u, v))
        pts.append(row)

    mesh = []
    for iy in range(grid_n):
        y0 = int(round(iy * h / grid_n))
        y1 = int(round((iy + 1) * h / grid_n))
        for ix in range(grid_n):
            x0 = int(round(ix * w / grid_n))
            x1 = int(round((ix + 1) * w / grid_n))
            tl = pts[iy][ix]
            bl = pts[iy + 1][ix]
            br = pts[iy + 1][ix + 1]
            tr = pts[iy][ix + 1]
            # Pillow QUAD 顺序：左上、左下、右下、右上
            quad = (tl[0], tl[1], bl[0], bl[1], br[0], br[1], tr[0], tr[1])
            mesh.append(((x0, y0, x1, y1), quad))

    return img.transform((w, h), Image.Transform.MESH, mesh, resample=Image.Resampling.BICUBIC)


def _draw_sparkle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    arm: float,
    color: tuple[int, int, int],
) -> None:
    """绘制电影级细腻四芒微小星尘光点（克制精致，绝非粗大圆球）。"""
    if arm < 1.2:
        return
    r = max(1, int(round(arm)))
    core = max(1, int(round(arm * 0.28)))
    dim = (color[0] // 2, color[1] // 2, color[2] // 2)
    draw.line((cx - r, cy, cx + r, cy), fill=dim, width=1)
    draw.line((cx, cy - r, cx, cy + r), fill=dim, width=1)
    draw.ellipse((cx - core, cy - core, cx + core, cy + core), fill=color)


def _draw_amber_shield_overlay(size: int, phase: float, pulse: float) -> Image.Image:
    """为高危审批态生成精致极细的旋转呼吸琥珀金几何星光护盾微光层。"""
    layer = Image.new("RGB", (size, size), (0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cx = STAR_CENTER[0] * size
    cy = STAR_CENTER[1] * size
    base_r = size * (0.140 + 0.012 * pulse)
    rot = phase * math.pi * 2.0 / 3.0  # 3 倍对称星盾每循环无缝闭合

    c_main = (
        int(110 + 48 * pulse),
        int(76 + 34 * pulse),
        int(18 + 14 * pulse),
    )
    c_fine = (
        int(72 + 30 * pulse),
        int(48 + 22 * pulse),
        int(12 + 10 * pulse),
    )

    # 双层反旋精致六边形光学细丝
    for sign, scale, col in ((1.0, 1.0, c_main), (-1.0, 0.90, c_fine)):
        pts = []
        for k in range(6):
            ang = sign * rot + k * (math.pi / 3.0)
            pts.append((cx + math.cos(ang) * base_r * scale, cy + math.sin(ang) * base_r * scale))
        pts.append(pts[0])
        draw.line(pts, fill=col, width=1)

    # 外圈柔和琥珀金能量微环
    ring_r = base_r * 1.06
    draw.ellipse((cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r), outline=c_fine, width=1)
    return layer.filter(ImageFilter.GaussianBlur(radius=0.8))


def _apply_cinematic_finish(
    frame: Image.Image,
    *,
    vignette: Image.Image,
    glow_color: tuple[int, int, int],
    glow_intensity: float,
    chin_lift: float = 0.0,
    eye_twinkle: float = 0.0,
    sparkles: list[tuple[float, float, float, tuple[int, int, int]]] | None = None,
    extra_additive: Image.Image | None = None,
) -> Image.Image:
    """合成星核呼吸光、下巴暖光反照、眼眸泪膜轻闪、细腻星尘与微绒毛保边锐化。"""
    size = frame.size[0]
    add_layer = _make_radial_glow(
        size, STAR_CENTER, 0.19, glow_color, glow_intensity, power=2.3
    )
    if chin_lift > 0.005:
        chin_glow = _make_radial_glow(
            size,
            (STAR_CENTER[0], STAR_CENTER[1] - 0.115),
            0.16,
            glow_color,
            chin_lift,
            power=2.6,
        )
        add_layer = ImageChops.add(add_layer, chin_glow)

    if eye_twinkle > 0.005:
        for ex, ey in (
            (LEFT_EYE_C[0] - 0.018, LEFT_EYE_C[1] - 0.020),
            (RIGHT_EYE_C[0] - 0.018, RIGHT_EYE_C[1] - 0.020),
        ):
            tw = _make_radial_glow(size, (ex, ey), 0.028, (215, 244, 255), eye_twinkle, power=2.8)
            add_layer = ImageChops.add(add_layer, tw)

    if sparkles:
        sp_layer = Image.new("RGB", (size, size), (0, 0, 0))
        sp_draw = ImageDraw.Draw(sp_layer)
        for sx, sy, arm, col in sparkles:
            # 严控所有微粒位于圆形安全区 r <= 0.87 内
            if math.hypot((sx - 0.5) * 2.0, (sy - 0.5) * 2.0) <= 0.87:
                _draw_sparkle(sp_draw, sx * size, sy * size, arm, col)
        sp_soft = sp_layer.filter(ImageFilter.GaussianBlur(radius=0.6))
        add_layer = ImageChops.add(add_layer, ImageChops.add(sp_layer, sp_soft))

    if extra_additive is not None:
        add_layer = ImageChops.add(add_layer, extra_additive)

    out = ImageChops.screen(frame, add_layer)
    # 轻微保边锐化，保障 320x320 点对点屏每根绒毛、睫毛与星核金属棱面刀锋清晰
    out = out.filter(ImageFilter.UnsharpMask(radius=0.8, percent=42, threshold=2))
    # 末道圆形纯黑门控，确保任意动态光晕绝不溢出到 r >= 0.95 禁区
    return Image.composite(out, Image.new("RGB", (size, size), (0, 0, 0)), vignette)


def _render_clip_frames(
    clip_name: str,
    n_frames: int,
    anchors: dict[str, Image.Image],
    masks: dict[str, Image.Image],
    vignette: Image.Image,
    out_dir: Path,
) -> list[Path]:
    """按状态逐帧渲染高清 PNG 序列。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("frame_*.png"):
        old.unlink()

    written: list[Path] = []
    size = vignette.size[0]
    master = anchors["master"]
    smile_deep = anchors["smile_deep"]
    blink_half = anchors["blink_half"]
    blink = anchors["blink"]
    waking = anchors["waking"]
    work_l = anchors["working_left"]
    work_r = anchors["working_right"]
    speak_oh = anchors["speak_oh"]
    speak_ah = anchors["speak_ah"]
    approval = anchors["approval"]
    celebrate = anchors["celebrate"]

    for idx in range(n_frames):
        # 严格周期相位 u ∈ [0, 1)，保证首尾帧闭环零跳变
        u = idx / float(n_frames)
        tau = 2.0 * math.pi * u
        breath_pos = 0.5 - 0.5 * math.cos(tau)

        sparkles: list[tuple[float, float, float, tuple[int, int, int]]] = []
        extra_add: Image.Image | None = None

        if clip_name == "idle":
            # 温柔治愈微笑呼吸（第 8 帧达到最灿烂温柔微笑峰值，第 19..23 帧真睫毛自然眨眼）
            smile_w = 0.5 - 0.5 * math.cos(tau)
            img = _blend_masked(master, smile_deep, masks["face_lower"], smile_w * 0.85)
            img = _blend_masked(img, smile_deep, masks["eyes"], smile_w * 0.35)
            img = _blend_masked(img, smile_deep, masks["pendant"], smile_w * 0.65)

            # 3 阶段真皮克斯眼睑自然眨眼（帧 19: 半闭, 20-21: 全闭, 22: 半闭）
            if idx in (19, 22):
                img = _blend_masked(img, blink_half, masks["eyes"], 1.0)
            elif idx in (20, 21):
                img = _blend_masked(img, blink, masks["eyes"], 1.0)

            img = _warp_starling(
                img,
                bob_y=0.007 * math.sin(tau),
                breath=0.85 * math.sin(tau),
                head_tilt_deg=1.6 * math.sin(tau - 0.35),
                head_nod_y=0.004 * math.sin(tau),
                left_ear_sway=0.65 * math.sin(tau - 0.85),
                right_ear_sway=0.65 * math.sin(tau - 0.85),
                curl_sway=0.65 * math.sin(tau - 0.65),
                pendant_lift=0.005 * math.sin(tau),
            )
            # 耳内星尘柔和呼吸明灭
            ear_sp = 0.5 + 0.5 * math.sin(tau * 2.0)
            sparkles.extend(
                [
                    (0.155, 0.675, 2.2 * (0.4 + 0.6 * ear_sp), (175, 232, 255)),
                    (0.845, 0.665, 2.4 * (0.4 + 0.6 * (1.0 - ear_sp)), (175, 232, 255)),
                ]
            )
            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(165, 238, 255),
                glow_intensity=0.14 + 0.16 * breath_pos,
                chin_lift=0.05 + 0.08 * breath_pos,
                eye_twinkle=0.0 if idx in (19, 20, 21, 22) else (0.10 + 0.10 * breath_pos),
                sparkles=sparkles,
            )

        elif clip_name == "waking":
            # 唤醒倾听：以锐利的单张高翘右耳母图 waking 为基准（绝不叠影不同耳位锚点防双耳鬼影），
            # 通过面部微微笑意呼吸与连续弹性网格驱动右耳灵动翘颤，伴随冰青声波脉冲与轻巧眨眼
            smile_w = 0.5 - 0.5 * math.cos(tau)
            img = _blend_masked(waking, smile_deep, masks["face_lower"], smile_w * 0.45)
            # 轻巧警觉眨眼（帧 18..20，避开第 14 帧代表关键帧）
            if idx in (18, 20):
                img = _blend_masked(img, blink_half, masks["eyes"], 1.0)
            elif idx == 19:
                img = _blend_masked(img, blink, masks["eyes"], 1.0)

            pulse = 0.5 + 0.5 * math.sin(tau * 2.0 - 0.5)
            img = _warp_starling(
                img,
                bob_y=0.008 * math.sin(tau),
                breath=0.72 * math.sin(tau * 2.0),
                head_tilt_deg=2.8 + 1.3 * math.sin(tau - 0.5),
                head_nod_y=0.004 * math.sin(tau),
                left_ear_sway=0.50 * math.sin(tau - 0.6),
                right_ear_sway=1.25 * math.sin(tau * 2.0 - 0.35),
                curl_sway=0.75 * math.sin(tau - 0.5),
                pendant_lift=0.006 * pulse,
            )
            # 倾听态清澈冰青声波星光脉冲环
            ring_layer = Image.new("RGB", (size, size), (0, 0, 0))
            rdraw = ImageDraw.Draw(ring_layer)
            rp = (u * 2.0) % 1.0
            rr = size * (0.095 + 0.095 * rp)
            fade = (1.0 - rp) * (0.4 + 0.6 * math.sin(rp * math.pi))
            rc = (int(55 * fade), int(155 * fade), int(195 * fade))
            cx, cy = STAR_CENTER[0] * size, STAR_CENTER[1] * size
            rdraw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=rc, width=2)
            extra_add = ring_layer.filter(ImageFilter.GaussianBlur(radius=1.5))

            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(96, 238, 255),
                glow_intensity=0.22 + 0.22 * pulse,
                chin_lift=0.08 + 0.11 * pulse,
                eye_twinkle=0.0 if idx in (18, 19, 20) else (0.14 + 0.12 * pulse),
                extra_additive=extra_add,
            )

        elif clip_name == "working":
            # 云端思考：凝眸左上思索 <-> 右上思索柔和切换（第 20 帧位于紫青星云核右凝眸峰值）
            # 两次转眸均严格在全闭眼睑（blink）掩护下切换瞳孔方向，彻底消灭双瞳透明重影：
            # 0..10 纯左眸, 11 左眸半闭, 12 全闭过渡色温, 13 右眸半睁,
            # 14..24 纯右眸, 25 右眸半闭, 26 全闭过渡色温, 27 左眸半睁（无缝衔接帧 0）
            if idx <= 10:
                img = work_l
            elif idx == 11:
                img = _blend_masked(work_l, blink_half, masks["eyes"], 1.0)
            elif idx == 12:
                img = Image.blend(work_l, work_r, 0.50)
                img = _blend_masked(img, blink, masks["eyes"], 1.0)
            elif idx == 13:
                img = _blend_masked(work_r, blink_half, masks["eyes"], 1.0)
            elif idx <= 24:
                img = work_r
            elif idx == 25:
                img = _blend_masked(work_r, blink_half, masks["eyes"], 1.0)
            elif idx == 26:
                img = Image.blend(work_r, work_l, 0.50)
                img = _blend_masked(img, blink, masks["eyes"], 1.0)
            else:
                img = _blend_masked(work_l, blink_half, masks["eyes"], 1.0)

            swirl = 0.5 + 0.5 * math.sin(tau * 2.0)
            gaze_dir = -1.0 if idx <= 11 else (1.0 if idx <= 25 else -0.5)
            img = _warp_starling(
                img,
                bob_y=0.008 * math.sin(tau),
                breath=0.70 * math.sin(tau),
                head_tilt_deg=2.2 * math.sin(tau - 1.1) + 0.5 * gaze_dir,
                head_nod_y=0.004 * math.cos(tau),
                left_ear_sway=0.70 * math.sin(tau - 0.9),
                right_ear_sway=-0.70 * math.sin(tau - 0.9),
                curl_sway=0.75 * math.sin(tau - 0.7),
                pendant_lift=0.005 * swirl,
            )
            # 思考态细腻星尘绕星核缓缓上升飘浮（严格周期闭环）
            for k in range(6):
                p = (u + k / 6.0) % 1.0
                ang = p * 2.0 * math.pi + k * 1.05
                rx = 0.08 + 0.09 * p
                sx = STAR_CENTER[0] + math.cos(ang) * rx
                sy = STAR_CENTER[1] - 0.03 - 0.14 * p + math.sin(ang) * 0.025
                alpha_p = math.sin(p * math.pi)
                col = (
                    int((145 + 65 * (k % 2)) * alpha_p),
                    int((215 - 30 * (k % 2)) * alpha_p),
                    int(255 * alpha_p),
                )
                sparkles.append((sx, sy, 2.8 * alpha_p, col))

            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(142, 198, 255),
                glow_intensity=0.22 + 0.20 * swirl,
                chin_lift=0.08 + 0.10 * swirl,
                eye_twinkle=0.0 if idx in (11, 12, 13, 25, 26, 27) else (0.12 + 0.08 * swirl),
                sparkles=sparkles,
            )

        elif clip_name == "making_something":
            # 温暖生动对话：单锚点主导的 3 态真实皮克斯说话口型（闭嘴微笑 / 小圆嘴 / 灿烂开口），
            # 绝不同时将 oh 与 ah 透明叠影糊嘴，确保每帧唇缘、酒窝与粉嫩小舌尖刀锋锐利；
            # 第 14 帧落在纯 speak_ah 灿烂开口微笑巅峰，首尾帧均为自然微笑闭嘴零跳变
            speech_states: tuple[str, ...] = (
                "closed",  # 0 微笑起势
                "oh",      # 1
                "ah",      # 2
                "ah",      # 3
                "oh",      # 4
                "oh",      # 5
                "ah",      # 6
                "ah",      # 7
                "oh",      # 8
                "closed",  # 9 轻停顿微笑
                "closed",  # 10
                "oh",      # 11
                "ah",      # 12
                "ah",      # 13
                "ah",      # 14 代表帧：灿烂温暖开口微笑露小舌尖与深酒窝
                "oh",      # 15
                "oh",      # 16
                "ah",      # 17
                "ah",      # 18
                "oh",      # 19
                "closed",  # 20 轻停顿微笑
                "oh",      # 21
                "ah",      # 22
                "ah",      # 23
                "oh",      # 24
                "closed",  # 25
                "closed",  # 26
                "closed",  # 27 无缝衔接第 0 帧
            )
            mouth_state = speech_states[idx % len(speech_states)]
            img = master
            if mouth_state == "oh":
                img = _blend_masked(img, speak_oh, masks["mouth_cheeks"], 1.0)
                energy = 0.60
            elif mouth_state == "ah":
                img = _blend_masked(img, speak_ah, masks["mouth_cheeks"], 1.0)
                energy = 1.00
            else:
                img = _blend_masked(img, smile_deep, masks["face_lower"], 0.45)
                energy = 0.15

            # 说话中穿插一次自然灵动眨眼（帧 21..23 独立于嘴部遮罩，零重影）
            if idx in (21, 23):
                img = _blend_masked(img, blink_half, masks["eyes"], 1.0)
            elif idx == 22:
                img = _blend_masked(img, blink, masks["eyes"], 1.0)

            img = _warp_starling(
                img,
                bob_y=0.008 * math.sin(tau * 2.0) + 0.004 * energy,
                breath=0.60 * math.sin(tau * 2.0) + 0.40 * energy,
                head_tilt_deg=2.4 * math.sin(tau),
                head_nod_y=-0.006 * energy + 0.004 * math.sin(tau * 2.0),
                left_ear_sway=0.90 * math.sin(tau * 2.0 - 0.5),
                right_ear_sway=0.90 * math.sin(tau * 2.0 - 0.5),
                curl_sway=0.85 * math.sin(tau * 2.0 - 0.4),
                pendant_lift=0.006 * energy,
            )
            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(188, 240, 232),
                glow_intensity=0.18 + 0.20 * energy,
                chin_lift=0.07 + 0.11 * energy,
                eye_twinkle=0.0 if idx in (21, 22, 23) else (0.12 + 0.10 * energy),
            )

        elif clip_name == "waiting_for_subagents":
            # 高危审批安全护主态：认真蹙眉守护神态 + 璀璨琥珀金五角星护盾动态脉冲流转
            pulse = 0.5 + 0.5 * math.sin(tau * 2.0 - 0.35)
            img = approval
            img = _warp_starling(
                img,
                bob_y=0.006 * math.sin(tau * 2.0),
                breath=0.70 * math.sin(tau * 2.0),
                head_tilt_deg=1.3 * math.sin(tau),
                head_nod_y=0.004 * pulse,
                left_ear_sway=0.45 * math.sin(tau * 2.0 - 0.5),
                right_ear_sway=-0.45 * math.sin(tau * 2.0 - 0.5),
                curl_sway=0.50 * math.sin(tau - 0.4),
                pendant_lift=0.008 * pulse,
            )
            extra_add = _draw_amber_shield_overlay(size, u, pulse)
            # 极细腻琥珀金警觉星辉粒子
            for k in range(4):
                ang = tau + k * (math.pi * 0.5)
                sx = STAR_CENTER[0] + math.cos(ang) * (0.145 + 0.015 * pulse)
                sy = STAR_CENTER[1] + math.sin(ang) * (0.145 + 0.015 * pulse)
                sparkles.append((sx, sy, 2.4 + 1.1 * pulse, (255, 206, 86)))

            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(255, 188, 64),
                glow_intensity=0.22 + 0.24 * pulse,
                chin_lift=0.10 + 0.12 * pulse,
                eye_twinkle=0.14 + 0.10 * pulse,
                sparkles=sparkles,
                extra_additive=extra_add,
            )

        elif clip_name == "milestone_level_up":
            # 欢呼庆祝单次剪辑（24 帧）：采用实体眼睑接力过渡
            # （master -> smile_deep -> blink_half+speak_ah -> celebrate 弯月笑眼巅峰
            #   -> blink+speak_oh -> blink_half+smile_deep -> smile_deep -> master），
            # 彻底消灭睁眼与闭眼之间的透明重影鬼眼！
            # 注意：第 17 帧仍在弯月笑眼灿烂绽放段，保障 3x2 总览图展示最治愈弯月大笑
            if idx == 0:
                img = master
                joy = 0.08
                hop = 0.0
            elif idx == 1:
                img = _blend_masked(master, smile_deep, masks["face_lower"], 0.90)
                img = _blend_masked(img, smile_deep, masks["eyes"], 0.45)
                joy = 0.28
                hop = -0.008
            elif idx == 2:
                # 先嘴部后眼部覆盖，确保实体半眯笑眼 + 开心张口起势，绝无眼白泄漏或双层瞳孔重影
                img = _blend_masked(smile_deep, speak_ah, masks["mouth_cheeks"], 0.95)
                img = _blend_masked(img, blink_half, masks["eyes"], 1.0)
                joy = 0.62
                hop = 0.008
            elif idx <= 17:
                # 欢呼巅峰保持段，带双连轻盈开心雀跃
                sub_t = (idx - 3) / 14.0
                img = celebrate
                joy = 0.85 + 0.15 * math.sin(sub_t * math.pi)
                hop = 0.022 * abs(math.sin(sub_t * 2.0 * math.pi)) + 0.006
            elif idx == 18:
                # 弯月笑眼柔和落回
                img = celebrate
                joy = 0.72
                hop = 0.009
            elif idx == 19:
                # 先嘴部收拢后完整闭眼覆盖，杜绝嘴部羽化边浸染下眼缘，衔接弯月笑眼零重影
                img = _blend_masked(smile_deep, speak_oh, masks["mouth_cheeks"], 0.85)
                img = _blend_masked(img, blink, masks["eyes"], 1.0)
                joy = 0.45
                hop = 0.003
            elif idx == 20:
                # 半睁亮晶晶笑眼 + 灿烂酒窝微笑
                img = _blend_masked(smile_deep, blink_half, masks["eyes"], 1.0)
                joy = 0.30
                hop = -0.002
            elif idx == 21:
                img = smile_deep
                joy = 0.18
                hop = 0.0
            elif idx == 22:
                img = _blend_masked(master, smile_deep, masks["face_lower"], 0.45)
                joy = 0.08
                hop = 0.0
            else:
                img = master
                joy = 0.0
                hop = 0.0

            img = _warp_starling(
                img,
                bob_y=hop,
                breath=0.85 * joy,
                head_tilt_deg=3.8 * math.sin(tau * 2.0) * joy,
                head_nod_y=0.008 * joy * math.sin(tau * 2.0),
                left_ear_sway=1.35 * joy * math.sin(tau * 2.0 - 0.35),
                right_ear_sway=1.35 * joy * math.sin(tau * 2.0 - 0.35),
                curl_sway=1.15 * joy * math.sin(tau * 2.0 - 0.25),
                pendant_lift=0.010 * joy,
            )
            # 欢呼态星核向四周绽放的暖金冰青星尘粒子
            if joy > 0.25:
                prog = _clamp01((idx - 2) / 17.0)
                for k in range(10):
                    ang = k * (2.0 * math.pi / 10.0) + 0.32
                    dist = 0.08 + 0.26 * ((prog + (k % 3) * 0.12) % 1.0)
                    sx = STAR_CENTER[0] + math.cos(ang) * dist
                    sy = STAR_CENTER[1] - 0.10 + math.sin(ang) * dist * 0.85
                    fade = math.sin(_clamp01(prog) * math.pi) * joy
                    col = (255, 224, 130) if k % 2 == 0 else (150, 242, 255)
                    tinted = (int(col[0] * fade), int(col[1] * fade), int(col[2] * fade))
                    sparkles.append((sx, sy, 3.6 * fade, tinted))

            img = _apply_cinematic_finish(
                img,
                vignette=vignette,
                glow_color=(215, 232, 168),
                glow_intensity=0.16 + 0.34 * joy,
                chin_lift=0.06 + 0.16 * joy,
                eye_twinkle=0.0,
                sparkles=sparkles,
            )
        else:
            raise ValueError(f"未知剪辑类型: {clip_name}")

        out_path = out_dir / f"frame_{idx:04d}.png"
        img.save(out_path, format="PNG", compress_level=4)
        written.append(out_path)

    return written


def render_all_clips(src_dir: Path, out_frames_dir: Path, edge: int = 480) -> dict[str, int]:
    """加载全部 12 张超清锚点并渲染 6 态 PNG 帧序列。"""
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
    missing = [name for name in required_names if not (src_dir / f"{name}.jpg").is_file()]
    if missing:
        raise FileNotFoundError(f"缺少 Starling 超清锚点原图: {missing}（目录: {src_dir}）")

    black_lut = _build_black_level_lut()
    vignette = _make_circular_vignette_mask(edge, r_inner=0.880, r_outer=0.945)

    anchors = {
        name: _prepare_anchor(src_dir / f"{name}.jpg", edge, black_lut, vignette)
        for name in required_names
    }

    # 构造精确解剖学羽化分区遮罩（确保静止微绒毛零闪烁、零重影）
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
                (STAR_CENTER[0], STAR_CENTER[1] - 0.025, 0.200, 0.195),
            ],
            blur_ratio=0.035,
        ),
    }

    summary: dict[str, int] = {}
    for clip_name, n_frames, _loop in CLIP_SPECS:
        frames = _render_clip_frames(
            clip_name, n_frames, anchors, masks, vignette, out_frames_dir / clip_name
        )
        summary[clip_name] = len(frames)
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="渲染方向 2 微绒生命体 Starling 6 态超清动画帧序列"
    )
    parser.add_argument(
        "--src-dir",
        type=Path,
        default=DEFAULT_SRC_DIR,
        help="包含 12 张 1024x1024 超清锚点原图的目录",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        required=True,
        help="输出 PNG 帧序列根目录（如 firmware/assets/build/starling_v1/frames）",
    )
    parser.add_argument(
        "--edge",
        type=int,
        default=480,
        help="输出高清母帧边长像素（默认 480，用于高清预览及 320x320 点对点固件包编码）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    summary = render_all_clips(args.src_dir, args.out_dir, edge=args.edge)
    total = sum(summary.values())
    print(f"Starling 6 态超清母帧渲染完成（{args.edge}x{args.edge}，共 {total} 帧）: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
