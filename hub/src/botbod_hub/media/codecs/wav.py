"""标准 RIFF/WAVE（WAV）容器严格校验与流式未知长度头兼容编解码插件。"""

from __future__ import annotations

import struct
from collections.abc import Callable

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
)
from botbod_hub.media.errors import (
    MAX_VOICE_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio
from botbod_hub.media.resample import remix_channels_pcm16le, resample_pcm16le

_WAVE_FORMAT_PCM = 0x0001
_WAVE_FORMAT_EXTENSIBLE = 0xFFFE
_UNKNOWN_STREAM_SIZE = 0xFFFFFFFF


def _parse_wav_container(data: bytes) -> tuple[int, int, bytes, bool]:
    """严格解析 WAV RIFF chunk，返回 (sample_rate, channels, pcm_bytes, is_streaming_unknown)。"""
    check_audio_payload_bounds(data)
    if len(data) < 44:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"WAV 文件头长度不足 44 字节: 实际 {len(data)} 字节",
        )
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "WAV 容器魔数缺失（必须以 RIFF...WAVE 开头）",
        )

    riff_size = struct.unpack_from("<I", data, 4)[0]
    streaming_unknown = riff_size == _UNKNOWN_STREAM_SIZE
    if not streaming_unknown:
        if riff_size < 36:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"WAV RIFF 声明长度非法: {riff_size}",
            )
        declared_total = 8 + riff_size
        if len(data) < declared_total:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"WAV 载荷被截断: 声明 {declared_total} 字节，实际 {len(data)} 字节",
            )

    offset = 12
    fmt_parsed: tuple[int, int, int, int, int] | None = None
    data_payload: bytes | None = None
    data_is_unknown_size = False

    scan_limit = len(data) if streaming_unknown else min(len(data), 8 + riff_size)
    while offset + 8 <= scan_limit:
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        chunk_start = offset + 8

        if chunk_id == b"fmt ":
            if chunk_size < 16 or chunk_start + chunk_size > scan_limit:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    "WAV fmt 块不完整或越界",
                )
            audio_fmt, channels, sample_rate, byte_rate, block_align, bits_per_sample = (
                struct.unpack_from("<HHIIHH", data, chunk_start)
            )
            if audio_fmt == _WAVE_FORMAT_EXTENSIBLE:
                if chunk_size < 40:
                    raise MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        "WAV 可扩展 fmt 块长度不足 40 字节",
                    )
                sub_format = struct.unpack_from("<H", data, chunk_start + 24)[0]
                if sub_format != _WAVE_FORMAT_PCM:
                    raise MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        f"WAV 不支持的扩展子格式: 0x{sub_format:04x}",
                    )
            elif audio_fmt != _WAVE_FORMAT_PCM:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV 仅支持 PCM 格式 (1)，实际 audio_format={audio_fmt}",
                )

            if channels not in (1, 2):
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV 声道数非法: {channels}",
                )
            if not (8000 <= sample_rate <= 192000):
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV 采样率超出支持范围: {sample_rate}",
                )
            if bits_per_sample != 16:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV 仅支持 16 位采样深度，实际 {bits_per_sample}",
                )
            expected_block_align = channels * 2
            if block_align != expected_block_align:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV block_align 非法: 实际 {block_align}，期望 {expected_block_align}",
                )
            if byte_rate not in (0, sample_rate * expected_block_align):
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV byte_rate 与采样参数冲突: {byte_rate}",
                )
            fmt_parsed = (channels, sample_rate, bits_per_sample, block_align, audio_fmt)
            advance = chunk_size + (chunk_size & 1)
            offset = chunk_start + advance
            continue

        if chunk_id == b"data":
            if fmt_parsed is None:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    "WAV data 块先于 fmt 块出现，容器结构非法",
                )
            block_align = fmt_parsed[3]
            if chunk_size == _UNKNOWN_STREAM_SIZE:
                if not streaming_unknown:
                    raise MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        "非流式 WAV 容器不允许 data_size=0xFFFFFFFF",
                    )
                pcm_slice = data[chunk_start:]
                data_is_unknown_size = True
            else:
                if chunk_size == 0 or chunk_start + chunk_size > len(data):
                    raise MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        (
                            f"WAV data 块长度非法或被截断: 声明 {chunk_size}，"
                            f"剩余 {len(data) - chunk_start}"
                        ),
                    )
                pcm_slice = data[chunk_start : chunk_start + chunk_size]

            if len(pcm_slice) == 0 or len(pcm_slice) > MAX_VOICE_BYTES:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV PCM 数据长度非法: {len(pcm_slice)} 字节",
                )
            if len(pcm_slice) % block_align != 0:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"WAV PCM 长度 {len(pcm_slice)} 未对齐 block_align={block_align}",
                )
            data_payload = pcm_slice
            break

        # 跳过非 fmt/data 块（例如 LIST/fact/JUNK），要求不越界且防止 0xFFFFFFFF 死循环
        if chunk_size == _UNKNOWN_STREAM_SIZE or chunk_start + chunk_size > scan_limit:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"WAV 辅助块 {chunk_id!r} 越界或长度非法",
            )
        advance = chunk_size + (chunk_size & 1)
        offset = chunk_start + advance

    if fmt_parsed is None or data_payload is None:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "WAV 容器缺少完整的 fmt 或 data 块",
        )

    channels, sample_rate, _, _, _ = fmt_parsed
    return sample_rate, channels, data_payload, data_is_unknown_size


