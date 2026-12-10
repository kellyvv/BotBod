"""F23 清单契约、动态加载、能力位拒止与配置/异常全链路脱敏测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from botbod_adapter_grok_bot import GrokBotAdapter, GrokBotConfig, create_adapter
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.manifest import (
    discover_adapters,
    load_adapter_entrypoint,
    load_manifest_file,
)
from botbod_adapter_sdk.models import BotAdapter, HealthState, VoiceCodec, VoiceSessionInput
from jsonschema import Draft202012Validator


def test_manifest_conforms_to_abi_schema_and_writeonly_rules(
    repo_root: Path,
    adapter_dir: Path,
) -> None:
    """UT-F23-01：manifest.json 严格符合 ABI Schema、能力位向量及敏感字段 writeOnly 规范。"""
    schema_path = repo_root / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
    manifest_path = adapter_dir / "manifest.json"

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))

    validator = Draft202012Validator(schema)
    errors = list(validator.iter_errors(manifest_raw))
    assert not errors, [e.message for e in errors]

    assert manifest_raw["id"] == "grok-bot"
    assert manifest_raw["display_name"] == "xAI Grok Bot"
    assert manifest_raw["maturity"] == "native"
    assert manifest_raw["compatible_hub"] == ">=0.1.0,<0.2.0"
    assert manifest_raw["capabilities"] == {
        "async_task": True,
        "realtime_voice": False,
        "outbound_mcp": True,
        "approval_native": True,
    }

    props: dict[str, Any] = manifest_raw["config_schema"]["properties"]
    assert props["webhook_auth_mode"]["enum"] == ["standard_webhook", "bearer"]
    assert props["webhook_auth_mode"]["default"] == "standard_webhook"

    sensitive_fields = (
        "api_key",
        "webhook_secret",
        "webhook_bearer_token",
        "bearer_token",
        "secondary_secret",
        "webhook_secondary_secret",
        "slack_bot_token",
        "slack_signing_secret",
        "slack_verification_token",
    )
    for field_name in sensitive_fields:
        assert field_name in props
        assert props[field_name].get("writeOnly") is True


def test_discover_and_load_entrypoint_returns_valid_bot_adapter(
    repo_root: Path,
    adapter_dir: Path,
    primary_secret: str,
) -> None:
    """校验 discover_adapters 与 load_adapter_entrypoint 能动态加载并实例化 GrokBotAdapter。"""
    adapters_root = repo_root / "adapters"
    discovery = discover_adapters(adapters_root, hub_version="0.1.0")
    found_ids = {item.manifest.id: item for item in discovery.valid}
    assert "grok-bot" in found_ids

    manifest = load_manifest_file(adapter_dir / "manifest.json")
    loaded_cls = load_adapter_entrypoint(manifest, adapter_dir=adapter_dir)
    assert issubclass(loaded_cls, BotAdapter)
    assert loaded_cls is GrokBotAdapter

    instance = create_adapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        }
    )
    assert isinstance(instance, BotAdapter)
    assert isinstance(instance, GrokBotAdapter)


async def test_open_voice_stream_rejected_with_unsupported_capability(
    primary_secret: str,
) -> None:
    """UT-F23-02：realtime_voice=false 时调用 open_voice_stream 必须抛出 UNSUPPORTED_CAPABILITY。"""
    adapter = create_adapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
        }
    )
    try:
        session = VoiceSessionInput(
            session_id="vs-grok-01",
            node_id="esp32-desk-01",
            sample_rate=24000,
            channels=1,
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )
        with pytest.raises(AdapterError) as exc_info:
            await adapter.open_voice_stream(session)
        assert exc_info.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY
    finally:
        await adapter.close()


async def test_health_check_and_full_secret_redaction(
    primary_secret: str,
    secondary_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-F23-03：健康检查、环境变量回退优先级、__repr__ 与错误消息全程脱敏不漏密钥。"""
    slack_tok = "xoxb-super-secret-grok-9999999"
    slack_sig = "slack-signing-secret-abcdef123456"
    api_key = "sk_grok_secret_key_abcdef123456"

    cfg = GrokBotConfig.from_mapping(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": primary_secret,
            "webhook_secondary_secret": secondary_secret,
            "api_key": api_key,
            "slack_bot_token": slack_tok,
            "slack_signing_secret": slack_sig,
        }
    )
    cfg_repr = repr(cfg)
    redacted = cfg.redacted_dict()
    for leaked in (primary_secret, secondary_secret, slack_tok, slack_sig, api_key):
        assert leaked not in cfg_repr
        assert leaked not in json.dumps(redacted)

    ready_adapter = GrokBotAdapter(cfg)
    try:
        adapter_repr = repr(ready_adapter)
        assert primary_secret not in adapter_repr
        assert slack_tok not in adapter_repr
        status = await ready_adapter.health_check()
        assert status.healthy is True
        assert status.status == HealthState.OK
        assert primary_secret not in status.detail
    finally:
        await ready_adapter.close()

    # 显式传入空字符串时不得被环境变量回退覆盖
    monkeypatch.setenv("BOTBOD_GROK_WEBHOOK_SECRET", primary_secret)
    unready_adapter = GrokBotAdapter(
        {
            "webhook_url": "https://grok.example.invalid/webhook",
            "webhook_secret": "",
        }
    )
    try:
        bad_status = await unready_adapter.health_check()
        assert bad_status.healthy is False
        assert bad_status.status == HealthState.UNAVAILABLE
        assert primary_secret not in bad_status.detail
    finally:
        await unready_adapter.close()


