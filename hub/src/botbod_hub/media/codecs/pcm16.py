"""原始有符号 16 位小端 PCM（PCM16LE）编解码插件。"""

from __future__ import annotations

from collections.abc import Callable

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
)
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio
from botbod_hub.media.resample import remix_channels_pcm16le, resample_pcm16le


class Pcm16LeCodecPlugin:
    """原始 PCM16LE 裸流编解码插件。"""

    codec_id: str = "pcm16le"
    mime_types: tuple[str, ...] = (
        "audio/pcm",
        "audio/pcm16le",
        "audio/l16",
    )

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
        check_audio_payload_bounds(data)
        sample_rate_hz = format_hint.sample_rate_hz if format_hint else 16000
        channels = format_hint.channels if format_hint else 1
        block_align = channels * 2
        if len(data) % block_align != 0:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"PCM16LE 字节长度 {len(data)} 未对齐 {block_align} 字节块边界",
            )
        sample_frames = len(data) // block_align
        duration_ms = (sample_frames * 1000.0) / float(sample_rate_hz)
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/pcm",
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            byte_length=len(data),
            duration_ms=duration_ms,
            frame_count=sample_frames,
            sha256=sha256_hex(data),
        )

    def decode(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> PcmAudio:
        info = self.validate(data, format_hint=format_hint)
        return PcmAudio(
            pcm_bytes=data,
            sample_rate_hz=info.sample_rate_hz,
            channels=info.channels,
            sample_width_bytes=2,
            source_codec=self.codec_id,
            metadata={"sha256": info.sha256},
        )

    def encode(
        self,
        pcm: PcmAudio,
        *,
        format_hint: AudioFormat | None = None,
    ) -> bytes:
        raw = pcm.pcm_bytes
        cur_rate = pcm.sample_rate_hz
        cur_channels = pcm.channels
        if format_hint is not None:
            if format_hint.channels != cur_channels:
                raw = remix_channels_pcm16le(raw, cur_channels, format_hint.channels)
                cur_channels = format_hint.channels
            if format_hint.sample_rate_hz != cur_rate:
                raw = resample_pcm16le(raw, cur_rate, format_hint.sample_rate_hz, cur_channels)
        return raw
