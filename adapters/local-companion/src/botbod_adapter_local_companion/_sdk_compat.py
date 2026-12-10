"""BotBod 公共底座双路径单例导入垫片。

在已安装包环境下直接导入 `botbod_adapter_sdk`；在未安装可编辑包的
仓库根工作区下先引导加载 `adapters._sdk`，确保所有基类与异常对象身份一致。
"""

from __future__ import annotations

try:
    import botbod_adapter_sdk  # noqa: F401
except ModuleNotFoundError:
    import adapters._sdk  # noqa: F401

from botbod_adapter_sdk import (  # noqa: E402
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    HealthState,
    HealthStatus,
    MediaItem,
    MediaKind,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
    VoiceSessionInput,
    VoiceStreamHandle,
    mask_secret,
    redact_mapping,
    redact_text,
)

__all__ = [
    "AdapterError",
    "AdapterErrorCode",
    "AgentLifecycleState",
    "ApprovalAck",
    "ApprovalDecisionInput",
    "BotAdapter",
    "CancelAck",
    "CancelFinalState",
    "DispatchAck",
    "DispatchTaskStatus",
    "EventSink",
    "HealthState",
    "HealthStatus",
    "MediaItem",
    "MediaKind",
    "OutboundEvent",
    "TaskDoneFinalState",
    "TurnContext",
    "TurnModality",
    "VoiceSessionInput",
    "VoiceStreamHandle",
    "mask_secret",
    "redact_mapping",
    "redact_text",
]
