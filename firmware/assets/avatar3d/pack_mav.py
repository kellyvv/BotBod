#!/usr/bin/env python3
# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 合规无 GPL 的 BBAV01 / MAV 3D 动画包自主编码打包与高清预览导出工具。

合规红线守卫：
  - 仅调用非 GPL 开源或系统原生 H.264 编码后端（优先 libopenh264，其次 macOS 原生
    h264_videotoolbox），严禁使用任何 GPL 许可的视频编码器；
  - 产出严格满足 BotBod 单参考帧低内存解码契约的自主 BBAV01 / MAV 容器动画包；
  - 同步导出高清 480x480 MP4、循环 GIF 与 6 状态总览图，方便人工视觉验收；
  - 所有产物采用原子写入实体文件，绝不生成符号链接，零外部子模块依赖。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

sys.dont_write_bytecode = True

AVATAR3D_DIR = Path(__file__).resolve().parent
if str(AVATAR3D_DIR) not in sys.path:
    sys.path.insert(0, str(AVATAR3D_DIR))

from validate_mav import (  # noqa: E402
    BBAV_MAGIC,
    CLIP_KINDS,
    CLIP_STRUCT,
    FRAME_STRUCT,
    HEADER_STRUCT,
    MAV_HD_MAGIC,
    MAV_MAGIC,
    MAX_CLIP_FRAMES,
    MAX_EDGE_V1,
    MAX_FRAME_BYTES,
    MAX_HD_FRAME_BYTES,
    MAX_PACK_BYTES,
    MavValidationError,
    validate_mav_bytes,
    verify_mav_bitstream,
)

SUPPORTED_EDGES: tuple[int, ...] = (160, 192, 224, 240, 288, 320, 352, 384)
SUPPORTED_CONTAINER_FORMATS: tuple[str, ...] = ("auto", "bbav01", "mavpk01", "mavpk02")

# 仅允许非 GPL 的开源或平台原生 H.264 编码器白名单
ALLOWED_NON_GPL_ENCODERS: tuple[str, ...] = (
    "libopenh264",
    "h264_videotoolbox",
)

# 默认各剪辑循环策略（IDLE/倾听/思考/播报/高危审批举盾持续循环；庆祝单次播完回待机）
DEFAULT_LOOP_MAP: dict[str, bool] = {
    "idle": True,
    "waking": True,
    "working": True,
    "making_something": True,
    "waiting_for_subagents": True,
    "milestone_level_up": False,
}

# 6 状态总览图最具表现力的代表关键帧索引（与 render_bod_capsule.py 对齐）
CLIP_PREVIEW_KEYFRAME_IDX: dict[str, int] = {
    "idle": 8,
    "waking": 14,
    "working": 20,
    "making_something": 14,
    "waiting_for_subagents": 16,
    "milestone_level_up": 17,
}

# 6 状态总览图标题标注（纯 ASCII 回退以保证跨平台内置字体清晰锐利）
CLIP_BADGE_LABELS: dict[str, str] = {
    "idle": "01 IDLE",
    "waking": "02 WAKING",
    "working": "03 WORKING",
    "making_something": "04 SPEAKING",
    "waiting_for_subagents": "05 ALERT SHIELD",
    "milestone_level_up": "06 CELEBRATE",
}

_NAL_START_RE = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def resolve_ffmpeg(explicit: str | None = None) -> str:
    """优先查找带完整非 GPL 编码后端的 FFmpeg 可执行文件。"""
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for preset in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if Path(preset).is_file():
            candidates.append(preset)
    found = shutil.which("ffmpeg")
    if found:
        candidates.append(found)

    for cand in candidates:
        if Path(cand).is_file() or shutil.which(cand):
            return cand
    raise RuntimeError("未找到可用的 ffmpeg 可执行文件")


