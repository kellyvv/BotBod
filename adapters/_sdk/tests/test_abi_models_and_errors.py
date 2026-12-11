"""ABI 数据模型、8 类出站事件、13 项错误码、BotAdapter 基类与脱敏器离线测试。"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from adapters._sdk import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
    ApprovalSource,
    AsyncQueueEventSink,
    BotAdapter,
    CallableEventSink,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    ErrorEnvelope,
    EventSink,
    EventType,
    HealthState,
    HealthStatus,
    MediaItem,
    MediaKind,
    OriginWidget,
    OutboundEvent,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
    VoiceStreamHandle,
    mask_secret,
    redact_mapping,
    redact_text,
)


def _load_schema(spec_v1_dir: Path, filename: str) -> dict[str, Any]:
    return json.loads((spec_v1_dir / filename).read_text(encoding="utf-8"))


def test_interface_models_match_schema_and_vectors(
    spec_v1_dir: Path,
    abi_vectors: dict[str, Any],
) -> None:
    iface_schema = _load_schema(spec_v1_dir, "interface.schema.json")
    cases = abi_vectors["interface_cases"]

    def validate_def(def_name: str, instance: dict[str, Any]) -> None:
        sub_schema = {
            "$schema": iface_schema["$schema"],
            "$defs": iface_schema["$defs"],
            "$ref": f"#/$defs/{def_name}",
        }
        Draft202012Validator(sub_schema).validate(instance)

    model_pairs = [
        ("healthStatus", HealthStatus, cases["health_status"]),
        ("turnContext", TurnContext, cases["turn_context"]),
        ("dispatchAck", DispatchAck, cases["dispatch_ack"]),
        ("cancelAck", CancelAck, cases["cancel_ack"]),
        ("approvalDecisionInput", ApprovalDecisionInput, cases["approval_decision"]),
        ("approvalAck", ApprovalAck, cases["approval_ack"]),
        ("voiceSessionInput", VoiceSessionInput, cases["voice_session"]),
        ("voiceStreamHandle", VoiceStreamHandle, cases["voice_stream_handle"]),
    ]
    for def_name, model_cls, raw_data in model_pairs:
        model_obj = model_cls.model_validate(raw_data)
        dumped = model_obj.to_abi_dict()
        validate_def(def_name, dumped)


def test_origin_widget_allows_extra_while_turn_context_forbids_extra(
    spec_v1_dir: Path,
) -> None:
    iface_schema = _load_schema(spec_v1_dir, "interface.schema.json")
    sub_schema = {
        "$schema": iface_schema["$schema"],
        "$defs": iface_schema["$defs"],
        "$ref": "#/$defs/turnContext",
    }

    turn = TurnContext(
        turn_id="turn-extra-01",
        node_id="esp32-01",
        bot_id="grok-bot",
        session_id="sess-01",
        modality=TurnModality.MIXED,
        origin_widget=OriginWidget(
            widget_id="opt-widget-01",
            interaction_id="11111111-1111-4111-8111-111111111111",
            option_index=2,
            kind="options_widget",
            custom_meta="kept",
        ),
        audio_ref=MediaItem(
            kind=MediaKind.AUDIO,
            mime_type="audio/opus",
            byte_length=512,
            sha256="a" * 64,
        ),
    )
    dumped = turn.to_abi_dict()
    assert dumped["origin_widget"]["kind"] == "options_widget"
    assert dumped["origin_widget"]["custom_meta"] == "kept"
    assert "text" not in dumped
    Draft202012Validator(sub_schema).validate(dumped)

    with pytest.raises(ValidationError):
        TurnContext.model_validate(
            {
                "turn_id": "t1",
                "node_id": "n1",
                "bot_id": "grok-bot",
                "session_id": "s1",
                "modality": "text",
                "unexpected_top_field": True,
            }
        )


def test_approval_source_and_voice_constraints() -> None:
    for src in (
        ApprovalSource.TOUCH_WIDGET,
        ApprovalSource.PHYSICAL_BUTTON,
        ApprovalSource.TIMEOUT_FAIL_CLOSED,
    ):
        obj = ApprovalDecisionInput(
            approval_id="99999999-9999-4999-8999-999999999999",
            interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            decision="approve",
            nonce_token="nonce_abi_0123456789abcdef0123456789abcdef",
            source=src,
        )
        assert obj.source == src

    with pytest.raises(ValidationError):
        ApprovalDecisionInput.model_validate(
            {
                "approval_id": "99999999-9999-4999-8999-999999999999",
                "interaction_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "decision": "approve",
                "nonce_token": "nonce_abi_0123456789abcdef0123456789abcdef",
                "source": "options_widget",
            }
        )

    with pytest.raises(ValidationError):
        VoiceSessionInput(
            session_id="vs-1",
            node_id="n-1",
            sample_rate=8000,  # type: ignore[arg-type]
            channels=1,
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )

    with pytest.raises(ValidationError):
        VoiceSessionInput(
            session_id="vs-1",
            node_id="n-1",
            sample_rate=24000,
            channels=2,  # type: ignore[arg-type]
            frame_samples=960,
            codec=VoiceCodec.PCM16LE,
        )

    # 禁止 float 与 str 隐式强转为 int
    for bad_rate in (16000.0, "16000", True):
        with pytest.raises(ValidationError):
            VoiceSessionInput(
                session_id="vs-strict-1",
                node_id="n-1",
                sample_rate=bad_rate,  # type: ignore[arg-type]
                channels=1,
                frame_samples=960,
                codec=VoiceCodec.PCM16LE,
            )

    for bad_channels in (1.0, "1", True):
        with pytest.raises(ValidationError):
            VoiceSessionInput(
                session_id="vs-strict-2",
                node_id="n-1",
                sample_rate=16000,
                channels=bad_channels,  # type: ignore[arg-type]
                frame_samples=960,
                codec=VoiceCodec.PCM16LE,
            )

    for bad_frames in (960.0, "960", True):
        with pytest.raises(ValidationError):
            VoiceSessionInput(
                session_id="vs-strict-3",
                node_id="n-1",
                sample_rate=16000,
                channels=1,
                frame_samples=bad_frames,  # type: ignore[arg-type]
                codec=VoiceCodec.PCM16LE,
            )


def test_outbound_events_validate_against_events_schema_and_preserve_nulls(
    spec_v1_dir: Path,
    abi_vectors: dict[str, Any],
) -> None:
    events_schema = _load_schema(spec_v1_dir, "events.schema.json")
    errors_schema = _load_schema(spec_v1_dir, "errors.schema.json")
    validator = Draft202012Validator(events_schema)

    for raw_evt in abi_vectors["valid_events"]:
        evt = OutboundEvent.model_validate(raw_evt)
        dumped = evt.to_abi_dict()
        validator.validate(dumped)

    # 验证 task_error 在可选字段为 None 时，顶层省略 task_id/node_id，但载荷显式保留 null
    err = AdapterError(
        AdapterErrorCode.INTERNAL_ERROR,
        "内部调用失败",
        retryable=False,
    )
    err_evt = OutboundEvent.task_error(
        bot_id="grok-bot",
        session_id="sess-null-01",
        error=err,
        ts_ms=1796335205999,
    )
    dumped_err = err_evt.to_abi_dict()
    assert "task_id" not in dumped_err
    assert "node_id" not in dumped_err
    assert dumped_err["payload"]["retry_after_ms"] is None
    assert dumped_err["payload"]["upstream_status"] is None
    validator.validate(dumped_err)
    Draft202012Validator(errors_schema).validate(dumped_err["payload"])

    # task_error 载荷禁止附加未声明字段
    with pytest.raises(ValidationError):
        OutboundEvent.model_validate(
            {
                "event_type": "task_error",
                "bot_id": "grok-bot",
                "session_id": "sess-1",
                "ts_ms": 100,
                "payload": {
                    "code": "INTERNAL_ERROR",
                    "message": "bad",
                    "retryable": False,
                    "retry_after_ms": None,
                    "upstream_status": None,
                    "extra_forbidden": 1,
                },
            }
        )


def test_error_codes_and_redaction(
    spec_v1_dir: Path,
    abi_vectors: dict[str, Any],
) -> None:
    errors_schema = _load_schema(spec_v1_dir, "errors.schema.json")
    schema_codes = set(errors_schema["properties"]["code"]["enum"])
    vector_codes = set(abi_vectors["error_codes"])
    enum_codes = {item.value for item in AdapterErrorCode}
    assert enum_codes == schema_codes == vector_codes
    assert len(enum_codes) == 13

    fake_whsec_payload = base64.b64encode(b"test_secret_1234567890").decode("ascii")
    fake_whsec_secret = "whsec_" + fake_whsec_payload
    raw_msg = (
        "auth failed Authorization: Bearer supersecret_token_value "
        f"key={fake_whsec_secret} "
        "slack=xoxb-123456-abcdef-mocktoken "
        "url=https://example.invalid/hook?token=secret_q&ok=1 " + ("x" * 600)
    )
    err = AdapterError(AdapterErrorCode.AUTH_INVALID, raw_msg, upstream_status=401)
    assert "supersecret_token_value" not in err.message
    assert fake_whsec_payload.rstrip("=") not in err.message
    assert "123456-abcdef-mocktoken" not in err.message
    assert "secret_q" not in err.message
    assert "ok=1" in err.message
    assert 1 <= len(err.message) <= 512
    Draft202012Validator(errors_schema).validate(err.to_dict())

    empty_err = AdapterError(AdapterErrorCode.INTERNAL_ERROR, "   ")
    assert empty_err.message == "adapter error"
    Draft202012Validator(errors_schema).validate(empty_err.to_dict())

    direct_env = ErrorEnvelope(
        code=AdapterErrorCode.RATE_LIMITED,
        message="Bearer tok_direct_secret",
        retryable=True,
        retry_after_ms=1000,
        upstream_status=429,
    )
    assert direct_env.message == "Bearer ***"
    Draft202012Validator(errors_schema).validate(direct_env.to_abi_dict())

    assert mask_secret("abcdef123456", keep_prefix=2, keep_suffix=2) == "ab***56"
    assert mask_secret("") == "***"
    assert "Bearer ***" in redact_text("Bearer tok_demo_secret_123")

    redacted = redact_mapping(
        {
            "api_key": "raw_api_key_val",
            "nested": {"webhook_secret": "whsec_demo123456", "safe": "hello"},
            "items": ["Authorization: Bearer abc.def.ghi", {"token": "tok_999"}],
        }
    )
    assert redacted["api_key"] == "***"
    assert redacted["nested"]["webhook_secret"] == "***"
    assert redacted["nested"]["safe"] == "hello"
    assert redacted["items"][0] == "Authorization: Bearer ***"
    assert redacted["items"][1]["token"] == "***"

    # 第 2 轮安全加固：wss:// 查询参数、新增敏感头/双形态键、中文边界及冒号复合 Bearer
    leak_samples = [
        (
            "连接失败: wss://ws.example.invalid/v1/chat?x-api-key=secret_ws_999&bot_token=bt_888",
            ("secret_ws_999", "bt_888"),
        ),
        (
            "ws://stream.example.invalid/audio?client-secret=cs_ws_111&ok=keep",
            ("cs_ws_111",),
        ),
        (
            "header x-api-key: raw_header_secret_111 rejected",
            ("raw_header_secret_111",),
        ),
        (
            "headers bot-token=bt_dash_222 private-key=pk_val_333 set-cookie: sid_444",
            ("bt_dash_222", "pk_val_333", "sid_444"),
        ),
        (
            "cookie: session_raw_555; x_api_key=xak_under_666",
            ("session_raw_555", "xak_under_666"),
        ),
        (
            "配置错误：密钥whsec_abcdef123456无效",
            ("abcdef123456",),
        ),
        (
            "参数错误token=cn_secret_val_999不合法",
            ("cn_secret_val_999",),
        ),
        (
            "Authorization: Bearer part1:secret_part2_leak",
            ("part1", "secret_part2_leak"),
        ),
    ]
    for raw_text, forbidden_secrets in leak_samples:
        cleaned = redact_text(raw_text)
        for sec in forbidden_secrets:
            assert sec not in cleaned
    assert "ok=keep" in redact_text(leak_samples[1][0])
    assert redact_text("配置错误：密钥whsec_abcdef123456无效") == "配置错误：密钥whsec_***无效"
    assert (
        redact_text("Authorization: Bearer part1:secret_part2_leak")
        == "Authorization: Bearer ***"
    )


def test_redact_text_json_quoted_token_cookie_and_url_punctuation() -> None:
    # 1. JSON 双引号、转义引号及 Python 字典单引号键值脱敏
    json_raw = (
        '{"error": "invalid credentials", "x-api-key": "raw_api_999", '
        '"token": "raw_tok_888", "client_secret": "raw_cs_777"}'
    )
    json_cleaned = redact_text(json_raw)
    assert json_cleaned == (
        '{"error": "invalid credentials", "x-api-key": "***", '
        '"token": "***", "client_secret": "***"}'
    )

    escaped_raw = r'{\"x-api-key\": \"escaped_secret_111\", \"bot_token\": \"escaped_bt_222\"}'
    escaped_cleaned = redact_text(escaped_raw)
    assert escaped_cleaned == r'{\"x-api-key\": \"***\", \"bot_token\": \"***\"}'

    dict_raw = "{'api_key': 'py_secret_333', 'signing_secret': 'py_ss_444', 'msg': 'ok'}"
    dict_cleaned = redact_text(dict_raw)
    assert dict_cleaned == "{'api_key': '***', 'signing_secret': '***', 'msg': 'ok'}"

    # 2. Authorization: Token 与多参数 Cookie / Set-Cookie 整值脱敏
    assert redact_text("Authorization: Token raw_token_555") == "Authorization: Token ***"
    assert (
        redact_text('{"Authorization": "Token raw_token_555"}')
        == '{"Authorization": "Token ***"}'
    )
    assert (
        redact_text("Cookie: a=1; session_id=secret_cookie_val; token=ck_tok")
        == "Cookie: ***"
    )
    assert (
        redact_text("Set-Cookie: sid=xyz; Path=/; HttpOnly\nUser-Agent: botbod")
        == "Set-Cookie: ***\nUser-Agent: botbod"
    )
    assert (
        redact_text('{"cookie": "a=1; session_id=secret", "safe": "ok"}')
        == '{"cookie": "***", "safe": "ok"}'
    )

    # 3. URL 尾部外围英文标点保留及畸形 URL 口令脱敏
    assert (
        redact_text("err (https://api.example.com/v1?token=paren_tok_123, ok)")
        == "err (https://api.example.com/v1?token=***, ok)"
    )
    assert (
        redact_text("err (https://api.example.com/v1?token=paren_tok_123)")
        == "err (https://api.example.com/v1?token=***)"
    )
    malformed_cleaned = redact_text("https://[bad:pass_888@host/v1?token=bad_tok_777")
    assert "pass_888" not in malformed_cleaned
    assert "bad_tok_777" not in malformed_cleaned

    # 4. 正常键名、配置项及常规错误文案零误伤
    benign_samples = [
        "token_count=128 max_tokens=4096 cookie_policy=strict secret_ref=vault://kv/app",
        "token expired or invalid token received",
        '{"error": "invalid credentials", "token_count": 128}',
    ]
    for sample in benign_samples:
        assert redact_text(sample) == sample


def test_redact_text_linear_performance_and_quoted_escaped_escapes() -> None:
    # 1. 100KB 连续右括号 URL 与 100KB 未闭合转义引号/反斜杠必须保持严格线性耗时 (< 0.5s)
    url_payload = "https://a.b/v?token=" + ("a" * 10000) + (")" * 90000)
    t0 = time.perf_counter()
    url_redacted = redact_text(url_payload)
    url_elapsed = time.perf_counter() - t0
    assert url_elapsed < 0.5
    assert url_redacted.startswith("https://a.b/v?token=***")
    assert url_redacted.endswith(")" * 90000)

    kv_payload = "token=" + ("a" * 10000) + (")" * 90000)
    t0 = time.perf_counter()
    kv_redacted = redact_text(kv_payload)
    kv_elapsed = time.perf_counter() - t0
    assert kv_elapsed < 0.5
    assert kv_redacted == "token=***" + (")" * 90000)

    unclosed_escaped_slashes = r'{\"secret\": \"' + ("\\" * 100000)
    t0 = time.perf_counter()
    assert redact_text(unclosed_escaped_slashes) == unclosed_escaped_slashes
    assert (time.perf_counter() - t0) < 0.5

    unclosed_escaped_quotes = r'{\"secret\": \"' + (r'\"' * 50000)
    t0 = time.perf_counter()
    redact_text(unclosed_escaped_quotes)
    assert (time.perf_counter() - t0) < 0.5

    # 2. 引号包裹 Bearer / Token 认证令牌脱敏并保留外围引号
    assert redact_text('Authorization: Bearer "raw_secret_555"') == 'Authorization: Bearer "***"'
    assert redact_text("Authorization: Bearer 'raw_secret_555'") == "Authorization: Bearer '***'"
    assert redact_text('Authorization: Token "raw_secret_555"') == 'Authorization: Token "***"'
    assert redact_text("Authorization: Token 'raw_secret_555'") == "Authorization: Token '***'"
    assert (
        redact_text(r'Authorization: Token \"raw_secret_555\"')
        == r'Authorization: Token \"***\"'
    )
    assert (
        redact_text(r'{"Authorization": "Bearer \"raw_secret_555\""}')
        == r'{"Authorization": "Bearer \"***\""}'
    )
    assert (
        redact_text(r'{"Authorization": "Token \"raw_secret_555\""}')
        == r'{"Authorization": "Token \"***\""}'
    )

    # 3. JSON / 字典字符串内嵌多参数 Cookie / Set-Cookie 与非引号 Cookie 保留冒号后空格
    assert (
        redact_text('{"header": "Cookie: a=1; session_id=secret_cookie_val"}')
        == '{"header": "Cookie: ***"}'
    )
    assert (
        redact_text("{'header': 'Cookie: a=1; session_id=secret_cookie_val'}")
        == "{'header': 'Cookie: ***'}"
    )
    assert (
        redact_text(r'{\"header\": \"Cookie: a=1; session_id=secret_cookie_val\"}')
        == r'{\"header\": \"Cookie: ***\"}'
    )
    assert (
        redact_text(r'{"header": "Cookie: \"a=1\"; session_id=secret_cookie_val"}')
        == '{"header": "Cookie: ***"}'
    )
    assert (
        redact_text('{"header": "Set-Cookie: sid=sc_999; Path=/; HttpOnly"}')
        == '{"header": "Set-Cookie: ***"}'
    )
    assert redact_text('Cookie: "a=1"; session_id=secret_cookie_val') == "Cookie: ***"

    # 4. 二次转义 JSON 字符串值内部含转义引号不截断泄漏后段
    escaped_nested = redact_text(r'{\"secret\": \"abc\\\"def\"}')
    assert "def" not in escaped_nested
    assert escaped_nested == r'{\"secret\": \"***\"}'

    # 5. 正常文案零误伤复核
    assert (
        redact_text('{"error": "token expired", "detail": "invalid token"}')
        == '{"error": "token expired", "detail": "invalid token"}'
    )
    assert (
        redact_text("token_count=128 cookie_policy=strict secret_ref=vault://kv/app")
        == "token_count=128 cookie_policy=strict secret_ref=vault://kv/app"
    )


def test_redact_text_r5_single_backslash_escapes_and_quoted_auth_tokens() -> None:
    # 1. 二次转义单反斜杠合法转义序列（\/、\t、\u003d）及内嵌 Cookie
    assert redact_text(r'{\"secret\": \"abc\/def\"}') == r'{\"secret\": \"***\"}'
    assert redact_text(r'{\"secret\": \"abc\tdef\"}') == r'{\"secret\": \"***\"}'
    assert redact_text(r'{\"secret\": \"abc\u003ddef\"}') == r'{\"secret\": \"***\"}'
    assert (
        redact_text(r'{\"header\": \"Cookie: a=1\/b; session_id=sec123\"}')
        == r'{\"header\": \"Cookie: ***\"}'
    )
    assert (
        redact_text(r'{\"header\": \"Cookie: a=1\t; session_id=sec123\"}')
        == r'{\"header\": \"Cookie: ***\"}'
    )

    # 2. 引号内含转义引号及奇数/三重反斜杠引号的 Bearer / Token / Basic 认证头
    assert redact_text('Authorization: Bearer "abc\\"def"') == 'Authorization: Bearer "***"'
    assert redact_text('Authorization: Token "abc\\"def"') == 'Authorization: Token "***"'
    assert redact_text('Authorization: Basic "abc\\"def"') == 'Authorization: Basic "***"'
    assert (
        redact_text(r'Authorization: Bearer \"raw_secret_555\"')
        == r'Authorization: Bearer \"***\"'
    )
    assert (
        redact_text(r'Authorization: Bearer \\\"raw_secret_555\\\"')
        == r'Authorization: Bearer \\\"***\\\"'
    )
    assert (
        redact_text(r'Authorization: Token \\\"raw_secret_555\\\"')
        == r'Authorization: Token \\\"***\\\"'
    )
    assert (
        redact_text(r'{"Authorization": "Bearer \\\"raw_secret_555\\\""}')
        == r'{"Authorization": "Bearer \\\"***\\\""}'
    )
    assert (
        redact_text(r'{"Authorization": "Token \\\"raw_secret_555\\\""}')
        == r'{"Authorization": "Token \\\"***\\\""}'
    )

    # 3. 100KB 畸形认证头与单反斜杠转义键值必须保持严格线性耗时 (< 0.5s)
    for payload in (
        'Authorization: Bearer "' + ("a" * 100000),
        r'Authorization: Bearer \"' + ("\\" * 100000),
        r'Authorization: Bearer \\\"' + ("\\" * 100000),
        r'{\"secret\": \"' + (r"\/" * 50000),
    ):
        t0 = time.perf_counter()
        redact_text(payload)
        assert (time.perf_counter() - t0) < 0.5


class _DummyAdapter(BotAdapter):
    def __init__(self) -> None:
        self._sink: EventSink | None = None

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, status=HealthState.OK, latency_ms=1.0, detail="ok")

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        if self._sink is not None:
            await self._sink.emit(
                OutboundEvent.agent_status(
                    bot_id=turn_ctx.bot_id,
                    session_id=turn_ctx.session_id,
                    state=AgentLifecycleState.THINKING,
                    task_id="task-dummy-01",
                    node_id=turn_ctx.node_id,
                )
            )
            await self._sink.emit(
                OutboundEvent.text_delta(
                    bot_id=turn_ctx.bot_id,
                    session_id=turn_ctx.session_id,
                    text="hello",
                    final=True,
                    task_id="task-dummy-01",
                )
            )
        return DispatchAck(
            accepted=True,
            task_id="task-dummy-01",
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=1000,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        return CancelAck(task_id=task_id, cancelled=True, final_state=CancelFinalState.CANCELLED)

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: EventSink) -> None:
        self._sink = sink


async def test_bot_adapter_lifecycle_and_default_voice_rejection() -> None:
    adapter = _DummyAdapter()
    sink = AsyncQueueEventSink()
    await adapter.subscribe_events(sink)

    health = await adapter.health_check()
    assert health.healthy is True

    ack = await adapter.dispatch_turn(
        TurnContext(
            turn_id="turn-1",
            node_id="node-1",
            bot_id="grok-bot",
            session_id="sess-1",
            modality=TurnModality.TEXT,
            text="hi",
        )
    )
    assert ack.accepted is True
    assert sink.qsize() == 2
    drained = sink.drain()
    assert drained[0].event_type == EventType.AGENT_STATUS
    assert drained[1].event_type == EventType.TEXT_DELTA

    cancel_ack = await adapter.cancel_task("task-dummy-01")
    assert isinstance(cancel_ack, CancelAck)
    assert cancel_ack.cancelled is True

    approval_ack = await adapter.submit_approval(
        "99999999-9999-4999-8999-999999999999",
        ApprovalDecisionInput(
            approval_id="99999999-9999-4999-8999-999999999999",
            interaction_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            decision="approve",
            nonce_token="nonce_abi_0123456789abcdef0123456789abcdef",
            source=ApprovalSource.TOUCH_WIDGET,
        ),
    )
    assert isinstance(approval_ack, ApprovalAck)
    assert approval_ack.accepted is True

    with pytest.raises(AdapterError) as exc_info:
        await adapter.open_voice_stream(
            VoiceSessionInput(
                session_id="vs-1",
                node_id="node-1",
                sample_rate=24000,
                channels=1,
                frame_samples=960,
                codec=VoiceCodec.PCM16LE,
            )
        )
    assert exc_info.value.code == AdapterErrorCode.UNSUPPORTED_CAPABILITY

    captured: list[OutboundEvent] = []
    cb_sink = CallableEventSink(lambda evt: captured.append(evt))
    await cb_sink.emit(drained[0])
    assert len(captured) == 1
    await adapter.close()
