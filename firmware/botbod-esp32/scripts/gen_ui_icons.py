#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""生成 Muse Charm 风格 24x24 8-bpp 超采样抗锯齿 LVGL 9 A8 线性图标与有机异形按钮蒙版静态头文件。

每枚图标采用 8 倍超采样精密矢量绘制并 Lanczos 下采样输出标准 LV_COLOR_FORMAT_A8 透明蒙版，
可在 ESP32-S3 真机上零拷贝实时跟随 6 色主题着色。
"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[3]
ESP32_DIR = REPO_ROOT / "firmware" / "botbod-esp32"

ICON_SIZE = 24
SS = 8
CANVAS = ICON_SIZE * SS


def _new(size: int = ICON_SIZE, ss: int = SS) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    img = Image.new("L", (size * ss, size * ss), 0)
    return img, ImageDraw.Draw(img)


def _line_round(
    d: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    w: float,
    val: int = 255,
    ss: int = SS,
) -> None:
    d.line([(x0 * ss, y0 * ss), (x1 * ss, y1 * ss)], fill=val, width=int(round(w * ss)))
    r = w * 0.5 * ss
    for x, y in ((x0 * ss, y0 * ss), (x1 * ss, y1 * ss)):
        d.ellipse((x - r, y - r, x + r, y + r), fill=val)


def _arc_round(
    d: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    r: float,
    a0: float,
    a1: float,
    w: float,
    val: int = 255,
    ss: int = SS,
) -> None:
    steps = max(24, int(abs(a1 - a0) * 0.8))
    pts = []
    for i in range(steps + 1):
        ang = math.radians(a0 + (a1 - a0) * i / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    for i in range(len(pts) - 1):
        _line_round(d, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], w, val, ss=ss)


def draw_sun() -> Image.Image:
    """太阳外观图标（对标 Muse Charm 一级设置 Appearance / Display 实拍图标）"""
    img, d = _new()
    cx, cy = 12.0, 12.0
    r_core = 4.2 * SS
    d.ellipse((cx * SS - r_core, cy * SS - r_core, cx * SS + r_core, cy * SS + r_core), fill=255)
    for i in range(8):
        ang = math.radians(i * 45.0)
        x0 = cx + 6.9 * math.cos(ang)
        y0 = cy + 6.9 * math.sin(ang)
        x1 = cx + 9.4 * math.cos(ang)
        y1 = cy + 9.4 * math.sin(ang)
        _line_round(d, x0, y0, x1, y1, 2.0)
    return img


def draw_contrast() -> Image.Image:
    """紧凑亮度对比圆标（100% 对标 Muse Charm 亮度粗药丸滑块左端实拍图标：左半实心+外环）"""
    img, d = _new()
    cx, cy = 12.0, 12.0
    # 外圈圆环（紧凑圆润，留足四周内距绝不挤满胶囊左端）
    _arc_round(d, cx, cy, 7.6, 0, 360, 2.1)
    # 左半圆实心填充（使用 pieslice 精准对齐圆心）
    r_in = 7.4 * SS
    d.pieslice(
        (cx * SS - r_in, cy * SS - r_in, cx * SS + r_in, cy * SS + r_in),
        start=90,
        end=270,
        fill=255,
    )
    return img


def draw_volume() -> Image.Image:
    """扬声器音量图标（圆角小喇叭 + 两道同心声波弧）"""
    img, d = _new()
    # 喇叭主体（左侧圆角盒 + 锥形扩口）
    d.rounded_rectangle((2.8 * SS, 8.6 * SS, 7.6 * SS, 15.4 * SS), radius=1.5 * SS, fill=255)
    poly = [
        (6.2 * SS, 8.8 * SS),
        (12.2 * SS, 4.4 * SS),
        (12.2 * SS, 19.6 * SS),
        (6.2 * SS, 15.2 * SS),
    ]
    d.polygon(poly, fill=255)
    _line_round(d, 11.7, 5.1, 11.7, 18.9, 1.5)
    # 两道声波弧
    _arc_round(d, 12.2, 12.0, 4.4, -44, 44, 1.85)
    _arc_round(d, 12.2, 12.0, 7.8, -48, 48, 1.85)
    return img


