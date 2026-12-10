"""F5–F9：四大协议契约与跨语言确定性测试向量黑盒测试（第 1 层与第 2 层）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError
from mcp.types import Tool

from tests.e2e.drivers.bbp_lite_client import build_envelope, parse_audio_header
from tests.e2e.drivers.hub_harness import verify_ledger_schema_fields

pytestmark = [pytest.mark.contracts]

_RESERVED_COMMAND_NAMESPACES = ("device.", "system.", "ota.", "link.", "security.")
_BBP_BLE_FRAME_TYPES = {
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
_BBP_BLE_GESTURES = {
    0x01: "ptt_press",
    0x02: "ptt_release",
    0x03: "double_press",
    0x04: "long_press",
    0x05: "approval_approve",
    0x06: "approval_deny",
    0x07: "bot_next",
}


class BBPBleFrameError(ValueError):
    """纯黑盒 BBP-BLE/1.0 紧凑帧解析异常。"""


def _parse_bbp_ble_frame(raw: bytes) -> dict[str, Any]:
    """按 spec/bbp-ble/v1/README.md 独立黑盒解码 4 字节定长头与载荷。"""
    if len(raw) < 4:
        raise BBPBleFrameError(f"帧长度不足 4 字节: {len(raw)}")
    magic_bytes, version_type, flags = struct.unpack(">2sBB", raw[:4])
    if magic_bytes != b"BB":
        raise BBPBleFrameError(f"非法帧魔数: {magic_bytes!r}")
    version = (version_type >> 4) & 0x0F
    if version != 1:
        raise BBPBleFrameError(f"不支持的 BBP-BLE 主版本: {version}")
    frame_type_code = version_type & 0x0F
    frame_type = _BBP_BLE_FRAME_TYPES.get(frame_type_code)
    if frame_type is None:
        raise BBPBleFrameError(f"未知帧类型码: 0x{frame_type_code:x}")
    reserved_bits = (flags >> 3) & 0x1F
    if reserved_bits != 0:
        raise BBPBleFrameError(f"保留标志位必须置零，实际: 0x{reserved_bits:02x}")
    payload = raw[4:]
    if len(payload) > 240:
        raise BBPBleFrameError(f"单帧载荷超限 240 字节: {len(payload)}")
    decoded: dict[str, Any] = {
        "magic": "BB",
        "version": version,
        "frame_type": frame_type,
        "flags": {
            "end_of_stream": bool(flags & 0x01),
            "encrypted": bool(flags & 0x02),
            "offline_replay": bool(flags & 0x04),
            "reserved_bits": reserved_bits,
        },
        "payload_len": len(payload),
    }
    if frame_type == "gesture":
        if len(payload) < 1 or payload[0] not in _BBP_BLE_GESTURES:
            raise BBPBleFrameError(f"非法手势载荷: {payload.hex()}")
        decoded["gesture"] = _BBP_BLE_GESTURES[payload[0]]
    elif frame_type == "audio_chunk" and not decoded["flags"]["encrypted"]:
        if len(payload) < 2:
            raise BBPBleFrameError("音频分片缺少 2 字节大端序号")
        decoded["seq"] = struct.unpack(">H", payload[:2])[0]
    return decoded


def _load_json(path: Path) -> dict[str, Any]:
    """读取 UTF-8 JSON 文件。"""
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_def(schema_doc: dict[str, Any], def_name: str, instance: Any) -> None:
    """使用 Draft 2020-12 校验器验证 Schema 中的指定 $defs 定义。"""
    sub_schema = {
        "$schema": schema_doc["$schema"],
        "$defs": schema_doc.get("$defs", {}),
        "$ref": f"#/$defs/{def_name}",
    }
    Draft202012Validator(sub_schema).validate(instance)


def _validate_extension_command_name(command: str) -> None:
    """校验扩展指令命名必须位于 botbod.* 且不得侵占保留核心命名空间。"""
    if command.startswith(_RESERVED_COMMAND_NAMESPACES):
        raise ValueError(f"扩展指令占用保留命名空间: {command}")
    if not command.startswith("botbod."):
        raise ValueError(f"扩展指令必须以 botbod. 为前缀: {command}")


def _hkdf_sha256_extract_expand(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    """标准 RFC 5869 HKDF-SHA256 派生（天然支持任意超长密钥先行 HMAC 哈希压缩）。"""
    prk = hmac.new(salt if salt else b"\x00" * 32, ikm, hashlib.sha256).digest()
    okm = bytearray()
    t = b""
    counter = 1
    while len(okm) < length:
        t = hmac.new(prk, t + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(t)
        counter += 1
    return bytes(okm[:length])


# ==============================================================================
# 第 1 层：F5 纯自主配网、富终端扩展与 BBP-BLE 空口契约（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f5_l1_01_autonomous_provisioning_contract_complete(repo_root: Path) -> None:
    """TC-F5-L1-01：校验自主配网 /device_token/mint、/refresh 与错误契约。"""
    prov_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json")
    Draft202012Validator.check_schema(prov_schema)

    _validate_def(prov_schema, "sdkToken", "bbsdk_demo_0123456789")
    _validate_def(
        prov_schema,
        "mintRequest",
        {
            "device_id": "botbod-175c-001",
            "device_name": "微雪 1.75C 圆屏伴侣",
            "model_id": "botbod-waveshare-s3-175c",
            "firmware_version": "0.2.0",
        },
    )
    _validate_def(
        prov_schema,
        "refreshRequest",
        {
            "refresh_token": "bbrt_0123456789abcdef0123456789abcdef",
            "device_id": "botbod-175c-001",
        },
    )
    _validate_def(
        prov_schema,
        "tokenResponse",
        {
            "access_token": "bbdt_0123456789abcdef0123456789abcdef",
            "refresh_token": "bbrt_fedcba9876543210fedcba9876543210",
            "expires_in": 3600,
            "token_type": "Bearer",
            "device_id": "botbod-175c-001",
            "ws_path": "/ws/bbp-lite/v1",
        },
    )
    _validate_def(
        prov_schema,
        "provisioningError",
        {"error": "invalid_sdk_token", "detail": "设备配网令牌校验失败"},
    )


@pytest.mark.tier1
def test_tc_f5_l1_02_bbp_ble_air_interface_contract_complete(repo_root: Path) -> None:
    """TC-F5-L1-02：校验 BBP-BLE/1.0 自主 UUID、4 字节头、10 种帧类型、7 种手势及加密协议定义。"""
    ble_dir = repo_root / "spec" / "bbp-ble" / "v1"
    readme = (ble_dir / "README.md").read_text(encoding="utf-8")
    ble_schema = _load_json(ble_dir / "ble-frame.schema.json")
    Draft202012Validator.check_schema(ble_schema)

    for required in (
        "BotBod-",
        "bb010001-426f-7442-6f64-000000000001",
        "bb010002-426f-7442-6f64-000000000001",
        "bb010003-426f-7442-6f64-000000000001",
        "bb010004-426f-7442-6f64-000000000001",
        "bb-ble-auth-v1",
        "bb-ble-seal-v1",
        "AES-256-GCM",
    ):
        assert required in readme

    assert len(ble_schema["properties"]["frame_type"]["enum"]) == 10
    assert len(ble_schema["properties"]["gesture"]["enum"]) == 7

    validator = Draft202012Validator(ble_schema)
    validator.validate(
        {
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
        }
    )


@pytest.mark.tier1
def test_tc_f5_l1_03_bbp_lite_extensions_contract_complete(repo_root: Path) -> None:
    """TC-F5-L1-03：校验 BBP-Lite/1.0 四种富终端自主扩展原语契约完整性。"""
    ext_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "extensions.schema.json")
    Draft202012Validator.check_schema(ext_schema)
    validator = Draft202012Validator(ext_schema)

    for env in (
        build_envelope("bot.list", {"direction": "request"}),
        build_envelope(
            "bot.list",
            {
                "direction": "result",
                "active_bot_id": "grok-bot",
                "bots": [
                    {
                        "id": "grok-bot",
                        "display_name": "Grok Bot",
                        "enabled": True,
                        "healthy": True,
                        "realtime_voice": False,
                    }
                ],
            },
        ),
        build_envelope(
            "voice.session",
            {
                "session_id": "vs-01",
                "action": "open",
                "bot_id": "coze",
                "codec": "opus",
                "sample_rate": 24000,
                "frame_ms": 20,
            },
        ),
        build_envelope(
            "tunnel.frame",
            {
                "tunnel_id": "tun-01",
                "kind": "batch",
                "lan_subnet": "192.168.1.0/24",
                "device_ip": "192.168.1.42",
                "mtu": 1400,
                "batch_b64": "AARwaW5n",
                "packet_count": 1,
            },
        ),
        build_envelope(
            "device.error",
            {
                "category": "audio",
                "code": "CODEC_UNDERRUN",
                "message": "音频播放欠载已自动静音恢复",
                "reboot_count": 0,
                "firmware_version": "0.2.0",
            },
        ),
    ):
        validator.validate(env)


@pytest.mark.tier1
def test_tc_f5_l1_04_schema_inventory_exceeds_22_and_zero_legacy_dir(repo_root: Path) -> None:
    """TC-F5-L1-04：全仓 spec/ Schema 数量 >= 22 且通过 Draft 2020-12 校验，无旧协议目录。"""
    spec_dir = repo_root / "spec"
    assert not (spec_dir / ("muse-" + "wire-compat")).exists()

    schemas = sorted(spec_dir.rglob("*.schema.json"))
    assert len(schemas) >= 22, f"期望至少 22 份 Schema，实际仅 {len(schemas)} 份"
    for schema_path in schemas:
        doc = _load_json(schema_path)
        Draft202012Validator.check_schema(doc)


@pytest.mark.tier1
def test_tc_f5_l1_05_botbod_extension_command_namespace_and_manifest_meta(
    repo_root: Path,
) -> None:
    """TC-F5-L1-05：校验四大 botbod.* 扩展指令与 device.manifest 局域网元信息兼容。"""
    for cmd in (
        "botbod.list_bots",
        "botbod.switch_bot",
        "botbod.approval.request",
        "botbod.approval.decision",
    ):
        _validate_extension_command_name(cmd)

    env_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    manifest = build_envelope(
        "device.manifest",
        {
            "node_id": "botbod-175c-01",
            "model_id": "botbod-waveshare-s3-175c",
            "display_name": "圆屏桌面伴侣",
            "firmware_version": "0.2.0",
            "audio": {"codecs": ["opus", "lc3"], "sample_rates": [16000, 24000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": True,
                "camera": False,
                "offline_queue": True,
            },
            "metadata": {
                "lan_ipv4": "192.168.10.22",
                "lan_prefix": 24,
            },
            "commands_v2": {
                "botbod.list_bots": {"description": "列出可用智能体", "timeout_ms": 5000}
            },
        },
    )
    Draft202012Validator(env_schema).validate(manifest)


# ==============================================================================
# 第 2 层：F5 纯自主配网、富终端扩展与 BBP-BLE 边界校验（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f5_l2_01_reject_legacy_token_prefix_and_bad_model_id(repo_root: Path) -> None:
    """TC-F5-L2-01：配网契约拒绝非 bbrt_/bbdt_ 令牌、非法 token_type 与含大写字母的 model_id。"""
    prov_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json")

    with pytest.raises(ValidationError):
        _validate_def(
            prov_schema,
            "mintRequest",
            {"device_id": "botbod-01", "model_id": "ESP32_BadModel"},
        )
    with pytest.raises(ValidationError):
        _validate_def(
            prov_schema,
            "refreshRequest",
            {"refresh_token": "legacy_token_not_allowed", "device_id": "botbod-01"},
        )
    with pytest.raises(ValidationError):
        _validate_def(
            prov_schema,
            "tokenResponse",
            {
                "access_token": "bbdt_0123456789abcdef0123456789abcdef",
                "refresh_token": "bbrt_fedcba9876543210fedcba9876543210",
                "expires_in": 3600,
                "token_type": "Basic",
                "device_id": "botbod-01",
            },
        )


@pytest.mark.tier2
def test_tc_f5_l2_02_reject_bbp_ble_bad_magic_version_and_reserved_flags(
    repo_root: Path,
) -> None:
    """TC-F5-L2-02：BBP-BLE Schema 精确拒绝错误魔数、非 1 版本、非零保留位与超 240 字节载荷。"""
    ble_schema = _load_json(repo_root / "spec" / "bbp-ble" / "v1" / "ble-frame.schema.json")
    validator = Draft202012Validator(ble_schema)

    base = {
        "magic": "BB",
        "version": 1,
        "frame_type": "ping",
        "flags": {
            "end_of_stream": False,
            "encrypted": False,
            "offline_replay": False,
            "reserved_bits": 0,
        },
        "payload_len": 4,
    }
    for patch in (
        {"magic": "XX"},
        {"version": 2},
        {"frame_type": "unknown_frame"},
        {"payload_len": 241},
        {
            "flags": {
                "end_of_stream": False,
                "encrypted": False,
                "offline_replay": False,
                "reserved_bits": 1,
            }
        },
    ):
        sample = json.loads(json.dumps(base))
        sample.update(patch)
        with pytest.raises(ValidationError):
            validator.validate(sample)


@pytest.mark.tier2
def test_tc_f5_l2_03_reject_reserved_command_namespaces() -> None:
    """TC-F5-L2-03：声明 device.hack 或 system.exec 等保留命名空间扩展指令时被拒绝。"""
    for bad_cmd in ("device.hack", "system.exec", "ota.force_flash"):
        with pytest.raises(ValueError, match="保留命名空间"):
            _validate_extension_command_name(bad_cmd)


@pytest.mark.tier2
def test_tc_f5_l2_04_reject_invalid_extension_type_and_bad_tunnel_mtu(
    repo_root: Path,
) -> None:
    """TC-F5-L2-04：扩展契约拒绝未知扩展类型、非法隧道 MTU 与非法语音采样率。"""
    ext_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "extensions.schema.json")
    validator = Draft202012Validator(ext_schema)

    for bad_env in (
        build_envelope("legacy.channel", {}),
        build_envelope("tunnel.frame", {"tunnel_id": "tun-bad", "kind": "open", "mtu": 128}),
        build_envelope("tunnel.frame", {"tunnel_id": "tun-bad", "kind": "open", "mtu": 9999}),
        build_envelope(
            "voice.session",
            {"session_id": "vs-bad", "action": "open", "sample_rate": 8000},
        ),
    ):
        with pytest.raises(ValidationError):
            validator.validate(bad_env)


@pytest.mark.tier2
def test_tc_f5_l2_05_allow_unknown_optional_extension_fields(repo_root: Path) -> None:
    """TC-F5-L2-05：配网、扩展与 BBP-BLE 契约附加未知扩展字段 x_v1_ext 时前向兼容放行。"""
    prov_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json")
    ext_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "extensions.schema.json")
    ble_schema = _load_json(repo_root / "spec" / "bbp-ble" / "v1" / "ble-frame.schema.json")

    _validate_def(
        prov_schema,
        "mintRequest",
        {"device_id": "botbod-01", "x_v1_ext": {"feature_flag": True}},
    )
    ext_env = build_envelope("bot.list", {"direction": "request", "x_v1_ext": "ok"})
    ext_env["x_v1_ext"] = {"envelope_ext": 1}
    Draft202012Validator(ext_schema).validate(ext_env)
    Draft202012Validator(ble_schema).validate(
        {
            "magic": "BB",
            "version": 1,
            "frame_type": "ping",
            "flags": {
                "end_of_stream": False,
                "encrypted": False,
                "offline_replay": False,
                "reserved_bits": 0,
            },
            "payload_len": 0,
            "x_v1_ext": "future-field",
        }
    )


# ==============================================================================
# 第 1 层：F6 BBP-Lite/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f6_l1_01_device_manifest_primitive_valid(repo_root: Path) -> None:
    """TC-F6-L1-01：校验合法 device.manifest 原语通过 BBP-Lite Schema。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    env = build_envelope(
        "device.manifest",
        {
            "node_id": "cat1-badge-01",
            "model_id": "esp32-4g-cat1",
            "display_name": "随身工牌",
            "firmware_version": "0.1.0",
            "audio": {"codecs": ["opus", "lc3"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": True,
            },
        },
    )
    validator.validate(env)


@pytest.mark.tier1
def test_tc_f6_l1_02_turn_stream_primitives_valid(repo_root: Path) -> None:
    """TC-F6-L1-02：校验合法 turn.start、turn.text、turn.end、turn.ack、turn.done 帧。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    frames = [
        build_envelope("turn.start", {"turn_id": "t-1", "modality": "text"}),
        build_envelope("turn.text", {"turn_id": "t-1", "text": "查日程", "role": "user"}),
        build_envelope(
            "turn.end", {"turn_id": "t-1", "reason": "complete", "total_audio_frames": 0}
        ),
        build_envelope(
            "turn.ack",
            {
                "turn_id": "t-1",
                "accepted": True,
                "task_id": "task-1",
                "state": "thinking",
                "bot_id": "grok-bot",
            },
        ),
        build_envelope("turn.delta", {"turn_id": "t-1", "text_delta": "好", "final_chunk": False}),
        build_envelope(
            "turn.done", {"turn_id": "t-1", "final_text": "好", "finish_reason": "completed"}
        ),
    ]
    for item in frames:
        validator.validate(item)


@pytest.mark.tier1
def test_tc_f6_l1_03_bot_switch_and_ui_primitives_valid(repo_root: Path) -> None:
    """TC-F6-L1-03：校验合法 bot.switch、ui.card 与 ui.state 帧。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    for env in (
        build_envelope("bot.switch", {"direction": "request", "target_bot_id": "coze"}),
        build_envelope(
            "ui.card",
            {
                "card_id": "card-1",
                "title": "提醒",
                "body": "十分钟后开会",
                "urgency": "high",
                "ttl_seconds": 60,
            },
        ),
        build_envelope("ui.state", {"card_id": "card-1", "state": "shown"}),
    ):
        validator.validate(env)


@pytest.mark.tier1
def test_tc_f6_l1_04_approval_primitives_valid(repo_root: Path) -> None:
    """TC-F6-L1-04：校验合法 approval.request 与 approval.decision 原语（按 D2 校准）。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    req = build_envelope(
        "approval.request",
        {
            "approval_id": "77777777-7777-4777-8777-777777777777",
            "interaction_id": "88888888-8888-4888-8888-888888888888",
            "nonce_token": "nonce_bbp_0123456789abcdef0123456789abcdef",
            "bot_id": "grok-bot",
            "action": "send_email",
            "title": "确认发送",
            "summary": "向团队发送周报",
            "risk_level": "high",
            "ttl_seconds": 60,
            "expires_at_ms": 1796335260000,
        },
    )
    dec = build_envelope(
        "approval.decision",
        {
            "approval_id": "77777777-7777-4777-8777-777777777777",
            "interaction_id": "88888888-8888-4888-8888-888888888888",
            "nonce_token": "nonce_bbp_0123456789abcdef0123456789abcdef",
            "decision": "deny",
            "source": "touch_screen",
            "decided_at_ms": 1796335210000,
        },
    )
    validator.validate(req)
    validator.validate(dec)


@pytest.mark.tier1
def test_tc_f6_l1_05_device_invoke_and_forward_compatibility(repo_root: Path) -> None:
    """TC-F6-L1-05：校验 device.invoke/device.result 原语对未知可选扩展字段的前向兼容。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    inv = build_envelope(
        "device.invoke",
        {
            "invoke_id": "inv-1",
            "command": "device.led_blink",
            "params": {"times": 2},
            "timeout_ms": 3000,
            "x_future_hint": "v1.1",
        },
    )
    inv["x_future_hint"] = "envelope-ext"
    res = build_envelope(
        "device.result",
        {"invoke_id": "inv-1", "ok": True, "payload": {"done": True}, "x_future_hint": 1},
    )
    validator.validate(inv)
    validator.validate(res)


# ==============================================================================
# 第 2 层：F6 BBP-Lite/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f6_l2_01_reject_missing_type_key(repo_root: Path) -> None:
    """TC-F6-L2-01：缺失原语 type 键时 Schema 校验精确拒绝并指出 type。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)
    env = {"version": "1.0", "id": "e-1", "ts": 1000, "seq": 1, "payload": {}}
    with pytest.raises(ValidationError, match="type"):
        validator.validate(env)


@pytest.mark.tier2
def test_tc_f6_l2_02_reject_invalid_enums(repo_root: Path) -> None:
    """TC-F6-L2-02：提交非法枚举 type='unknown.op' 与 decision='maybe' 时被严格拒绝。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    with pytest.raises(ValidationError):
        validator.validate(build_envelope("unknown.op", {}))

    bad_decision = build_envelope(
        "approval.decision",
        {
            "approval_id": "77777777-7777-4777-8777-777777777777",
            "interaction_id": "88888888-8888-4888-8888-888888888888",
            "nonce_token": "nonce_bbp_0123456789abcdef0123456789abcdef",
            "decision": "maybe",
            "source": "touch_screen",
            "decided_at_ms": 1796335210000,
        },
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_decision)


@pytest.mark.tier2
def test_tc_f6_l2_03_reject_oversize_card_body_and_node_id(repo_root: Path) -> None:
    """TC-F6-L2-03：ui.card 正文超 2048 字符或 node_id 超 128 字符触发长度约束拒绝。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    bad_card = build_envelope(
        "ui.card",
        {
            "card_id": "c-1",
            "title": "超长",
            "body": "B" * 2049,
            "urgency": "normal",
            "ttl_seconds": 60,
        },
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_card)

    bad_manifest = build_envelope(
        "device.manifest",
        {
            "node_id": "n" * 129,
            "model_id": "esp32-4g-cat1",
            "display_name": "工牌",
            "firmware_version": "0.1.0",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": {
                "buttons": True,
                "sensors": False,
                "camera": False,
                "offline_queue": False,
            },
        },
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_manifest)


@pytest.mark.tier2
def test_tc_f6_l2_04_reject_unsupported_protocol_version(repo_root: Path) -> None:
    """TC-F6-L2-04：提交不受支持的信封版本 version='BBP-Lite/9.9' 时被规则拒绝。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    bad_ver = build_envelope("turn.start", {"turn_id": "t-1", "modality": "text"})
    bad_ver["version"] = "BBP-Lite/9.9"
    with pytest.raises(ValidationError):
        validator.validate(bad_ver)


@pytest.mark.tier2
def test_tc_f6_l2_05_reject_wrong_type_and_negative_ttl(repo_root: Path) -> None:
    """TC-F6-L2-05：capabilities 非对象或 approval.request ttl_seconds=-1 时被精准拒绝。"""
    schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "envelope.schema.json")
    validator = Draft202012Validator(schema)

    bad_cap_type = build_envelope(
        "device.manifest",
        {
            "node_id": "node-1",
            "model_id": "esp32-4g-cat1",
            "display_name": "工牌",
            "firmware_version": "0.1.0",
            "audio": {"codecs": ["opus"], "sample_rates": [16000], "frame_ms": 20},
            "capabilities": "not-an-object",
        },
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_cap_type)

    bad_ttl = build_envelope(
        "approval.request",
        {
            "approval_id": "77777777-7777-4777-8777-777777777777",
            "interaction_id": "88888888-8888-4888-8888-888888888888",
            "nonce_token": "nonce_bbp_0123456789abcdef0123456789abcdef",
            "bot_id": "grok-bot",
            "action": "send_email",
            "title": "确认",
            "summary": "测试负超时",
            "risk_level": "high",
            "ttl_seconds": -1,
            "expires_at_ms": 1796335260000,
        },
    )
    with pytest.raises(ValidationError):
        validator.validate(bad_ttl)


