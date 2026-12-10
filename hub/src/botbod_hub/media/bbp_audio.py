"""BBP-Lite/1.0 固定 16 字节大端二进制音频帧头编解码器。"""

from __future__ import annotations

import struct
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from botbod_hub.media.errors import (
    MAX_BBP_AUDIO_PAYLOAD_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)

BBP_AUDIO_HEADER_SIZE = 16
BBP_AUDIO_MAGIC = b"BB"
BBP_AUDIO_VERSION = 1
BBP_AUDIO_HEADER_STRUCT = struct.Struct(">2sBBBBHII")

_CODEC_TO_CODE: dict[str, int] = {
    "opus": 0x01,
    "lc3": 0x02,
    "pcm16le": 0x03,
}
_CODE_TO_CODEC: dict[int, Literal["opus", "lc3", "pcm16le"]] = {
    0x01: "opus",
    0x02: "lc3",
    0x03: "pcm16le",
}

_SAMPLE_RATE_TO_CODE: dict[int, int] = {
    16000: 0x01,
    24000: 0x02,
    8000: 0x03,
    48000: 0x04,
}
_CODE_TO_SAMPLE_RATE: dict[int, int] = {v: k for k, v in _SAMPLE_RATE_TO_CODE.items()}

_FRAME_MS_TO_CODE: dict[int, int] = {
    10: 0x01,
    20: 0x02,
    40: 0x03,
    60: 0x04,
}
_CODE_TO_FRAME_MS: dict[int, int] = {v: k for k, v in _FRAME_MS_TO_CODE.items()}


class BbpAudioFlags(BaseModel):
    """BBP-Lite 音频帧头标志位模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    end_of_stream: bool = False
    offline_replay: bool = False
    reserved_bits: int = Field(default=0, ge=0, le=0)


class BbpAudioHeader(BaseModel):
    """严格对齐 audio-frame-header.schema.json 的 16 字节帧头结构。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    magic: Literal["BB"] = "BB"
    version: Literal[1] = 1
    flags: BbpAudioFlags = Field(default_factory=BbpAudioFlags)
    codec: Literal["opus", "lc3", "pcm16le"]
    sample_rate_hz: Literal[8000, 16000, 24000, 48000]
    channels: Literal[1, 2] = 1
    frame_ms: Literal[10, 20, 40, 60] = 20
    payload_len: int = Field(ge=0, le=MAX_BBP_AUDIO_PAYLOAD_BYTES)
    seq: int = Field(default=0, ge=0, le=0xFFFFFFFF)
    timestamp_ms: int = Field(default=0, ge=0, le=0xFFFFFFFF)


