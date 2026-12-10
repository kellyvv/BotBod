"""纯标准库 PCM16LE 声道混音、抗混叠重采样与主频估算工具。"""

from __future__ import annotations

import asyncio
import math
import struct
from collections.abc import Callable
from typing import Any

from botbod_hub.media.errors import (
    ASYNC_OFFLOAD_THRESHOLD_BYTES,
    MediaErrorCode,
    MediaPipelineError,
)


async def run_offloaded[T](
    func: Callable[..., T],
    *args: Any,
    payload_size: int = 0,
    **kwargs: Any,
) -> T:
    """超过阈值载荷时自动将纯 Python 重算任务卸载至工作线程，避免阻塞事件循环。"""
    if payload_size > ASYNC_OFFLOAD_THRESHOLD_BYTES:
        return await asyncio.to_thread(func, *args, **kwargs)
    return func(*args, **kwargs)


def _unpack_pcm16(pcm_bytes: bytes, channels: int) -> list[int]:
    block_align = channels * 2
    if len(pcm_bytes) % block_align != 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"PCM16LE 长度 {len(pcm_bytes)} 未对齐 {block_align} 字节块边界",
        )
    if not pcm_bytes:
        return []
    sample_count = len(pcm_bytes) // 2
    return list(struct.unpack(f"<{sample_count}h", pcm_bytes))


def _clamp_int16(value: float) -> int:
    rounded = int(round(value))
    if rounded > 32767:
        return 32767
    if rounded < -32768:
        return -32768
    return rounded


def remix_channels_pcm16le(
    pcm_bytes: bytes,
    src_channels: int,
    dst_channels: int,
) -> bytes:
    """将 PCM16LE 在单声道与双声道之间确定性转换。"""
    if src_channels not in (1, 2) or dst_channels not in (1, 2):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"仅支持 1 或 2 声道转换，收到 {src_channels} -> {dst_channels}",
        )
    if src_channels == dst_channels or not pcm_bytes:
        return pcm_bytes

    samples = _unpack_pcm16(pcm_bytes, src_channels)
    if src_channels == 2 and dst_channels == 1:
        mono = [
            _clamp_int16((samples[i] + samples[i + 1]) * 0.5)
            for i in range(0, len(samples), 2)
        ]
        return struct.pack(f"<{len(mono)}h", *mono)

    stereo: list[int] = []
    for sample in samples:
        stereo.append(sample)
        stereo.append(sample)
    return struct.pack(f"<{len(stereo)}h", *stereo)


def resample_pcm16le(
    pcm_bytes: bytes,
    src_rate_hz: int,
    dst_rate_hz: int,
    channels: int = 1,
) -> bytes:
    """纯标准库 PCM16LE 线性插值重采样（2:1 降采样内置平滑低通抽头）。"""
    if channels not in (1, 2):
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"不支持的声道数: {channels}",
        )
    if src_rate_hz <= 0 or dst_rate_hz <= 0:
        raise MediaPipelineError(
            MediaErrorCode.INVALID_AUDIO_PAYLOAD,
            f"采样率必须为正整数: {src_rate_hz} -> {dst_rate_hz}",
        )
    if not pcm_bytes:
        return b""

    samples = _unpack_pcm16(pcm_bytes, channels)
    if src_rate_hz == dst_rate_hz:
        return pcm_bytes

    frames_in = len(samples) // channels
    if frames_in == 0:
        return b""

    frames_out = max(1, int(round(frames_in * dst_rate_hz / src_rate_hz)))
    out_samples: list[int] = [0] * (frames_out * channels)

    # 当精确为 2:1 降采样时应用三抽头低通抗混叠滤波 [0.25, 0.5, 0.25]
    if src_rate_hz == dst_rate_hz * 2:
        for ch in range(channels):
            for out_idx in range(frames_out):
                center = min(frames_in - 1, out_idx * 2)
                left = max(0, center - 1)
                right = min(frames_in - 1, center + 1)
                val = (
                    0.25 * samples[left * channels + ch]
                    + 0.5 * samples[center * channels + ch]
                    + 0.25 * samples[right * channels + ch]
                )
                out_samples[out_idx * channels + ch] = _clamp_int16(val)
        return struct.pack(f"<{len(out_samples)}h", *out_samples)

    ratio = (frames_in - 1) / max(1, frames_out - 1) if frames_out > 1 else 0.0
    for ch in range(channels):
        for out_idx in range(frames_out):
            pos = out_idx * ratio
            idx0 = int(pos)
            idx1 = min(frames_in - 1, idx0 + 1)
            frac = pos - idx0
            s0 = samples[idx0 * channels + ch]
            s1 = samples[idx1 * channels + ch]
            out_samples[out_idx * channels + ch] = _clamp_int16(s0 + (s1 - s0) * frac)

    return struct.pack(f"<{len(out_samples)}h", *out_samples)


def compute_rms_pcm16le(pcm_bytes: bytes, channels: int = 1) -> float:
    """计算 PCM16LE 均方根振幅。"""
    if len(pcm_bytes) < 2:
        return 0.0
    samples = _unpack_pcm16(pcm_bytes, channels)
    if not samples:
        return 0.0
    sq_sum = sum(s * s for s in samples)
    return math.sqrt(sq_sum / len(samples))


def detect_dominant_freq_pcm16le(
    pcm_bytes: bytes,
    *,
    sample_rate_hz: int = 16000,
    channels: int = 1,
) -> float:
    """使用零交叉率估算 PCM16LE 波形主频（Hz）。"""
    if channels == 2:
        pcm_bytes = remix_channels_pcm16le(pcm_bytes, 2, 1)
    usable_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable_len < 4 or sample_rate_hz <= 0:
        return 0.0
    sample_count = usable_len // 2
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes[:usable_len])
    if not any(samples):
        return 0.0
    crossings = 0
    prev = samples[0]
    for cur in samples[1:]:
        if (prev < 0 <= cur) or (prev >= 0 > cur):
            crossings += 1
        prev = cur
    duration_s = sample_count / float(sample_rate_hz)
    if duration_s <= 0.0:
        return 0.0
    return (crossings / 2.0) / duration_s