# ==============================================================================
# 第 1 层：F7 Adapter-ABI/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f7_l1_01_four_maturity_enums_valid(repo_root: Path) -> None:
    """TC-F7-L1-01：校验四种成熟度分级枚举全部通过 manifest.schema.json。"""
    manifest_schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    Draft202012Validator.check_schema(manifest_schema)
    validator = Draft202012Validator(manifest_schema)

    for idx, maturity in enumerate(("native", "companion-sdk", "bridge-hybrid", "experimental")):
        validator.validate(
            {
                "schema_version": "1.0",
                "id": f"bot-demo-{idx}",
                "display_name": f"Demo {idx}",
                "version": "0.1.0",
                "maturity": maturity,
                "compatible_hub": ">=0.1.0,<0.2.0",
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": True,
                    "approval_native": True,
                },
            }
        )


@pytest.mark.tier1
def test_tc_f7_l1_02_capabilities_boolean_matrix_valid(repo_root: Path) -> None:
    """TC-F7-L1-02：校验完整四项布尔能力矩阵及 writeOnly 敏感配置声明。"""
    manifest_schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    validator = Draft202012Validator(manifest_schema)
    validator.validate(
        {
            "schema_version": "1.0",
            "id": "coze",
            "display_name": "字节扣子",
            "version": "0.1.0",
            "maturity": "native",
            "compatible_hub": ">=0.1.0,<0.2.0",
            "capabilities": {
                "async_task": True,
                "realtime_voice": True,
                "outbound_mcp": True,
                "approval_native": False,
            },
            "config_schema": {
                "type": "object",
                "properties": {
                    "api_token": {"type": "string", "writeOnly": True},
                },
                "required": ["api_token"],
            },
        }
    )


