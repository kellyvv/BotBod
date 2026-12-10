"""Opus、LC3、SBC（含确定性本地多帧编码与 CRC-8 校验）与 CodecRegistry 测试。"""

from __future__ import annotations

import pytest

from botbod_hub.media import (
    AudioFormat,
    CodecRegistry,
    Lc3CodecPlugin,
    MediaErrorCode,
    MediaPipelineError,
    OpusCodecPlugin,
    PcmAudio,
    SbcCodecPlugin,
)
from botbod_hub.media.codecs.sbc import (
    compute_sbc_crc8,
    decode_sbc_frame_header,
    parse_sbc_frames,
)


def test_opus_toc_codes_ogg_and_invalid_packets() -> None:
    """验证 RFC 6716 code 0..3、OggOpus 首页校验及畸形包拦截。"""
    plugin = OpusCodecPlugin()

    # code=0 单帧合法包
    pkt_c0 = bytes([(9 << 3) | 0]) + b"\x11" * 24
    assert plugin.validate(pkt_c0).frame_count == 1

    # code=1 双等长帧包 (config=9, stereo=1, code=1)
    pkt_c1 = bytes([(9 << 3) | 0x04 | 1]) + b"\x22" * 20
    info_c1 = plugin.validate(pkt_c1)
    assert info_c1.frame_count == 2
    assert info_c1.channels == 2

    # code=2 双不等长帧包
    pkt_c2 = bytes([(9 << 3) | 2, 10]) + b"\x33" * 25
    assert plugin.validate(pkt_c2).frame_count == 2

    # code=3 CBR 3 帧
    pkt_c3 = bytes([(9 << 3) | 3, 3]) + b"\x44" * 30
    assert plugin.validate(pkt_c3).frame_count == 3

    # 极简合法 OggOpus 首页
    opus_head = b"OpusHead" + bytes([1, 1, 0, 0]) + b"\x80\xbb\x00\x00" + b"\x00\x00\x00"
    ogg_page = b"OggS" + b"\x00" * 22 + bytes([1, len(opus_head)]) + opus_head
    ogg_info = plugin.validate(ogg_page)
    assert ogg_info.sample_rate_hz == 48000
    assert ogg_info.frame_count == 1

    # 非法包拦截：strict_dtx=True 拒绝 1 字节孤立包，默认 compat 允许 RFC 6716 单字节 DTX
    strict_opus = OpusCodecPlugin(strict_dtx=True)
    assert plugin.validate(b"\x48").frame_count == 1
    with pytest.raises(MediaPipelineError) as dtx_exc:
        strict_opus.validate(b"\x48")
    assert dtx_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    for bad in (
        bytes([(9 << 3) | 1]) + b"\x11\x22\x33",
        bytes([(9 << 3) | 3, 0]) + b"\x11\x22",
        b"OggS" + b"\x00" * 23 + b"NotOpus",
    ):
        with pytest.raises(MediaPipelineError) as exc_info:
            plugin.validate(bad)
        assert exc_info.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD


def test_lc3_validation_and_deterministic_samples() -> None:
    """验证 LC3 帧范围（20..400 B）、显式 frame_bytes、550B 无提示多帧及确定性编码样本。"""
    plugin = Lc3CodecPlugin()
    fmt = AudioFormat(codec="lc3", sample_rate_hz=24000, channels=1, frame_ms=10, frame_bytes=60)
    info = plugin.validate(b"\x5a" * 180, format_hint=fmt)
    assert info.frame_count == 3
    assert info.duration_ms == 30.0

    # 无 format_hint 下 50 B * 11 帧 = 550 B 应合理匹配并放行
    info_550 = plugin.validate(b"\x5a" * 550)
    assert info_550.frame_count == 11

    # 不足 20B、质数 401B 或未对齐显式 frame_bytes 拒绝
    with pytest.raises(MediaPipelineError):
        plugin.validate(b"\x01" * 19)
    with pytest.raises(MediaPipelineError):
        plugin.validate(b"\x5a" * 401)
    with pytest.raises(MediaPipelineError):
        plugin.validate(b"\x5a" * 100, format_hint=fmt)

    # 确定性本地构造 16kHz 单声道 40B/帧多帧样本校验
    fmt_16k = AudioFormat(
        codec="lc3", sample_rate_hz=16000, channels=1, frame_ms=10, frame_bytes=40
    )
    raw_lc3 = bytes((i % 251) for i in range(40 * 25))
    tone_info = plugin.validate(raw_lc3, format_hint=fmt_16k)
    assert tone_info.frame_count == 25
    assert tone_info.duration_ms == 250.0