def pack_pcm16_to_wav(
    pcm_bytes: bytes,
    *,
    sample_rate_hz: int = 16000,
    channels: int = 1,
) -> bytes:
    """将 PCM16LE 封装为标准 44 字节 RIFF/WAVE 字节流。"""
    block_align = channels * 2
    if len(pcm_bytes) % block_align != 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"PCM16LE 长度 {len(pcm_bytes)} 未对齐 block_align={block_align}",
        )
    byte_rate = sample_rate_hz * block_align
    data_size = len(pcm_bytes)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        _WAVE_FORMAT_PCM,
        channels,
        sample_rate_hz,
        byte_rate,
        block_align,
        16,
        b"data",
        data_size,
    )
    return header + pcm_bytes


class WavCodecPlugin:
    """标准 WAV 容器校验与 PCM16LE 解封装/封装插件。"""

    codec_id: str = "wav"
    mime_types: tuple[str, ...] = ("audio/wav", "audio/x-wav", "audio/wave")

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
        _ = format_hint
        sample_rate, channels, pcm_bytes, unknown_len = _parse_wav_container(data)
        sample_frames = len(pcm_bytes) // (channels * 2)
        duration_ms = (sample_frames * 1000.0) / float(sample_rate)
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/wav",
            sample_rate_hz=sample_rate,
            channels=channels,
            byte_length=len(data),
            duration_ms=duration_ms,
            frame_count=sample_frames,
            sha256=sha256_hex(data),
            streaming_unknown_length=unknown_len,
        )

    def decode(
        self,
        data: bytes,
        *,
        format_hint: AudioFormat | None = None,
    ) -> PcmAudio:
        _ = format_hint
        sample_rate, channels, pcm_bytes, unknown_len = _parse_wav_container(data)
        return PcmAudio(
            pcm_bytes=pcm_bytes,
            sample_rate_hz=sample_rate,
            channels=channels,
            sample_width_bytes=2,
            source_codec=self.codec_id,
            metadata={
                "sha256": sha256_hex(data),
                "streaming_unknown_length": unknown_len,
            },
        )

    def encode(
        self,
        pcm: PcmAudio,
        *,
        format_hint: AudioFormat | None = None,
    ) -> bytes:
        raw = pcm.pcm_bytes
        sr = pcm.sample_rate_hz
        ch = pcm.channels
        if format_hint is not None:
            if format_hint.channels != ch:
                raw = remix_channels_pcm16le(raw, ch, format_hint.channels)
                ch = format_hint.channels
            if format_hint.sample_rate_hz != sr:
                raw = resample_pcm16le(raw, sr, format_hint.sample_rate_hz, ch)
                sr = format_hint.sample_rate_hz
        return pack_pcm16_to_wav(raw, sample_rate_hz=sr, channels=ch)