def detect_non_gpl_encoder(ffmpeg_bin: str, preferred: str = "auto") -> str:
    """探测并返回白名单内的非 GPL H.264 编码器。"""
    if preferred != "auto":
        if preferred not in ALLOWED_NON_GPL_ENCODERS:
            raise ValueError(
                f"拒绝非白名单编码器 {preferred!r}；"
                f"仅允许非 GPL 编码后端: {ALLOWED_NON_GPL_ENCODERS}"
            )
    proc = subprocess.run(
        [ffmpeg_bin, "-hide_banner", "-encoders"],
        capture_output=True,
        text=True,
        check=True,
    )
    available: set[str] = set()
    for enc in ALLOWED_NON_GPL_ENCODERS:
        if re.search(rf"\b{re.escape(enc)}\b", proc.stdout):
            available.add(enc)

    if preferred != "auto":
        if preferred not in available:
            raise RuntimeError(f"当前 ffmpeg ({ffmpeg_bin}) 未编译白名单编码器 {preferred}")
        return preferred

    for enc in ALLOWED_NON_GPL_ENCODERS:
        if enc in available:
            return enc
    raise RuntimeError(
        f"当前 ffmpeg ({ffmpeg_bin}) 缺少受支持的非 GPL H.264 编码器 {ALLOWED_NON_GPL_ENCODERS}"
    )


def split_and_normalize_access_units(
    h264_annexb: bytes,
    *,
    max_frame_bytes: int = MAX_FRAME_BYTES,
) -> list[bytes]:
    """将 Annex-B H.264 裸流按 AUD 拆分为帧级访问单元并规范化 4 字节起始码。"""
    matches = list(_NAL_START_RE.finditer(h264_annexb))
    aud_starts = [
        m.start()
        for m in matches
        if m.end() < len(h264_annexb) and (h264_annexb[m.end()] & 0x1F) == 9
    ]
    if not aud_starts or aud_starts[0] != 0:
        raise MavValidationError(
            "missing_aud_prefix",
            "编码输出缺少前导 AUD NAL（请确保开启 h264_metadata=aud=insert）",
        )

    raw_units = [
        h264_annexb[start:end]
        for start, end in zip(aud_starts, aud_starts[1:] + [len(h264_annexb)], strict=True)
    ]
    units: list[bytes] = []
    for idx, unit in enumerate(raw_units):
        # 统一规范为 4 字节起始码 00 00 00 01 09，严格满足端侧帧边界前置校验
        if unit.startswith(b"\x00\x00\x01"):
            unit = b"\x00" + unit
        if not unit.startswith(b"\x00\x00\x00\x01\x09"):
            raise MavValidationError("missing_aud_prefix", f"第 {idx} 帧起始码规范化失败")
        if not (6 <= len(unit) <= max_frame_bytes):
            raise MavValidationError(
                "invalid_frame_size",
                f"第 {idx} 帧大小 {len(unit)} 字节超出 [6, {max_frame_bytes}] 限制",
            )
        units.append(unit)

    if not (1 <= len(units) <= MAX_CLIP_FRAMES):
        raise MavValidationError("invalid_frame_count", f"帧数 {len(units)} 超出上限")

    first_nals = {
        units[0][m.end()] & 0x1F
        for m in _NAL_START_RE.finditer(units[0])
        if m.end() < len(units[0])
    }
    if not {5, 7, 8}.issubset(first_nals):
        raise MavValidationError(
            "missing_keyframe_headers",
            f"首帧缺少 SPS(7)/PPS(8)/IDR(5)，实际 NAL 集合={sorted(first_nals)}",
        )
    return units


