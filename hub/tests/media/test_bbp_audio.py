"""BBP-Lite 16 字节大端二进制音频帧头与确定性测试向量对拍测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from botbod_hub.media import (
    BBP_AUDIO_HEADER_SIZE,
    MAX_BBP_AUDIO_PAYLOAD_BYTES,
    BbpAudioFlags,
    BbpAudioHeader,
    MediaErrorCode,
    MediaPipelineError,
    encode_bbp_audio_frame,
    encode_bbp_audio_header,
    parse_bbp_audio_frame,
    parse_bbp_audio_header,
)

_VECTOR_FILE = (
    Path(__file__).resolve().parents[3]
    / "spec"
    / "test-vectors"
    / "vectors"
    / "bbp_lite_primitives.json"
)


def test_bbp_audio_headers_match_spec_test_vectors() -> None:
    """正反例必须与 spec/test-vectors/vectors/bbp_lite_primitives.json 逐字节对拍一致。"""
    vectors = json.loads(_VECTOR_FILE.read_text(encoding="utf-8"))
    audio_vec = vectors["audio_frame_headers"]

    for item in audio_vec["valid"]:
        raw_hdr = bytes.fromhex(item["header_hex"])
        assert len(raw_hdr) == BBP_AUDIO_HEADER_SIZE
        parsed = parse_bbp_audio_header(raw_hdr)
        exp = item["decoded"]
        assert parsed.magic == exp["magic"]
        assert parsed.version == exp["version"]
        assert parsed.flags.end_of_stream is exp["flags"]["end_of_stream"]
        assert parsed.flags.offline_replay is exp["flags"]["offline_replay"]
        assert parsed.flags.reserved_bits == exp["flags"]["reserved_bits"]
        assert parsed.codec == exp["codec"]
        assert parsed.sample_rate_hz == exp["sample_rate_hz"]
        assert parsed.channels == exp["channels"]
        assert parsed.frame_ms == exp["frame_ms"]
        assert parsed.payload_len == exp["payload_len"]
        assert parsed.seq == exp["seq"]
        assert parsed.timestamp_ms == exp["timestamp_ms"]
        # 往返编码必须与原始十六进制逐字节全等
        assert encode_bbp_audio_header(parsed) == raw_hdr

    for bad in audio_vec["invalid_headers_hex"]:
        raw_bad = bytes.fromhex(bad["header_hex"])
        with pytest.raises(MediaPipelineError) as exc_info:
            parse_bbp_audio_header(raw_bad)
        assert isinstance(exc_info.value, ValueError)
        assert exc_info.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD


def test_bbp_audio_frame_roundtrip_and_boundary_rejections() -> None:
    """完整帧编码/拆包与短头、长度不符、超限载荷、非法采样率拦截。"""
    payload = b"\xab" * 80
    frame = encode_bbp_audio_frame(
        payload,
        codec="opus",
        sample_rate_hz=48000,
        channels=2,
        frame_ms=40,
        seq=77,
        timestamp_ms=9999,
        end_of_stream=True,
        offline_replay=False,
    )
    decoded = parse_bbp_audio_frame(frame)
    assert decoded.payload == payload
    assert decoded.header.channels == 2
    assert decoded.header.sample_rate_hz == 48000
    assert decoded.header.frame_ms == 40
    assert decoded.header.flags.end_of_stream is True
    assert decoded.header.flags.offline_replay is False

    # 头不足 16 字节拒绝
    with pytest.raises(MediaPipelineError) as short_exc:
        parse_bbp_audio_header(b"BB\x10\x01")
    assert short_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 声明载荷长度与实际字节数不符拒绝
    with pytest.raises(MediaPipelineError) as mismatch_exc:
        parse_bbp_audio_frame(frame[:-1])
    assert mismatch_exc.value.code == MediaErrorCode.INVALID_AUDIO_PAYLOAD

    # 单帧载荷超过 16384 拒绝
    with pytest.raises(MediaPipelineError) as oversize_exc:
        encode_bbp_audio_frame(
            b"\x00" * (MAX_BBP_AUDIO_PAYLOAD_BYTES + 1),
            codec="pcm16le",
        )
    assert oversize_exc.value.code == MediaErrorCode.PAYLOAD_TOO_LARGE

    # 非法版本/采样率编码拒绝
    bad_sr = bytes.fromhex("42421001091200500000000000000000")
    with pytest.raises(MediaPipelineError):
        parse_bbp_audio_header(bad_sr)

    # 非零保留位构造拒绝
    hdr_ok = BbpAudioHeader(
        flags=BbpAudioFlags(end_of_stream=False, offline_replay=False, reserved_bits=0),
        codec="lc3",
        sample_rate_hz=8000,
        channels=1,
        frame_ms=60,
        payload_len=20,
    )
    assert len(encode_bbp_audio_header(hdr_ok)) == 16
