"""BBP-BLE/1.0 自主蓝牙挂件空口帧、HKDF 认证与零三方依赖 Encrypt-then-MAC 密封确定性向量测试。"""

from __future__ import annotations

import hashlib
import hmac
import json
import struct
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

SPEC_DIR = Path(__file__).resolve().parents[2]
BLE_DIR = SPEC_DIR / "bbp-ble" / "v1"

FRAME_TYPES = {
    0x1: "ping",
    0x2: "status",
    0x3: "auth_challenge",
    0x4: "auth_proof",
    0x5: "gesture",
    0x6: "approval_prompt",
    0x7: "audio_chunk",
    0x8: "queue_ack",
    0x9: "bot_switch",
    0xA: "error",
}

GESTURE_MAP = {
    0x01: "ptt_press",
    0x02: "ptt_release",
    0x03: "double_press",
    0x04: "long_press",
    0x05: "approval_approve",
    0x06: "approval_deny",
    0x07: "bot_next",
}


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    prk = hmac.new(salt or (b"\x00" * 32), ikm, hashlib.sha256).digest()
    out = bytearray()
    prev = b""
    counter = 1
    while len(out) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        out.extend(prev)
        counter += 1
    return bytes(out[:length])


def _decode_ble_frame(raw: bytes) -> dict:
    if len(raw) < 4:
        raise ValueError("帧长度不足 4 字节")
    magic, ver_type, flags = struct.unpack(">2sBB", raw[:4])
    if magic != b"BB":
        raise ValueError("非法魔数")
    version = ver_type >> 4
    if version != 1:
        raise ValueError("非法协议版本")
    ftype_code = ver_type & 0x0F
    if ftype_code not in FRAME_TYPES:
        raise ValueError("未知帧类型码")
    reserved = flags >> 3
    if reserved != 0:
        raise ValueError("保留标志位必须置零")
    payload = raw[4:]
    if len(payload) > 240:
        raise ValueError("载荷超出单帧上限")
    decoded: dict = {
        "magic": magic.decode("ascii"),
        "version": version,
        "frame_type": FRAME_TYPES[ftype_code],
        "flags": {
            "end_of_stream": bool(flags & 0x01),
            "encrypted": bool(flags & 0x02),
            "offline_replay": bool(flags & 0x04),
            "reserved_bits": reserved,
        },
        "payload_len": len(payload),
    }
    if decoded["frame_type"] == "gesture" and len(payload) == 1:
        decoded["gesture"] = GESTURE_MAP[payload[0]]
    elif decoded["frame_type"] == "audio_chunk" and len(payload) >= 2:
        decoded["seq"] = struct.unpack(">H", payload[:2])[0]
    return decoded


def test_bbp_ble_frames_and_crypto_vectors() -> None:
    vec = json.loads(
        (SPEC_DIR / "test-vectors" / "vectors" / "bbp_ble_frames.json").read_text(
            encoding="utf-8"
        )
    )
    schema = json.loads((BLE_DIR / "ble-frame.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)

    for item in vec["frames"]["valid"]:
        decoded = _decode_ble_frame(bytes.fromhex(item["raw_hex"]))
        validator.validate(decoded)
        assert decoded == item["decoded"]

    for bad in vec["frames"]["invalid_hex"]:
        with pytest.raises(ValueError):
            _decode_ble_frame(bytes.fromhex(bad["raw_hex"]))

    # 校验 bb-ble-auth-v1 双向身份证明
    auth = vec["auth_v1"]
    auth_key = _hkdf_sha256(
        bytes.fromhex(auth["psk_hex"]), b"botbod-ble-auth-v1-salt", b"bb-ble-auth-v1", 32
    )
    assert auth_key.hex() == auth["auth_key_hex"]
    proof = hmac.new(
        auth_key,
        bytes.fromhex(auth["challenge_hex"])
        + auth["device_id"].encode("utf-8")
        + bytes.fromhex(auth["nonce_hex"]),
        hashlib.sha256,
    ).digest()
    assert hmac.compare_digest(proof.hex(), auth["proof_hex"])

    # 校验 bb-ble-seal-v1 零三方依赖 Encrypt-then-MAC 密封与解密（强制混入双端握手随机数）
    seal = vec["seal_v1"]
    seal_info = (
        b"bb-ble-seal-v1:"
        + bytes.fromhex(seal["challenge_hex"])
        + bytes.fromhex(seal["device_nonce_hex"])
        + bytes.fromhex(seal["companion_nonce_hex"])
        + seal["device_id"].encode("utf-8")
    )
    seal_material = _hkdf_sha256(
        bytes.fromhex(seal["psk_hex"]), b"botbod-ble-seal-v1-salt", seal_info, 64
    )
    enc_key, mac_key = seal_material[:32], seal_material[32:]
    assert enc_key.hex() == seal["enc_key_hex"]
    assert mac_key.hex() == seal["mac_key_hex"]
    iv = bytes.fromhex(seal["iv_hex"])
    aad = seal["device_id"].encode("utf-8") + b":" + bytes.fromhex(seal["header_hex"])
    ct_all = bytes.fromhex(seal["ciphertext_hex"])
    ct_body, got_tag = ct_all[:-16], ct_all[-16:]
    want_tag = hmac.new(
        mac_key,
        b"bb-ble-seal-tag-v1:"
        + iv
        + struct.pack(">I", len(aad))
        + aad
        + struct.pack(">I", len(ct_body))
        + ct_body,
        hashlib.sha256,
    ).digest()[:16]
    assert hmac.compare_digest(got_tag, want_tag)
    ks = bytearray()
    blk = 0
    while len(ks) < len(ct_body):
        ks.extend(
            hmac.new(
                enc_key, b"bb-ble-seal-stream-v1:" + iv + struct.pack(">I", blk), hashlib.sha256
            ).digest()
        )
        blk += 1
    pt = bytes(a ^ b for a, b in zip(ct_body, ks[: len(ct_body)], strict=True))
    assert pt.hex() == seal["plaintext_hex"]
