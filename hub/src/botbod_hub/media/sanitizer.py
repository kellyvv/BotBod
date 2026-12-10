"""TTS 文本安全长度校验与 C0/DEL/C1 控制字符清洗器。"""

from __future__ import annotations

import hashlib

from botbod_hub.media.errors import (
    MAX_TTS_TEXT_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import TtsTextValidation


def _is_forbidden_control_char(ch: str) -> bool:
    code = ord(ch)
    # 剥离全部 C0 (0x00..0x1F)、DEL (0x7F) 与 C1 (0x80..0x9F) 控制字符
    return code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F)


def sanitize_tts_text(
    text: object,
    *,
    max_bytes: int = MAX_TTS_TEXT_BYTES,
    allow_empty_after_strip: bool = False,
) -> TtsTextValidation:
    """先校验原始 UTF-8 字节上限，再剥离 C0/DEL/C1 控制字符并返回清洗结果。"""
    if not isinstance(text, str):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_TTS_TEXT,
            f"TTS 文本必须为字符串，实际类型: {type(text).__name__}",
        )

    try:
        raw_bytes = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_TTS_TEXT,
            f"TTS 文本包含非法字符或孤立代理项，无法编码为 UTF-8: {exc}",
        ) from exc
    if raw_bytes > max_bytes:
        raise MediaPipelineError(
            MediaErrorCode.TTS_TEXT_TOO_LONG,
            f"TTS 文本超过 {max_bytes} UTF-8 字节上限: 实际 {raw_bytes} 字节",
        )

    kept_chars: list[str] = []
    stripped_count = 0
    for ch in text:
        code = ord(ch)
        if code in (0x09, 0x0A, 0x0D):
            # 将制表与换行空白规范化为空格，既剥离原始控制码又避免词语粘连
            kept_chars.append(" ")
            stripped_count += 1
        elif _is_forbidden_control_char(ch):
            stripped_count += 1
        else:
            kept_chars.append(ch)

    cleaned = "".join(kept_chars).strip()
    if not cleaned and not allow_empty_after_strip:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_TTS_TEXT,
            "TTS 文本在清洗控制字符后为空",
        )

    cleaned_bytes = len(cleaned.encode("utf-8"))
    text_sha256 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return TtsTextValidation(
        cleaned_text=cleaned,
        utf8_bytes=cleaned_bytes,
        raw_utf8_bytes=raw_bytes,
        stripped_control_count=stripped_count,
        text_sha256=text_sha256,
    )
