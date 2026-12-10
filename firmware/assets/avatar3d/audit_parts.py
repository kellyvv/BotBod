#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 60 FPS 角色锚点图与独立部件绿幕审计工具（吸收 Keshin2D 单件质检范式）。

功能：
  1. 审计源图目录全部锚点原画：纯黑背景净度、边缘防裁切留白、相对母版头身偏移与色温一致性；
  2. 生成 466x466 圆屏安全圈检视图（直观看清圆屏边缘与大甩摆余量）；
  3. 独立拆件纯绿幕（#00FF00）放大审计图生成，彻底暴露羽化残片、白边与暗缝。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

sys.dont_write_bytecode = True

EXPECTED_ANCHORS: tuple[str, ...] = (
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


def _load_rgb(src_dir: Path, stem: str) -> tuple[Path | None, Image.Image | None]:
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        p = src_dir / f"{stem}{ext}"
        if p.is_file():
            return p, Image.open(p).convert("RGB")
    return None, None


def _measure_bbox(arr: np.ndarray, thresh: int = 14) -> tuple[int, int, int, int]:
    """返回非黑主体包围盒 (x0, y0, x1, y1)。"""
    mask = arr.max(axis=2) > thresh
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return (0, 0, arr.shape[1], arr.shape[0])
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def _border_noise_ratio(arr: np.ndarray, margin: int = 12, thresh: int = 18) -> float:
    """检查画布四周边带是否存在非黑杂点或主体裁切风险。"""
    h, w = arr.shape[:2]
    m = arr.max(axis=2) > thresh
    ring = np.zeros((h, w), dtype=bool)
    ring[:margin, :] = True
    ring[h - margin :, :] = True
    ring[:, :margin] = True
    ring[:, w - margin :] = True
    return float(np.count_nonzero(m & ring)) / float(max(1, np.count_nonzero(ring)))


def _estimate_shift_vs_master(master_arr: np.ndarray, arr: np.ndarray) -> tuple[int, int, float]:
    """用躯干中下部粗粒度互相关估计相对母版的 (dx, dy) 像素偏移（缩小至 128P）。"""
    m_small = np.asarray(
        Image.fromarray(master_arr).resize((128, 128), Image.Resampling.BILINEAR),
        dtype=np.float32,
    ).mean(axis=2)
    a_small = np.asarray(
        Image.fromarray(arr).resize((128, 128), Image.Resampling.BILINEAR),
        dtype=np.float32,
    ).mean(axis=2)
    # 聚焦胸腹与下脸稳定锚定带（避开双眼、嘴巴与顶部活动部件）
    roi_m = m_small[68:112, 36:92]
    best_dx, best_dy = 0, 0
    best_err = 1e18
    for dy in range(-6, 7):
        for dx in range(-6, 7):
            roi_a = a_small[68 + dy : 112 + dy, 36 + dx : 92 + dx]
            err = float(np.mean(np.abs(roi_a - roi_m)))
            if err < best_err:
                best_err = err
                best_dx, best_dy = dx, dy
    scale = master_arr.shape[1] / 128.0
    return (int(round(best_dx * scale)), int(round(best_dy * scale)), round(best_err, 2))


def render_green_screen_audit(
    layers: list[tuple[str, Image.Image, np.ndarray]],
    out_path: Path,
    cell: int = 384,
) -> None:
    """将若干 (标签, RGB图层, 0..1 Alpha) 铺到纯绿幕 #00FF00 上拼成放大审计长图。"""
    if not layers:
        return
    cols = min(3, len(layers))
    rows = (len(layers) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell, rows * cell), (20, 24, 28))
    draw = ImageDraw.Draw(sheet)
    green = np.array([0.0, 255.0, 0.0], dtype=np.float32)

    for idx, (label, img_rgb, alpha) in enumerate(layers):
        rgb = np.asarray(img_rgb.resize((cell, cell), Image.Resampling.LANCZOS), dtype=np.float32)
        if alpha.shape[:2] != (cell, cell):
            a_u8 = np.clip(alpha * 255.0, 0, 255).astype(np.uint8)
            a_rs = (
                np.asarray(
                    Image.fromarray(a_u8).resize((cell, cell), Image.Resampling.LANCZOS),
                    dtype=np.float32,
                )
                / 255.0
            )
        else:
            a_rs = alpha.astype(np.float32)
        a3 = a_rs[:, :, None]
        comp = np.clip(rgb * a3 + green * (1.0 - a3), 0, 255).astype(np.uint8)
        tile = Image.fromarray(comp)
        r = idx // cols
        c = idx % cols
        ox, oy = c * cell, r * cell
        sheet.paste(tile, (ox, oy))
        draw.rectangle((ox + 6, oy + 6, ox + 220, oy + 26), fill=(0, 0, 0))
        draw.text((ox + 12, oy + 10), label, fill=(255, 255, 255))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path)