class BbpAudioFrame(BaseModel):
    """解帧后的 BBP-Lite 音频帧（帧头 + 精确长度载荷）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    header: BbpAudioHeader
    payload: bytes


def parse_bbp_audio_header(raw: bytes) -> BbpAudioHeader:
    """解析并严格校验 16 字节大端 BBP-Lite 音频帧头。"""
    if len(raw) < BBP_AUDIO_HEADER_SIZE:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧头长度不足 16 字节: 实际 {len(raw)}",
        )

    magic_bytes, ver_flags, codec_code, sr_code, ch_frame, payload_len, seq, ts_ms = (
        BBP_AUDIO_HEADER_STRUCT.unpack_from(raw, 0)
    )
    if magic_bytes != BBP_AUDIO_MAGIC:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧魔数非法: {magic_bytes!r}",
        )

    version = (ver_flags >> 4) & 0x0F
    if version != BBP_AUDIO_VERSION:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧版本号非法: {version}",
        )

    reserved_bits = (ver_flags >> 2) & 0x03
    if reserved_bits != 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧保留标志位必须为 0，实际为 {reserved_bits}",
        )

    end_of_stream = bool(ver_flags & 0x01)
    offline_replay = bool((ver_flags >> 1) & 0x01)

    codec = _CODE_TO_CODEC.get(codec_code)
    if codec is None:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧编码标识非法: 0x{codec_code:02x}",
        )

    sample_rate_hz = _CODE_TO_SAMPLE_RATE.get(sr_code)
    if sample_rate_hz is None:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧采样率标识非法: 0x{sr_code:02x}",
        )

    channels = (ch_frame >> 4) & 0x0F
    if channels not in (1, 2):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧声道数非法: {channels}",
        )

    frame_ms_code = ch_frame & 0x0F
    frame_ms = _CODE_TO_FRAME_MS.get(frame_ms_code)
    if frame_ms is None:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧时长标识非法: 0x{frame_ms_code:02x}",
        )

    if payload_len > MAX_BBP_AUDIO_PAYLOAD_BYTES:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频载荷声明长度越界: {payload_len} > {MAX_BBP_AUDIO_PAYLOAD_BYTES}",
        )

    return BbpAudioHeader(
        magic="BB",
        version=1,
        flags=BbpAudioFlags(
            end_of_stream=end_of_stream,
            offline_replay=offline_replay,
            reserved_bits=0,
        ),
        codec=codec,
        sample_rate_hz=sample_rate_hz,  # type: ignore[arg-type]
        channels=channels,  # type: ignore[arg-type]
        frame_ms=frame_ms,  # type: ignore[arg-type]
        payload_len=payload_len,
        seq=seq,
        timestamp_ms=ts_ms,
    )


def encode_bbp_audio_header(header: BbpAudioHeader) -> bytes:
    """将合法的 BbpAudioHeader 编码为 16 字节大端字节串。"""
    if header.flags.reserved_bits != 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "BBP-Lite 音频帧保留标志位必须为 0",
        )
    codec_code = _CODEC_TO_CODE.get(header.codec)
    sr_code = _SAMPLE_RATE_TO_CODE.get(header.sample_rate_hz)
    frame_ms_code = _FRAME_MS_TO_CODE.get(header.frame_ms)
    if codec_code is None or sr_code is None or frame_ms_code is None:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "BBP-Lite 音频帧编码参数非法",
        )
    if header.payload_len < 0 or header.payload_len > MAX_BBP_AUDIO_PAYLOAD_BYTES:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频载荷长度越界: {header.payload_len}",
        )

    ver_flags = (
        ((header.version & 0x0F) << 4)
        | ((1 if header.flags.offline_replay else 0) << 1)
        | (1 if header.flags.end_of_stream else 0)
    )
    ch_frame = ((header.channels & 0x0F) << 4) | (frame_ms_code & 0x0F)
    return BBP_AUDIO_HEADER_STRUCT.pack(
        BBP_AUDIO_MAGIC,
        ver_flags,
        codec_code,
        sr_code,
        ch_frame,
        header.payload_len,
        header.seq,
        header.timestamp_ms,
    )


def parse_bbp_audio_frame(raw: bytes) -> BbpAudioFrame:
    """解析完整 BBP-Lite 二进制音频帧，强制载荷总长精确等于 16 + payload_len。"""
    header = parse_bbp_audio_header(raw)
    expected_len = BBP_AUDIO_HEADER_SIZE + header.payload_len
    if len(raw) != expected_len:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"BBP-Lite 音频帧总长与帧头声明不符: 实际 {len(raw)}，期望 {expected_len}",
        )
    return BbpAudioFrame(header=header, payload=raw[BBP_AUDIO_HEADER_SIZE:])


def encode_bbp_audio_frame(
    payload: bytes,
    *,
    codec: Literal["opus", "lc3", "pcm16le"],
    sample_rate_hz: Literal[8000, 16000, 24000, 48000] = 16000,
    channels: Literal[1, 2] = 1,
    frame_ms: Literal[10, 20, 40, 60] = 20,
    seq: int = 0,
    timestamp_ms: int = 0,
    end_of_stream: bool = False,
    offline_replay: bool = False,
) -> bytes:
    """组装 16 字节帧头与音频载荷为完整的 BBP-Lite 二进制帧。"""
    if len(payload) > MAX_BBP_AUDIO_PAYLOAD_BYTES:
        raise MediaPipelineError(
            MediaErrorCode.PAYLOAD_TOO_LARGE,
            f"BBP-Lite 单帧载荷超过 {MAX_BBP_AUDIO_PAYLOAD_BYTES} 字节上限: {len(payload)}",
        )
    header = BbpAudioHeader(
        flags=BbpAudioFlags(
            end_of_stream=end_of_stream,
            offline_replay=offline_replay,
            reserved_bits=0,
        ),
        codec=codec,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        frame_ms=frame_ms,
        payload_len=len(payload),
        seq=seq,
        timestamp_ms=timestamp_ms,
    )
    return encode_bbp_audio_header(header) + payload
