"""xAI Grok Bot 入站回调载荷规范化与 8 类 OutboundEvent 映射器。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from botbod_adapter_sdk.errors import (
    MAX_ERROR_MESSAGE_LENGTH,
    RETRYABLE_ERROR_CODES,
    AdapterError,
    AdapterErrorCode,
    ErrorEnvelope,
)
from botbod_adapter_sdk.models import (
    AgentLifecycleState,
    OutboundEvent,
    RiskLevel,
    TaskDoneFinalState,
    TtsMimeType,
)
from pydantic import ValidationError

from .redaction import (
    format_validation_error,
    redact_grok_text,
    sanitize_grok_error_message,
)

_META_KEYS = frozenset(
    {
        "event_type",
        "type",
        "event",
        "bot_id",
        "session_id",
        "task_id",
        "node_id",
        "ts_ms",
        "payload",
    }
)

# 避免在 **extras 展开到 OutboundEvent 工厂类方法时与方法形参冲突
_RESERVED_EXTRA_KEYS = frozenset(
    {
        "cls",
        "self",
        "event_type",
        "payload",
        "bot_id",
        "session_id",
        "task_id",
        "node_id",
        "ts_ms",
    }
)


def _coerce_non_empty_str(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"入站事件字段 {field_name} 必须为非空字符串",
        )
    return value


def _extract_ts_ms(item: Mapping[str, Any], inner: Mapping[str, Any]) -> int | None:
    for candidate in (item.get("ts_ms"), inner.get("ts_ms")):
        if candidate is None:
            continue
        if isinstance(candidate, bool) or not isinstance(candidate, int) or candidate < 0:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "入站事件 ts_ms 必须为非负整数",
            )
        return candidate
    return None


def _extract_extra_fields(inner: Mapping[str, Any], excluded: set[str]) -> dict[str, Any]:
    blocked = excluded | _RESERVED_EXTRA_KEYS
    return {k: v for k, v in inner.items() if k not in blocked}


def _pick_non_empty_str(*candidates: Any) -> str | None:
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if candidate is not None and not isinstance(candidate, str):
            text = str(candidate).strip()
            if text:
                return text
    return None


def _map_single_event(
    item: Mapping[str, Any],
    *,
    default_bot_id: str,
    default_session_id: str | None,
    default_task_id: str | None,
    default_node_id: str | None,
    config: Any = None,
) -> tuple[OutboundEvent, bool]:
    raw_payload_obj = item.get("payload")
    if raw_payload_obj is not None and not isinstance(raw_payload_obj, Mapping):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "入站事件 payload 字段必须为 JSON 对象",
        )
    inner: Mapping[str, Any] = raw_payload_obj if raw_payload_obj is not None else item

    bot_id = str(item.get("bot_id") or inner.get("bot_id") or default_bot_id).strip()
    task_id = _pick_non_empty_str(item.get("task_id"), inner.get("task_id"), default_task_id)
    node_id = _pick_non_empty_str(item.get("node_id"), inner.get("node_id"), default_node_id)

    explicit_session_id = _pick_non_empty_str(
        item.get("session_id"),
        inner.get("session_id"),
        default_session_id,
    )
    has_explicit_session = explicit_session_id is not None
    session_id = explicit_session_id or node_id or task_id or "grok-session-default"
    ts_ms = _extract_ts_ms(item, inner)

    raw_type_val = item.get("event_type") or item.get("type") or item.get("event")
    if raw_type_val is None:
        if "text" in inner:
            raw_type = "text_delta_minimal"
        else:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "入站事件缺失 event_type/type 标识字段",
            )
    elif isinstance(raw_type_val, str) and raw_type_val.strip():
        raw_type = raw_type_val.strip().lower()
    else:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "入站事件类型标识必须为非空字符串",
        )

    try:
        if raw_type in {"agent_status", "status", "agent.status"}:
            state_raw = str(inner.get("state", "")).strip().lower()
            if not state_raw:
                raise AdapterError(AdapterErrorCode.PROTOCOL_ERROR, "agent_status 缺失 state 字段")
            state = AgentLifecycleState(state_raw)
            detail_raw = inner.get("detail")
            detail = (
                redact_grok_text(str(detail_raw), config=config, max_length=256)
                if detail_raw is not None
                else None
            )
            extras = _extract_extra_fields(inner, _META_KEYS | {"state", "detail"})
            return (
                OutboundEvent.agent_status(
                    bot_id=bot_id,
                    session_id=session_id,
                    state=state,
                    detail=detail,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"text_delta", "text.delta", "delta", "grok.reply", "text_delta_minimal"}:
            text_val = inner.get("text")
            if not isinstance(text_val, str):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "text_delta 缺失字符串类型 text 字段",
                )
            default_final = raw_type in {"grok.reply", "text_delta_minimal"}
            final_raw = inner.get("final", default_final)
            if not isinstance(final_raw, bool):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "text_delta 的 final 字段必须为布尔值",
                )
            extras = _extract_extra_fields(inner, _META_KEYS | {"text", "final"})
            return (
                OutboundEvent.text_delta(
                    bot_id=bot_id,
                    session_id=session_id,
                    text=text_val,
                    final=final_raw,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"assistant_card", "card", "assistant.card"}:
            card_id = str(inner.get("card_id") or f"card-{uuid.uuid4().hex[:12]}").strip()
            title = _coerce_non_empty_str(inner.get("title"), field_name="title")
            body = _coerce_non_empty_str(inner.get("body"), field_name="body")
            extras = _extract_extra_fields(inner, _META_KEYS | {"card_id", "title", "body"})
            return (
                OutboundEvent.assistant_card(
                    bot_id=bot_id,
                    session_id=session_id,
                    card_id=card_id,
                    title=title,
                    body=body,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"approval_prompt", "approval.request", "approval.prompt"}:
            approval_id = _coerce_non_empty_str(
                inner.get("approval_id"), field_name="approval_id"
            )
            interaction_id = _coerce_non_empty_str(
                inner.get("interaction_id"), field_name="interaction_id"
            )
            title = _coerce_non_empty_str(inner.get("title"), field_name="title")
            summary = _coerce_non_empty_str(inner.get("summary"), field_name="summary")
            risk_raw = str(inner.get("risk_level", "")).strip().lower()
            risk_level = RiskLevel(risk_raw)
            extras = _extract_extra_fields(
                inner,
                _META_KEYS | {"approval_id", "interaction_id", "title", "summary", "risk_level"},
            )
            return (
                OutboundEvent.approval_prompt(
                    bot_id=bot_id,
                    session_id=session_id,
                    approval_id=approval_id,
                    interaction_id=interaction_id,
                    title=title,
                    summary=summary,
                    risk_level=risk_level,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"tts_audio", "audio", "tts.audio"}:
            mime_raw = str(inner.get("mime_type", "")).strip().lower()
            mime_type = TtsMimeType(mime_raw)
            chunk_b64 = inner.get("chunk_b64")
            if not isinstance(chunk_b64, str):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "tts_audio 的 chunk_b64 字段必须为字符串",
                )
            final_raw = inner.get("final", True)
            if not isinstance(final_raw, bool):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "tts_audio 的 final 字段必须为布尔值",
                )
            extras = _extract_extra_fields(inner, _META_KEYS | {"mime_type", "chunk_b64", "final"})
            return (
                OutboundEvent.tts_audio(
                    bot_id=bot_id,
                    session_id=session_id,
                    mime_type=mime_type,
                    chunk_b64=chunk_b64,
                    final=final_raw,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"device_invoke", "device.invoke"}:
            invoke_id = _coerce_non_empty_str(inner.get("invoke_id"), field_name="invoke_id")
            command = _coerce_non_empty_str(inner.get("command"), field_name="command")
            params = inner.get("params", {})
            if not isinstance(params, Mapping):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "device_invoke 的 params 字段必须为字典对象",
                )
            extras = _extract_extra_fields(inner, _META_KEYS | {"invoke_id", "command", "params"})
            return (
                OutboundEvent.device_invoke(
                    bot_id=bot_id,
                    session_id=session_id,
                    invoke_id=invoke_id,
                    command=command,
                    params=dict(params),
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"task_done", "task.completed", "task.done"}:
            final_raw = str(inner.get("final_state", TaskDoneFinalState.COMPLETED)).strip().lower()
            final_state = TaskDoneFinalState(final_raw)
            summary_raw = inner.get("summary_text")
            summary_text = str(summary_raw) if summary_raw is not None else None
            extras = _extract_extra_fields(inner, _META_KEYS | {"final_state", "summary_text"})
            return (
                OutboundEvent.task_done(
                    bot_id=bot_id,
                    session_id=session_id,
                    final_state=final_state,
                    summary_text=summary_text,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                    **extras,
                ),
                has_explicit_session,
            )

        if raw_type in {"task_error", "error", "task.error"}:
            raw_code = str(inner.get("code", AdapterErrorCode.PROTOCOL_ERROR)).strip().upper()
            try:
                err_code = AdapterErrorCode(raw_code)
            except ValueError:
                err_code = AdapterErrorCode.PROTOCOL_ERROR
            err_msg = sanitize_grok_error_message(
                inner.get("message"),
                config=config,
                fallback="上游任务执行异常",
            )
            retryable_raw = inner.get("retryable")
            retryable = (
                bool(retryable_raw)
                if isinstance(retryable_raw, bool)
                else (err_code in RETRYABLE_ERROR_CODES)
            )
            retry_after_ms = inner.get("retry_after_ms")
            upstream_status = inner.get("upstream_status")
            envelope = ErrorEnvelope(
                code=err_code,
                message=err_msg,
                retryable=retryable,
                retry_after_ms=retry_after_ms,
                upstream_status=upstream_status,
            )
            return (
                OutboundEvent.task_error(
                    bot_id=bot_id,
                    session_id=session_id,
                    error=envelope,
                    task_id=task_id,
                    node_id=node_id,
                    ts_ms=ts_ms,
                ),
                has_explicit_session,
            )

        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"未知的 Grok 入站事件类型: {redact_grok_text(raw_type, config=config)}",
        )
    except AdapterError:
        raise
    except ValidationError as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"入站事件字段校验失败: {format_validation_error(exc, config=config)}",
            cause=exc,
        ) from exc
    except ValueError as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            (
                "入站事件字段校验失败: "
                f"{redact_grok_text(str(exc), config=config, max_length=MAX_ERROR_MESSAGE_LENGTH)}"
            ),
            cause=exc,
        ) from exc


def normalize_inbound_events_detailed(
    payload_data: Mapping[str, Any] | list[Any],
    *,
    default_bot_id: str = "grok-bot",
    default_session_id: str | None = None,
    default_task_id: str | None = None,
    default_node_id: str | None = None,
    config: Any = None,
) -> list[tuple[OutboundEvent, bool]]:
    """将 Grok Webhook 入站 JSON 载荷规范化，同时保留入站是否显式携带 session_id 的标志。"""
    if isinstance(payload_data, list):
        items = payload_data
    elif isinstance(payload_data, Mapping):
        batch = payload_data.get("events")
        if isinstance(batch, list):
            top_bot = str(payload_data.get("bot_id") or default_bot_id)
            top_sess = _pick_non_empty_str(payload_data.get("session_id"), default_session_id)
            top_task = _pick_non_empty_str(payload_data.get("task_id"), default_task_id)
            top_node = _pick_non_empty_str(payload_data.get("node_id"), default_node_id)
            events: list[tuple[OutboundEvent, bool]] = []
            for entry in batch:
                if not isinstance(entry, Mapping):
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        "批量入站事件列表中每条记录必须为对象",
                    )
                events.append(
                    _map_single_event(
                        entry,
                        default_bot_id=top_bot,
                        default_session_id=top_sess,
                        default_task_id=top_task,
                        default_node_id=top_node,
                        config=config,
                    )
                )
            return events
        items = [payload_data]
    else:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            "入站回调载荷必须为 JSON 对象或事件列表",
        )

    result: list[tuple[OutboundEvent, bool]] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "入站事件条目必须为 JSON 对象",
            )
        result.append(
            _map_single_event(
                entry,
                default_bot_id=default_bot_id,
                default_session_id=default_session_id,
                default_task_id=default_task_id,
                default_node_id=default_node_id,
                config=config,
            )
        )
    return result


def normalize_inbound_events(
    payload_data: Mapping[str, Any] | list[Any],
    *,
    default_bot_id: str = "grok-bot",
    default_session_id: str | None = None,
    default_task_id: str | None = None,
    default_node_id: str | None = None,
    config: Any = None,
) -> list[OutboundEvent]:
    """将 Grok Webhook 入站 JSON 载荷规范化为 8 类标准 OutboundEvent 列表。"""
    return [
        event
        for event, _has_explicit_session in normalize_inbound_events_detailed(
            payload_data,
            default_bot_id=default_bot_id,
            default_session_id=default_session_id,
            default_task_id=default_task_id,
            default_node_id=default_node_id,
            config=config,
        )
    ]


def normalize_slack_event(
    payload_data: Mapping[str, Any],
    *,
    bot_id: str = "grok-bot",
    session_id: str | None = None,
    task_id: str | None = None,
    node_id: str | None = None,
    config: Any = None,
) -> list[OutboundEvent]:
    """将 Slack Events API 事件载荷规范化为 OutboundEvent 列表。"""
    event_obj = payload_data.get("event")
    if not isinstance(event_obj, Mapping):
        return []

    event_type = str(event_obj.get("type", "")).strip().lower()
    if event_type not in {"message", "app_mention"}:
        return []

    text_val = event_obj.get("text")
    if not isinstance(text_val, str) or not text_val.strip():
        return []

    channel = str(event_obj.get("channel") or "slack-channel")
    thread_ts = str(event_obj.get("thread_ts") or event_obj.get("ts") or "")
    resolved_session = session_id or (f"slack:{thread_ts}" if thread_ts else f"slack:{channel}")

    extra: dict[str, Any] = {"channel": channel}
    if thread_ts:
        extra["thread_ts"] = thread_ts
    if event_obj.get("ts"):
        extra["slack_ts"] = str(event_obj["ts"])
    if event_obj.get("user"):
        extra["slack_user"] = str(event_obj["user"])

    try:
        return [
            OutboundEvent.text_delta(
                bot_id=bot_id,
                session_id=resolved_session,
                text=text_val,
                final=True,
                task_id=task_id,
                node_id=node_id,
                **extra,
            )
        ]
    except ValidationError as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            f"Slack 入站事件字段校验失败: {format_validation_error(exc, config=config)}",
            cause=exc,
        ) from exc
    except ValueError as exc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            (
                "Slack 入站事件字段校验失败: "
                f"{redact_grok_text(str(exc), config=config, max_length=MAX_ERROR_MESSAGE_LENGTH)}"
            ),
            cause=exc,
        ) from exc


__all__ = [
    "normalize_inbound_events",
    "normalize_inbound_events_detailed",
    "normalize_slack_event",
]
