"""LC3（Low Complexity Communication Codec）帧边界校验与抽象编解码插件。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
    synthesize_deterministic_pcm_from_digest,
)
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio

LC3_MIN_FRAME_BYTES: int = 20
LC3_MAX_FRAME_BYTES: int = 400
LC3_DEFAULT_FRAME_BYTES: int = 40  # 16 kHz / 10 ms / 32 kbps


def validate_lc3_payload(
    data: bytes,
    *,
    format_hint: AudioFormat | None = None,
) -> tuple[int, int, int, float]:
    """校验 LC3 帧范围（20..400 B）与边界切分，返回 (sample_rate, channels, frames, ms)。"""
    check_audio_payload_bounds(data)
    sample_rate_hz = format_hint.sample_rate_hz if format_hint else 16000
    channels = format_hint.channels if format_hint else 1
    frame_ms = format_hint.frame_ms if (format_hint and format_hint.frame_ms) else 10

    if format_hint and format_hint.frame_bytes is not None:
        frame_bytes = format_hint.frame_bytes
        if not (LC3_MIN_FRAME_BYTES <= frame_bytes <= LC3_MAX_FRAME_BYTES):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"LC3 单帧字节数超出 20..400 合法范围: {frame_bytes}",
            )
        if len(data) < frame_bytes or len(data) % frame_bytes != 0:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"LC3 载荷 {len(data)} 字节未对齐单帧长度 {frame_bytes}",
            )
        frame_count = len(data) // frame_bytes
    else:
        if len(data) < LC3_MIN_FRAME_BYTES:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"LC3 帧长度不足最小 20 字节约束: 实际 {len(data)} 字节",
            )
        if len(data) <= LC3_MAX_FRAME_BYTES:
            frame_count = 1
        else:
            matched_frame_size: int | None = None
            for candidate in (40, 60, 80, 100, 120, 50, 30, 150, 200, 300, 400, 20):
                if len(data) % candidate == 0:
                    matched_frame_size = candidate
                    break
            if matched_frame_size is None:
                for candidate in range(LC3_MIN_FRAME_BYTES, LC3_MAX_FRAME_BYTES + 1):
                    if len(data) % candidate == 0:
                        matched_frame_size = candidate
                        break
            if matched_frame_size is None:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"LC3 多帧流 {len(data)} 字节未对齐有效帧边界",
                )
            frame_count = len(data) // matched_frame_size

    duration_ms = float(frame_count * frame_ms)
    return sample_rate_hz, channels, frame_count, duration_ms


class Lc3CodecPlugin:
    """LC3 编解码抽象插件（对齐标准 liblc3 与 BBP-Lite / BBP-BLE 蓝牙低功耗语音约束）。"""

    codec_id: str = "lc3"
    mime_types: tuple[str, ...] = ("audio/lc3",)

    def __init__(self) -> None:
        self._native_backend: NativeCodecBackend | Callable[..., PcmAudio] | None = None

    def register_native_backend(
        self,
        backend: NativeCodecBackend | Callable[..., PcmAudio] | None,
    ) -> None:
        self._native_backend = backend

    def validate(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> AudioInfo:
        sr_hz, channels, frame_count, duration_ms = validate_lc3_payload(
            data, format_hint=format_hint
        )
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/lc3",
            sample_rate_hz=sr_hz,
            channels=channels,
            byte_length=len(data),
            duration_ms=duration_ms,
            frame_count=frame_count,
            sha256=sha256_hex(data),
        )

    def decode(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> PcmAudio:
        info = self.validate(data, format_hint=format_hint)
        if self._native_backend is not None:
            if isinstance(self._native_backend, NativeCodecBackend):
                return self._native_backend.decode(data, format_hint=format_hint)
            return self._native_backend(data, format_hint=format_hint)

        pcm = synthesize_deterministic_pcm_from_digest(
            info.sha256,
            sample_rate_hz=info.sample_rate_hz,
            channels=info.channels,
            duration_ms=max(10, int(round(info.duration_ms))),
        )
        return PcmAudio(
            pcm_bytes=pcm,
            sample_rate_hz=info.sample_rate_hz,
            channels=info.channels,
            sample_width_bytes=2,
            source_codec=self.codec_id,
            metadata={
                "sha256": info.sha256,
                "frame_count": info.frame_count,
                "original_duration_ms": info.duration_ms,
            },
        )

    def encode(
        self,
        pcm: PcmAudio,
        *,
        format_hint: AudioFormat | None = None,
    ) -> bytes:
        if self._native_backend is not None and isinstance(
            self._native_backend, NativeCodecBackend
        ):
            return self._native_backend.encode(pcm, format_hint=format_hint)

        frame_bytes = (
            format_hint.frame_bytes
            if (format_hint and format_hint.frame_bytes)
            else LC3_DEFAULT_FRAME_BYTES
        )
        frame_bytes = max(LC3_MIN_FRAME_BYTES, min(LC3_MAX_FRAME_BYTES, frame_bytes))
        frame_ms = format_hint.frame_ms if (format_hint and format_hint.frame_ms) else 10
        frame_count = max(1, int(round(max(frame_ms, pcm.duration_ms) / frame_ms)))

        digest = hashlib.sha256(pcm.pcm_bytes).digest()
        # 将确定性摘要重复填充至定长 LC3 帧流，保留字节级指纹复现
        unit = (digest * ((frame_bytes // len(digest)) + 1))[:frame_bytes]
        return unit * frame_count