def draw_mic() -> Image.Image:
    """麦克风图标（饱满圆角咪头 + U 形托架 + 底座）"""
    img, d = _new()
    d.rounded_rectangle((8.5 * SS, 3.0 * SS, 15.5 * SS, 13.8 * SS), radius=3.5 * SS, fill=255)
    _arc_round(d, 12.0, 11.4, 5.9, 0, 180, 1.9)
    _line_round(d, 6.1, 10.6, 6.1, 11.4, 1.9)
    _line_round(d, 17.9, 10.6, 17.9, 11.4, 1.9)
    _line_round(d, 12.0, 17.3, 12.0, 20.6, 1.9)
    _line_round(d, 8.4, 20.6, 15.6, 20.6, 1.9)
    return img


def draw_sparkle() -> Image.Image:
    """表情互动演示双星芒图标"""
    img, d = _new()
    # 主大四角星
    cx, cy = 10.2, 12.5
    pts = [
        (cx, cy - 8.2),
        (cx + 2.1, cy - 2.1),
        (cx + 8.0, cy),
        (cx + 2.1, cy + 2.1),
        (cx, cy + 8.2),
        (cx - 2.1, cy + 2.1),
        (cx - 8.0, cy),
        (cx - 2.1, cy - 2.1),
    ]
    d.polygon([(x * SS, y * SS) for x, y in pts], fill=255)
    # 右上辅助小星
    sx, sy = 18.2, 5.8
    spts = [
        (sx, sy - 3.4),
        (sx + 0.9, sy - 0.9),
        (sx + 3.4, sy),
        (sx + 0.9, sy + 0.9),
        (sx, sy + 3.4),
        (sx - 0.9, sy + 0.9),
        (sx - 3.4, sy),
        (sx - 0.9, sy - 0.9),
    ]
    d.polygon([(x * SS, y * SS) for x, y in spts], fill=255)
    return img


def draw_avatar() -> Image.Image:
    """智能体/外观笑脸图标（100% 对标 Muse Charm 实拍 Agent 圆润笑脸徽章）"""
    img, d = _new()
    d.ellipse((3.2 * SS, 3.2 * SS, 20.8 * SS, 20.8 * SS), fill=255)
    # 挖空双眼与可爱弧形微笑
    d.ellipse((7.8 * SS, 8.6 * SS, 10.4 * SS, 11.4 * SS), fill=0)
    d.ellipse((13.6 * SS, 8.6 * SS, 16.2 * SS, 11.4 * SS), fill=0)
    _arc_round(d, 12.0, 12.2, 3.8, 28, 152, 1.75, val=0)
    return img


def draw_avatar_lg(size: int = 56) -> Image.Image:
    """语音笔记卡右上黑圆专用原生 56x56 8倍超采样高清角色徽标（零缩放失真、针尖级锐利抗锯齿）"""
    ss = 8
    img, d = _new(size=size, ss=ss)
    cx = size * 0.5
    cy = size * 0.5
    r_outer = 24.5
    # 饱满主题色圆底徽章 + 精致双眼与微笑弧线
    d.ellipse(
        ((cx - r_outer) * ss, (cy - r_outer) * ss, (cx + r_outer) * ss, (cy + r_outer) * ss),
        fill=255,
    )
    # 圆润略竖椭圆双眼（更具灵动亲和感）
    eye_dx = 7.4
    eye_y = cy - 4.8
    eye_rx = 3.1
    eye_ry = 3.8
    for sign in (-1.0, 1.0):
        ex = cx + sign * eye_dx
        d.ellipse(
            ((ex - eye_rx) * ss, (eye_y - eye_ry) * ss, (ex + eye_rx) * ss, (eye_y + eye_ry) * ss),
            fill=0,
        )
    # 优雅柔和的微笑弧线
    _arc_round(d, cx, cy + 1.2, 10.2, 26, 154, 3.6, val=0, ss=ss)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def draw_globe() -> Image.Image:
    """语言切换地球图标"""
    img, d = _new()
    _arc_round(d, 12.0, 12.0, 8.6, 0, 360, 1.8)
    _line_round(d, 3.8, 12.0, 20.2, 12.0, 1.6)
    d.ellipse((7.8 * SS, 3.6 * SS, 16.2 * SS, 20.4 * SS), outline=255, width=int(round(1.6 * SS)))
    return img