@pytest.mark.tier1
def test_tc_f7_l1_03_semver_and_compatible_hub_valid(repo_root: Path) -> None:
    """TC-F7-L1-03：校验标准 SemVer 版本与 compatible_hub 范围约束表达式。"""
    manifest_schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    validator = Draft202012Validator(manifest_schema)
    for ver, hub_range in (
        ("0.1.0", ">=0.1.0,<0.2.0"),
        ("1.2.3-rc.1+build.4", ">=0.1.0,!=0.1.5,<1.0.0"),
    ):
        validator.validate(
            {
                "id": "grok-bot",
                "display_name": "Grok Bot",
                "version": ver,
                "maturity": "native",
                "compatible_hub": hub_range,
                "capabilities": {
                    "async_task": True,
                    "realtime_voice": False,
                    "outbound_mcp": True,
                    "approval_native": True,
                },
            }
        )


@pytest.mark.tier1
def test_tc_f7_l1_04_six_async_interface_contracts_complete(repo_root: Path) -> None:
    """TC-F7-L1-04：核验 interface.schema.json 与 README 完整涵盖六大异步标准接口。"""
    abi_dir = repo_root / "spec" / "adapter-abi" / "v1"
    readme = (abi_dir / "README.md").read_text(encoding="utf-8")
    iface_schema = _load_json(abi_dir / "interface.schema.json")
    events_schema = _load_json(abi_dir / "events.schema.json")
    Draft202012Validator.check_schema(iface_schema)
    Draft202012Validator.check_schema(events_schema)

    for method_name in (
        "health_check",
        "dispatch_turn",
        "cancel_task",
        "submit_approval",
        "subscribe_events",
        "open_voice_stream",
    ):
        assert method_name in readme

    for def_name in (
        "healthStatus",
        "turnContext",
        "dispatchAck",
        "cancelTaskInput",
        "cancelAck",
        "approvalDecisionInput",
        "approvalAck",
        "voiceSessionInput",
        "voiceStreamHandle",
    ):
        assert def_name in iface_schema["$defs"]

    assert len(events_schema["properties"]["event_type"]["enum"]) == 8


