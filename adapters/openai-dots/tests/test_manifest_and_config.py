"""测试 manifest.json 合规性、load_adapters 隔离加载、配置别名脱敏与传输后端切换。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from botbod_adapter_openai_dots import (
    DotsConfig,
    DotsTransport,
    NativeDotsTransport,
    OpenAIDotsAdapter,
    OpenAIDotsConfig,
    SlackDotsTransport,
    TransportCallbackAction,
    TransportCallbackResult,
    TransportMessageResult,
    TransportSendRequest,
    TransportThreadMessage,
    create_adapter,
    register_dots_transport,
    unregister_dots_transport,
)
from botbod_adapter_sdk import (
    AdapterError,
    ApprovalAck,
    ApprovalDecisionInput,
    AsyncQueueEventSink,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    HealthState,
    HealthStatus,
    TurnContext,
    TurnModality,
    discover_adapters,
    load_adapters,
)


def _walk_schema_properties(schema_node: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(schema_node, dict):
        return {}
    props = schema_node.get("properties")
    return props if isinstance(props, dict) else {}


def test_manifest_matches_schema_and_abi_vectors(
    adapter_root: Path,
    manifest_schema: dict[str, Any],
    abi_vectors: dict[str, Any],
) -> None:
    """校验 manifest.json 符合 Schema、测试向量基线与涉密字段 writeOnly 规则。"""
    manifest_path = adapter_root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    jsonschema.validate(instance=manifest, schema=manifest_schema)

    expected = next(
        item for item in abi_vectors["valid_manifests"] if item["id"] == "openai-dots"
    )
    for key in (
        "schema_version",
        "id",
        "display_name",
        "version",
        "maturity",
        "compatible_hub",
        "capabilities",
    ):
        assert manifest[key] == expected[key]

    assert manifest["maturity"] == "bridge-hybrid"
    assert manifest["entrypoint"] == "botbod_adapter_openai_dots.adapter:OpenAIDotsAdapter"

    props = _walk_schema_properties(manifest.get("config_schema"))
    for secret_key in ("bot_token", "signing_secret", "verification_token", "native_api_key"):
        assert secret_key in props
        assert props[secret_key].get("writeOnly") is True


def test_load_adapters_discovers_and_instantiates_openai_dots(repo_root: Path) -> None:
    """校验通过 SDK 插件加载器发现并动态实例化 openai-dots，且不触发循环或碰撞错误。"""
    adapters_root = repo_root / "adapters"
    discovery = discover_adapters(adapters_root, hub_version="0.1.0")
    found_ids = {item.manifest.id for item in discovery.valid}
    assert "openai-dots" in found_ids

    loaded_result = load_adapters(adapters_root, hub_version="0.1.0")
    dots_loaded = next(
        (item for item in loaded_result.loaded if item.manifest.id == "openai-dots"),
        None,
    )
    assert dots_loaded is not None
    assert issubclass(dots_loaded.adapter_cls, BotAdapter)
    instance = dots_loaded.adapter_cls()
    assert isinstance(instance, BotAdapter)


def test_direct_import_without_conftest_sdk_path(adapter_root: Path, tmp_path: Path) -> None:
    """验证脱离仓库根目录且不依赖 conftest 时，直接导入插件源码包仍可自动触发双路径绑定。"""
    adapter_src = str(adapter_root / "src")
    code = (
        "import sys; "
        f"sys.path.insert(0, {adapter_src!r}); "
        "import botbod_adapter_openai_dots as pkg; "
        "import botbod_adapter_sdk as sdk; "
        "assert pkg.OpenAIDotsAdapter is not None; "
        "assert sdk.BotAdapter is not None; "
        "assert issubclass(pkg.OpenAIDotsAdapter, sdk.BotAdapter)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"独立导入失败: {proc.stderr}"


def test_config_aliases_and_secret_redaction() -> None:
    """校验全部黑盒配置键别名归一化，并确认字符串表示彻底屏蔽敏感凭据原文。"""
    secret_tok = "xoxb-unit-test-secret-token-987654"
    signing_sec = "signing-secret-plain-value-abcdef"
    verify_tok = "verify-token-secret-123456"
    native_key = "sk_native_dots_key_1234567890"

    cfg = DotsConfig.model_validate(
        {
            "slack_api_base": "http://127.0.0.1:19999",
            "default_channel": "C_DOTS_MAIN",
            "allowed_channels": ["C_DOTS_MAIN", "C_DOTS_ALT", "C_DOTS_MAIN"],
            "self_bot_user_id": "U_SELF_BOT_01",
            "bot_token": secret_tok,
            "signing_secret": signing_sec,
            "verification_token": verify_tok,
            "native_api_key": native_key,
            "transport_backend": "slack",
        }
    )

    assert isinstance(cfg, OpenAIDotsConfig)
    assert cfg.slack_api_base_url == "http://127.0.0.1:19999"
    assert cfg.slack_api_base == "http://127.0.0.1:19999"
    assert cfg.default_channel_id == "C_DOTS_MAIN"
    assert cfg.default_channel == "C_DOTS_MAIN"
    assert cfg.allowed_channel_ids == ["C_DOTS_MAIN", "C_DOTS_ALT"]
    assert cfg.self_user_id == "U_SELF_BOT_01"
    assert cfg.self_bot_user_id == "U_SELF_BOT_01"

    rendered = f"{repr(cfg)}\n{str(cfg)}\n{json.dumps(cfg.to_redacted_dict())}"
    for leaked in (secret_tok, signing_sec, verify_tok, native_key):
        assert leaked not in rendered


async def test_transport_backend_hot_swap_without_core_changes() -> None:
    """TC-F25-L1-05：验证配置切换 DotsTransport 后端与自定义传输注册表，不改核心编排逻辑。"""
    # 1. 默认 slack_bridge / slack 别名实例化 SlackDotsTransport
    slack_adapter = create_adapter(
        {
            "transport_backend": "slack_bridge",
            "bot_token": "xoxb-test-123456",
            "signing_secret": "secret-123456",
        }
    )
    assert isinstance(slack_adapter.transport, SlackDotsTransport)
    await slack_adapter.close()

    # 2. 切换 native 后端实例化 NativeDotsTransport 并通过本地 MockTransport 完整闭环
    captured_requests: list[dict[str, Any]] = []

    def _native_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {"method": request.method, "url": str(request.url), "body": request.content.decode()}
        )
        return httpx.Response(
            200,
            json={"message_id": "nat_msg_01", "thread_id": "nat_thread_01"},
        )

    native_adapter = OpenAIDotsAdapter(
        {
            "transport_backend": "native",
            "native_api_base_url": "https://api.example.invalid",
            "native_api_key": "sk_native_dots_999999",
        },
        http_transport=httpx.MockTransport(_native_handler),
    )
    assert isinstance(native_adapter.transport, NativeDotsTransport)
    health = await native_adapter.health_check()
    assert health.healthy is True

    sink = AsyncQueueEventSink()
    await native_adapter.subscribe_events(sink)
    ack = await native_adapter.dispatch_turn(
        TurnContext(
            turn_id="turn-native-1",
            node_id="node-1",
            bot_id="openai-dots",
            session_id="sess-native-1",
            modality=TurnModality.TEXT,
            text="使用原生后端发送测试",
        )
    )
    assert ack.accepted is True
    assert len(captured_requests) == 1
    assert "/v1/dots/messages" in captured_requests[0]["url"]
    await native_adapter.close()

    # 3. 注册自定义内存传输后端热切换
    class _InMemoryCustomTransport(DotsTransport):
        backend_name = "custom_mem"

        def __init__(self, config: OpenAIDotsConfig) -> None:
            self.config = config
            self.sent: list[TransportSendRequest] = []

        async def health_check(self) -> HealthStatus:
            return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=0.1, detail="ok")

        async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
            self.sent.append(req)
            return TransportMessageResult(
                remote_message_id="mem_1",
                thread_ref="th_mem_1",
                channel_ref="mem_ch",
                accepted_at_ms=100,
            )

        async def fetch_thread_context(
            self,
            channel_ref: str,
            thread_ref: str,
            *,
            oldest: str | None = None,
            limit: int = 50,
        ) -> list[TransportThreadMessage]:
            return []

        async def verify_and_parse_callback(
            self,
            headers: Mapping[str, str],
            raw_body: bytes | str,
        ) -> TransportCallbackResult:
            return TransportCallbackResult(
                action=TransportCallbackAction.MESSAGE,
                event_id="ev_mem_1",
                channel_ref="mem_ch",
                thread_ref="th_mem_1",
                text="来自自定义传输的回复",
            )

        async def submit_approval_feedback(
            self,
            approval_id: str,
            decision: ApprovalDecisionInput,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> ApprovalAck:
            return ApprovalAck(accepted=True, approval_id=approval_id)

        async def cancel_remote_task(
            self,
            task_id: str,
            *,
            channel_ref: str | None = None,
            thread_ref: str | None = None,
        ) -> CancelAck:
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

    register_dots_transport("custom_mem_test", _InMemoryCustomTransport)
    try:
        custom_adapter = create_adapter({"transport_backend": "custom_mem_test"})
        custom_sink = AsyncQueueEventSink()
        await custom_adapter.subscribe_events(custom_sink)
        await custom_adapter.dispatch_turn(
            TurnContext(
                turn_id="turn-custom-1",
                node_id="node-custom",
                bot_id="openai-dots",
                session_id="sess-custom-1",
                modality=TurnModality.TEXT,
                text="自定义后端测试",
            )
        )
        status, body = await custom_adapter.handle_slack_event({}, b"{}")
        assert status == 200
        assert body["accepted"] is True
        events = custom_sink.drain()
        assert any(ev.event_type == "text_delta" for ev in events)
        await custom_adapter.close()
    finally:
        unregister_dots_transport("custom_mem_test")


def test_unknown_transport_backend_raises_adapter_error() -> None:
    """配置未知传输后端时抛出标准化 INVALID_TURN_CONTEXT 异常。"""
    with pytest.raises(AdapterError) as exc_info:
        create_adapter({"transport_backend": f"unknown_{uuid.uuid4().hex[:6]}"})
    assert exc_info.value.code == "INVALID_TURN_CONTEXT"


def test_blank_primary_config_keys_do_not_shadow_valid_aliases() -> None:
    """验证主配置字段为空白字符串时不会屏蔽有效的别名回退，全空白则回落默认安全值。"""
    cfg = OpenAIDotsConfig.model_validate(
        {
            "slack_api_base_url": "   \t ",
            "slack_api_base": "http://127.0.0.1:18080",
            "default_channel_id": "  ",
            "default_channel": "C_ALIAS_MAIN",
            "allowed_channel_ids": "  ",
            "allowed_channels": ["C_ALIAS_MAIN", "C_ALIAS_SUB"],
        }
    )
    assert cfg.slack_api_base_url == "http://127.0.0.1:18080"
    assert cfg.default_channel_id == "C_ALIAS_MAIN"
    assert cfg.allowed_channel_ids == ["C_ALIAS_MAIN", "C_ALIAS_SUB"]

    fallback_cfg = OpenAIDotsConfig.model_validate(
        {
            "slack_api_base_url": "   ",
            "default_channel_id": "   ",
            "allowed_channel_ids": "  , ",
        }
    )
    assert fallback_cfg.slack_api_base_url == "https://slack.com/api"
    assert fallback_cfg.default_channel_id is None
    assert fallback_cfg.allowed_channel_ids == []


async def test_native_transport_concurrent_session_lock_creates_single_thread_root() -> None:
    """验证 NativeDotsTransport 在 5 路同新 session_id 并发下仅创建 1 条首贴，其余全部复用线程。"""
    requests_seen: list[dict[str, Any]] = []
    counter = 0

    async def _native_handler(request: httpx.Request) -> httpx.Response:
        nonlocal counter
        counter += 1
        body = json.loads(request.content.decode("utf-8"))
        if "thread_id" not in body:
            await asyncio.sleep(0.02)
        resolved_thread = body.get("thread_id") or f"nat_thread_{counter}"
        requests_seen.append(body)
        return httpx.Response(
            200,
            json={"message_id": f"nat_msg_{counter}", "thread_id": resolved_thread},
        )

    adapter = OpenAIDotsAdapter(
        {
            "transport_backend": "native",
            "native_api_base_url": "https://api.example.invalid",
            "native_api_key": "raw-native-secret-concurrent-test",
        },
        http_transport=httpx.MockTransport(_native_handler),
    )

    acks = await asyncio.gather(
        *[
            adapter.dispatch_turn(
                TurnContext(
                    turn_id=f"t-nat-conc-{idx}",
                    node_id="node-nat",
                    bot_id="openai-dots",
                    session_id="sess-nat-conc-1",
                    modality=TurnModality.TEXT,
                    text=f"原生并发测试 {idx}",
                )
            )
            for idx in range(5)
        ]
    )
    assert all(ack.accepted for ack in acks)
    assert len(requests_seen) == 5
    root_requests = [item for item in requests_seen if "thread_id" not in item]
    child_requests = [item for item in requests_seen if "thread_id" in item]
    assert len(root_requests) == 1
    assert len(child_requests) == 4
    assert all(item["thread_id"] == "nat_thread_1" for item in child_requests)
    await adapter.close()
