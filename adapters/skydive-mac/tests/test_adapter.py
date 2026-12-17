"""skydive-mac 独立北向适配器全离线单元测试。"""

from __future__ import annotations

import asyncio
import inspect
import json
import plistlib
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import jsonschema
import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_ADAPTER_ROOT = _TESTS_DIR.parent
_ADAPTER_SRC = _ADAPTER_ROOT / "src"
_REPO_ROOT = _ADAPTER_ROOT.parent.parent

for _entry in (str(_ADAPTER_SRC), str(_REPO_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    import adapters._sdk  # noqa: F401

from botbod_adapter_sdk import (  # noqa: E402
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    CancelFinalState,
    EventType,
    HealthState,
    OutboundEvent,
    RiskLevel,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)
from botbod_adapter_skydive_mac import (  # noqa: E402
    MAX_PROMPT_UTF8_BYTES,
    READ_ONLY_GUARDRAIL,
    HostCallError,
    ReverseWsHostTransport,
    SkydiveAction,
    SkydiveMacAdapter,
    SkydiveMacConfig,
    SkydiveTransport,
    StdioHostTransport,
    classify_turn,
    evaluate_prompt,
)
from botbod_adapter_skydive_mac.relay import (  # noqa: E402
    build_local_rejection,
    load_edge_token,
    validate_hub_ws_url,
)

RequestHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]


@dataclass(slots=True)
class RecordedCall:
    op: str
    params: dict[str, Any]
    timeout_s: float


class FakeSkydiveTransport(SkydiveTransport):
    """用于离线单元测试的可编程假传输层。"""

    def __init__(self) -> None:
        self._connected = False
        self._event_handler: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None
        self.handlers: dict[str, RequestHandler] = {}
        self.calls: list[RecordedCall] = []
        self.closed = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def on(self, op: str, handler: RequestHandler) -> None:
        self.handlers[op] = handler

    async def start(
        self,
        event_handler: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    ) -> None:
        if event_handler is not None:
            self._event_handler = event_handler
        self._connected = True

    async def push_event(self, frame: dict[str, Any]) -> None:
        assert self._event_handler is not None, "尚未通过 start 注册事件处理器"
        result = self._event_handler(frame)
        if inspect.isawaitable(result):
            await result

    async def request(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        copied = dict(params) if params else {}
        self.calls.append(RecordedCall(op=op, params=copied, timeout_s=timeout_s))
        handler = self.handlers.get(op)
        if handler is None:
            return {"ok": True}
        outcome = handler(copied)
        if inspect.isawaitable(outcome):
            return await outcome
        return outcome

    async def close(self) -> None:
        self._connected = False
        self.closed = True


def _make_turn(
    text: str | None = None,
    *,
    node_id: str = "node-mac-01",
    session_id: str = "sess-01",
    turn_id: str | None = None,
    user_intent_summary: str | None = None,
) -> TurnContext:
    return TurnContext(
        turn_id=turn_id or f"turn-{uuid.uuid4().hex[:8]}",
        node_id=node_id,
        bot_id="skydive-mac",
        session_id=session_id,
        modality=TurnModality.TEXT,
        text=text,
        user_intent_summary=user_intent_summary,
    )


async def _wait_event(
    sink: AsyncQueueEventSink,
    *,
    predicate: Callable[[OutboundEvent], bool] | None = None,
    timeout: float = 2.0,
) -> OutboundEvent:
    async def _loop() -> OutboundEvent:
        while True:
            ev = await sink.get()
            if predicate is None or predicate(ev):
                return ev

    return await asyncio.wait_for(_loop(), timeout=timeout)


async def _collect_until(
    sink: AsyncQueueEventSink,
    predicate: Callable[[list[OutboundEvent]], bool],
    *,
    timeout: float = 2.0,
) -> list[OutboundEvent]:
    events: list[OutboundEvent] = []

    async def _loop() -> list[OutboundEvent]:
        while not predicate(events):
            events.append(await sink.get())
        return events

    return await asyncio.wait_for(_loop(), timeout=timeout)


def test_manifest_matches_schema_and_compliance() -> None:
    schema_path = _REPO_ROOT / "spec" / "adapter-abi" / "v1" / "manifest.schema.json"
    manifest_path = _ADAPTER_ROOT / "manifest.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    jsonschema.Draft202012Validator(schema).validate(manifest)

    assert manifest["schema_version"] == "1.0"
    assert manifest["id"] == "skydive-mac"
    assert manifest["display_name"] == "Skydive for Mac"
    assert manifest["version"] == "0.1.0"
    assert manifest["maturity"] == "companion-sdk"
    assert manifest["compatible_hub"] == ">=0.1.0,<0.2.0"
    assert manifest["entrypoint"] == "botbod_adapter_skydive_mac:SkydiveMacAdapter"
    assert manifest["capabilities"] == {
        "async_task": True,
        "realtime_voice": False,
        "outbound_mcp": False,
        "approval_native": True,
        "session_wake": True,
        "edge_bridge": True,
    }
    assert manifest["config_schema"]["additionalProperties"] is False
    assert "auto_build_hint" not in manifest["config_schema"]["properties"]
    assert manifest["author"] == "BotBod Contributors"
    assert manifest["license"] == "Apache-2.0"

    raw_lower = manifest_path.read_text(encoding="utf-8").lower()
    assert "private key" not in raw_lower


@pytest.mark.parametrize(
    "bad_socket",
    [
        "http://127.0.0.1:8080",
        "https://example.com/hook",
        "ws://127.0.0.1:9000",
        "wss://example.com/ws",
        "tcp://127.0.0.1:7000",
        "unix://remote-host/tmp/a.sock",
        "relative/path.sock",
        "/tmp/bad\npath.sock",
        "/tmp/../etc/passwd",
    ],
)
def test_config_rejects_remote_urls_and_invalid_socket_paths(bad_socket: str) -> None:
    with pytest.raises(AdapterError) as exc_info:
        SkydiveMacConfig.from_mapping({"socket_path": bad_socket}, env={})
    assert exc_info.value.code == AdapterErrorCode.PERMISSION_DENIED


@pytest.mark.parametrize(
    "bad_key,bad_val",
    [
        ("token", "abc123"),
        ("password", "hunter2"),
        ("api_key", "sk-test123456"),
        ("secret", "topsecret"),
        ("apiKey", ""),
        ("accessToken", "xyz"),
    ],
)
def test_config_rejects_forbidden_credential_keys(bad_key: str, bad_val: str) -> None:
    with pytest.raises(AdapterError) as exc_info:
        SkydiveMacConfig.from_mapping({bad_key: bad_val}, env={})
    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID


def test_config_rejects_newline_binary_path_and_supports_env_fallback() -> None:
    with pytest.raises(AdapterError):
        SkydiveMacConfig.from_mapping({"host_binary_path": "/tmp/a\nb"}, env={})

    cfg = SkydiveMacConfig.from_mapping(
        {"reply_mode": "panel"},
        env={
            "BOTBOD_SKYDIVE_MAC_TRANSPORT_MODE": "unix_socket",
            "BOTBOD_SKYDIVE_MAC_SOCKET_PATH": "unix:///tmp/skydive-test.sock",
            "BOTBOD_SKYDIVE_MAC_REPLY_MODE": "shortcut",
            "BOTBOD_SKYDIVE_MAC_KEEP_OPEN": "false",
            "BOTBOD_SKYDIVE_MAC_TASK_TIMEOUT_S": "120",
        },
    )
    assert cfg.transport_mode == "unix_socket"
    assert cfg.socket_path == Path("/tmp/skydive-test.sock")
    assert cfg.reply_mode == "panel"
    assert cfg.keep_open is False
    assert cfg.task_timeout_s == 120.0
    assert cfg.host_bundle_id == "com.openai.codex"
    assert cfg.skydive_bundle_id == "com.openai.sky.dive"
    assert cfg.team_identifier == "2DC432GLL2"


async def test_config_violation_does_not_crash_init_unless_fail_fast() -> None:
    adapter = SkydiveMacAdapter(config={"api_key": "sk-secret999"}, env={})
    health = await adapter.health_check()
    assert health.healthy is False
    assert health.status == HealthState.UNAVAILABLE
    assert "sk-secret999" not in health.detail

    with pytest.raises(AdapterError) as exc_info:
        await adapter.dispatch_turn(_make_turn("查看状态"))
    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID

    with pytest.raises(AdapterError):
        SkydiveMacAdapter(config={"api_key": "sk-secret999"}, env={}, fail_fast=True)


async def test_health_check_ok_degraded_unavailable() -> None:
    transport = FakeSkydiveTransport()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)

    try:
        transport.on("health", lambda _: {"ready": True, "detail": "一切正常"})
        ok_status = await adapter.health_check()
        assert ok_status.healthy is True
        assert ok_status.status == HealthState.OK

        transport.on(
            "health",
            lambda _: {
                "ready": False,
                "onboarding_required": True,
                "host_installed": True,
                "accessibility_granted": True,
            },
        )
        degraded_status = await adapter.health_check()
        assert degraded_status.healthy is False
        assert degraded_status.status == HealthState.DEGRADED

        transport.on(
            "health",
            lambda _: {
                "ready": False,
                "host_installed": True,
                "accessibility_granted": False,
            },
        )
        unavail_status = await adapter.health_check()
        assert unavail_status.healthy is False
        assert unavail_status.status == HealthState.UNAVAILABLE
        assert "权限" in unavail_status.detail

        # 对齐原生桥接核 HealthData 正式字段名
        transport.on(
            "health",
            lambda _: {
                "ready": False,
                "state": "closed",
                "desktop_unlocked": True,
                "accessibility": True,
                "post_event": False,
                "host_found": True,
                "skydive_running": False,
                "onboarding_required": False,
                "detail": "",
            },
        )
        no_post_event = await adapter.health_check()
        assert no_post_event.status == HealthState.UNAVAILABLE
        assert "权限" in no_post_event.detail

        transport.on(
            "health",
            lambda _: {
                "ready": False,
                "state": "closed",
                "desktop_unlocked": False,
                "accessibility": True,
                "post_event": True,
                "host_found": True,
                "skydive_running": False,
                "onboarding_required": False,
                "detail": "",
            },
        )
        locked = await adapter.health_check()
        assert locked.status == HealthState.UNAVAILABLE
        assert "锁定" in locked.detail

        transport.on(
            "health",
            lambda _: {
                "ready": False,
                "state": "closed",
                "desktop_unlocked": True,
                "accessibility": True,
                "post_event": True,
                "host_found": True,
                "skydive_running": False,
                "onboarding_required": False,
                "detail": "",
            },
        )
        not_running = await adapter.health_check()
        assert not_running.status == HealthState.DEGRADED
    finally:
        await adapter.close()


async def test_health_check_non_darwin_without_custom_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("botbod_adapter_skydive_mac.adapter.sys.platform", "linux")
    adapter = SkydiveMacAdapter(config={}, env={})
    status = await adapter.health_check()
    assert status.healthy is False
    assert status.status == HealthState.UNAVAILABLE

    stdio = StdioHostTransport("/nonexistent/botbod-skydive-host", platform_name="linux")
    with pytest.raises(AdapterError) as exc_info:
        await stdio.start()
    assert exc_info.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY


@pytest.mark.parametrize(
    "text,summary,expected_action,expected_quit",
    [
        (None, "session_wake", SkydiveAction.START_VOICE, False),
        ("", None, SkydiveAction.START_VOICE, False),
        ("   ", None, SkydiveAction.START_VOICE, False),
        ("打开语音", None, SkydiveAction.START_VOICE, False),
        ("陪我看屏幕", None, SkydiveAction.START_VOICE, False),
        ("开始对话！", None, SkydiveAction.START_VOICE, False),
        ("wake", None, SkydiveAction.START_VOICE, False),
        ("start voice", None, SkydiveAction.START_VOICE, False),
        ("停止", None, SkydiveAction.STOP_SESSION, False),
        ("别听了", None, SkydiveAction.STOP_SESSION, False),
        ("别点了", None, SkydiveAction.STOP_SESSION, False),
        ("关闭 Skydive", None, SkydiveAction.STOP_SESSION, False),
        ("stop", None, SkydiveAction.STOP_SESSION, False),
        ("quit", None, SkydiveAction.STOP_SESSION, False),
        ("退出 Skydive 应用", None, SkydiveAction.STOP_SESSION, True),
        ("完全关闭", None, SkydiveAction.STOP_SESSION, True),
        ("状态", None, SkydiveAction.QUERY_STATUS, False),
        ("在干嘛？", None, SkydiveAction.QUERY_STATUS, False),
        ("准备好了吗", None, SkydiveAction.QUERY_STATUS, False),
        ("status", None, SkydiveAction.QUERY_STATUS, False),
        ("health", None, SkydiveAction.QUERY_STATUS, False),
        ("帮我总结当前浏览器里的文章要点", None, SkydiveAction.RUN_TASK, False),
        ("打开浏览器查看 Git 状态", None, SkydiveAction.RUN_TASK, False),
    ],
)
def test_intents_classification(
    text: str | None,
    summary: str | None,
    expected_action: SkydiveAction,
    expected_quit: bool,
) -> None:
    parsed = classify_turn(_make_turn(text, user_intent_summary=summary))
    assert parsed.action == expected_action
    assert parsed.quit is expected_quit


async def test_start_voice_event_sequence_and_state_changed_idle() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(
            _make_turn(None, node_id="node-voice-1", user_intent_summary="session_wake")
        )
        assert ack.accepted is True

        events = await _collect_until(sink, lambda items: len(items) >= 3)
        assert [ev.event_type for ev in events[:3]] == [
            EventType.TEXT_DELTA,
            EventType.TASK_DONE,
            EventType.AGENT_STATUS,
        ]
        assert events[0].payload.text == "已打开 Skydive 语音，可以直接说。"
        assert events[0].payload.final is True
        assert events[0].task_id == ack.task_id

        assert events[1].payload.final_state == TaskDoneFinalState.COMPLETED
        assert events[1].task_id == ack.task_id

        assert events[2].task_id is None
        assert events[2].node_id == "node-voice-1"
        assert events[2].payload.state == AgentLifecycleState.LISTENING
        assert events[2].payload.detail == "companion_voice_active"

        assert transport.calls[0].op == "start_voice"

        await transport.push_event(
            {"type": "state_changed", "state": "idle", "voice_active": False, "detail": "done"}
        )
        idle_ev = await _wait_event(sink)
        assert idle_ev.event_type == EventType.AGENT_STATUS
        assert idle_ev.task_id is None
        assert idle_ev.node_id == "node-voice-1"
        assert idle_ev.payload.state == AgentLifecycleState.IDLE
        assert idle_ev.payload.detail == "companion_voice_idle"
    finally:
        await adapter.close()


async def test_stop_session_triggers_stop_and_idle() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        ack = await adapter.dispatch_turn(_make_turn("退出 Skydive 应用", node_id="node-stop-1"))
        assert ack.accepted is True
        events = await _collect_until(sink, lambda items: len(items) >= 3)

        assert transport.calls[-1].op == "stop"
        assert transport.calls[-1].params["quit"] is True
        assert transport.calls[-1].params["hide_composer"] is True

        assert events[0].event_type == EventType.TEXT_DELTA
        assert events[0].payload.text == "已停止 Skydive。"
        assert events[1].event_type == EventType.TASK_DONE
        assert events[2].event_type == EventType.AGENT_STATUS
        assert events[2].task_id is None
        assert events[2].node_id == "node-stop-1"
        assert events[2].payload.state == AgentLifecycleState.IDLE
        assert events[2].payload.detail == "companion_voice_idle"
    finally:
        await adapter.close()


async def test_readonly_run_task_appends_guardrail_and_maps_stage() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    async def handle_run(params: dict[str, Any]) -> dict[str, Any]:
        await transport.push_event(
            {
                "type": "stage",
                "task_id": params["task_id"],
                "stage": "reading_screen",
                "detail": "正在查看当前屏幕内容",
            }
        )
        return {"answer": "屏幕上显示的是日历应用。", "blocked": False}

    transport.on("run_task", handle_run)

    try:
        ack = await adapter.dispatch_turn(_make_turn("帮我看看屏幕上现在是什么"))
        events = await _collect_until(
            sink, lambda items: any(ev.event_type == EventType.TASK_DONE for ev in items)
        )
        assert transport.calls[0].params["task_id"] == ack.task_id

        assert all(ev.event_type != EventType.APPROVAL_PROMPT for ev in events)
        assert transport.calls[0].op == "run_task"
        sent_prompt = transport.calls[0].params["prompt"]
        assert sent_prompt.startswith("帮我看看屏幕上现在是什么")
        assert sent_prompt.endswith(READ_ONLY_GUARDRAIL)
        assert transport.calls[0].timeout_s == pytest.approx(150.0)

        stage_events = [ev for ev in events if ev.event_type == EventType.AGENT_STATUS]
        assert len(stage_events) == 1
        assert stage_events[0].payload.state == AgentLifecycleState.THINKING
        assert stage_events[0].payload.detail == "正在查看当前屏幕内容"

        text_events = [ev for ev in events if ev.event_type == EventType.TEXT_DELTA]
        assert len(text_events) == 1
        assert text_events[0].payload.text == "屏幕上显示的是日历应用。"
        assert text_events[0].payload.final is True

        done_event = events[-1]
        assert done_event.event_type == EventType.TASK_DONE
        assert done_event.payload.final_state == TaskDoneFinalState.COMPLETED
    finally:
        await adapter.close()


async def test_high_risk_run_task_approval_wrong_nonce_then_approve() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)
    transport.on("run_task", lambda _: {"answer": "已发送给张三。"})

    try:
        await adapter.dispatch_turn(_make_turn("帮我发送这条消息给张三"))
        prompt_ev = await _wait_event(sink)
        assert prompt_ev.event_type == EventType.APPROVAL_PROMPT
        payload = prompt_ev.payload.model_dump(mode="json")
        assert payload["risk_level"] == RiskLevel.HIGH.value
        assert len(payload["nonce_token"]) == 40
        assert payload["expires_at_ms"] > 0
        assert payload["approval_id"] in adapter._pending_approvals
        assert transport.calls == []

        # 错误 nonce_token 必须按 PROTOCOL_ERROR 拒绝，且不触发执行、保留原审批记录
        bad_decision = ApprovalDecisionInput(
            approval_id=payload["approval_id"],
            interaction_id=payload["interaction_id"],
            decision=ApprovalDecisionValue.APPROVE,
            nonce_token="0" * 40,
            source=ApprovalSource.PHYSICAL_BUTTON,
        )
        with pytest.raises(AdapterError) as exc_info:
            await adapter.submit_approval(payload["approval_id"], bad_decision)
        assert exc_info.value.code == AdapterErrorCode.PROTOCOL_ERROR
        assert payload["approval_id"] in adapter._pending_approvals
        assert transport.calls == []

        # 使用跨模型字典入参批准
        ack = await adapter.submit_approval(
            payload["approval_id"],
            {
                "approval_id": payload["approval_id"],
                "interaction_id": payload["interaction_id"],
                "decision": "approve",
                "nonce_token": payload["nonce_token"],
                "source": "physical_button",
            },  # type: ignore[arg-type]
        )
        assert ack.accepted is True

        events = await _collect_until(
            sink, lambda items: any(ev.event_type == EventType.TASK_DONE for ev in items)
        )
        assert any(ev.event_type == EventType.TEXT_DELTA for ev in events)
        assert transport.calls[0].op == "run_task"
        assert READ_ONLY_GUARDRAIL not in transport.calls[0].params["prompt"]
    finally:
        await adapter.close()