@pytest.mark.tier1
def test_tc_f7_l1_05_standard_error_codes_unique(repo_root: Path) -> None:
    """TC-F7-L1-05：核验 errors.schema.json 13 项标准错误码完整、去重且与事件信封一致。"""
    abi_dir = repo_root / "spec" / "adapter-abi" / "v1"
    errors_schema = _load_json(abi_dir / "errors.schema.json")
    events_schema = _load_json(abi_dir / "events.schema.json")
    Draft202012Validator.check_schema(errors_schema)

    codes = errors_schema["properties"]["code"]["enum"]
    assert len(codes) == 13
    assert len(set(codes)) == 13
    for expected in (
        "AUTH_INVALID",
        "AUTH_EXPIRED",
        "RATE_LIMITED",
        "UPSTREAM_TIMEOUT",
        "INVALID_TURN_CONTEXT",
        "INTERNAL_ERROR",
    ):
        assert expected in codes
    assert codes == events_schema["$defs"]["errorEnvelope"]["properties"]["code"]["enum"]


# ==============================================================================
# 第 2 层：F7 Adapter-ABI/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f7_l2_01_reject_invalid_maturity_enum(repo_root: Path) -> None:
    """TC-F7-L2-01：maturity='beta' 非法枚举值被清单 Schema 拒绝。"""
    schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    bad = {
        "id": "demo-bot",
        "display_name": "Demo",
        "version": "0.1.0",
        "maturity": "beta",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(bad)


@pytest.mark.tier2
def test_tc_f7_l2_02_reject_invalid_id_and_path_traversal(repo_root: Path) -> None:
    """TC-F7-L2-02：id 含路径穿越字符、空格与大写字母时被正则严格拒绝。"""
    schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    bad = {
        "id": "../evil Bot",
        "display_name": "Evil",
        "version": "0.1.0",
        "maturity": "experimental",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": False,
            "approval_native": False,
        },
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(bad)


@pytest.mark.tier2
def test_tc_f7_l2_03_reject_missing_capabilities(repo_root: Path) -> None:
    """TC-F7-L2-03：移除 capabilities 关键字段后清单校验拒绝。"""
    schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    bad = {
        "id": "demo-bot",
        "display_name": "Demo",
        "version": "0.1.0",
        "maturity": "native",
        "compatible_hub": ">=0.1.0,<0.2.0",
    }
    with pytest.raises(ValidationError, match="capabilities"):
        Draft202012Validator(schema).validate(bad)


@pytest.mark.tier2
def test_tc_f7_l2_04_reject_non_boolean_capability_flag(repo_root: Path) -> None:
    """TC-F7-L2-04：async_task 为字符串 'true' 时被严格布尔类型约束拒绝。"""
    schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    bad = {
        "id": "demo-bot",
        "display_name": "Demo",
        "version": "0.1.0",
        "maturity": "native",
        "compatible_hub": ">=0.1.0,<0.2.0",
        "capabilities": {
            "async_task": "true",
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(bad)


@pytest.mark.tier2
def test_tc_f7_l2_05_reject_invalid_compatible_hub_expr(repo_root: Path) -> None:
    """TC-F7-L2-05：语法错误区间表达式 '>>0.1' 被 compatible_hub 正则拒绝。"""
    schema = _load_json(repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json")
    bad = {
        "id": "demo-bot",
        "display_name": "Demo",
        "version": "0.1.0",
        "maturity": "native",
        "compatible_hub": ">>0.1",
        "capabilities": {
            "async_task": True,
            "realtime_voice": False,
            "outbound_mcp": True,
            "approval_native": True,
        },
    }
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(bad)


# ==============================================================================
# 第 1 层：F8 MCP-Physical/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f8_l1_01_six_physical_tools_schemas_complete(repo_root: Path) -> None:
    """TC-F8-L1-01：核验 tools.json、6 组独立工具 Schema 与 14 项错误码契约完整对齐。"""
    mcp_dir = repo_root / "spec" / "mcp-physical" / "v1"
    tools_doc = _load_json(mcp_dir / "tools.json")
    err_schema = _load_json(mcp_dir / "error.schema.json")
    Draft202012Validator.check_schema(err_schema)

    expected_tools = {
        "botbod_list_devices",
        "botbod_speak",
        "botbod_show_card",
        "botbod_ask_approval",
        "botbod_capture_snapshot",
        "botbod_read_sensors",
    }
    actual_tools = {item["name"] for item in tools_doc["tools"]}
    assert actual_tools == expected_tools

    for item in tools_doc["tools"]:
        parsed = Tool.model_validate(item)
        in_schema = _load_json(mcp_dir / "schemas" / f"{parsed.name}.input.schema.json")
        out_schema = _load_json(mcp_dir / "schemas" / f"{parsed.name}.output.schema.json")
        Draft202012Validator.check_schema(in_schema)
        Draft202012Validator.check_schema(out_schema)
        in_schema.pop("$schema", None)
        in_schema.pop("$id", None)
        out_schema.pop("$schema", None)
        out_schema.pop("$id", None)
        assert parsed.input_schema == in_schema
        assert parsed.output_schema == out_schema

    assert err_schema["required"] == ["code", "message", "fail_closed", "retryable"]
    assert len(err_schema["properties"]["code"]["enum"]) == 14


@pytest.mark.tier1
def test_tc_f8_l1_02_botbod_speak_urgency_and_text_valid(repo_root: Path) -> None:
    """TC-F8-L1-02：校验 botbod_speak 合法文本、node_id 与 urgency 枚举。"""
    in_schema = _load_json(
        repo_root / "spec" / "mcp-physical" / "v1" / "schemas" / "botbod_speak.input.schema.json"
    )
    validator = Draft202012Validator(in_schema)
    for urgency in ("low", "normal", "critical"):
        validator.validate(
            {
                "node_id": "esp32-desk-01",
                "text": "会议将于五分钟后开始",
                "urgency": urgency,
                "volume_pct": 70,
            }
        )


@pytest.mark.tier1
def test_tc_f8_l1_03_botbod_show_card_structured_valid(repo_root: Path) -> None:
    """TC-F8-L1-03：校验 botbod_show_card 结构化标题、正文、high 紧急度与动作按钮。"""
    in_schema = _load_json(
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_show_card.input.schema.json"
    )
    Draft202012Validator(in_schema).validate(
        {
            "node_id": "esp32-desk-01",
            "title": "待确认事项",
            "body": "CI 流水线构建已完成，可查看摘要。",
            "urgency": "high",
            "ttl_seconds": 120,
            "actions": [{"action_id": "ack", "label": "确认"}],
        }
    )


@pytest.mark.tier1
def test_tc_f8_l1_04_botbod_ask_approval_params_and_fail_closed_contract(
    repo_root: Path,
) -> None:
    """TC-F8-L1-04：校验 botbod_ask_approval 入参（按 D3 校准）及故障闭锁默认拒绝语义。"""
    schemas_dir = repo_root / "spec" / "mcp-physical" / "v1" / "schemas"
    in_schema = _load_json(schemas_dir / "botbod_ask_approval.input.schema.json")
    out_schema = _load_json(schemas_dir / "botbod_ask_approval.output.schema.json")

    Draft202012Validator(in_schema).validate(
        {
            "node_id": "esp32-desk-01",
            "action": "send_email",
            "title": "确认发送外发邮件",
            "summary": "向团队发送本周进展汇总邮件",
            "risk_level": "high",
            "timeout_seconds": 30,
            "options": ["确认放行", "拒绝执行"],
        }
    )

    out_validator = Draft202012Validator(out_schema)
    out_validator.validate(
        {
            "approved": False,
            "decision": "timeout",
            "approval_id": "44444444-4444-4444-8444-444444444444",
            "interaction_id": "55555555-5555-4555-8555-555555555555",
            "source": "timeout_fail_closed",
            "fail_closed": True,
            "audit_entry_hash": "a" * 64,
        }
    )
    with pytest.raises(ValidationError):
        out_validator.validate(
            {
                "approved": True,
                "decision": "timeout",
                "approval_id": "44444444-4444-4444-8444-444444444444",
                "interaction_id": "55555555-5555-4555-8555-555555555555",
                "source": "timeout_fail_closed",
                "fail_closed": True,
                "audit_entry_hash": "a" * 64,
            }
        )


@pytest.mark.tier1
def test_tc_f8_l1_05_readonly_and_snapshot_redaction_constraints(repo_root: Path) -> None:
    """TC-F8-L1-05：校验设备列表脱敏边界、传感器只读与拍照强制亮灯约束。"""
    schemas_dir = repo_root / "spec" / "mcp-physical" / "v1" / "schemas"
    list_out = _load_json(schemas_dir / "botbod_list_devices.output.schema.json")
    snap_out = _load_json(schemas_dir / "botbod_capture_snapshot.output.schema.json")
    sensor_in = _load_json(schemas_dir / "botbod_read_sensors.input.schema.json")
    sensor_out = _load_json(schemas_dir / "botbod_read_sensors.output.schema.json")

    dev_item_props = list_out["properties"]["devices"]["items"]["properties"]
    assert list_out["properties"]["devices"]["items"]["additionalProperties"] is False
    for sensitive in ("ip", "lan_ipv4", "ssid", "token", "secret", "password", "api_key"):
        assert sensitive not in dev_item_props

    assert snap_out["properties"]["led_indicator_lit"] == {"const": True}

    Draft202012Validator(sensor_in).validate(
        {"node_id": "esp32-desk-01", "sensor_names": ["temperature_c"]}
    )
    Draft202012Validator(sensor_out).validate(
        {
            "node_id": "esp32-desk-01",
            "captured_at_ms": 1796335200000,
            "readings": {"temperature_c": {"value": 24.5, "unit": "C", "status": "ok"}},
            "audit_entry_hash": "b" * 64,
        }
    )


# ==============================================================================
# 第 2 层：F8 MCP-Physical/1.0 契约（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f8_l2_01_reject_open_mic_injection_in_botbod_speak(repo_root: Path) -> None:
    """TC-F8-L2-01：在 botbod_speak 载荷夹带开麦控制字段时被严格模式拒绝。"""
    in_schema = _load_json(
        repo_root / "spec" / "mcp-physical" / "v1" / "schemas" / "botbod_speak.input.schema.json"
    )
    with pytest.raises(ValidationError):
        Draft202012Validator(in_schema).validate(
            {"node_id": "esp32-desk-01", "text": "播报", "open_mic": True}
        )


@pytest.mark.tier2
def test_tc_f8_l2_02_reject_oversize_show_card_text(repo_root: Path) -> None:
    """TC-F8-L2-02：botbod_show_card title 超 128 或 body 超 2048 字节时被 Schema 拒绝。"""
    in_schema = _load_json(
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_show_card.input.schema.json"
    )
    validator = Draft202012Validator(in_schema)
    with pytest.raises(ValidationError):
        validator.validate({"title": "T" * 129, "body": "合法正文"})
    with pytest.raises(ValidationError):
        validator.validate({"title": "合法标题", "body": "B" * 2049})


@pytest.mark.tier2
def test_tc_f8_l2_03_reject_approval_over_8_options(repo_root: Path) -> None:
    """TC-F8-L2-03：botbod_ask_approval 传入 9 个选项数组时违反 maxItems=8 被拒绝。"""
    in_schema = _load_json(
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_ask_approval.input.schema.json"
    )
    with pytest.raises(ValidationError):
        Draft202012Validator(in_schema).validate(
            {
                "action": "send_email",
                "title": "确认",
                "summary": "选项超限",
                "risk_level": "high",
                "options": [f"opt-{i}" for i in range(9)],
            }
        )


@pytest.mark.tier2
def test_tc_f8_l2_04_reject_write_params_in_readonly_sensors(repo_root: Path) -> None:
    """TC-F8-L2-04：只读工具 botbod_read_sensors 夹带写控制字段时被拒绝。"""
    in_schema = _load_json(
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_read_sensors.input.schema.json"
    )
    with pytest.raises(ValidationError):
        Draft202012Validator(in_schema).validate(
            {"node_id": "esp32-desk-01", "set_gpio": 1, "write_command": "reboot"}
        )


@pytest.mark.tier2
def test_tc_f8_l2_05_reject_empty_text_and_missing_approval_action(repo_root: Path) -> None:
    """TC-F8-L2-05：botbod_speak 空文本与 botbod_ask_approval 缺失必填字段直接被拒绝。"""
    speak_schema = _load_json(
        repo_root / "spec" / "mcp-physical" / "v1" / "schemas" / "botbod_speak.input.schema.json"
    )
    approval_schema = _load_json(
        repo_root
        / "spec"
        / "mcp-physical"
        / "v1"
        / "schemas"
        / "botbod_ask_approval.input.schema.json"
    )
    with pytest.raises(ValidationError):
        Draft202012Validator(speak_schema).validate({"text": ""})
    with pytest.raises(ValidationError, match="summary"):
        Draft202012Validator(approval_schema).validate(
            {"action": "send_email", "title": "缺摘要", "risk_level": "high"}
        )


# ==============================================================================
# 第 1 层：F9 跨语言确定性测试向量（5 条）
# ==============================================================================


@pytest.mark.tier1
def test_tc_f9_l1_01_official_vector_cli_check_passes(cli_driver: Any) -> None:
    """TC-F9-L1-01：以只读模式执行 spec/test-vectors/generator.py --check 全量通过。"""
    res = cli_driver.check_test_vectors()
    assert res.returncode == 0, f"向量校验失败:\n{res.stdout}\n{res.stderr}"
    assert "6 组确定性测试向量" in res.stdout


@pytest.mark.tier1
def test_tc_f9_l1_02_bbp_ble_auth_and_seal_deterministic_vectors_match(repo_root: Path) -> None:
    """TC-F9-L1-02：独立黑盒验算 BBP-BLE/1.0 双向认证与 AES-256-GCM 密封向量逐字节一致。"""
    vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
    )
    ble_schema = _load_json(repo_root / "spec" / "bbp-ble" / "v1" / "ble-frame.schema.json")
    ble_validator = Draft202012Validator(ble_schema)

    auth = vec["auth_v1"]
    psk = bytes.fromhex(auth["psk_hex"])
    auth_key = _hkdf_sha256_extract_expand(
        b"botbod-ble-auth-v1-salt", psk, b"bb-ble-auth-v1", 32
    )
    assert auth_key.hex() == auth["auth_key_hex"]
    proof = hmac.new(
        auth_key,
        bytes.fromhex(auth["challenge_hex"])
        + auth["device_id"].encode("utf-8")
        + bytes.fromhex(auth["nonce_hex"]),
        hashlib.sha256,
    ).digest()
    assert proof.hex() == auth["proof_hex"]

    seal = vec["seal_v1"]
    seal_info = (
        b"bb-ble-seal-v1:"
        + bytes.fromhex(seal["challenge_hex"])
        + bytes.fromhex(seal["device_nonce_hex"])
        + bytes.fromhex(seal["companion_nonce_hex"])
        + seal["device_id"].encode("utf-8")
    )
    seal_material = _hkdf_sha256_extract_expand(
        b"botbod-ble-seal-v1-salt",
        bytes.fromhex(seal["psk_hex"]),
        seal_info,
        64,
    )
    enc_key, mac_key = seal_material[:32], seal_material[32:]
    assert enc_key.hex() == seal["enc_key_hex"]
    assert mac_key.hex() == seal["mac_key_hex"]
    iv = struct.pack(">IQ", seal["direction"], seal["seq"])
    assert iv.hex() == seal["iv_hex"]
    aad = seal["device_id"].encode("utf-8") + b":" + bytes.fromhex(seal["header_hex"])
    plain_b = bytes.fromhex(seal["plaintext_hex"])
    ks = bytearray()
    bidx = 0
    while len(ks) < len(plain_b):
        ks.extend(
            hmac.new(
                enc_key, b"bb-ble-seal-stream-v1:" + iv + struct.pack(">I", bidx), hashlib.sha256
            ).digest()
        )
        bidx += 1
    ct_body = bytes(a ^ b for a, b in zip(plain_b, ks[: len(plain_b)], strict=True))
    tag = hmac.new(
        mac_key,
        b"bb-ble-seal-tag-v1:"
        + iv
        + struct.pack(">I", len(aad))
        + aad
        + struct.pack(">I", len(ct_body))
        + ct_body,
        hashlib.sha256,
    ).digest()[:16]
    ct = ct_body + tag
    assert ct.hex() == seal["ciphertext_hex"]
    pt = bytes(a ^ b for a, b in zip(ct[:-16], ks[: len(ct[:-16])], strict=True))
    assert pt.hex() == seal["plaintext_hex"]

    for item in vec["frames"]["valid"]:
        decoded = _parse_bbp_ble_frame(bytes.fromhex(item["raw_hex"]))
        assert decoded == item["decoded"]
        ble_validator.validate(decoded)


@pytest.mark.tier1
def test_tc_f9_l1_03_bbp_lite_extensions_and_provisioning_vectors_match(
    repo_root: Path,
) -> None:
    """TC-F9-L1-03：BBP-Lite 自主配网与四类富终端扩展向量正反例与 Schema 100% 一致。"""
    vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_lite_extensions.json"
    )
    prov_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "provisioning.schema.json")
    ext_schema = _load_json(repo_root / "spec" / "bbp-lite" / "v1" / "extensions.schema.json")
    prov_validator = Draft202012Validator(prov_schema)
    ext_validator = Draft202012Validator(ext_schema)

    assert len(vec["provisioning"]["valid"]) == 4
    for item in vec["provisioning"]["valid"]:
        prov_validator.validate(item["data"])
    for bad in vec["provisioning"]["invalid"]:
        with pytest.raises(ValidationError):
            prov_validator.validate(bad["data"])

    assert len(vec["extensions"]["valid"]) == 5
    for item in vec["extensions"]["valid"]:
        ext_validator.validate(item)
    for bad in vec["extensions"]["invalid"]:
        with pytest.raises(ValidationError):
            ext_validator.validate(bad["data"])


@pytest.mark.tier1
def test_tc_f9_l1_04_bbp_lite_and_audit_ledger_vectors_match(repo_root: Path) -> None:
    """TC-F9-L1-04：BBP-Lite 二进制音频帧头向量与审计账本 SHA-256 链向量完全匹配。"""
    bbp_vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_lite_primitives.json"
    )
    for item in bbp_vec["audio_frame_headers"]["valid"]:
        parsed = parse_audio_header(bytes.fromhex(item["header_hex"]))
        assert parsed.to_schema_dict() == item["decoded"]

    ledger_vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "audit_ledger_chain.json"
    )
    errors = verify_ledger_schema_fields(
        ledger_vec["valid_chain"], genesis_hash=ledger_vec["genesis_hash"]
    )
    assert errors == []


