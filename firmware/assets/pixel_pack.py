# Copyright 2026 BotBod Contributors
# SPDX-License-Identifier: Apache-2.0
"""BotBod 自主零外部依赖 BBPIX01 轻量像素形象打包、解码与校验模块。

二进制格式契约（小端序，64 字节固定头部 + 载荷）：
  - 0..8   (8s)  : 魔数固定为 b"BBPIX01\\x00"
  - 8..12  (I)   : total_size，整包字节长度（64..65536）
  - 12..14 (H)   : width，图像宽度（16..160）
  - 14..16 (H)   : height，图像高度（16..160）
  - 16..18 (H)   : palette_count，调色板条目数（1..64）
  - 18..20 (H)   : flags，保留标志位（当前固定为 0）
  - 20..24 (I)   : capabilities，设备端通用动效能力掩码（固定为 15）
  - 24..56 (32s) : source_key，32 字节源图 SHA-256 指纹
  - 56..60 (I)   : payload_crc32，偏移 64 至末尾的 IEEE CRC32
  - 60..64 (I)   : header_crc32，偏移 0..60 的 IEEE CRC32
  - 载荷区：
    1. palette_count 个小端 uint16 RGB565 调色板颜色（2 * palette_count 字节）
    2. width * height 字节调色板索引平面（每像素严格小于 palette_count）
    3. width * height 字节独立 8 位 Alpha 透明通道平面（至少存在一个非零像素）
"""

from __future__ import annotations

import hashlib
import io
import struct
import warnings
import zlib
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any

from PIL import Image, UnidentifiedImageError

MAGIC = b"BBPIX01\x00"
FORMAT_NAME = "BBPIX01"
HEADER = struct.Struct("<8sIHHHHI32sII")
HEADER_PREFIX = struct.Struct("<8sIHHHHI32sI")

ALLOWED_FORMATS: tuple[str, ...] = ("PNG", "JPEG", "WEBP")
SUPPORTED_PROFILES: tuple[int, ...] = (64, 96)
DEFAULT_CAPABILITIES = 15

MAX_EDGE = 2048
MAX_SOURCE_PIXELS = MAX_EDGE * MAX_EDGE
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_PACK_BYTES = 65_536
MIN_PACK_EDGE = 16
MAX_PACK_EDGE = 160
MIN_PALETTE_COLORS = 2
MAX_PALETTE_COLORS = 64
PREVIEW_SCALE = 4


