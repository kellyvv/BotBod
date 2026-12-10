#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 旗舰原创 3D 角色“胶囊灵体 Bod”V2 电影级精雕 Blender 无头渲染脚本。

本脚本面向 Blender 5.x，默认启用 Apple Silicon Metal 加速的 Cycles 光线追踪与 AgX 电影色彩
管理，全程序化构建工业级潮玩手办“胶囊灵体 Bod”V2：
  - 工业级结构细节：面罩拉丝钛灰金属双倒角边框、随状态呼吸的极细环形缝隙灯带、乳白微砂陶瓷
    腰部精密分模凹槽、背部微曲面特征线、胸口微凹发光核心灯、双折耳圆球阻尼转轴底座与内侧
    磨砂半透导光腔、悬浮小圆手拉丝手腕环与掌心磁浮发光点、机身下方克制环状能量悬浮影；
  - 双层光学玻璃面罩：内层深邃微凹暗曜石高密微点阵发光屏 + 外层真实菲涅尔弧面水晶玻璃罩；
  - 虚拟摄影棚多面柔光箱 + 真实自发光路径追踪反射（保持画面四角与边缘 100% 纯黑适配圆屏）；
  - 皮克斯级 6 态 296 帧灵魂微演技（5 个循环剪辑严格 C1 首尾无缝闭环，庆祝态单次起跳回落）：
      0: idle                  - 不对称歪头 + 眼球微环顾 + 偶尔快连眨两下眼 + 折耳滞后弹性微颤
      1: waking                - 轻快弹起凑近镜头 + 耳廓由根向尖扫光 + 眼神聚焦
      2: working               - 右手轻托下巴思考 + 眼球追随 3 颗半透明折射玻璃思考光球
      3: making_something      - 多级音节嘴型律动 + 双手交替比划 + 立体半透明青色声波环脉冲
      4: waiting_for_subagents - 侧身防御姿态 + 3D 琥珀金六边形科技网格全息盾牌与动态扫描光束
      5: milestone_level_up    - 蓄力压扁再弹跳拉长 + 双臂欢呼挥舞 + 8 颗多层立体切面钻石星芒

严禁依赖任何外部非开源模型或 GPL 编码器；全部几何、贴图与动画逻辑均为原创开源实现。
"""

from __future__ import annotations

import argparse
import math
import struct
import sys
import time
import zlib
from pathlib import Path

import bmesh
import bpy
from mathutils import Vector

# 六大标准剪辑规格（名称、总帧数、是否循环、默认关键帧索引）
CLIP_SPECS: tuple[tuple[str, int, bool, int], ...] = (
    ("idle", 60, True, 8),
    ("waking", 40, True, 14),
    ("working", 60, True, 20),
    ("making_something", 48, True, 14),
    ("waiting_for_subagents", 48, True, 16),
    ("milestone_level_up", 40, False, 17),
)


# ---------------- 纯 Python 零依赖 PNG 写入与基础数学工具 ----------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def save_rgba_png(path: Path, width: int, height: int, rgba: bytearray) -> None:
    """将 RGBA 8 位字节缓冲直接保存为标准 PNG 文件。"""
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(rgba[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=4)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge0 == edge1:
        return 0.0
    t = _clamp01((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    denom = vx * vx + vy * vy
    t = _clamp01((wx * vx + wy * vy) / denom) if denom > 1e-8 else 0.0
    dx = px - (ax + t * vx)
    dy = py - (ay + t * vy)
    return math.hypot(dx, dy)


def _pulse_window(phase: float, start: float, end: float) -> float:
    """在 [start, end] 区间内返回平滑起落的正弦平方脉冲，两端严格归零。"""
    if phase <= start or phase >= end:
        return 0.0
    u = (phase - start) / (end - start)
    return math.sin(math.pi * u) ** 2


def _eval_idle_gaze(phase: float) -> tuple[float, float]:
    """待机态自然微环顾视线轨迹（严格周期闭环，带短暂停顿感）。"""
    th = 2.0 * math.pi * phase
    gx = 0.068 * math.sin(th) + 0.028 * math.sin(2.0 * th - 0.5)
    gy = 0.022 * math.cos(th + 0.4) - 0.015 * math.cos(2.0 * th)
    return gx, gy


def _eval_working_gaze(phase: float) -> tuple[float, float]:
    """思考态视线在 3 颗漂浮玻璃思考光球间平滑来回追随（严格周期闭环）。"""
    # 三颗光球对应的视线焦点（右上低、右上中、右上高再回扫），用余弦插值保持自然停留
    targets = (
        (0.055, 0.055),
        (0.095, 0.092),
        (0.125, 0.118),
        (0.085, 0.082),
    )
    seg = phase * len(targets)
    idx0 = int(seg) % len(targets)
    idx1 = (idx0 + 1) % len(targets)
    frac = seg - math.floor(seg)
    # 视线先停顿凝视，再快速灵动扫向下一颗球
    blend = _smoothstep(0.45, 0.88, frac)
    x0, y0 = targets[idx0]
    x1, y1 = targets[idx1]
    return x0 + (x1 - x0) * blend, y0 + (y1 - y0) * blend


def _eval_speech_syllable(phase: float) -> tuple[float, float]:
    """播报态多级节奏语音音节函数，返回（张口高度，口型宽展度），严格周期闭环。"""
    th = 2.0 * math.pi * phase
    # 组合 3/5/7 次谐波形成抑扬顿挫的自然说话韵律，而非单调正弦
    raw = 0.50 + 0.28 * math.sin(3.0 * th) + 0.16 * math.sin(5.0 * th + 0.7) + 0.10 * math.cos(
        7.0 * th - 0.4
    )
    open_amt = _clamp01(raw)
    # 宽窄随不同音节微调，让圆嘴/扁嘴交替更生动
    spread = 0.50 + 0.50 * math.sin(4.0 * th + 0.9)
    return open_amt, spread


# ---------------- V2 高精细微点阵 LED 表情与六边形全息盾牌纹理生成器 ----------------


def render_face_led_texture(
    path: Path,
    clip_name: str,
    phase: float,
    width: int = 512,
    height: int = 384,
) -> None:
    """生成内层深邃暗曜石高密微点阵 LED 发光表情贴图（52x38 物理点阵像素）。"""
    cols, rows = 52, 38
    grid_r = [0.0] * (cols * rows)
    grid_g = [0.0] * (cols * rows)
    grid_b = [0.0] * (cols * rows)

    is_alert = clip_name == "waiting_for_subagents"
    if is_alert:
        main_col = (1.00, 0.66, 0.08)
        hi_col = (1.00, 0.92, 0.52)
        blush_col = (1.00, 0.36, 0.08)
        bg_glow = (0.095, 0.046, 0.005)
    else:
        main_col = (0.14, 0.90, 1.00)
        hi_col = (0.82, 0.99, 1.00)
        blush_col = (1.00, 0.34, 0.42)
        bg_glow = (0.008, 0.055, 0.082)

    mouth_col = (1.00, 0.30, 0.38)
    th = 2.0 * math.pi * phase
    s1 = math.sin(th)
    s2 = math.sin(2.0 * th)

    # 待机态偶尔连续快眨两下眼（第 1 眨 [0.27, 0.35]，第 2 眨 [0.37, 0.45]）
    blink = 0.0
    if clip_name == "idle":
        blink = max(_pulse_window(phase, 0.27, 0.35), _pulse_window(phase, 0.37, 0.45))

    look_x, look_y = 0.0, 0.0
    if clip_name == "idle":
        look_x, look_y = _eval_idle_gaze(phase)
    elif clip_name == "waking":
        # 唤醒时目光由略微游离瞬间聚焦锁定镜头中央
        focus_env = 0.025 * math.sin(th) * (1.0 - 0.5 * math.sin(2.0 * th))
        look_x = focus_env
        look_y = 0.02 + 0.015 * math.cos(2.0 * th)
    elif clip_name == "working":
        look_x, look_y = _eval_working_gaze(phase)

    talk_open, talk_spread = _eval_speech_syllable(phase) if clip_name == "making_something" else (
        0.0,
        0.0,
    )
    sparkle = 0.5 + 0.5 * math.sin(4.0 * th)

    for gy in range(rows):
        ny = 1.0 - 2.0 * (gy + 0.5) / rows
        for gx in range(cols):
            nx = 2.0 * (gx + 0.5) / cols - 1.0
            r_val, g_val, b_val = 0.0, 0.0, 0.0

            def add_col(col: tuple[float, float, float], weight: float) -> None:
                nonlocal r_val, g_val, b_val
                if weight <= 0.0:
                    return
                r_val += col[0] * weight
                g_val += col[1] * weight
                b_val += col[2] * weight

            # 极克制的内屏中心微光底噪，保持黑曜石屏深邃高对比度
            radial = math.hypot(nx * 0.90, (ny + 0.18) * 1.12)
            add_col(bg_glow, _clamp01(1.0 - radial * 0.96) * 0.56)

            if clip_name == "idle":
                # V2 灵动待机眼：温润圆润大眼带可移动高光瞳孔，连眨两下时柔和闭合成弯弧
                for sx in (-1.0, 1.0):
                    ex = nx - (sx * 0.36 + look_x)
                    ey = ny - (0.09 + look_y)
                    if blink > 0.52:
                        # 眨眼闭合瞬间呈现温柔弯弧细线
                        curve_y = 0.06 + 0.04 * math.cos(
                            max(-1.0, min(1.0, ex / 0.22)) * (math.pi * 0.5)
                        )
                        if abs(ex) <= 0.22:
                            d_line = abs(ny - curve_y)
                            w_line = _clamp01(1.0 - max(0.0, d_line - 0.022) / 0.045)
                            add_col(main_col, w_line * 1.15)
                            add_col(hi_col, _clamp01(1.0 - d_line / 0.032) * 0.52)
                    else:
                        # 眨眼过渡平滑压扁眼高
                        eye_h = 0.215 * (1.0 - 0.80 * blink)
                        eye_w = 0.182 * (1.0 + 0.10 * blink)
                        d_eye = math.hypot(ex / eye_w, ey / max(0.04, eye_h))
                        # 底部微微扬起的“含笑下眼睑”切弧，既有灵动眼球环顾又有亲切笑意
                        smile_cut = -0.105 * (1.0 - 0.6 * blink) - 0.045 * math.cos(
                            max(-1.0, min(1.0, ex / eye_w)) * (math.pi * 0.5)
                        )
                        if ey >= smile_cut:
                            w_eye = 1.0 - _smoothstep(0.76, 1.03, d_eye)
                            # 上沿高光微强化
                            add_col(main_col, w_eye * 1.16)
                            # 主高光星点与次微高光（随视线自然微移，营造通透灵眸感）
                            hd1 = math.hypot((ex + 0.052) / 0.052, (ey - 0.068) / 0.058)
                            hd2 = math.hypot((ex - 0.058) / 0.028, (ey + 0.025) / 0.032)
                            add_col(hi_col, (1.0 - _smoothstep(0.38, 1.0, hd1)) * 0.85 * w_eye)
                            add_col(hi_col, (1.0 - _smoothstep(0.35, 1.0, hd2)) * 0.48 * w_eye)

                # 温暖小微笑弧嘴 ◡
                mx_off = nx - look_x * 0.35
                if abs(mx_off) <= 0.165:
                    my = -0.21 - 0.088 * math.cos(mx_off / 0.165 * (math.pi * 0.5))
                    d = abs(ny - my)
                    w = _clamp01(1.0 - max(0.0, d - 0.024) / 0.048)
                    add_col(main_col, w * 1.05)

                # 柔和呼吸珊瑚粉腮红
                for sx in (-1.0, 1.0):
                    bd = math.hypot((nx - sx * 0.59) / 0.17, (ny + 0.14) / 0.085)
                    bw = (1.0 - _smoothstep(0.15, 1.05, bd)) * (0.72 + 0.12 * s1)
                    add_col(blush_col, bw)

            elif clip_name == "waking":
                # 唤醒专注大圆亮眼：微微放大聚焦 + 灵动双高光 + 极轻微专注亮环
                focus_pulse = 1.04 + 0.06 * math.sin(th)
                for sx in (-1.0, 1.0):
                    ex = nx - (sx * 0.35 + look_x)
                    ey = ny - (0.06 + look_y)
                    d = math.hypot(ex / (0.195 * focus_pulse), ey / (0.235 * focus_pulse))
                    w = 1.0 - _smoothstep(0.75, 1.03, d)
                    add_col(main_col, w * 1.20)
                    hd1 = math.hypot((ex + 0.058) / 0.062, (ey - 0.078) / 0.072)
                    hd2 = math.hypot((ex - 0.055) / 0.032, (ey + 0.045) / 0.035)
                    add_col(hi_col, (1.0 - _smoothstep(0.40, 1.0, hd1)) * 0.90 * w)
                    add_col(hi_col, (1.0 - _smoothstep(0.35, 1.0, hd2)) * 0.52 * w)

                if abs(nx) <= 0.13:
                    my = -0.27 - 0.045 * math.cos(nx / 0.13 * (math.pi * 0.5))
                    d = abs(ny - my)
                    add_col(main_col, _clamp01(1.0 - max(0.0, d - 0.022) / 0.045) * 0.85)

                for sx in (-1.0, 1.0):
                    bd = math.hypot((nx - sx * 0.58) / 0.15, (ny + 0.14) / 0.075)
                    add_col(blush_col, (1.0 - _smoothstep(0.2, 1.05, bd)) * 0.50)

            elif clip_name == "working":
                # 云端思考态：左眼微眯专注、右眼睁大，双瞳精准追随右上 3 颗玻璃思考球
                for sx in (-1.0, 1.0):
                    ex = nx - (sx * 0.34 + look_x)
                    ey = ny - (0.05 + look_y)
                    w_scale = 1.08 if sx > 0 else 0.95
                    h_scale = 1.06 if sx > 0 else 0.86
                    d = math.hypot(ex / (0.17 * w_scale), ey / (0.205 * h_scale))
                    w = 1.0 - _smoothstep(0.75, 1.03, d)
                    add_col(main_col, w * 1.15)
                    # 高光朝向光球方向微微偏移
                    hd = math.hypot((ex - 0.042) / 0.055, (ey - 0.068) / 0.062)
                    add_col(hi_col, (1.0 - _smoothstep(0.40, 1.0, hd)) * 0.82 * w)

                # 呆萌微偏思考小圆嘴（随思索微呼吸）
                m_rad = 0.058 + 0.008 * math.sin(2.0 * th)
                md = math.hypot((nx - 0.045) / m_rad, (ny + 0.25) / (m_rad * 0.95))
                add_col(main_col, (1.0 - _smoothstep(0.55, 1.05, md)) * 1.02)

            elif clip_name == "making_something":
                # 语音播报态：开心弯笑眼 + 多级音节律动红舌小嘴 + 暖粉腮红
                eye_bounce = 0.02 * talk_open
                for sx in (-1.0, 1.0):
                    ex = nx - sx * 0.36
                    if abs(ex) <= 0.24:
                        curve_y = 0.16 + eye_bounce + 0.165 * math.cos(ex / 0.24 * (math.pi * 0.5))
                        d = abs(ny - curve_y)
                        w = _clamp01(1.0 - max(0.0, d - 0.032) / 0.054)
                        add_col(main_col, w * 1.16)
                        add_col(hi_col, _clamp01(1.0 - d / 0.040) * 0.55)

                mw = 0.155 + 0.055 * talk_spread + 0.025 * talk_open
                mh = 0.075 + 0.165 * talk_open
                my_c = -0.18 - 0.025 * talk_open
                mx = nx / mw
                my = (ny - my_c) / mh
                if my <= 0.45:
                    md = math.hypot(mx, (my - 0.35) / 1.15) if my < 0.35 else abs(mx)
                    if md <= 1.05 and my >= -1.05:
                        edge_w = 1.0 - _smoothstep(0.75, 1.06, md)
                        inner_w = 1.0 - _smoothstep(0.54, 0.80, md)
                        border_w = max(0.0, edge_w - inner_w * 0.85)
                        if abs(my - 0.38) < 0.22 and abs(mx) <= 0.95:
                            border_w = max(border_w, 0.95)
                        add_col(main_col, border_w * 1.14)
                        tongue_d = math.hypot(mx / 0.72, (my + 0.42) / 0.58)
                        add_col(
                            mouth_col,
                            (1.0 - _smoothstep(0.60, 1.02, tongue_d)) * inner_w * 1.35,
                        )

                for sx in (-1.0, 1.0):
                    bd = math.hypot((nx - sx * 0.59) / 0.165, (ny + 0.09) / 0.085)
                    blush_w = (1.0 - _smoothstep(0.2, 1.05, bd)) * (0.68 + 0.14 * talk_open)
                    add_col(blush_col, blush_w)

            elif clip_name == "waiting_for_subagents":
                # 高危审批警觉态：暖琥珀金坚定锐利眉眼 + 呼吸警戒高光 + 沉稳微抿嘴
                pulse = 1.0 + 0.06 * s2
                for sx in (-1.0, 1.0):
                    ex = nx - sx * 0.35
                    ey = ny - 0.03
                    brow_y = 0.095 + sx * 0.46 * ex + 0.018 * s1
                    d_eye = math.hypot(ex / 0.175, ey / 0.195)
                    if ny <= brow_y + 0.032:
                        eye_w = (1.0 - _smoothstep(0.72, 1.03, d_eye)) * pulse
                        add_col(main_col, eye_w * 1.18)
                        hd = math.hypot((ex + sx * 0.025) / 0.056, (ey + 0.005) / 0.064)
                        add_col(hi_col, (1.0 - _smoothstep(0.42, 1.0, hd)) * 0.88 * eye_w)
                    d_brow = _dist_seg(
                        nx,
                        ny,
                        sx * 0.125,
                        0.075 + 0.018 * s1,
                        sx * 0.57,
                        0.285 + 0.018 * s1,
                    )
                    add_col(hi_col, _clamp01(1.0 - max(0.0, d_brow - 0.028) / 0.048) * 1.18)

                if abs(nx) <= 0.155:
                    my = -0.275 + 0.045 * math.cos(nx / 0.155 * (math.pi * 0.5))
                    d = abs(ny - my)
                    add_col(main_col, _clamp01(1.0 - max(0.0, d - 0.024) / 0.048) * 1.12)

            elif clip_name == "milestone_level_up":
                # 庆祝欢呼态：璀璨高翘月牙笑眼 + 灿烂开怀大笑 + 元气绯红腮红
                for sx in (-1.0, 1.0):
                    ex = nx - sx * 0.36
                    if abs(ex) <= 0.255:
                        curve_y = 0.155 + 0.215 * math.cos(ex / 0.255 * (math.pi * 0.5))
                        d = abs(ny - curve_y)
                        w = _clamp01(1.0 - max(0.0, d - 0.034) / 0.054)
                        add_col(main_col, w * (1.16 + 0.22 * sparkle))
                        add_col(hi_col, _clamp01(1.0 - d / 0.042) * 0.70)

                mw, mh, my_c = 0.235, 0.205, -0.165
                mx = nx / mw
                my = (ny - my_c) / mh
                if my <= 0.42:
                    md = math.hypot(mx, (my - 0.30) / 1.1) if my < 0.30 else abs(mx)
                    if md <= 1.05 and my >= -1.05:
                        edge_w = 1.0 - _smoothstep(0.76, 1.05, md)
                        inner_w = 1.0 - _smoothstep(0.54, 0.80, md)
                        border_w = max(0.0, edge_w - inner_w * 0.85)
                        if abs(my - 0.35) < 0.22 and abs(mx) <= 0.95:
                            border_w = max(border_w, 0.95)
                        add_col(main_col, border_w * 1.15)
                        tongue_d = math.hypot(mx / 0.76, (my + 0.44) / 0.60)
                        add_col(
                            mouth_col,
                            (1.0 - _smoothstep(0.60, 1.0, tongue_d)) * inner_w * 1.38,
                        )

                for sx in (-1.0, 1.0):
                    bd = math.hypot((nx - sx * 0.58) / 0.19, (ny + 0.10) / 0.095)
                    add_col(blush_col, (1.0 - _smoothstep(0.15, 1.05, bd)) * 0.92)

            idx = gy * cols + gx
            grid_r[idx] = _clamp01(r_val)
            grid_g[idx] = _clamp01(g_val)
            grid_b[idx] = _clamp01(b_val)

    rgba = bytearray(width * height * 4)
    cell_w = width / cols
    cell_h = height / rows
    for y in range(height):
        gy_f = y / cell_h
        gy = min(rows - 1, int(gy_f))
        fy = (gy_f - gy) * 2.0 - 1.0
        row_off = y * width * 4
        for x in range(width):
            gx_f = x / cell_w
            gx = min(cols - 1, int(gx_f))
            fx = (gx_f - gx) * 2.0 - 1.0

            idx = gy * cols + gx
            cr, cg, cb = grid_r[idx], grid_g[idx], grid_b[idx]
            lum = max(cr, cg, cb)
            # 真实圆角微点阵 LED 像素透镜：点亮灯珠中心锐利明亮，四周保留精细物理黑栅格
            dot_d = math.hypot(fx, fy)
            if lum > 0.14:
                dot_mask = 0.16 + 0.84 * (1.0 - _smoothstep(0.46, 0.92, dot_d))
            else:
                # 暗区仍透出极微弱的面板子像素格栅纹理，增强微凹屏真实感
                dot_mask = 0.72 + 0.28 * (1.0 - _smoothstep(0.55, 0.98, dot_d))

            out_off = row_off + x * 4
            rgba[out_off] = int(_clamp01(cr * dot_mask) * 255)
            rgba[out_off + 1] = int(_clamp01(cg * dot_mask) * 255)
            rgba[out_off + 2] = int(_clamp01(cb * dot_mask) * 255)
            rgba[out_off + 3] = 255

    save_rgba_png(path, width, height, rgba)


def render_shield_hex_texture(path: Path, size: int = 512) -> None:
    """生成 3D 琥珀金全息盾牌专用的精密正六边形蜂窝科技网格贴图（灰度能量通道）。"""
    rgba = bytearray(size * size * 4)
    scale = 11.5
    s3 = math.sqrt(3.0)

    for y in range(size):
        v = 1.0 - (y + 0.5) / size
        ny = (v - 0.5) * 2.0
        row_off = y * size * 4
        for x in range(size):
            u = (x + 0.5) / size
            nx = (u - 0.5) * 2.0

            # 精确轴向六边形网格最近中心距离
            px = nx * scale
            py = ny * scale
            q = (2.0 / 3.0) * px
            r = (-1.0 / 3.0) * px + (s3 / 3.0) * py
            s_c = -q - r

            rq, rr, rs = round(q), round(r), round(s_c)
            dq, dr, ds = abs(rq - q), abs(rr - r), abs(rs - s_c)
            if dq > dr and dq > ds:
                rq = -rr - rs
            elif dr > ds:
                rr = -rq - rs

            cx = 1.5 * rq
            cy = s3 * (rr + 0.5 * rq)
            dx = abs(px - cx)
            dy = abs(py - cy)
            # 正六边形内部到边界的有符号归一化距离（0=中心, 1=六边形边）
            hex_metric = max(dx * 0.5 + dy * (s3 * 0.5), dx) / (s3 * 0.5)

            # 锐利科技蜂窝发光线 + 内侧微弱能量填色
            line_w = _smoothstep(0.80, 0.94, hex_metric)
            inner_pulse = (1.0 - _smoothstep(0.0, 0.78, hex_metric)) * 0.16

            # 中心盾徽警示小核环（精细感叹/护盾能量心）
            rad_c = math.hypot(nx * 1.05, (ny - 0.04) * 1.05)
            ring_w = _clamp01(1.0 - abs(rad_c - 0.34) / 0.032) * 0.85
            core_dot = (1.0 - _smoothstep(0.10, 0.18, rad_c)) * 0.65

            # 盾牌外边缘柔和强化亮框
            edge_r = math.hypot(nx * 0.96, ny * 0.96)
            rim_glow = _smoothstep(0.68, 0.96, edge_r) * 0.55

            val = _clamp01(max(line_w * 0.95, ring_w, core_dot) + inner_pulse + rim_glow)
            # R=网格高亮、G=半透核心能量基底、B=外缘强化
            out_off = row_off + x * 4
            rgba[out_off] = int(val * 255)
            rgba[out_off + 1] = int(_clamp01(0.24 + 0.76 * val) * 255)
            rgba[out_off + 2] = int(_clamp01(line_w) * 255)
            rgba[out_off + 3] = 255

    save_rgba_png(path, size, size, rgba)


# ---------------- V2 工业级参数化 3D 几何建模工具 ----------------


def _set_smooth(obj: bpy.types.Object) -> None:
    if obj.type != "MESH":
        return
    for poly in obj.data.polygons:
        poly.use_smooth = True


def _add_subsurf(obj: bpy.types.Object, levels: int = 2) -> None:
    mod = obj.modifiers.new(name="Subsurf", type="SUBSURF")
    mod.levels = levels
    mod.render_levels = levels


def _egg_radius_xy(z_norm: float) -> tuple[float, float]:
    """温润潮玩蛋壳胶囊截面函数（z_norm in [-1, 1]）。"""
    z_clamped = max(-1.0, min(1.0, z_norm))
    base = math.sqrt(max(0.0, 1.0 - (abs(z_clamped) ** 2.38)))
    taper = 1.0 - 0.07 * z_clamped + 0.03 * (1.0 - z_clamped * z_clamped)
    rx = 0.73 * base * taper
    ry = 0.65 * base * taper
    return rx, ry


def _visor_surface_point(u: float, v: float, y_bias: float = 0.0) -> tuple[float, float, float]:
    """面罩超椭圆曲面坐标映射（y_bias > 0 向镜头前凸，< 0 向机身内凹）。"""
    half_w = 0.525
    half_h = 0.405
    z_center = 0.145
    x = u * half_w
    z = z_center + v * half_h
    z_norm = max(-0.96, min(0.96, z / 0.87))
    rx, ry = _egg_radius_xy(z_norm)
    if rx < 1e-4:
        return (x, -0.1, z)
    cos_a = max(-0.96, min(0.96, x / rx))
    sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
    r_se = (abs(u) ** 3.4 + abs(v) ** 3.4) ** (1.0 / 3.4)
    dome = 0.040 * max(0.0, 1.0 - r_se * r_se)
    y = -ry * sin_a + 0.026 - dome - y_bias
    return (x, y, z)


def create_capsule_body(name: str) -> bpy.types.Object:
    """创建工业级乳白陶瓷胶囊主体（含面罩沉槽、腰部精密分模微凹槽、背部与侧肩结构线、胸口核心凹槽）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    rings = 92
    segs = 96
    half_h = 0.87

    ring_verts: list[list[bmesh.types.BMVert]] = []
    bottom_v = bm.verts.new((0.0, 0.0, -half_h))
    top_v = bm.verts.new((0.0, 0.0, half_h))

    for i in range(1, rings):
        phi = math.pi * i / rings
        z_norm = -math.cos(phi)
        z = half_h * z_norm
        rx, ry = _egg_radius_xy(z_norm)
        row: list[bmesh.types.BMVert] = []
        for j in range(segs):
            ang = 2.0 * math.pi * j / segs
            ca, sa = math.cos(ang), math.sin(ang)
            x = rx * ca
            y = ry * sa

            # 1. 腰部精密分模微凹槽（绕机身一圈，锐利精致工业分型装配缝）
            seam_z = -0.355 + 0.055 * sa
            d_seam = abs(z - seam_z)
            radial_indent = 0.0
            if d_seam < 0.020:
                radial_indent += 0.021 * (math.cos(d_seam / 0.020 * math.pi * 0.5) ** 2)

            # 2. 侧肩与背部精密微曲面结构线条（从腰部分模线向头顶耳轴优雅汇拢的左右对称特征缝）
            if z > seam_z and sa > -0.45:
                target_cos = 0.94 - 0.14 * max(0.0, (z + 0.35) / 1.15)
                d_side = abs(abs(ca) - target_cos)
                if d_side < 0.030 and z < 0.72:
                    fade_z = _smoothstep(seam_z, seam_z + 0.10, z) * (
                        1.0 - _smoothstep(0.60, 0.72, z)
                    )
                    radial_indent += (
                        0.015 * fade_z * (math.cos(d_side / 0.030 * math.pi * 0.5) ** 2)
                    )

            # 3. 背部中上方轻微结构折脊与细槽（侧身/转体时可见高级背部工业语言）
            if sa > 0.35 and -0.25 < z < 0.62:
                d_back_arch = abs(math.hypot(x / 0.38, (z - 0.15) / 0.42) - 1.0)
                if d_back_arch < 0.042:
                    radial_indent += 0.011 * (
                        math.cos(d_back_arch / 0.042 * math.pi * 0.5) ** 2
                    )

            if radial_indent > 0.0:
                scale_r = max(0.85, 1.0 - radial_indent / max(0.15, math.hypot(x, y)))
                x *= scale_r
                y *= scale_r

            # 4. 正面超椭圆面罩沉台微凹槽（给外圈拉丝金属倒角边框留出精密配合台阶）
            if y < 0.0:
                u_v = x / 0.565
                v_v = (z - 0.145) / 0.445
                se = (abs(u_v) ** 3.4 + abs(v_v) ** 3.4) ** (1.0 / 3.4)
                if se < 1.14:
                    indent = 0.058 * (1.0 - _smoothstep(0.84, 1.14, se))
                    y += indent

                # 5. 胸口正中微凹发光核心灯沉槽（位于腰部精密分模线下方正中）
                cx_u = x / 0.135
                cz_v = (z + 0.515) / 0.048
                c_se = (abs(cx_u) ** 3.2 + abs(cz_v) ** 3.2) ** (1.0 / 3.2)
                if c_se < 1.25:
                    c_indent = 0.022 * (1.0 - _smoothstep(0.75, 1.25, c_se))
                    y += c_indent

            row.append(bm.verts.new((x, y, z)))
        ring_verts.append(row)

    first_ring = ring_verts[0]
    for j in range(segs):
        bm.faces.new((bottom_v, first_ring[(j + 1) % segs], first_ring[j]))

    for i in range(len(ring_verts) - 1):
        r0, r1 = ring_verts[i], ring_verts[i + 1]
        for j in range(segs):
            jn = (j + 1) % segs
            bm.faces.new((r0[j], r0[jn], r1[jn], r1[j]))

    last_ring = ring_verts[-1]
    for j in range(segs):
        bm.faces.new((top_v, last_ring[j], last_ring[(j + 1) % segs]))

    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)
    return obj


