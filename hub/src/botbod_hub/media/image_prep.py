"""BotBod 品牌中立终端屏幕图片预处理与基线 JPEG 转码模块。

接收不超过 6 MiB 的 JPEG/PNG/WebP 原始图像，执行防解压炸弹校验（<= 16,000,000 像素）、
EXIF 方向纠偏、按目标设备屏幕分辨率适配缩放，并输出不超过 64 KiB 的标准 Baseline JPEG（YUV420，
非渐进式，适配嵌入式硬件 JPEG 解码器）。
"""

from __future__ import annotations

import hashlib
import io
import threading
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError

MAX_RAW_IMAGE_BYTES: int = 6 * 1024 * 1024
MAX_IMAGE_PIXELS: int = 16_000_000
DEFAULT_MAX_OUTPUT_JPEG_BYTES: int = 64 * 1024
DEFAULT_SCREEN_WIDTH: int = 466
DEFAULT_SCREEN_HEIGHT: int = 466

_PILLOW_GUARD_LOCK = threading.Lock()
_QUALITY_LADDER: tuple[int, ...] = (84, 76, 68, 60, 52, 44, 36, 28, 22)
_DEFAULT_BG_RGB: tuple[int, int, int] = (12, 16, 24)


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """完成屏幕几何适配与体积限幅后的标准 Baseline JPEG 结果。"""

    jpeg_bytes: bytes
    sha256: str
    mime_type: str
    width: int
    height: int
    byte_length: int


def _detect_image_mime_from_magic(prefix: bytes) -> str | None:
    """基于文件头魔数识别 JPEG/PNG/WebP（零跨层依赖，保持 media 包单向纯净）。"""
    if len(prefix) >= 3 and prefix[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(prefix) >= 8 and prefix[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(prefix) >= 12 and prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return "image/webp"
    return None


def _is_valid_baseline_jpeg(data: bytes) -> bool:
    """检查 JPEG SOI/EOI 魔数且非渐进式（排除 SOF2 0xFF 0xC2）。"""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8 or data[-2] != 0xFF or data[-1] != 0xD9:
        return False
    # 扫描 JPEG 段标记，确保不存在渐进式帧头 SOF2 (0xFFC2)
    idx = 2
    n = len(data)
    while idx + 1 < n:
        if data[idx] != 0xFF:
            idx += 1
            continue
        while idx < n and data[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if marker == 0xDA:  # Start of Scan 之后为熵编码数据
            break
        if marker == 0xC2:  # SOF2 Progressive DCT
            return False
        if idx + 2 > n:
            break
        seg_len = (data[idx] << 8) | data[idx + 1]
        if seg_len < 2:
            break
        idx += seg_len
    return True


def _flatten_to_rgb(img: Image.Image) -> Image.Image:
    """将含透明通道或调色板模式的图像安全展平为 24 位 RGB。"""
    if img.mode == "RGB":
        return img
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, _DEFAULT_BG_RGB)
        canvas.paste(rgba, mask=rgba.split()[3])
        return canvas
    return img.convert("RGB")


def prepare_display_image(
    raw_image: bytes,
    *,
    target_width: int = DEFAULT_SCREEN_WIDTH,
    target_height: int = DEFAULT_SCREEN_HEIGHT,
    max_raw_bytes: int = MAX_RAW_IMAGE_BYTES,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_JPEG_BYTES,
    fit_mode: str = "cover",
) -> PreparedImage:
    """将原始图像校验、防像素炸弹、EXIF 纠偏并缩放转码为 <=64 KiB 标准 Baseline JPEG。"""
    if not isinstance(raw_image, (bytes, bytearray)) or not raw_image:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "输入图片字节不能为空",
        )
    raw = bytes(raw_image)
    if len(raw) > max_raw_bytes:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"原始图片体积 ({len(raw)} 字节) 超过上限 ({max_raw_bytes} 字节)",
        )
    if _detect_image_mime_from_magic(raw) is None:
        raise MediaPipelineError(
            MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
            "仅支持 JPEG、PNG 或 WebP 图像格式",
        )

    eff_w = max(32, min(int(target_width or DEFAULT_SCREEN_WIDTH), 1024))
    eff_h = max(32, min(int(target_height or DEFAULT_SCREEN_HEIGHT), 1024))
    eff_max_out = max(4096, int(max_output_bytes))

    with _PILLOW_GUARD_LOCK:
        old_limit = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(raw)) as img:
                    w, h = img.size
                    if w <= 0 or h <= 0 or (w * h) > MAX_IMAGE_PIXELS:
                        raise MediaPipelineError(
                            MediaErrorCode.PAYLOAD_TOO_LARGE,
                            f"图片像素总数 ({w}x{h}={w * h}) 超过安全上限 {MAX_IMAGE_PIXELS}",
                        )
                    img.load()
                    transposed = ImageOps.exif_transpose(img)
                    rgb = _flatten_to_rgb(transposed)
        except MediaPipelineError:
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"检测到图片解压炸弹，像素数超过上限 {MAX_IMAGE_PIXELS}",
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise MediaPipelineError(
                MediaErrorCode.UNSUPPORTED_MEDIA_TYPE,
                f"图片解码失败: {exc}",
            ) from exc
        finally:
            Image.MAX_IMAGE_PIXELS = old_limit

    if fit_mode == "contain":
        fitted = ImageOps.pad(
            rgb,
            (eff_w, eff_h),
            method=Image.Resampling.LANCZOS,
            color=_DEFAULT_BG_RGB,
        )
    else:
        fitted = ImageOps.fit(
            rgb,
            (eff_w, eff_h),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )

    work = fitted
    for _round in range(5):
        for quality in _QUALITY_LADDER:
            out = io.BytesIO()
            work.save(
                out,
                format="JPEG",
                quality=quality,
                progressive=False,
                subsampling="4:2:0",
                optimize=True,
            )
            candidate = out.getvalue()
            if len(candidate) <= eff_max_out and _is_valid_baseline_jpeg(candidate):
                digest = hashlib.sha256(candidate).hexdigest()
                return PreparedImage(
                    jpeg_bytes=candidate,
                    sha256=digest,
                    mime_type="image/jpeg",
                    width=work.width,
                    height=work.height,
                    byte_length=len(candidate),
                )
        next_w = max(32, int(work.width * 0.8))
        next_h = max(32, int(work.height * 0.8))
        if (next_w, next_h) == work.size:
            break
        work = work.resize((next_w, next_h), Image.Resampling.LANCZOS)

    raise MediaPipelineError(
        MediaErrorCode.PAYLOAD_TOO_LARGE,
        f"图片无法压缩至目标上限 {eff_max_out} 字节以内",
    )


__all__ = [
    "DEFAULT_MAX_OUTPUT_JPEG_BYTES",
    "DEFAULT_SCREEN_HEIGHT",
    "DEFAULT_SCREEN_WIDTH",
    "MAX_IMAGE_PIXELS",
    "MAX_RAW_IMAGE_BYTES",
    "PreparedImage",
    "prepare_display_image",
]
