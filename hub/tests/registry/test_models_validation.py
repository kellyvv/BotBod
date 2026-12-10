"""F13 设备注册领域模型、BBP-Lite 协议工厂及字段字节边界单元测试。"""

from __future__ import annotations

import pytest

from botbod_hub.registry import (
    DeviceProtocol,
    DeviceRegistrationInput,
    RegistryErrorCode,
    RegistryValidationError,
    extract_capabilities_and_views,
    normalize_sensors,
    validate_battery_pct,
    validate_display_name,
    validate_firmware_version,
    validate_guide_bytes,
    validate_model_id,
    validate_model_name,
    validate_network_ssid,
    validate_node_id,
    validate_platform,
)


def _sample_bbp_rich_envelope() -> dict:
    return {
        "version": "1.0",
        "type": "device.manifest",
        "id": "reg-001",
        "ts": 1796335200000,
        "seq": 0,
        "payload": {
            "node_id": "esp32-s3-desk-01",
            "display_name": "桌面小鸭一号",
            "platform": "esp32",
            "firmware_version": "1.2.0",
            "device_family": "gadget",
            "model_id": "botbod-desk-01",
            "is_wakeup_supported": True,
            "audio": {
                "codecs": ["opus", "pcm16le"],
                "sample_rates": [16000, 24000],
                "frame_ms": 20,
            },
            "capabilities": {
                "buttons": True,
                "sensors": True,
                "camera": False,
                "offline_queue": True,
            },
            "metadata": {
                "model_name": "BotBod Desk Mini-1",
                "lan_ipv4": "192.168.10.50",
                "lan_prefix": "24",
                "network_ssid": "HomeOfficeWiFi",
            },
            "commands_v2": {
                "device.guide": {"description": "获取设备指南", "timeout_ms": 5000},
                "botbod.list_bots": {"description": "列举可用 Bot", "timeout_ms": 3000},
                "botbod.switch_bot": {"description": "切换当前 Bot", "timeout_ms": 3000},
            },
        },
    }


def test_bbp_manifest_factories_normalize_correctly() -> None:
    # 1. BBP-Lite/1.0 富终端完整信封（含隧道元数据、model_name 与 botbod.* 扩展指令）
    rich_reg = DeviceRegistrationInput.from_bbp_manifest(_sample_bbp_rich_envelope())
    assert rich_reg.node_id == "esp32-s3-desk-01"
    assert rich_reg.protocol == DeviceProtocol.BBP_LITE
    assert rich_reg.model_name == "BotBod Desk Mini-1"
    assert rich_reg.tunnel_enabled is True
    assert rich_reg.lan_cidr == "192.168.10.0/24"
    assert "botbod.list_bots" in rich_reg.commands_v2

    # 2. BBP-Lite/1.0 完整信封与 screen/capabilities 提取
    bbp_envelope = {
        "version": "1.0",
        "type": "device.manifest",
        "id": "env-001",
        "ts": 1796335200000,
        "seq": 0,
        "payload": {
            "node_id": "cat1-badge-01",
            "model_id": "esp32-4g-cat1",
            "display_name": "随身蜂窝工牌",
            "firmware_version": "1.0.3",
            "active_bot_id": "coze",
            "audio": {
                "codecs": ["opus", "lc3"],
                "sample_rates": [16000],
                "frame_ms": 20,
            },
            "screen": {
                "has_screen": True,
                "shape": "epd",
                "width": 200,
                "height": 200,
                "touch": False,
            },
            "capabilities": {
                "buttons": True,
                "sensors": True,
                "camera": False,
                "offline_queue": True,
                "sensor_names": ["temperature", "battery"],
                "future_custom_flag": "ignored",
            },
            "guide": "# 随身工牌\n按下主按键开始对话。",
        },
    }
    bbp_reg = DeviceRegistrationInput.from_bbp_manifest(bbp_envelope)
    assert bbp_reg.protocol == DeviceProtocol.BBP_LITE
    assert bbp_reg.device_family == "bbp-lite"
    assert bbp_reg.active_bot_id == "coze"
    assert bbp_reg.screen.shape == "epd"
    assert bbp_reg.sensors == ("temperature", "battery")
    assert bbp_reg.tunnel_enabled is False


def test_node_id_and_model_id_strict_validation() -> None:
    assert validate_node_id("  node-01  ") == "node-01"
    for bad_node in ("", "   ", "node\n01", "node\x00", "a" * 129, 123):
        with pytest.raises(RegistryValidationError) as exc_info:
            validate_node_id(bad_node)
        assert exc_info.value.code == RegistryErrorCode.INVALID_NODE_ID

    assert validate_model_id("botbod-gadget-linux-01") == "botbod-gadget-linux-01"
    for bad_model in ("", "BotBod-01", "botbod_01", "botbod 01", "小鸭-01", "a" * 65, None):
        with pytest.raises(RegistryValidationError) as exc_info:
            validate_model_id(bad_model)
        assert exc_info.value.code == RegistryErrorCode.INVALID_MODEL_ID