def create_visor_curved_panel(
    name: str,
    scale_xy: float = 1.0,
    y_bias: float = 0.0,
    dome_extra: float = 0.0,
) -> bpy.types.Object:
    """创建紧贴胶囊正面的弧形光学玻璃罩或内层微凹发光屏（带精准超椭圆 UV）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    uv_layer = bm.loops.layers.uv.new("UVMap")

    rad_steps = 22
    ang_steps = 80

    def _pt(u: float, v: float, rr: float) -> tuple[float, float, float]:
        px, py, pz = _visor_surface_point(u, v, y_bias)
        py -= dome_extra * max(0.0, 1.0 - rr * rr)
        return (px, py, pz)

    center_v = bm.verts.new(_pt(0.0, 0.0, 0.0))

    rings: list[list[tuple[bmesh.types.BMVert, float, float]]] = []
    for ir in range(1, rad_steps + 1):
        rr = ir / rad_steps
        ring: list[tuple[bmesh.types.BMVert, float, float]] = []
        for ia in range(ang_steps):
            ang = 2.0 * math.pi * ia / ang_steps
            ca, sa = math.cos(ang), math.sin(ang)
            denom = (abs(ca) ** 3.4 + abs(sa) ** 3.4) ** (1.0 / 3.4)
            u = (ca / denom) * rr * scale_xy
            v = (sa / denom) * rr * scale_xy
            vert = bm.verts.new(_pt(u, v, rr))
            ring.append((vert, 0.5 + 0.5 * (u / scale_xy), 0.5 + 0.5 * (v / scale_xy)))
        rings.append(ring)

    r0 = rings[0]
    for ia in range(ang_steps):
        ib = (ia + 1) % ang_steps
        v0, u0, w0 = r0[ia]
        v1, u1, w1 = r0[ib]
        f = bm.faces.new((center_v, v1, v0))
        f.loops[0][uv_layer].uv = (0.5, 0.5)
        f.loops[1][uv_layer].uv = (u1, w1)
        f.loops[2][uv_layer].uv = (u0, w0)

    for ir in range(len(rings) - 1):
        ra, rb = rings[ir], rings[ir + 1]
        for ia in range(ang_steps):
            ib = (ia + 1) % ang_steps
            va0, ua0, wa0 = ra[ia]
            va1, ua1, wa1 = ra[ib]
            vb1, ub1, wb1 = rb[ib]
            vb0, ub0, wb0 = rb[ia]
            f = bm.faces.new((va0, va1, vb1, vb0))
            f.loops[0][uv_layer].uv = (ua0, wa0)
            f.loops[1][uv_layer].uv = (ua1, wa1)
            f.loops[2][uv_layer].uv = (ub1, wb1)
            f.loops[3][uv_layer].uv = (ub0, wb0)

    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)
    return obj


def create_visor_chamfer_bezel(name: str) -> bpy.types.Object:
    """创建面罩外圈精密拉丝钛灰金属双倒角立体边框（真实工业环形截面放样）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    uv_layer = bm.loops.layers.uv.new("UVMap")
    ang_steps = 96

    # 环形截面的 8 个轮廓点：(超椭圆缩放半径 scale_xy, y_bias 凸起量)
    # 从内底沉槽 -> 内斜面 -> 前内倒角 -> 前顶拉丝面 -> 前外倒角 -> 外斜面 -> 外后底收口
    profile: tuple[tuple[float, float], ...] = (
        (0.955, -0.042),
        (0.974, -0.008),
        (0.992, 0.022),
        (1.018, 0.029),
        (1.046, 0.026),
        (1.066, 0.014),
        (1.076, -0.016),
        (1.050, -0.052),
    )

    rings: list[list[bmesh.types.BMVert]] = []
    for p_scale, p_ybias in profile:
        ring: list[bmesh.types.BMVert] = []
        for ia in range(ang_steps):
            ang = 2.0 * math.pi * ia / ang_steps
            ca, sa = math.cos(ang), math.sin(ang)
            denom = (abs(ca) ** 3.4 + abs(sa) ** 3.4) ** (1.0 / 3.4)
            u = (ca / denom) * p_scale
            v = (sa / denom) * p_scale
            ring.append(bm.verts.new(_visor_surface_point(u, v, p_ybias)))
        rings.append(ring)

    n_prof = len(profile)
    for ip in range(n_prof):
        r0 = rings[ip]
        r1 = rings[(ip + 1) % n_prof]
        v0 = ip / n_prof
        v1 = (ip + 1) / n_prof
        for ia in range(ang_steps):
            ib = (ia + 1) % ang_steps
            f = bm.faces.new((r0[ia], r0[ib], r1[ib], r1[ia]))
            u0 = ia / ang_steps
            u1 = (ia + 1) / ang_steps
            f.loops[0][uv_layer].uv = (u0, v0)
            f.loops[1][uv_layer].uv = (u1, v0)
            f.loops[2][uv_layer].uv = (u1, v1)
            f.loops[3][uv_layer].uv = (u0, v1)

    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)
    return obj