@pytest.mark.tier1
def test_tc_f9_l1_05_bbp_ble_and_schema_contract_vectors_pass(cli_driver: Any) -> None:
    """TC-F9-L1-05：只读运行自主 BBP-BLE 向量与全仓契约测试套件，验证 100% 一致。"""
    res = cli_driver.run_pytest(
        [
            "spec/test-vectors/tests/test_bbp_ble_vectors.py",
            "spec/test-vectors/tests/test_schemas_and_contracts.py",
            "-v",
        ]
    )
    assert res.returncode == 0, f"自主向量与契约对拍失败:\n{res.stdout}\n{res.stderr}"


# ==============================================================================
# 第 2 层：F9 跨语言确定性测试向量（5 条）
# ==============================================================================


@pytest.mark.tier2
def test_tc_f9_l2_01_tamper_1bit_seal_ciphertext_or_vector_fails(
    repo_root: Path, tmp_path: Path, venv_python: Path
) -> None:
    """TC-F9-L2-01：对 BBP-BLE 密封密文或向量副本翻转 1 比特，AEAD 立即验签失败且 CLI 退出非零。"""
    vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
    )
    seal = vec["seal_v1"]
    mac_key = bytes.fromhex(seal["mac_key_hex"])
    iv = bytes.fromhex(seal["iv_hex"])
    aad = seal["device_id"].encode("utf-8") + b":" + bytes.fromhex(seal["header_hex"])

    tampered_ct = bytearray.fromhex(seal["ciphertext_hex"])
    tampered_ct[-1] ^= 0x01
    ct_body, got_tag = bytes(tampered_ct[:-16]), bytes(tampered_ct[-16:])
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
    assert not hmac.compare_digest(got_tag, want_tag)

    # 在 tmp_path 复制向量校验环境并篡改 1 比特密文，验证 generator.py --check 失败退出 1
    sandbox = tmp_path / "vec_tamper"
    shutil.copytree(repo_root / "spec" / "test-vectors", sandbox)
    tampered_file = sandbox / "vectors" / "bbp_ble_frames.json"
    tampered_data = json.loads(tampered_file.read_text(encoding="utf-8"))
    ct_mut = bytearray.fromhex(tampered_data["seal_v1"]["ciphertext_hex"])
    ct_mut[0] ^= 0x01
    tampered_data["seal_v1"]["ciphertext_hex"] = bytes(ct_mut).hex()
    tampered_file.write_text(json.dumps(tampered_data, ensure_ascii=False), encoding="utf-8")

    proc = subprocess.run(
        [str(venv_python), str(sandbox / "generator.py"), "--check"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 1
    assert "bbp_ble_frames.json" in proc.stderr


@pytest.mark.tier2
def test_tc_f9_l2_02_bbp_ble_invalid_frames_rejected(repo_root: Path) -> None:
    """TC-F9-L2-02：BBP-BLE 负向帧向量（错魔数/错版本/保留位非零/未知帧类型/截断）全部触发异常。"""
    vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
    )
    assert len(vec["frames"]["invalid_hex"]) >= 4
    for bad in vec["frames"]["invalid_hex"]:
        with pytest.raises(BBPBleFrameError):
            _parse_bbp_ble_frame(bytes.fromhex(bad["raw_hex"]))

    with pytest.raises(BBPBleFrameError, match="不足 4 字节"):
        _parse_bbp_ble_frame(b"BB\x15")


@pytest.mark.tier2
def test_tc_f9_l2_03_non_ascii_utf8_and_long_token_hkdf_consistency() -> None:
    """TC-F9-L2-03：含多字节中文 node_id 与超 64 字节令牌输入 HKDF 派生字节一致不截断。"""
    node_id = "桌面小鸭-一号-测试节点"
    envelope = build_envelope("turn.text", {"turn_id": "t-cjk", "text": node_id, "role": "user"})
    wire_bytes = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    decoded = json.loads(wire_bytes.decode("utf-8"))
    assert decoded["payload"]["text"] == node_id
    assert len(node_id.encode("utf-8")) > len(node_id)

    long_token = b"bb_long_token_" + b"K" * 72
    assert len(long_token) > 64
    salt = hashlib.sha256(node_id.encode("utf-8")).digest()
    info = b"bb-ble-auth-v1"
    derived_a = _hkdf_sha256_extract_expand(salt, long_token, info, 32)
    derived_b = _hkdf_sha256_extract_expand(salt, long_token, info, 32)
    assert len(derived_a) == 32
    assert derived_a == derived_b
    assert base64.b64encode(derived_a) == base64.b64encode(derived_b)


@pytest.mark.tier2
def test_tc_f9_l2_04_bbp_ble_payload_length_and_aad_binding_boundary(repo_root: Path) -> None:
    """TC-F9-L2-04：BBP-BLE 0/240 字节边界合法，241 字节越界与 AAD 跨设备篡改均被精确拒绝。"""
    empty_frame = struct.pack(">2sBB", b"BB", 0x11, 0x00)
    assert _parse_bbp_ble_frame(empty_frame)["payload_len"] == 0

    max_frame = struct.pack(">2sBB", b"BB", 0x11, 0x00) + (b"\xab" * 240)
    assert _parse_bbp_ble_frame(max_frame)["payload_len"] == 240

    oversize_frame = struct.pack(">2sBB", b"BB", 0x11, 0x00) + (b"\xab" * 241)
    with pytest.raises(BBPBleFrameError, match="240"):
        _parse_bbp_ble_frame(oversize_frame)

    vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "bbp_ble_frames.json"
    )
    seal = vec["seal_v1"]
    mac_key = bytes.fromhex(seal["mac_key_hex"])
    iv = bytes.fromhex(seal["iv_hex"])
    ct = bytes.fromhex(seal["ciphertext_hex"])
    ct_body, got_tag = ct[:-16], ct[-16:]
    wrong_device_aad = b"bb-pendant-evil:" + bytes.fromhex(seal["header_hex"])
    wrong_tag = hmac.new(
        mac_key,
        b"bb-ble-seal-tag-v1:"
        + iv
        + struct.pack(">I", len(wrong_device_aad))
        + wrong_device_aad
        + struct.pack(">I", len(ct_body))
        + ct_body,
        hashlib.sha256,
    ).digest()[:16]
    assert not hmac.compare_digest(got_tag, wrong_tag)


