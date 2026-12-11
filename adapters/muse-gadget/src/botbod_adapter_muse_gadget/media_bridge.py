"""MUSE 多媒体桥接工具：WAV 封装、JPEG 校验压缩、media_resolver 读取与 /fs/raw 路径防穿越。"""

from __future__ import annotations

import base64
import hashlib
import inspect
import io
import json
import re
import struct
import threading
import wave
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, unquote

from PIL import Image

from ._sdk_compat import AdapterErrorCode, MediaItem
from .errors import make_muse_error

MIN_WAV_BYTES = 45
DEFAULT_MAX_VOICE_NOTE_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_IMAGE_BYTES = 180_000
MAX_PHOTO_JSON_BYTES = 256 * 1024
MAX_FS_RAW_BYTES = 6 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000

_SANDBOX_IMAGE_MD_RE = re.compile(r"!\[[^\]]*\]\(sandbox:/[^)]+\)")
_PILLOW_PIXEL_GUARD_LOCK = threading.Lock()


def strip_sandbox_image_markdown(text: str) -> tuple[str, list[str]]:
    """剥离回复正文中的 ![...](sandbox:/...) 内嵌图片语法并提取相对路径。"""
    if not text or "sandbox:/" not in text:
        return text, []
    paths: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        raw = match.group(0)
        start = raw.find("(sandbox:/")
        if start != -1:
            rel = raw[start + len("(sandbox:/") : -1].strip()
            if rel:
                paths.append(rel)
        return ""

    cleaned = _SANDBOX_IMAGE_MD_RE.sub(_collect, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, paths


def sanitize_vm_relative_path(raw_path: str) -> str:
    """严格校验 /fs/raw/<path> 相对路径防穿越，返回安全百分号编码后的路径片段。"""
    if not isinstance(raw_path, str):
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "VM 文件路径必须为非空字符串",
        )
    if not raw_path or not raw_path.strip():
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "VM 文件路径不能为空",
        )
    if "\x00" in raw_path or "\\" in raw_path:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "VM 文件路径包含非法控制字符或反斜杠",
        )
    if raw_path.startswith("/"):
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "VM 文件路径禁止使用前导斜杠或绝对路径",
        )

    # 逐轮解码检测 URL 编码穿越变体（如 %2e%2e / %2f / %00 / %5c）
    decoded = raw_path
    for _ in range(3):
        next_decoded = unquote(decoded)
        if "\x00" in next_decoded or "\\" in next_decoded:
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "VM 文件路径解码后包含非法字符",
            )
        if next_decoded.startswith("/"):
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "VM 文件路径解码后为绝对路径",
            )
        if next_decoded == decoded:
            break
        decoded = next_decoded

    raw_segments = raw_path.split("/")
    decoded_segments = decoded.split("/")
    for segments in (raw_segments, decoded_segments):
        for seg in segments:
            if not seg or seg in {".", ".."} or not seg.strip():
                raise make_muse_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    "VM 文件路径包含非法空段或目录穿越段",
                )
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in seg):
                raise make_muse_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    "VM 文件路径包含非法控制字符",
                )

    encoded_segments = [quote(seg, safe="") for seg in decoded_segments]
    return "/".join(encoded_segments)


def wrap_pcm16le_as_wav(
    pcm_bytes: bytes,
    *,
    sample_rate_hz: int = 16_000,
    channels: int = 1,
) -> bytes:
    """将裸 PCM16LE 字节封装为标准 RIFF WAV 语音留言载荷。"""
    if not pcm_bytes or len(pcm_bytes) % 2 != 0:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "PCM16LE 音频字节不能为空且长度必须为偶数",
        )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate_hz)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def prepare_voice_note_wav(
    raw_audio: bytes,
    *,
    mime_type: str = "audio/wav",
    sample_rate_hz: int = 16_000,
    max_bytes: int = DEFAULT_MAX_VOICE_NOTE_BYTES,
) -> bytes:
    """校验或封装上行语音留言 WAV，确保落在 45..max_bytes 字节区间内。"""
    if not raw_audio:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "上行语音留言音频为空",
        )
    mime_lower = mime_type.lower()
    if raw_audio.startswith(b"RIFF") and len(raw_audio) >= 12 and raw_audio[8:12] == b"WAVE":
        wav_bytes = raw_audio
    elif "pcm" in mime_lower or "l16" in mime_lower:
        wav_bytes = wrap_pcm16le_as_wav(raw_audio, sample_rate_hz=sample_rate_hz, channels=1)
    else:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"不支持的上行语音留言格式: {mime_type}（仅接受 audio/wav 或 audio/pcm）",
        )

    if len(wav_bytes) < MIN_WAV_BYTES or len(wav_bytes) > max_bytes:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            (
                f"上行 WAV 语音留言长度 {len(wav_bytes)} 字节超出协议允许范围 "
                f"({MIN_WAV_BYTES}..{max_bytes})"
            ),
        )
    return wav_bytes