class AvatarError(ValueError):
    """像素形象输入校验、编译打包或二进制校验失败异常。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


@dataclass(frozen=True)
class Compilation:
    """像素形象编译输出产物集合。"""

    pack: bytes
    preview_png: bytes
    manifest: dict[str, Any]


def _crc32(data: bytes | memoryview) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def rgb888_to_rgb565(r: int, g: int, b: int) -> int:
    """将 8 位 RGB 三通道量化为无符号 16 位 RGB565 整数。"""
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


def rgb565_to_rgb888(value: int) -> tuple[int, int, int]:
    """将 16 位 RGB565 整数按高位复制精确还原为 8 位 RGB 三元组。"""
    r5 = (value >> 11) & 0x1F
    g6 = (value >> 5) & 0x3F
    b5 = value & 0x1F
    return (
        (r5 << 3) | (r5 >> 2),
        (g6 << 2) | (g6 >> 4),
        (b5 << 3) | (b5 >> 2),
    )


def _encode_png_deterministic(image: Image.Image) -> bytes:
    """确定性编码静态 PNG，不包含时间戳等非确定性元数据。"""
    buf = io.BytesIO()
    image.save(buf, format="PNG", compress_level=9, optimize=False)
    return buf.getvalue()


def validate_image_bounds(encoded: bytes) -> None:
    """在解压缩像素前校验静态图像字节上限、格式、单帧性与尺寸边界。"""
    if type(encoded) is not bytes or not encoded:
        raise AvatarError("invalid_image")
    if len(encoded) > MAX_IMAGE_BYTES:
        raise AvatarError("image_bytes_exceeded")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(encoded), formats=list(ALLOWED_FORMATS)) as image:
                width, height = image.size
                if (
                    width < 1
                    or height < 1
                    or width > MAX_EDGE
                    or height > MAX_EDGE
                    or width * height > MAX_SOURCE_PIXELS
                ):
                    raise AvatarError("image_dimensions_exceeded")
                if image.format not in ALLOWED_FORMATS:
                    raise AvatarError("unsupported_image")
                if getattr(image, "n_frames", 1) != 1 or getattr(image, "is_animated", False):
                    raise AvatarError("animated_image")
                image.verify()
    except AvatarError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise AvatarError("image_dimensions_exceeded") from None
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        EOFError,
        OverflowError,
    ):
        raise AvatarError("invalid_image") from None


def _parse_source_key(encoded: bytes, source_key: str | None) -> bytes:
    """解析或计算 32 字节 source_key 摘要。"""
    if source_key is None:
        return hashlib.sha256(encoded).digest()
    if not isinstance(source_key, str) or len(source_key) != 64:
        raise AvatarError("invalid_source_key")
    try:
        raw = bytes.fromhex(source_key)
    except ValueError:
        raise AvatarError("invalid_source_key") from None
    if len(raw) != 32:
        raise AvatarError("invalid_source_key")
    return raw


def _remove_connected_white_background(image: Image.Image) -> Image.Image:
    """从图像四条边缘发起连通广度优先遍历，保守抠除外部纯白底色。"""
    rgba = image.copy()
    width, height = rgba.size
    pixels = rgba.load()
    if pixels is None:
        return rgba

    def _is_white_bg(x: int, y: int) -> bool:
        r, g, b, a = pixels[x, y]
        return a >= 240 and r >= 245 and g >= 245 and b >= 245

    visited = bytearray(width * height)
    queue: deque[tuple[int, int]] = deque()

    def _enqueue(x: int, y: int) -> None:
        idx = y * width + x
        if not visited[idx] and _is_white_bg(x, y):
            visited[idx] = 1
            queue.append((x, y))

    for x in range(width):
        _enqueue(x, 0)
        _enqueue(x, height - 1)
    for y in range(height):
        _enqueue(0, y)
        _enqueue(width - 1, y)

    while queue:
        cx, cy = queue.popleft()
        pixels[cx, cy] = (0, 0, 0, 0)
        if cx > 0:
            _enqueue(cx - 1, cy)
        if cx + 1 < width:
            _enqueue(cx + 1, cy)
        if cy > 0:
            _enqueue(cx, cy - 1)
        if cy + 1 < height:
            _enqueue(cx, cy + 1)

    return rgba


def _fit_to_square_canvas(rgba: Image.Image, target_edge: int) -> tuple[Image.Image, list[int]]:
    """按长边等比居中缩放至目标正方形透明画布，返回画布与内容包围盒。"""
    src_w, src_h = rgba.size
    scale = min(target_edge / float(src_w), target_edge / float(src_h))
    new_w = max(1, min(target_edge, int(round(src_w * scale))))
    new_h = max(1, min(target_edge, int(round(src_h * scale))))

    if (src_w, src_h) == (target_edge, target_edge):
        return rgba.copy(), [0, 0, target_edge, target_edge]

    resized = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)
    if (new_w, new_h) == (target_edge, target_edge):
        return resized, [0, 0, target_edge, target_edge]

    canvas = Image.new("RGBA", (target_edge, target_edge), (0, 0, 0, 0))
    ox = (target_edge - new_w) // 2
    oy = (target_edge - new_h) // 2
    canvas.paste(resized, (ox, oy))
    return canvas, [ox, oy, ox + new_w, oy + new_h]


def _build_rgb565_palette(
    visible_rgb: list[tuple[int, int, int]], max_colors: int
) -> list[int]:
    """根据可见像素确定性构建不大于 max_colors 的 RGB565 调色板。"""
    counts565: Counter[int] = Counter(rgb888_to_rgb565(r, g, b) for r, g, b in visible_rgb)
    if len(counts565) <= max_colors:
        return sorted(counts565.keys())

    # 仅使用可见像素构造紧凑 RGB 缓冲执行确定性中位切分量化，避免透明背景干扰直方图
    strip = Image.new("RGB", (len(visible_rgb), 1))
    strip.putdata(visible_rgb)
    quantized = strip.quantize(
        colors=max_colors,
        method=Image.Quantize.MEDIANCUT,
        dither=Image.Dither.NONE,
    )
    raw_pal = quantized.getpalette() or []
    used_indices = sorted(set(quantized.tobytes()))

    pal_counts: Counter[int] = Counter()
    for p_idx in used_indices:
        base = p_idx * 3
        if base + 2 < len(raw_pal):
            c565 = rgb888_to_rgb565(raw_pal[base], raw_pal[base + 1], raw_pal[base + 2])
            pal_counts[c565] += 1

    palette = list(pal_counts.keys())
    # 若原图可见像素包含纯黑（如护目镜轮廓），确保 0x0000 保留在调色板中不被量化吞并
    has_pure_black = 0x0000 in counts565
    if has_pure_black and 0x0000 not in palette:
        if len(palette) < max_colors:
            palette.append(0x0000)
        else:
            # 替换与纯黑距离最近的条目，保证色数不超限且最暗色调还原最准确
            darkest = min(
                palette,
                key=lambda val: sum(ch * ch for ch in rgb565_to_rgb888(val)),
            )
            palette[palette.index(darkest)] = 0x0000

    # 如去重后仍超出预算则按源像素覆盖度截断，并按数值升序保证字节级确定性
    if len(palette) > max_colors:
        palette.sort(key=lambda val: (-counts565.get(val, 0), val))
        palette = palette[:max_colors]

    return sorted(set(palette))


def _map_pixels_to_indices(
    width: int,
    height: int,
    rgba_pixels: list[tuple[int, int, int, int]],
    palette: list[int],
    *,
    dither: bool,
) -> tuple[bytes, bytes]:
    """将 RGBA 像素映射为调色板索引平面与独立 A8 透明通道平面。"""
    pal_rgb = [rgb565_to_rgb888(val) for val in palette]
    exact_map = {val: idx for idx, val in enumerate(palette)}
    nearest_cache: dict[int, int] = {}

    def _find_nearest_index(r: int, g: int, b: int) -> int:
        c565 = rgb888_to_rgb565(r, g, b)
        exact = exact_map.get(c565)
        if exact is not None:
            return exact
        cached = nearest_cache.get(c565)
        if cached is not None:
            return cached
        best_idx = 0
        best_dist = 1 << 30
        for idx, (pr, pg, pb) in enumerate(pal_rgb):
            dr = r - pr
            dg = g - pg
            db = b - pb
            dist = dr * dr + dg * dg + db * db
            if dist < best_dist:
                best_dist = dist
                best_idx = idx
        nearest_cache[c565] = best_idx
        return best_idx

    total = width * height
    indices = bytearray(total)
    alphas = bytearray(total)

    if not dither:
        for idx, (r, g, b, a) in enumerate(rgba_pixels):
            alphas[idx] = a
            if a == 0:
                indices[idx] = 0
            else:
                indices[idx] = _find_nearest_index(r, g, b)
        return bytes(indices), bytes(alphas)

    # 启用 Floyd-Steinberg 误差扩散（仅在可见像素之间传播，严防向全透明背景渗色）
    work_r = [float(px[0]) for px in rgba_pixels]
    work_g = [float(px[1]) for px in rgba_pixels]
    work_b = [float(px[2]) for px in rgba_pixels]
    for idx, px in enumerate(rgba_pixels):
        alphas[idx] = px[3]

    for y in range(height):
        row_off = y * width
        for x in range(width):
            pos = row_off + x
            if alphas[pos] == 0:
                indices[pos] = 0
                continue
            cr = max(0, min(255, int(round(work_r[pos]))))
            cg = max(0, min(255, int(round(work_g[pos]))))
            cb = max(0, min(255, int(round(work_b[pos]))))
            p_idx = _find_nearest_index(cr, cg, cb)
            indices[pos] = p_idx
            pr, pg, pb = pal_rgb[p_idx]
            er = work_r[pos] - pr
            eg = work_g[pos] - pg
            eb = work_b[pos] - pb

            for dx, dy, weight in (
                (1, 0, 7.0 / 16.0),
                (-1, 1, 3.0 / 16.0),
                (0, 1, 5.0 / 16.0),
                (1, 1, 1.0 / 16.0),
            ):
                nx = x + dx
                ny = y + dy
                if 0 <= nx < width and 0 <= ny < height:
                    npos = ny * width + nx
                    if alphas[npos] != 0:
                        work_r[npos] += er * weight
                        work_g[npos] += eg * weight
                        work_b[npos] += eb * weight

    return bytes(indices), bytes(alphas)


def validate_pack(data: bytes) -> dict[str, Any]:
    """严格校验 BBPIX01 二进制像素资源包并返回完整结构化元数据。"""
    if not isinstance(data, bytes):
        raise AvatarError("invalid_pack_size")
    total_len = len(data)
    if total_len < HEADER.size or total_len > MAX_PACK_BYTES:
        raise AvatarError("invalid_pack_size")

    (
        magic,
        declared_size,
        width,
        height,
        palette_count,
        flags,
        capabilities,
        source_key_bytes,
        declared_payload_crc,
        declared_header_crc,
    ) = HEADER.unpack_from(data, 0)

    if magic != MAGIC or declared_size != total_len:
        raise AvatarError("invalid_pack_header")

    actual_header_crc = _crc32(memoryview(data)[:60])
    if declared_header_crc != actual_header_crc:
        raise AvatarError("invalid_pack_crc")

    actual_payload_crc = _crc32(memoryview(data)[64:])
    if declared_payload_crc != actual_payload_crc:
        raise AvatarError("invalid_pack_crc")

    if (
        width < MIN_PACK_EDGE
        or height < MIN_PACK_EDGE
        or width > MAX_PACK_EDGE
        or height > MAX_PACK_EDGE
        or palette_count < 1
        or palette_count > MAX_PALETTE_COLORS
    ):
        raise AvatarError("invalid_pack_dimensions")

    if flags != 0 or capabilities != DEFAULT_CAPABILITIES:
        raise AvatarError("invalid_pack_capabilities")

    cells = width * height
    expected_size = HEADER.size + 2 * palette_count + 2 * cells
    if total_len != expected_size:
        raise AvatarError("invalid_pack_size")

    idx_start = HEADER.size + 2 * palette_count
    alpha_start = idx_start + cells
    indices_slice = data[idx_start:alpha_start]
    alpha_slice = data[alpha_start:]

    if max(indices_slice) >= palette_count:
        raise AvatarError("invalid_pack_index")

    nonzero_alpha_count = sum(1 for byte in alpha_slice if byte != 0)
    if nonzero_alpha_count == 0:
        raise AvatarError("empty_alpha")

    return {
        "format": FORMAT_NAME,
        "width": width,
        "height": height,
        "palette_count": palette_count,
        "flags": flags,
        "capabilities": capabilities,
        "total_size": total_len,
        "expected_size": expected_size,
        "header_crc32": declared_header_crc,
        "header_crc32_hex": f"0x{declared_header_crc:08x}",
        "payload_crc32": declared_payload_crc,
        "payload_crc32_hex": f"0x{declared_payload_crc:08x}",
        "source_key": source_key_bytes.hex(),
        "pack_sha256": hashlib.sha256(data).hexdigest(),
        "nonzero_alpha_count": nonzero_alpha_count,
        "total_pixels": cells,
    }


def decode_pack(data: bytes) -> Image.Image:
    """往返解码 BBPIX01 二进制包并还原为 RGBA 图像。"""
    validate_pack(data)
    _, _, width, height, palette_count, _, _, _, _, _ = HEADER.unpack_from(data, 0)
    palette = struct.unpack_from(f"<{palette_count}H", data, HEADER.size)
    pal_rgb = [rgb565_to_rgb888(val) for val in palette]

    cells = width * height
    idx_start = HEADER.size + 2 * palette_count
    alpha_start = idx_start + cells
    indices = data[idx_start:alpha_start]
    alphas = data[alpha_start:]

    rgba_bytes = bytearray(cells * 4)
    for i in range(cells):
        alpha = alphas[i]
        off = i * 4
        if alpha == 0:
            rgba_bytes[off : off + 4] = b"\x00\x00\x00\x00"
        else:
            r, g, b = pal_rgb[indices[i]]
            rgba_bytes[off] = r
            rgba_bytes[off + 1] = g
            rgba_bytes[off + 2] = b
            rgba_bytes[off + 3] = alpha

    return Image.frombytes("RGBA", (width, height), bytes(rgba_bytes))


def compile_image(
    encoded: bytes,
    *,
    profile: int = 64,
    colors: int = 24,
    dither: bool = False,
    source_key: str | None = None,
    remove_white_background: bool = False,
) -> Compilation:
    """将静态 PNG/JPEG/WEBP 图像确定性编译为 BBPIX01 二进制包与放大预览图。"""
    validate_image_bounds(encoded)
    if profile not in SUPPORTED_PROFILES:
        raise AvatarError("invalid_profile")
    if not (MIN_PALETTE_COLORS <= colors <= MAX_PALETTE_COLORS):
        raise AvatarError("invalid_colors")

    source_key_bytes = _parse_source_key(encoded, source_key)

    try:
        with Image.open(io.BytesIO(encoded), formats=list(ALLOWED_FORMATS)) as opened:
            rgba = opened.convert("RGBA")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise AvatarError("invalid_image") from exc

    try:
        if remove_white_background:
            cleaned = _remove_connected_white_background(rgba)
            rgba.close()
            rgba = cleaned

        fitted, content_box = _fit_to_square_canvas(rgba, profile)
    finally:
        rgba.close()

    try:
        raw_rgba = fitted.tobytes()
        rgba_pixels = [
            (raw_rgba[i], raw_rgba[i + 1], raw_rgba[i + 2], raw_rgba[i + 3])
            for i in range(0, len(raw_rgba), 4)
        ]
    finally:
        fitted.close()

    visible_rgb = [(r, g, b) for r, g, b, a in rgba_pixels if a > 0]
    if not visible_rgb:
        raise AvatarError("empty_alpha")

    palette = _build_rgb565_palette(visible_rgb, max_colors=colors)
    indices, alphas = _map_pixels_to_indices(
        profile, profile, rgba_pixels, palette, dither=dither
    )

    palette_bytes = struct.pack(f"<{len(palette)}H", *palette)
    payload = palette_bytes + indices + alphas
    total_size = HEADER.size + len(payload)
    if total_size > MAX_PACK_BYTES:
        raise AvatarError("invalid_pack_size")

    payload_crc = _crc32(payload)
    header_prefix = HEADER_PREFIX.pack(
        MAGIC,
        total_size,
        profile,
        profile,
        len(palette),
        0,
        DEFAULT_CAPABILITIES,
        source_key_bytes,
        payload_crc,
    )
    header_crc = _crc32(header_prefix)
    pack = header_prefix + struct.pack("<I", header_crc) + payload

    # 封装后立即执行完整校验与往返解码，确保包体与预览图严格一致
    checked = validate_pack(pack)
    decoded = decode_pack(pack)
    try:
        preview_w = profile * PREVIEW_SCALE
        preview_h = profile * PREVIEW_SCALE
        preview_img = decoded.resize((preview_w, preview_h), Image.Resampling.NEAREST)
        try:
            preview_png = _encode_png_deterministic(preview_img)
        finally:
            preview_img.close()
    finally:
        decoded.close()

    manifest = dict(checked)
    manifest.update(
        {
            "content_box": content_box,
            "requested_colors": colors,
            "dither": bool(dither),
            "preview_width": preview_w,
            "preview_height": preview_h,
            "preview_size": len(preview_png),
        }
    )
    return Compilation(pack=pack, preview_png=preview_png, manifest=manifest)
