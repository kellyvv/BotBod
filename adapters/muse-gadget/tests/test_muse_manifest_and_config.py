"""清单契约、配置解析、白名单防护与双层凭据脱敏单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
from botbod_adapter_muse_gadget.config import (
    DEFAULT_API_URL_V2,
    DEFAULT_NOISE_HOST,
    MuseGadgetConfig,
    derive_node_id_from_device_id,
    parse_credentials_json,
)
from botbod_adapter_muse_gadget.errors import sanitize_muse_text
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.manifest import AdapterManifest

ADAPTER_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ADAPTER_ROOT.parents[1]
MANIFEST_PATH = ADAPTER_ROOT / "manifest.json"
MANIFEST_SCHEMA_PATH = REPO_ROOT / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"


def test_manifest_passes_schema_and_adr0006_contract() -> None:
    """manifest.json 必须通过 Draft202012Validator、AdapterManifest 与 ADR-0006 全部边界约束。"""
    manifest_raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    schema = json.loads(MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(manifest_raw)

    model = AdapterManifest.model_validate(manifest_raw)
    assert model.id == "muse-gadget"
    assert model.maturity.value == "companion-sdk"
    assert model.compatible_hub == ">=0.1.0,<0.2.0"
    assert model.entrypoint == "botbod_adapter_muse_gadget:MuseGadgetAdapter"
    assert model.capabilities.async_task is True
    assert model.capabilities.realtime_voice is True
    assert model.capabilities.outbound_mcp is True
    assert model.capabilities.approval_native is True

    cfg_schema = manifest_raw["config_schema"]
    assert cfg_schema["required"] == []
    props = cfg_schema["properties"]
    for secret_key in ("credentials_json", "access_token", "refresh_token", "sdk_token"):
        assert props[secret_key]["writeOnly"] is True

    assert "x_advanced" not in props["node_id"]
    assert "x_advanced" not in props["voice_replies_enabled"]
    for adv_key in (
        "device_display_name",
        "device_id",
        "sdk_token",
        "api_url_v2",
        "noise_host",
        "noise_ws_url_override",
        "allow_custom_endpoints",
        "credentials_state_path",
        "credentials_import_file",
        "connect_timeout_s",
        "request_timeout_s",
        "control_keepalive_interval_s",
        "max_image_bytes",
        "max_voice_note_bytes",
        "voice_half_duplex_gate",
        "trust_env",
    ):
        assert props[adv_key].get("x_advanced") is True


def test_credentials_json_supports_fences_camel_case_and_node_id_derivation() -> None:
    """支持 Markdown 代码围栏、驼峰/蛇形双键名以及由 device_id 自动推导 node_id。"""
    fenced = """```json
    {
      "accessToken": "acc_camel_001",
      "refreshToken": "hatch_refresh:ref_camel_002",
      "deviceId": "hatch-link:02:11:22:A1:B2:C3",
      "sdkToken": "sdk_opt_003"
    }
    ```"""
    parsed = parse_credentials_json(fenced)
    assert parsed["access_token"] == "acc_camel_001"
    assert parsed["refresh_token"] == "hatch_refresh:ref_camel_002"
    assert parsed["node_id"] == "homelink-a1b2c3"
    assert parsed["sdk_token"] == "sdk_opt_003"

    cfg = MuseGadgetConfig.from_mapping({"credentials_json": fenced})
    assert cfg.access_token == "acc_camel_001"
    assert cfg.refresh_token == "hatch_refresh:ref_camel_002"
    assert cfg.node_id == "homelink-a1b2c3"
    assert cfg.api_url_v2 == DEFAULT_API_URL_V2
    assert cfg.noise_host == DEFAULT_NOISE_HOST

    assert derive_node_id_from_device_id("hatch-link:02:00:00:de:ad:be") == "homelink-deadbe"


def test_endpoint_whitelist_and_loopback_proxy_bypass() -> None:
    """默认阻断第三方公网端点防令牌外泄，放行官方白名单与回环地址并自动绕过代理。"""
    official = MuseGadgetConfig.from_mapping({})
    assert official.should_trust_env() is True

    loopback = MuseGadgetConfig.from_mapping(
        {
            "api_url_v2": "http://127.0.0.1:18080",
            "noise_host": "127.0.0.1:18443",
        }
    )
    assert loopback.should_trust_env() is False
    assert loopback.build_noise_ws_url("vm-1") == "ws://127.0.0.1:18443/v1/noise?vm_id=vm-1"

    with pytest.raises(AdapterError) as exc_info:
        MuseGadgetConfig.from_mapping({"api_url_v2": "https://evil.example.com"})
    assert exc_info.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    with pytest.raises(AdapterError):
        MuseGadgetConfig.from_mapping({"noise_host": "evil.example.com"})

    with pytest.raises(AdapterError):
        MuseGadgetConfig.from_mapping({"api_url_v2": "https://user:pass@api.muse.ai"})

    # 严格拦截非回环明文 ws://、非 443 端口、路径/查询注入与非法语法
    for bad_cfg in (
        {"noise_host": "ws://hatch.metaaivm.com"},
        {"noise_host": "ws://hatch.metaaivm.com:8080"},
        {"noise_host": "hatch.metaaivm.com:8443"},
        {"noise_host": "https://hatch.metaaivm.com"},
        {"noise_ws_url_override": "wss://hatch.metaaivm.com:8443/v1/noise"},
        {"noise_ws_url_override": "ws://hatch.metaaivm.com/v1/noise"},
        {"api_url_v2": "https://api.muse.ai/evil?x=1"},
        {"api_url_v2": "https://api.muse.ai:8443"},
        {"api_url_v2": "http://[::1"},
    ):
        with pytest.raises(AdapterError) as bad_exc:
            MuseGadgetConfig.from_mapping(bad_cfg)
        assert bad_exc.value.code == AdapterErrorCode.INVALID_TURN_CONTEXT

    # vm_id 特殊字符必须经 URL 编码防参数注入
    assert (
        loopback.build_noise_ws_url("vm-1&evil=2")
        == "ws://127.0.0.1:18443/v1/noise?vm_id=vm-1%26evil%3D2"
    )

    from botbod_adapter_muse_gadget.pairing.server_protocol import (
        _is_first_party_api,
        _is_first_party_noise,
    )

    assert _is_first_party_api("https://api.muse.ai") is True
    assert _is_first_party_api("https://api.muse.ai:8443") is False
    assert _is_first_party_api("https://evil.api.muse.ai") is False
    assert _is_first_party_noise("hatch.metaaivm.com") is True
    assert _is_first_party_noise("ws://user:pass@evil.muse.ai:9999") is False
    assert _is_first_party_noise("hatch.metaaivm.com:8443") is False

    custom_ok = MuseGadgetConfig.from_mapping(
        {
            "api_url_v2": "https://proxy.example.com",
            "noise_host": "noise-proxy.example.com",
            "allow_custom_endpoints": True,
        }
    )
    assert custom_ok.api_url_v2 == "https://proxy.example.com"


def test_double_layer_redaction_and_repr_never_leaks_secrets() -> None:
    """所有实例级秘密、hatch_refresh、JWT、Bearer 及 repr 摘要均不得泄露任何明文凭据。"""
    acc = "custom_access_secret_98765"
    ref = "hatch_refresh:custom_refresh_bare_54321"
    jwt_val = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.signaturePayloadXYZ"
    cfg = MuseGadgetConfig.from_mapping(
        {
            "access_token": acc,
            "refresh_token": ref,
            "sdk_token": "sdk_secret_token_abc",
            "node_id": "homelink-a1b2c3",
        }
    )

    rep = repr(cfg)
    assert acc not in rep
    assert "custom_refresh_bare_54321" not in rep
    assert "sdk_secret_token_abc" not in rep

    raw_log = (
        f"fail acc={acc} bare=custom_refresh_bare_54321 "
        f"ref={ref} jwt={jwt_val} Authorization: Bearer another_secret_tok"
    )
    sanitized = cfg.sanitize_text(raw_log)
    assert acc not in sanitized
    assert "custom_refresh_bare_54321" not in sanitized
    assert jwt_val not in sanitized
    assert "another_secret_tok" not in sanitized
    assert "***" in sanitized

    direct = sanitize_muse_text(f"err {jwt_val} hatch_refresh:xyz987654")
    assert jwt_val not in direct
    assert "xyz987654" not in direct