def _is_valid_jpeg_bytes(data: bytes) -> bool:
    return (
        len(data) >= 4
        and data[0] == 0xFF
        and data[1] == 0xD8
        and data[-2] == 0xFF
        and data[-1] == 0xD9
    )


def prepare_photo_jpeg(
    raw_image: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> bytes:
    """校验 JPEG 魔数或经 Pillow 压缩转码为合规 JPEG（<= max_bytes 且防像素炸弹）。"""
    if not raw_image:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "上行图片数据为空",
        )
    if _is_valid_jpeg_bytes(raw_image) and len(raw_image) <= max_bytes:
        return raw_image

    with _PILLOW_PIXEL_GUARD_LOCK:
        old_max_pixels = Image.MAX_IMAGE_PIXELS
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        try:
            with Image.open(io.BytesIO(raw_image)) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > MAX_IMAGE_PIXELS:
                    raise make_muse_error(
                        AdapterErrorCode.INVALID_TURN_CONTEXT,
                        "上行图片像素数超出安全限制",
                    )
                rgb = img.convert("RGB")
        except Exception as exc:  # noqa: BLE001
            if hasattr(exc, "code"):
                raise
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"无法解析上行图片字节: {exc}",
                cause=exc,
            ) from exc
        finally:
            Image.MAX_IMAGE_PIXELS = old_max_pixels

    work = rgb
    for _scale_round in range(5):
        for quality in (85, 72, 58, 45, 32):
            out = io.BytesIO()
            work.save(out, format="JPEG", quality=quality, optimize=True, progressive=False)
            candidate = out.getvalue()
            if _is_valid_jpeg_bytes(candidate) and len(candidate) <= max_bytes:
                return candidate
        next_w = max(64, int(work.width * 0.72))
        next_h = max(64, int(work.height * 0.72))
        if (next_w, next_h) == work.size:
            break
        work = work.resize((next_w, next_h), Image.Resampling.LANCZOS)

    raise make_muse_error(
        AdapterErrorCode.INVALID_TURN_CONTEXT,
        f"上行图片无法压缩至 {max_bytes} 字节协议上限以内",
    )


def build_photo_chat_payload(
    jpeg_bytes: bytes,
    question: str,
    *,
    output_modality: str = "text",
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> dict[str, Any]:
    """构造严格对齐 PhotoPayload.kt 的图片问答请求字典，并校核总 JSON <= 256 KiB。"""
    cleaned_question = question.strip()
    if not cleaned_question or len(cleaned_question) > 1000:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "图片问答文本不能为空且长度不得超过 1000 字符",
        )
    valid_jpeg = prepare_photo_jpeg(jpeg_bytes, max_bytes=max_image_bytes)
    payload: dict[str, Any] = {
        "message": cleaned_question,
        "output_modality": output_modality,
        "items": [
            {
                "type": "file",
                "mime_type": "image/jpeg",
                "filename": "camera.jpg",
                "data_base64": base64.b64encode(valid_jpeg).decode("ascii"),
            }
        ],
    }
    encoded_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    if encoded_size > MAX_PHOTO_JSON_BYTES:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"图片问答 JSON 载荷 {encoded_size} 字节超出 256 KiB 协议上限",
        )
    return payload


async def resolve_media_item_bytes(
    media_item: MediaItem,
    media_resolver: Callable[[Any], Any] | None,
) -> bytes:
    """调用中枢注入的 media_resolver 提取媒体字节并核验 SHA-256。"""
    if media_resolver is None:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "未注入受控 media_resolver，无法解析入站多媒体附件",
        )
    try:
        result = media_resolver(media_item)
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # noqa: BLE001
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"解析入站媒体附件失败: {exc}",
            cause=exc,
        ) from exc

    if isinstance(result, bytearray):
        raw = bytes(result)
    elif isinstance(result, bytes):
        raw = result
    elif isinstance(result, tuple) and result and isinstance(result[0], (bytes, bytearray)):
        raw = bytes(result[0])
    else:
        raise make_muse_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "media_resolver 未返回有效的字节载荷",
        )

    if media_item.sha256:
        actual = hashlib.sha256(raw).hexdigest()
        if actual != media_item.sha256.lower():
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "媒体附件 SHA-256 摘要校验不匹配",
            )
    return raw


def encode_control_frame(payload: dict[str, Any] | None) -> bytes:
    """按 4 字节无符号小端长度前缀封装 /api/gadget/control 控制帧；None 生成空保活帧。"""
    if payload is None:
        return b"\x00\x00\x00\x00"
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


__all__ = [
    "DEFAULT_MAX_IMAGE_BYTES",
    "DEFAULT_MAX_VOICE_NOTE_BYTES",
    "MAX_FS_RAW_BYTES",
    "MAX_IMAGE_PIXELS",
    "MAX_PHOTO_JSON_BYTES",
    "MIN_WAV_BYTES",
    "build_photo_chat_payload",
    "encode_control_frame",
    "prepare_photo_jpeg",
    "prepare_voice_note_wav",
    "resolve_media_item_bytes",
    "sanitize_vm_relative_path",
    "strip_sandbox_image_markdown",
    "wrap_pcm16le_as_wav",
]
