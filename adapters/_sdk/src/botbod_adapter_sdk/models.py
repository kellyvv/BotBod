"""BotBod 北向适配器 ABI 数据模型、8 类生命周期事件与 BotAdapter 抽象基类。"""

from __future__ import annotations

import asyncio
import inspect
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from .errors import AdapterError, AdapterErrorCode, ErrorEnvelope

UUID4_PATTERN = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
BOT_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$"
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"


def _reject_bool_value(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("数值字段不接受布尔值")
    return value


def _require_strict_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("数值字段必须为严格整数，不接受布尔、浮点或字符串")
    return value


NonBoolInt = Annotated[int, BeforeValidator(_reject_bool_value)]
NonBoolFloat = Annotated[float, BeforeValidator(_reject_bool_value)]
StrictSdkInt = Annotated[int, BeforeValidator(_require_strict_int)]


class HealthState(StrEnum):
    """适配器健康状态枚举。"""

    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class MediaKind(StrEnum):
    """媒体附件类型枚举。"""

    AUDIO = "audio"
    IMAGE = "image"
    FILE = "file"


class TurnModality(StrEnum):
    """入站交互模态枚举。"""

    TEXT = "text"
    VOICE = "voice"
    IMAGE = "image"
    MIXED = "mixed"


class DispatchTaskStatus(StrEnum):
    """派活确认返回的任务初始状态枚举。"""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"


class CancelFinalState(StrEnum):
    """任务终态枚举。"""

    CANCELLED = "cancelled"
    ALREADY_FINISHED = "already_finished"


class ApprovalDecisionValue(StrEnum):
    """审批裁决枚举。"""

    APPROVE = "approve"
    DENY = "deny"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class ApprovalSource(StrEnum):
    """审批来源枚举，严格对齐 spec/adapter-abi/v1/interface.schema.json。"""

    TOUCH_WIDGET = "touch_widget"
    PHYSICAL_BUTTON = "physical_button"
    TIMEOUT_FAIL_CLOSED = "timeout_fail_closed"


class VoiceCodec(StrEnum):
    """实时语音编码枚举。"""

    PCM16LE = "pcm16le"
    OPUS = "opus"
    LC3 = "lc3"


class EventType(StrEnum):
    """出站生命周期事件类型枚举，严格对应 8 类标准事件。"""

    AGENT_STATUS = "agent_status"
    TEXT_DELTA = "text_delta"
    ASSISTANT_CARD = "assistant_card"
    APPROVAL_PROMPT = "approval_prompt"
    TTS_AUDIO = "tts_audio"
    DEVICE_INVOKE = "device_invoke"
    TASK_DONE = "task_done"
    TASK_ERROR = "task_error"


class AgentLifecycleState(StrEnum):
    """智能体运行时状态枚举。"""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    RESPONDING = "responding"
    SPEAKING = "speaking"
    WAITING_APPROVAL = "waiting_approval"
    ERROR = "error"
    OFFLINE = "offline"


class RiskLevel(StrEnum):
    """物理审批风险等级枚举。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TtsMimeType(StrEnum):
    """TTS 音频分片 MIME 类型枚举。"""

    AUDIO_MPEG = "audio/mpeg"
    AUDIO_PCM = "audio/pcm"
    AUDIO_OPUS = "audio/opus"


class TaskDoneFinalState(StrEnum):
    """task_done 事件终态枚举。"""

    COMPLETED = "completed"
    CANCELLED = "cancelled"


class _AbiBaseModel(BaseModel):
    """ABI 模型基类，提供精确省略 None 可选键的序列化方法。"""

    def to_abi_dict(self) -> dict[str, Any]:
        """导出符合 Adapter-ABI/1.0 Schema 的字典（省略值为 None 的可选键）。"""
        return self.model_dump(mode="json", exclude_none=True)


class HealthStatus(_AbiBaseModel):
    """适配器健康检查返回结构。"""

    model_config = ConfigDict(extra="forbid")

    healthy: bool
    status: HealthState
    latency_ms: NonBoolFloat = Field(ge=0)
    detail: str = Field(max_length=512)


class MediaItem(_AbiBaseModel):
    """入站多媒体条目结构。"""

    model_config = ConfigDict(extra="forbid")

    kind: MediaKind
    mime_type: str = Field(min_length=3, max_length=128)
    byte_length: NonBoolInt = Field(ge=0, le=16777216)
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    ref_uri: str | None = Field(default=None, min_length=1, max_length=512)


class OriginWidget(_AbiBaseModel):
    """触发本轮对话的前端控件元数据，允许携带扩展字段。"""

    model_config = ConfigDict(extra="allow")

    widget_id: str = Field(min_length=1, max_length=79)
    interaction_id: str = Field(pattern=UUID4_PATTERN)
    option_index: NonBoolInt = Field(ge=0, le=7)
    message_id: str | None = Field(default=None, min_length=1, max_length=79)


class TurnContext(_AbiBaseModel):
    """派发给北向适配器的标准化交互上下文。"""

    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(min_length=1, max_length=64)
    node_id: str = Field(min_length=1, max_length=128)
    bot_id: str = Field(pattern=BOT_ID_PATTERN)
    session_id: str = Field(min_length=1, max_length=128)
    modality: TurnModality
    text: str | None = Field(default=None, max_length=65536)
    audio_ref: MediaItem | None = None
    media_items: list[MediaItem] | None = Field(default=None, max_length=16)
    origin_widget: OriginWidget | None = None
    user_intent_summary: str | None = Field(default=None, max_length=512)


class DispatchAck(_AbiBaseModel):
    """派发任务受理回执。"""

    model_config = ConfigDict(extra="forbid")

    accepted: bool
    task_id: str = Field(min_length=1, max_length=128)
    status: DispatchTaskStatus
    accepted_at_ms: NonBoolInt = Field(ge=0)


class CancelTaskInput(_AbiBaseModel):
    """取消任务入参模型。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)


