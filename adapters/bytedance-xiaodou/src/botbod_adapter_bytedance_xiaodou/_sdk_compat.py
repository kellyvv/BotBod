"""公共底座双路径导入兼容模块：同时支持独立安装模式与工作区免安装模式。"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

try:
    import botbod_adapter_sdk as _sdk
except ModuleNotFoundError:
    try:
        importlib.import_module("adapters._sdk")
        _sdk = importlib.import_module("botbod_adapter_sdk")
    except ModuleNotFoundError:
        # 当未以工作区根目录为模块根启动时，沿目录向上查找 adapters/_sdk/src 触发桥接
        for _parent in Path(__file__).resolve().parents:
            _candidate = _parent / "_sdk" / "src"
            if (_candidate / "botbod_adapter_sdk").is_dir():
                _candidate_str = str(_candidate)
                if _candidate_str not in sys.path:
                    sys.path.insert(0, _candidate_str)
                break
        _sdk = importlib.import_module("botbod_adapter_sdk")

from botbod_adapter_sdk import (
    BOT_ID_PATTERN,
    DEFAULT_SENSITIVE_KEYS,
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    AsyncQueueEventSink,
    BotAdapter,
    CallableEventSink,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    ErrorEnvelope,
    EventDeduplicator,
    EventSink,
    EventType,
    HealthState,
    HealthStatus,
    HttpResponseData,
    OriginWidget,
    OutboundEvent,
    SafeHttpClient,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
    VoiceStreamHandle,
    handle_challenge_request,
    is_hub_compatible,
    load_adapters,
    load_manifest_file,
    mask_secret,
    redact_mapping,
    redact_text,
    truncate_text_utf8_bytes,
    validate_manifest_data,
    verify_hmac_sha256_hex,
    verify_timestamp_window,
)

__all__ = [
    "AdapterError",
    "AdapterErrorCode",
    "AgentLifecycleState",
    "ApprovalAck",
    "ApprovalDecisionInput",
    "ApprovalDecisionValue",
    "ApprovalSource",
    "AsyncQueueEventSink",
    "BOT_ID_PATTERN",
    "BotAdapter",
    "CallableEventSink",
    "CancelAck",
    "CancelFinalState",
    "DEFAULT_SENSITIVE_KEYS",
    "DispatchAck",
    "DispatchTaskStatus",
    "ErrorEnvelope",
    "EventDeduplicator",
    "EventSink",
    "EventType",
    "HealthState",
    "HealthStatus",
    "HttpResponseData",
    "OriginWidget",
    "OutboundEvent",
    "SafeHttpClient",
    "TaskDoneFinalState",
    "TurnContext",
    "TurnModality",
    "VoiceCodec",
    "VoiceSessionInput",
    "VoiceStreamHandle",
    "handle_challenge_request",
    "is_hub_compatible",
    "load_adapters",
    "load_manifest_file",
    "mask_secret",
    "redact_mapping",
    "redact_text",
    "truncate_text_utf8_bytes",
    "validate_manifest_data",
    "verify_hmac_sha256_hex",
    "verify_timestamp_window",
]