def test_model_name_ascii_rules() -> None:
    assert validate_model_name("BotBod Desk (Rev 1.0) [ESP32]", required=True)
    for bad_name in (
        'Bad"Name',
        "Bad\\Name",
        "Bad\tName",
        "Bad\nName",
        "Caf\u00e9",
        "桌面鸭",
        "a" * 129,
        "",
    ):
        with pytest.raises(RegistryValidationError) as exc_info:
            validate_model_name(bad_name, required=True)
        assert exc_info.value.code == RegistryErrorCode.INVALID_MODEL_NAME

    assert validate_model_name(None, required=False) is None
    with pytest.raises(RegistryValidationError):
        validate_model_name(None, required=True)


def test_guide_utf8_byte_limit_exact_boundary() -> None:
    # 1365 个汉字共 4095 UTF-8 字节 -> 允许
    ok_cjk = "中" * 1365
    assert len(ok_cjk.encode("utf-8")) == 4095
    assert validate_guide_bytes(ok_cjk, required=True) == ok_cjk

    # 4096 字节 ASCII -> 允许
    ok_ascii = "a" * 4096
    assert validate_guide_bytes(ok_ascii, required=True) == ok_ascii

    # 1366 个汉字共 4098 字节、1400 个汉字共 4200 字节、4097 ASCII -> 拒绝
    for oversize in ("中" * 1366, "中" * 1400, "a" * 4097):
        with pytest.raises(RegistryValidationError) as exc_info:
            validate_guide_bytes(oversize, required=True)
        assert exc_info.value.code == RegistryErrorCode.GUIDE_TOO_LARGE

    with pytest.raises(RegistryValidationError) as empty_exc:
        validate_guide_bytes("   \n  ", required=True)
    assert empty_exc.value.code == RegistryErrorCode.INVALID_GUIDE


def test_battery_and_bbp_family_platform_checks() -> None:
    assert validate_battery_pct(0) == 0
    assert validate_battery_pct(100) == 100
    assert validate_battery_pct(None) is None
    for bad_bat in (-1, 101, True, False, 55.5, "80"):
        with pytest.raises(RegistryValidationError) as exc_info:
            validate_battery_pct(bad_bat)
        assert exc_info.value.code == RegistryErrorCode.INVALID_BATTERY_PCT

    for bad_plat in ("", "   ", "esp32\n1", "p" * 33, 123):
        env = _sample_bbp_rich_envelope()
        env["payload"]["platform"] = bad_plat
        with pytest.raises(RegistryValidationError) as plat_exc:
            DeviceRegistrationInput.from_bbp_manifest(env)
        assert plat_exc.value.code == RegistryErrorCode.INVALID_PLATFORM

    for bad_fam in ("", "BAD_FAMILY", "fam 01", "a" * 65, 123):
        env2 = _sample_bbp_rich_envelope()
        env2["payload"]["device_family"] = bad_fam
        with pytest.raises(RegistryValidationError) as fam_exc:
            DeviceRegistrationInput.from_bbp_manifest(env2)
        assert fam_exc.value.code == RegistryErrorCode.INVALID_DEVICE_FAMILY

    env_ok = _sample_bbp_rich_envelope()
    env_ok["payload"]["device_family"] = "esp32-s3"
    parsed = DeviceRegistrationInput.from_bbp_manifest(env_ok)
    assert parsed.device_family == "esp32-s3"


def test_surrogate_chars_raise_structured_validation_error() -> None:
    """孤立 UTF-16 代理字符必须在所有字符串校验入口转换为 RegistryValidationError。"""
    for bad_surrogate in ("\ud800", "\udfff", "hello\ud800world"):
        with pytest.raises(RegistryValidationError) as guide_exc:
            validate_guide_bytes(bad_surrogate, required=True)
        assert guide_exc.value.code == RegistryErrorCode.INVALID_GUIDE

        with pytest.raises(RegistryValidationError) as node_exc:
            validate_node_id(bad_surrogate)
        assert node_exc.value.code == RegistryErrorCode.INVALID_NODE_ID

        with pytest.raises(RegistryValidationError) as name_exc:
            validate_display_name(bad_surrogate)
        assert name_exc.value.code == RegistryErrorCode.INVALID_DISPLAY_NAME

        with pytest.raises(RegistryValidationError) as ssid_exc:
            validate_network_ssid(bad_surrogate)
        assert ssid_exc.value.code == RegistryErrorCode.INVALID_TUNNEL_CONFIG

        with pytest.raises(RegistryValidationError) as plat_exc:
            validate_platform(bad_surrogate)
        assert plat_exc.value.code == RegistryErrorCode.INVALID_PLATFORM

        with pytest.raises(RegistryValidationError) as fw_exc:
            validate_firmware_version(bad_surrogate)
        assert fw_exc.value.code == RegistryErrorCode.INVALID_FIRMWARE_VERSION

        with pytest.raises(RegistryValidationError) as sensor_exc:
            normalize_sensors([bad_surrogate])
        assert sensor_exc.value.code == RegistryErrorCode.INVALID_CAPABILITIES

    # 模拟真实注册载荷携带孤立代理项：绝不能泄漏 UnicodeEncodeError
    env_bad_name = _sample_bbp_rich_envelope()
    env_bad_name["payload"]["display_name"] = "桌面鸭\ud800"
    with pytest.raises(RegistryValidationError) as reg_name_exc:
        DeviceRegistrationInput.from_bbp_manifest(env_bad_name)
    assert reg_name_exc.value.code == RegistryErrorCode.INVALID_DISPLAY_NAME

    env_bad_meta = _sample_bbp_rich_envelope()
    env_bad_meta["payload"]["metadata"]["note"] = "meta\udfff"
    with pytest.raises(RegistryValidationError) as reg_meta_exc:
        DeviceRegistrationInput.from_bbp_manifest(env_bad_meta)
    assert reg_meta_exc.value.code == RegistryErrorCode.INVALID_CAPABILITIES


