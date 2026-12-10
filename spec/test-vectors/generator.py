#!/usr/bin/env python3
"""BotBod 跨语言纯自主确定性测试向量生成器与自检校验器。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
import struct
import sys
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
VECTORS_DIR = ROOT_DIR / "vectors"

GENESIS_HASH = "0" * 64

BBP_BLE_SERVICE_UUID = "bb010001-426f-7442-6f64-000000000001"
BBP_BLE_CONTROL_UUID = "bb010002-426f-7442-6f64-000000000001"
BBP_BLE_DATA_UUID = "bb010003-426f-7442-6f64-000000000001"
BBP_BLE_CONSOLE_UUID = "bb010004-426f-7442-6f64-000000000001"
BBP_BLE_AUTH_SALT = b"botbod-ble-auth-v1-salt"
BBP_BLE_AUTH_INFO = b"bb-ble-auth-v1"
BBP_BLE_SEAL_SALT = b"botbod-ble-seal-v1-salt"
BBP_BLE_SEAL_INFO_PREFIX = b"bb-ble-seal-v1:"
BBP_BLE_SEAL_STREAM_LABEL = b"bb-ble-seal-stream-v1:"
BBP_BLE_SEAL_TAG_LABEL = b"bb-ble-seal-tag-v1:"

_SECRET_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bBearer\s+[A-Za-z0-9_\-\.]+", re.IGNORECASE),
    re.compile(r"\bbb(?:dt|rt|sdk)_[A-Za-z0-9_\-\.]+\b"),
    re.compile(
        r"((?:token|password|passwd|secret|api[_-]?key)\s*=\s*)[^\s;]+",
        re.IGNORECASE,
    ),
]


def _hmac_sha256(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 纯标准库 HKDF-SHA256 派生函数。"""
    prk = _hmac_sha256(salt or (b"\x00" * 32), ikm)
    out = bytearray()
    prev = b""
    counter = 1
    while len(out) < length:
        prev = _hmac_sha256(prk, prev + info + bytes([counter]))
        out.extend(prev)
        counter += 1
    return bytes(out[:length])


def _build_bbp_lite_extensions_vectors() -> dict[str, Any]:
    """生成 BBP-Lite/1.0 自主设备配网与富终端扩展确定性向量。"""
    valid_provisioning = [
        {
            "kind": "mint_request",
            "data": {
                "device_id": "botbod-175c-001",
                "device_name": "微雪 1.75C 圆屏伴侣",
                "model_id": "botbod-waveshare-s3-175c",
                "firmware_version": "0.2.0",
            },
        },
        {
            "kind": "refresh_request",
            "data": {
                "refresh_token": "bbrt_0123456789abcdef0123456789abcdef",
                "device_id": "botbod-175c-001",
            },
        },
        {
            "kind": "token_response",
            "data": {
                "access_token": "bbdt_0123456789abcdef0123456789abcdef",
                "refresh_token": "bbrt_fedcba9876543210fedcba9876543210",
                "expires_in": 3600,
                "token_type": "Bearer",
                "device_id": "botbod-175c-001",
                "ws_path": "/ws/bbp-lite/v1",
            },
        },
        {
            "kind": "provisioning_error",
            "data": {
                "error": "invalid_sdk_token",
                "detail": "设备配网令牌校验失败或已过期",
            },
        },
    ]

    invalid_provisioning = [
        {
            "name": "legacy_non_bbrt_refresh",
            "data": {
                "refresh_token": "legacy_refresh_token_not_allowed",
                "device_id": "botbod-175c-001",
            },
        },
        {
            "name": "invalid_token_type",
            "data": {
                "access_token": "bbdt_0123456789abcdef0123456789abcdef",
                "refresh_token": "bbrt_fedcba9876543210fedcba9876543210",
                "expires_in": 3600,
                "token_type": "Basic",
                "device_id": "botbod-175c-001",
            },
        },
    ]

    valid_extensions = [
        {
            "version": "1.0",
            "type": "bot.list",
            "id": "ext-001",
            "ts": 1796335300000,
            "seq": 100,
            "payload": {"direction": "request"},
        },
        {
            "version": "1.0",
            "type": "bot.list",
            "id": "ext-002",
            "ts": 1796335300100,
            "seq": 101,
            "payload": {
                "direction": "result",
                "active_bot_id": "grok-bot",
                "bots": [
                    {
                        "id": "grok-bot",
                        "display_name": "xAI Grok Bot",
                        "enabled": True,
                        "healthy": True,
                        "realtime_voice": False,
                    },
                    {
                        "id": "coze",
                        "display_name": "字节扣子",
                        "enabled": True,
                        "healthy": True,
                        "realtime_voice": True,
                    },
                ],
            },
        },
        {
            "version": "1.0",
            "type": "voice.session",
            "id": "ext-003",
            "ts": 1796335301000,
            "seq": 102,
            "payload": {
                "session_id": "vs-001",
                "action": "open",
                "bot_id": "coze",
                "codec": "opus",
                "sample_rate": 24000,
                "frame_ms": 20,
            },
        },
        {
            "version": "1.0",
            "type": "tunnel.frame",
            "id": "ext-004",
            "ts": 1796335302000,
            "seq": 103,
            "payload": {
                "tunnel_id": "tun-001",
                "kind": "batch",
                "lan_subnet": "192.168.1.0/24",
                "device_ip": "192.168.1.42",
                "mtu": 1400,
                "batch_b64": base64.b64encode(b"\x00\x04ping").decode("ascii"),
                "packet_count": 1,
            },
        },
        {
            "version": "1.0",
            "type": "device.error",
            "id": "ext-005",
            "ts": 1796335303000,
            "seq": 104,
            "payload": {
                "category": "audio",
                "code": "CODEC_UNDERRUN",
                "message": "播放缓冲短暂欠载，已自动静音恢复",
                "reboot_count": 0,
                "firmware_version": "0.2.0",
            },
        },
    ]

    invalid_extensions = [
        {
            "name": "unknown_extension_type",
            "data": {
                "version": "1.0",
                "type": "legacy.channel",
                "id": "ext-bad-1",
                "ts": 1796335304000,
                "seq": 105,
                "payload": {},
            },
        },
        {
            "name": "tunnel_bad_mtu",
            "data": {
                "version": "1.0",
                "type": "tunnel.frame",
                "id": "ext-bad-2",
                "ts": 1796335304100,
                "seq": 106,
                "payload": {"tunnel_id": "tun-bad", "kind": "open", "mtu": 128},
            },
        },
    ]

    return {
        "schema_version": "1.0",
        "provisioning": {
            "valid": valid_provisioning,
            "invalid": invalid_provisioning,
        },
        "extensions": {
            "valid": valid_extensions,
            "invalid": invalid_extensions,
        },
    }


