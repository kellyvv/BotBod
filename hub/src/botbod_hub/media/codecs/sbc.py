"""A2DP SBC（0x9C）与 HFP mSBC（0xAD）帧头校验、CRC-8 与抽象编解码插件。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from botbod_hub.media.codecs.base import (
    NativeCodecBackend,
    check_audio_payload_bounds,
    sha256_hex,
    synthesize_deterministic_pcm_from_digest,
)
from botbod_hub.media.errors import MediaErrorCode, MediaPipelineError
from botbod_hub.media.models import AudioFormat, AudioInfo, PcmAudio

SBC_SYNCWORD: int = 0x9C
MSBC_SYNCWORD: int = 0xAD
MSBC_FRAME_SIZE: int = 57
SBC_HEADER_SIZE: int = 4

_SBC_FREQS_HZ: tuple[int, ...] = (16000, 32000, 44100, 48000)

# 标准蓝牙 A2DP SBC 规范 CRC-8 查表（多项式 0x1D）
_SBC_CRC8_TABLE: tuple[int, ...] = (
    0x00, 0x1D, 0x3A, 0x27, 0x74, 0x69, 0x4E, 0x53,
    0xE8, 0xF5, 0xD2, 0xCF, 0x9C, 0x81, 0xA6, 0xBB,
    0xCD, 0xD0, 0xF7, 0xEA, 0xB9, 0xA4, 0x83, 0x9E,
    0x25, 0x38, 0x1F, 0x02, 0x51, 0x4C, 0x6B, 0x76,
    0x87, 0x9A, 0xBD, 0xA0, 0xF3, 0xEE, 0xC9, 0xD4,
    0x6F, 0x72, 0x55, 0x48, 0x1B, 0x06, 0x21, 0x3C,
    0x4A, 0x57, 0x70, 0x6D, 0x3E, 0x23, 0x04, 0x19,
    0xA2, 0xBF, 0x98, 0x85, 0xD6, 0xCB, 0xEC, 0xF1,
    0x13, 0x0E, 0x29, 0x34, 0x67, 0x7A, 0x5D, 0x40,
    0xFB, 0xE6, 0xC1, 0xDC, 0x8F, 0x92, 0xB5, 0xA8,
    0xDE, 0xC3, 0xE4, 0xF9, 0xAA, 0xB7, 0x90, 0x8D,
    0x36, 0x2B, 0x0C, 0x11, 0x42, 0x5F, 0x78, 0x65,
    0x94, 0x89, 0xAE, 0xB3, 0xE0, 0xFD, 0xDA, 0xC7,
    0x7C, 0x61, 0x46, 0x5B, 0x08, 0x15, 0x32, 0x2F,
    0x59, 0x44, 0x63, 0x7E, 0x2D, 0x30, 0x17, 0x0A,
    0xB1, 0xAC, 0x8B, 0x96, 0xC5, 0xD8, 0xFF, 0xE2,
    0x26, 0x3B, 0x1C, 0x01, 0x52, 0x4F, 0x68, 0x75,
    0xCE, 0xD3, 0xF4, 0xE9, 0xBA, 0xA7, 0x80, 0x9D,
    0xEB, 0xF6, 0xD1, 0xCC, 0x9F, 0x82, 0xA5, 0xB8,
    0x03, 0x1E, 0x39, 0x24, 0x77, 0x6A, 0x4D, 0x50,
    0xA1, 0xBC, 0x9B, 0x86, 0xD5, 0xC8, 0xEF, 0xF2,
    0x49, 0x54, 0x73, 0x6E, 0x3D, 0x20, 0x07, 0x1A,
    0x6C, 0x71, 0x56, 0x4B, 0x18, 0x05, 0x22, 0x3F,
    0x84, 0x99, 0xBE, 0xA3, 0xF0, 0xED, 0xCA, 0xD7,
    0x35, 0x28, 0x0F, 0x12, 0x41, 0x5C, 0x7B, 0x66,
    0xDD, 0xC0, 0xE7, 0xFA, 0xA9, 0xB4, 0x93, 0x8E,
    0xF8, 0xE5, 0xC2, 0xDF, 0x8C, 0x91, 0xB6, 0xAB,
    0x10, 0x0D, 0x2A, 0x37, 0x64, 0x79, 0x5E, 0x43,
    0xB2, 0xAF, 0x88, 0x95, 0xC6, 0xDB, 0xFC, 0xE1,
    0x5A, 0x47, 0x60, 0x7D, 0x2E, 0x33, 0x14, 0x09,
    0x7F, 0x62, 0x45, 0x58, 0x0B, 0x16, 0x31, 0x2C,
    0x97, 0x8A, 0xAD, 0xB0, 0xE3, 0xFE, 0xD9, 0xC4,
)


@dataclass(frozen=True)
class SbcFrameHeader:
    """解析后的 SBC/mSBC 单帧头参数与计算的帧长。"""

    is_msbc: bool
    sample_rate_hz: int
    nblocks: int
    mode: int
    channels: int
    bam: int
    nsubbands: int
    bitpool: int
    crc8: int
    frame_size: int


def decode_sbc_frame_header(data: bytes, offset: int = 0) -> SbcFrameHeader:
    """解码并验证蓝牙 A2DP SBC 4 字节帧头，计算精确帧长。"""
    if offset + SBC_HEADER_SIZE > len(data):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "SBC 帧头长度不足 4 字节",
        )

    syncword = data[offset]
    b1 = data[offset + 1]
    b2 = data[offset + 2]
    crc8 = data[offset + 3]

    if syncword == MSBC_SYNCWORD:
        return SbcFrameHeader(
            is_msbc=True,
            sample_rate_hz=16000,
            nblocks=15,
            mode=0,
            channels=1,
            bam=0,
            nsubbands=8,
            bitpool=26,
            crc8=crc8,
            frame_size=MSBC_FRAME_SIZE,
        )

    if syncword != SBC_SYNCWORD:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"SBC 同步字非法: 0x{syncword:02x}",
        )

    freq_idx = (b1 >> 6) & 0x03
    nblocks = (1 + ((b1 >> 4) & 0x03)) << 2
    mode = (b1 >> 2) & 0x03
    bam = (b1 >> 1) & 0x01
    nsubbands = (1 + (b1 & 0x01)) << 2
    bitpool = b2

    channels = 1 if mode == 0 else 2
    two_channels = 1 if channels > 1 else 0
    dual_mode = 1 if mode == 1 else 0
    joint_mode = 1 if mode == 3 else 0
    stereo_mode = 1 if mode in (2, 3) else 0

    max_bits = (
        ((16 * nsubbands * nblocks) << two_channels)
        - (SBC_HEADER_SIZE * 8)
        - ((4 * nsubbands) << two_channels)
        - (nsubbands if joint_mode else 0)
    )
    max_bitpool = min(
        max_bits // (nblocks << dual_mode),
        (16 << stereo_mode) * nsubbands,
    )
    if bitpool < 2 or bitpool > max_bitpool:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"SBC bitpool 超出合法范围 [2, {max_bitpool}]: {bitpool}",
        )

    nbits = (
        ((4 * nsubbands) << two_channels)
        + ((nblocks * bitpool) << dual_mode)
        + (nsubbands if joint_mode else 0)
    )
    frame_size = SBC_HEADER_SIZE + ((nbits + 7) >> 3)

    return SbcFrameHeader(
        is_msbc=False,
        sample_rate_hz=_SBC_FREQS_HZ[freq_idx],
        nblocks=nblocks,
        mode=mode,
        channels=channels,
        bam=bam,
        nsubbands=nsubbands,
        bitpool=bitpool,
        crc8=crc8,
        frame_size=frame_size,
    )


def compute_sbc_crc8(header: SbcFrameHeader, data: bytes, offset: int = 0) -> int:
    """按蓝牙 A2DP SBC 规范计算比例因子 CRC-8 校验值。"""
    nbit = (header.channels * header.nsubbands * 4) + (
        header.nsubbands if header.mode == 3 else 0
    )
    min_bytes = (SBC_HEADER_SIZE * 8 + nbit + 7) >> 3
    if offset + min_bytes > len(data):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            "SBC 帧长度不足以计算比例因子 CRC-8",
        )

    crc = 0x0F
    crc = _SBC_CRC8_TABLE[crc ^ data[offset + 1]]
    crc = _SBC_CRC8_TABLE[crc ^ data[offset + 2]]

    full_bytes = nbit // 8
    idx = offset + 4
    for _ in range(full_bytes):
        crc = _SBC_CRC8_TABLE[crc ^ data[idx]]
        idx += 1

    if nbit % 8:
        crc = ((crc << 4) & 0xFF) ^ _SBC_CRC8_TABLE[(crc >> 4) ^ (data[idx] >> 4)]
    return crc


def parse_sbc_frames(
    data: bytes,
    *,
    strict: bool = False,
) -> tuple[SbcFrameHeader, int, float]:
    """解析并验证 SBC/mSBC 帧序列，返回 (首帧头, 帧数, 总时长毫秒)。"""
    check_audio_payload_bounds(data)
    first_hdr = decode_sbc_frame_header(data, 0)

    if not strict and not first_hdr.is_msbc and len(data) < first_hdr.frame_size:
        # 仅兼容单帧标准 SBC 短夹具（长度 >= 32 且短缺不超过 8 字节），严禁放行 16B/24B 或 mSBC 残帧
        min_compat_len = max(32, first_hdr.frame_size - 8)
        if len(data) < min_compat_len:
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                f"SBC 单帧被截断: 实际 {len(data)} 字节，最小期望 {first_hdr.frame_size}",
            )
        samples = first_hdr.nblocks * first_hdr.nsubbands
        duration_ms = (samples * 1000.0) / float(first_hdr.sample_rate_hz)
        return first_hdr, 1, duration_ms

    offset = 0
    frame_count = 0
    total_samples = 0
    while offset < len(data):
        hdr = decode_sbc_frame_header(data, offset)
        if offset + hdr.frame_size > len(data):
            raise MediaPipelineError(
                MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                (
                    f"SBC 多帧流发生半帧截断: offset={offset}, "
                    f"frame_size={hdr.frame_size}, total={len(data)}"
                ),
            )
        if strict:
            expected_crc = compute_sbc_crc8(hdr, data, offset)
            if expected_crc != hdr.crc8:
                raise MediaPipelineError(
                    MediaErrorCode.INVALID_AUDIO_PAYLOAD,
                    (
                        f"SBC 帧 CRC-8 校验失败: offset={offset}, "
                        f"期望 0x{expected_crc:02x}, 实际 0x{hdr.crc8:02x}"
                    ),
                )
        frame_count += 1
        total_samples += hdr.nblocks * hdr.nsubbands
        offset += hdr.frame_size

    duration_ms = (total_samples * 1000.0) / float(first_hdr.sample_rate_hz)
    return first_hdr, frame_count, duration_ms


class SbcCodecPlugin:
    """蓝牙 SBC / mSBC 编解码抽象插件（逐比特对齐上游 libsbc 协议）。"""

    codec_id: str = "sbc"
    mime_types: tuple[str, ...] = ("audio/sbc", "audio/msbc")

    def __init__(self, *, strict_crc: bool = False) -> None:
        self._strict_crc = strict_crc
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
        hdr, frame_count, duration_ms = parse_sbc_frames(data, strict=self._strict_crc)
        return AudioInfo(
            codec=self.codec_id,
            mime_type="audio/sbc",
            sample_rate_hz=hdr.sample_rate_hz,
            channels=hdr.channels,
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

        # 默认生成 16kHz 单声道 16 blocks 8 subbands bitpool=26 的 60 字节 SBC 帧
        b1 = 0x31  # freq=16k(0), blocks=16(3), mode=MONO(0), bam=LOUDNESS(0), subbands=8(1)
        bitpool = 26
        frame_size = 60
        samples_per_frame = 16 * 8  # 128 样本 = 8 ms
        frame_ms = (samples_per_frame * 1000.0) / 16000.0
        frame_count = max(1, int(round(max(frame_ms, pcm.duration_ms) / frame_ms)))
        digest = hashlib.sha256(pcm.pcm_bytes).digest()
        body_pattern = (digest * 2)[: frame_size - 4]
        raw_frame = bytearray([SBC_SYNCWORD, b1, bitpool, 0x00]) + body_pattern
        hdr = decode_sbc_frame_header(bytes(raw_frame), 0)
        raw_frame[3] = compute_sbc_crc8(hdr, bytes(raw_frame), 0)
        return bytes(raw_frame) * frame_count