def draw_bolt() -> Image.Image:
    """显示频率 80 MHz 闪电图标"""
    img, d = _new()
    pts = [
        (13.6, 2.4),
        (5.4, 13.0),
        (11.4, 13.0),
        (10.0, 21.6),
        (18.6, 10.6),
        (12.6, 10.6),
    ]
    d.polygon([(x * SS, y * SS) for x, y in pts], fill=255)
    return img


def draw_wifi() -> Image.Image:
    """无线连接图标（100% 对标 Muse Charm Connectivity 实拍 Wi-Fi 扇形弧）"""
    img, d = _new()
    _arc_round(d, 12.0, 18.2, 12.4, -134, -46, 2.0)
    _arc_round(d, 12.0, 18.2, 8.2, -132, -48, 2.0)
    _arc_round(d, 12.0, 18.2, 4.2, -128, -52, 2.0)
    r = 1.65 * SS
    d.ellipse((12.0 * SS - r, 18.4 * SS - r, 12.0 * SS + r, 18.4 * SS + r), fill=255)
    return img


def draw_power() -> Image.Image:
    """电源重启图标（100% 对标 Muse Charm Power 实拍电源线标）"""
    img, d = _new()
    _arc_round(d, 12.0, 12.8, 7.6, -54, 234, 2.05)
    _line_round(d, 12.0, 3.6, 12.0, 11.4, 2.05)
    return img


def draw_trash() -> Image.Image:
    """重置设备实心垃圾桶图标（100% 对标 Muse Charm Reset 实拍饱满圆润实心垃圾桶）"""
    img, d = _new()
    # 顶盖与拱形小提手
    _line_round(d, 4.6, 6.6, 19.4, 6.6, 2.2)
    _line_round(d, 9.4, 3.8, 14.6, 3.8, 2.0)
    _line_round(d, 9.4, 3.8, 9.4, 6.2, 1.9)
    _line_round(d, 14.6, 3.8, 14.6, 6.2, 1.9)
    # 饱满微收腰实心桶身（无内部挖空细线，与官图一致清晰醒目）
    poly = [
        (6.0 * SS, 8.2 * SS),
        (18.0 * SS, 8.2 * SS),
        (17.1 * SS, 20.6 * SS),
        (6.9 * SS, 20.6 * SS),
    ]
    d.polygon(poly, fill=255)
    d.rounded_rectangle((6.6 * SS, 8.2 * SS, 17.4 * SS, 20.8 * SS), radius=2.6 * SS, fill=255)
    return img


def draw_sliders() -> Image.Image:
    """设备配置三轨滑条图标（100% 对标 Muse Charm Device 实拍图标）"""
    img, d = _new()
    for y, kx in ((6.2, 9.0), (12.0, 15.2), (17.8, 10.8)):
        _line_round(d, 4.2, y, 19.8, y, 1.85)
        r = 2.55 * SS
        d.ellipse((kx * SS - r, y * SS - r, kx * SS + r, y * SS + r), fill=255)
    return img


def draw_check() -> Image.Image:
    """圆头粗对勾图标（用于智能体选中指示）"""
    img, d = _new()
    _line_round(d, 5.0, 12.4, 10.0, 17.4, 2.4)
    _line_round(d, 10.0, 17.4, 19.2, 7.0, 2.4)
    return img


def draw_back() -> Image.Image:
    """二级设置子页返回左箭头图标"""
    img, d = _new()
    _line_round(d, 14.8, 5.2, 8.0, 12.0, 2.3)
    _line_round(d, 8.0, 12.0, 14.8, 18.8, 2.3)
    return img


def draw_chevron() -> Image.Image:
    """右指示箭头图标（用于滑动确认条滑块）"""
    img, d = _new()
    _line_round(d, 9.2, 5.2, 16.0, 12.0, 2.4)
    _line_round(d, 16.0, 12.0, 9.2, 18.8, 2.4)
    return img


