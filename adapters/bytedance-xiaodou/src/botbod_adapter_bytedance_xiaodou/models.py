"""字节小豆适配器内部传输模型、任务跟踪与回调解析结果定义。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ._sdk_compat import ApprovalDecisionValue, DispatchTaskStatus


class InboundEventKind(StrEnum):
    """外部开放平台回调解析后的事件类别。"""

    TEXT = "text"
    INTERACTIVE_CARD = "interactive_card"
    CARD_DEGRADED = "card_degraded"


class ParsedCallbackEvent(BaseModel):
    """开放平台入站事件解析后的标准化中间结构。"""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(min_length=1, max_length=256)
    session_id: str = Field(min_length=1, max_length=128)
    kind: InboundEventKind
    text: str = ""
    card_id: str | None = Field(default=None, max_length=64)
    card_title: str | None = Field(default=None, max_length=256)
    card_body: str | None = None
    raw_error_reason: str | None = Field(default=None, max_length=512)
    task_id: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CallbackParseOutcome(BaseModel):
    """入站验签与回调解析结果载体。"""

    model_config = ConfigDict(extra="forbid")

    is_challenge: bool = False
    challenge_response: dict[str, Any] | None = None
    event: ParsedCallbackEvent | None = None


class TransportSendResult(BaseModel):
    """传输层出站消息发送结果。"""

    model_config = ConfigDict(extra="forbid")

    accepted: bool = True
    external_message_id: str | None = None
    platform: str
    retried_after_refresh: bool = False


class TransportApprovalResult(BaseModel):
    """传输层审批状态同步回执。"""

    model_config = ConfigDict(extra="forbid")

    delivered: bool = True
    platform: str
    aborted_outbound: bool = False
    notice_id: str | None = None


class TaskRecord(BaseModel):
    """活跃与已完成派发任务的内部生命周期状态记录。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    turn_id: str = Field(min_length=1, max_length=64)
    session_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    bot_id: str = Field(min_length=1, max_length=64)
    status: DispatchTaskStatus = DispatchTaskStatus.RUNNING
    cancelled: bool = False
    approval_id: str | None = None


class PendingApprovalRecord(BaseModel):
    """挂起审批与物理裁决拦截状态记录。"""

    model_config = ConfigDict(extra="forbid")

    approval_id: str
    session_id: str
    task_id: str | None = None
    pending_text: str | None = None
    decision: ApprovalDecisionValue | None = None
    aborted: bool = False
    resolved: bool = False


__all__ = [
    "CallbackParseOutcome",
    "InboundEventKind",
    "ParsedCallbackEvent",
    "PendingApprovalRecord",
    "TaskRecord",
    "TransportApprovalResult",
    "TransportSendResult",
]
