"""Opus（RFC 6716 TOC 与 OggOpus 容器）校验及编解码抽象插件。"""

from __future__ import annotations

import hashlib
import struct
from collections.abc import Callable

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
    synthesize_deterministic_pcm_from_digest,
)
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio

# RFC 6716 config (0..31) -> 帧时长（微秒，避免浮点误差）
_OPUS_FRAME_US_BY_CONFIG: tuple[int, ...] = (
    10000, 20000, 40000, 60000,  # SILK NB
    10000, 20000, 40000, 60000,  # SILK MB
    10000, 20000, 40000, 60000,  # SILK WB
    10000, 20000,                # Hybrid SWB
    10000, 20000,                # Hybrid FB
    2500, 5000, 10000, 20000,    # CELT NB
    2500, 5000, 10000, 20000,    # CELT WB
    2500, 5000, 10000, 20000,    # CELT SWB
    2500, 5000, 10000, 20000,    # CELT FB
)


def _decode_opus_frame_length(data: bytes, offset: int) -> tuple[int, int]:
    """解析 RFC 6716 第 3.2.1 节变长帧长字段，返回 (frame_len, next_offset)。"""
    if offset >= len(data):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "Opus 变长帧长字节越界",
        )
    first = data[offset]
    if first < 252:
        return first, offset + 1
    if offset + 1 >= len(data):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "Opus 两字节帧长被截断",
        )
    second = data[offset + 1]
    return (second * 4) + first, offset + 2


def _parse_ogg_opus(data: bytes) -> tuple[int, int, int, float]:
    """验证 OggS 页序列与 OpusHead 标识，返回 (sample_rate, channels, pages, ms)。"""
    offset = 0
    page_count = 0
    channels = 1
    found_opus_head = False

    while offset < len(data):
        if offset + 27 > len(data) or data[offset : offset + 4] != b"OggS":
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"OggOpus 页同步字缺失: offset={offset}",
            )
        seg_count = data[offset + 26]
        seg_table_end = offset + 27 + seg_count
        if seg_table_end > len(data):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "OggOpus 分段表被截断",
            )
        payload_len = sum(data[offset + 27 : seg_table_end])
        page_end = seg_table_end + payload_len
        if page_end > len(data):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "OggOpus 页数据被截断",
            )
        page_body = data[seg_table_end:page_end]
        if page_count == 0:
            if len(page_body) < 19 or page_body[:8] != b"OpusHead":
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    "OggOpus 首页缺少有效 OpusHead 头",
                )
            version = page_body[8]
            channels = page_body[9]
            if version != 1 or channels not in (1, 2):
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"OpusHead 版本或声道非法: version={version}, channels={channels}",
                )
            found_opus_head = True
        page_count += 1
        offset = page_end

    if not found_opus_head or page_count == 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "OggOpus 未检测到有效音频页",
        )
    return 48000, channels, page_count, max(20.0, page_count * 20.0)


def parse_opus_packet(
    data: bytes,
    *,
    sample_rate_hint: int = 16000,
    strict_dtx: bool = False,
) -> tuple[int, int, int, float]:
    """解析 OggOpus 或 RFC 6716 裸 Opus 包结构，返回 (sample_rate, channels, frames, ms)。"""
    check_audio_payload_bounds(data)
    if data[:4] == b"OggS":
        return _parse_ogg_opus(data)

    toc = data[0]
    config = (toc >> 3) & 0x1F
    stereo = bool((toc >> 2) & 0x01)
    code = toc & 0x03
    channels = 2 if stereo else 1
    frame_us = _OPUS_FRAME_US_BY_CONFIG[config]

    if code == 0:
        min_len = 2 if strict_dtx else 1
        if len(data) < min_len:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"Opus code=0 数据包长度不足（至少 {min_len} 字节）",
            )
        frame_count = 1
    elif code == 1:
        body_len = len(data) - 1
        if body_len < 2 or body_len % 2 != 0:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"Opus code=1 双等长帧载荷字节数必须为偶数且 >=2，实际 {body_len}",
            )
        frame_count = 2
    elif code == 2:
        frame1_len, next_off = _decode_opus_frame_length(data, 1)
        if next_off + frame1_len > len(data):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "Opus code=2 首帧长度声明超出数据包总长",
            )
        frame_count = 2
    else:
        # code == 3 任意帧数包
        if len(data) < 2:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "Opus code=3 数据包长度不足 2 字节",
            )
        count_byte = data[1]
        is_vbr = bool((count_byte >> 7) & 0x01)
        has_padding = bool((count_byte >> 6) & 0x01)
        m_frames = count_byte & 0x3F
        if m_frames == 0 or m_frames > 48 or (m_frames * frame_us) > 120_000:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"Opus code=3 帧数或总时长超出 RFC 6716 限制: M={m_frames}",
            )
        cursor = 2
        pad_bytes = 0
        if has_padding:
            while True:
                if cursor >= len(data):
                    raise MediaPipelineError(
                        MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                        "Opus code=3 填充长度区越界",
                    )
                val = data[cursor]
                cursor += 1
                if val == 255:
                    pad_bytes += 254
                else:
                    pad_bytes += val
                    break
        data_end = len(data) - pad_bytes
        if data_end < cursor:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                "Opus code=3 填充长度超出载荷总长",
            )
        if is_vbr:
            total_declared = 0
            for _ in range(m_frames - 1):
                flen, cursor = _decode_opus_frame_length(data, cursor)
                total_declared += flen
            if cursor + total_declared > data_end:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    "Opus code=3 VBR 帧长度总和超出数据区",
                )
        else:
            rem = data_end - cursor
            if rem % m_frames != 0:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    f"Opus code=3 CBR 数据区 {rem} 字节无法均分为 {m_frames} 帧",
                )
        frame_count = m_frames

    duration_ms = (frame_count * frame_us) / 1000.0
    sr_hz = sample_rate_hint if sample_rate_hint in (8000, 12000, 16000, 24000, 48000) else 48000
    return sr_hz, channels, frame_count, duration_ms


class OpusCodecPlugin:
    """Opus 编解码抽象插件（RFC 6716 校验与原生后端挂接）。"""

    codec_id: str = "opus"
    mime_types: tuple[str, ...] = ("audio/opus", "audio/ogg")

    def __init__(self, *, strict_dtx: bool = False) -> None:
        self._strict_dtx = strict_dtx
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
        sr_hint = format_hint.sample_rate_hz if format_hint else 16000
        sr_hz, channels, frame_count, duration_ms = parse_opus_packet(
            data, sample_rate_hint=sr_hint, strict_dtx=self._strict_dtx
        )
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/opus",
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

        ch = format_hint.channels if format_hint else pcm.channels
        # 生成合法 RFC 6716 TOC (config=9 SILK WB 20ms, code=0)
        toc = (9 << 3) | ((1 if ch == 2 else 0) << 2) | 0
        digest = hashlib.sha256(pcm.pcm_bytes).digest()
        sr_bytes = struct.pack("<I", pcm.sample_rate_hz)
        return bytes([toc]) + digest[:16] + sr_bytes
