"""MPEG Audio Layer III（MP3）帧同步校验与纯标准库合法帧流生成器。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
    synthesize_deterministic_pcm_from_digest,
)
from botbod_hub.media.errors import (
    DEFAULT_STREAM_CHUNK_BYTES,
    MAX_TTS_STREAM_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio

# MPEG-1 Layer III 比特率表 (kbps, 索引 1..14)
_BITRATES_V1_L3: tuple[int, ...] = (
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0
)
# MPEG-2 / MPEG-2.5 Layer III 比特率表 (kbps, 索引 1..14)
_BITRATES_V2_L3: tuple[int, ...] = (
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0
)

_SAMPLE_RATES_BY_VER: dict[int, tuple[int, int, int]] = {
    3: (44100, 48000, 32000),  # MPEG-1
    2: (22050, 24000, 16000),  # MPEG-2
    0: (11025, 12000, 8000),   # MPEG-2.5
}


def _parse_mpeg_frame_header(data: bytes, offset: int) -> tuple[int, int, int, int]:
    """解析 4 字节 MPEG 帧头，返回 (frame_len, sample_rate_hz, channels, samples_per_frame)。"""
    if offset + 4 > len(data):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "MP3 帧头被截断",
        )
    b0, b1, b2, b3 = data[offset : offset + 4]
    if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"MP3 帧同步字缺失: offset={offset}",
        )

    ver_bits = (b1 >> 3) & 0x03
    if ver_bits == 1:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "MP3 帧头使用保留 MPEG 版本位",
        )
    layer_bits = (b1 >> 1) & 0x03
    if layer_bits != 1:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"MP3 帧头非 Layer III 编码: layer_bits={layer_bits}",
        )

    bitrate_idx = (b2 >> 4) & 0x0F
    if bitrate_idx in (0, 15):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"MP3 帧头比特率索引非法: {bitrate_idx}",
        )

    sr_idx = (b2 >> 2) & 0x03
    if sr_idx == 3:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "MP3 帧头采样率索引保留非法",
        )

    padding = (b2 >> 1) & 0x01
    ch_mode = (b3 >> 6) & 0x03
    channels = 1 if ch_mode == 3 else 2

    sample_rate_hz = _SAMPLE_RATES_BY_VER[ver_bits][sr_idx]
    if ver_bits == 3:
        bitrate_bps = _BITRATES_V1_L3[bitrate_idx] * 1000
        samples_per_frame = 1152
        frame_len = (144 * bitrate_bps) // sample_rate_hz + padding
    else:
        bitrate_bps = _BITRATES_V2_L3[bitrate_idx] * 1000
        samples_per_frame = 576
        frame_len = (72 * bitrate_bps) // sample_rate_hz + padding

    if frame_len < 4:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"计算得到的 MP3 帧长非法: {frame_len}",
        )
    return frame_len, sample_rate_hz, channels, samples_per_frame


def parse_mp3_frames(data: bytes) -> tuple[int, int, int, float]:
    """校验 ID3 标签及全部连续 MP3 帧，返回 (sample_rate, channels, frames, ms)。"""
    check_audio_payload_bounds(data)
    offset = 0
    end_limit = len(data)

    # 跳过合法 ID3v2 标签
    if len(data) >= 10 and data[:3] == b"ID3":
        tag_flags = data[5]
        size_bytes = data[6:10]
        if any(b & 0x80 for b in size_bytes):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "MP3 ID3v2 标签 syncsafe 大小非法",
            )
        id3_body_len = (
            (size_bytes[0] << 21)
            | (size_bytes[1] << 14)
            | (size_bytes[2] << 7)
            | size_bytes[3]
        )
        footer_len = 10 if (tag_flags & 0x10) else 0
        offset = 10 + id3_body_len + footer_len
        if offset >= end_limit:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "MP3 ID3v2 标签长度越界，无有效音频帧",
            )

    # 检查可选末尾 128 字节 ID3v1 标签
    if end_limit - offset > 128 and data[end_limit - 128 : end_limit - 125] == b"TAG":
        end_limit -= 128

    frame_count = 0
    total_samples = 0
    first_sr = 0
    first_ch = 1

    while offset < end_limit:
        frame_len, sr_hz, ch, spf = _parse_mpeg_frame_header(data, offset)
        if offset + frame_len > end_limit:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"MP3 帧被截断: offset={offset}, frame_len={frame_len}, end={end_limit}",
            )
        if frame_count == 0:
            first_sr = sr_hz
            first_ch = ch
        frame_count += 1
        total_samples += spf
        offset += frame_len

    if frame_count == 0 or first_sr == 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "MP3 数据流中未包含有效 MPEG 音频帧",
        )

    duration_ms = (total_samples * 1000.0) / float(first_sr)
    return first_sr, first_ch, frame_count, duration_ms


_SUPPORTED_MPEG_SAMPLE_RATES: frozenset[int] = frozenset(
    {8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000}
)


def build_single_mpeg_frame(
    *,
    sample_rate_hz: int = 44100,
    channels: int = 1,
    tag_bytes: bytes = b"",
) -> bytes:
    """构造单帧合法 MPEG Layer III 帧（支持 8k/11.025k/12k/16k/22.05k/24k/32k/44.1k/48k）。"""
    if sample_rate_hz in (44100, 48000, 32000):
        # MPEG-1 Layer III 128kbps (idx=9), 无 CRC, padding=0
        sr_idx = {44100: 0, 48000: 1, 32000: 2}[sample_rate_hz]
        b1 = 0xFB
        b2 = (9 << 4) | (sr_idx << 2)
        b3 = 0xC0 if channels == 1 else 0x00
        frame_len = (144 * 128_000) // sample_rate_hz
        side_info_len = 17 if channels == 1 else 32
    elif sample_rate_hz in (22050, 24000, 16000):
        # MPEG-2 Layer III 64kbps (idx=8)
        sr_idx = {22050: 0, 24000: 1, 16000: 2}[sample_rate_hz]
        b1 = 0xF3
        b2 = (8 << 4) | (sr_idx << 2)
        b3 = 0xC0 if channels == 1 else 0x00
        frame_len = (72 * 64_000) // sample_rate_hz
        side_info_len = 9 if channels == 1 else 17
    elif sample_rate_hz in (11025, 12000, 8000):
        # MPEG-2.5 Layer III 64kbps (idx=8)
        sr_idx = {11025: 0, 12000: 1, 8000: 2}[sample_rate_hz]
        b1 = 0xE3
        b2 = (8 << 4) | (sr_idx << 2)
        b3 = 0xC0 if channels == 1 else 0x00
        frame_len = (72 * 64_000) // sample_rate_hz
        side_info_len = 9 if channels == 1 else 17
    else:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"MP3 不支持的采样率: {sample_rate_hz} Hz",
        )

    header = bytes((0xFF, b1, b2, b3))
    prefix_len = 4 + side_info_len
    body_capacity = frame_len - prefix_len
    if tag_bytes:
        clipped = tag_bytes[:body_capacity]
        body = clipped + b"\x00" * (body_capacity - len(clipped))
    else:
        body = b"\x00" * body_capacity
    return header + (b"\x00" * side_info_len) + body


def generate_mpeg_frames(
    *,
    sample_rate_hz: int = 44100,
    channels: int = 1,
    duration_ms: int = 200,
    fingerprint: bytes = b"",
    max_total_bytes: int = MAX_TTS_STREAM_BYTES,
) -> bytes:
    """生成连续合法 MP3 帧流，确保帧头、帧长与总字节上限 100% 合规。"""
    if sample_rate_hz not in _SUPPORTED_MPEG_SAMPLE_RATES:
        supported = sorted(_SUPPORTED_MPEG_SAMPLE_RATES)
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"MP3 不支持的采样率: {sample_rate_hz} Hz（仅支持 {supported}）",
        )
    sr = sample_rate_hz
    spf = 1152 if sr in (32000, 44100, 48000) else 576
    frame_ms = (spf * 1000.0) / float(sr)
    frame_count = max(1, int(round(max(10, duration_ms) / frame_ms)))

    digest_tag = hashlib.sha256(fingerprint).digest() if fingerprint else b""
    frames: list[bytes] = []
    total_bytes = 0
    for idx in range(frame_count):
        tag = digest_tag if idx == 0 else b""
        frame = build_single_mpeg_frame(sample_rate_hz=sr, channels=channels, tag_bytes=tag)
        if total_bytes + len(frame) > max_total_bytes:
            raise MediaPipelineError(
                MediaErrorCode.PAYLOAD_TOO_LARGE,
                f"MP3 生成流超过 {max_total_bytes} 字节上限",
            )
        frames.append(frame)
        total_bytes += len(frame)
    return b"".join(frames)


def iter_mpeg_stream_chunks(
    data: bytes,
    *,
    chunk_size: int = DEFAULT_STREAM_CHUNK_BYTES,
    max_total_bytes: int = MAX_TTS_STREAM_BYTES,
) -> Iterator[bytes]:
    """按指定切片上限安全流式输出 MP3 字节块。"""
    if len(data) > max_total_bytes:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"MP3 流总长度超过 {max_total_bytes} 字节上限: {len(data)}",
        )
    step = max(1, chunk_size)
    for idx in range(0, len(data), step):
        yield data[idx : idx + step]


class Mp3CodecPlugin:
    """MP3（MPEG Layer III）帧校验、抽象解封与流式生成插件。"""

    codec_id: str = "mp3"
    mime_types: tuple[str, ...] = ("audio/mpeg", "audio/mp3")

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
        sr_hz, channels, frame_count, duration_ms = parse_mp3_frames(data)
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/mpeg",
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
            duration_ms=max(20, int(round(info.duration_ms))),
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

        sr = format_hint.sample_rate_hz if format_hint else pcm.sample_rate_hz
        ch = format_hint.channels if format_hint else pcm.channels
        return generate_mpeg_frames(
            sample_rate_hz=sr,
            channels=ch,
            duration_ms=max(40, int(round(pcm.duration_ms))),
            fingerprint=pcm.pcm_bytes,
        )
