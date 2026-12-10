"""BotBod 媒体管线常量定义、标准错误码枚举与统一异常类。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

# 媒体管线硬性容量与性能边界常量
MAX_VOICE_BYTES: int = 2 * 1024 * 1024  # 2 MiB，单次入站语音载荷上限
MAX_TTS_STREAM_BYTES: int = 8 * 1024 * 1024  # 8 MiB，单条 TTS 流输出缓冲上限
MAX_TTS_TEXT_BYTES: int = 16_384  # 16 KiB，TTS 输入文本原始 UTF-8 字节上限
MAX_BBP_AUDIO_PAYLOAD_BYTES: int = 16_384  # 16 KiB，BBP-Lite 单帧音频载荷上限
DEFAULT_STREAM_CHUNK_BYTES: int = 16_384  # 16 KiB，默认流式输出切片大小
ASYNC_OFFLOAD_THRESHOLD_BYTES: int = 4_096  # 超过 4 KiB 触发工作线程卸载


class MediaErrorCode(StrEnum):
    """媒体编解码与 STT/TTS 管线标准错误码。"""

    EMPTY_AUDIO_PAYLOAD = "EMPTY_AUDIO_PAYLOAD"
    INVALID_AUDIO_PAYLOAD = "INVALID_AUDIO_PAYLOAD"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    TTS_MESSAGE_NOT_FOUND = "TTS_MESSAGE_NOT_FOUND"
    TTS_TEXT_TOO_LONG = "TTS_TEXT_TOO_LONG"
    INVALID_TTS_TEXT = "INVALID_TTS_TEXT"
    INVALID_JSON = "INVALID_JSON"
    MEDIA_ENGINE_UNAVAILABLE = "MEDIA_ENGINE_UNAVAILABLE"
    MEDIA_ENGINE_TIMEOUT = "MEDIA_ENGINE_TIMEOUT"
    MEDIA_BACKEND_ERROR = "MEDIA_BACKEND_ERROR"
    MEDIA_STREAM_INTERRUPTED = "MEDIA_STREAM_INTERRUPTED"


# 错误码 -> (HTTP 状态码, 是否可重试)
_ERROR_META_MAP: dict[MediaErrorCode, tuple[int, bool]] = {
    MediaErrorCode.EMPTY_AUDIO_PAYLOAD: (400, False),
    MediaErrorCode.INVALID_AUDIO_PAYLOAD: (400, False),
    MediaErrorCode.PAYLOAD_TOO_LARGE: (413, False),
    MediaErrorCode.UNSUPPORTED_MEDIA_TYPE: (415, False),
    MediaErrorCode.TTS_MESSAGE_NOT_FOUND: (404, False),
    MediaErrorCode.TTS_TEXT_TOO_LONG: (422, False),
    MediaErrorCode.INVALID_TTS_TEXT: (400, False),
    MediaErrorCode.INVALID_JSON: (400, False),
    MediaErrorCode.MEDIA_ENGINE_UNAVAILABLE: (503, True),
    MediaErrorCode.MEDIA_ENGINE_TIMEOUT: (504, True),
    MediaErrorCode.MEDIA_BACKEND_ERROR: (502, True),
    MediaErrorCode.MEDIA_STREAM_INTERRUPTED: (409, False),
}


class MediaPipelineError(ValueError):
    """媒体管线统一结构化异常（继承 ValueError 以兼容基础参数校验断言）。"""

    def __init__(
        self,
        code: MediaErrorCode | str,
        message: str,
        *,
        http_status: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        resolved = code if isinstance(code, MediaErrorCode) else MediaErrorCode(str(code))
        default_status, default_retryable = _ERROR_META_MAP[resolved]
        self.code: MediaErrorCode = resolved
        self.error_code: MediaErrorCode = resolved
        self.http_status: int = default_status if http_status is None else int(http_status)
        self.retryable: bool = default_retryable if retryable is None else bool(retryable)
        clean_msg = (message or "").strip() or str(resolved)
        self.message: str = clean_msg
        super().__init__(f"[{resolved}] {clean_msg}")

    def to_error_dict(self) -> dict[str, Any]:
        """导出符合网关与 HTTP 接口约定的标准化错误字典。"""
        return {
            "error": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
        }

    def to_dict(self) -> dict[str, Any]:
        """兼容性别名：导出标准化错误字典。"""
        return self.to_error_dict()


MediaError = MediaPipelineError