def _pack_bbp_ble_frame(
    *,
    frame_type_code: int,
    end_of_stream: bool = False,
    encrypted: bool = False,
    offline_replay: bool = False,
    payload: bytes = b"",
) -> bytes:
    version_type = (0x1 << 4) | (frame_type_code & 0x0F)
    flags = (
        (0x01 if end_of_stream else 0)
        | (0x02 if encrypted else 0)
        | (0x04 if offline_replay else 0)
    )
    return struct.pack(">2sBB", b"BB", version_type, flags) + payload


def _seal_etm_encrypt(
    enc_key: bytes, mac_key: bytes, iv_12b: bytes, aad: bytes, plaintext: bytes
) -> bytes:
    """纯标准库 bb-ble-seal-v1 Encrypt-then-MAC（HMAC-SHA256-CTR + 16 字节标签）。"""
    ks = bytearray()
    block_idx = 0
    while len(ks) < len(plaintext):
        ks.extend(
            _hmac_sha256(
                enc_key, BBP_BLE_SEAL_STREAM_LABEL + iv_12b + struct.pack(">I", block_idx)
            )
        )
        block_idx += 1
    ct = bytes(a ^ b for a, b in zip(plaintext, ks[: len(plaintext)], strict=True))
    tag_input = (
        BBP_BLE_SEAL_TAG_LABEL
        + iv_12b
        + struct.pack(">I", len(aad))
        + aad
        + struct.pack(">I", len(ct))
        + ct
    )
    tag = _hmac_sha256(mac_key, tag_input)[:16]
    return ct + tag