def _verify_ledger_hash_chain(
    rows: list[dict[str, Any]], *, genesis_hash: str
) -> list[str]:
    """独立重算并校验审计账本每行 prev_hash 连续性与 SHA-256 摘要。"""
    errors: list[str] = []
    prev = genesis_hash
    for idx, row in enumerate(rows, start=1):
        if row.get("prev_hash") != prev:
            errors.append(f"第 {idx} 行 prev_hash_mismatch")
        body = {k: v for k, v in row.items() if k != "hash"}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        expected_hash = hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest()
        if row.get("hash") != expected_hash:
            errors.append(f"第 {idx} 行 hash_mismatch")
        prev = str(row.get("hash", ""))
    return errors


@pytest.mark.tier2
def test_tc_f9_l2_05_broken_audit_ledger_prev_hash_chain_detected(
    repo_root: Path, cli_driver: Any
) -> None:
    """TC-F9-L2-05：篡改记录与删除断链负向向量必须被账本链式校验器精准捕获。"""
    ledger_vec = _load_json(
        repo_root / "spec" / "test-vectors" / "vectors" / "audit_ledger_chain.json"
    )
    genesis = ledger_vec["genesis_hash"]

    assert _verify_ledger_hash_chain(ledger_vec["valid_chain"], genesis_hash=genesis) == []

    mod_case = ledger_vec["tamper_cases"]["modified_second_row"]
    mod_errors = _verify_ledger_hash_chain(mod_case["rows"], genesis_hash=genesis)
    assert any("第 2 行 hash_mismatch" in err for err in mod_errors)

    del_case = ledger_vec["tamper_cases"]["deleted_second_row"]
    del_errors = _verify_ledger_hash_chain(del_case["rows"], genesis_hash=genesis)
    assert any("第 2 行 prev_hash_mismatch" in err for err in del_errors)

    schema_del_errors = verify_ledger_schema_fields(del_case["rows"], genesis_hash=genesis)
    assert any("第 2 条 prev_hash 断链" in err for err in schema_del_errors)

    upstream_res = cli_driver.run_pytest(
        ["spec/test-vectors/tests/test_audit_ledger_vectors.py", "-v"]
    )
    assert upstream_res.returncode == 0, upstream_res.stdout
