"""音频编解码插件抽象协议与公共校验辅助函数。"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Callable
from typing import Protocol, runtime_checkable

from botbod_hub.media.errors import (
    MAX_VOICE_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio


def sha256_hex(data: bytes) -> str:
    """计算字节流的小写 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()


def check_audio_payload_bounds(
    data: bytes,
    *,
    max_bytes: int = MAX_VOICE_BYTES,
) -> None:
    """强制校验非空与 2 MiB 上限，精确映射标准错误码。"""
    if len(data) == 0:
        raise MediaPipelineError(
            MediaErrorCode.EMPTY_AUDIO_PAYLOAD,
            "音频载荷不能为空（0 字节）",
        )
    if len(data) > max_bytes:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"音频载荷超过 {max_bytes} 字节上限: 实际 {len(data)} 字节",
        )


DEFAULT_MAX_SYNTH_MS: int = 1000


def synthesize_deterministic_pcm_from_digest(
    digest_hex: str,
    *,
    sample_rate_hz: int = 16000,
    channels: int = 1,
    duration_ms: int = 20,
    max_synth_ms: int = DEFAULT_MAX_SYNTH_MS,
) -> bytes:
    """根据压缩载荷摘要确定性生成合法 PCM16LE 波形（带最大合成时长封顶以防内存放大）。"""
    effective_ms = max(1, min(int(duration_ms), max(1, int(max_synth_ms))))
    seed_val = int(digest_hex[:8], 16)
    freq_hz = 220.0 + (seed_val % 660)
    sample_count = max(1, int(round(sample_rate_hz * effective_ms / 1000.0)))
    samples: list[int] = []
    for idx in range(sample_count):
        val = int(6000 * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate_hz))
        for _ in range(channels):
            samples.append(val)
    return struct.pack(f"<{len(samples)}h", *samples)


@runtime_checkable
class NativeCodecBackend(Protocol):
    """可选外部原生编解码后端（ctypes/cffi）挂载协议。"""

    def decode(self, data: bytes, *, format_hint: AudioFormat | None = None) -> PcmAudio:
        """将压缩帧解码为标准 PCM16LE。"""
        ...

    def encode(self, pcm: PcmAudio, *, format_hint: AudioFormat | None = None) -> bytes:
        """将标准 PCM16LE 编码为目标压缩帧。"""
        ...


@runtime_checkable
class AudioCodecPlugin(Protocol):
    """可插拔音频编解码插件统一协议。"""

    codec_id: str
    mime_types: tuple[str, ...]

    def validate(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> AudioInfo:
        """校验容器或帧结构合法性并返回元信息，非法输入抛出 MediaPipelineError。"""
        ...

    def decode(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> PcmAudio:
        """解码或解封音频为标准 PCM16LE。"""
        ...

    def encode(
        self,
        pcm: PcmAudio,
        *,
        format_hint: AudioFormat | None = None,
    ) -> bytes:
        """将标准 PCM16LE 编码或封装为当前格式字节流。"""
        ...

    def register_native_backend(
        self,
        backend: NativeCodecBackend | Callable[..., PcmAudio] | None,
    ) -> None:
        """注册或清除原生加速后端实现。"""
        ...
