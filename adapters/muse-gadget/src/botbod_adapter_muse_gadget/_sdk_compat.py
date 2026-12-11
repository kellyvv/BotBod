"""BotBod 公共底座双路径兼容导入桥接模块。"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import botbod_adapter_sdk as _sdk
except ModuleNotFoundError:
    try:
        from adapters import _sdk as _sdk
    except ModuleNotFoundError:
        _sdk_src = Path(__file__).resolve().parents[3] / "_sdk" / "src"
        if _sdk_src.is_dir() and str(_sdk_src) not in sys.path:
            sys.path.insert(0, str(_sdk_src))
        import botbod_adapter_sdk as _sdk

from botbod_adapter_sdk import (  # noqa: E402
    BOT_ID_PATTERN,
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecision,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    BotAdapter,
    CallableEventSink,
    CancelAck,
    CancelFinalState,
    CancelTaskInput,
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
    RiskLevel,
    TaskDoneFinalState,
    TtsMimeType,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSession,
    VoiceSessionInput,
    VoiceStreamHandle,
    map_http_status_to_error_code,
    mask_secret,
    parse_retry_after_ms,
    read_bounded_bytes,
    redact_mapping,
    redact_text,
)

__all__ = [
    "BOT_ID_PATTERN",
    "AdapterError",
    "AdapterErrorCode",
    "AgentLifecycleState",
    "ApprovalAck",
    "ApprovalDecision",
    "ApprovalDecisionInput",
    "ApprovalDecisionValue",
    "ApprovalSource",
    "AsyncQueueEventSink",
    "BotAdapter",
    "CallableEventSink",
    "CancelAck",
    "CancelFinalState",
    "CancelTaskInput",
    "DispatchAck",
    "DispatchTaskStatus",
    "ErrorEnvelope",
    "EventSink",
    "EventType",
    "HealthState",
    "HealthStatus",
    "MediaItem",
    "MediaKind",
    "OriginWidget",
    "OutboundEvent",
    "RiskLevel",
    "TaskDoneFinalState",
    "TtsMimeType",
    "TurnContext",
    "TurnModality",
    "VoiceCodec",
    "VoiceSession",
    "VoiceSessionInput",
    "VoiceStreamHandle",
    "_sdk",
    "map_http_status_to_error_code",
    "mask_secret",
    "parse_retry_after_ms",
    "read_bounded_bytes",
    "redact_mapping",
    "redact_text",
]