def test_sbc_crc8_msbc_and_deterministic_frames() -> None:
    """严格对齐 SBC 帧长公式、拦截截断残帧并兼容 64B E2E 单帧夹具。"""
    plugin_strict = SbcCodecPlugin(strict_crc=True)
    plugin_compat = SbcCodecPlugin(strict_crc=False)

    # 端到端测试夹具（单帧 64B 对 72B 短缺 8B）在非严格模式下合法放行，严格模式下拦截
    e2e_sample = b"\x9c\x31\x20\xaa" + (b"\x55" * 60)
    assert plugin_compat.validate(e2e_sample).sample_rate_hz == 16000
    with pytest.raises(MediaPipelineError):
        plugin_strict.validate(e2e_sample)

    # 本插件编码生成的 SBC 帧即使在 strict_crc=True 下也必须全部通过
    pcm = PcmAudio(pcm_bytes=b"\x01\x00" * 320, sample_rate_hz=16000, channels=1)
    encoded_sbc = plugin_strict.encode(pcm)
    strict_info = plugin_strict.validate(encoded_sbc)
    assert strict_info.sample_rate_hz == 16000
    assert strict_info.frame_count == len(encoded_sbc) // 60

    # 构造非法 CRC 与非法 bitpool 及严重截断（16B/24B/50B）必须拒绝
    corrupted_crc = bytearray(encoded_sbc)
    corrupted_crc[3] ^= 0xFF
    with pytest.raises(MediaPipelineError):
        plugin_strict.validate(bytes(corrupted_crc))

    bad_bitpool = bytearray(encoded_sbc[:60])
    bad_bitpool[2] = 250
    with pytest.raises(MediaPipelineError):
        plugin_compat.validate(bytes(bad_bitpool))

    for short_sbc in (
        b"\x9c\x31\x20\xaa",  # 4B 残头
        b"\x9c\x31\x20\xaa" + b"\x55" * 12,  # 16B 截断
        b"\x9c\x31\x20\xaa" + b"\x55" * 20,  # 24B 截断
        b"\x9c\x31\x20\xaa" + b"\x55" * 46,  # 50B 截断（对 72B 短缺 22B）
        encoded_sbc[:16],  # 60B 帧截断至 16B
        encoded_sbc[:50],  # 60B 帧截断至 50B（短缺 10B > 8B）
    ):
        with pytest.raises(MediaPipelineError):
            plugin_compat.validate(short_sbc)

    # 验证多帧流半帧截断拒绝
    with pytest.raises(MediaPipelineError):
        plugin_compat.validate(encoded_sbc + b"\x9c\x31\x1a")

    # 确定性本地构造多帧 SBC 流（1600 采样点 -> 13 帧 60B），执行严格 CRC-8 全帧验证
    pcm_long = PcmAudio(pcm_bytes=b"\x10\x00" * 1600, sample_rate_hz=16000, channels=1)
    raw_sbc = plugin_strict.encode(pcm_long)
    hdr, count, _ = parse_sbc_frames(raw_sbc, strict=True)
    assert hdr.frame_size == 60
    assert count == len(raw_sbc) // 60
    assert count >= 10
    assert compute_sbc_crc8(decode_sbc_frame_header(raw_sbc, 0), raw_sbc, 0) == raw_sbc[3]

    # mSBC 0xAD 57B 完整帧放行，任何 < 57B 或非 57 倍数的 mSBC 残帧必拒
    msbc_frame = bytes([0xAD, 0x00, 0x00, 0x00]) + b"\x11" * 53
    assert plugin_compat.validate(msbc_frame).sample_rate_hz == 16000
    for bad_msbc in (
        bytes([0xAD, 0x00, 0x00, 0x00]) + b"\x11" * 12,  # 16B mSBC 残帧
        bytes([0xAD, 0x00, 0x00, 0x00]) + b"\x11" * 52,  # 56B mSBC 残帧
        msbc_frame + b"\xAD\x00\x00\x00",  # 多帧半帧截断
    ):
        with pytest.raises(MediaPipelineError) as msbc_exc:
            plugin_compat.validate(bad_msbc)
        assert msbc_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD


def test_codec_registry_mime_resolution_and_native_backend_hook() -> None:
    """验证 MIME 带参解析、未知类型 415 拒绝与原生后端挂载钩子。"""
    reg = CodecRegistry()
    assert set(reg.list_codecs()) == {"lc3", "mp3", "opus", "pcm16le", "sbc", "wav"}
    assert reg.resolve(mime_type="audio/ogg; codecs=opus").codec_id == "opus"

    with pytest.raises(MediaPipelineError) as exc_info:
        reg.resolve(mime_type="audio/x-unknown-codec")
    assert exc_info.value.code == MediaErrorCode.UNSUPPORTED_MEDIA_TYPE
    assert exc_info.value.http_status == 415

    # 验证原生后端注入挂接点
    opus_plugin = reg.get("opus")
    marker_pcm = PcmAudio(pcm_bytes=b"\x02\x00" * 160, sample_rate_hz=16000, channels=1)

    class _MockNativeBackend:
        def decode(self, data: bytes, *, format_hint: AudioFormat | None = None) -> PcmAudio:
            _ = data, format_hint
            return marker_pcm

        def encode(self, pcm: PcmAudio, *, format_hint: AudioFormat | None = None) -> bytes:
            _ = pcm, format_hint
            return bytes([(9 << 3)]) + b"\x77" * 20

    opus_plugin.register_native_backend(_MockNativeBackend())
    decoded = opus_plugin.decode(bytes([(9 << 3)]) + b"\x11" * 20)
    assert decoded.pcm_bytes == marker_pcm.pcm_bytes
    opus_plugin.register_native_backend(None)