def _build_bbp_ble_vectors() -> dict[str, Any]:
    """生成 BBP-BLE/1.0 纯自主蓝牙挂件与伴侣空口确定性向量。"""
    psk = bytes.fromhex("11" * 32)
    device_id = "bb-pendant-01"
    challenge = bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaabacadaeaf")
    nonce_8b = bytes.fromhex("0102030405060708")
    companion_nonce_8b = bytes.fromhex("1112131415161718")

    auth_key = _hkdf_sha256(psk, BBP_BLE_AUTH_SALT, BBP_BLE_AUTH_INFO, 32)
    proof = _hmac_sha256(auth_key, challenge + device_id.encode("utf-8") + nonce_8b)

    seal_info = (
        BBP_BLE_SEAL_INFO_PREFIX
        + challenge
        + nonce_8b
        + companion_nonce_8b
        + device_id.encode("utf-8")
    )
    seal_material = _hkdf_sha256(psk, BBP_BLE_SEAL_SALT, seal_info, 64)
    enc_key = seal_material[:32]
    mac_key = seal_material[32:]
    direction = 1  # 1=伴侣至设备，2=设备至伴侣
    seq = 7
    iv_12b = struct.pack(">IQ", direction, seq)
    plain_audio = b"botbod-lc3-frame-demo-payload-01"
    header_4b = _pack_bbp_ble_frame(
        frame_type_code=0x7,
        end_of_stream=True,
        encrypted=True,
        offline_replay=True,
        payload=b"",
    )
    aad = device_id.encode("utf-8") + b":" + header_4b
    ciphertext = _seal_etm_encrypt(enc_key, mac_key, iv_12b, aad, plain_audio)

    gesture_frame = _pack_bbp_ble_frame(frame_type_code=0x5, payload=bytes([0x05]))
    audio_plain_payload = struct.pack(">H", 3) + b"\xaa\xbb\xcc\xdd"
    audio_frame = _pack_bbp_ble_frame(
        frame_type_code=0x7,
        end_of_stream=True,
        offline_replay=True,
        payload=audio_plain_payload,
    )

    return {
        "schema_version": "1.0",
        "gatt": {
            "adv_prefix": "BotBod-",
            "service_uuid": BBP_BLE_SERVICE_UUID,
            "control_uuid": BBP_BLE_CONTROL_UUID,
            "data_uuid": BBP_BLE_DATA_UUID,
            "console_uuid": BBP_BLE_CONSOLE_UUID,
        },
        "auth_v1": {
            "psk_hex": psk.hex(),
            "device_id": device_id,
            "challenge_hex": challenge.hex(),
            "nonce_hex": nonce_8b.hex(),
            "auth_key_hex": auth_key.hex(),
            "proof_hex": proof.hex(),
        },
        "seal_v1": {
            "algorithm": "hmac-sha256-ctr-etm",
            "psk_hex": psk.hex(),
            "device_id": device_id,
            "challenge_hex": challenge.hex(),
            "device_nonce_hex": nonce_8b.hex(),
            "companion_nonce_hex": companion_nonce_8b.hex(),
            "direction": direction,
            "seq": seq,
            "iv_hex": iv_12b.hex(),
            "header_hex": header_4b.hex(),
            "plaintext_hex": plain_audio.hex(),
            "ciphertext_hex": ciphertext.hex(),
            "enc_key_hex": enc_key.hex(),
            "mac_key_hex": mac_key.hex(),
        },
        "frames": {
            "valid": [
                {
                    "name": "gesture_approval_approve",
                    "raw_hex": gesture_frame.hex(),
                    "decoded": {
                        "magic": "BB",
                        "version": 1,
                        "frame_type": "gesture",
                        "flags": {
                            "end_of_stream": False,
                            "encrypted": False,
                            "offline_replay": False,
                            "reserved_bits": 0,
                        },
                        "payload_len": 1,
                        "gesture": "approval_approve",
                    },
                },
                {
                    "name": "audio_chunk_offline_eos",
                    "raw_hex": audio_frame.hex(),
                    "decoded": {
                        "magic": "BB",
                        "version": 1,
                        "frame_type": "audio_chunk",
                        "flags": {
                            "end_of_stream": True,
                            "encrypted": False,
                            "offline_replay": True,
                            "reserved_bits": 0,
                        },
                        "payload_len": len(audio_plain_payload),
                        "seq": 3,
                    },
                },
            ],
            "invalid_hex": [
                {"name": "bad_magic", "raw_hex": (b"XX" + gesture_frame[2:]).hex()},
                {"name": "bad_version", "raw_hex": (b"BB\x25\x00\x05").hex()},
                {"name": "reserved_flags_set", "raw_hex": (b"BB\x15\x08\x05").hex()},
                {"name": "unknown_frame_type", "raw_hex": (b"BB\x1f\x00").hex()},
            ],
        },
    }


def _pack_bbp_audio_header(
    *,
    end_of_stream: bool,
    offline_replay: bool,
    codec_code: int,
    sample_rate_code: int,
    channels: int,
    frame_ms_code: int,
    payload_len: int,
    seq: int,
    timestamp_ms: int,
) -> bytes:
    version_flags = (0x1 << 4) | (0x01 if end_of_stream else 0) | (0x02 if offline_replay else 0)
    channel_frame = (channels << 4) | frame_ms_code
    return struct.pack(
        ">2sBBBBHII",
        b"BB",
        version_flags,
        codec_code,
        sample_rate_code,
        channel_frame,
        payload_len,
        seq,
        timestamp_ms,
    )