def draw_note_wave() -> Image.Image:
    """语音笔记五柱波形图标（100% 对标 Muse Charm 快捷面板中央按钮实拍声波图标）"""
    img, d = _new()
    xs = (5.0, 8.5, 12.0, 15.5, 19.0)
    hs = (3.4, 6.2, 8.2, 5.8, 3.2)
    for x, h in zip(xs, hs, strict=True):
        _line_round(d, x, 12.0 - h, x, 12.0 + h, 2.15)
    return img


def draw_battery() -> Image.Image:
    """快捷状态栏精简电池图标（对标官图 8:53 左侧圆角电池图标）"""
    img, d = _new()
    d.rounded_rectangle(
        (2.8 * SS, 7.2 * SS, 18.8 * SS, 16.8 * SS),
        radius=2.2 * SS,
        outline=255,
        width=int(round(1.8 * SS)),
    )
    d.rounded_rectangle((5.4 * SS, 9.8 * SS, 14.8 * SS, 14.2 * SS), radius=1.0 * SS, fill=255)
    d.rounded_rectangle((19.6 * SS, 10.0 * SS, 21.6 * SS, 14.0 * SS), radius=0.8 * SS, fill=255)
    return img


def draw_link() -> Image.Image:
    """中枢在线链路图标（双环相扣）"""
    img, d = _new()
    _arc_round(d, 8.6, 12.0, 4.6, 65, 295, 2.0)
    _arc_round(d, 15.4, 12.0, 4.6, -115, 115, 2.0)
    _line_round(d, 9.2, 12.0, 14.8, 12.0, 2.0)
    return img


def _draw_organic_mask(size: int, mode: str) -> Image.Image:
    """按解析距离场 4 倍超采样生成 8-bpp 抗锯齿有机异形按钮蒙版。"""
    ss = 4
    w = size * ss
    img = Image.new("L", (w, w), 0)
    pix = img.load()
    half = (w - 1) * 0.5
    rad = half - 2.0 * ss

    for y in range(w):
        ny = (y - half) / rad
        for x in range(w):
            nx = (x - half) / rad
            r = math.hypot(nx, ny)
            ang = math.atan2(ny, nx)
            if mode == "circle":
                # 中央按钮：饱满圆润正圆
                bound = 1.0
            elif mode == "squircle":
                # 左侧按钮：四叶柔和微凸云朵超椭圆（与官图左键四角圆润凸起花瓣轮廓一致）
                bound = 0.89 + 0.11 * math.cos(4.0 * (ang - math.pi * 0.25))
            else:
                # 右侧按钮：三叶柔和圆角有机花瓣（与官图右键三叶草圆润轮廓一致）
                bound = 0.85 + 0.15 * math.cos(3.0 * (ang + math.pi * 0.5))
            dist_px = (r - bound) * rad
            if dist_px <= -0.75:
                pix[x, y] = 255
            elif dist_px < 0.75:
                cov = (0.75 - dist_px) / 1.5
                pix[x, y] = max(0, min(255, int(round(cov * 255.0))))
    return img.resize((size, size), Image.Resampling.LANCZOS)


ICONS = [
    ("botbod_icon_sun", draw_sun),
    ("botbod_icon_contrast", draw_contrast),
    ("botbod_icon_volume", draw_volume),
    ("botbod_icon_mic", draw_mic),
    ("botbod_icon_sparkle", draw_sparkle),
    ("botbod_icon_avatar", draw_avatar),
    ("botbod_icon_globe", draw_globe),
    ("botbod_icon_bolt", draw_bolt),
    ("botbod_icon_wifi", draw_wifi),
    ("botbod_icon_power", draw_power),
    ("botbod_icon_trash", draw_trash),
    ("botbod_icon_sliders", draw_sliders),
    ("botbod_icon_check", draw_check),
    ("botbod_icon_back", draw_back),
    ("botbod_icon_chevron", draw_chevron),
    ("botbod_icon_note", draw_note_wave),
    ("botbod_icon_battery", draw_battery),
    ("botbod_icon_link", draw_link),
]