def encode_png_sequence_to_units(
    frames_dir: Path,
    *,
    ffmpeg_bin: str,
    encoder: str,
    edge: int = 240,
    fps: int = 20,
    bitrate_kbps: int = 280,
    quality: int | None = None,
) -> list[bytes]:
    """使用非 GPL 编码器将 PNG 帧序列编码为单参考帧 Constrained Baseline 访问单元列表。"""
    if edge not in SUPPORTED_EDGES:
        raise ValueError(f"不支持的固件动画边长: {edge}")
    if not (1 <= fps <= 24):
        raise ValueError(f"不支持的固件帧率: {fps}")
    if quality is not None and not (30 <= quality <= 95):
        raise ValueError(f"不支持的恒定画质档位: {quality}（合法区间 30..95）")

    pngs = sorted(frames_dir.glob("frame_*.png"))
    if not pngs:
        raise FileNotFoundError(f"帧目录为空: {frames_dir}")

    vf = (
        f"scale={edge}:{edge}:flags=lanczos,"
        f"pad={edge}:{edge}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p"
    )
    maxrate_kbps = max(bitrate_kbps + 80, int(bitrate_kbps * 1.35))
    bufsize_kbps = maxrate_kbps

    with tempfile.TemporaryDirectory(prefix="botbod-enc-") as tmp_str:
        out_h264 = Path(tmp_str) / "clip.h264"
        cmd = [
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
            "-sn",
            "-dn",
            "-frames:v",
            str(min(len(pngs), MAX_CLIP_FRAMES)),
            "-vf",
            vf,
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            encoder,
        ]
        if encoder == "libopenh264":
            cmd.extend(
                [
                    "-profile:v",
                    "constrained_baseline",
                    "-g",
                    str(MAX_CLIP_FRAMES),
                    "-bf",
                    "0",
                    "-b:v",
                    f"{bitrate_kbps}k",
                    "-maxrate",
                    f"{maxrate_kbps}k",
                    "-rc_mode",
                    "bitrate",
                    "-allow_skip_frames",
                    "0",
                ]
            )
        elif encoder == "h264_videotoolbox":
            cmd.extend(
                [
                    "-profile:v",
                    "constrained_baseline",
                    "-coder",
                    "cavlc",
                    "-bf",
                    "0",
                    "-max_ref_frames",
                    "1",
                    "-g",
                    str(MAX_CLIP_FRAMES),
                ]
            )
            if quality is not None:
                # 恒定画质 VBR + realtime=1：确保 SPS 锁定单参考帧（适配端侧轻量软解），
                # 同时为 IDR 首帧分配充足码流，彻底消灭循环接缝清晰度呼吸闪烁
                cmd.extend(["-realtime", "1", "-q:v", str(quality)])
            else:
                cmd.extend(
                    [
                        "-b:v",
                        f"{bitrate_kbps}k",
                        "-maxrate",
                        f"{maxrate_kbps}k",
                        "-bufsize",
                        f"{bufsize_kbps}k",
                    ]
                )
        else:
            raise ValueError(f"未实现的编码器配置: {encoder}")

        cmd.extend(["-bsf:v", "h264_metadata=aud=insert", "-f", "h264", str(out_h264)])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg 编码失败 ({encoder}): {proc.stderr}")
        raw_h264 = out_h264.read_bytes()

    max_frame_bytes = MAX_HD_FRAME_BYTES if edge > MAX_EDGE_V1 else MAX_FRAME_BYTES
    return split_and_normalize_access_units(raw_h264, max_frame_bytes=max_frame_bytes)


def _select_pack_magic(container_format: str, edge: int) -> bytes:
    """根据容器格式选项与目标分辨率选择头部魔数。"""
    fmt = container_format.lower()
    if fmt == "bbav01":
        return BBAV_MAGIC
    if fmt == "mavpk01":
        return MAV_MAGIC
    if fmt == "mavpk02":
        return MAV_HD_MAGIC
    if fmt == "auto":
        return MAV_HD_MAGIC if edge > MAX_EDGE_V1 else MAV_MAGIC
    raise ValueError(f"不支持的容器格式: {container_format}")


def build_mav_pack_bytes(
    *,
    source: bytes,
    clips: dict[str, list[bytes]],
    edge: int = 240,
    fps: int = 20,
    loop_map: dict[str, bool] | None = None,
    container_format: str = "auto",
) -> bytes:
    """将多剪辑 H.264 访问单元封装为标准 BBAV01 / MAV 二进制字节流并立即自检。"""
    if len(source) != 32:
        raise ValueError("source 必须严格为 32 字节")
    if "idle" not in clips:
        raise ValueError("必须包含 idle 剪辑")

    effective_loop = dict(DEFAULT_LOOP_MAP)
    if loop_map:
        effective_loop.update(loop_map)
    effective_loop["idle"] = True  # 硬约束：IDLE 必须循环

    payload = bytearray()
    coverage = 0

    ordered_kinds = sorted(clips.keys(), key=lambda name: CLIP_KINDS.index(name))
    for kind_name in ordered_kinds:
        units = clips[kind_name]
        if not (1 <= len(units) <= MAX_CLIP_FRAMES):
            raise ValueError(f"剪辑 {kind_name} 帧数越界: {len(units)}")
        body = bytearray()
        for unit in units:
            body.extend(FRAME_STRUCT.pack(len(unit), zlib.crc32(unit) & 0xFFFFFFFF))
            body.extend(unit)
        kind_idx = CLIP_KINDS.index(kind_name)
        is_loop = 1 if effective_loop.get(kind_name, True) else 0
        payload.extend(
            CLIP_STRUCT.pack(
                kind_idx,
                is_loop,
                len(units),
                len(body),
                zlib.crc32(body) & 0xFFFFFFFF,
            )
        )
        payload.extend(body)
        coverage |= 1 << kind_idx

    total_size = HEADER_STRUCT.size + len(payload)
    if total_size > MAX_PACK_BYTES:
        raise MavValidationError(
            "invalid_pack_size",
            f"动画包总大小 {total_size} 字节超过 1 MiB ({MAX_PACK_BYTES}) 硬上限",
        )

    pack_magic = _select_pack_magic(container_format, edge)
    header_prefix = HEADER_STRUCT.pack(
        pack_magic,
        total_size,
        edge,
        edge,
        fps,
        len(ordered_kinds),
        coverage,
        zlib.crc32(payload) & 0xFFFFFFFF,
        source,
        0,
    )[:-4]
    header_crc = zlib.crc32(header_prefix) & 0xFFFFFFFF
    pack_bytes = header_prefix + struct.pack("<I", header_crc) + bytes(payload)

    # 封装后强制闭环自检
    validate_mav_bytes(pack_bytes, expected_source=source)
    return pack_bytes