async def test_high_risk_run_task_denied_and_timeout_fail_closed() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        # 拒绝场景
        await adapter.dispatch_turn(_make_turn("请删除桌面上这个文件"))
        prompt_ev = await _wait_event(sink)
        payload = prompt_ev.payload.model_dump(mode="json")

        await adapter.submit_approval(
            payload["approval_id"],
            ApprovalDecisionInput(
                approval_id=payload["approval_id"],
                interaction_id=payload["interaction_id"],
                decision=ApprovalDecisionValue.DENY,
                nonce_token=payload["nonce_token"],
                source=ApprovalSource.PHYSICAL_BUTTON,
            ),
        )
        err_ev = await _wait_event(sink)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == AdapterErrorCode.PERMISSION_DENIED
        assert err_ev.payload.retryable is False
        assert transport.calls == []

        # 超时故障闭锁场景（在测试中缩短内部等待超时以避免阻塞 10 秒）
        assert adapter._config is not None
        adapter._config = replace(adapter._config, approval_timeout_s=0.05)
        await adapter.dispatch_turn(_make_turn("请提交这份订单并付款"))
        timeout_prompt = await _wait_event(sink)
        assert timeout_prompt.event_type == EventType.APPROVAL_PROMPT
        timeout_err = await _wait_event(sink, timeout=1.0)
        assert timeout_err.event_type == EventType.TASK_ERROR
        assert timeout_err.payload.code == AdapterErrorCode.APPROVAL_EXPIRED
        assert timeout_err.payload.retryable is False
        assert transport.calls == []
        assert adapter._pending_approvals == {}
    finally:
        await adapter.close()


