"""BBP-Lite/1.0 六组原语 Schema、审批闭锁与 16 字节大端音频帧头校验测试。"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

SPEC_DIR = Path(__file__).resolve().parents[2]
BBP_DIR = SPEC_DIR / "bbp-lite" / "v1"

CODEC_MAP = {0x01: "opus", 0x02: "lc3", 0x03: "pcm16le"}
RATE_MAP = {0x01: 16000, 0x02: 24000, 0x03: 8000, 0x04: 48000}
FRAME_MS_MAP = {0x01: 10, 0x02: 20, 0x03: 40, 0x04: 60}


def _decode_audio_header(raw: bytes) -> dict:
    assert len(raw) == 16
    magic, ver_flags, codec_code, rate_code, ch_frame, payload_len, seq, ts_ms = struct.unpack(
        ">2sBBBBHII", raw
    )
    if magic != b"BB":
        raise ValueError("非法魔数")
    version = ver_flags >> 4
    if version != 1:
        raise ValueError("非法版本号")
    reserved = (ver_flags >> 2) & 0x03
    if reserved != 0:
        raise ValueError("保留标志位必须置零")
    if codec_code not in CODEC_MAP:
        raise ValueError("不支持的音频编码")
    if rate_code not in RATE_MAP:
        raise ValueError("不支持的采样率")
    channels = ch_frame >> 4
    frame_ms_code = ch_frame & 0x0F
    if channels not in (1, 2) or frame_ms_code not in FRAME_MS_MAP:
        raise ValueError("非法声道或帧时长枚举")
    if not (0 <= payload_len <= 16384):
        raise ValueError("音频负载长度超出范围 (0..16384)")
    return {
        "magic": magic.decode("ascii"),
        "version": version,
        "flags": {
            "end_of_stream": bool(ver_flags & 0x01),
            "offline_replay": bool(ver_flags & 0x02),
            "reserved_bits": reserved,
        },
        "codec": CODEC_MAP[codec_code],
        "sample_rate_hz": RATE_MAP[rate_code],
        "channels": channels,
        "frame_ms": FRAME_MS_MAP[frame_ms_code],
        "payload_len": payload_len,
        "seq": seq,
        "timestamp_ms": ts_ms,
    }


def _load_vectors() -> dict:
    return json.loads(
        (SPEC_DIR / "test-vectors" / "vectors" / "bbp_lite_primitives.json").read_text(
            encoding="utf-8"
        )
    )


def _validate_utf8_byte_limit(text: str, max_bytes: int, field_name: str) -> None:
    """BBP-Lite 网关运行时 UTF-8 字节上限硬校验。"""
    byte_len = len(text.encode("utf-8"))
    if byte_len > max_bytes:
        raise ValueError(f"{field_name} 超出 {max_bytes} UTF-8 字节上限: 实际 {byte_len} 字节")


def test_bbp_lite_envelopes_and_backward_compatibility() -> None:
    vec = _load_vectors()
    env_schema = json.loads((BBP_DIR / "envelope.schema.json").read_text(encoding="utf-8"))
    env_validator = Draft202012Validator(env_schema)

    seen_types: set[str] = set()
    for env in vec["valid_envelopes"]:
        env_validator.validate(env)
        seen_types.add(env["type"])

    # 断言 16 种 BBP-Lite 原语实现 100% 覆盖
    expected_types = set(env_schema["properties"]["type"]["enum"])
    assert seen_types == expected_types
    assert len(seen_types) == 16

    # 确认首个清单包含未知扩展字段 future_ext_hint 依然向后兼容通过，且 guide 不超 4096 UTF-8 字节
    assert "future_ext_hint" in vec["valid_envelopes"][0]
    _validate_utf8_byte_limit(
        vec["valid_envelopes"][0]["payload"]["guide"], 4096, "device.manifest.guide"
    )

    # 1400 个汉字（1400 字符 / 4200 UTF-8 字节）能绕过码点检查但必须被运行时 UTF-8 字节校验拦截
    oversize_guide_env = vec["guide_utf8_cjk_oversize"]
    env_validator.validate(oversize_guide_env)
    with pytest.raises(ValueError, match="4096 UTF-8 字节"):
        _validate_utf8_byte_limit(
            oversize_guide_env["payload"]["guide"], 4096, "device.manifest.guide"
        )

    for bad in vec["invalid_envelopes"]:
        with pytest.raises(ValidationError):
            env_validator.validate(bad["data"])


def test_bbp_lite_approval_timeout_and_replay_fail_closed() -> None:
    vec = _load_vectors()
    neg = vec["approval_security_negatives"]

    used_nonces: set[str] = set()

    def _evaluate_decision(expires_at: int, decided_at: int, nonce: str) -> tuple[str, bool]:
        if decided_at > expires_at or nonce in used_nonces:
            return "deny", True
        used_nonces.add(nonce)
        return "approve", False

    # 超时必须故障闭锁拒绝
    exp = neg["expired_decision"]
    decision, fail_closed = _evaluate_decision(
        exp["expires_at_ms"], exp["decided_at_ms"], "nonce-fresh-1"
    )
    assert decision == exp["expected_final"]
    assert fail_closed is exp["expected_fail_closed"]

    # 一次性令牌首次允许，重放立即拒绝闭锁
    rep = neg["replayed_nonce"]
    assert _evaluate_decision(2000, 1000, rep["nonce_token"]) == ("approve", False)
    assert _evaluate_decision(2000, 1100, rep["nonce_token"]) == (
        rep["second_use_expected_final"],
        rep["expected_fail_closed"],
    )


def test_bbp_lite_16_byte_binary_audio_frame_header() -> None:
    vec = _load_vectors()
    hdr_validator = Draft202012Validator(
        json.loads((BBP_DIR / "audio-frame-header.schema.json").read_text(encoding="utf-8"))
    )

    for item in vec["audio_frame_headers"]["valid"]:
        raw = bytes.fromhex(item["header_hex"])
        decoded = _decode_audio_header(raw)
        hdr_validator.validate(decoded)
        assert decoded == item["decoded"]

    for bad in vec["audio_frame_headers"]["invalid_headers_hex"]:
        raw = bytes.fromhex(bad["header_hex"])
        with pytest.raises(ValueError):
            _decode_audio_header(raw)


def test_bbp_lite_provisioning_and_rich_extensions_vectors() -> None:
    ext_vec = json.loads(
        (SPEC_DIR / "test-vectors" / "vectors" / "bbp_lite_extensions.json").read_text(
            encoding="utf-8"
        )
    )
    prov_validator = Draft202012Validator(
        json.loads((BBP_DIR / "provisioning.schema.json").read_text(encoding="utf-8"))
    )
    ext_validator = Draft202012Validator(
        json.loads((BBP_DIR / "extensions.schema.json").read_text(encoding="utf-8"))
    )

    for item in ext_vec["provisioning"]["valid"]:
        prov_validator.validate(item["data"])
    for bad in ext_vec["provisioning"]["invalid"]:
        with pytest.raises(ValidationError):
            prov_validator.validate(bad["data"])

    seen_ext_types: set[str] = set()
    for env in ext_vec["extensions"]["valid"]:
        ext_validator.validate(env)
        seen_ext_types.add(env["type"])
    assert seen_ext_types == {"bot.list", "voice.session", "tunnel.frame", "device.error"}

    for bad in ext_vec["extensions"]["invalid"]:
        with pytest.raises(ValidationError):
            ext_validator.validate(bad["data"])