def create_visor_seam_light_ring(name: str) -> bpy.types.Object:
    """创建紧贴金属边框外缘的极细环形呼吸缝隙灯带。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    uv_layer = bm.loops.layers.uv.new("UVMap")
    ang_steps = 96
    tube_segs = 10
    tube_r = 0.0085
    base_scale = 1.074
    base_ybias = 0.004

    rings: list[list[bmesh.types.BMVert]] = []
    for ia in range(ang_steps):
        ang = 2.0 * math.pi * ia / ang_steps
        ca, sa = math.cos(ang), math.sin(ang)
        denom = (abs(ca) ** 3.4 + abs(sa) ** 3.4) ** (1.0 / 3.4)
        u = (ca / denom) * base_scale
        v = (sa / denom) * base_scale
        center = Vector(_visor_surface_point(u, v, base_ybias))
        # 局部径向与前向向量
        outer = Vector(_visor_surface_point(u * 1.02, v * 1.02, base_ybias))
        rad_dir = (outer - center).normalized()
        fwd_dir = Vector((0.0, -1.0, 0.0))
        ring: list[bmesh.types.BMVert] = []
        for it in range(tube_segs):
            ta = 2.0 * math.pi * it / tube_segs
            pt = center + rad_dir * (math.cos(ta) * tube_r) + fwd_dir * (math.sin(ta) * tube_r)
            ring.append(bm.verts.new(pt))
        rings.append(ring)

    for ia in range(ang_steps):
        r0 = rings[ia]
        r1 = rings[(ia + 1) % ang_steps]
        u0, u1 = ia / ang_steps, (ia + 1) / ang_steps
        for it in range(tube_segs):
            itn = (it + 1) % tube_segs
            f = bm.faces.new((r0[it], r1[it], r1[itn], r0[itn]))
            f.loops[0][uv_layer].uv = (u0, it / tube_segs)
            f.loops[1][uv_layer].uv = (u1, it / tube_segs)
            f.loops[2][uv_layer].uv = (u1, (it + 1) / tube_segs)
            f.loops[3][uv_layer].uv = (u0, (it + 1) / tube_segs)

    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)
    return obj


def create_chest_core_assembly(name: str) -> tuple[bpy.types.Object, bpy.types.Object]:
    """创建胸口微凹发光核心灯（拉丝钛灰细微内框 + 柔和磨砂能量核心灯条）。"""

    def _build_capsule_plate(
        obj_name: str, half_w: float, half_h: float, y_out: float, thickness: float
    ) -> bpy.types.Object:
        mesh = bpy.data.meshes.new(obj_name)
        obj = bpy.data.objects.new(obj_name, mesh)
        bpy.context.collection.objects.link(obj)
        bm = bmesh.new()
        segs = 36
        z_c = -0.515

        def _surf(u_c: float, v_c: float, y_delta: float) -> Vector:
            px = u_c * half_w
            pz = z_c + v_c * half_h
            z_norm = max(-0.96, min(0.96, pz / 0.87))
            rx, ry = _egg_radius_xy(z_norm)
            cos_a = max(-0.95, min(0.95, px / max(1e-4, rx)))
            sin_a = math.sqrt(max(0.0, 1.0 - cos_a * cos_a))
            py = -ry * sin_a - y_delta
            return Vector((px, py, pz))

        fc = bm.verts.new(_surf(0.0, 0.0, y_out + 0.008))
        bc = bm.verts.new(_surf(0.0, 0.0, y_out - thickness))
        fr: list[bmesh.types.BMVert] = []
        br: list[bmesh.types.BMVert] = []
        for i in range(segs):
            ang = 2.0 * math.pi * i / segs
            ca, sa = math.cos(ang), math.sin(ang)
            denom = (abs(ca) ** 3.0 + abs(sa) ** 3.0) ** (1.0 / 3.0)
            u_c, v_c = ca / denom, sa / denom
            fr.append(bm.verts.new(_surf(u_c, v_c, y_out)))
            br.append(bm.verts.new(_surf(u_c * 0.96, v_c * 0.96, y_out - thickness)))
        for i in range(segs):
            j = (i + 1) % segs
            bm.faces.new((fc, fr[j], fr[i]))
            bm.faces.new((bc, br[i], br[j]))
            bm.faces.new((fr[i], fr[j], br[j], br[i]))
        bm.to_mesh(mesh)
        bm.free()
        _set_smooth(obj)
        return obj

    frame = _build_capsule_plate(
        f"{name}_Frame", half_w=0.118, half_h=0.036, y_out=-0.006, thickness=0.028
    )
    core = _build_capsule_plate(
        f"{name}_Core", half_w=0.088, half_h=0.020, y_out=0.002, thickness=0.018
    )
    return frame, core


def create_ear_joint_base(name: str, side: float) -> tuple[bpy.types.Object, bpy.types.Object]:
    """创建折耳根部圆球阻尼转轴底座（金属沉孔基座 + 精密球头关节）。"""
    # 1. 贴合头顶的沉孔金属基座环
    m_base = bpy.data.meshes.new(f"{name}_Collar")
    o_base = bpy.data.objects.new(f"{name}_Collar", m_base)
    bpy.context.collection.objects.link(o_base)
    bm_c = bmesh.new()
    segs = 36
    rings_def = (
        (0.118, -0.055),
        (0.125, -0.012),
        (0.112, 0.020),
        (0.086, 0.024),
        (0.080, -0.020),
    )
    c_rings: list[list[bmesh.types.BMVert]] = []
    for rad, z_off in rings_def:
        ring = [
            bm_c.verts.new(
                (
                    rad * math.cos(2.0 * math.pi * j / segs),
                    rad * math.sin(2.0 * math.pi * j / segs),
                    z_off,
                )
            )
            for j in range(segs)
        ]
        c_rings.append(ring)
    for ir in range(len(c_rings)):
        r0 = c_rings[ir]
        r1 = c_rings[(ir + 1) % len(c_rings)]
        for j in range(segs):
            jn = (j + 1) % segs
            bm_c.faces.new((r0[j], r0[jn], r1[jn], r1[j]))
    bm_c.to_mesh(m_base)
    bm_c.free()
    _set_smooth(o_base)
    o_base.rotation_euler = (0.0, math.radians(side * 20.0), 0.0)

    # 2. 精密圆球阻尼转轴球体（带中央极细装配环槽）
    m_ball = bpy.data.meshes.new(f"{name}_Ball")
    o_ball = bpy.data.objects.new(f"{name}_Ball", m_ball)
    bpy.context.collection.objects.link(o_ball)
    bm_b = bmesh.new()
    bmesh.ops.create_uvsphere(bm_b, u_segments=32, v_segments=20, radius=0.092)
    for v in bm_b.verts:
        # 沿球体阻尼旋转赤道刻一道精致微缝
        if abs(v.co.y) < 0.011:
            depth = 0.008 * math.cos(v.co.y / 0.011 * math.pi * 0.5)
            d_xz = math.hypot(v.co.x, v.co.z)
            if d_xz > 1e-4:
                sc = (d_xz - depth) / d_xz
                v.co.x *= sc
                v.co.z *= sc
    bm_b.to_mesh(m_ball)
    bm_b.free()
    _set_smooth(o_ball)
    return o_base, o_ball


def create_floppy_ear(name: str, side: float) -> tuple[bpy.types.Object, bpy.types.Object]:
    """创建修长优雅 3D 折耳（外壳温润陶瓷渐变 + 内侧微凹磨砂半透导光腔，side=-1 左, +1 右）。"""
    p0 = Vector((0.0, 0.01, 0.02))
    p1 = Vector((side * 0.14, -0.01, 0.30))
    p2 = Vector((side * 0.45, -0.04, 0.20))
    p3 = Vector((side * 0.67, -0.02, -0.18))

    def bezier(t: float) -> Vector:
        u = 1.0 - t
        return (u**3) * p0 + 3.0 * (u**2) * t * p1 + 3.0 * u * (t**2) * p2 + (t**3) * p3

    def bezier_tan(t: float) -> Vector:
        u = 1.0 - t
        return (
            3.0 * (u**2) * (p1 - p0) + 6.0 * u * t * (p2 - p1) + 3.0 * (t**2) * (p3 - p2)
        ).normalized()

    # 1. 外壳陶瓷折耳（在前内侧做出柔和的导光槽微凹，使内嵌磨砂导光腔立体镶嵌其中）
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    uv_layer = bm.loops.layers.uv.new("UVMap")
    steps = 48
    segs = 36
    rings: list[tuple[float, list[bmesh.types.BMVert]]] = []

    for i in range(steps + 1):
        t = i / steps
        c = bezier(t)
        tan = bezier_tan(t)
        up = Vector((0.0, 1.0, 0.0))
        n1 = tan.cross(up).normalized()
        n2 = tan.cross(n1).normalized()

        if i == 0:
            r_x, r_y = 0.056, 0.052
        elif i == steps:
            r_x, r_y = 0.002, 0.002
        else:
            if t > 0.72:
                u_tip = (t - 0.72) / 0.28
                tip_cap = math.sqrt(max(0.0, 1.0 - u_tip * u_tip))
            else:
                tip_cap = 1.0
            profile = 0.094 + 0.060 * math.sin(math.pi * min(1.0, (t**0.82) * 0.92))
            r_x = profile * tip_cap
            r_y = profile * 0.84 * tip_cap

        ring: list[bmesh.types.BMVert] = []
        for j in range(segs):
            ang = 2.0 * math.pi * j / segs
            ca, sa = math.cos(ang), math.sin(ang)
            # 朝向镜头前方（y < 0 即 sa > 0 方向）在中段 t∈[0.18, 0.82] 微凹出导光内腔
            local_offset = n1 * (ca * r_x) + n2 * (sa * r_y)
            cavity_env = _smoothstep(0.14, 0.26, t) * (1.0 - _smoothstep(0.76, 0.88, t))
            if local_offset.y < -0.015 and cavity_env > 0.0:
                frontness = _clamp01((-local_offset.y / max(1e-4, r_y)) - 0.15)
                local_offset.y += 0.022 * cavity_env * (frontness**1.4)
            ring.append(bm.verts.new(c + local_offset))
        rings.append((t, ring))

    for i in range(steps):
        t0, r0 = rings[i]
        t1, r1 = rings[i + 1]
        for j in range(segs):
            jn = (j + 1) % segs
            f = bm.faces.new((r0[j], r0[jn], r1[jn], r1[j]))
            u0, u1 = j / segs, (j + 1) / segs
            f.loops[0][uv_layer].uv = (u0, t0)
            f.loops[1][uv_layer].uv = (u1, t0)
            f.loops[2][uv_layer].uv = (u1, t1)
            f.loops[3][uv_layer].uv = (u0, t1)

    f_start = bm.faces.new(list(reversed(rings[0][1])))
    for lp in f_start.loops:
        lp[uv_layer].uv = (0.5, 0.0)
    f_end = bm.faces.new(rings[-1][1])
    for lp in f_end.loops:
        lp[uv_layer].uv = (0.5, 1.0)

    bm.to_mesh(mesh)
    bm.free()
    _add_subsurf(obj, 1)
    _set_smooth(obj)

    # 2. 内侧磨砂半透导光腔条（嵌合在折耳前侧微凹中，承载清晰明亮的扫光与导光质感）
    m_in = bpy.data.meshes.new(f"{name}_Diffuser")
    o_in = bpy.data.objects.new(f"{name}_Diffuser", m_in)
    bpy.context.collection.objects.link(o_in)

    bm_in = bmesh.new()
    uv_in = bm_in.loops.layers.uv.new("UVMap")
    in_steps = 32
    in_segs = 18
    in_rings: list[tuple[float, list[bmesh.types.BMVert]]] = []
    for i in range(in_steps + 1):
        u_s = i / in_steps
        t = 0.16 + 0.70 * u_s
        c = bezier(t)
        tan = bezier_tan(t)
        up = Vector((0.0, 1.0, 0.0))
        n1 = tan.cross(up).normalized()
        n2 = tan.cross(n1).normalized()
        # 指向镜头前侧的方向（n2 的 y 分量正负取决于 side）
        fwd = n2 if n2.y < 0.0 else -n2

        env = math.sin(math.pi * u_s) ** 0.55
        base_prof = 0.094 + 0.060 * math.sin(math.pi * min(1.0, (t**0.82) * 0.92))
        rx_in = base_prof * 0.50 * env
        ry_in = base_prof * 0.24 * env
        center_pt = c + fwd * (base_prof * 0.64)

        ring_v: list[bmesh.types.BMVert] = []
        for j in range(in_segs):
            ang = 2.0 * math.pi * j / in_segs
            pt = center_pt + n1 * (math.cos(ang) * rx_in) + fwd * (math.sin(ang) * ry_in)
            ring_v.append(bm_in.verts.new(pt))
        in_rings.append((t, ring_v))

    for i in range(in_steps):
        t0, r0 = in_rings[i]
        t1, r1 = in_rings[i + 1]
        for j in range(in_segs):
            jn = (j + 1) % in_segs
            f = bm_in.faces.new((r0[j], r0[jn], r1[jn], r1[j]))
            u0, u1 = j / in_segs, (j + 1) / in_segs
            f.loops[0][uv_in].uv = (u0, t0)
            f.loops[1][uv_in].uv = (u1, t0)
            f.loops[2][uv_in].uv = (u1, t1)
            f.loops[3][uv_in].uv = (u0, t1)

    bm_in.to_mesh(m_in)
    bm_in.free()
    _set_smooth(o_in)
    o_in.parent = obj
    return obj, o_in


def create_floating_hand(
    name: str, side: float
) -> tuple[bpy.types.Object, bpy.types.Object, bpy.types.Object]:
    """创建工业级悬浮小圆手（温润水滴陶瓷手体 + 手腕细拉丝金属环 + 掌心磁浮发光小圆点）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)

    bm = bmesh.new()
    bmesh.ops.create_uvsphere(bm, u_segments=32, v_segments=24, radius=1.0)
    for v in bm.verts:
        z = v.co.z
        # 温润饱满的潮玩胶囊小手（上下两端圆润流畅，绝不尖锐）
        taper = 1.0 - 0.025 * z
        v.co.x *= 0.128 * taper
        v.co.y *= 0.118 * taper
        v.co.z *= 0.224
    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)

    # 1. 手腕细拉丝金属饰环（优雅环绕小手中上腕部 z=0.068 处）
    m_ring = bpy.data.meshes.new(f"{name}_WristRing")
    o_ring = bpy.data.objects.new(f"{name}_WristRing", m_ring)
    bpy.context.collection.objects.link(o_ring)
    bm_r = bmesh.new()
    segs = 32
    t_segs = 10
    z_ring = 0.068
    z_u = z_ring / 0.224
    r_base = math.sqrt(max(0.05, 1.0 - z_u * z_u)) * (1.0 - 0.025 * z_u)
    rx_r = 0.128 * r_base + 0.003
    ry_r = 0.118 * r_base + 0.003
    tr = 0.0095
    r_loops: list[list[bmesh.types.BMVert]] = []
    for i in range(segs):
        ang = 2.0 * math.pi * i / segs
        ca, sa = math.cos(ang), math.sin(ang)
        c_pt = Vector((rx_r * ca, ry_r * sa, z_ring))
        rad_v = Vector((ca, sa, 0.0))
        z_v = Vector((0.0, 0.0, 1.0))
        loop = [
            bm_r.verts.new(
                c_pt
                + rad_v * (math.cos(2.0 * math.pi * j / t_segs) * tr * 0.85)
                + z_v * (math.sin(2.0 * math.pi * j / t_segs) * tr * 1.15)
            )
            for j in range(t_segs)
        ]
        r_loops.append(loop)
    for i in range(segs):
        l0, l1 = r_loops[i], r_loops[(i + 1) % segs]
        for j in range(t_segs):
            jn = (j + 1) % t_segs
            bm_r.faces.new((l0[j], l1[j], l1[jn], l0[jn]))
    bm_r.to_mesh(m_ring)
    bm_r.free()
    _set_smooth(o_ring)
    o_ring.parent = obj

    # 2. 掌心磁浮发光小圆点（朝向机身内侧偏前方的精致发光点）
    m_dot = bpy.data.meshes.new(f"{name}_PalmDot")
    o_dot = bpy.data.objects.new(f"{name}_PalmDot", m_dot)
    bpy.context.collection.objects.link(o_dot)
    bm_d = bmesh.new()
    bmesh.ops.create_uvsphere(bm_d, u_segments=20, v_segments=14, radius=0.032)
    for v in bm_d.verts:
        v.co.y *= 0.55
    bm_d.to_mesh(m_dot)
    bm_d.free()
    _set_smooth(o_dot)
    o_dot.parent = obj
    # 嵌在面向机身与镜头的掌心斜前侧面
    o_dot.location = (-side * 0.068, -0.088, -0.035)
    o_dot.rotation_euler = (0.0, 0.0, math.radians(-side * 34.0))

    return obj, o_ring, o_dot


def create_thinking_glass_orb(
    name: str, radius: float
) -> tuple[bpy.types.Object, bpy.types.Object, bpy.types.Object]:
    """创建思考态半透明折射水晶玻璃光球（外层折射玻璃球 + 内悬浮亮青光核 + 精致能量细环）。"""
    # 外层通透折射玻璃球
    m_g = bpy.data.meshes.new(f"{name}_Glass")
    o_g = bpy.data.objects.new(f"{name}_Glass", m_g)
    bpy.context.collection.objects.link(o_g)
    bm_g = bmesh.new()
    bmesh.ops.create_uvsphere(bm_g, u_segments=32, v_segments=22, radius=radius)
    bm_g.to_mesh(m_g)
    bm_g.free()
    _set_smooth(o_g)

    # 内悬浮发光能量核心（精致缩小比例，衬托外层折射玻璃晶莹空灵感）
    m_c = bpy.data.meshes.new(f"{name}_Core")
    o_c = bpy.data.objects.new(f"{name}_Core", m_c)
    bpy.context.collection.objects.link(o_c)
    bm_c = bmesh.new()
    bmesh.ops.create_uvsphere(bm_c, u_segments=24, v_segments=16, radius=radius * 0.34)
    bm_c.to_mesh(m_c)
    bm_c.free()
    _set_smooth(o_c)
    o_c.parent = o_g

    # 极细赤道悬浮光环
    m_r = bpy.data.meshes.new(f"{name}_Ring")
    o_r = bpy.data.objects.new(f"{name}_Ring", m_r)
    bpy.context.collection.objects.link(o_r)
    bm_r = bmesh.new()
    segs, t_segs = 32, 8
    ring_rad = radius * 0.78
    tr = radius * 0.055
    loops: list[list[bmesh.types.BMVert]] = []
    for i in range(segs):
        a = 2.0 * math.pi * i / segs
        ca, sa = math.cos(a), math.sin(a)
        c_p = Vector((ring_rad * ca, ring_rad * sa, 0.0))
        rv = Vector((ca, sa, 0.0))
        zv = Vector((0.0, 0.0, 1.0))
        loops.append(
            [
                bm_r.verts.new(
                    c_p
                    + rv * (math.cos(2.0 * math.pi * j / t_segs) * tr)
                    + zv * (math.sin(2.0 * math.pi * j / t_segs) * tr)
                )
                for j in range(t_segs)
            ]
        )
    for i in range(segs):
        l0, l1 = loops[i], loops[(i + 1) % segs]
        for j in range(t_segs):
            jn = (j + 1) % t_segs
            bm_r.faces.new((l0[j], l1[j], l1[jn], l0[jn]))
    bm_r.to_mesh(m_r)
    bm_r.free()
    _set_smooth(o_r)
    o_r.parent = o_g
    o_r.rotation_euler = (math.radians(58.0), math.radians(-24.0), 0.0)
    return o_g, o_c, o_r


