"""WAV 容器严格校验、流式未知长度头、MP3 帧解析流式生成与重采样测试。"""

from __future__ import annotations

import math
import struct

import pytest

from botbod_hub.media import (
    MAX_TTS_STREAM_BYTES,
    MAX_VOICE_BYTES,
    MediaErrorCode,
    MediaPipelineError,
    Mp3CodecPlugin,
    Pcm16LeCodecPlugin,
    PcmAudio,
    WavCodecPlugin,
    compute_rms_pcm16le,
    detect_dominant_freq_pcm16le,
    remix_channels_pcm16le,
    resample_pcm16le,
)
from botbod_hub.media.codecs.mp3 import (
    build_single_mpeg_frame,
    generate_mpeg_frames,
    iter_mpeg_stream_chunks,
)
from botbod_hub.media.codecs.wav import pack_pcm16_to_wav


def _sine_pcm16(freq_hz: float = 440.0, sample_rate_hz: int = 16000, ms: int = 200) -> bytes:
    n = (sample_rate_hz * ms) // 1000
    samples = [
        int(10000 * math.sin(2.0 * math.pi * freq_hz * idx / sample_rate_hz))
        for idx in range(n)
    ]
    return struct.pack(f"<{n}h", *samples)


def test_wav_valid_roundtrip_and_unknown_streaming_header() -> None:
    """正常 WAV 往返及兼容 0xFFFFFFFF 流式未知长度头。"""
    plugin = WavCodecPlugin()
    pcm = _sine_pcm16(440.0, 16000, 100)
    wav_bytes = pack_pcm16_to_wav(pcm, sample_rate_hz=16000, channels=1)

    info = plugin.validate(wav_bytes)
    assert info.codec == "wav"
    assert info.sample_rate_hz == 16000
    assert info.channels == 1
    assert info.streaming_unknown_length is False

    decoded = plugin.decode(wav_bytes)
    assert decoded.pcm_bytes == pcm

    # 流式未知长度 WAV 头：riff_size=0xFFFFFFFF 且 data_size=0xFFFFFFFF
    streaming_hdr = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        0xFFFFFFFF,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        0xFFFFFFFF,
    )
    streaming_wav = streaming_hdr + pcm
    s_info = plugin.validate(streaming_wav)
    assert s_info.streaming_unknown_length is True
    assert plugin.decode(streaming_wav).pcm_bytes == pcm

    # 空 PCM 的 0xFFFFFFFF 流式头必须拒绝
    with pytest.raises(MediaPipelineError) as empty_stream_exc:
        plugin.validate(streaming_hdr)
    assert empty_stream_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 未对齐 block_align 的 0xFFFFFFFF 流式头必须拒绝
    with pytest.raises(MediaPipelineError) as unaligned_exc:
        plugin.validate(streaming_hdr + b"\x01\x02\x03")
    assert unaligned_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD


def test_wav_rejects_corrupted_truncated_and_non_pcm_headers() -> None:
    """拦截伪造 RIFF、截断声明长度及非 PCM 压缩 WAV 头。"""
    plugin = WavCodecPlugin()
    pcm = _sine_pcm16(523.0, 16000, 100)
    valid_wav = pack_pcm16_to_wav(pcm, sample_rate_hz=16000, channels=1)

    for bad in (
        b"RIFF_CORRUPT_HEADER",
        valid_wav[:30],  # 头不足 44B
        valid_wav[:-10],  # 声明长度大于实际长度（截断）
        b"NOTR" + valid_wav[4:],
    ):
        with pytest.raises(MediaPipelineError) as exc_info:
            plugin.validate(bad)
        assert exc_info.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 伪造 audio_format=6 (A-law) 拒绝
    non_pcm = bytearray(valid_wav)
    struct.pack_into("<H", non_pcm, 20, 6)
    with pytest.raises(MediaPipelineError) as fmt_exc:
        plugin.validate(bytes(non_pcm))
    assert fmt_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD


def test_mp3_validation_id3_skip_and_streaming_generator() -> None:
    """MP3 帧校验（含 ID3v2/ID3v1）、残帧拦截与流式生成器及 8 MiB 上限防护。"""
    plugin = Mp3CodecPlugin()
    mp3_v1 = generate_mpeg_frames(sample_rate_hz=44100, duration_ms=100, fingerprint=b"alpha")
    mp3_v2 = generate_mpeg_frames(sample_rate_hz=24000, duration_ms=100, fingerprint=b"beta")
    assert mp3_v1[:2] == b"\xff\xfb"
    assert mp3_v2[:2] == b"\xff\xf3"
    assert mp3_v1 != mp3_v2

    info_v1 = plugin.validate(mp3_v1)
    assert info_v1.sample_rate_hz == 44100
    assert info_v1.frame_count is not None and info_v1.frame_count >= 3

    # 附加合法 ID3v2 头与 128 字节 ID3v1 尾标应正常通过
    id3_body = b"\x00" * 10
    id3v2 = b"ID3\x03\x00\x00\x00\x00\x00\x0a" + id3_body
    id3v1 = b"TAG" + b"\x00" * 125
    with_tags = id3v2 + mp3_v1 + id3v1
    assert plugin.validate(with_tags).frame_count == info_v1.frame_count

    # 截断半帧拒绝
    with pytest.raises(MediaPipelineError) as trunc_exc:
        plugin.validate(mp3_v1[:-5])
    assert trunc_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 流式切片验证
    chunks = list(iter_mpeg_stream_chunks(mp3_v1, chunk_size=256))
    assert b"".join(chunks) == mp3_v1

    # 超过 8 MiB 上限拒绝
    oversize_frame = build_single_mpeg_frame(sample_rate_hz=44100)
    with pytest.raises(MediaPipelineError) as limit_exc:
        list(
            iter_mpeg_stream_chunks(
                oversize_frame,
                max_total_bytes=len(oversize_frame) - 1,
            )
        )
    assert limit_exc.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE

    assert MAX_TTS_STREAM_BYTES == 8 * 1024 * 1024


def test_pcm16_resample_and_channel_remix() -> None:
    """验证 48k->24k 降采样、16k<->24k 重采样与单双声道转换。"""
    pcm_16k = _sine_pcm16(440.0, 16000, 200)
    assert abs(detect_dominant_freq_pcm16le(pcm_16k, sample_rate_hz=16000) - 440.0) < 15.0
    assert compute_rms_pcm16le(pcm_16k) > 1000.0

    pcm_24k = resample_pcm16le(pcm_16k, 16000, 24000, channels=1)
    assert len(pcm_24k) == len(pcm_16k) * 3 // 2
    assert abs(detect_dominant_freq_pcm16le(pcm_24k, sample_rate_hz=24000) - 440.0) < 20.0

    pcm_48k = _sine_pcm16(523.0, 48000, 100)
    pcm_24k_down = resample_pcm16le(pcm_48k, 48000, 24000, channels=1)
    assert len(pcm_24k_down) == len(pcm_48k) // 2

    stereo = remix_channels_pcm16le(pcm_16k, 1, 2)
    assert len(stereo) == len(pcm_16k) * 2
    mono_back = remix_channels_pcm16le(stereo, 2, 1)
    assert len(mono_back) == len(pcm_16k)

    # 往返封装测试
    wav_plugin = WavCodecPlugin()
    pcm_obj = PcmAudio(pcm_bytes=pcm_16k, sample_rate_hz=16000, channels=1)
    assert wav_plugin.decode(wav_plugin.encode(pcm_obj)).pcm_bytes == pcm_16k


def test_mp3_8000hz_unsupported_rate_odd_pcm_and_decode_memory_cap() -> None:
    """验证 MP3 8000Hz 支持、非法采样率拒绝、奇数 PCM16LE 拦截与压缩解码时长封顶。"""
    mp3_plugin = Mp3CodecPlugin()
    mp3_8k = generate_mpeg_frames(sample_rate_hz=8000, duration_ms=100, fingerprint=b"8k")
    info_8k = mp3_plugin.validate(mp3_8k)
    assert info_8k.sample_rate_hz == 8000

    with pytest.raises(MediaPipelineError) as bad_sr_exc:
        generate_mpeg_frames(sample_rate_hz=96000, duration_ms=100)
    assert bad_sr_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 构造 8 kbps / 24 kHz MPEG-2 低码率长音频（每帧 24B / 24ms），累计约 64 KiB（~65.5 秒）
    frame_8kbps = bytes((0xFF, 0xF3, 0x14, 0xC0)) + (b"\x00" * 20)
    long_mp3 = frame_8kbps * 2730  # 65,520 B，真实时长 65,520 ms
    decoded_pcm = mp3_plugin.decode(long_mp3)
    # 抽象合成必须封顶在 1000 ms（24kHz 单声道 = 48000 B），严禁放大出百万级样本
    assert len(decoded_pcm.pcm_bytes) <= 48_000
    assert decoded_pcm.metadata["original_duration_ms"] > 60_000.0

    # 奇数长度 PCM16LE 与 2 MiB 精确边界校验
    pcm_plugin = Pcm16LeCodecPlugin()
    with pytest.raises(MediaPipelineError) as odd_exc:
        pcm_plugin.validate(b"\x01" * 101)
    assert odd_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    assert pcm_plugin.validate(b"\x00" * MAX_VOICE_BYTES).byte_length == MAX_VOICE_BYTES
    with pytest.raises(MediaPipelineError) as over_exc:
        pcm_plugin.validate(b"\x00" * (MAX_VOICE_BYTES + 1))
    assert over_exc.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE
