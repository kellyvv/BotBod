"""BotBod 媒体管线不可变数据模型定义。"""

from __future__ import annotations

import hashlib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AudioFormat(BaseModel):
    """描述音频编解码参数与帧结构特征的元信息模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    codec: str = Field(min_length=1, max_length=32)
    sample_rate_hz: int = Field(default=16000, ge=8000, le=192000)
    channels: int = Field(default=1, ge=1, le=2)
    sample_width_bytes: int = Field(default=2, ge=1, le=4)
    frame_ms: int | None = Field(default=None, ge=1, le=120)
    frame_bytes: int | None = Field(default=None, ge=1, le=65535)
    bitrate_kbps: int | None = Field(default=None, ge=1, le=2000)


class AudioInfo(BaseModel):
    """输入音频完成容器或帧头合法性校验后的摘要信息。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    codec: str = Field(min_length=1, max_length=32)
    mime_type: str = Field(min_length=1, max_length=64)
    sample_rate_hz: int = Field(ge=8000, le=192000)
    channels: int = Field(ge=1, le=2)
    byte_length: int = Field(ge=0)
    duration_ms: float = Field(ge=0.0)
    frame_count: int | None = Field(default=None, ge=0)
    sha256: str = Field(min_length=64, max_length=64)
    streaming_unknown_length: bool = False


class PcmAudio(BaseModel):
    """标准化有符号 16 位小端 PCM 内存载体。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pcm_bytes: bytes
    sample_rate_hz: int = Field(default=16000, ge=8000, le=192000)
    channels: int = Field(default=1, ge=1, le=2)
    sample_width_bytes: int = Field(default=2, ge=2, le=2)
    source_codec: str = Field(default="pcm16le", min_length=1, max_length=32)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_alignment(self) -> PcmAudio:
        block_align = self.channels * self.sample_width_bytes
        if len(self.pcm_bytes) % block_align != 0:
            raise ValueError(
                f"PCM16LE 字节长度 ({len(self.pcm_bytes)}) 必须对齐 block_align ({block_align})"
            )
        return self

    @property
    def sample_count_per_channel(self) -> int:
        """返回单声道样本数。"""
        return len(self.pcm_bytes) // (self.channels * self.sample_width_bytes)

    @property
    def duration_ms(self) -> float:
        """返回音频持续时长（毫秒）。"""
        if self.sample_rate_hz <= 0:
            return 0.0
        return (self.sample_count_per_channel * 1000.0) / float(self.sample_rate_hz)

    @property
    def sha256(self) -> str:
        """返回 PCM 字节流的小写 SHA-256 摘要。"""
        return hashlib.sha256(self.pcm_bytes).hexdigest()


class TranscriptResult(BaseModel):
    """语音转文本结果模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    engine_id: str = Field(min_length=1, max_length=128)
    codec: str = Field(min_length=1, max_length=32)
    sample_rate_hz: int = Field(ge=8000, le=192000)
    channels: int = Field(default=1, ge=1, le=2)
    byte_length: int = Field(ge=0)
    audio_sha256: str = Field(min_length=64, max_length=64)
    duration_ms: float = Field(ge=0.0)
    confidence: float = Field(default=0.99, ge=0.0, le=1.0)
    language: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_http_dict(self) -> dict[str, Any]:
        """导出符合 /api/media/stt 接口约定的响应载荷。"""
        return {
            "text": self.text,
            "engine": self.engine_id,
            "sample_rate": self.sample_rate_hz,
            "confidence": self.confidence,
        }


class SynthesizedAudio(BaseModel):
    """文本转语音输出音频模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audio_bytes: bytes
    mime_type: str = Field(min_length=1, max_length=64)
    codec: str = Field(min_length=1, max_length=32)
    engine_id: str = Field(min_length=1, max_length=128)
    voice_id: str | None = None
    sample_rate_hz: int = Field(ge=8000, le=192000)
    duration_ms: int = Field(ge=0)
    text_sha256: str = Field(min_length=64, max_length=64)
    sanitized_text: str
    sanitized_text_bytes: int = Field(ge=0)


class TtsTextValidation(BaseModel):
    """TTS 文本校验与控制字符剥离结果。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cleaned_text: str
    utf8_bytes: int = Field(ge=0)
    raw_utf8_bytes: int = Field(ge=0)
    stripped_control_count: int = Field(ge=0)
    text_sha256: str = Field(min_length=64, max_length=64)