SHAPES = [
    ("botbod_shape_squircle", 78, "squircle"),
    ("botbod_shape_circle", 84, "circle"),
    ("botbod_shape_clover", 78, "clover"),
]


def _append_a8_asset(lines: list[str], sym: str, img_l: Image.Image) -> int:
    w, h = img_l.size
    raw = img_l.tobytes()
    lines.append(f"static const uint8_t {sym}_map[{len(raw)}] = {{")
    for i in range(0, len(raw), 16):
        chunk = ", ".join(f"0x{b:02x}" for b in raw[i : i + 16])
        lines.append(f"    {chunk},")
    lines.append("};")
    lines.append("")
    lines.append(f"static const lv_image_dsc_t {sym} = {{")
    lines.append("    .header = {")
    lines.append("        .magic = LV_IMAGE_HEADER_MAGIC,")
    lines.append("        .cf = LV_COLOR_FORMAT_A8,")
    lines.append("        .flags = 0,")
    lines.append(f"        .w = {w},")
    lines.append(f"        .h = {h},")
    lines.append(f"        .stride = {w},")
    lines.append("    },")
    lines.append(f"    .data_size = sizeof({sym}_map),")
    lines.append(f"    .data = {sym}_map,")
    lines.append("};")
    lines.append("")
    return len(raw)


def main() -> None:
    out_h = ESP32_DIR / "main" / "botbod_ui_icons.h"
    preview_sheet = Image.new("RGB", (max(len(ICONS) * 36 + 24, 340), 168), (12, 13, 16))
    lines = [
        "/*",
        " * Copyright (c) BotBod Contributors",
        " * 由 gen_ui_icons.py 自动生成的 Muse Charm 风格 24x24 图标与有机异形快捷按钮 A8 蒙版库",
        " * 支持 LVGL 9 实时动态主题着色（lv_obj_set_style_image_recolor），总计约 30 KiB Flash",
        " * SPDX-License-Identifier: Apache-2.0",
        " */",
        "",
        "#pragma once",
        "",
        '#include "lvgl.h"',
        "",
        "#ifdef __cplusplus",
        'extern "C" {',
        "#endif",
        "",
    ]

    total_bytes = 0
    for idx, (sym, fn) in enumerate(ICONS):
        hi = fn()
        lo = hi.resize((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)
        total_bytes += _append_a8_asset(lines, sym, lo)

        tile = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (245, 196, 61, 255))
        tile.putalpha(lo)
        preview_sheet.paste(tile, (14 + idx * 36, 16), tile)

    for idx, (sym, sz, mode) in enumerate(SHAPES):
        lo = _draw_organic_mask(sz, mode)
        total_bytes += _append_a8_asset(lines, sym, lo)
        tile = Image.new("RGBA", (sz, sz), (104, 164, 255, 255))
        tile.putalpha(lo)
        preview_sheet.paste(tile, (20 + idx * 104, 64), tile)

    # 原生 56x56 超采样高清角色徽标（供全主题色语音笔记卡纯黑大圆使用，杜绝 24px 放大发糊）
    lg_avatar = draw_avatar_lg(56)
    total_bytes += _append_a8_asset(lines, "botbod_icon_avatar_lg", lg_avatar)
    tile_lg = Image.new("RGBA", (56, 56), (245, 196, 61, 255))
    tile_lg.putalpha(lg_avatar)
    preview_sheet.paste(tile_lg, (20 + len(SHAPES) * 104, 72), tile_lg)

    lines.extend(["#ifdef __cplusplus", "}", "#endif", ""])
    out_h.write_text("\n".join(lines), encoding="utf-8")

    preview_path = REPO_ROOT / "var" / "ui_icons_preview.png"
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_sheet.save(preview_path)
    print(
        f"已生成 {out_h}: {len(ICONS)} 枚 24x24 图标 + 1 枚 56x56 高清角色徽标 "
        f"+ {len(SHAPES)} 枚有机异形按钮蒙版, "
        f"共 {total_bytes / 1024:.2f} KiB, 预览图: {preview_path}"
    )


if __name__ == "__main__":
    main()