def _build_bbp_lite_vectors() -> dict[str, Any]:
    approval_req_id = "77777777-7777-4777-8777-777777777777"
    approval_inter_id = "88888888-8888-4888-8888-888888888888"
    nonce_tok = "bb_nonce_once_abcdef0123456789abcdef0123456789"

    valid_envelopes = [
        {
            "version": "1.0",
            "type": "device.manifest",
            "id": "env-001",
            "ts": 1796335200000,
            "seq": 0,
            "payload": {
                "node_id": "cat1-4g-badge-01",
                "model_id": "esp32-4g-cat1",
                "display_name": "随身蜂窝工牌",
                "firmware_version": "1.0.0",
                "active_bot_id": "coze",
                "audio": {"codecs": ["opus", "lc3"], "sample_rates": [16000], "frame_ms": 20},
                "screen": {"has_screen": True, "shape": "epd", "width": 200, "height": 200},
                "capabilities": {
                    "buttons": True,
                    "sensors": True,
                    "camera": False,
                    "offline_queue": True,
                },
                "guide": "# 随身蜂窝工牌\n支持离线按键录音与墨水屏卡片。",
            },
            "future_ext_hint": "ignored-by-v1",
        },
        {
            "version": "1.0",
            "type": "turn.start",
            "id": "env-002",
            "ts": 1796335201000,
            "seq": 1,
            "payload": {
                "turn_id": "turn-001",
                "bot_id": "grok-bot",
                "modality": "voice",
                "codec": "opus",
                "sample_rate": 16000,
                "offline_queued": False,
            },
        },
        {
            "version": "1.0",
            "type": "turn.audio",
            "id": "env-002a",
            "ts": 1796335201200,
            "seq": 2,
            "payload": {
                "turn_id": "turn-001",
                "seq": 0,
                "encoding": "opus",
                "data_b64": base64.b64encode(b"\x01\x02\x03\x04opus_frame").decode("ascii"),
            },
        },
        {
            "version": "1.0",
            "type": "turn.text",
            "id": "env-002b",
            "ts": 1796335201500,
            "seq": 3,
            "payload": {
                "turn_id": "turn-002",
                "text": "帮我查看今日天气与日程",
                "role": "user",
            },
        },
        {
            "version": "1.0",
            "type": "turn.end",
            "id": "env-003",
            "ts": 1796335202000,
            "seq": 4,
            "payload": {
                "turn_id": "turn-001",
                "reason": "button_released",
                "total_audio_frames": 25,
            },
        },
        {
            "version": "1.0",
            "type": "turn.cancel",
            "id": "env-003a",
            "ts": 1796335202050,
            "seq": 5,
            "payload": {
                "turn_id": "turn-002",
                "reason": "user_interrupt",
            },
        },
        {
            "version": "1.0",
            "type": "turn.ack",
            "id": "env-004",
            "ts": 1796335202100,
            "seq": 6,
            "payload": {
                "turn_id": "turn-001",
                "accepted": True,
                "task_id": "task-001",
                "state": "thinking",
                "bot_id": "grok-bot",
            },
        },
        {
            "version": "1.0",
            "type": "turn.delta",
            "id": "env-004a",
            "ts": 1796335202400,
            "seq": 7,
            "payload": {
                "turn_id": "turn-001",
                "text_delta": "今天下午三点有架构评审，",
                "final_chunk": False,
            },
        },
        {
            "version": "1.0",
            "type": "turn.done",
            "id": "env-004b",
            "ts": 1796335202800,
            "seq": 8,
            "payload": {
                "turn_id": "turn-001",
                "final_text": "今天下午三点有架构评审，会议室 B2。",
                "finish_reason": "completed",
            },
        },
        {
            "version": "1.0",
            "type": "bot.switch",
            "id": "env-005",
            "ts": 1796335203000,
            "seq": 9,
            "payload": {"direction": "request", "target_bot_id": "bytedance-xiaodou"},
        },
        {
            "version": "1.0",
            "type": "ui.card",
            "id": "env-006",
            "ts": 1796335204000,
            "seq": 10,
            "payload": {
                "card_id": "card-01",
                "title": "会议提醒",
                "body": "15 分钟后开始架构评审。",
                "urgency": "normal",
                "ttl_seconds": 120,
                "actions": [{"action_id": "ack", "label": "收到"}],
            },
        },
        {
            "version": "1.0",
            "type": "ui.state",
            "id": "env-006a",
            "ts": 1796335204500,
            "seq": 11,
            "payload": {
                "card_id": "card-01",
                "state": "interacted",
                "selected_action_id": "ack",
            },
        },
        {
            "version": "1.0",
            "type": "approval.request",
            "id": "env-007",
            "ts": 1796335205000,
            "seq": 12,
            "payload": {
                "approval_id": approval_req_id,
                "interaction_id": approval_inter_id,
                "nonce_token": nonce_tok,
                "bot_id": "grok-bot",
                "action": "send_message",
                "title": "确认发送消息",
                "summary": "向工作群发送今日进展通报",
                "risk_level": "medium",
                "ttl_seconds": 60,
                "expires_at_ms": 1796335265000,
                "options": ["确认放行", "拒绝执行"],
            },
        },
        {
            "version": "1.0",
            "type": "approval.decision",
            "id": "env-008",
            "ts": 1796335210000,
            "seq": 13,
            "payload": {
                "approval_id": approval_req_id,
                "interaction_id": approval_inter_id,
                "nonce_token": nonce_tok,
                "decision": "approve",
                "source": "physical_button",
                "decided_at_ms": 1796335210000,
            },
        },
        {
            "version": "1.0",
            "type": "device.invoke",
            "id": "env-009",
            "ts": 1796335211000,
            "seq": 14,
            "payload": {
                "invoke_id": "inv-bbp-01",
                "command": "device.led_blink",
                "params": {"color": "amber", "times": 2},
                "timeout_ms": 5000,
            },
        },
        {
            "version": "1.0",
            "type": "device.result",
            "id": "env-010",
            "ts": 1796335211200,
            "seq": 15,
            "payload": {"invoke_id": "inv-bbp-01", "ok": True, "payload": {"done": True}},
        },
    ]

    opus_16k_hdr = _pack_bbp_audio_header(
        end_of_stream=False,
        offline_replay=False,
        codec_code=0x01,
        sample_rate_code=0x01,
        channels=1,
        frame_ms_code=0x02,
        payload_len=80,
        seq=0,
        timestamp_ms=0,
    )
    lc3_24k_replay_end_hdr = _pack_bbp_audio_header(
        end_of_stream=True,
        offline_replay=True,
        codec_code=0x02,
        sample_rate_code=0x02,
        channels=1,
        frame_ms_code=0x01,
        payload_len=60,
        seq=12,
        timestamp_ms=120,
    )

    # 注意 valid_envelopes 下标调整后，确保 short_nonce_token 仍引用 approval.decision 样本
    approval_decision_env = next(
        item for item in valid_envelopes if item["type"] == "approval.decision"
    )
    return {
        "schema_version": "1.0",
        "valid_envelopes": valid_envelopes,
        "invalid_envelopes": [
            {
                "name": "bad_version",
                "data": {**valid_envelopes[1], "version": "2.0"},
            },
            {
                "name": "missing_turn_id",
                "data": {
                    "version": "1.0",
                    "type": "turn.text",
                    "id": "env-bad-1",
                    "ts": 1796335200000,
                    "seq": 10,
                    "payload": {"text": "missing turn_id", "role": "user"},
                },
            },
            {
                "name": "short_nonce_token",
                "data": {
                    **approval_decision_env,
                    "payload": {**approval_decision_env["payload"], "nonce_token": "too_short"},
                },
            },
        ],
        "guide_utf8_cjk_oversize": {
            **valid_envelopes[0],
            "payload": {**valid_envelopes[0]["payload"], "guide": "中" * 1400},
        },
        "approval_security_negatives": {
            "expired_decision": {
                "expires_at_ms": 1796335265000,
                "decided_at_ms": 1796335265001,
                "expected_final": "deny",
                "expected_fail_closed": True,
            },
            "replayed_nonce": {
                "nonce_token": nonce_tok,
                "second_use_expected_final": "deny",
                "expected_fail_closed": True,
            },
        },
        "audio_frame_headers": {
            "valid": [
                {
                    "name": "opus_16k_mono_20ms",
                    "header_hex": opus_16k_hdr.hex(),
                    "decoded": {
                        "magic": "BB",
                        "version": 1,
                        "flags": {
                            "end_of_stream": False,
                            "offline_replay": False,
                            "reserved_bits": 0,
                        },
                        "codec": "opus",
                        "sample_rate_hz": 16000,
                        "channels": 1,
                        "frame_ms": 20,
                        "payload_len": 80,
                        "seq": 0,
                        "timestamp_ms": 0,
                    },
                },
                {
                    "name": "lc3_24k_mono_10ms_offline_eos",
                    "header_hex": lc3_24k_replay_end_hdr.hex(),
                    "decoded": {
                        "magic": "BB",
                        "version": 1,
                        "flags": {
                            "end_of_stream": True,
                            "offline_replay": True,
                            "reserved_bits": 0,
                        },
                        "codec": "lc3",
                        "sample_rate_hz": 24000,
                        "channels": 1,
                        "frame_ms": 10,
                        "payload_len": 60,
                        "seq": 12,
                        "timestamp_ms": 120,
                    },
                },
            ],
            "invalid_headers_hex": [
                {
                    "name": "bad_magic",
                    "header_hex": (b"XX" + opus_16k_hdr[2:]).hex(),
                },
                {
                    "name": "reserved_codec",
                    "header_hex": _pack_bbp_audio_header(
                        end_of_stream=False,
                        offline_replay=False,
                        codec_code=0x09,
                        sample_rate_code=0x01,
                        channels=1,
                        frame_ms_code=0x02,
                        payload_len=80,
                        seq=0,
                        timestamp_ms=0,
                    ).hex(),
                },
                {
                    "name": "nonzero_reserved_flags",
                    "header_hex": (opus_16k_hdr[:2] + b"\x18" + opus_16k_hdr[3:]).hex(),
                },
                {
                    "name": "oversize_payload_len",
                    "header_hex": _pack_bbp_audio_header(
                        end_of_stream=False,
                        offline_replay=False,
                        codec_code=0x01,
                        sample_rate_code=0x01,
                        channels=1,
                        frame_ms_code=0x02,
                        payload_len=16385,
                        seq=0,
                        timestamp_ms=0,
                    ).hex(),
                },
            ],
        },
    }