@pytest.mark.parametrize(
    "secret_prompt,secret_literal",
    [
        ("帮我输入我的登录密码 MyPass998877", "MyPass998877"),
        ("把短信验证码 654321 填进去", "654321"),
        ("使用这个 API key: sk-live_secret_value_123", "sk-live_secret_value_123"),
        ("授权头是 Bearer eyJhbGciOiJIUzI1NiJ9.abc", "eyJhbGciOiJIUzI1NiJ9"),
    ],
)
async def test_sensitive_prompt_blocked_without_calling_transport(
    secret_prompt: str,
    secret_literal: str,
) -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        await adapter.dispatch_turn(_make_turn(secret_prompt))
        err_ev = await _wait_event(sink)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == AdapterErrorCode.PERMISSION_DENIED
        assert err_ev.payload.retryable is False
        assert secret_literal not in err_ev.payload.message
        assert transport.calls == []
    finally:
        await adapter.close()


def test_policy_rejects_oversized_prompt() -> None:
    oversized = "测" * ((MAX_PROMPT_UTF8_BYTES // 3) + 10)
    decision = evaluate_prompt(oversized)
    assert decision.allowed is False
    assert decision.error_code == AdapterErrorCode.INVALID_TURN_CONTEXT


async def test_no_retry_when_submitted_true_and_retry_when_busy_unsubmitted() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        # 即使桥接核宣称 retryable=True，只要 submitted=True 也必须强制 retryable=False
        def raise_submitted(_: dict[str, Any]) -> dict[str, Any]:
            raise HostCallError("timeout", "等待回复超时", submitted=True, retryable=True)

        transport.on("run_task", raise_submitted)
        await adapter.dispatch_turn(_make_turn("查看当前页面标题"))
        err_submitted = await _wait_event(sink)
        assert err_submitted.event_type == EventType.TASK_ERROR
        assert err_submitted.payload.code == AdapterErrorCode.UPSTREAM_TIMEOUT
        assert err_submitted.payload.retryable is False
        assert "核对桌面" in err_submitted.payload.message

        # submitted=False 且 busy 允许 retryable=True
        def raise_busy(_: dict[str, Any]) -> dict[str, Any]:
            raise HostCallError("busy", "当前已有任务在执行", submitted=False, retryable=True)

        transport.on("run_task", raise_busy)
        await adapter.dispatch_turn(_make_turn("查看当前页面标题"))
        err_busy = await _wait_event(sink)
        assert err_busy.event_type == EventType.TASK_ERROR
        assert err_busy.payload.code == AdapterErrorCode.RATE_LIMITED
        assert err_busy.payload.retryable is True
    finally:
        await adapter.close()


async def test_cancel_task_during_approval_and_running() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    try:
        # 1. 待审批态取消：清理挂起审批且不发 stop
        ack_pending = await adapter.dispatch_turn(_make_turn("请发布这条动态"))
        await _wait_event(sink, predicate=lambda ev: ev.event_type == EventType.APPROVAL_PROMPT)
        assert len(adapter._pending_approvals) == 1

        cancel_ack_1 = await adapter.cancel_task(ack_pending.task_id)
        assert cancel_ack_1.cancelled is True
        assert cancel_ack_1.final_state == CancelFinalState.CANCELLED
        assert adapter._pending_approvals == {}
        assert all(call.op != "stop" for call in transport.calls)
        done_1 = await _wait_event(sink, predicate=lambda ev: ev.event_type == EventType.TASK_DONE)
        assert done_1.payload.final_state == TaskDoneFinalState.CANCELLED

        # 2. 运行态取消：主动向桥接核发送 stop
        started = asyncio.Event()
        never_done: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

        async def slow_run(_: dict[str, Any]) -> dict[str, Any]:
            started.set()
            return await never_done

        transport.on("run_task", slow_run)
        ack_running = await adapter.dispatch_turn(_make_turn("帮我读一下当前文档内容"))
        await asyncio.wait_for(started.wait(), timeout=1.0)

        cancel_ack_2 = await adapter.cancel_task(ack_running.task_id)
        assert cancel_ack_2.cancelled is True
        assert cancel_ack_2.final_state == CancelFinalState.CANCELLED
        assert any(call.op == "stop" for call in transport.calls)
        done_2 = await _wait_event(sink, predicate=lambda ev: ev.event_type == EventType.TASK_DONE)
        assert done_2.payload.final_state == TaskDoneFinalState.CANCELLED

        # 重复取消已结束任务返回 ALREADY_FINISHED
        cancel_ack_again = await adapter.cancel_task(ack_running.task_id)
        assert cancel_ack_again.cancelled is False
        assert cancel_ack_again.final_state == CancelFinalState.ALREADY_FINISHED
    finally:
        await adapter.close()


def test_events_schema_compatibility_and_blocked_and_status() -> None:
    events_schema = json.loads(
        (_REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(
            encoding="utf-8"
        )
    )
    sample = OutboundEvent.approval_prompt(
        bot_id="skydive-mac",
        session_id="sess-1",
        approval_id=str(uuid.uuid4()),
        interaction_id=str(uuid.uuid4()),
        title="确认操作",
        summary="发送消息",
        risk_level=RiskLevel.HIGH,
        nonce_token="a" * 40,
        expires_at_ms=1700000000000,
    )
    jsonschema.Draft202012Validator(events_schema).validate(sample.to_abi_dict())


async def test_blocked_run_task_and_query_status_and_cross_model_turn() -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    class _ForeignTurn:
        def __init__(self, text: str) -> None:
            self.turn_id = "turn-foreign-1"
            self.node_id = "node-foreign-1"
            self.bot_id = "skydive-mac"
            self.session_id = "sess-foreign-1"
            self.modality = "text"
            self.text = text

        def to_abi_dict(self) -> dict[str, Any]:
            return {
                "turn_id": self.turn_id,
                "node_id": self.node_id,
                "bot_id": self.bot_id,
                "session_id": self.session_id,
                "modality": self.modality,
                "text": self.text,
            }

    try:
        transport.on("status", lambda _: {"ready": True, "state": "idle"})
        await adapter.dispatch_turn(_ForeignTurn("status"))  # type: ignore[arg-type]
        st_events = await _collect_until(sink, lambda items: len(items) >= 2)
        assert st_events[0].event_type == EventType.TEXT_DELTA
        assert "就绪" in st_events[0].payload.text
        assert st_events[1].event_type == EventType.TASK_DONE

        transport.on("run_task", lambda _: {"blocked": True, "reason": "界面弹窗阻塞"})
        await adapter.dispatch_turn(_make_turn("查看当前窗口"))
        err_ev = await _wait_event(sink)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == AdapterErrorCode.UPSTREAM_UNAVAILABLE
        assert err_ev.payload.retryable is False
        assert "阻塞" in err_ev.payload.message
    finally:
        await adapter.close()


# ---------------------------------------------------------------------------
# reverse_ws 反向加密长连模式与 relay.py 离线单元测试
# ---------------------------------------------------------------------------

_SAMPLE_EDGE_TOKEN = "EdgeTok_Example_0123456789abcdefghijklmnopqrstuvwxyz"


@dataclass(slots=True)
class _FakeEdgeSlot:
    token: str
    on_message: Callable[[str], Awaitable[None]]
    on_state_change: Callable[[bool, dict[str, Any]], Awaitable[None]] | None
    connected: bool = False
    peer_info: dict[str, Any] | None = None


class FakeEdgeBridge:
    """与中枢 EdgeBridgeRegistry 契约一致的离线假实现。"""

    def __init__(self) -> None:
        self.slots: dict[str, _FakeEdgeSlot] = {}
        self.register_calls: list[tuple[str, str]] = []
        self.unregister_calls: list[str] = []
        self.sent_payloads: list[tuple[str, dict[str, Any]]] = []
        self.auto_handler: Callable[[str, dict[str, Any]], dict[str, Any] | None] | None = None
        self.send_error: Exception | None = None

    def register_channel(
        self,
        bot_id: str,
        *,
        token: str,
        on_message: Callable[[str], Awaitable[None]],
        on_state_change: Callable[[bool, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.register_calls.append((bot_id, token))
        self.slots[bot_id] = _FakeEdgeSlot(
            token=token,
            on_message=on_message,
            on_state_change=on_state_change,
        )

    async def unregister_channel(self, bot_id: str) -> None:
        self.unregister_calls.append(bot_id)
        self.slots.pop(bot_id, None)

    def is_connected(self, bot_id: str) -> bool:
        slot = self.slots.get(bot_id)
        return bool(slot is not None and slot.connected)

    def get_peer_info(self, bot_id: str) -> dict[str, Any] | None:
        slot = self.slots.get(bot_id)
        if slot is None or not slot.connected or slot.peer_info is None:
            return None
        return dict(slot.peer_info)

    async def set_connected(
        self,
        bot_id: str,
        connected: bool,
        *,
        edge_id: str = "mac-studio-home",
    ) -> None:
        slot = self.slots[bot_id]
        slot.connected = connected
        slot.peer_info = (
            {
                "edge_id": edge_id,
                "platform": "darwin",
                "client_version": "0.1.0",
                "connected_at_ms": 1700000000000,
                "token_fingerprint": "abcdef012345",
            }
            if connected
            else None
        )
        if slot.on_state_change is not None:
            await slot.on_state_change(
                connected,
                dict(slot.peer_info)
                if slot.peer_info is not None
                else {"connected": False, "edge_id": edge_id},
            )

    async def push_raw(self, bot_id: str, payload: dict[str, Any] | str) -> None:
        slot = self.slots[bot_id]
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        await slot.on_message(text)

    async def send_text(self, bot_id: str, payload: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        slot = self.slots.get(bot_id)
        if slot is None or not slot.connected:
            raise ConnectionError("未连接")
        parsed = json.loads(payload)
        self.sent_payloads.append((bot_id, parsed))
        if self.auto_handler is not None:
            reply = self.auto_handler(bot_id, parsed)
            if reply is not None:
                await slot.on_message(json.dumps(reply, ensure_ascii=False))


def test_manifest_reverse_ws_and_plist_example_valid() -> None:
    manifest = json.loads((_ADAPTER_ROOT / "manifest.json").read_text(encoding="utf-8"))
    props = manifest["config_schema"]["properties"]
    assert props["transport_mode"]["enum"] == ["stdio", "unix_socket", "reverse_ws"]
    assert props["edge_token"]["writeOnly"] is True
    assert props["edge_token"]["minLength"] == 32
    assert props["edge_token"]["maxLength"] == 256
    assert props["edge_token"]["type"] == ["string", "null"]

    plist_path = _ADAPTER_ROOT / "native" / "macos" / "dev.botbod.skydive-relay.plist.example"
    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["LimitLoadToSessionType"] == "Aqua"
    assert plist_data["KeepAlive"] is True
    assert plist_data["RunAtLoad"] is True
    assert "--token-file" in plist_data["ProgramArguments"]
    assert all(
        "/Users/" not in item for item in plist_data["ProgramArguments"] if isinstance(item, str)
    )


def test_config_reverse_ws_allows_edge_token_and_redacts_repr() -> None:
    cfg = SkydiveMacConfig.from_mapping(
        {"transport_mode": "reverse_ws", "edge_token": _SAMPLE_EDGE_TOKEN},
        env={},
    )
    assert cfg.transport_mode == "reverse_ws"
    assert cfg.edge_token == _SAMPLE_EDGE_TOKEN
    assert cfg.host_binary_path is None
    assert cfg.socket_path is None
    assert _SAMPLE_EDGE_TOKEN not in repr(cfg)
    assert _SAMPLE_EDGE_TOKEN not in str(cfg)
    assert "edge_token" not in cfg.to_mapping()
    assert cfg.to_mapping(include_edge_token=True)["edge_token"] == _SAMPLE_EDGE_TOKEN

    cfg_env = SkydiveMacConfig.from_mapping(
        {"transport_mode": "reverse_ws"},
        env={"BOTBOD_SKYDIVE_MAC_EDGE_TOKEN": _SAMPLE_EDGE_TOKEN},
    )
    assert cfg_env.edge_token == _SAMPLE_EDGE_TOKEN


@pytest.mark.parametrize(
    "bad_token",
    [
        None,
        "",
        "short-token-12345",
        "x" * 257,
        "a" * 20 + " " + "b" * 20,
        "a" * 20 + "\n" + "b" * 20,
        "a" * 20 + "\x00" + "b" * 20,
        "https://example.com/" + "a" * 20,
    ],
)
def test_config_reverse_ws_rejects_invalid_edge_token_without_echo(bad_token: str | None) -> None:
    payload: dict[str, Any] = {"transport_mode": "reverse_ws"}
    if bad_token is not None:
        payload["edge_token"] = bad_token
    with pytest.raises(AdapterError) as exc_info:
        SkydiveMacConfig.from_mapping(payload, env={})
    assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
    if bad_token:
        assert bad_token not in exc_info.value.message


@pytest.mark.parametrize("mode", ["stdio", "unix_socket"])
def test_config_local_modes_reject_edge_token_config_and_env(mode: str) -> None:
    base: dict[str, Any] = {"transport_mode": mode}
    if mode == "unix_socket":
        base["socket_path"] = "/tmp/skydive-local.sock"

    with pytest.raises(AdapterError) as exc_cfg:
        SkydiveMacConfig.from_mapping({**base, "edge_token": _SAMPLE_EDGE_TOKEN}, env={})
    assert exc_cfg.value.code == AdapterErrorCode.AUTH_INVALID
    assert _SAMPLE_EDGE_TOKEN not in exc_cfg.value.message

    with pytest.raises(AdapterError) as exc_env:
        SkydiveMacConfig.from_mapping(
            base,
            env={"BOTBOD_SKYDIVE_MAC_EDGE_TOKEN": _SAMPLE_EDGE_TOKEN},
        )
    assert exc_env.value.code == AdapterErrorCode.AUTH_INVALID
    assert _SAMPLE_EDGE_TOKEN not in exc_env.value.message


def test_config_reverse_ws_still_rejects_other_secrets_and_remote_urls() -> None:
    base = {"transport_mode": "reverse_ws", "edge_token": _SAMPLE_EDGE_TOKEN}
    for key in ("password", "api_key", "secret", "access_token"):
        with pytest.raises(AdapterError) as exc_info:
            SkydiveMacConfig.from_mapping({**base, key: "leak_value_999"}, env={})
        assert exc_info.value.code == AdapterErrorCode.AUTH_INVALID
        assert "leak_value_999" not in exc_info.value.message

    with pytest.raises(AdapterError) as exc_url:
        SkydiveMacConfig.from_mapping({**base, "socket_path": "wss://evil.example/ws"}, env={})
    assert exc_url.value.code == AdapterErrorCode.PERMISSION_DENIED

    with pytest.raises(AdapterError) as exc_ws:
        SkydiveMacConfig.from_mapping({**base, "ws_url": "wss://evil.example/ws"}, env={})
    assert exc_ws.value.code == AdapterErrorCode.PERMISSION_DENIED


async def test_reverse_ws_missing_edge_bridge_and_linux_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("botbod_adapter_skydive_mac.adapter.sys.platform", "linux")

    no_bridge = SkydiveMacAdapter(
        config={"transport_mode": "reverse_ws", "edge_token": _SAMPLE_EDGE_TOKEN},
        env={},
    )
    status_missing = await no_bridge.health_check()
    assert status_missing.healthy is False
    assert status_missing.status == HealthState.UNAVAILABLE
    assert "edge_bridge" in status_missing.detail
    assert _SAMPLE_EDGE_TOKEN not in status_missing.detail

    with pytest.raises(AdapterError):
        SkydiveMacAdapter(
            config={"transport_mode": "reverse_ws", "edge_token": _SAMPLE_EDGE_TOKEN},
            env={},
            fail_fast=True,
        )

    bridge = FakeEdgeBridge()
    adapter = SkydiveMacAdapter(
        config={
            "bot_id": "skydive-mac-office",
            "transport_mode": "reverse_ws",
            "edge_token": _SAMPLE_EDGE_TOKEN,
        },
        env={},
        edge_bridge=bridge,
    )
    sink = AsyncQueueEventSink()
    try:
        assert adapter.bot_id == "skydive-mac-office"
        # subscribe_events 必须在收到任何语音指令前即注册反向通道
        await adapter.subscribe_events(sink)
        assert bridge.register_calls == [("skydive-mac-office", _SAMPLE_EDGE_TOKEN)]

        # 离线健康检查返回 unavailable 且提示对应端点
        offline = await adapter.health_check()
        assert offline.healthy is False
        assert offline.status == HealthState.UNAVAILABLE
        assert "/ws/edge/v1/skydive-mac-office" in offline.detail
        # 幂等：不重复注册
        assert len(bridge.register_calls) == 1

        # 连入后在 Linux 下可正常 health_check 与 dispatch_turn
        await bridge.set_connected("skydive-mac-office", True, edge_id="mac-office-01")
        bridge.auto_handler = lambda _, req: {
            "type": "response",
            "id": req["id"],
            "ok": True,
            "data": {"ready": True, "state": "idle", "detail": "就绪"},
        }
        online = await adapter.health_check()
        assert online.healthy is True
        assert online.status == HealthState.OK
        assert "mac-office-01" in online.detail

        turn = TurnContext(
            turn_id="turn-linux-1",
            node_id="node-linux-1",
            bot_id="skydive-mac-office",
            session_id="sess-linux-1",
            modality=TurnModality.TEXT,
            text="status",
        )
        await adapter.dispatch_turn(turn)
        events = await _collect_until(
            sink, lambda items: any(ev.event_type == EventType.TASK_DONE for ev in items)
        )
        assert any(ev.event_type == EventType.TEXT_DELTA for ev in events)
    finally:
        await adapter.close()

    assert bridge.unregister_calls == ["skydive-mac-office"]


async def test_reverse_ws_transport_offline_timeout_and_send_error() -> None:
    bridge = FakeEdgeBridge()
    transport = ReverseWsHostTransport("skydive-mac", _SAMPLE_EDGE_TOKEN, bridge)
    assert _SAMPLE_EDGE_TOKEN not in repr(transport)

    try:
        await transport.start()
        assert transport.is_connected is False

        with pytest.raises(HostCallError) as exc_offline:
            await transport.request("status", {}, timeout_s=1.0)
        assert exc_offline.value.kind == "edge_offline"
        assert exc_offline.value.submitted is False
        assert exc_offline.value.retryable is True

        await bridge.set_connected("skydive-mac", True)
        assert transport.is_connected is True

        # 已发出后超时：run_task 必须 submitted=True, retryable=False
        with pytest.raises(HostCallError) as exc_run_to:
            await transport.request("run_task", {"prompt": "hi"}, timeout_s=0.1)
        assert exc_run_to.value.kind == "timeout"
        assert exc_run_to.value.submitted is True
        assert exc_run_to.value.retryable is False

        # 发送阶段即失败（未发出）：submitted=False
        bridge.send_error = ConnectionError("broken pipe")
        with pytest.raises(HostCallError) as exc_send:
            await transport.request("run_task", {"prompt": "hi"}, timeout_s=0.5)
        assert exc_send.value.submitted is False
        bridge.send_error = None
    finally:
        await transport.close()

    assert bridge.unregister_calls == ["skydive-mac"]


async def test_reverse_ws_disconnect_fails_pending_and_resets_companion_voice() -> None:
    bridge = FakeEdgeBridge()
    adapter = SkydiveMacAdapter(
        config={"transport_mode": "reverse_ws", "edge_token": _SAMPLE_EDGE_TOKEN},
        env={},
        edge_bridge=bridge,
    )
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)
    await bridge.set_connected("skydive-mac", True, edge_id="mac-home")

    try:
        # 1. 启动伴随语音进入 LISTENING 态
        bridge.auto_handler = lambda _, req: (
            {"type": "response", "id": req["id"], "ok": True, "data": {}}
            if req["op"] == "start_voice"
            else None
        )
        await adapter.dispatch_turn(
            _make_turn(None, node_id="node-edge-v", user_intent_summary="session_wake")
        )
        voice_events = await _collect_until(sink, lambda items: len(items) >= 3)
        assert voice_events[2].payload.state == AgentLifecycleState.LISTENING

        # 2. 挂起一个 run_task 与一个 status 请求，随后模拟远端断连
        assert isinstance(adapter.transport, ReverseWsHostTransport)
        run_coro = asyncio.create_task(
            adapter.transport.request("run_task", {"prompt": "查看屏幕"}, timeout_s=5.0)
        )
        status_coro = asyncio.create_task(
            adapter.transport.request("status", {}, timeout_s=5.0)
        )
        await asyncio.sleep(0.02)

        await bridge.set_connected("skydive-mac", False, edge_id="mac-home")

        with pytest.raises(HostCallError) as exc_run:
            await run_coro
        assert exc_run.value.submitted is True
        assert exc_run.value.retryable is False

        with pytest.raises(HostCallError) as exc_status:
            await status_coro
        assert exc_status.value.submitted is False
        assert exc_status.value.retryable is True

        # 3. 伴随监听态必须自动复位回 IDLE
        idle_ev = await _wait_event(
            sink,
            predicate=lambda ev: ev.event_type == EventType.AGENT_STATUS,
        )
        assert idle_ev.node_id == "node-edge-v"
        assert idle_ev.task_id is None
        assert idle_ev.payload.state == AgentLifecycleState.IDLE
        assert idle_ev.payload.detail == "companion_voice_idle"
    finally:
        await adapter.close()


@pytest.mark.parametrize(
    "host_kind,expected_code",
    [
        ("voice_disabled", AdapterErrorCode.UNSUPPORTED_CAPABILITY),
        ("tasks_disabled", AdapterErrorCode.UNSUPPORTED_CAPABILITY),
        ("edge_offline", AdapterErrorCode.BRIDGE_DISCONNECTED),
    ],
)
async def test_reverse_ws_host_error_code_mapping(
    host_kind: str,
    expected_code: AdapterErrorCode,
) -> None:
    transport = FakeSkydiveTransport()
    sink = AsyncQueueEventSink()
    adapter = SkydiveMacAdapter(config={}, env={}, transport=transport)
    await adapter.subscribe_events(sink)

    def _raise(_: dict[str, Any]) -> dict[str, Any]:
        raise HostCallError(host_kind, "边缘侧拒绝或离线", submitted=False, retryable=True)

    transport.on("status", _raise)
    try:
        await adapter.dispatch_turn(_make_turn("status"))
        err_ev = await _wait_event(sink)
        assert err_ev.event_type == EventType.TASK_ERROR
        assert err_ev.payload.code == expected_code
        assert err_ev.payload.retryable is False
    finally:
        await adapter.close()


def test_relay_validate_hub_ws_url() -> None:
    ok_wss = "wss://hub.example.com/ws/edge/v1/skydive-mac"
    assert validate_hub_ws_url(ok_wss) == ok_wss

    for loopback in (
        "ws://127.0.0.1:8080/ws/edge/v1/skydive-mac",
        "ws://localhost:8080/ws/edge/v1/skydive-mac",
        "ws://[::1]:8080/ws/edge/v1/skydive-mac",
    ):
        with pytest.raises(ValueError):
            validate_hub_ws_url(loopback)
        assert validate_hub_ws_url(loopback, allow_insecure_loopback=True) == loopback

    with pytest.raises(ValueError):
        validate_hub_ws_url(
            "ws://hub.example.com/ws/edge/v1/skydive-mac",
            allow_insecure_loopback=True,
        )

    for bad_url in (
        "https://hub.example.com/ws/edge/v1/skydive-mac",
        "http://127.0.0.1:8080/ws/edge/v1/skydive-mac",
        "wss://user:pass@hub.example.com/ws/edge/v1/skydive-mac",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?token=SECRET123",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?access_token=SECRET123",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?auth=SECRET123",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?authorization=SECRET123",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?api_key=SECRET123",
        "wss://hub.example.com/ws/edge/v1/skydive-mac?token",
    ):
        with pytest.raises(ValueError) as exc_info:
            validate_hub_ws_url(bad_url, allow_insecure_loopback=True)
        assert "SECRET123" not in str(exc_info.value)


def test_relay_load_edge_token_and_local_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_file = tmp_path / "edge.token"
    token_file.write_text(f"{_SAMPLE_EDGE_TOKEN}\r\n", encoding="utf-8")
    token_file.chmod(0o600)
    assert load_edge_token(token_file=str(token_file)) == _SAMPLE_EDGE_TOKEN

    monkeypatch.setenv("TEST_RELAY_EDGE_TOKEN", _SAMPLE_EDGE_TOKEN)
    assert load_edge_token(token_env="TEST_RELAY_EDGE_TOKEN") == _SAMPLE_EDGE_TOKEN

    monkeypatch.setenv("TEST_RELAY_EDGE_TOKEN", "too-short")
    with pytest.raises(ValueError) as exc_short:
        load_edge_token(token_env="TEST_RELAY_EDGE_TOKEN")
    assert "too-short" not in str(exc_short.value)

    monkeypatch.delenv("TEST_RELAY_EDGE_TOKEN", raising=False)
    with pytest.raises(ValueError):
        load_edge_token(token_env="TEST_RELAY_EDGE_TOKEN")

    voice_rej = build_local_rejection(
        {"id": "req-1", "op": "start_voice"},
        disable_voice=True,
        disable_tasks=False,
    )
    assert voice_rej is not None
    assert voice_rej["type"] == "response"
    assert voice_rej["id"] == "req-1"
    assert voice_rej["ok"] is False
    assert voice_rej["error"]["kind"] == "voice_disabled"
    assert build_local_rejection(
        {"id": "req-2", "op": "run_task"},
        disable_voice=True,
        disable_tasks=False,
    ) is None

    task_rej = build_local_rejection(
        {"id": "req-3", "op": "run_task"},
        disable_voice=False,
        disable_tasks=True,
    )
    assert task_rej is not None
    assert task_rej["error"]["kind"] == "tasks_disabled"
    assert build_local_rejection(
        {"id": "req-4", "op": "start_voice"},
        disable_voice=False,
        disable_tasks=True,
    ) is None