class CancelAck(_AbiBaseModel):
    """取消任务回执模型。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    cancelled: bool
    final_state: CancelFinalState


class ApprovalDecisionInput(_AbiBaseModel):
    """物理审批裁决回传模型（向后兼容可选多选项索引与标签，仅非空时序列化）。"""

    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(pattern=UUID4_PATTERN)
    interaction_id: str = Field(pattern=UUID4_PATTERN)
    decision: ApprovalDecisionValue
    nonce_token: str = Field(min_length=32, max_length=128)
    source: ApprovalSource
    selected_option_index: StrictSdkInt | None = Field(default=None, ge=0, le=7)
    selected_option_label: str | None = Field(default=None, min_length=1, max_length=191)


ApprovalDecision = ApprovalDecisionInput


class ApprovalAck(_AbiBaseModel):
    """物理审批受理回执模型。"""

    model_config = ConfigDict(extra="forbid")

    accepted: bool
    approval_id: str = Field(pattern=UUID4_PATTERN)


class VoiceSessionInput(_AbiBaseModel):
    """实时语音流建立请求模型。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    sample_rate: Annotated[Literal[16000, 24000, 48000], BeforeValidator(_require_strict_int)]
    channels: Annotated[Literal[1], BeforeValidator(_require_strict_int)] = 1
    frame_samples: StrictSdkInt = Field(default=960, ge=160, le=2880)
    codec: VoiceCodec


VoiceSession = VoiceSessionInput


class VoiceStreamHandle(_AbiBaseModel):
    """实时语音流句柄模型。"""

    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    active: bool
    codec: VoiceCodec
    sample_rate: Annotated[Literal[16000, 24000, 48000], BeforeValidator(_require_strict_int)]


class AgentStatusPayload(BaseModel):
    """agent_status 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    state: AgentLifecycleState
    detail: str | None = Field(default=None, max_length=256)


class TextDeltaPayload(BaseModel):
    """text_delta 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    text: str
    final: bool


class AssistantCardPayload(BaseModel):
    """assistant_card 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    card_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=128)
    body: str = Field(min_length=1, max_length=2048)


class ApprovalPromptPayload(BaseModel):
    """approval_prompt 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    approval_id: str = Field(min_length=1, max_length=64)
    interaction_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=96)
    summary: str = Field(min_length=1, max_length=512)
    risk_level: RiskLevel


class TtsAudioPayload(BaseModel):
    """tts_audio 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    mime_type: TtsMimeType
    chunk_b64: str
    final: bool


class DeviceInvokePayload(BaseModel):
    """device_invoke 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    invoke_id: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=128)
    params: dict[str, Any]