def export_hd_previews(
    frames_root: Path,
    clip_names: list[str],
    *,
    ffmpeg_bin: str,
    encoder: str,
    fps: int,
    mp4_path: Path,
    gif_path: Path,
    contact_sheet_path: Path,
    gif_edge: int = 288,
    gif_fps: int = 15,
    tile_px: int = 320,
) -> dict[str, Any]:
    """根据高清 480x480 源帧导出 6 态连播 MP4、循环 GIF 与 3x2 环形总览图。"""
    ordered = sorted(clip_names, key=lambda name: CLIP_KINDS.index(name))
    all_frames: list[Path] = []
    keyframes: list[tuple[str, Path]] = []

    for clip_name in ordered:
        cdir = frames_root / clip_name
        pngs = sorted(cdir.glob("frame_*.png"))
        if not pngs:
            continue
        all_frames.extend(pngs)
        # 优先采用各剪辑最具表现力的代表关键帧做 3x2 总览图
        preferred_idx = CLIP_PREVIEW_KEYFRAME_IDX.get(clip_name, len(pngs) // 3)
        kf_idx = min(len(pngs) - 1, max(0, preferred_idx))
        keyframes.append((clip_name, pngs[kf_idx]))

    if not all_frames:
        raise RuntimeError(f"未在 {frames_root} 找到任何 PNG 帧")

    with tempfile.TemporaryDirectory(prefix="botbod-prev-") as tmp_str:
        tmp = Path(tmp_str)
        # 1. 通过 image2pipe 按序输入高清 480x480 PNG 帧，零临时符号链接、跨 FFmpeg 版本稳定
        tmp_mp4 = tmp / "preview.mp4"
        mp4_cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-f",
            "image2pipe",
            "-vcodec",
            "png",
            "-framerate",
            str(fps),
            "-i",
            "-",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            encoder,
            *(["-q:v", "82"] if encoder == "h264_videotoolbox" else ["-b:v", "2400k"]),
            "-movflags",
            "+faststart",
            str(tmp_mp4),
        ]
        raw_stream = b"".join(fp.read_bytes() for fp in all_frames)
        proc_mp4 = subprocess.run(
            mp4_cmd,
            input=raw_stream,
            capture_output=True,
            check=False,
            timeout=120,
        )
        if proc_mp4.returncode != 0:
            err_text = proc_mp4.stderr.decode("utf-8", errors="replace")
            raise RuntimeError(f"导出高清预览 MP4 失败: {err_text}")
        _atomic_write_bytes(mp4_path, tmp_mp4.read_bytes())

        # 2. 调色板优化循环 GIF（支持高清分辨率与 256 色高细腻度调色板）
        palette_png = tmp / "palette.png"
        tmp_gif = tmp / "preview.gif"
        gif_vf_base = f"fps={gif_fps},scale={gif_edge}:{gif_edge}:flags=lanczos"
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
                f"{gif_vf_base},palettegen=max_colors=256:stats_mode=diff",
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
                f"{gif_vf_base}[x];[x][1:v]paletteuse=dither=sierra2_4a",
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

    # 3. 3x2 圆形 AMOLED 模拟总览图（展示 6 大状态在圆形黑屏上的真实视觉表现）
    pad = 24
    cols, rows = 3, 2
    sheet_w = cols * tile_px + (cols + 1) * pad
    sheet_h = rows * (tile_px + 34) + (rows + 1) * pad
    sheet = Image.new("RGB", (sheet_w, sheet_h), (8, 10, 16))
    draw = ImageDraw.Draw(sheet)

    # 预制圆形蒙版与细银环边框
    circle_mask = Image.new("L", (tile_px, tile_px), 0)
    ImageDraw.Draw(circle_mask).ellipse((4, 4, tile_px - 5, tile_px - 5), fill=255)

    for idx, (clip_name, kf_path) in enumerate(keyframes[:6]):
        c = idx % cols
        r = idx // cols
        x0 = pad + c * (tile_px + pad)
        y0 = pad + r * (tile_px + 34 + pad)
        with Image.open(kf_path) as im:
            resized = im.convert("RGB").resize((tile_px, tile_px), Image.Resampling.LANCZOS)
        sheet.paste(resized, (x0, y0), circle_mask)
        ring_col = (245, 168, 36) if clip_name == "waiting_for_subagents" else (58, 198, 224)
        draw.ellipse(
            (x0 + 3, y0 + 3, x0 + tile_px - 4, y0 + tile_px - 4), outline=ring_col, width=3
        )
        label = CLIP_BADGE_LABELS.get(clip_name, clip_name.upper())
        draw.text(
            (x0 + tile_px // 2 - len(label) * 3, y0 + tile_px + 10), label, fill=(226, 236, 248)
        )

    with tempfile.TemporaryDirectory(prefix="botbod-sheet-") as tmp_str:
        tmp_sheet = Path(tmp_str) / "sheet.png"
        sheet.save(tmp_sheet, format="PNG", optimize=True)
        _atomic_write_bytes(contact_sheet_path, tmp_sheet.read_bytes())

    return {
        "preview_mp4": mp4_path.name,
        "preview_mp4_bytes": mp4_path.stat().st_size,
        "preview_gif": gif_path.name,
        "preview_gif_bytes": gif_path.stat().st_size,
        "contact_sheet_png": contact_sheet_path.name,
        "contact_sheet_bytes": contact_sheet_path.stat().st_size,
        "total_preview_frames": len(all_frames),
    }


def _compute_deterministic_source(pack_id: str, clip_units: dict[str, list[bytes]]) -> bytes:
    """为原创 3D 动画包计算确定的 32 字节来源指纹。"""
    h = hashlib.sha256()
    h.update(b"botbod-3d-mav-v1\x00")
    h.update(pack_id.encode("utf-8"))
    for name in sorted(clip_units.keys(), key=lambda n: CLIP_KINDS.index(n)):
        h.update(b"\x00" + name.encode("utf-8") + b":")
        for unit in clip_units[name]:
            h.update(struct.pack("<I", len(unit)))
            h.update(hashlib.sha256(unit).digest())
    return h.digest()


def default_display_name_for_pack(pack_id: str) -> str:
    """根据包 ID 推导友好的默认显示名称，避免多角色扩展时硬编码。"""
    if pack_id == "bod-capsule":
        return "Bod Capsule 3D"
    if pack_id == "starling-fluff":
        return "Starling Fluff HD"
    parts = [seg.capitalize() for seg in re.split(r"[-_]+", pack_id) if seg]
    return (" ".join(parts) + " 3D") if parts else "BotBod Avatar 3D"


def build_bitrate_ladder(target_kbps: int) -> list[int]:
    """为任意合法目标码率构造严格单调递减且无重复的自动降码率重试阶梯。"""
    if target_kbps < 64 or target_kbps > 4000:
        raise ValueError(f"目标码率 {target_kbps} kbps 超出合法区间 [64, 4000]")

    ladder: list[int] = [target_kbps]
    for ratio in (0.92, 0.84, 0.72, 0.60):
        cand = max(64, int(round(target_kbps * ratio)))
        if cand < ladder[-1]:
            ladder.append(cand)
    floor_kbps = min(140, target_kbps)
    if floor_kbps < ladder[-1]:
        ladder.append(floor_kbps)
    return ladder


def build_quality_ladder(target_quality: int) -> list[int]:
    """为 VideoToolbox 恒定画质模式构造严格单调递减且无重复的重试阶梯。"""
    if target_quality < 30 or target_quality > 95:
        raise ValueError(f"目标画质 {target_quality} 超出合法区间 [30, 95]")

    ladder: list[int] = [target_quality]
    for delta in (2, 4, 6, 8, 12, 16, 22):
        cand = max(30, target_quality - delta)
        if cand < ladder[-1]:
            ladder.append(cand)
    return ladder


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="将 3D PNG 帧序列打包为合规 BBAV01 / MAV 动画包与高清预览"
    )
    parser.add_argument(
        "--frames-dir", type=Path, required=True, help="包含各剪辑子目录的 frames 根目录"
    )
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="输出发布目录（如 firmware/assets/dist）"
    )
    parser.add_argument(
        "--pack-id", default="bod-capsule", help="动画包逻辑 ID（默认 bod-capsule）"
    )
    parser.add_argument(
        "--display-name",
        default=None,
        help="动画包可读展示名称（默认按 pack-id 自动推导，bod-capsule 为 Bod Capsule 3D）",
    )
    parser.add_argument(
        "--stem", default="bod_capsule_3d", help="输出文件名前缀（默认 bod_capsule_3d）"
    )
    parser.add_argument(
        "--format",
        dest="container_format",
        default="auto",
        choices=SUPPORTED_CONTAINER_FORMATS,
        help="输出容器格式（auto 按边长自动选择 MAVPK01/MAVPK02，或显式指定自主 BBAV01）",
    )
    parser.add_argument(
        "--edge",
        type=int,
        default=240,
        choices=SUPPORTED_EDGES,
        help=(
            "固件端编码分辨率（<=240 默认打包为 MAVPK01，"
            ">240 如微雪 1.75C 320 打包为 MAVPK02，或通过 --format bbav01 写入自主头）"
        ),
    )
    parser.add_argument("--fps", type=int, default=20, help="动画帧率（1..24，默认 20）")
    parser.add_argument(
        "--bitrate-kbps",
        type=int,
        default=500,
        help="目标编码码率 kbps（默认 500，吃满画质红利）",
    )
    parser.add_argument(
        "--quality",
        type=int,
        default=None,
        help=(
            "可选恒定画质 VBR 档位（30..95，h264_videotoolbox 专用，推荐 74..78，"
            "为 IDR 首帧分配充足码流并彻底消除循环呼吸糊化）"
        ),
    )
    parser.add_argument(
        "--safe-target-bytes",
        type=int,
        default=920_000,
        help="目标体积软上限字节数（默认 920000，多包内置时可压低以适配 4 MiB 分区）",
    )
    parser.add_argument(
        "--gif-edge", type=int, default=288, help="预览 GIF 边长像素（默认 288，高清可设 320/360）"
    )
    parser.add_argument(
        "--tile-px", type=int, default=320, help="6 态圆形总览图单格直径像素（默认 320）"
    )
    parser.add_argument("--ffmpeg", default=None, help="显式指定 ffmpeg 路径")
    parser.add_argument(
        "--encoder",
        default="auto",
        choices=("auto", *ALLOWED_NON_GPL_ENCODERS),
        help="显式指定非 GPL 编码后端（默认 auto）",
    )
    parser.add_argument(
        "--skip-stream-verify",
        action="store_true",
        help="跳过打包后的纯 Python 比特流/SPS 深度校验（默认开启）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    ffmpeg_bin = resolve_ffmpeg(args.ffmpeg)
    encoder = detect_non_gpl_encoder(ffmpeg_bin, preferred=args.encoder)

    available_clips = [name for name in CLIP_KINDS if (args.frames_dir / name).is_dir()]
    if "idle" not in available_clips:
        raise RuntimeError(f"帧目录 {args.frames_dir} 缺少必需的 idle 剪辑子目录")

    # 若启用 h264_videotoolbox 恒定画质 VBR，按严格递减画质阶梯搜索最高清且满足体积预算的档位；
    # 否则按严格递减码率阶梯重试，确保不超目标软上限与 1 MiB 硬上限
    safe_target_bytes = min(args.safe_target_bytes, MAX_PACK_BYTES)
    use_quality_mode = args.quality is not None and encoder == "h264_videotoolbox"
    pack_bytes: bytes | None = None
    source_bytes = b""
    used_bitrate = args.bitrate_kbps
    used_quality: int | None = None
    clip_units: dict[str, list[bytes]] = {}

    if use_quality_mode:
        assert args.quality is not None
        quality_ladder = build_quality_ladder(args.quality)
        for qv in quality_ladder:
            clip_units = {}
            for clip_name in available_clips:
                clip_units[clip_name] = encode_png_sequence_to_units(
                    args.frames_dir / clip_name,
                    ffmpeg_bin=ffmpeg_bin,
                    encoder=encoder,
                    edge=args.edge,
                    fps=args.fps,
                    bitrate_kbps=args.bitrate_kbps,
                    quality=qv,
                )
            source_bytes = _compute_deterministic_source(args.pack_id, clip_units)
            try:
                candidate = build_mav_pack_bytes(
                    source=source_bytes,
                    clips=clip_units,
                    edge=args.edge,
                    fps=args.fps,
                    container_format=args.container_format,
                )
            except MavValidationError as exc:
                if exc.code == "invalid_pack_size" and qv != quality_ladder[-1]:
                    continue
                raise
            if len(candidate) <= safe_target_bytes or (
                qv == quality_ladder[-1] and len(candidate) <= MAX_PACK_BYTES
            ):
                pack_bytes = candidate
                used_quality = qv
                total_frames_cnt = sum(len(u) for u in clip_units.values())
                duration_s = max(0.1, total_frames_cnt / float(args.fps))
                used_bitrate = int(round((len(candidate) * 8.0) / duration_s / 1000.0))
                break
    else:
        bitrate_ladder = build_bitrate_ladder(args.bitrate_kbps)
        for br in bitrate_ladder:
            clip_units = {}
            for clip_name in available_clips:
                clip_units[clip_name] = encode_png_sequence_to_units(
                    args.frames_dir / clip_name,
                    ffmpeg_bin=ffmpeg_bin,
                    encoder=encoder,
                    edge=args.edge,
                    fps=args.fps,
                    bitrate_kbps=br,
                )
            source_bytes = _compute_deterministic_source(args.pack_id, clip_units)
            try:
                candidate = build_mav_pack_bytes(
                    source=source_bytes,
                    clips=clip_units,
                    edge=args.edge,
                    fps=args.fps,
                    container_format=args.container_format,
                )
            except MavValidationError as exc:
                if exc.code == "invalid_pack_size" and br != bitrate_ladder[-1]:
                    continue
                raise
            if len(candidate) <= safe_target_bytes or (
                br == bitrate_ladder[-1] and len(candidate) <= MAX_PACK_BYTES
            ):
                pack_bytes = candidate
                used_bitrate = br
                break

    assert pack_bytes is not None
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    mav_path = out_dir / f"{args.stem}.mav"
    mp4_path = out_dir / f"{args.stem}_preview.mp4"
    gif_path = out_dir / f"{args.stem}_preview.gif"
    sheet_path = out_dir / f"{args.stem}_contact_sheet.png"
    manifest_path = out_dir / f"{args.stem}_manifest.json"

    _atomic_write_bytes(mav_path, pack_bytes)
    meta = validate_mav_bytes(pack_bytes, expected_source=source_bytes)

    stream_report: dict[str, Any] | None = None
    if not args.skip_stream_verify:
        stream_report = verify_mav_bitstream(mav_path)

    preview_meta = export_hd_previews(
        args.frames_dir,
        available_clips,
        ffmpeg_bin=ffmpeg_bin,
        encoder=encoder,
        fps=args.fps,
        mp4_path=mp4_path,
        gif_path=gif_path,
        contact_sheet_path=sheet_path,
        gif_edge=args.gif_edge,
        gif_fps=min(16, args.fps),
        tile_px=args.tile_px,
    )

    display_name = args.display_name or default_display_name_for_pack(args.pack_id)
    manifest = {
        "schema_version": 1,
        "license": "Apache-2.0",
        "pack_id": args.pack_id,
        "display_name": display_name,
        "encoder_backend": encoder,
        "target_bitrate_kbps": used_bitrate,
        "target_quality": used_quality,
        "mav_file": mav_path.name,
        "mav": meta,
        "stream_verified": stream_report,
        "previews": preview_meta,
    }
    _atomic_write_bytes(
        manifest_path,
        (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
    )
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