def _build_adapter_abi_vectors() -> dict[str, Any]:
    manifests = []
    for bot_id, name, maturity, rt_voice in [
        ("grok-bot", "xAI Grok Bot", "native", False),
        ("local-companion", "本地伴侣守护桥（Unix 套接字）", "companion-sdk", False),
        ("openai-dots", "OpenAI Dots", "bridge-hybrid", False),
        ("coze", "字节扣子（Coze）", "native", True),
        ("lab-proto", "实验室原型", "experimental", False),
    ]:
        manifests.append(
            {
                "schema_version": "1.0",
                "id": bot_id,
                "display_name": name,
                "version": "0.1.0",
                "maturity": maturity,
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": rt_voice,
                    "outbound_mcp": True,
                    "approval_native": True,
                },
            }
        )

    return {
        "schema_version": "1.0",
        "valid_manifests": manifests,
        "invalid_manifests": [
            {"name": "bad_maturity", "data": {**manifests[0], "maturity": "beta"}},
            {"name": "uppercase_id", "data": {**manifests[0], "id": "GrokBot"}},
        ],
        "interface_cases": {
            "health_status": {
                "healthy": True,
                "status": "ok",
                "latency_ms": 12.5,
                "detail": "ready",
            },
            "turn_context": {
                "turn_id": "turn-abi-01",
                "node_id": "esp32-desk-01",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "modality": "text",
                "text": "帮我总结今日日程",
                "user_intent_summary": "查询只读日程摘要",
            },
            "dispatch_ack": {
                "accepted": True,
                "task_id": "task-abi-01",
                "status": "queued",
                "accepted_at_ms": 1796335200100,
            },
            "cancel_ack": {
                "task_id": "task-abi-01",
                "cancelled": True,
                "final_state": "cancelled",
            },
            "approval_decision": {
                "approval_id": "99999999-9999-4999-8999-999999999999",
                "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "decision": "approve",
                "nonce_token": "nonce_abi_0123456789abcdef0123456789abcdef",
                "source": "physical_button",
            },
            "approval_ack": {
                "accepted": True,
                "approval_id": "99999999-9999-4999-8999-999999999999",
            },
            "voice_session": {
                "session_id": "vs-01",
                "node_id": "esp32-desk-01",
                "sample_rate": 24000,
                "channels": 1,
                "frame_samples": 960,
                "codec": "pcm16le",
            },
            "voice_stream_handle": {
                "stream_id": "vstream-01",
                "session_id": "vs-01",
                "active": True,
                "codec": "pcm16le",
                "sample_rate": 24000,
            },
        },
        "error_codes": [
            "AUTH_INVALID",
            "AUTH_EXPIRED",
            "PERMISSION_DENIED",
            "RATE_LIMITED",
            "UPSTREAM_TIMEOUT",
            "UPSTREAM_UNAVAILABLE",
            "INVALID_TURN_CONTEXT",
            "TASK_NOT_FOUND",
            "APPROVAL_EXPIRED",
            "UNSUPPORTED_CAPABILITY",
            "BRIDGE_DISCONNECTED",
            "PROTOCOL_ERROR",
            "INTERNAL_ERROR",
        ],
        "valid_events": [
            {
                "event_type": "agent_status",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335200200,
                "payload": {"state": "thinking", "detail": "正在整理日程"},
            },
            {
                "event_type": "text_delta",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335200400,
                "payload": {"text": "今日共有两场关键会议。", "final": False},
            },
            {
                "event_type": "assistant_card",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335200600,
                "payload": {
                    "card_id": "card-abi-01",
                    "title": "今日日程",
                    "body": "15:00 架构评审；17:00 安全复核。",
                },
            },
            {
                "event_type": "approval_prompt",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335200800,
                "payload": {
                    "approval_id": "99999999-9999-4999-8999-999999999999",
                    "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "title": "确认发送日报",
                    "summary": "向团队发送今日工作摘要邮件",
                    "risk_level": "high",
                },
            },
            {
                "event_type": "tts_audio",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335201000,
                "payload": {
                    "mime_type": "audio/opus",
                    "chunk_b64": base64.b64encode(b"OpusHeadDemoChunk").decode("ascii"),
                    "final": True,
                },
            },
            {
                "event_type": "device_invoke",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335201200,
                "payload": {
                    "invoke_id": "inv-abi-01",
                    "command": "device.led_blink",
                    "params": {"color": "blue"},
                },
            },
            {
                "event_type": "task_done",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "task_id": "task-abi-01",
                "node_id": "esp32-desk-01",
                "ts_ms": 1796335201500,
                "payload": {
                    "final_state": "completed",
                    "summary_text": "已为您播报今日日程。",
                },
            },
            {
                "event_type": "task_error",
                "bot_id": "grok-bot",
                "session_id": "sess-01",
                "ts_ms": 1796335205000,
                "payload": {
                    "code": "UPSTREAM_TIMEOUT",
                    "message": "云端响应超时",
                    "retryable": True,
                    "retry_after_ms": 1500,
                    "upstream_status": 504,
                },
            },
        ],
    }