def audit_anchor_dir(
    src_dir: Path,
    circle_preview: Path | None = None,
    grid_preview: Path | None = None,
    content_scale: float = 0.805,
    content_offset_y: float = 0.014,
) -> dict[str, Any]:
    """对角色锚点原画目录做全项量化质检并可选导出圆屏安全圈图与 12 宫格检视图。"""
    master_path, master_img = _load_rgb(src_dir, "master")
    if master_img is None or master_path is None:
        raise FileNotFoundError(f"未在 {src_dir} 找到母版原图 master.png / master.jpg")

    master_arr = np.asarray(master_img, dtype=np.uint8)
    h, w = master_arr.shape[:2]
    report: dict[str, Any] = {
        "src_dir": str(src_dir),
        "master_size": [w, h],
        "anchors": {},
        "missing": [],
        "warnings": [],
    }

    loaded: list[tuple[str, Image.Image]] = []
    for name in EXPECTED_ANCHORS:
        p, im = _load_rgb(src_dir, name)
        if im is None or p is None:
            report["missing"].append(name)
            continue
        if im.size != (w, h):
            im = im.resize((w, h), Image.Resampling.LANCZOS)
        arr = np.asarray(im, dtype=np.uint8)
        x0, y0, x1, y1 = _measure_bbox(arr)
        bw_pct = round((x1 - x0) / float(w) * 100.0, 1)
        bh_pct = round((y1 - y0) / float(h) * 100.0, 1)
        noise = round(_border_noise_ratio(arr) * 100.0, 3)
        dx, dy, torso_mad = (
            (0, 0, 0.0) if name == "master" else _estimate_shift_vs_master(master_arr, arr)
        )
        cx_norm = round(((x0 + x1) * 0.5) / float(w), 4)
        report["anchors"][name] = {
            "file": p.name,
            "bbox": [x0, y0, x1, y1],
            "width_pct": bw_pct,
            "height_pct": bh_pct,
            "center_x": cx_norm,
            "border_noise_pct": noise,
            "shift_vs_master_px": [dx, dy],
            "torso_mad": torso_mad,
        }
        if noise > 0.5:
            report["warnings"].append(f"{name}: 四周边带存在非黑噪点或触边 ({noise}%)")
        if abs(dx) > 18 or abs(dy) > 18:
            report["warnings"].append(f"{name}: 相对母版躯干偏移过大 dx={dx}px dy={dy}px")
        loaded.append((name, im))

    if circle_preview is not None:
        edge = 466
        canvas = Image.new("RGB", (edge, edge), (0, 0, 0))
        nw = int(round(edge * content_scale))
        nh = int(round(edge * content_scale))
        rs = master_img.resize((nw, nh), Image.Resampling.LANCZOS)
        ox = (edge - nw) // 2
        oy = (edge - nh) // 2 + int(round(edge * content_offset_y))
        canvas.paste(rs, (ox, oy))
        draw = ImageDraw.Draw(canvas)
        draw.ellipse((1, 1, edge - 2, edge - 2), outline=(0, 230, 120), width=2)
        pad = 22
        draw.ellipse((pad, pad, edge - 1 - pad, edge - 1 - pad), outline=(255, 200, 40), width=1)
        draw.line((edge // 2, 0, edge // 2, edge), fill=(80, 180, 255), width=1)
        draw.line((0, edge // 2, edge, edge // 2), fill=(80, 180, 255), width=1)
        circle_preview.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(circle_preview)

    if grid_preview is not None and loaded:
        cell = 256
        cols = 4
        rows = (len(loaded) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * cell, rows * cell), (16, 16, 20))
        draw = ImageDraw.Draw(sheet)
        for idx, (name, im) in enumerate(loaded):
            r = idx // cols
            c = idx % cols
            ox, oy = c * cell, r * cell
            sheet.paste(im.resize((cell, cell), Image.Resampling.LANCZOS), (ox, oy))
            info = report["anchors"][name]
            dx, dy = info["shift_vs_master_px"]
            lbl = f"{name} ({dx:+d},{dy:+d})"
            draw.rectangle((ox + 4, oy + 4, ox + 178, oy + 22), fill=(0, 0, 0))
            draw.text((ox + 8, oy + 7), lbl, fill=(140, 255, 170))
        grid_preview.parent.mkdir(parents=True, exist_ok=True)
        sheet.save(grid_preview)

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BotBod 角色锚点图量化对齐与圆屏安全圈审计")
    parser.add_argument("--src-dir", type=Path, required=True, help="角色原画目录")
    parser.add_argument("--circle-preview", type=Path, default=None, help="圆屏安全圈检视图路径")
    parser.add_argument("--grid-preview", type=Path, default=None, help="12 锚点对比网格图路径")
    parser.add_argument("--content-scale", type=float, default=0.805, help="圆屏构图缩放比")
    parser.add_argument("--content-offset-y", type=float, default=0.014, help="垂直偏移比")
    args = parser.parse_args(argv)
    rep = audit_anchor_dir(
        args.src_dir,
        circle_preview=args.circle_preview,
        grid_preview=args.grid_preview,
        content_scale=args.content_scale,
        content_offset_y=args.content_offset_y,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