def create_energy_shield_v2(
    name: str,
) -> tuple[bpy.types.Object, bpy.types.Object, bpy.types.Object]:
    """创建 V2 工业级 3D 琥珀金全息盾牌（金属镶边外框 + 六边形科技网格全息面 + 内脊护框）。"""
    contour: list[tuple[float, float]] = [
        (0.00, 0.295),
        (0.135, 0.278),
        (0.232, 0.228),
        (0.242, 0.080),
        (0.198, -0.078),
        (0.112, -0.202),
        (0.00, -0.290),
        (-0.112, -0.202),
        (-0.198, -0.078),
        (-0.242, 0.080),
        (-0.232, 0.228),
        (-0.135, 0.278),
    ]
    n = len(contour)

    # 1. 外层立体倒角金属镶边中空盾框（真正镂空让中层半透六边形网格晶莹透光）
    m_frame = bpy.data.meshes.new(f"{name}_Frame")
    o_frame = bpy.data.objects.new(f"{name}_Frame", m_frame)
    bpy.context.collection.objects.link(o_frame)
    bm_f = bmesh.new()
    # 截面 6 点环绕盾牌边缘：外前、外中、外后、内后、内前、内中斜面
    ring_specs = (
        (1.03, -0.036),
        (1.06, 0.000),
        (1.02, 0.036),
        (0.87, 0.026),
        (0.84, -0.008),
        (0.89, -0.038),
    )
    f_rings: list[list[bmesh.types.BMVert]] = []
    for sc, y_d in ring_specs:
        f_rings.append([bm_f.verts.new((x * sc, y_d, z * sc)) for x, z in contour])
    nr = len(ring_specs)
    for ir in range(nr):
        r0 = f_rings[ir]
        r1 = f_rings[(ir + 1) % nr]
        for i in range(n):
            j = (i + 1) % n
            bm_f.faces.new((r0[i], r0[j], r1[j], r1[i]))
    bm_f.to_mesh(m_frame)
    bm_f.free()
    _add_subsurf(o_frame, 1)
    _set_smooth(o_frame)

    # 2. 中层微微弧凸的半透明六边形科技网格全息盾面（带精确平面映射 UV）
    m_hex = bpy.data.meshes.new(f"{name}_Hex")
    o_hex = bpy.data.objects.new(f"{name}_Hex", m_hex)
    bpy.context.collection.objects.link(o_hex)
    bm_h = bmesh.new()
    uv_h = bm_h.loops.layers.uv.new("UVMap")

    rad_steps = 8
    center_v = bm_h.verts.new((0.0, -0.034, 0.01))
    h_rings: list[list[tuple[bmesh.types.BMVert, float, float]]] = []
    for ir in range(1, rad_steps + 1):
        rr = ir / rad_steps
        y_bulge = -0.034 * (1.0 - rr * rr) - 0.004
        ring_pts: list[tuple[bmesh.types.BMVert, float, float]] = []
        for x, z in contour:
            px, pz = x * 0.90 * rr, z * 0.90 * rr
            u = 0.5 + px / 0.48
            v = 0.5 + pz / 0.56
            ring_pts.append((bm_h.verts.new((px, y_bulge, pz)), u, v))
        h_rings.append(ring_pts)

    r0 = h_rings[0]
    for i in range(n):
        j = (i + 1) % n
        v0, u0, w0 = r0[i]
        v1, u1, w1 = r0[j]
        f = bm_h.faces.new((center_v, v1, v0))
        f.loops[0][uv_h].uv = (0.5, 0.52)
        f.loops[1][uv_h].uv = (u1, w1)
        f.loops[2][uv_h].uv = (u0, w0)

    for ir in range(len(h_rings) - 1):
        ra, rb = h_rings[ir], h_rings[ir + 1]
        for i in range(n):
            j = (i + 1) % n
            va0, ua0, wa0 = ra[i]
            va1, ua1, wa1 = ra[j]
            vb1, ub1, wb1 = rb[j]
            vb0, ub0, wb0 = rb[i]
            f = bm_h.faces.new((va0, va1, vb1, vb0))
            f.loops[0][uv_h].uv = (ua0, wa0)
            f.loops[1][uv_h].uv = (ua1, wa1)
            f.loops[2][uv_h].uv = (ub1, wb1)
            f.loops[3][uv_h].uv = (ub0, wb0)

    bm_h.to_mesh(m_hex)
    bm_h.free()
    _set_smooth(o_hex)
    o_hex.parent = o_frame

    # 3. 盾牌内侧细亮能量内嵌描边环（强化盾形层次与科技感）
    m_inrim = bpy.data.meshes.new(f"{name}_InnerRim")
    o_inrim = bpy.data.objects.new(f"{name}_InnerRim", m_inrim)
    bpy.context.collection.objects.link(o_inrim)
    bm_i = bmesh.new()
    in_specs = (
        (0.86, -0.020),
        (0.83, -0.026),
        (0.80, -0.018),
        (0.83, -0.006),
    )
    i_rings = [[bm_i.verts.new((x * sc, y_d, z * sc)) for x, z in contour] for sc, y_d in in_specs]
    for ir in range(len(in_specs)):
        r0 = i_rings[ir]
        r1 = i_rings[(ir + 1) % len(in_specs)]
        for i in range(n):
            j = (i + 1) % n
            bm_i.faces.new((r0[i], r0[j], r1[j], r1[i]))
    bm_i.to_mesh(m_inrim)
    bm_i.free()
    _add_subsurf(o_inrim, 1)
    _set_smooth(o_inrim)
    o_inrim.parent = o_frame

    return o_frame, o_hex, o_inrim


def create_sound_arc_v2(
    name: str, radius: float, tube_r: float, span_deg: float
) -> bpy.types.Object:
    """创建播报态 3D 立体半透明青色声波光弧（扁平科技刃形截面，通透灵动）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bm = bmesh.new()
    uv_layer = bm.loops.layers.uv.new("UVMap")

    steps = 28
    segs = 16
    half_rad = math.radians(span_deg * 0.5)
    rings: list[tuple[float, list[bmesh.types.BMVert]]] = []

    for i in range(steps + 1):
        t = i / steps
        ang = -half_rad + 2.0 * half_rad * t
        cx = radius * math.cos(ang)
        cz = radius * math.sin(ang)
        rad_dir = Vector((math.cos(ang), 0.0, math.sin(ang)))
        y_dir = Vector((0.0, 1.0, 0.0))
        cap = math.sin(math.pi * max(0.03, min(0.97, t))) ** 0.42
        r_rad = tube_r * 0.72 * cap
        r_depth = tube_r * 1.45 * cap
        ring = [
            bm.verts.new(
                Vector((cx, 0.0, cz))
                + rad_dir * (math.cos(2.0 * math.pi * j / segs) * r_rad)
                + y_dir * (math.sin(2.0 * math.pi * j / segs) * r_depth)
            )
            for j in range(segs)
        ]
        rings.append((t, ring))

    for i in range(steps):
        t0, r0 = rings[i]
        t1, r1 = rings[i + 1]
        for j in range(segs):
            jn = (j + 1) % segs
            f = bm.faces.new((r0[j], r0[jn], r1[jn], r1[j]))
            f.loops[0][uv_layer].uv = (j / segs, t0)
            f.loops[1][uv_layer].uv = ((j + 1) / segs, t0)
            f.loops[2][uv_layer].uv = ((j + 1) / segs, t1)
            f.loops[3][uv_layer].uv = (j / segs, t1)
    bm.faces.new(list(reversed(rings[0][1])))
    bm.faces.new(rings[-1][1])

    bm.to_mesh(mesh)
    bm.free()
    _set_smooth(obj)
    return obj


def create_diamond_star(name: str, radius: float = 0.16, points: int = 4) -> bpy.types.Object:
    """创建庆祝态饱满立体切面钻石星芒（平直锐利宝石棱面，反射耀眼高光）。"""
    mesh = bpy.data.meshes.new(name)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.collection.objects.link(obj)
    bm = bmesh.new()

    front = bm.verts.new((0.0, -radius * 0.44, 0.0))
    back = bm.verts.new((0.0, radius * 0.44, 0.0))
    n_verts = points * 2
    inner_r = radius * (0.34 if points == 4 else 0.40)
    pts = [
        bm.verts.new(
            (
                (radius if i % 2 == 0 else inner_r) * math.cos(i * math.pi / points),
                (-radius * 0.06 if i % 2 == 1 else 0.0),
                (radius if i % 2 == 0 else inner_r) * math.sin(i * math.pi / points),
            )
        )
        for i in range(n_verts)
    ]
    for i in range(n_verts):
        j = (i + 1) % n_verts
        bm.faces.new((front, pts[j], pts[i]))
        bm.faces.new((back, pts[i], pts[j]))

    bm.to_mesh(mesh)
    bm.free()
    for poly in obj.data.polygons:
        poly.use_smooth = False
    return obj


# ---------------- V2 Cycles 物理微肌理与光学材质构建器 ----------------


def make_ceramic_material_v2(name: str) -> bpy.types.Material:
    """V2 微肌理哑光乳白陶瓷（高频微砂粗糙度变化 + 真实缝隙环境光遮蔽 + 次表面散射 + 柔和清漆）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")

    # 1. 真实缝隙环境光遮蔽（让腰部分模微凹槽、耳轴沉槽与面罩边框边缘立体感倍增）
    ao = nt.nodes.new("ShaderNodeAmbientOcclusion")
    ao.samples = 16
    ao.inputs["Distance"].default_value = 0.24
    ao.inputs["Color"].default_value = (0.885, 0.872, 0.846, 1.0)

    ao_ramp = nt.nodes.new("ShaderNodeValToRGB")
    ao_ramp.color_ramp.elements[0].position = 0.30
    ao_ramp.color_ramp.elements[0].color = (0.56, 0.61, 0.68, 1.0)
    ao_ramp.color_ramp.elements[1].position = 0.96
    ao_ramp.color_ramp.elements[1].color = (1.0, 1.0, 1.0, 1.0)

    mix_col = nt.nodes.new("ShaderNodeMix")
    mix_col.data_type = "RGBA"
    mix_col.blend_type = "MULTIPLY"
    mix_col.inputs["Factor"].default_value = 0.88

    # 2. 程序化微细哑光陶瓷表面噪波（同时调制微粗糙度与极浅氧化微肌理凹凸）
    tex_coord = nt.nodes.new("ShaderNodeTexCoord")
    noise = nt.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 145.0
    noise.inputs["Detail"].default_value = 6.0
    noise.inputs["Roughness"].default_value = 0.62

    rough_map = nt.nodes.new("ShaderNodeMapRange")
    rough_map.inputs["From Min"].default_value = 0.28
    rough_map.inputs["From Max"].default_value = 0.72
    rough_map.inputs["To Min"].default_value = 0.24
    rough_map.inputs["To Max"].default_value = 0.35

    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.024
    bump.inputs["Distance"].default_value = 0.002

    bsdf.inputs["IOR"].default_value = 1.48
    if "Specular IOR Level" in bsdf.inputs:
        bsdf.inputs["Specular IOR Level"].default_value = 0.46
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.30
        bsdf.inputs["Coat Roughness"].default_value = 0.14
    if "Subsurface Weight" in bsdf.inputs:
        bsdf.inputs["Subsurface Weight"].default_value = 0.14
        bsdf.inputs["Subsurface Scale"].default_value = 0.028
        if "Subsurface Radius" in bsdf.inputs:
            bsdf.inputs["Subsurface Radius"].default_value = (1.0, 0.88, 0.74)

    nt.links.new(ao.outputs["AO"], ao_ramp.inputs["Fac"])
    nt.links.new(ao.outputs["Color"], mix_col.inputs["A"])
    nt.links.new(ao_ramp.outputs["Color"], mix_col.inputs["B"])
    nt.links.new(mix_col.outputs["Result"], bsdf.inputs["Base Color"])

    nt.links.new(tex_coord.outputs["Object"], noise.inputs["Vector"])
    nt.links.new(noise.outputs["Fac"], rough_map.inputs["Value"])
    nt.links.new(rough_map.outputs["Result"], bsdf.inputs["Roughness"])
    nt.links.new(noise.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])

    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat


