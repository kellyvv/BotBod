"""审批来源跨协议双向映射、8 态别名归一化与 Adapter-ABI 契约模型测试。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import jsonschema
import pytest

from botbod_hub.core import (
    AdapterError,
    AdapterErrorCode,
    ApprovalDecision,
    ApprovalDecisionValue,
    ApprovalSource,
    CoreError,
    CoreErrorCode,
    ErrorEnvelope,
    OutboundEvent,
    TerminalState,
    TurnContext,
    TurnModality,
    normalize_approval_source,
    normalize_terminal_state,
    project_approval_source,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "events.schema.json").read_text(encoding="utf-8")
)
INTERFACE_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "interface.schema.json").read_text(
        encoding="utf-8"
    )
)
ERRORS_SCHEMA = json.loads(
    (REPO_ROOT / "spec" / "adapter-abi" / "v1" / "errors.schema.json").read_text(encoding="utf-8")
)


def test_approval_source_round_trip_across_all_protocols() -> None:
    """验证各协议审批来源枚举双向无损映射与非法源拦截。"""
    assert normalize_approval_source("options_widget") == ApprovalSource.OPTIONS_WIDGET
    assert normalize_approval_source("touch_widget") == ApprovalSource.TOUCH_SCREEN
    assert (
        normalize_approval_source("touch_widget", channel="options_widget")
        == ApprovalSource.OPTIONS_WIDGET
    )
    assert (
        normalize_approval_source(None, origin_kind="options_widget")
        == ApprovalSource.OPTIONS_WIDGET
    )
    assert normalize_approval_source("physical_button") == ApprovalSource.PHYSICAL_BUTTON
    assert normalize_approval_source("timeout_fail_closed") == ApprovalSource.TIMEOUT_FAIL_CLOSED

    # 投影至三大协议
    assert (
        project_approval_source(ApprovalSource.OPTIONS_WIDGET, "mcp_physical")
        == "options_widget"
    )
    assert project_approval_source(ApprovalSource.OPTIONS_WIDGET, "bbp_lite") == "touch_screen"
    assert project_approval_source(ApprovalSource.OPTIONS_WIDGET, "adapter_abi") == "touch_widget"

    assert project_approval_source(ApprovalSource.TOUCH_SCREEN, "mcp_physical") == "touch_screen"
    assert project_approval_source(ApprovalSource.TOUCH_SCREEN, "bbp_lite") == "touch_screen"
    assert project_approval_source(ApprovalSource.TOUCH_SCREEN, "adapter_abi") == "touch_widget"

    assert (
        project_approval_source(ApprovalSource.PHYSICAL_BUTTON, "adapter_abi") == "physical_button"
    )
    assert (
        project_approval_source(ApprovalSource.TIMEOUT_FAIL_CLOSED, "bbp_lite")
        == "timeout_fail_closed"
    )

    with pytest.raises(CoreError) as exc_info:
        normalize_approval_source("unknown_source")
    assert exc_info.value.code == CoreErrorCode.INVALID_ARGUMENT


def test_approval_decision_dual_export_contracts() -> None:
    """验证 ApprovalDecision 同时兼容安全底座四值源与北向 ABI 五键 Schema。"""
    aid = str(uuid.uuid4())
    iid = str(uuid.uuid4())
    nonce = "n" * 40
    dec = ApprovalDecision(
        approval_id=aid,
        interaction_id=iid,
        decision="approved",
        nonce_token=nonce,
        source="touch_widget",
        origin_kind="options_widget",
    )
    assert dec.decision == ApprovalDecisionValue.APPROVE
    assert dec.source == ApprovalSource.OPTIONS_WIDGET
    assert dec.to_security_source() == "options_widget"
    assert dec.to_bbp_source() == "touch_screen"
    assert dec.to_abi_source() == "touch_widget"

    abi_dict = dec.to_abi_dict()
    assert set(abi_dict.keys()) == {
        "approval_id",
        "interaction_id",
        "decision",
        "nonce_token",
        "source",
    }
    validator = jsonschema.Draft202012Validator(
        {
            "$defs": INTERFACE_SCHEMA["$defs"],
            "$ref": "#/$defs/approvalDecisionInput",
        }
    )
    assert list(validator.iter_errors(abi_dict)) == []


def test_terminal_state_alias_normalization() -> None:
    """验证所有历史别名与大小写变体均准确归一为小写 8 态枚举。"""
    cases = {
        "IDLE": TerminalState.IDLE,
        "idle": TerminalState.IDLE,
        "online": TerminalState.IDLE,
        "CAPTURING": TerminalState.LISTENING,
        "listening": TerminalState.LISTENING,
        "RUNNING": TerminalState.THINKING,
        "working": TerminalState.THINKING,
        "generating": TerminalState.RESPONDING,
        "SPEAKING": TerminalState.SPEAKING,
        "AWAITING_APPROVAL": TerminalState.WAITING_APPROVAL,
        "waiting_approval": TerminalState.WAITING_APPROVAL,
        "failed": TerminalState.ERROR,
        "OFFLINE": TerminalState.OFFLINE,
    }
    for raw, expected in cases.items():
        norm = normalize_terminal_state(raw)
        assert norm == expected
        assert norm.value == norm.value.lower()

    with pytest.raises(CoreError) as exc_info:
        normalize_terminal_state("nonexistent_state")
    assert exc_info.value.code == CoreErrorCode.INVALID_STATE_TRANSITION


def test_outbound_events_and_error_envelope_match_schemas(
    secret_samples: dict[str, str],
) -> None:
    """验证 8 类出站事件、TurnContext 与带秘密脱敏截断的 AdapterError 100% 对齐契约 Schema。"""
    events_validator = jsonschema.Draft202012Validator(EVENTS_SCHEMA)

    # 运行期拼接敏感凭据以检验脱敏与 512 字符截断
    long_secret_msg = (
        f"请求失败: {secret_samples['legacy_token']} {secret_samples['openai_like']} "
        + ("X" * 700)
    )
    err = AdapterError(
        AdapterErrorCode.UPSTREAM_TIMEOUT,
        long_secret_msg,
        upstream_status=504,
    )
    assert err.retryable is True
    assert len(err.message) <= 512
    assert secret_samples["legacy_token"] not in err.message
    assert secret_samples["openai_like"] not in err.message

    err_dict = err.to_dict()
    err_validator = jsonschema.Draft202012Validator(ERRORS_SCHEMA)
    assert list(err_validator.iter_errors(err_dict)) == []

    all_events = [
        OutboundEvent.agent_status(
            bot_id="grok-bot", session_id="s1", state=TerminalState.THINKING, detail="ok"
        ),
        OutboundEvent.text_delta(bot_id="grok-bot", session_id="s1", text="你好", final=True),
        OutboundEvent.assistant_card(
            bot_id="grok-bot", session_id="s1", card_id="c1", title="标题", body="内容"
        ),
        OutboundEvent.approval_prompt(
            bot_id="grok-bot",
            session_id="s1",
            approval_id=str(uuid.uuid4()),
            interaction_id=str(uuid.uuid4()),
            title="确认",
            summary="请确认操作",
            risk_level="high",
        ),
        OutboundEvent.tts_audio(
            bot_id="grok-bot",
            session_id="s1",
            mime_type="audio/mpeg",
            chunk_b64="AAAA",
            final=True,
        ),
        OutboundEvent.device_invoke(
            bot_id="grok-bot",
            session_id="s1",
            invoke_id="inv-1",
            command="sensors.read",
            params={"sensor_names": ["temperature"]},
        ),
        OutboundEvent.task_done(
            bot_id="grok-bot", session_id="s1", final_state="completed", summary_text="完成"
        ),
        OutboundEvent.task_error(
            bot_id="grok-bot",
            session_id="s1",
            error=ErrorEnvelope.model_validate(err_dict),
        ),
    ]
    for ev in all_events:
        raw = ev.to_abi_dict()
        assert list(events_validator.iter_errors(raw)) == []

    turn_ctx = TurnContext(
        turn_id="turn-01",
        node_id="esp32-01",
        bot_id="grok-bot",
        session_id="sess-01",
        modality=TurnModality.TEXT,
        text="测试对话",
    )
    ctx_validator = jsonschema.Draft202012Validator(
        {
            "$defs": INTERFACE_SCHEMA["$defs"],
            "$ref": "#/$defs/turnContext",
        }
    )
    assert list(ctx_validator.iter_errors(turn_ctx.to_abi_dict())) == []


def test_error_sanitization_surrogates_nulls_and_strict_512_budget(
    secret_samples: dict[str, str],
) -> None:
    """回归 9：孤立代理项、\\x00 清洗及 512 字符截断绝不超限也不二次破坏截断后缀。"""
    from botbod_hub.core.models import HubEvent

    bad_payload = (
        f"异常前缀 \ud800\x00\udfff {secret_samples['authorization_header']} "
        + ("字" * 600)
    )
    err = AdapterError(AdapterErrorCode.INTERNAL_ERROR, bad_payload)
    assert "\x00" not in err.message
    assert len(err.message) <= 512
    assert err.message.endswith("...<truncated>")
    assert secret_samples["authorization_header"] not in err.message
    # 确保可安全编码 UTF-8 且无代理项残留
    err.message.encode("utf-8", errors="strict")

    envelope = err.to_envelope()
    assert len(envelope.message) <= 512
    task_err_ev = OutboundEvent.task_error(
        bot_id="grok-bot",
        session_id="s-enc",
        error={"code": "INTERNAL_ERROR", "message": bad_payload, "retryable": False},
    )
    assert len(task_err_ev.payload.message) <= 512  # type: ignore[union-attr]
    assert "\x00" not in task_err_ev.payload.message  # type: ignore[union-attr]
    task_err_ev.payload.message.encode("utf-8", errors="strict")  # type: ignore[union-attr]

    core_err = CoreError(CoreErrorCode.ADAPTER_DISPATCH_ERROR, bad_payload)
    assert "\x00" not in core_err.message
    assert len(core_err.message) <= 512
    assert core_err.message.endswith("...<truncated>")
    core_err.message.encode("utf-8", errors="strict")

    hub_ev = HubEvent.from_adapter_event(
        {
            "event_type": "text_delta",
            "bot_id": "grok-bot",
            "session_id": "s-enc",
            "payload": {"text": "片段\ud800\x00正常", "final": True},
        }
    )
    assert "\x00" not in hub_ev.payload["text"]
    hub_ev.payload["text"].encode("utf-8", errors="strict")