def _build_mcp_physical_vectors() -> dict[str, Any]:
    sample_audit = hashlib.sha256(b"mcp-audit-row-sample").hexdigest()
    sample_img = base64.b64encode(b"\xff\xd8\xff\xe0BOTBOD_IMG").decode("ascii")
    sample_img_sha = hashlib.sha256(b"\xff\xd8\xff\xe0BOTBOD_IMG").hexdigest()

    return {
        "schema_version": "1.0",
        "valid_tool_cases": [
            {
                "tool": "botbod_list_devices",
                "input": {"include_offline": False, "include_guide": True},
                "output": {
                    "devices": [
                        {
                            "node_id": "esp32-desk-01",
                            "display_name": "桌面小鸭一号",
                            "model_id": "esp32s3-round-lcd",
                            "online": True,
                            "battery_pct": 88,
                            "screen": {
                                "has_screen": True,
                                "shape": "round",
                                "width": 240,
                                "height": 240,
                            },
                            "sensors": ["temperature_c", "ambient_lux"],
                            "has_camera": True,
                            "dnd_active": False,
                            "guide_summary": "圆屏桌面终端，支持触控与拍照灯提示。",
                        }
                    ]
                },
            },
            {
                "tool": "botbod_speak",
                "input": {
                    "node_id": "esp32-desk-01",
                    "text": "您好，评审将于十分钟后开始。",
                    "urgency": "normal",
                    "volume_pct": 60,
                },
                "output": {
                    "delivered": True,
                    "node_id": "esp32-desk-01",
                    "applied_volume_pct": 60,
                    "duration_ms_est": 2400,
                    "audit_entry_hash": sample_audit,
                },
            },
            {
                "tool": "botbod_show_card",
                "input": {
                    "node_id": "esp32-desk-01",
                    "title": "部署提醒",
                    "body": "镜像构建完成，是否立即发布？",
                    "urgency": "normal",
                    "ttl_seconds": 90,
                },
                "output": {
                    "displayed": True,
                    "card_id": "card-mcp-01",
                    "truncated": False,
                    "node_id": "esp32-desk-01",
                    "audit_entry_hash": sample_audit,
                },
            },
            {
                "tool": "botbod_ask_approval",
                "input": {
                    "node_id": "esp32-desk-01",
                    "action": "deploy_prod",
                    "title": "确认发布生产环境",
                    "summary": "即将更新服务版本至 v0.1.0",
                    "risk_level": "critical",
                    "timeout_seconds": 60,
                },
                "output": {
                    "approved": False,
                    "decision": "timeout",
                    "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                    "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                    "source": "timeout_fail_closed",
                    "fail_closed": True,
                    "audit_entry_hash": sample_audit,
                },
            },
            {
                "tool": "botbod_capture_snapshot",
                "input": {
                    "node_id": "esp32-desk-01",
                    "reason": "用户请求识别桌面元器件",
                    "max_width": 640,
                    "require_fresh_confirm": True,
                },
                "output": {
                    "captured": True,
                    "mime_type": "image/jpeg",
                    "image_base64": sample_img,
                    "byte_length": len(b"\xff\xd8\xff\xe0BOTBOD_IMG"),
                    "image_sha256": sample_img_sha,
                    "led_indicator_lit": True,
                    "audit_entry_hash": sample_audit,
                },
            },
            {
                "tool": "botbod_read_sensors",
                "input": {"node_id": "esp32-desk-01", "sensor_names": ["temperature_c"]},
                "output": {
                    "node_id": "esp32-desk-01",
                    "captured_at_ms": 1796335209000,
                    "readings": {
                        "temperature_c": {"value": 24.6, "unit": "C", "status": "ok"},
                    },
                    "audit_entry_hash": sample_audit,
                },
            },
        ],
        "valid_approval_outputs": [
            {
                "approved": True,
                "decision": "approve",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "physical_button",
                "fail_closed": False,
                "audit_entry_hash": sample_audit,
            },
            {
                "approved": False,
                "decision": "cancelled",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "touch_screen",
                "fail_closed": False,
                "audit_entry_hash": sample_audit,
            },
        ],
        "negative_cases": {
            "botbod_speak_with_open_mic": {
                "node_id": "esp32-desk-01",
                "text": "尝试违规开麦",
                "open_mic": True,
            },
            "botbod_capture_without_led": {
                "captured": True,
                "mime_type": "image/jpeg",
                "image_base64": sample_img,
                "byte_length": len(b"\xff\xd8\xff\xe0BOTBOD_IMG"),
                "image_sha256": sample_img_sha,
                "led_indicator_lit": False,
                "audit_entry_hash": sample_audit,
            },
            "botbod_ask_approval_contradictory_fail_closed": {
                "approved": True,
                "decision": "approve",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "timeout_fail_closed",
                "fail_closed": True,
                "audit_entry_hash": sample_audit,
            },
            "botbod_ask_approval_false_with_approve_decision": {
                "approved": False,
                "decision": "approve",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "timeout_fail_closed",
                "fail_closed": True,
                "audit_entry_hash": sample_audit,
            },
            "botbod_ask_approval_timeout_without_fail_closed": {
                "approved": False,
                "decision": "timeout",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "timeout_fail_closed",
                "fail_closed": False,
                "audit_entry_hash": sample_audit,
            },
            "botbod_ask_approval_approve_with_timeout_source": {
                "approved": True,
                "decision": "approve",
                "approval_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "interaction_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "source": "timeout_fail_closed",
                "fail_closed": False,
                "audit_entry_hash": sample_audit,
            },
            "dnd_rejected_error": {
                "code": "DND_ACTIVE",
                "message": "终端处于免打扰时段，已拦截非紧急播报",
                "fail_closed": True,
                "retryable": False,
                "node_id": "esp32-desk-01",
            },
            "sensor_unsupported_error": {
                "code": "SENSOR_UNSUPPORTED",
                "message": "请求的传感器未在 device.guide 中声明",
                "fail_closed": True,
                "retryable": False,
                "node_id": "esp32-desk-01",
            },
        },
    }