def make_brushed_titanium_material(name: str) -> bpy.types.Material:
    """拉丝钛灰阳极氧化金属材质（用于面罩双倒角边框、耳轴底座、胸口框、手腕细环）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")

    tex_coord = nt.nodes.new("ShaderNodeTexCoord")
    mapping = nt.nodes.new("ShaderNodeMapping")
    # 沿单轴拉伸噪波模拟 CNC 精密切削拉丝纹路
    mapping.inputs["Scale"].default_value = (8.0, 95.0, 95.0)

    noise = nt.nodes.new("ShaderNodeTexNoise")
    noise.inputs["Scale"].default_value = 4.5
    noise.inputs["Detail"].default_value = 8.0
    noise.inputs["Roughness"].default_value = 0.58

    col_ramp = nt.nodes.new("ShaderNodeValToRGB")
    col_ramp.color_ramp.elements[0].position = 0.30
    col_ramp.color_ramp.elements[0].color = (0.24, 0.27, 0.31, 1.0)
    col_ramp.color_ramp.elements[1].position = 0.72
    col_ramp.color_ramp.elements[1].color = (0.37, 0.41, 0.46, 1.0)

    rough_map = nt.nodes.new("ShaderNodeMapRange")
    rough_map.inputs["From Min"].default_value = 0.25
    rough_map.inputs["From Max"].default_value = 0.75
    rough_map.inputs["To Min"].default_value = 0.19
    rough_map.inputs["To Max"].default_value = 0.33

    bump = nt.nodes.new("ShaderNodeBump")
    bump.inputs["Strength"].default_value = 0.035
    bump.inputs["Distance"].default_value = 0.0015

    bsdf.inputs["Metallic"].default_value = 0.90
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.22
        bsdf.inputs["Coat Roughness"].default_value = 0.16

    nt.links.new(tex_coord.outputs["Object"], mapping.inputs["Vector"])
    nt.links.new(mapping.outputs["Vector"], noise.inputs["Vector"])
    nt.links.new(noise.outputs["Fac"], col_ramp.inputs["Fac"])
    nt.links.new(col_ramp.outputs["Color"], bsdf.inputs["Base Color"])
    nt.links.new(noise.outputs["Fac"], rough_map.inputs["Value"])
    nt.links.new(rough_map.outputs["Result"], bsdf.inputs["Roughness"])
    nt.links.new(noise.outputs["Fac"], bump.inputs["Height"])
    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat


def make_ear_shell_material_v2(
    name: str,
) -> tuple[bpy.types.Material, bpy.types.Node, bpy.types.Node, bpy.types.Node, bpy.types.Node]:
    """折耳陶瓷渐变材质：支持耳尖柔光 + 唤醒态由耳根向耳尖推进的物理扫光脉冲。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    uv = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")

    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.interpolation = "B_SPLINE"
    ramp.color_ramp.elements[0].position = 0.48
    ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
    ramp.color_ramp.elements[1].position = 0.92
    ramp.color_ramp.elements[1].color = (1.0, 1.0, 1.0, 1.0)

    # 动态扫光高斯波包：exp(-((v - sweep_pos) / 0.14)^2) * sweep_amp
    sweep_pos = nt.nodes.new("ShaderNodeValue")
    sweep_pos.name = "SweepPos"
    sweep_pos.outputs[0].default_value = 0.8

    sweep_amp = nt.nodes.new("ShaderNodeValue")
    sweep_amp.name = "SweepAmp"
    sweep_amp.outputs[0].default_value = 0.0

    sub_v = nt.nodes.new("ShaderNodeMath")
    sub_v.operation = "SUBTRACT"
    abs_v = nt.nodes.new("ShaderNodeMath")
    abs_v.operation = "ABSOLUTE"
    sweep_range = nt.nodes.new("ShaderNodeMapRange")
    sweep_range.interpolation_type = "SMOOTHSTEP"
    sweep_range.clamp = True
    sweep_range.inputs["From Min"].default_value = 0.0
    sweep_range.inputs["From Max"].default_value = 0.18
    sweep_range.inputs["To Min"].default_value = 1.0
    sweep_range.inputs["To Max"].default_value = 0.0

    mul_sweep = nt.nodes.new("ShaderNodeMath")
    mul_sweep.operation = "MULTIPLY"

    base_strength = nt.nodes.new("ShaderNodeValue")
    base_strength.name = "BaseGlowStrength"
    base_strength.outputs[0].default_value = 2.6

    mul_base = nt.nodes.new("ShaderNodeMath")
    mul_base.operation = "MULTIPLY"

    add_emit = nt.nodes.new("ShaderNodeMath")
    add_emit.operation = "ADD"

    rgb_glow = nt.nodes.new("ShaderNodeRGB")
    rgb_glow.name = "GlowColor"
    rgb_glow.outputs[0].default_value = (0.14, 0.90, 1.0, 1.0)

    mix_base = nt.nodes.new("ShaderNodeMix")
    mix_base.data_type = "RGBA"
    mix_base.inputs["A"].default_value = (0.93, 0.92, 0.89, 1.0)

    bsdf.inputs["Roughness"].default_value = 0.28
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.28
        bsdf.inputs["Coat Roughness"].default_value = 0.14
    if "Subsurface Weight" in bsdf.inputs:
        bsdf.inputs["Subsurface Weight"].default_value = 0.16
        bsdf.inputs["Subsurface Scale"].default_value = 0.025

    nt.links.new(uv.outputs["UV"], sep.inputs["Vector"])
    nt.links.new(sep.outputs["Y"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], mix_base.inputs["Factor"])
    nt.links.new(rgb_glow.outputs["Color"], mix_base.inputs["B"])
    nt.links.new(mix_base.outputs["Result"], bsdf.inputs["Base Color"])

    nt.links.new(sep.outputs["Y"], sub_v.inputs[0])
    nt.links.new(sweep_pos.outputs["Value"], sub_v.inputs[1])
    nt.links.new(sub_v.outputs["Value"], abs_v.inputs[0])
    nt.links.new(abs_v.outputs["Value"], sweep_range.inputs["Value"])
    nt.links.new(sweep_range.outputs["Result"], mul_sweep.inputs[0])
    nt.links.new(sweep_amp.outputs["Value"], mul_sweep.inputs[1])

    nt.links.new(ramp.outputs["Color"], mul_base.inputs[0])
    nt.links.new(base_strength.outputs["Value"], mul_base.inputs[1])
    nt.links.new(mul_base.outputs["Value"], add_emit.inputs[0])
    nt.links.new(mul_sweep.outputs["Value"], add_emit.inputs[1])

    nt.links.new(rgb_glow.outputs["Color"], bsdf.inputs["Emission Color"])
    nt.links.new(add_emit.outputs["Value"], bsdf.inputs["Emission Strength"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat, rgb_glow, base_strength, sweep_pos, sweep_amp


def make_ear_diffuser_material(
    name: str,
) -> tuple[bpy.types.Material, bpy.types.Node, bpy.types.Node, bpy.types.Node, bpy.types.Node]:
    """折耳内侧磨砂半透导光腔材质：柔和透光基底 + 明显从耳根奔向耳尖的扫描亮波。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    uv = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")

    rgb_glow = nt.nodes.new("ShaderNodeRGB")
    rgb_glow.outputs[0].default_value = (0.14, 0.90, 1.0, 1.0)

    base_strength = nt.nodes.new("ShaderNodeValue")
    base_strength.outputs[0].default_value = 1.65

    sweep_pos = nt.nodes.new("ShaderNodeValue")
    sweep_pos.outputs[0].default_value = 0.5

    sweep_amp = nt.nodes.new("ShaderNodeValue")
    sweep_amp.outputs[0].default_value = 0.0

    # 从耳根到耳尖自然增强的柔和导光梯度
    grad_map = nt.nodes.new("ShaderNodeMapRange")
    grad_map.clamp = True
    grad_map.inputs["From Min"].default_value = 0.15
    grad_map.inputs["From Max"].default_value = 0.88
    grad_map.inputs["To Min"].default_value = 0.45
    grad_map.inputs["To Max"].default_value = 1.25

    mul_base = nt.nodes.new("ShaderNodeMath")
    mul_base.operation = "MULTIPLY"

    sub_v = nt.nodes.new("ShaderNodeMath")
    sub_v.operation = "SUBTRACT"
    abs_v = nt.nodes.new("ShaderNodeMath")
    abs_v.operation = "ABSOLUTE"
    sw_map = nt.nodes.new("ShaderNodeMapRange")
    sw_map.interpolation_type = "SMOOTHSTEP"
    sw_map.clamp = True
    sw_map.inputs["From Min"].default_value = 0.0
    sw_map.inputs["From Max"].default_value = 0.16
    sw_map.inputs["To Min"].default_value = 1.0
    sw_map.inputs["To Max"].default_value = 0.0

    mul_sw = nt.nodes.new("ShaderNodeMath")
    mul_sw.operation = "MULTIPLY"

    add_st = nt.nodes.new("ShaderNodeMath")
    add_st.operation = "ADD"

    bsdf.inputs["Roughness"].default_value = 0.42
    if "Subsurface Weight" in bsdf.inputs:
        bsdf.inputs["Subsurface Weight"].default_value = 0.45
        bsdf.inputs["Subsurface Scale"].default_value = 0.04
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.35
        bsdf.inputs["Coat Roughness"].default_value = 0.16

    nt.links.new(uv.outputs["UV"], sep.inputs["Vector"])
    nt.links.new(sep.outputs["Y"], grad_map.inputs["Value"])
    nt.links.new(grad_map.outputs["Result"], mul_base.inputs[0])
    nt.links.new(base_strength.outputs["Value"], mul_base.inputs[1])

    nt.links.new(sep.outputs["Y"], sub_v.inputs[0])
    nt.links.new(sweep_pos.outputs["Value"], sub_v.inputs[1])
    nt.links.new(sub_v.outputs["Value"], abs_v.inputs[0])
    nt.links.new(abs_v.outputs["Value"], sw_map.inputs["Value"])
    nt.links.new(sw_map.outputs["Result"], mul_sw.inputs[0])
    nt.links.new(sweep_amp.outputs["Value"], mul_sw.inputs[1])

    nt.links.new(mul_base.outputs["Value"], add_st.inputs[0])
    nt.links.new(mul_sw.outputs["Value"], add_st.inputs[1])

    nt.links.new(rgb_glow.outputs["Color"], bsdf.inputs["Base Color"])
    nt.links.new(rgb_glow.outputs["Color"], bsdf.inputs["Emission Color"])
    nt.links.new(add_st.outputs["Value"], bsdf.inputs["Emission Strength"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat, rgb_glow, base_strength, sweep_pos, sweep_amp


def make_visor_inner_screen_material(
    name: str, tex_path: Path
) -> tuple[bpy.types.Material, bpy.types.Image]:
    """内层微凹暗曜石微点阵发光屏材质（深邃极黑基底 + 清晰锐利 LED 发光层）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = (0.004, 0.007, 0.013, 1.0)
    bsdf.inputs["Roughness"].default_value = 0.34
    if "Specular IOR Level" in bsdf.inputs:
        bsdf.inputs["Specular IOR Level"].default_value = 0.22

    uv = nt.nodes.new("ShaderNodeTexCoord")
    tex_node = nt.nodes.new("ShaderNodeTexImage")
    img = bpy.data.images.load(str(tex_path), check_existing=False)
    tex_node.image = img
    tex_node.extension = "CLIP"

    bsdf.inputs["Emission Strength"].default_value = 3.15

    nt.links.new(uv.outputs["UV"], tex_node.inputs["Vector"])
    nt.links.new(tex_node.outputs["Color"], bsdf.inputs["Emission Color"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat, img


def make_visor_outer_crystal_glass_material(name: str) -> bpy.types.Material:
    """外层弧面透明水晶光学玻璃罩（真实菲涅尔折射反光 + 柔和棚拍微弧光带 + 绝不遮挡点阵表情）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    mix_shader = nt.nodes.new("ShaderNodeMixShader")
    trans = nt.nodes.new("ShaderNodeBsdfTransparent")
    trans.inputs["Color"].default_value = (0.96, 0.99, 1.0, 1.0)

    glossy = nt.nodes.new("ShaderNodeBsdfGlossy")
    glossy.inputs["Color"].default_value = (0.90, 0.97, 1.0, 1.0)
    # 柔和光学镀膜微粗糙度，将顶缘棚拍光柔化为丝滑高级渐层弧光，绝不产生硬白块挡眼
    glossy.inputs["Roughness"].default_value = 0.18

    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = 0.22

    fresnel_map = nt.nodes.new("ShaderNodeMapRange")
    fresnel_map.clamp = True
    fresnel_map.inputs["From Min"].default_value = 0.0
    fresnel_map.inputs["From Max"].default_value = 1.0
    fresnel_map.inputs["To Min"].default_value = 0.015
    fresnel_map.inputs["To Max"].default_value = 0.22

    # 极克制的弧顶渐层玻璃反光微带（紧贴玻璃最上弧缘，与金属倒角高光呼应，绝不侵入眼区）
    uv = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    comb_band = nt.nodes.new("ShaderNodeMath")
    comb_band.operation = "MULTIPLY_ADD"
    comb_band.inputs[1].default_value = -0.10
    top_ramp = nt.nodes.new("ShaderNodeValToRGB")
    top_ramp.color_ramp.interpolation = "EASE"
    top_ramp.color_ramp.elements[0].position = 0.80
    top_ramp.color_ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
    top_ramp.color_ramp.elements[1].position = 0.98
    top_ramp.color_ramp.elements[1].color = (0.12, 0.12, 0.12, 1.0)

    add_refl = nt.nodes.new("ShaderNodeMath")
    add_refl.operation = "ADD"
    add_refl.use_clamp = True

    nt.links.new(lw.outputs["Fresnel"], fresnel_map.inputs["Value"])
    nt.links.new(uv.outputs["UV"], sep.inputs["Vector"])
    nt.links.new(sep.outputs["X"], comb_band.inputs[0])
    nt.links.new(sep.outputs["Y"], comb_band.inputs[2])
    nt.links.new(comb_band.outputs["Value"], top_ramp.inputs["Fac"])
    nt.links.new(fresnel_map.outputs["Result"], add_refl.inputs[0])
    nt.links.new(top_ramp.outputs["Color"], add_refl.inputs[1])

    nt.links.new(add_refl.outputs["Value"], mix_shader.inputs["Fac"])
    nt.links.new(trans.outputs["BSDF"], mix_shader.inputs[1])
    nt.links.new(glossy.outputs["BSDF"], mix_shader.inputs[2])
    nt.links.new(mix_shader.outputs["Shader"], out.inputs["Surface"])
    return mat


def make_dynamic_accent_material(
    name: str,
    default_color: tuple[float, float, float, float] = (0.14, 0.90, 1.0, 1.0),
    default_strength: float = 3.2,
) -> tuple[bpy.types.Material, bpy.types.Node, bpy.types.Node]:
    """可动态变色与调光强的发光饰件材质（用于环形呼吸缝隙灯、胸口核心灯、掌心磁浮发光点）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    rgb = nt.nodes.new("ShaderNodeRGB")
    rgb.outputs[0].default_value = default_color
    val = nt.nodes.new("ShaderNodeValue")
    val.outputs[0].default_value = default_strength

    bsdf.inputs["Roughness"].default_value = 0.22
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.55
        bsdf.inputs["Coat Roughness"].default_value = 0.10

    nt.links.new(rgb.outputs["Color"], bsdf.inputs["Base Color"])
    nt.links.new(rgb.outputs["Color"], bsdf.inputs["Emission Color"])
    nt.links.new(val.outputs["Value"], bsdf.inputs["Emission Strength"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat, rgb, val


def make_translucent_glass_orb_material(name: str) -> bpy.types.Material:
    """思考态半透明折射水晶玻璃光球外壳材质（菲涅尔冰青折射光泽 + 极清透内部核可见）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    mix_sh = nt.nodes.new("ShaderNodeMixShader")
    trans = nt.nodes.new("ShaderNodeBsdfTransparent")
    trans.inputs["Color"].default_value = (0.58, 0.93, 1.0, 1.0)

    glossy = nt.nodes.new("ShaderNodeBsdfPrincipled")
    glossy.inputs["Base Color"].default_value = (0.12, 0.88, 1.0, 1.0)
    glossy.inputs["Roughness"].default_value = 0.05
    glossy.inputs["Emission Color"].default_value = (0.12, 0.88, 1.0, 1.0)
    glossy.inputs["Emission Strength"].default_value = 1.45

    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = 0.34
    map_r = nt.nodes.new("ShaderNodeMapRange")
    map_r.clamp = True
    map_r.inputs["From Min"].default_value = 0.0
    map_r.inputs["From Max"].default_value = 1.0
    map_r.inputs["To Min"].default_value = 0.06
    map_r.inputs["To Max"].default_value = 0.88

    nt.links.new(lw.outputs["Facing"], map_r.inputs["Value"])
    nt.links.new(map_r.outputs["Result"], mix_sh.inputs["Fac"])
    nt.links.new(trans.outputs["BSDF"], mix_sh.inputs[1])
    nt.links.new(glossy.outputs["BSDF"], mix_sh.inputs[2])
    nt.links.new(mix_sh.outputs["Shader"], out.inputs["Surface"])
    return mat


def make_sound_wave_material_v2(name: str) -> tuple[bpy.types.Material, bpy.types.Node]:
    """播报态立体半透明青色声波光弧材质（中心发光通透玻璃质感，可随脉冲调制亮度）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    add_sh = nt.nodes.new("ShaderNodeAddShader")
    trans = nt.nodes.new("ShaderNodeBsdfTransparent")
    trans.inputs["Color"].default_value = (0.75, 0.96, 1.0, 1.0)

    emit = nt.nodes.new("ShaderNodeEmission")
    emit.inputs["Color"].default_value = (0.18, 0.94, 1.0, 1.0)

    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = 0.36
    # 边缘微亮、中心清透的立体光弧能量分布
    edge_map = nt.nodes.new("ShaderNodeMapRange")
    edge_map.clamp = True
    edge_map.inputs["From Min"].default_value = 0.0
    edge_map.inputs["From Max"].default_value = 1.0
    edge_map.inputs["To Min"].default_value = 0.55
    edge_map.inputs["To Max"].default_value = 1.50

    strength_node = nt.nodes.new("ShaderNodeValue")
    strength_node.outputs[0].default_value = 2.6

    mul_s = nt.nodes.new("ShaderNodeMath")
    mul_s.operation = "MULTIPLY"

    nt.links.new(lw.outputs["Facing"], edge_map.inputs["Value"])
    nt.links.new(edge_map.outputs["Result"], mul_s.inputs[0])
    nt.links.new(strength_node.outputs["Value"], mul_s.inputs[1])
    nt.links.new(mul_s.outputs["Value"], emit.inputs["Strength"])
    nt.links.new(trans.outputs["BSDF"], add_sh.inputs[0])
    nt.links.new(emit.outputs["Emission"], add_sh.inputs[1])
    nt.links.new(add_sh.outputs["Shader"], out.inputs["Surface"])
    return mat, strength_node


def make_shield_hex_holo_material(
    name: str, hex_tex_path: Path
) -> tuple[bpy.types.Material, bpy.types.Node]:
    """V2 高危审批 3D 琥珀金全息盾面材质（清晰正六边形科技蜂窝网格 + 移动高亮扫描光束）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    mix_sh = nt.nodes.new("ShaderNodeMixShader")
    trans = nt.nodes.new("ShaderNodeBsdfTransparent")
    trans.inputs["Color"].default_value = (1.0, 0.84, 0.45, 1.0)

    emit = nt.nodes.new("ShaderNodeEmission")

    uv = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    tex = nt.nodes.new("ShaderNodeTexImage")
    img = bpy.data.images.load(str(hex_tex_path), check_existing=False)
    tex.image = img
    tex.extension = "CLIP"

    sep_rgb = nt.nodes.new("ShaderNodeSeparateColor")

    # 动态全息扫描光束：沿盾面从上向下斜向扫过的高亮暖金光带
    scan_pos = nt.nodes.new("ShaderNodeValue")
    scan_pos.name = "ShieldScanPos"
    scan_pos.outputs[0].default_value = 0.5

    diag = nt.nodes.new("ShaderNodeMath")
    diag.operation = "MULTIPLY_ADD"
    diag.inputs[1].default_value = 0.25

    sub_s = nt.nodes.new("ShaderNodeMath")
    sub_s.operation = "SUBTRACT"
    abs_s = nt.nodes.new("ShaderNodeMath")
    abs_s.operation = "ABSOLUTE"

    scan_band = nt.nodes.new("ShaderNodeMapRange")
    scan_band.interpolation_type = "SMOOTHSTEP"
    scan_band.clamp = True
    scan_band.inputs["From Min"].default_value = 0.0
    scan_band.inputs["From Max"].default_value = 0.075
    scan_band.inputs["To Min"].default_value = 1.0
    scan_band.inputs["To Max"].default_value = 0.0

    # 扫描光带与六边形网格叠加出温润琥珀流光（避免 AgX 过曝成死白横杠）
    mix_col = nt.nodes.new("ShaderNodeMix")
    mix_col.data_type = "RGBA"
    mix_col.inputs["A"].default_value = (1.00, 0.56, 0.05, 1.0)
    mix_col.inputs["B"].default_value = (1.00, 0.86, 0.34, 1.0)

    max_hi = nt.nodes.new("ShaderNodeMath")
    max_hi.operation = "MAXIMUM"

    # 发光强度 = 基础网格能量 + 扫描光束高能增量
    mul_base = nt.nodes.new("ShaderNodeMath")
    mul_base.operation = "MULTIPLY"
    mul_base.inputs[1].default_value = 2.45

    mul_scan = nt.nodes.new("ShaderNodeMath")
    mul_scan.operation = "MULTIPLY"
    mul_scan.inputs[1].default_value = 2.25

    add_str = nt.nodes.new("ShaderNodeMath")
    add_str.operation = "ADD"

    # 半透明混合系数：六边形亮线和扫描光束几乎不透明发光，网格内部清澈半透
    alpha_map = nt.nodes.new("ShaderNodeMapRange")
    alpha_map.clamp = True
    alpha_map.inputs["From Min"].default_value = 0.0
    alpha_map.inputs["From Max"].default_value = 1.0
    alpha_map.inputs["To Min"].default_value = 0.34
    alpha_map.inputs["To Max"].default_value = 0.94

    alpha_add = nt.nodes.new("ShaderNodeMath")
    alpha_add.operation = "ADD"
    alpha_add.use_clamp = True

    nt.links.new(uv.outputs["UV"], tex.inputs["Vector"])
    nt.links.new(uv.outputs["UV"], sep.inputs["Vector"])
    nt.links.new(tex.outputs["Color"], sep_rgb.inputs["Color"])

    nt.links.new(sep.outputs["X"], diag.inputs[0])
    nt.links.new(sep.outputs["Y"], diag.inputs[2])
    nt.links.new(diag.outputs["Value"], sub_s.inputs[0])
    nt.links.new(scan_pos.outputs["Value"], sub_s.inputs[1])
    nt.links.new(sub_s.outputs["Value"], abs_s.inputs[0])
    nt.links.new(abs_s.outputs["Value"], scan_band.inputs["Value"])

    nt.links.new(sep_rgb.outputs["Blue"], max_hi.inputs[0])
    nt.links.new(scan_band.outputs["Result"], max_hi.inputs[1])
    nt.links.new(max_hi.outputs["Value"], mix_col.inputs["Factor"])
    nt.links.new(mix_col.outputs["Result"], emit.inputs["Color"])

    nt.links.new(sep_rgb.outputs["Red"], mul_base.inputs[0])
    nt.links.new(scan_band.outputs["Result"], mul_scan.inputs[0])
    nt.links.new(mul_base.outputs["Value"], add_str.inputs[0])
    nt.links.new(mul_scan.outputs["Value"], add_str.inputs[1])
    nt.links.new(add_str.outputs["Value"], emit.inputs["Strength"])

    nt.links.new(sep_rgb.outputs["Red"], alpha_map.inputs["Value"])
    nt.links.new(alpha_map.outputs["Result"], alpha_add.inputs[0])
    nt.links.new(scan_band.outputs["Result"], alpha_add.inputs[1])
    nt.links.new(alpha_add.outputs["Value"], mix_sh.inputs["Fac"])

    nt.links.new(trans.outputs["BSDF"], mix_sh.inputs[1])
    nt.links.new(emit.outputs["Emission"], mix_sh.inputs[2])
    nt.links.new(mix_sh.outputs["Shader"], out.inputs["Surface"])
    return mat, scan_pos


def make_emissive_prop_material(
    name: str,
    base_rgba: tuple[float, float, float, float],
    emit_rgba: tuple[float, float, float, float],
    strength: float,
    metallic: float = 0.0,
    roughness: float = 0.14,
) -> bpy.types.Material:
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = base_rgba
    bsdf.inputs["Metallic"].default_value = metallic
    bsdf.inputs["Roughness"].default_value = roughness
    if "Coat Weight" in bsdf.inputs:
        bsdf.inputs["Coat Weight"].default_value = 0.72
        bsdf.inputs["Coat Roughness"].default_value = 0.08
    bsdf.inputs["Emission Color"].default_value = emit_rgba
    bsdf.inputs["Emission Strength"].default_value = strength
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    return mat


def make_hover_ring_shadow_material(
    name: str,
) -> tuple[bpy.types.Material, bpy.types.Node, bpy.types.Node]:
    """创建机身下方克制高级的微弱环状能量悬浮影（中心柔和泛光 + 精致外细光环，外缘严格归零）。"""
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    add_sh = nt.nodes.new("ShaderNodeAddShader")
    trans = nt.nodes.new("ShaderNodeBsdfTransparent")
    emit = nt.nodes.new("ShaderNodeEmission")

    coord = nt.nodes.new("ShaderNodeTexCoord")
    vlen = nt.nodes.new("ShaderNodeVectorMath")
    vlen.operation = "LENGTH"

    # 圆盘真实半径 0.56，先归一化到 [0, 1]
    norm_r = nt.nodes.new("ShaderNodeMath")
    norm_r.operation = "DIVIDE"
    norm_r.inputs[1].default_value = 0.56

    # 曲线设计：内圈极柔弱核心微影 + r≈0.62 处一道克制精致的细能量悬浮环 + r>=0.90 严格归零
    ring_ramp = nt.nodes.new("ShaderNodeValToRGB")
    ring_ramp.color_ramp.interpolation = "B_SPLINE"
    e0 = ring_ramp.color_ramp.elements[0]
    e0.position = 0.0
    e0.color = (0.28, 0.28, 0.28, 1.0)
    e1 = ring_ramp.color_ramp.elements[1]
    e1.position = 0.90
    e1.color = (0.0, 0.0, 0.0, 1.0)
    em1 = ring_ramp.color_ramp.elements.new(0.42)
    em1.color = (0.10, 0.10, 0.10, 1.0)
    em2 = ring_ramp.color_ramp.elements.new(0.62)
    em2.color = (0.95, 0.95, 0.95, 1.0)
    em3 = ring_ramp.color_ramp.elements.new(0.76)
    em3.color = (0.14, 0.14, 0.14, 1.0)

    col_node = nt.nodes.new("ShaderNodeRGB")
    col_node.outputs[0].default_value = (0.14, 0.90, 1.0, 1.0)

    strength_node = nt.nodes.new("ShaderNodeValue")
    strength_node.outputs[0].default_value = 0.62

    mul_s = nt.nodes.new("ShaderNodeMath")
    mul_s.operation = "MULTIPLY"

    nt.links.new(coord.outputs["Object"], vlen.inputs[0])
    nt.links.new(vlen.outputs["Value"], norm_r.inputs[0])
    nt.links.new(norm_r.outputs["Value"], ring_ramp.inputs["Fac"])
    nt.links.new(ring_ramp.outputs["Color"], mul_s.inputs[0])
    nt.links.new(strength_node.outputs["Value"], mul_s.inputs[1])
    nt.links.new(col_node.outputs["Color"], emit.inputs["Color"])
    nt.links.new(mul_s.outputs["Value"], emit.inputs["Strength"])
    nt.links.new(trans.outputs["BSDF"], add_sh.inputs[0])
    nt.links.new(emit.outputs["Emission"], add_sh.inputs[1])
    nt.links.new(add_sh.outputs["Shader"], out.inputs["Surface"])
    return mat, col_node, strength_node


# ---------------- V2 Cycles Metal 光线追踪场景与虚拟摄影棚构建 ----------------


def configure_render_engine(scene: bpy.types.Scene, engine: str, samples: int) -> str:
    """配置 Cycles Metal GPU 光线追踪（或兼容回退），返回实际启用的渲染后端说明。"""
    if engine == "cycles":
        scene.render.engine = "CYCLES"
        device_desc = "CYCLES_CPU"
        try:
            prefs = bpy.context.preferences.addons["cycles"].preferences
            prefs.compute_device_type = "METAL"
            prefs.refresh_devices()
            metal_found = False
            for dev in prefs.devices:
                if dev.type == "METAL":
                    dev.use = True
                    metal_found = True
                    device_desc = f"CYCLES_METAL({dev.name})"
                else:
                    dev.use = False
            scene.cycles.device = "GPU" if metal_found else "CPU"
        except Exception:
            scene.cycles.device = "CPU"

        scene.cycles.samples = samples
        scene.cycles.seed = 42
        scene.cycles.use_animated_seed = False
        scene.cycles.use_adaptive_sampling = True
        scene.cycles.adaptive_threshold = 0.018
        scene.cycles.use_denoising = True
        if hasattr(scene.cycles, "denoising_input_passes"):
            try:
                scene.cycles.denoising_input_passes = "RGB_ALBEDO_NORMAL"
            except Exception:
                pass
        scene.cycles.max_bounces = 8
        scene.cycles.diffuse_bounces = 4
        scene.cycles.glossy_bounces = 4
        scene.cycles.transmission_bounces = 6
        scene.cycles.transparent_max_bounces = 8
        scene.cycles.volume_bounces = 0
        scene.cycles.sample_clamp_direct = 12.0
        scene.cycles.sample_clamp_indirect = 7.0
        scene.cycles.caustics_reflective = False
        scene.cycles.caustics_refractive = False
        # 严禁开启持久数据缓存，确保每帧重载动态点阵贴图 100% 实时生效
        scene.render.use_persistent_data = False
        return device_desc

    scene.render.engine = "BLENDER_EEVEE"
    if hasattr(scene, "eevee"):
        if hasattr(scene.eevee, "taa_render_samples"):
            scene.eevee.taa_render_samples = samples
        if hasattr(scene.eevee, "use_shadows"):
            scene.eevee.use_shadows = True
    return "BLENDER_EEVEE"


def build_bod_scene(
    work_dir: Path, resolution: int, samples: int, engine: str = "cycles"
) -> dict[str, object]:
    """构建完整 V2 电影级潮玩胶囊灵体 Bod 场景并返回动画控制句柄。"""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    backend_desc = configure_render_engine(scene, engine=engine, samples=samples)
    print(f"[渲染后端] {backend_desc} | {resolution}x{resolution} | samples={samples}", flush=True)

    scene.render.resolution_x = resolution
    scene.render.resolution_y = resolution
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGB"
    scene.render.film_transparent = False

    # 电影级 AgX 色彩管理：丝滑压制高光过曝，让哑光陶瓷与霓虹辉光层次极其高级
    try:
        scene.view_settings.view_transform = "AgX"
        scene.view_settings.look = "AgX - Medium High Contrast"
    except Exception:
        scene.view_settings.view_transform = "Filmic"
        scene.view_settings.look = "None"
    scene.view_settings.exposure = -0.02
    scene.view_settings.gamma = 1.0

    # 纯黑 AMOLED 背景世界（0 溢出，确保微雪圆屏四角绝对纯黑）
    world = bpy.data.worlds.new("PureBlackWorld")
    scene.world = world
    w_nt = world.node_tree
    w_nt.nodes.clear()
    w_bg = w_nt.nodes.new("ShaderNodeBackground")
    w_bg.inputs["Color"].default_value = (0.0, 0.0, 0.0, 1.0)
    w_bg.inputs["Strength"].default_value = 0.0
    w_out = w_nt.nodes.new("ShaderNodeOutputWorld")
    w_nt.links.new(w_bg.outputs["Background"], w_out.inputs["Surface"])

    # 主摄影机：精准 56mm 焦段，优雅居中留白，确保全部 6 态道具舒展落在圆屏安全区
    cam_data = bpy.data.cameras.new("MainCamera")
    cam_data.lens = 56.0
    cam_data.sensor_width = 36.0
    cam_obj = bpy.data.objects.new("MainCamera", cam_data)
    bpy.context.collection.objects.link(cam_obj)
    cam_obj.location = (0.0, -5.32, 0.14)
    direction = Vector((0.0, 0.0, 0.05)) - cam_obj.location
    cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
    scene.camera = cam_obj

    # 虚拟摄影棚多面柔光箱（RECTANGLE/DISK 混合，全部设置 visible_camera=False 保纯黑背景）
    def add_softbox(
        lname: str,
        loc: tuple[float, float, float],
        target: tuple[float, float, float],
        energy: float,
        shape: str,
        size: float,
        size_y: float,
        color: tuple[float, float, float],
        *,
        glossy: bool = True,
        diffuse: bool = True,
        spread_deg: float = 115.0,
    ) -> bpy.types.Object:
        ld = bpy.data.lights.new(lname, type="AREA")
        ld.shape = shape
        ld.energy = energy
        ld.size = size
        if shape == "RECTANGLE":
            ld.size_y = size_y
        ld.color = color
        if hasattr(ld, "spread"):
            ld.spread = math.radians(spread_deg)
        lo = bpy.data.objects.new(lname, ld)
        bpy.context.collection.objects.link(lo)
        lo.location = loc
        dvec = Vector(target) - lo.location
        lo.rotation_euler = dvec.to_track_quat("-Z", "Y").to_euler()
        if hasattr(lo, "visible_camera"):
            lo.visible_camera = False
        if hasattr(lo, "visible_glossy"):
            lo.visible_glossy = glossy
        if hasattr(lo, "visible_diffuse"):
            lo.visible_diffuse = diffuse
        return lo

    # 1. 顶左大面积暖白主柔光盘（仅漫反射塑形陶瓷温润渐变，彻底杜绝玻璃正中出现白圆斑挡眼！）
    add_softbox(
        "StudioKeyTopLeft",
        (-2.45, -2.15, 3.20),
        (0.0, 0.0, 0.08),
        96.0,
        "DISK",
        2.65,
        2.65,
        (1.0, 0.972, 0.935),
        glossy=False,
        spread_deg=110.0,
    )
    # 1b. 顶上方专用棚拍玻璃弧光灯条（仅镜面反射，在外层玻璃最顶部与金属边框拉出干净弧形高光带）
    add_softbox(
        "StudioGlassTopStrip",
        (-0.20, -0.35, 4.75),
        (0.0, 0.0, 0.36),
        42.0,
        "RECTANGLE",
        3.1,
        0.38,
        (0.94, 0.98, 1.0),
        glossy=True,
        diffuse=False,
        spread_deg=78.0,
    )
    # 2. 右侧偏后冷青轮廓灯箱（关闭镜面反射避免大偏转时在面罩右眼区扫出死白块，专注塑形陶瓷渐变）
    add_softbox(
        "StudioRimRight",
        (3.05, 0.10, 1.65),
        (0.0, 0.0, 0.12),
        84.0,
        "DISK",
        2.2,
        2.2,
        (0.80, 0.93, 1.0),
        glossy=False,
        spread_deg=95.0,
    )
    # 3. 左后柔光轮廓箱（关闭镜面反射彻底杜绝侧身举盾/思考时左玻璃出现遮眼大白斑）
    add_softbox(
        "StudioRimLeftBack",
        (-2.85, 1.05, 1.45),
        (0.0, 0.0, 0.05),
        76.0,
        "DISK",
        2.2,
        2.2,
        (0.86, 0.96, 1.0),
        glossy=False,
        spread_deg=105.0,
    )
    # 3b. 顶后双侧精致细高光条（仅镜面反射、高位偏后，只提亮拉丝金属边框外沿与阻尼耳轴，避开眼区）
    add_softbox(
        "StudioBezelEdgeRimR",
        (2.35, 1.75, 2.75),
        (0.0, 0.0, 0.30),
        34.0,
        "RECTANGLE",
        0.45,
        2.1,
        (0.84, 0.95, 1.0),
        glossy=True,
        diffuse=False,
        spread_deg=75.0,
    )
    add_softbox(
        "StudioBezelEdgeRimL",
        (-2.35, 1.75, 2.75),
        (0.0, 0.0, 0.30),
        30.0,
        "RECTANGLE",
        0.45,
        2.1,
        (0.88, 0.96, 1.0),
        glossy=True,
        diffuse=False,
        spread_deg=75.0,
    )
    # 4. 顶后细高光发丝灯（提亮双折耳顶缘与阻尼转轴金属倒角）
    add_softbox(
        "StudioTopHair",
        (0.15, 0.95, 3.25),
        (0.0, 0.0, 0.65),
        48.0,
        "DISK",
        1.8,
        1.8,
        (0.96, 0.98, 1.0),
        glossy=True,
        spread_deg=100.0,
    )
    # 5. 底部主题色柔和反射灯箱（克制润色陶瓷下腹，绝不把下腹冲白丢失分模缝立体感）
    under_light = add_softbox(
        "StudioUnderBounce",
        (0.0, -0.75, -2.05),
        (0.0, 0.0, -0.35),
        38.0,
        "DISK",
        1.6,
        1.6,
        (0.14, 0.90, 1.0),
        glossy=False,
        spread_deg=115.0,
    )
    # 6. 正面柔和低能量漫反射补光（关闭镜面反射，确保面罩玻璃保持深邃通透）
    add_softbox(
        "StudioFrontFill",
        (0.0, -4.1, -0.15),
        (0.0, 0.0, 0.0),
        22.0,
        "DISK",
        3.2,
        3.2,
        (0.97, 0.98, 1.0),
        glossy=False,
        spread_deg=130.0,
    )
    # 7. 高危审批盾牌暖琥珀动态局部点光（把温暖的琥珀金光影洒满右颊陶瓷与玻璃面罩）
    shield_light_data = bpy.data.lights.new("ShieldPointLight", type="POINT")
    shield_light_data.energy = 0.0
    shield_light_data.shadow_soft_size = 0.28
    shield_light_data.color = (1.0, 0.64, 0.10)
    shield_light = bpy.data.objects.new("ShieldPointLight", shield_light_data)
    bpy.context.collection.objects.link(shield_light)
    shield_light.location = (0.70, -0.48, 0.14)

    root = bpy.data.objects.new("BodRoot", None)
    bpy.context.collection.objects.link(root)

    # 纹理工作路径
    face_tex_path = work_dir / "_live_face_led_v2.png"
    hex_tex_path = work_dir / "_shield_hex_v2.png"
    render_face_led_texture(face_tex_path, "idle", 0.0)
    render_shield_hex_texture(hex_tex_path)

    # 构建 V2 全套物理微肌理材质
    mat_ceramic = make_ceramic_material_v2("MatCeramicV2")
    mat_titanium = make_brushed_titanium_material("MatTitaniumV2")
    mat_ear, ear_glow_col, ear_base_str, ear_sw_pos, ear_sw_amp = make_ear_shell_material_v2(
        "MatEarShellV2"
    )
    (
        mat_ear_diff,
        ear_diff_col,
        ear_diff_str,
        ear_diff_sw_pos,
        ear_diff_sw_amp,
    ) = make_ear_diffuser_material("MatEarDiffuserV2")
    mat_visor_inner, face_img = make_visor_inner_screen_material("MatVisorInnerV2", face_tex_path)
    mat_visor_glass = make_visor_outer_crystal_glass_material("MatVisorCrystalGlassV2")
    mat_accent, accent_col, accent_str = make_dynamic_accent_material(
        "MatAccentGlowV2", default_color=(0.14, 0.90, 1.0, 1.0), default_strength=3.4
    )
    mat_orb_glass = make_translucent_glass_orb_material("MatThinkOrbGlassV2")
    mat_orb_core = make_emissive_prop_material(
        "MatThinkOrbCoreV2",
        (0.32, 0.96, 1.0, 1.0),
        (0.16, 0.92, 1.0, 1.0),
        3.2,
        roughness=0.06,
    )
    mat_orb_ring = make_emissive_prop_material(
        "MatThinkOrbRingV2",
        (0.80, 0.98, 1.0, 1.0),
        (0.35, 0.95, 1.0, 1.0),
        2.6,
        metallic=0.3,
        roughness=0.14,
    )
    mat_wave, wave_strength = make_sound_wave_material_v2("MatSoundWaveV2")
    mat_shield_frame = make_emissive_prop_material(
        "MatShieldFrameV2",
        (0.95, 0.64, 0.16, 1.0),
        (1.00, 0.58, 0.08, 1.0),
        0.55,
        metallic=0.88,
        roughness=0.20,
    )
    mat_shield_hex, shield_scan_pos = make_shield_hex_holo_material(
        "MatShieldHexV2", hex_tex_path
    )
    mat_shield_inrim = make_emissive_prop_material(
        "MatShieldInnerRimV2",
        (1.00, 0.86, 0.36, 1.0),
        (1.00, 0.78, 0.20, 1.0),
        3.1,
        metallic=0.40,
        roughness=0.12,
    )
    mat_star_gold = make_emissive_prop_material(
        "MatStarDiamondGoldV2",
        (1.00, 0.80, 0.22, 1.0),
        (1.00, 0.74, 0.14, 1.0),
        3.2,
        metallic=0.55,
        roughness=0.08,
    )
    mat_star_cyan = make_emissive_prop_material(
        "MatStarDiamondCyanV2",
        (0.36, 0.96, 1.0, 1.0),
        (0.24, 0.94, 1.0, 1.0),
        3.2,
        metallic=0.45,
        roughness=0.08,
    )
    mat_star_white = make_emissive_prop_material(
        "MatStarDiamondWhiteV2",
        (0.96, 0.99, 1.0, 1.0),
        (0.88, 0.96, 1.0, 1.0),
        3.6,
        metallic=0.35,
        roughness=0.06,
    )

    # ---- 装配胶囊灵体 Bod V2 ----
    body = create_capsule_body("BodBody")
    body.data.materials.append(mat_ceramic)
    body.parent = root

    # 面罩拉丝钛灰双倒角金属边框 + 极细环形呼吸缝隙灯带
    bezel = create_visor_chamfer_bezel("BodBezel")
    bezel.data.materials.append(mat_titanium)
    bezel.parent = body

    seam_ring = create_visor_seam_light_ring("BodSeamRing")
    seam_ring.data.materials.append(mat_accent)
    seam_ring.parent = body

    # 双层光学玻璃面罩：内层深邃微凹点阵屏 + 外层弧面水晶玻璃罩
    visor_inner = create_visor_curved_panel("BodVisorInner", scale_xy=0.968, y_bias=-0.022)
    visor_inner.data.materials.append(mat_visor_inner)
    visor_inner.parent = body

    visor_glass = create_visor_curved_panel(
        "BodVisorGlass", scale_xy=0.992, y_bias=0.014, dome_extra=0.018
    )
    visor_glass.data.materials.append(mat_visor_glass)
    visor_glass.parent = body
    # 关键光学设定：外层弧面玻璃绝不投射暗影阻挡内屏与缝隙发光
    if hasattr(visor_glass, "visible_shadow"):
        visor_glass.visible_shadow = False

    # 胸口微凹发光核心灯组件
    chest_frame, chest_core = create_chest_core_assembly("BodChestCore")
    chest_frame.data.materials.append(mat_titanium)
    chest_core.data.materials.append(mat_accent)
    chest_frame.parent = body
    chest_core.parent = body

    # 双折耳圆球阻尼转轴底座 + 带内侧导光腔的折耳本体
    ear_l_collar, ear_l_ball = create_ear_joint_base("BodEarJointL", side=-1.0)
    ear_l_collar.data.materials.append(mat_titanium)
    ear_l_ball.data.materials.append(mat_titanium)
    ear_l_collar.parent = body
    ear_l_ball.parent = body
    ear_l_collar.location = (-0.30, -0.02, 0.77)
    ear_l_ball.location = (-0.30, -0.02, 0.785)

    ear_l, ear_l_diff = create_floppy_ear("BodEarL", side=-1.0)
    ear_l.data.materials.append(mat_ear)
    ear_l_diff.data.materials.append(mat_ear_diff)
    ear_l.parent = ear_l_ball
    ear_l.location = (0.0, 0.0, 0.0)

    ear_r_collar, ear_r_ball = create_ear_joint_base("BodEarJointR", side=1.0)
    ear_r_collar.data.materials.append(mat_titanium)
    ear_r_ball.data.materials.append(mat_titanium)
    ear_r_collar.parent = body
    ear_r_ball.parent = body
    ear_r_collar.location = (0.30, -0.02, 0.77)
    ear_r_ball.location = (0.30, -0.02, 0.785)

    ear_r, ear_r_diff = create_floppy_ear("BodEarR", side=1.0)
    ear_r.data.materials.append(mat_ear)
    ear_r_diff.data.materials.append(mat_ear_diff)
    ear_r.parent = ear_r_ball
    ear_r.location = (0.0, 0.0, 0.0)

    # 悬浮小圆手（含手腕拉丝金属细环 + 掌心磁浮发光小圆点）
    hand_l, hand_l_ring, hand_l_dot = create_floating_hand("BodHandL", side=-1.0)
    hand_l.data.materials.append(mat_ceramic)
    hand_l_ring.data.materials.append(mat_titanium)
    hand_l_dot.data.materials.append(mat_accent)
    hand_l.parent = root

    hand_r, hand_r_ring, hand_r_dot = create_floating_hand("BodHandR", side=1.0)
    hand_r.data.materials.append(mat_ceramic)
    hand_r_ring.data.materials.append(mat_titanium)
    hand_r_dot.data.materials.append(mat_accent)
    hand_r.parent = root

    # ---- V2 升级 3D 状态道具 ----
    # 1. 云端思考：3 颗半透明折射水晶玻璃思考光球（含内发光核与赤道微环，精准收束在圆屏安全区内）
    bubbles: list[tuple[bpy.types.Object, bpy.types.Object, bpy.types.Object]] = []
    for idx, rad in enumerate((0.062, 0.088, 0.116)):
        o_g, o_c, o_r = create_thinking_glass_orb(f"ThinkOrb_{idx}", radius=rad)
        o_g.data.materials.append(mat_orb_glass)
        o_c.data.materials.append(mat_orb_core)
        o_r.data.materials.append(mat_orb_ring)
        if hasattr(o_g, "visible_shadow"):
            o_g.visible_shadow = False
        bubbles.append((o_g, o_c, o_r))

    # 2. 语音播报：3 层立体半透明青色声波光弧
    waves: list[bpy.types.Object] = []
    for idx, (rad, span) in enumerate(((0.16, 62.0), (0.27, 70.0), (0.38, 78.0))):
        w_obj = create_sound_arc_v2(f"SoundWave_{idx}", radius=rad, tube_r=0.021, span_deg=span)
        w_obj.data.materials.append(mat_wave)
        if hasattr(w_obj, "visible_shadow"):
            w_obj.visible_shadow = False
        waves.append(w_obj)

    # 3. 高危审批：3D 琥珀金全息盾牌（拉丝金属镶边 + 六边形科技蜂窝网格 + 扫描光束）
    shield_frame, shield_hex, shield_inrim = create_energy_shield_v2("AlertShieldV2")
    shield_frame.data.materials.append(mat_shield_frame)
    shield_hex.data.materials.append(mat_shield_hex)
    shield_inrim.data.materials.append(mat_shield_inrim)
    for sh_part in (shield_frame, shield_hex, shield_inrim):
        if hasattr(sh_part, "visible_shadow"):
            sh_part.visible_shadow = False

    # 4. 欢呼庆祝：8 颗多层大小立体切面钻石星芒（金/青/白钻三色错落，尺寸精准匹配圆屏安全圆）
    star_defs = (
        (0.148, 4, mat_star_gold),
        (0.140, 4, mat_star_cyan),
        (0.124, 4, mat_star_gold),
        (0.120, 4, mat_star_cyan),
        (0.090, 6, mat_star_white),
        (0.086, 6, mat_star_gold),
        (0.072, 4, mat_star_cyan),
        (0.068, 4, mat_star_white),
    )
    stars: list[bpy.types.Object] = []
    for idx, (rad, pts, s_mat) in enumerate(star_defs):
        st = create_diamond_star(f"DiamondStar_{idx}", radius=rad, points=pts)
        st.data.materials.append(s_mat)
        if hasattr(st, "visible_shadow"):
            st.visible_shadow = False
        stars.append(st)

    # 5. 机身下方克制高级的微弱环状能量悬浮影（水平透视椭圆环，严格收束在安全圆内零四角溢出）
    bm_halo = bmesh.new()
    bmesh.ops.create_circle(bm_halo, cap_ends=True, radius=0.56, segments=64)
    m_halo = bpy.data.meshes.new("UnderHoverRing")
    bm_halo.to_mesh(m_halo)
    bm_halo.free()
    halo = bpy.data.objects.new("UnderHoverRing", m_halo)
    bpy.context.collection.objects.link(halo)
    halo.location = (0.0, 0.04, -1.03)
    # 水平面微倾 16° 呈现极其优雅的透视磁悬浮椭圆光环，而非竖直圆盘
    halo.rotation_euler = (math.radians(16.0), 0.0, 0.0)
    mat_halo, halo_col, halo_str = make_hover_ring_shadow_material("MatUnderHoverRingV2")
    halo.data.materials.append(mat_halo)
    if hasattr(halo, "visible_shadow"):
        halo.visible_shadow = False

    # 合成器：极其克制干净的径向电影级软 Bloom（绝无十字条纹，绝不溢亮四角）
    c_tree = getattr(scene, "compositing_node_group", None)
    if c_tree is None:
        c_tree = bpy.data.node_groups.new("BodCompV2", "CompositorNodeTree")
        scene.compositing_node_group = c_tree
    c_tree.nodes.clear()
    if hasattr(c_tree, "interface"):
        c_tree.interface.clear()
        c_tree.interface.new_socket(name="Image", in_out="OUTPUT", socket_type="NodeSocketColor")

    rl = c_tree.nodes.new("CompositorNodeRLayers")
    glare = c_tree.nodes.new("CompositorNodeGlare")
    if "Type" in glare.inputs:
        glare.inputs["Type"].default_value = "Bloom"
    elif hasattr(glare, "glare_type"):
        glare.glare_type = "BLOOM"
    if "Quality" in glare.inputs:
        glare.inputs["Quality"].default_value = "High"
    if "Threshold" in glare.inputs:
        glare.inputs["Threshold"].default_value = 1.25
    if "Strength" in glare.inputs:
        glare.inputs["Strength"].default_value = 0.28
    elif "Mix" in glare.inputs:
        glare.inputs["Mix"].default_value = -0.65
    if "Size" in glare.inputs:
        try:
            glare.inputs["Size"].default_value = 0.58
        except TypeError:
            glare.inputs["Size"].default_value = 5

    comp_out = c_tree.nodes.new("NodeGroupOutput")
    c_tree.links.new(rl.outputs["Image"], glare.inputs["Image"])
    c_tree.links.new(glare.outputs["Image"], comp_out.inputs["Image"])

    return {
        "scene": scene,
        "root": root,
        "body": body,
        "ear_l": ear_l,
        "ear_r": ear_r,
        "ear_l_ball": ear_l_ball,
        "ear_r_ball": ear_r_ball,
        "hand_l": hand_l,
        "hand_r": hand_r,
        "bubbles": bubbles,
        "waves": waves,
        "wave_strength": wave_strength,
        "shield_frame": shield_frame,
        "shield_hex": shield_hex,
        "shield_inrim": shield_inrim,
        "shield_scan_pos": shield_scan_pos,
        "stars": stars,
        "halo": halo,
        "halo_color": halo_col,
        "halo_strength": halo_str,
        "under_light": under_light,
        "shield_light": shield_light,
        "ear_glow_col": ear_glow_col,
        "ear_base_str": ear_base_str,
        "ear_sw_pos": ear_sw_pos,
        "ear_sw_amp": ear_sw_amp,
        "ear_diff_col": ear_diff_col,
        "ear_diff_str": ear_diff_str,
        "ear_diff_sw_pos": ear_diff_sw_pos,
        "ear_diff_sw_amp": ear_diff_sw_amp,
        "accent_col": accent_col,
        "accent_str": accent_str,
        "face_tex_path": face_tex_path,
        "hex_tex_path": hex_tex_path,
        "face_img": face_img,
    }


def _set_visible(obj: bpy.types.Object, visible: bool) -> None:
    obj.hide_render = not visible
    obj.hide_viewport = not visible


def apply_pose(handles: dict[str, object], clip_name: str, phase: float) -> None:
    """按剪辑与归一化相位精确更新 V2 全身骨骼姿态、双耳扫光、全息道具、灯光与表情贴图。"""
    root: bpy.types.Object = handles["root"]  # type: ignore[assignment]
    body: bpy.types.Object = handles["body"]  # type: ignore[assignment]
    ear_l: bpy.types.Object = handles["ear_l"]  # type: ignore[assignment]
    ear_r: bpy.types.Object = handles["ear_r"]  # type: ignore[assignment]
    hand_l: bpy.types.Object = handles["hand_l"]  # type: ignore[assignment]
    hand_r: bpy.types.Object = handles["hand_r"]  # type: ignore[assignment]
    bubbles: list[tuple[bpy.types.Object, bpy.types.Object, bpy.types.Object]] = handles[
        "bubbles"
    ]  # type: ignore[assignment]
    waves: list[bpy.types.Object] = handles["waves"]  # type: ignore[assignment]
    wave_strength: bpy.types.Node = handles["wave_strength"]  # type: ignore[assignment]
    shield_frame: bpy.types.Object = handles["shield_frame"]  # type: ignore[assignment]
    shield_hex: bpy.types.Object = handles["shield_hex"]  # type: ignore[assignment]
    shield_inrim: bpy.types.Object = handles["shield_inrim"]  # type: ignore[assignment]
    shield_scan_pos: bpy.types.Node = handles["shield_scan_pos"]  # type: ignore[assignment]
    stars: list[bpy.types.Object] = handles["stars"]  # type: ignore[assignment]
    halo: bpy.types.Object = handles["halo"]  # type: ignore[assignment]
    halo_color: bpy.types.Node = handles["halo_color"]  # type: ignore[assignment]
    halo_strength: bpy.types.Node = handles["halo_strength"]  # type: ignore[assignment]
    under_light: bpy.types.Object = handles["under_light"]  # type: ignore[assignment]
    shield_light: bpy.types.Object = handles["shield_light"]  # type: ignore[assignment]
    ear_glow_col: bpy.types.Node = handles["ear_glow_col"]  # type: ignore[assignment]
    ear_base_str: bpy.types.Node = handles["ear_base_str"]  # type: ignore[assignment]
    ear_sw_pos: bpy.types.Node = handles["ear_sw_pos"]  # type: ignore[assignment]
    ear_sw_amp: bpy.types.Node = handles["ear_sw_amp"]  # type: ignore[assignment]
    ear_diff_col: bpy.types.Node = handles["ear_diff_col"]  # type: ignore[assignment]
    ear_diff_str: bpy.types.Node = handles["ear_diff_str"]  # type: ignore[assignment]
    ear_diff_sw_pos: bpy.types.Node = handles["ear_diff_sw_pos"]  # type: ignore[assignment]
    ear_diff_sw_amp: bpy.types.Node = handles["ear_diff_sw_amp"]  # type: ignore[assignment]
    accent_col: bpy.types.Node = handles["accent_col"]  # type: ignore[assignment]
    accent_str: bpy.types.Node = handles["accent_str"]  # type: ignore[assignment]
    face_tex_path: Path = handles["face_tex_path"]  # type: ignore[assignment]
    face_img: bpy.types.Image = handles["face_img"]  # type: ignore[assignment]

    # 更新动态点阵表情贴图并强制刷新 Blender 图像缓冲
    render_face_led_texture(face_tex_path, clip_name, phase)
    face_img.reload()
    face_img.update()

    th = 2.0 * math.pi * phase
    s1, c1 = math.sin(th), math.cos(th)
    s2, c2 = math.sin(2.0 * th), math.cos(2.0 * th)

    # 先隐藏所有条件道具
    for o_g, o_c, o_r in bubbles:
        _set_visible(o_g, False)
        _set_visible(o_c, False)
        _set_visible(o_r, False)
    for w in waves:
        _set_visible(w, False)
    for sh_p in (shield_frame, shield_hex, shield_inrim):
        _set_visible(sh_p, False)
    for st in stars:
        _set_visible(st, False)

    # 重置扫光与主题灯光
    ear_sw_pos.outputs[0].default_value = 0.8
    ear_sw_amp.outputs[0].default_value = 0.0
    ear_diff_sw_pos.outputs[0].default_value = 0.8
    ear_diff_sw_amp.outputs[0].default_value = 0.0
    shield_scan_pos.outputs[0].default_value = 0.5
    wave_strength.outputs[0].default_value = 2.6

    is_alert = clip_name == "waiting_for_subagents"
    if is_alert:
        amber = (1.00, 0.54, 0.04, 1.0)
        ear_glow_col.outputs[0].default_value = amber
        ear_diff_col.outputs[0].default_value = amber
        ear_base_str.outputs[0].default_value = 2.7 + 0.50 * s2
        ear_diff_str.outputs[0].default_value = 2.0 + 0.50 * s2
        accent_col.outputs[0].default_value = (1.00, 0.55, 0.04, 1.0)
        accent_str.outputs[0].default_value = 2.9 + 0.80 * s2
        under_light.data.color = (1.00, 0.56, 0.06)
        under_light.data.energy = 46.0 + 10.0 * s2
        shield_light.data.energy = 32.0 + 8.0 * s2
        halo_color.outputs[0].default_value = (1.00, 0.56, 0.06, 1.0)
        halo_strength.outputs[0].default_value = 0.76 + 0.14 * s2
    else:
        cyan = (0.08, 0.88, 1.0, 1.0)
        ear_glow_col.outputs[0].default_value = cyan
        ear_diff_col.outputs[0].default_value = cyan
        ear_base_str.outputs[0].default_value = 2.45 + 0.25 * s1
        ear_diff_str.outputs[0].default_value = 1.60 + 0.25 * s1
        accent_col.outputs[0].default_value = (0.06, 0.88, 1.0, 1.0)
        accent_str.outputs[0].default_value = 2.55 + 0.55 * s1
        under_light.data.color = (0.10, 0.88, 1.0)
        under_light.data.energy = 36.0 + 8.0 * s1
        shield_light.data.energy = 0.0
        halo_color.outputs[0].default_value = (0.10, 0.88, 1.0, 1.0)
        halo_strength.outputs[0].default_value = 0.66 + 0.12 * s1

    # 默认基础姿态复位
    root.location = (0.0, 0.0, 0.0)
    root.rotation_euler = (0.0, 0.0, 0.0)
    root.scale = (1.0, 1.0, 1.0)
    body.rotation_euler = (0.0, 0.0, 0.0)
    body.scale = (1.0, 1.0, 1.0)
    ear_l.rotation_euler = (0.0, 0.0, 0.0)
    ear_r.rotation_euler = (0.0, 0.0, 0.0)
    hand_l.location = (-0.95, -0.05, -0.18)
    hand_l.rotation_euler = (0.0, math.radians(-10.0), 0.0)
    hand_r.location = (0.95, -0.05, -0.18)
    hand_r.rotation_euler = (0.0, math.radians(10.0), 0.0)
    halo.location = (0.0, 0.04, -1.03)
    halo.scale = (1.0, 1.0, 1.0)

    if clip_name == "idle":
        # 不对称自然呼吸浮沉 + 歪头好奇微摆 + 滞后半拍折耳弹性微颤（严格无缝闭环）
        bob = 0.072 * s1 + 0.015 * math.sin(2.0 * th - 0.6)
        root.location = (0.0, 0.0, bob)
        squash = 0.020 * math.sin(th - 0.5)
        body.scale = (1.0 - squash * 0.5, 1.0 - squash * 0.5, 1.0 + squash)

        # 不对称自然歪头：向左多偏几度并带二次谐波停顿感
        tilt_roll = 4.6 * math.sin(th + 0.2) + 2.4 * math.sin(2.0 * th - 0.8) - 1.2
        tilt_yaw = 4.2 * c1 + 1.8 * math.sin(2.0 * th + 0.4)
        tilt_pitch = 2.4 * math.sin(th - 0.4) + 1.0 * c2
        body.rotation_euler = (
            math.radians(tilt_pitch),
            math.radians(tilt_roll),
            math.radians(tilt_yaw),
        )

        # 折耳滞后半拍摆动 + 在快连眨眼后叠加上一段轻盈的阻尼弹性微颤
        ear_lag = math.sin(th - 0.85) + 0.35 * math.sin(2.0 * th - 1.4)
        flutter = _pulse_window(phase, 0.30, 0.54) * math.sin(10.0 * th)
        ear_l.rotation_euler = (
            math.radians(3.5 * s1 + 2.2 * flutter),
            math.radians(-6.5 * ear_lag - 4.5 * flutter),
            0.0,
        )
        ear_r.rotation_euler = (
            math.radians(3.5 * s1 - 2.0 * flutter),
            math.radians(6.5 * ear_lag + 4.5 * flutter),
            0.0,
        )

        hand_l.location = (-0.94, -0.06, -0.18 + 0.058 * math.sin(th - 0.7))
        hand_l.rotation_euler = (
            math.radians(5.5 * s1),
            math.radians(-12.0 - 4.0 * ear_lag),
            math.radians(4.0 * c1),
        )
        hand_r.location = (0.94, -0.06, -0.18 + 0.058 * math.sin(th - 1.2))
        hand_r.rotation_euler = (
            math.radians(-5.5 * s1),
            math.radians(12.0 + 4.0 * ear_lag),
            math.radians(-4.0 * c1),
        )
        # 悬浮越低能量环微扩增亮，越高微缩变柔
        h_sc = 1.0 - 0.08 * (bob / 0.08)
        halo.scale = (h_sc, h_sc, 1.0)
        halo_strength.outputs[0].default_value = 0.58 - 0.10 * (bob / 0.08)

    elif clip_name == "waking":
        # 唤醒倾听：轻快弹起凑近镜头 + 耳廓由根向尖扫光 + 眼神聚焦（严格周期闭环）
        hop = math.sin(th) + 0.25 * math.sin(2.0 * th - 0.5)
        approach = -0.22 - 0.08 * math.sin(th - 0.4)
        root.location = (0.0, approach, 0.07 + 0.058 * hop)
        sq = 0.032 * math.sin(th - 0.2)
        body.scale = (1.0 - sq * 0.45, 1.0 - sq * 0.45, 1.0 + sq)
        body.rotation_euler = (
            math.radians(-8.5 + 3.0 * s1),
            math.radians(3.8 * s1),
            math.radians(5.2 * math.sin(th + 0.3)),
        )

        # 双耳警觉高竖前倾，并驱动扫光从耳根 (0.05) 疾速流向耳尖 (1.05)
        ear_l.rotation_euler = (
            math.radians(-8.0 + 2.5 * s2),
            math.radians(-22.0 - 5.5 * s2),
            math.radians(8.0),
        )
        ear_r.rotation_euler = (
            math.radians(-8.0 + 2.5 * s2),
            math.radians(22.0 + 5.5 * s2),
            math.radians(-8.0),
        )

        # 一周期内完成 1 次清晰利落的由根向尖扫光，首尾强度严格归零确保 100% 数学无缝闭环
        sweep_u = phase
        sw_pos = 0.04 + 0.98 * sweep_u
        sw_env = math.sin(math.pi * sweep_u) ** 0.75
        ear_sw_pos.outputs[0].default_value = sw_pos
        ear_sw_amp.outputs[0].default_value = 3.8 * sw_env
        ear_diff_sw_pos.outputs[0].default_value = sw_pos
        ear_diff_sw_amp.outputs[0].default_value = 4.6 * sw_env
        accent_str.outputs[0].default_value = 3.6 + 1.8 * sw_env

        hand_l.location = (-0.82, -0.26, -0.09 + 0.055 * s1)
        hand_l.rotation_euler = (math.radians(-26.0), math.radians(-16.0), math.radians(16.0))
        hand_r.location = (0.82, -0.26, -0.09 + 0.055 * math.sin(th + 0.4))
        hand_r.rotation_euler = (math.radians(-26.0), math.radians(16.0), math.radians(-16.0))
        halo.location = (0.0, approach + 0.06, -1.01)
        halo.scale = (0.94 - 0.05 * s1, 0.94 - 0.05 * s1, 1.0)

    elif clip_name == "working":
        # 云端思考：机身轻偏，右手抬起轻托下巴思索，眼球在 3 颗半透明玻璃光球间来回追随
        gx, gy = _eval_working_gaze(phase)
        root.location = (-0.25, 0.0, 0.042 * s1)
        body.rotation_euler = (
            math.radians(-4.5 + 16.0 * (gy - 0.08) + 1.5 * c1),
            math.radians(-10.0 + 2.8 * s1),
            math.radians(-7.5 - 35.0 * (gx - 0.09)),
        )
        ear_l.rotation_euler = (math.radians(5.0), math.radians(-7.0 - 4.5 * s1), 0.0)
        ear_r.rotation_euler = (math.radians(-7.0), math.radians(12.0 + 4.5 * c1), 0.0)

        # 左手轻放身侧，右手优雅抬起轻托下巴右下方并带细微轻点节律
        chin_tap = 0.022 * math.sin(2.0 * th - 0.4)
        hand_l.location = (-0.84, -0.14, -0.19 + 0.038 * s1)
        hand_l.rotation_euler = (math.radians(-12.0), math.radians(-14.0), math.radians(6.0))

        hand_r.location = (0.28, -0.66, -0.34 + chin_tap)
        hand_r.rotation_euler = (
            math.radians(-62.0 + 5.0 * s2),
            math.radians(38.0),
            math.radians(-32.0),
        )

        # 3 颗半透明折射玻璃光球清爽错开右耳尖，且全周期波峰严格留在微雪圆屏 r<=0.92 安全区内
        orb_specs = (
            (0.68, -0.24, 0.56),
            (0.81, -0.26, 0.72),
            (0.92, -0.28, 0.89),
        )
        for idx, (o_g, o_c, o_r) in enumerate(bubbles):
            _set_visible(o_g, True)
            _set_visible(o_c, True)
            _set_visible(o_r, True)
            p_b = (phase + idx * 0.28) % 1.0
            pb_th = 2.0 * math.pi * p_b
            pulse = 0.90 + 0.13 * math.sin(pb_th)
            bx, by, bz = orb_specs[idx]
            o_g.location = (
                bx + 0.016 * math.cos(pb_th),
                by + 0.014 * math.sin(pb_th),
                bz + 0.030 * math.sin(pb_th),
            )
            o_g.scale = (pulse, pulse, pulse)
            o_r.rotation_euler = (
                math.radians(58.0 + 10.0 * math.sin(pb_th)),
                math.radians(-24.0),
                math.radians(360.0 * ((phase + idx * 0.33) % 1.0) * (1 if idx % 2 == 0 else -1)),
            )
        halo.location = (-0.25, 0.04, -1.03)

    elif clip_name == "making_something":
        # 语音播报：多级嘴型律动 + 双手交替自然比划 + 立体半透明青色声波环向外脉冲
        talk_open, talk_spread = _eval_speech_syllable(phase)
        beat = (talk_open - 0.5) * 2.0
        root.location = (-0.18, -0.04, 0.048 * s2)
        body.scale = (1.0 - 0.022 * beat, 1.0 - 0.022 * beat, 1.0 + 0.032 * beat)
        body.rotation_euler = (
            math.radians(-4.5 + 4.8 * beat),
            math.radians(4.2 * s1),
            math.radians(-6.5 + 4.5 * s1),
        )
        ear_l.rotation_euler = (math.radians(4.5 * s2), math.radians(-11.0 - 6.0 * beat), 0.0)
        ear_r.rotation_euler = (math.radians(-4.5 * s2), math.radians(13.0 + 6.0 * beat), 0.0)

        # 双手交替自然比划（清晰脱离躯干剪影，富有说话节奏感）
        l_gest = math.sin(th)
        r_gest = math.sin(th + math.pi)
        hand_l.location = (
            -0.90 - 0.09 * max(0.0, l_gest),
            -0.24 - 0.16 * max(0.0, l_gest),
            -0.14 + 0.17 * l_gest + 0.03 * beat,
        )
        hand_l.rotation_euler = (
            math.radians(-30.0 - 18.0 * l_gest),
            math.radians(-22.0 - 12.0 * l_gest),
            math.radians(16.0 + 10.0 * l_gest),
        )
        hand_r.location = (
            0.66 + 0.12 * max(0.0, r_gest),
            -0.42 - 0.14 * max(0.0, r_gest),
            -0.18 + 0.16 * r_gest + 0.04 * beat,
        )
        hand_r.rotation_euler = (
            math.radians(-42.0 - 18.0 * r_gest),
            math.radians(28.0 + 10.0 * r_gest),
            math.radians(-18.0 - 10.0 * r_gest),
        )

        accent_str.outputs[0].default_value = 3.0 + 1.5 * talk_open
        wave_strength.outputs[0].default_value = 2.4 + 1.4 * talk_open
        for idx, w_obj in enumerate(waves):
            _set_visible(w_obj, True)
            p_w = (phase * 2.0 - idx * 0.25) % 1.0
            pulse_w = math.sin(math.pi * p_w)
            sc = 0.88 + 0.22 * pulse_w
            w_obj.location = (0.70 + 0.028 * pulse_w, -0.18, 0.14 + 0.025 * s2)
            w_obj.rotation_euler = (0.0, 0.0, math.radians(-8.0))
            w_obj.scale = (sc, sc, sc)
        halo.location = (-0.18, 0.04, -1.03)

    elif clip_name == "waiting_for_subagents":
        # 高危审批：身体微侧防御姿态 + 托举 3D 琥珀金六边形科技网格与动态扫描光束全息盾牌
        root.location = (-0.21, -0.04, 0.042 * s1)
        body.rotation_euler = (
            math.radians(-3.2 + 1.6 * s1),
            math.radians(-4.2 + 1.8 * c1),
            math.radians(-14.5 + 2.5 * s1),
        )
        ear_l.rotation_euler = (
            math.radians(-5.0),
            math.radians(-15.0 - 4.0 * s2),
            math.radians(-5.0),
        )
        ear_r.rotation_euler = (
            math.radians(-5.0),
            math.radians(15.0 + 4.0 * s2),
            math.radians(5.0),
        )

        # 左手稳健侧后平衡，右手前伸精准托住全息盾牌下缘
        hand_l.location = (-0.98, -0.02, -0.22 + 0.036 * s1)
        hand_l.rotation_euler = (math.radians(-6.0), math.radians(-18.0), math.radians(8.0))
        shield_bob = 0.045 * math.sin(th - 0.35)
        hand_r.location = (0.70, -0.44, -0.27 + shield_bob * 0.75)
        hand_r.rotation_euler = (math.radians(-68.0), math.radians(18.0), math.radians(-14.0))

        for sh_p in (shield_frame, shield_hex, shield_inrim):
            _set_visible(sh_p, True)
        shield_frame.location = (0.72, -0.50, 0.14 + shield_bob)
        shield_light.location = (0.60, -0.56, 0.14 + shield_bob)
        shield_frame.rotation_euler = (
            math.radians(-4.5 + 3.2 * s1),
            math.radians(3.5 * c1),
            math.radians(-22.0 + 14.0 * s1),
        )
        sh_pulse = 1.02 + 0.045 * s2
        shield_frame.scale = (sh_pulse, sh_pulse, sh_pulse)
        # 扫描光带从盾牌上界之外 (1.36) 平滑扫至下界之外 (-0.16)，确保首尾边界光束均归零无缝闭环
        shield_scan_pos.outputs[0].default_value = 1.36 - 1.52 * phase
        halo.location = (-0.21, 0.04, -1.03)

    elif clip_name == "milestone_level_up":
        # 欢呼庆祝（单次）：蓄力微压扁 -> 弹跳拉长欢呼挥臂 -> 轻弹回落 + 8 颗立体切面钻石星芒绽放
        if phase < 0.18:
            u = phase / 0.18
            su = math.sin(math.pi * u)
            jump_z, sq, spin_z, arm_raise, wave_arm = -0.11 * su, -0.11 * su, 0.0, 0.12 * u, 0.0
        elif phase < 0.74:
            u = (phase - 0.18) / 0.56
            arc = math.sin(math.pi * u)
            jump_z = 0.24 * arc
            sq = 0.090 * arc
            spin_z = 22.0 * math.sin(2.0 * math.pi * u)
            arm_raise = arc
            wave_arm = math.sin(4.0 * math.pi * u) * arc
        else:
            u = (phase - 0.74) / 0.26
            bounce = math.sin(math.pi * u)
            jump_z, sq = -0.055 * bounce, -0.055 * bounce
            spin_z, arm_raise, wave_arm = 0.0, 0.0, 0.0

        root.location = (0.0, -0.06 * max(0.0, jump_z), jump_z)
        body.scale = (1.0 - sq * 0.52, 1.0 - sq * 0.52, 1.0 + sq)
        body.rotation_euler = (math.radians(-6.5 * arm_raise), 0.0, math.radians(spin_z))
        ear_l.rotation_euler = (
            math.radians(-9.0 * arm_raise),
            math.radians(-26.0 * arm_raise + 6.0 * wave_arm),
            0.0,
        )
        ear_r.rotation_euler = (
            math.radians(-9.0 * arm_raise),
            math.radians(26.0 * arm_raise + 6.0 * wave_arm),
            0.0,
        )
        hand_l.location = (
            -0.89 - 0.07 * arm_raise,
            -0.16,
            -0.16 + 0.52 * arm_raise + 0.05 * wave_arm,
        )
        hand_l.rotation_euler = (
            math.radians(-26.0 * arm_raise),
            math.radians(-18.0 - 28.0 * arm_raise - 12.0 * wave_arm),
            0.0,
        )
        hand_r.location = (
            0.89 + 0.07 * arm_raise,
            -0.16,
            -0.16 + 0.52 * arm_raise - 0.05 * wave_arm,
        )
        hand_r.rotation_euler = (
            math.radians(-26.0 * arm_raise),
            math.radians(18.0 + 28.0 * arm_raise - 12.0 * wave_arm),
            0.0,
        )

        # 起跳瞬间能量环微缩减弱，落地瞬间高亮回弹
        h_sc = max(0.68, 1.0 - 0.85 * max(0.0, jump_z))
        halo.scale = (h_sc, h_sc, 1.0)
        halo_strength.outputs[0].default_value = max(0.32, 0.68 - 0.9 * max(0.0, jump_z))
        accent_str.outputs[0].default_value = 3.2 + 2.2 * arm_raise

        # 8 颗多层立体切面钻石星芒错落绽放（避开双耳与头顶，全周期严格落于圆屏 r<=0.93 安全区内）
        star_specs = (
            (-0.98, -0.22, 0.85, 0.08, 0.88),
            (0.98, -0.22, 0.87, 0.10, 0.90),
            (-1.08, -0.14, 0.24, 0.12, 0.86),
            (1.08, -0.14, 0.26, 0.12, 0.88),
            (-0.18, -0.26, 1.24, 0.14, 0.86),
            (0.22, -0.26, 1.20, 0.16, 0.86),
            (-0.88, -0.18, -0.40, 0.18, 0.82),
            (0.88, -0.18, -0.38, 0.18, 0.84),
        )
        for idx, st in enumerate(stars):
            sx, sy, sz, t_start, t_end = star_specs[idx]
            env = _pulse_window(phase, t_start, t_end)
            _set_visible(st, env > 0.02)
            spread = 0.84 + 0.16 * (env**0.6)
            st.location = (sx * spread, sy, sz + 0.04 * env)
            # 绕面向镜头的 Y 轴优雅自转 + 轻度棱面晃动，确保每一颗都绽放清晰璀璨星芒
            st.rotation_euler = (
                math.radians(18.0 * math.sin(2.0 * th + idx)),
                math.radians(phase * 180.0 * (1 if idx % 2 == 0 else -1) + idx * 22.0),
                math.radians(16.0 * math.cos(2.0 * th + idx)),
            )
            twinkle = 0.86 + 0.22 * math.sin(6.0 * math.pi * phase + idx * 1.1)
            sc = max(0.01, (env**0.55) * twinkle)
            st.scale = (sc, sc, sc)


def parse_args() -> argparse.Namespace:
    argv = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else []
    parser = argparse.ArgumentParser(description="渲染 BotBod 胶囊灵体 Bod V2 电影级 3D 动画序列")
    parser.add_argument("--out-dir", type=Path, required=True, help="输出目录（隔离构建目录）")
    parser.add_argument("--resolution", type=int, default=480, help="源帧分辨率（默认 480x480）")
    parser.add_argument(
        "--samples", type=int, default=48, help="Cycles 光线追踪采样数（默认 48）"
    )
    parser.add_argument(
        "--engine",
        choices=("cycles", "eevee"),
        default="cycles",
        help="渲染引擎（默认 cycles，自动启用 Apple Silicon Metal GPU）",
    )
    parser.add_argument(
        "--clips",
        nargs="+",
        default=[spec[0] for spec in CLIP_SPECS],
        choices=[spec[0] for spec in CLIP_SPECS],
        help="要渲染的剪辑列表",
    )
    parser.add_argument(
        "--keyframes-only",
        action="store_true",
        help="仅渲染每个剪辑的代表关键帧用于美术审图",
    )
    parser.add_argument(
        "--frame-mult",
        type=int,
        default=1,
        help="每剪辑帧数倍率（1=原 30 FPS 共 296 帧，2=原生 60 FPS 共 592 帧）",
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="断点续渲：跳过已存在且非空的 PNG 帧文件",
    )
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    if args.frame_mult < 1:
        raise ValueError("--frame-mult 必须是正整数")
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    handles = build_bod_scene(
        out_dir, resolution=args.resolution, samples=args.samples, engine=args.engine
    )
    scene: bpy.types.Scene = handles["scene"]  # type: ignore[assignment]
    spec_map = {name: (frames, loop, kf) for name, frames, loop, kf in CLIP_SPECS}

    t_all = time.perf_counter()
    for clip_name in args.clips:
        base_frames, _, base_kf_idx = spec_map[clip_name]
        frames = base_frames * args.frame_mult
        kf_idx = base_kf_idx * args.frame_mult
        if args.keyframes_only:
            phase = kf_idx / frames
            t0 = time.perf_counter()
            apply_pose(handles, clip_name, phase)
            target = out_dir / f"keyframe_{clip_name}.png"
            scene.render.filepath = str(target)
            bpy.ops.render.render(write_still=True)
            dt = time.perf_counter() - t0
            print(f"[关键帧完成] {clip_name} ({dt:.2f}s) -> {target}", flush=True)
        else:
            clip_dir = out_dir / "frames" / clip_name
            clip_dir.mkdir(parents=True, exist_ok=True)
            t_clip = time.perf_counter()
            rendered = 0
            for frame_idx in range(frames):
                target = clip_dir / f"frame_{frame_idx:04d}.png"
                if args.skip_existing and target.is_file() and target.stat().st_size > 0:
                    continue
                phase = frame_idx / frames
                apply_pose(handles, clip_name, phase)
                scene.render.filepath = str(target)
                bpy.ops.render.render(write_still=True)
                rendered += 1
            dt_clip = time.perf_counter() - t_clip
            print(
                f"[剪辑完成] {clip_name} ({rendered}/{frames} 帧, {dt_clip:.1f}s) -> {clip_dir}",
                flush=True,
            )

    for tmp_key in ("face_tex_path", "hex_tex_path"):
        tmp_path: Path = handles[tmp_key]  # type: ignore[assignment]
        if tmp_path.exists():
            tmp_path.unlink()
    print(f"[总渲染完成] 耗时 {time.perf_counter() - t_all:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