def test_config_timeout_lower_bound_and_validation_error_strips_input(
    primary_secret: str,
) -> None:
    """校验 timeout_s>=0.1 边界及配置校验异常剥离 input_value，绝不泄露明文凭据。"""
    with pytest.raises(AdapterError) as low_exc:
        GrokBotConfig.from_mapping({"timeout_s": 0.05})
    assert low_exc.value.code == AdapterErrorCode.PROTOCOL_ERROR

    ok_cfg = GrokBotConfig.from_mapping({"timeout_s": 0.1, "webhook_secret": primary_secret})
    assert ok_cfg.timeout_s == 0.1

    leaked_list_tok = "RawSecretInList998877"
    leaked_xai_tok = "xai-SecretInList1234567890"
    with pytest.raises(AdapterError) as type_exc:
        GrokBotConfig.from_mapping(
            {
                "slack_bot_token": [leaked_list_tok],
                "api_key": [leaked_xai_tok],
            }
        )
    assert type_exc.value.code == AdapterErrorCode.PROTOCOL_ERROR
    assert leaked_list_tok not in type_exc.value.message
    assert leaked_xai_tok not in type_exc.value.message


def test_config_repr_and_redacted_dict_mask_url_query_params_and_xai_keys(
    primary_secret: str,
    secondary_secret: str,
) -> None:
    """校验 __repr__ 与 redacted_dict 对 URL 查询参数（?key=）及 xai- 密钥的脱敏。"""
    xai_key = "xai-RealXAIGrokSecretKey9876543210abcdef"
    query_secret = "QueryParamSecretValue556677"
    sec_query = "SecondaryQueryVal998877"
    cfg = GrokBotConfig.from_mapping(
        {
            "webhook_url": (
                f"https://grok.example.com/hook?api_key={xai_key}"
                f"&key={query_secret}&secondary_secret={sec_query}"
            ),
            "api_base_url": f"https://api.x.ai/v1?token={xai_key}&key={query_secret}",
            "slack_api_base": f"https://slack.example.com?key={query_secret}",
            "webhook_secret": primary_secret,
            "secondary_secret": secondary_secret,
            "api_key": xai_key,
        }
    )
    rendered = repr(cfg)
    as_json = json.dumps(cfg.redacted_dict(), ensure_ascii=False)
    for secret_piece in (
        primary_secret,
        secondary_secret,
        xai_key,
        query_secret,
        sec_query,
    ):
        assert secret_piece not in rendered
        assert secret_piece not in as_json
    assert "key=***" in rendered