def _mask_secrets(text: str) -> str:
    masked = text
    for pattern in _SECRET_PATTERNS:
        masked = pattern.sub(lambda m: (m.group(1) + "***") if m.lastindex else "***", masked)
    return masked


def _summarize_params(command: str, params: dict[str, Any]) -> dict[str, Any]:
    """生成与上游 ledger.py file.write 兼容且覆盖通用 data_b64 的脱敏参数摘要。"""
    del command
    summary: dict[str, Any] = {}
    for key, value in params.items():
        if key == "data_b64" and isinstance(value, str):
            try:
                raw = base64.b64decode(value, validate=True)
                summary["data_len"] = len(raw)
                summary["data_sha256"] = hashlib.sha256(raw).hexdigest()
            except Exception:
                summary["data_len"] = len(value)
                summary["data_sha256"] = hashlib.sha256(value.encode("utf-8")).hexdigest()
        elif isinstance(value, str):
            summary[key] = _mask_secrets(value)
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
        else:
            summary[key] = _mask_secrets(str(value))
    return summary


def _canonical_row(row_without_hash: dict[str, Any]) -> str:
    return json.dumps(row_without_hash, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _row_hash(prev_hash: str, row_without_hash: dict[str, Any]) -> str:
    payload = (prev_hash + _canonical_row(row_without_hash)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _build_audit_ledger_vectors() -> dict[str, Any]:
    raw_entries = [
        {
            "ts": "2026-12-03T22:00:00+00:00",
            "command": "botbod_speak",
            "params": {"node_id": "esp32-desk-01", "text": "您好", "auth": "Bearer bbdt_secret_01"},
            "layer1": "allow",
            "layer2": "allow",
            "final": "allow",
            "reason": "策略与作用域均放行",
        },
        {
            "ts": "2026-12-03T22:00:05+00:00",
            "command": "file.write",
            "params": {
                "path": "/var/lib/botbod/card.txt",
                "data_b64": base64.b64encode(b"botbod-card-payload").decode("ascii"),
            },
            "layer1": "confirm",
            "layer2": "allow",
            "final": "confirm",
            "reason": "写文件需确认且载体已脱敏摘要",
        },
        {
            "ts": "2026-12-03T22:00:10+00:00",
            "command": "botbod_ask_approval",
            "params": {"action": "send_email", "header": "api_key=demo_key_9988"},
            "layer1": "confirm",
            "layer2": "allow",
            "final": "allow",
            "reason": "用户实体按键确认放行",
        },
        {
            "ts": "2026-12-03T22:00:20+00:00",
            "command": "botbod_capture_snapshot",
            "params": {
                "node_id": "esp32-desk-01",
                "led_indicator_lit": True,
                "data_b64": base64.b64encode(b"\xff\xd8\xff\xe0SNAPSHOT_BYTES").decode("ascii"),
            },
            "layer1": "allow",
            "layer2": "not_evaluated",
            "final": "allow",
            "reason": "本地相机已授权且指示灯点亮（通用 data_b64 已脱敏）",
        },
    ]

    rows: list[dict[str, Any]] = []
    prev_hash = GENESIS_HASH
    for item in raw_entries:
        row_no_hash = {
            "ts": item["ts"],
            "command": item["command"],
            "params_summary": _summarize_params(item["command"], item["params"]),
            "layer1": item["layer1"],
            "layer2": item["layer2"],
            "final": item["final"],
            "reason": item["reason"],
            "prev_hash": prev_hash,
        }
        digest = _row_hash(prev_hash, row_no_hash)
        row = {**row_no_hash, "hash": digest}
        rows.append(row)
        prev_hash = digest

    # 反例 1：篡改第 2 行 reason 末尾字符（期望第 2 行 hash mismatch）
    tampered_row_rows = [dict(r) for r in rows]
    tampered_row_rows[1]["reason"] = tampered_row_rows[1]["reason"] + "!"

    # 反例 2：删除第 2 行造成第 3 行 prev_hash 断链（期望第 2 行 prev_hash mismatch）
    deleted_row_rows = [dict(rows[0]), dict(rows[2]), dict(rows[3])]

    return {
        "schema_version": "1.0",
        "genesis_hash": GENESIS_HASH,
        "valid_chain": rows,
        "tamper_cases": {
            "modified_second_row": {
                "rows": tampered_row_rows,
                "expected_fail_line": 2,
                "expected_reason": "hash_mismatch",
            },
            "deleted_second_row": {
                "rows": deleted_row_rows,
                "expected_fail_line": 2,
                "expected_reason": "prev_hash_mismatch",
            },
        },
    }


def generate_all() -> dict[str, dict[str, Any]]:
    """现场实时计算全部 6 组纯自主确定性测试向量。"""
    return {
        "bbp_lite_primitives.json": _build_bbp_lite_vectors(),
        "bbp_lite_extensions.json": _build_bbp_lite_extensions_vectors(),
        "bbp_ble_frames.json": _build_bbp_ble_vectors(),
        "adapter_abi_cases.json": _build_adapter_abi_vectors(),
        "mcp_physical_cases.json": _build_mcp_physical_vectors(),
        "audit_ledger_chain.json": _build_audit_ledger_vectors(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BotBod 确定性测试向量生成与自检工具")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="重新运算并写入 vectors/ 目录")
    mode.add_argument("--check", action="store_true", help="只读比对磁盘向量是否与实时计算一致")
    args = parser.parse_args(argv)

    computed = generate_all()
    VECTORS_DIR.mkdir(parents=True, exist_ok=True)

    if args.write:
        for filename, payload in computed.items():
            target = VECTORS_DIR / filename
            target.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            print(f"已生成向量文件: {target}")
        return 0

    mismatches: list[str] = []
    for filename, expected_payload in computed.items():
        target = VECTORS_DIR / filename
        if not target.is_file():
            mismatches.append(f"缺失向量文件: {target}")
            continue
        actual_payload = json.loads(target.read_text(encoding="utf-8"))
        if actual_payload != expected_payload:
            mismatches.append(f"向量内容不一致: {target}")

    if mismatches:
        for msg in mismatches:
            print(f"失败: {msg}", file=sys.stderr)
        return 1

    print(f"通过: 全部 {len(computed)} 组确定性测试向量与实时计算 100% 一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