class TaskDonePayload(BaseModel):
    """task_done 事件载荷模型（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    final_state: TaskDoneFinalState
    summary_text: str | None = None


EventPayloadModel = (
    AgentStatusPayload
    | TextDeltaPayload
    | AssistantCardPayload
    | ApprovalPromptPayload
    | TtsAudioPayload
    | DeviceInvokePayload
    | TaskDonePayload
    | ErrorEnvelope
)

_PAYLOAD_MODEL_BY_EVENT_TYPE: dict[EventType, type[BaseModel]] = {
    EventType.AGENT_STATUS: AgentStatusPayload,
    EventType.TEXT_DELTA: TextDeltaPayload,
    EventType.ASSISTANT_CARD: AssistantCardPayload,
    EventType.APPROVAL_PROMPT: ApprovalPromptPayload,
    EventType.TTS_AUDIO: TtsAudioPayload,
    EventType.DEVICE_INVOKE: DeviceInvokePayload,
    EventType.TASK_DONE: TaskDonePayload,
    EventType.TASK_ERROR: ErrorEnvelope,
}


def _now_ms() -> int:
    return int(time.time() * 1000)


class OutboundEvent(BaseModel):
    """对应 spec/adapter-abi/v1/events.schema.json 的标准化出站事件。"""

    model_config = ConfigDict(extra="forbid")

    event_type: EventType
    bot_id: str = Field(pattern=BOT_ID_PATTERN)
    session_id: str = Field(min_length=1, max_length=128)
    task_id: str | None = Field(default=None, min_length=1, max_length=128)
    node_id: str | None = Field(default=None, min_length=1, max_length=128)
    ts_ms: NonBoolInt = Field(default_factory=_now_ms, ge=0)
    payload: EventPayloadModel | dict[str, Any]

    @model_validator(mode="after")
    def _validate_payload_by_event_type(self) -> OutboundEvent:
        expected_cls = _PAYLOAD_MODEL_BY_EVENT_TYPE[self.event_type]
        if isinstance(self.payload, expected_cls):
            return self
        if isinstance(self.payload, BaseModel):
            raw_payload = self.payload.model_dump(mode="python")
        elif isinstance(self.payload, dict):
            raw_payload = self.payload
        else:
            raise ValueError("事件 payload 必须为对象或对应载荷模型")
        self.payload = expected_cls.model_validate(raw_payload)
        return self

    def to_abi_dict(self) -> dict[str, Any]:
        """精确序列化事件字典：省略为 None 的可选顶层字段，保留 task_error 全部 5 键。"""
        result: dict[str, Any] = {
            "event_type": str(self.event_type),
            "bot_id": self.bot_id,
            "session_id": self.session_id,
        }
        if self.task_id is not None:
            result["task_id"] = self.task_id
        if self.node_id is not None:
            result["node_id"] = self.node_id
        result["ts_ms"] = self.ts_ms

        if self.event_type == EventType.TASK_ERROR:
            assert isinstance(self.payload, ErrorEnvelope)
            result["payload"] = self.payload.to_abi_dict()
        else:
            assert isinstance(self.payload, BaseModel)
            result["payload"] = self.payload.model_dump(mode="json", exclude_none=True)
        return result

    @classmethod
    def agent_status(
        cls,
        *,
        bot_id: str,
        session_id: str,
        state: AgentLifecycleState | str,
        detail: str | None = None,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        payload_data: dict[str, Any] = {"state": state, **extra_fields}
        if detail is not None:
            payload_data["detail"] = detail
        return cls(
            event_type=EventType.AGENT_STATUS,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=AgentStatusPayload.model_validate(payload_data),
        )

    @classmethod
    def text_delta(
        cls,
        *,
        bot_id: str,
        session_id: str,
        text: str,
        final: bool = False,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        return cls(
            event_type=EventType.TEXT_DELTA,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=TextDeltaPayload.model_validate({"text": text, "final": final, **extra_fields}),
        )

    @classmethod
    def assistant_card(
        cls,
        *,
        bot_id: str,
        session_id: str,
        card_id: str,
        title: str,
        body: str,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        return cls(
            event_type=EventType.ASSISTANT_CARD,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=AssistantCardPayload.model_validate(
                {"card_id": card_id, "title": title, "body": body, **extra_fields}
            ),
        )

    @classmethod
    def approval_prompt(
        cls,
        *,
        bot_id: str,
        session_id: str,
        approval_id: str,
        interaction_id: str,
        title: str,
        summary: str,
        risk_level: RiskLevel | str,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        return cls(
            event_type=EventType.APPROVAL_PROMPT,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=ApprovalPromptPayload.model_validate(
                {
                    "approval_id": approval_id,
                    "interaction_id": interaction_id,
                    "title": title,
                    "summary": summary,
                    "risk_level": risk_level,
                    **extra_fields,
                }
            ),
        )

    @classmethod
    def tts_audio(
        cls,
        *,
        bot_id: str,
        session_id: str,
        mime_type: TtsMimeType | str,
        chunk_b64: str,
        final: bool,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        return cls(
            event_type=EventType.TTS_AUDIO,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=TtsAudioPayload.model_validate(
                {"mime_type": mime_type, "chunk_b64": chunk_b64, "final": final, **extra_fields}
            ),
        )

    @classmethod
    def device_invoke(
        cls,
        *,
        bot_id: str,
        session_id: str,
        invoke_id: str,
        command: str,
        params: dict[str, Any],
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        return cls(
            event_type=EventType.DEVICE_INVOKE,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=DeviceInvokePayload.model_validate(
                {"invoke_id": invoke_id, "command": command, "params": params, **extra_fields}
            ),
        )

    @classmethod
    def task_done(
        cls,
        *,
        bot_id: str,
        session_id: str,
        final_state: TaskDoneFinalState | str = TaskDoneFinalState.COMPLETED,
        summary_text: str | None = None,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
        **extra_fields: Any,
    ) -> OutboundEvent:
        payload_data: dict[str, Any] = {"final_state": final_state, **extra_fields}
        if summary_text is not None:
            payload_data["summary_text"] = summary_text
        return cls(
            event_type=EventType.TASK_DONE,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=TaskDonePayload.model_validate(payload_data),
        )

    @classmethod
    def task_error(
        cls,
        *,
        bot_id: str,
        session_id: str,
        error: AdapterError | ErrorEnvelope,
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
    ) -> OutboundEvent:
        envelope = error.to_envelope() if isinstance(error, AdapterError) else error
        return cls(
            event_type=EventType.TASK_ERROR,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=envelope,
        )


@runtime_checkable
class EventSink(Protocol):
    """事件接收槽协议，由中枢事件总线或测试夹具实现。"""

    async def emit(self, event: OutboundEvent) -> None:
        """接收并投递一条出站生命周期事件。"""
        ...


class AsyncQueueEventSink:
    """基于 asyncio.Queue 的内存事件接收槽，便于适配器转发与离线验证。"""

    def __init__(self, *, maxsize: int = 0) -> None:
        self._queue: asyncio.Queue[OutboundEvent] = asyncio.Queue(maxsize=maxsize)

    async def emit(self, event: OutboundEvent) -> None:
        await self._queue.put(event)

    async def get(self) -> OutboundEvent:
        return await self._queue.get()

    def drain(self) -> list[OutboundEvent]:
        events: list[OutboundEvent] = []
        while not self._queue.empty():
            events.append(self._queue.get_nowait())
        return events

    def qsize(self) -> int:
        return self._queue.qsize()


class CallableEventSink:
    """将同步或异步回调函数适配为标准 EventSink。"""

    def __init__(self, handler: Callable[[OutboundEvent], Awaitable[None] | None]) -> None:
        self._handler = handler

    async def emit(self, event: OutboundEvent) -> None:
        outcome = self._handler(event)
        if inspect.isawaitable(outcome):
            await outcome


class BotAdapter(ABC):
    """BotBod 北向云端智能体适配器抽象基类（Adapter-ABI/1.0）。"""

    @abstractmethod
    async def health_check(self) -> HealthStatus:
        """检查凭证配置与上游/本地网关连通性。"""

    @abstractmethod
    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """派发一轮标准化用户交互，须在 5 秒内返回受理回执。"""

    @abstractmethod
    async def cancel_task(self, task_id: str) -> CancelAck:
        """请求取消进行中的异步任务，必须返回 CancelAck。"""

    @abstractmethod
    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        """回传终端物理审批裁决，必须返回 ApprovalAck。"""

    @abstractmethod
    async def subscribe_events(self, sink: EventSink) -> None:
        """注册事件接收槽并持续推送标准 OutboundEvent。"""

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        """打开实时双工语音流；未开启 realtime_voice 能力的适配器默认拒绝。"""
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"适配器 {type(self).__name__} 未开启实时语音流能力 (session={session.session_id})",
        )

    async def close(self) -> None:
        """释放适配器持有的连接、后台任务或本地套接字资源。"""
        return None


__all__ = [
    "AgentLifecycleState",
    "AgentStatusPayload",
    "ApprovalAck",
    "ApprovalDecision",
    "ApprovalDecisionInput",
    "ApprovalDecisionValue",
    "ApprovalPromptPayload",
    "ApprovalSource",
    "AssistantCardPayload",
    "AsyncQueueEventSink",
    "BOT_ID_PATTERN",
    "BotAdapter",
    "CallableEventSink",
    "CancelAck",
    "CancelFinalState",
    "CancelTaskInput",
    "DeviceInvokePayload",
    "DispatchAck",
    "DispatchTaskStatus",
    "EventPayloadModel",
    "EventSink",
    "EventType",
    "HealthState",
    "HealthStatus",
    "MediaItem",
    "MediaKind",
    "OriginWidget",
    "OutboundEvent",
    "RiskLevel",
    "SHA256_HEX_PATTERN",
    "TaskDoneFinalState",
    "TaskDonePayload",
    "TextDeltaPayload",
    "TtsAudioPayload",
    "TtsMimeType",
    "TurnContext",
    "TurnModality",
    "UUID4_PATTERN",
    "VoiceCodec",
    "VoiceSession",
    "VoiceSessionInput",
    "VoiceStreamHandle",
]