def test_webhook_auth_mode_auto_normalization_and_env_fallback(
    primary_secret: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验 webhook_auth_mode 自动归一、环境变量回退、别名兼容与显式优先边界。"""
    monkeypatch.delenv("BOTBOD_GROK_WEBHOOK_AUTH_MODE", raising=False)
    monkeypatch.delenv("BOTBOD_GROK_WEBHOOK_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("BOTBOD_GROK_WEBHOOK_SECRET", raising=False)

    # 1. 默认无凭据时保持 standard_webhook
    default_cfg = GrokBotConfig.from_mapping({})
    assert default_cfg.webhook_auth_mode == "standard_webhook"

    # 2. 未显式指定模式且仅传非空 webhook_bearer_token 时自动归一为 bearer
    auto_cfg = GrokBotConfig.from_mapping(
        {
            "webhook_url": "https://grok.example.invalid/routine",
            "webhook_bearer_token": "  grok_routine_bearer_tok_123456  ",
        }
    )
    assert auto_cfg.webhook_auth_mode == "bearer"
    assert auto_cfg.webhook_bearer_token == "grok_routine_bearer_tok_123456"

    # 3. 通过别名 bearer_token 传入同样触发自动归一，直接实例化亦生效
    alias_cfg = GrokBotConfig.from_mapping({"bearer_token": "grok_alias_bearer_tok_654321"})
    assert alias_cfg.webhook_auth_mode == "bearer"
    assert alias_cfg.webhook_bearer_token == "grok_alias_bearer_tok_654321"

    direct_cfg = GrokBotConfig(webhook_bearer_token="grok_direct_bearer_tok_888888")
    assert direct_cfg.webhook_auth_mode == "bearer"

    # 4. 同时提供主键与别名时主键优先
    both_tok_cfg = GrokBotConfig.from_mapping(
        {
            "bearer_token": "alias_should_lose_111111",
            "webhook_bearer_token": "canonical_should_win_222222",
        }
    )
    assert both_tok_cfg.webhook_bearer_token == "canonical_should_win_222222"

    # 5. 同时提供 webhook_bearer_token 与 webhook_secret 且未显式指定模式时保持 standard_webhook
    dual_cfg = GrokBotConfig.from_mapping(
        {
            "webhook_secret": primary_secret,
            "webhook_bearer_token": "grok_dual_bearer_tok_123456",
        }
    )
    assert dual_cfg.webhook_auth_mode == "standard_webhook"

    # 6. 显式传入 webhook_auth_mode="standard_webhook" 时不被自动覆盖为 bearer
    explicit_std_cfg = GrokBotConfig.from_mapping(
        {
            "webhook_auth_mode": "standard_webhook",
            "webhook_bearer_token": "grok_explicit_std_tok_123456",
        }
    )
    assert explicit_std_cfg.webhook_auth_mode == "standard_webhook"

    # 7. 仅通过环境变量提供 BOTBOD_GROK_WEBHOOK_BEARER_TOKEN 时自动归一为 bearer
    monkeypatch.setenv("BOTBOD_GROK_WEBHOOK_BEARER_TOKEN", "env_bearer_tok_987654321")
    env_auto_cfg = GrokBotConfig.from_mapping({})
    assert env_auto_cfg.webhook_auth_mode == "bearer"
    assert env_auto_cfg.webhook_bearer_token == "env_bearer_tok_987654321"

    # 8. 显式传入空串清空令牌不得被环境变量覆盖，且回到 standard_webhook
    clear_tok_cfg = GrokBotConfig.from_mapping({"webhook_bearer_token": ""})
    assert clear_tok_cfg.webhook_bearer_token == ""
    assert clear_tok_cfg.webhook_auth_mode == "standard_webhook"

    # 9. 环境变量显式指定 BOTBOD_GROK_WEBHOOK_AUTH_MODE="standard_webhook" 阻止自动切换
    monkeypatch.setenv("BOTBOD_GROK_WEBHOOK_AUTH_MODE", "standard_webhook")
    env_std_cfg = GrokBotConfig.from_mapping({})
    assert env_std_cfg.webhook_auth_mode == "standard_webhook"
    assert env_std_cfg.webhook_bearer_token == "env_bearer_tok_987654321"

    # 10. 环境变量显式指定 BOTBOD_GROK_WEBHOOK_AUTH_MODE="BEARER" 支持规范化小写
    monkeypatch.setenv("BOTBOD_GROK_WEBHOOK_AUTH_MODE", "  BEARER ")
    env_bearer_cfg = GrokBotConfig.from_mapping({"webhook_secret": primary_secret})
    assert env_bearer_cfg.webhook_auth_mode == "bearer"

    # 11. 非法鉴权模式抛 PROTOCOL_ERROR
    with pytest.raises(AdapterError) as bad_mode_exc:
        GrokBotConfig.from_mapping({"webhook_auth_mode": "basic"})
    assert bad_mode_exc.value.code == AdapterErrorCode.PROTOCOL_ERROR


async def test_bearer_token_redaction_and_health_check() -> None:
    """校验 webhook_bearer_token 与 bearer_token 在配置、文本、URL 及健康检查中全链路脱敏。"""
    from botbod_adapter_grok_bot.redaction import redact_grok_text

    bearer_tok = "grok_desktop_routine_secret_9876543210abcdef"
    alias_tok = "grok_alias_routine_secret_1122334455667788"

    cfg = GrokBotConfig.from_mapping(
        {
            "webhook_url": (
                f"https://grok.example.invalid/routine?webhook_bearer_token={bearer_tok}"
                f"&bearer_token={alias_tok}"
            ),
            "webhook_bearer_token": bearer_tok,
        }
    )
    assert cfg.webhook_auth_mode == "bearer"

    rendered_cfg = repr(cfg)
    redacted_json = json.dumps(cfg.redacted_dict(), ensure_ascii=False)
    for leaked in (bearer_tok, alias_tok):
        assert leaked not in rendered_cfg
        assert leaked not in redacted_json
    assert cfg.redacted_dict()["webhook_bearer_token"] == "***"

    # 文本键值对、明文回显及 URL 编码形态均全量脱敏
    raw_log = (
        f'webhook_bearer_token="{bearer_tok}" bearer_token={alias_tok} '
        f"raw={bearer_tok} Authorization: Bearer {bearer_tok}"
    )
    cleaned_log = redact_grok_text(raw_log, config=cfg)
    assert bearer_tok not in cleaned_log
    assert alias_tok not in cleaned_log

    # 非法类型校验异常绝不泄露原令牌
    with pytest.raises(AdapterError) as type_exc:
        GrokBotConfig.from_mapping({"webhook_bearer_token": [bearer_tok]})
    assert type_exc.value.code == AdapterErrorCode.PROTOCOL_ERROR
    assert bearer_tok not in type_exc.value.message

    # Bearer 模式健康检查：凭据就绪返回 OK，缺令牌或 URL 返回 UNAVAILABLE
    ready_adapter = GrokBotAdapter(cfg)
    try:
        assert bearer_tok not in repr(ready_adapter)
        ok_status = await ready_adapter.health_check()
        assert ok_status.healthy is True
        assert ok_status.status == HealthState.OK
        assert bearer_tok not in ok_status.detail
    finally:
        await ready_adapter.close()

    missing_tok_adapter = GrokBotAdapter(
        {
            "webhook_auth_mode": "bearer",
            "webhook_url": "https://grok.example.invalid/routine",
            "webhook_bearer_token": "",
        }
    )
    try:
        bad_status = await missing_tok_adapter.health_check()
        assert bad_status.healthy is False
        assert bad_status.status == HealthState.UNAVAILABLE
        assert "webhook_bearer_token" in bad_status.detail
    finally:
        await missing_tok_adapter.close()