def test_commands_v2_and_network_ssid_reject_control_chars_and_whitespace() -> None:
    """commands_v2 键名禁止控制符与空白；network_ssid 禁止控制符。"""
    for bad_cmd in ("cmd\n\x00bad", "cmd bad", " cmd", "cmd\tname", "cmd\x7f"):
        env = _sample_bbp_rich_envelope()
        env["payload"]["commands_v2"][bad_cmd] = {"description": "非法命令"}
        with pytest.raises(RegistryValidationError) as exc_info:
            DeviceRegistrationInput.from_bbp_manifest(env)
        assert exc_info.value.code == RegistryErrorCode.INVALID_COMMANDS

    for bad_ssid in ("My\x00WiFi", "My\nWiFi", "My\rWiFi", "My\x7fWiFi", 12345):
        with pytest.raises(RegistryValidationError) as ssid_exc:
            validate_network_ssid(bad_ssid)
        assert ssid_exc.value.code == RegistryErrorCode.INVALID_TUNNEL_CONFIG

    assert validate_network_ssid("  Home_WiFi-5G  ") == "Home_WiFi-5G"
    assert validate_network_ssid("   ") is None
    assert validate_network_ssid(None) is None


def test_wasm_capabilities_supports_native_device_md_and_legacy_types() -> None:
    """WasmCapabilities 同时兼容原生 DEVICE.md 的 str/int 与既有 bool/list[str] 格式。"""
    caps_native, _, _, _ = extract_capabilities_and_views(
        {
            "wasm": {
                "enabled": True,
                "api": "1.0",
                "budget_kb": 64,
                "device_dir": "/apps",
                "api_command": "app.api",
                "api_file": "api.capabilities.json",
                "api_parts": 3,
            }
        }
    )
    assert caps_native.wasm is not None
    assert caps_native.wasm.api_command == "app.api"
    assert caps_native.wasm.api_file == "api.capabilities.json"
    assert caps_native.wasm.api_parts == 3

    caps_legacy, _, _, _ = extract_capabilities_and_views(
        {
            "wasm": {
                "enabled": True,
                "api_command": True,
                "api_file": False,
                "api_parts": ["part0", "part1"],
            }
        }
    )
    assert caps_legacy.wasm is not None
    assert caps_legacy.wasm.api_command is True
    assert caps_legacy.wasm.api_file is False
    assert caps_legacy.wasm.api_parts == ("part0", "part1")


def test_deep_nested_container_exceeding_max_depth_raises_validation_error() -> None:
    """超过 32 层嵌套容器（含深层埋入孤立代理项）必须抛出结构化 RegistryValidationError。"""
    deep_surrogate: object = "bad\ud800val"
    deep_plain: object = "ok"
    for _ in range(35):
        deep_surrogate = {"nested": deep_surrogate}
        deep_plain = {"nested": deep_plain}

    for payload_val in (deep_surrogate, deep_plain):
        # 1. commands_v2.optional 超深嵌套拦截
        env_cmd = _sample_bbp_rich_envelope()
        env_cmd["payload"]["commands_v2"]["device.guide"]["optional"] = {"deep": payload_val}
        with pytest.raises(RegistryValidationError) as cmd_exc:
            DeviceRegistrationInput.from_bbp_manifest(env_cmd)
        assert cmd_exc.value.code == RegistryErrorCode.INVALID_COMMANDS
        assert "嵌套深度超限" in cmd_exc.value.message

        # 2. metadata 超深嵌套拦截
        env_meta = _sample_bbp_rich_envelope()
        env_meta["payload"]["metadata"]["deep"] = payload_val
        with pytest.raises(RegistryValidationError) as meta_exc:
            DeviceRegistrationInput.from_bbp_manifest(env_meta)
        assert meta_exc.value.code == RegistryErrorCode.INVALID_CAPABILITIES
        assert "嵌套深度超限" in meta_exc.value.message

        # 3. capabilities 超深嵌套拦截
        with pytest.raises(RegistryValidationError) as cap_exc:
            extract_capabilities_and_views({"extra": {"deep": payload_val}})
        assert cap_exc.value.code == RegistryErrorCode.INVALID_CAPABILITIES
        assert "嵌套深度超限" in cap_exc.value.message
