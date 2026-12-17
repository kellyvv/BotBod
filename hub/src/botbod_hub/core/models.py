"""BotBod 中枢核心数据模型、北向 ABI 契约、审批来源映射与脱敏异常（零依赖适配器 SDK）。"""

from __future__ import annotations

import inspect
import time
import uuid
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from botbod_hub.core.errors import (
    CoreError,
    CoreErrorCode,
    sanitize_core_text,
    sanitize_core_value,
)
from botbod_hub.media.errors import MAX_VOICE_BYTES
from botbod_hub.security.approval import ApprovalSource
from botbod_hub.security.redaction import redact_value

UUID4_PATTERN = (
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
BOT_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$"
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
SEMVER_PATTERN = (
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
COMPATIBLE_HUB_PATTERN = (
    r"^(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+"
    r"(?:\s*,\s*(>=|<=|>|<|==|~=|!=)\s*\d+\.\d+\.\d+)*$"
)
ENTRYPOINT_PATTERN = r"^[a-zA-Z_][a-zA-Z0-9_.]*:[a-zA-Z_][a-zA-Z0-9_]*$"

MAX_ERROR_MESSAGE_LENGTH = 512


def _now_ms() -> int:
    return int(time.time() * 1000)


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
StrictInt = Annotated[int, BeforeValidator(_require_strict_int)]


# =====================================================================
# 枚举与协议常量定义
# =====================================================================


class TerminalState(StrEnum):
    """统一 8 态小写终端状态枚举（严格对齐 events.schema.json 与 envelope.schema.json）。"""

    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    RESPONDING = "responding"
    SPEAKING = "speaking"
    WAITING_APPROVAL = "waiting_approval"
    ERROR = "error"
    OFFLINE = "offline"


class OfflineQueueState(StrEnum):
    """离线缓存队列回放子状态枚举。"""

    OFFLINE_QUEUED = "OFFLINE_QUEUED"
    DISPATCHED = "DISPATCHED"
    FAILED = "FAILED"


class HealthState(StrEnum):
    """适配器健康状态枚举。"""

    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class MediaKind(StrEnum):
    """多媒体附件类型枚举。"""

    AUDIO = "audio"
    IMAGE = "image"
    FILE = "file"


class TurnModality(StrEnum):
    """入站交互模态枚举。"""

    TEXT = "text"
    VOICE = "voice"
    IMAGE = "image"
    MIXED = "mixed"


class AdapterMaturity(StrEnum):
    """北向适配器成熟度四级分类。"""

    NATIVE = "native"
    COMPANION_SDK = "companion-sdk"
    BRIDGE_HYBRID = "bridge-hybrid"
    EXPERIMENTAL = "experimental"


class DispatchTaskStatus(StrEnum):
    """派发任务受理状态枚举。"""

    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"


class CancelFinalState(StrEnum):
    """任务取消终态枚举。"""

    CANCELLED = "cancelled"
    ALREADY_FINISHED = "already_finished"


class ApprovalDecisionValue(StrEnum):
    """物理审批裁决枚举。"""

    APPROVE = "approve"
    DENY = "deny"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class AbiApprovalSource(StrEnum):
    """北向 Adapter-ABI/1.0 冻结的审批来源枚举。"""

    TOUCH_WIDGET = "touch_widget"
    PHYSICAL_BUTTON = "physical_button"
    TIMEOUT_FAIL_CLOSED = "timeout_fail_closed"


class VoiceCodec(StrEnum):
    """实时双工语音流编解码枚举。"""

    PCM16LE = "pcm16le"
    OPUS = "opus"
    LC3 = "lc3"


class EventType(StrEnum):
    """Adapter-ABI/1.0 八类标准出站生命周期事件类型。"""

    AGENT_STATUS = "agent_status"
    TEXT_DELTA = "text_delta"
    ASSISTANT_CARD = "assistant_card"
    APPROVAL_PROMPT = "approval_prompt"
    TTS_AUDIO = "tts_audio"
    DEVICE_INVOKE = "device_invoke"
    TASK_DONE = "task_done"
    TASK_ERROR = "task_error"


class RiskLevel(StrEnum):
    """物理审批风险等级。"""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class TtsMimeType(StrEnum):
    """TTS 音频事件分片 MIME 类型。"""

    AUDIO_MPEG = "audio/mpeg"
    AUDIO_PCM = "audio/pcm"
    AUDIO_OPUS = "audio/opus"


class TaskDoneFinalState(StrEnum):
    """task_done 终态枚举。"""

    COMPLETED = "completed"
    CANCELLED = "cancelled"


class AdapterErrorCode(StrEnum):
    """严格对齐 spec/adapter-abi/v1/errors.schema.json 的 13 项标准错误码。"""

    AUTH_INVALID = "AUTH_INVALID"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    INVALID_TURN_CONTEXT = "INVALID_TURN_CONTEXT"
    TASK_NOT_FOUND = "TASK_NOT_FOUND"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    UNSUPPORTED_CAPABILITY = "UNSUPPORTED_CAPABILITY"
    BRIDGE_DISCONNECTED = "BRIDGE_DISCONNECTED"
    PROTOCOL_ERROR = "PROTOCOL_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


RETRYABLE_ADAPTER_ERROR_CODES: frozenset[AdapterErrorCode] = frozenset(
    {
        AdapterErrorCode.AUTH_EXPIRED,
        AdapterErrorCode.RATE_LIMITED,
        AdapterErrorCode.UPSTREAM_TIMEOUT,
        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
        AdapterErrorCode.BRIDGE_DISCONNECTED,
    }
)


# =====================================================================
# 审批来源（source）跨协议双向无损归一化与投影
# =====================================================================

_DECISION_ALIAS_MAP: dict[str, ApprovalDecisionValue] = {
    "approve": ApprovalDecisionValue.APPROVE,
    "approved": ApprovalDecisionValue.APPROVE,
    "deny": ApprovalDecisionValue.DENY,
    "reject": ApprovalDecisionValue.DENY,
    "rejected": ApprovalDecisionValue.DENY,
    "timeout": ApprovalDecisionValue.TIMEOUT,
    "cancel": ApprovalDecisionValue.CANCELLED,
    "cancelled": ApprovalDecisionValue.CANCELLED,
}

_PROTOCOL_SOURCE_PROJECTION: dict[str, dict[ApprovalSource, str]] = {
    "mcp_physical": {
        ApprovalSource.OPTIONS_WIDGET: "options_widget",
        ApprovalSource.TOUCH_SCREEN: "touch_screen",
        ApprovalSource.PHYSICAL_BUTTON: "physical_button",
        ApprovalSource.TIMEOUT_FAIL_CLOSED: "timeout_fail_closed",
    },
    "bbp_lite": {
        ApprovalSource.OPTIONS_WIDGET: "touch_screen",
        ApprovalSource.TOUCH_SCREEN: "touch_screen",
        ApprovalSource.PHYSICAL_BUTTON: "physical_button",
        ApprovalSource.TIMEOUT_FAIL_CLOSED: "timeout_fail_closed",
    },
    "adapter_abi": {
        ApprovalSource.OPTIONS_WIDGET: "touch_widget",
        ApprovalSource.TOUCH_SCREEN: "touch_widget",
        ApprovalSource.PHYSICAL_BUTTON: "physical_button",
        ApprovalSource.TIMEOUT_FAIL_CLOSED: "timeout_fail_closed",
    },
}


def normalize_approval_decision(
    raw_decision: ApprovalDecisionValue | str,
) -> ApprovalDecisionValue:
    """将跨协议审批裁决别名归一为四值规范 ApprovalDecisionValue。"""
    if isinstance(raw_decision, ApprovalDecisionValue):
        return raw_decision
    key = str(raw_decision).strip().lower()
    mapped = _DECISION_ALIAS_MAP.get(key)
    if mapped is None:
        raise CoreError(
            CoreErrorCode.INVALID_ARGUMENT,
            f"非法的审批决策枚举: {raw_decision!r}",
        )
    return mapped


def normalize_approval_source(
    raw_source: ApprovalSource | str | None = None,
    *,
    origin_kind: str | None = None,
    channel: str | None = None,
) -> ApprovalSource:
    """将各协议审批来源无损归一为安全底座四值规范 ApprovalSource。"""
    origin_norm = origin_kind.strip().lower() if isinstance(origin_kind, str) else ""
    channel_norm = channel.strip().lower() if isinstance(channel, str) else ""

    if origin_norm == "options_widget":
        if raw_source is not None:
            raw_key = str(raw_source).strip().lower()
            if raw_key == "timeout_fail_closed":
                return ApprovalSource.TIMEOUT_FAIL_CLOSED
            if raw_key == "physical_button":
                return ApprovalSource.PHYSICAL_BUTTON
            if raw_key not in {"", "options_widget", "touch_widget", "touch_screen"}:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    f"非法的审批来源枚举: {raw_source!r}",
                )
        return ApprovalSource.OPTIONS_WIDGET

    if raw_source is None:
        raise CoreError(CoreErrorCode.INVALID_ARGUMENT, "缺少审批来源 source")

    if isinstance(raw_source, ApprovalSource):
        return raw_source

    key = str(raw_source).strip().lower()
    if key == "options_widget":
        return ApprovalSource.OPTIONS_WIDGET
    if key == "physical_button":
        return ApprovalSource.PHYSICAL_BUTTON
    if key == "touch_screen":
        return ApprovalSource.TOUCH_SCREEN
    if key == "touch_widget":
        if channel_norm == "options_widget":
            return ApprovalSource.OPTIONS_WIDGET
        return ApprovalSource.TOUCH_SCREEN
    if key == "timeout_fail_closed":
        return ApprovalSource.TIMEOUT_FAIL_CLOSED

    raise CoreError(
        CoreErrorCode.INVALID_ARGUMENT,
        f"非法的审批来源枚举: {raw_source!r}",
    )


def project_approval_source(
    source: ApprovalSource | str,
    target_protocol: Literal["mcp_physical", "bbp_lite", "adapter_abi"],
    *,
    origin_kind: str | None = None,
    channel: str | None = None,
) -> str:
    """将规范审批来源无损投影为目标协议允许的枚举值。"""
    proto_key = str(target_protocol).strip().lower()
    mapping = _PROTOCOL_SOURCE_PROJECTION.get(proto_key)
    if mapping is None:
        raise CoreError(
            CoreErrorCode.INVALID_ARGUMENT,
            f"不支持的审批来源投影目标协议: {target_protocol!r}",
        )
    normalized = normalize_approval_source(source, origin_kind=origin_kind, channel=channel)
    return mapping[normalized]


# =====================================================================
# 错误信封与适配器统一异常
# =====================================================================


def _sanitize_abi_message(raw_message: str, fallback: str) -> str:
    return sanitize_core_text(
        raw_message,
        max_chars=MAX_ERROR_MESSAGE_LENGTH,
        fallback=fallback,
        strip_whitespace=True,
    )


class ErrorEnvelope(BaseModel):
    """严格对齐 errors.schema.json 的 5 键脱敏错误信封。"""

    model_config = ConfigDict(extra="forbid")

    code: AdapterErrorCode
    message: str = Field(min_length=1, max_length=MAX_ERROR_MESSAGE_LENGTH)
    retryable: bool
    retry_after_ms: NonBoolInt | None = Field(default=None, ge=0)
    upstream_status: NonBoolInt | None = Field(default=None, ge=100, le=599)

    @field_validator("message", mode="before")
    @classmethod
    def _redact_and_clip_message(cls, value: Any) -> str:
        raw = str(value) if value is not None else ""
        cleaned = _sanitize_abi_message(raw, "INTERNAL_ERROR")
        return cleaned

    def to_abi_dict(self) -> dict[str, Any]:
        """导出严格 5 键字典（保留值为 None 的 retry_after_ms 与 upstream_status）。"""
        return {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
            "retry_after_ms": self.retry_after_ms,
            "upstream_status": self.upstream_status,
        }


class AdapterError(Exception):
    """北向适配器标准化脱敏异常，兼容 13 项冻结错误码。"""

    def __init__(
        self,
        code: AdapterErrorCode | str,
        message: str,
        *,
        retryable: bool | None = None,
        retry_after_ms: int | None = None,
        upstream_status: int | None = None,
        cause: BaseException | None = None,
    ) -> None:
        if isinstance(code, AdapterErrorCode):
            resolved = code
        else:
            try:
                resolved = AdapterErrorCode(str(code))
            except ValueError:
                resolved = AdapterErrorCode.INTERNAL_ERROR

        self.code: AdapterErrorCode = resolved
        self.message: str = _sanitize_abi_message(message, str(resolved))
        self.retryable: bool = (
            (resolved in RETRYABLE_ADAPTER_ERROR_CODES)
            if retryable is None
            else bool(retryable)
        )
        if retry_after_ms is not None and (
            isinstance(retry_after_ms, bool)
            or not isinstance(retry_after_ms, int)
            or retry_after_ms < 0
        ):
            retry_after_ms = None
        self.retry_after_ms: int | None = retry_after_ms
        if upstream_status is not None and (
            isinstance(upstream_status, bool)
            or not isinstance(upstream_status, int)
            or not (100 <= upstream_status <= 599)
        ):
            upstream_status = None
        self.upstream_status: int | None = upstream_status
        self.cause: BaseException | None = cause
        super().__init__(f"[{resolved}] {self.message}")

    def to_envelope(self) -> ErrorEnvelope:
        """转换为标准 ErrorEnvelope 模型。"""
        return ErrorEnvelope(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            retry_after_ms=self.retry_after_ms,
            upstream_status=self.upstream_status,
        )

    def to_dict(self) -> dict[str, Any]:
        """导出严格对齐 errors.schema.json 的 5 键错误字典。"""
        return self.to_envelope().to_abi_dict()


# =====================================================================
# 北向 Adapter-ABI/1.0 契约模型（完全自包含）
# =====================================================================


class _AbiBaseModel(BaseModel):
    def to_abi_dict(self) -> dict[str, Any]:
        """导出符合 Adapter-ABI/1.0 Schema 的字典（省略 None 可选键）。"""
        return self.model_dump(mode="json", exclude_none=True)


class HealthStatus(_AbiBaseModel):
    """适配器健康检查返回结构。"""

    model_config = ConfigDict(extra="forbid")

    healthy: bool
    status: HealthState
    latency_ms: NonBoolFloat = Field(ge=0)
    detail: str = Field(max_length=512)


class MediaItem(_AbiBaseModel):
    """入站多媒体附件结构。"""

    model_config = ConfigDict(extra="forbid")

    kind: MediaKind
    mime_type: str = Field(min_length=3, max_length=128)
    byte_length: NonBoolInt = Field(ge=0, le=16777216)
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    ref_uri: str | None = Field(default=None, min_length=1, max_length=512)


class OriginWidget(_AbiBaseModel):
    """触发本轮对话的前端控件元数据（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    widget_id: str = Field(min_length=1, max_length=79)
    interaction_id: str = Field(pattern=UUID4_PATTERN)
    option_index: NonBoolInt = Field(ge=0, le=7)
    message_id: str | None = Field(default=None, min_length=1, max_length=79)


class TurnContext(_AbiBaseModel):
    """派发给北向适配器的标准化交互上下文（严格对齐 turnContext）。"""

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


class CancelAck(_AbiBaseModel):
    """取消任务回执。"""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1, max_length=128)
    cancelled: bool
    final_state: CancelFinalState


class ApprovalAck(_AbiBaseModel):
    """北向审批回执。"""

    model_config = ConfigDict(extra="forbid")

    accepted: bool
    approval_id: str = Field(pattern=UUID4_PATTERN)


class ApprovalDecision(BaseModel):
    """跨南向网关、安全门控与北向适配器的统一物理审批裁决桥梁模型。"""

    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(pattern=UUID4_PATTERN)
    interaction_id: str = Field(pattern=UUID4_PATTERN)
    decision: ApprovalDecisionValue
    nonce_token: str = Field(min_length=32, max_length=128)
    source: ApprovalSource
    node_id: str | None = Field(default=None, min_length=1, max_length=128)
    origin_kind: str | None = Field(default=None, max_length=64)
    channel: str | None = Field(default=None, max_length=64)
    selected_option_index: NonBoolInt | None = Field(default=None, ge=0, le=7)
    selected_option_label: str | None = Field(default=None, max_length=191)
    decided_at_ms: NonBoolInt | None = Field(default=None, ge=0)

    @model_validator(mode="before")
    @classmethod
    def _normalize_inbound_fields(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        payload = dict(data)
        if "decision" in payload and payload["decision"] is not None:
            payload["decision"] = normalize_approval_decision(payload["decision"])
        if "source" in payload or payload.get("origin_kind") == "options_widget":
            payload["source"] = normalize_approval_source(
                payload.get("source"),
                origin_kind=payload.get("origin_kind"),
                channel=payload.get("channel"),
            )
        return payload

    def to_security_source(self) -> str:
        """导出供安全底座 ApprovalGate.resolve 消费的四值规范 source。"""
        return project_approval_source(
            self.source,
            "mcp_physical",
            origin_kind=self.origin_kind,
            channel=self.channel,
        )

    def to_abi_source(self) -> str:
        """导出严格符合 Adapter-ABI/1.0 枚举的 source。"""
        return project_approval_source(
            self.source,
            "adapter_abi",
            origin_kind=self.origin_kind,
            channel=self.channel,
        )

    def to_bbp_source(self) -> str:
        """导出严格符合 BBP-Lite/1.0 枚举的 source。"""
        return project_approval_source(
            self.source,
            "bbp_lite",
            origin_kind=self.origin_kind,
            channel=self.channel,
        )

    def to_abi_dict(self, *, include_option_selection: bool = False) -> dict[str, Any]:
        """导出北向 approvalDecisionInput 字典；默认严格 5 键兼容旧桩，可按需附加索引与标签。"""
        out: dict[str, Any] = {
            "approval_id": self.approval_id,
            "interaction_id": self.interaction_id,
            "decision": str(self.decision),
            "nonce_token": self.nonce_token,
            "source": self.to_abi_source(),
        }
        if include_option_selection:
            if self.selected_option_index is not None:
                out["selected_option_index"] = int(self.selected_option_index)
            if self.selected_option_label is not None:
                clean_label = str(self.selected_option_label).strip()
                if clean_label:
                    out["selected_option_label"] = clean_label[:191]
        return out


class VoiceSession(_AbiBaseModel):
    """实时语音流建立参数（对齐 voiceSessionInput）。"""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=128)
    node_id: str = Field(min_length=1, max_length=128)
    sample_rate: Annotated[Literal[16000, 24000, 48000], BeforeValidator(_require_strict_int)]
    channels: Annotated[Literal[1], BeforeValidator(_require_strict_int)] = 1
    frame_samples: StrictInt = Field(default=960, ge=160, le=2880)
    codec: VoiceCodec


class VoiceStreamHandle(_AbiBaseModel):
    """实时语音流句柄（对齐 voiceStreamHandle，同时透明委托底层实时控制方法）。"""

    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    active: bool
    codec: VoiceCodec
    sample_rate: Annotated[Literal[16000, 24000, 48000], BeforeValidator(_require_strict_int)]

    _upstream_handle: Any = PrivateAttr(default=None)
    _adapter_ref: Any = PrivateAttr(default=None)

    def bind_upstream(
        self,
        upstream_handle: Any,
        *,
        adapter: Any = None,
    ) -> VoiceStreamHandle:
        """绑定底层适配器原始流句柄与适配器引用，保留实时推流、打断与关闭控制能力。"""
        self._upstream_handle = upstream_handle
        self._adapter_ref = adapter
        return self

    def _wrap_stream_error(self, exc: BaseException) -> AdapterError:
        if isinstance(exc, AdapterError):
            return exc
        if hasattr(exc, "code"):
            raw_code = getattr(exc, "code", None)
            raw_msg = getattr(exc, "message", None) or str(exc)
            try:
                return AdapterError(
                    AdapterErrorCode(str(raw_code)),
                    str(raw_msg),
                    retryable=getattr(exc, "retryable", None),
                    retry_after_ms=getattr(exc, "retry_after_ms", None),
                    upstream_status=getattr(exc, "upstream_status", None),
                    cause=exc,
                )
            except ValueError:
                pass
        return AdapterError(
            AdapterErrorCode.INTERNAL_ERROR,
            str(exc) or exc.__class__.__name__,
            cause=exc,
        )

    @property
    def is_connected(self) -> bool:
        """查询底层语音流是否仍处于活跃连接状态。"""
        if self._upstream_handle is not None and hasattr(self._upstream_handle, "is_connected"):
            return bool(self._upstream_handle.is_connected)
        return bool(self.active)

    @property
    def generation_id(self) -> int:
        """查询底层语音流当前世代序号（若支持）。"""
        if self._upstream_handle is not None and hasattr(self._upstream_handle, "generation_id"):
            return int(self._upstream_handle.generation_id)
        return 0

    async def send_audio(self, audio_bytes: bytes) -> None:
        """向上游实时语音流推送一帧音频数据。"""
        target = self._upstream_handle
        fn = getattr(target, "send_audio", None) if target is not None else None
        try:
            if callable(fn):
                res = fn(audio_bytes)
                if inspect.isawaitable(res):
                    await res
                return
            adapter_fn = (
                getattr(self._adapter_ref, "send_voice_audio", None)
                if self._adapter_ref is not None
                else None
            )
            if callable(adapter_fn):
                res = adapter_fn(self.stream_id, audio_bytes)
                if inspect.isawaitable(res):
                    await res
                return
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"语音流句柄 {self.stream_id} 未绑定有效的 send_audio 控制实现",
            retryable=False,
        )

    async def send_control(self, payload: Mapping[str, Any]) -> None:
        """向上游实时语音流发送控制信令帧。"""
        target = self._upstream_handle
        fn = getattr(target, "send_control", None) if target is not None else None
        if not callable(fn):
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                f"语音流句柄 {self.stream_id} 未提供 send_control 控制能力",
                retryable=False,
            )
        try:
            res = fn(payload)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        """触发实时语音流百毫秒级打断清空并维持连接。"""
        target = self._upstream_handle
        fn = getattr(target, "interrupt", None) if target is not None else None
        try:
            if callable(fn):
                try:
                    sig = inspect.signature(fn)
                    if "reason" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    ):
                        res = fn(reason=reason)
                    else:
                        res = fn()
                except (TypeError, ValueError):
                    res = fn(reason=reason)
                if inspect.isawaitable(res):
                    await res
                return
            adapter_fn = (
                getattr(self._adapter_ref, "interrupt_voice_stream", None)
                if self._adapter_ref is not None
                else None
            )
            if callable(adapter_fn):
                res = adapter_fn(self.stream_id, reason=reason)
                if inspect.isawaitable(res):
                    await res
                return
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"语音流句柄 {self.stream_id} 未绑定有效的 interrupt 控制实现",
            retryable=False,
        )

    async def wait_interrupted_ack(self, timeout_s: float = 0.5) -> bool:
        """等待服务端打断确认回执（若底层支持）。"""
        target = self._upstream_handle
        fn = getattr(target, "wait_interrupted_ack", None) if target is not None else None
        if not callable(fn):
            return False
        try:
            res = fn(timeout_s=timeout_s)
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc

    async def recv_audio(self) -> bytes | None:
        """从底层语音流拉取下一块音频字节（若底层实现 recv_audio）。"""
        target = self._upstream_handle
        fn = getattr(target, "recv_audio", None) if target is not None else None
        if not callable(fn):
            return None
        try:
            res = fn()
            if inspect.isawaitable(res):
                res = await res
            return bytes(res) if isinstance(res, (bytes, bytearray)) else None
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc

    def iter_audio(self) -> Any:
        """透传底层实时语音流的异步下行音频迭代器。"""
        target = self._upstream_handle
        fn = getattr(target, "iter_audio", None) if target is not None else None
        if callable(fn):
            return fn()
        return None

    def iter_events(self) -> Any:
        """透传底层实时语音流的异步控制事件迭代器（含云端 VAD 打断信号）。"""
        target = self._upstream_handle
        fn = getattr(target, "iter_events", None) if target is not None else None
        if callable(fn):
            return fn()
        return None

    def set_on_upstream_barge_in(self, callback: Any) -> bool:
        """向底层实时语音流句柄绑定云端 VAD 打断回调。"""
        target = self._upstream_handle
        if target is None:
            return False
        setter = getattr(target, "set_on_upstream_barge_in", None)
        if callable(setter):
            setter(callback)
            return True
        if hasattr(target, "on_upstream_barge_in"):
            target.on_upstream_barge_in = callback
            return True
        return False

    async def close(self) -> None:
        """优雅关闭底层实时语音流连接并同步置位 active=False。"""
        self.active = False
        target = self._upstream_handle
        fn = getattr(target, "close", None) if target is not None else None
        try:
            if callable(fn):
                res = fn()
                if inspect.isawaitable(res):
                    await res
                return
            adapter_fn = (
                getattr(self._adapter_ref, "close_voice_stream", None)
                if self._adapter_ref is not None
                else None
            )
            if callable(adapter_fn):
                res = adapter_fn(self.stream_id)
                if inspect.isawaitable(res):
                    await res
                return
        except Exception as exc:  # noqa: BLE001
            raise self._wrap_stream_error(exc) from exc


# =====================================================================
# 八类出站事件契约模型
# =====================================================================


class AgentStatusPayload(BaseModel):
    """agent_status 事件载荷（8 态全小写，允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    state: TerminalState
    detail: str | None = Field(default=None, max_length=256)


class TextDeltaPayload(BaseModel):
    """text_delta 事件载荷（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    text: str
    final: bool


class AssistantCardPayload(BaseModel):
    """assistant_card 事件载荷（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    card_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=128)
    body: str = Field(min_length=1, max_length=2048)


class ApprovalPromptPayload(BaseModel):
    """approval_prompt 事件载荷（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    approval_id: str = Field(min_length=1, max_length=64)
    interaction_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=96)
    summary: str = Field(min_length=1, max_length=512)
    risk_level: RiskLevel


class TtsAudioPayload(BaseModel):
    """tts_audio 事件载荷（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    mime_type: TtsMimeType
    chunk_b64: str
    final: bool


class DeviceInvokePayload(BaseModel):
    """device_invoke 事件载荷（允许扩展字段）。"""

    model_config = ConfigDict(extra="allow")

    invoke_id: str = Field(min_length=1, max_length=64)
    command: str = Field(min_length=1, max_length=128)
    params: dict[str, Any]


class TaskDonePayload(BaseModel):
    """task_done 事件载荷（允许扩展字段）。"""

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


class OutboundEvent(BaseModel):
    """严格对齐 events.schema.json 的 8 类标准出站事件模型。"""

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
        elif isinstance(self.payload, Mapping):
            raw_payload = dict(self.payload)
        else:
            raise ValueError("事件 payload 必须为对象或对应载荷模型")
        self.payload = expected_cls.model_validate(raw_payload)
        return self

    def to_abi_dict(self) -> dict[str, Any]:
        """精确序列化事件字典：省略 None 可选顶层键，task_error 保留 5 键。"""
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
        state: TerminalState | str,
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
        error: AdapterError | ErrorEnvelope | Mapping[str, Any],
        task_id: str | None = None,
        node_id: str | None = None,
        ts_ms: int | None = None,
    ) -> OutboundEvent:
        if isinstance(error, AdapterError):
            envelope = error.to_envelope()
        elif isinstance(error, ErrorEnvelope):
            envelope = error
        else:
            envelope = ErrorEnvelope.model_validate(dict(error))
        return cls(
            event_type=EventType.TASK_ERROR,
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            ts_ms=_now_ms() if ts_ms is None else ts_ms,
            payload=envelope,
        )


# =====================================================================
# 插件清单、网关入站请求与中枢核心协调模型
# =====================================================================


class AdapterCapabilities(BaseModel):
    """适配器四项标准布尔能力与布尔扩展能力声明。"""

    model_config = ConfigDict(extra="allow")

    async_task: bool
    realtime_voice: bool
    outbound_mcp: bool
    approval_native: bool

    @model_validator(mode="after")
    def _validate_extra_booleans(self) -> AdapterCapabilities:
        if self.model_extra:
            for key, value in self.model_extra.items():
                if not isinstance(value, bool):
                    raise ValueError(f"capabilities.{key} 扩展能力必须为布尔值")
        return self


class AdapterManifest(BaseModel):
    """严格对齐 manifest.schema.json 的适配器清单模型。"""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    id: str = Field(pattern=BOT_ID_PATTERN)
    display_name: str = Field(min_length=1, max_length=64)
    version: str = Field(pattern=SEMVER_PATTERN)
    maturity: AdapterMaturity
    compatible_hub: str = Field(pattern=COMPATIBLE_HUB_PATTERN)
    capabilities: AdapterCapabilities
    description: str | None = Field(default=None, min_length=1, max_length=512)
    entrypoint: str | None = Field(default=None, pattern=ENTRYPOINT_PATTERN)
    config_schema: dict[str, Any] | None = None
    author: str | None = Field(default=None, min_length=1, max_length=128)
    license: str | None = Field(default=None, min_length=1, max_length=64)

    def write_only_config_keys(self) -> frozenset[str]:
        """提取 config_schema 中标记为 writeOnly=True 的敏感配置字段集合。"""
        if not isinstance(self.config_schema, Mapping):
            return frozenset()
        props = self.config_schema.get("properties")
        if not isinstance(props, Mapping):
            return frozenset()
        keys: set[str] = set()
        for field_name, spec in props.items():
            if isinstance(spec, Mapping) and spec.get("writeOnly") is True:
                keys.add(str(field_name))
        return frozenset(keys)


class TurnRequest(BaseModel):
    """南向网关向 HubCore 提交的归一化对话轮次请求。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    turn_id: str = Field(min_length=1, max_length=64)
    node_id: str = Field(min_length=1, max_length=128)
    bot_id: str | None = Field(default=None, pattern=BOT_ID_PATTERN)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    modality: TurnModality = TurnModality.TEXT
    text: str | None = Field(default=None, max_length=65536)
    audio_bytes: bytes | None = None
    audio_pcm: bytes | None = None
    audio_mime_type: str | None = Field(default=None, max_length=128)
    audio_codec: str | None = Field(default=None, max_length=32)
    sample_rate_hz: NonBoolInt | None = Field(default=None, ge=8000, le=48000)
    audio_ref: MediaItem | None = None
    items: list[MediaItem] = Field(
        default_factory=list,
        max_length=16,
        validation_alias=AliasChoices("items", "media_items"),
    )
    origin_widget: OriginWidget | None = None
    user_intent_summary: str | None = Field(default=None, max_length=512)
    offline_queued: bool = False
    queued_at_ms: NonBoolInt | None = Field(default=None, ge=0)
    offline_replay: bool = False

    @model_validator(mode="after")
    def _normalize_audio_and_bounds(self) -> TurnRequest:
        raw_audio = self.audio_bytes if self.audio_bytes is not None else self.audio_pcm
        if raw_audio is not None:
            if len(raw_audio) > MAX_VOICE_BYTES:
                raise ValueError(f"上行语音载荷不得超过 {MAX_VOICE_BYTES} 字节")
            if self.audio_bytes is None:
                self.audio_bytes = raw_audio
            if self.audio_pcm is None:
                self.audio_pcm = raw_audio
        return self


class BotDescriptor(BaseModel):
    """向南向 bot.list 与 botbod.list_bots 提供的 Bot 视图描述符。"""

    model_config = ConfigDict(extra="forbid")

    bot_id: str = Field(pattern=BOT_ID_PATTERN)
    display_name: str
    version: str
    maturity: AdapterMaturity
    capabilities: AdapterCapabilities
    active: bool = False
    healthy: bool = True
    description: str | None = None
    availability_status: str = "loaded"
    last_probe_at_ms: int | None = None
    last_success_at_ms: int | None = None
    status_detail: str = ""
    authorized_for_node: bool = True


class BotListResult(BaseModel):
    """可用 Bot 列表及当前唯一激活 Bot 查询结果。"""

    model_config = ConfigDict(extra="forbid")

    node_id: str | None = None
    active_bot_id: str | None = None
    default_bot_id: str | None = None
    bots: list[BotDescriptor] = Field(default_factory=list)


class BotSwitchResult(BaseModel):
    """动态切换 Bot 结果模型。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    node_id: str
    active_bot_id: str | None = None
    previous_bot_id: str | None = None
    target_bot_id: str
    error_code: str | None = None
    error: str | None = None


class TurnAck(BaseModel):
    """HubCore 处理入站 TurnRequest 后的受理回执。"""

    model_config = ConfigDict(extra="forbid")

    turn_id: str
    node_id: str
    bot_id: str
    session_id: str
    accepted: bool
    task_id: str
    state: TerminalState
    queue_status: OfflineQueueState | None = None
    transcript_text: str | None = None


class TurnCancelResult(BaseModel):
    """HubCore 取消进行中轮次的结果模型。"""

    model_config = ConfigDict(extra="forbid")

    turn_id: str
    node_id: str
    bot_id: str
    cancelled: bool
    dispatched: bool
    final_state: TerminalState
    task_id: str | None = None
    interrupted_streams: int = 0
    reason: str = ""


class ExtensionFallbackPlan(BaseModel):
    """针对未声明 botbod.* 扩展指令的精简固件降级策略描述。"""

    model_config = ConfigDict(extra="forbid")

    node_id: str
    supports_extensions: bool
    switch_strategy: Literal["botbod_command", "virtual_vms"]
    approval_strategy: Literal["botbod_command", "options_widget"]


class HubEvent(BaseModel):
    """中枢事件总线统一广播信封（涵盖 ABI 8 类事件与核心控制事件）。"""

    model_config = ConfigDict(extra="forbid")

    event_id: str = Field(default_factory=lambda: f"ev-{uuid.uuid4().hex}")
    event_type: str = Field(min_length=1, max_length=64)
    node_id: str | None = Field(default=None, min_length=1, max_length=128)
    bot_id: str | None = Field(default=None, min_length=1, max_length=64)
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    turn_id: str | None = Field(default=None, min_length=1, max_length=64)
    task_id: str | None = Field(default=None, min_length=1, max_length=128)
    ts_ms: NonBoolInt = Field(default_factory=_now_ms, ge=0)
    seq: NonBoolInt = Field(default=0, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_adapter_event(
        cls,
        raw: OutboundEvent | Mapping[str, Any] | Any,
        *,
        default_bot_id: str | None = None,
        default_node_id: str | None = None,
        default_turn_id: str | None = None,
    ) -> HubEvent:
        """将任意适配器推送的 OutboundEvent、SDK 模型或原生字典无损转换为 HubEvent。"""
        if isinstance(raw, OutboundEvent):
            data = raw.to_abi_dict()
        elif isinstance(raw, BaseModel):
            if hasattr(raw, "to_abi_dict") and callable(raw.to_abi_dict):
                data = dict(raw.to_abi_dict())
            else:
                data = raw.model_dump(mode="json")
        elif isinstance(raw, Mapping):
            data = dict(raw)
        else:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"不支持的适配器事件类型: {type(raw).__name__}",
            )

        data = sanitize_core_value(data)
        validated = OutboundEvent.model_validate(
            {
                **data,
                "bot_id": data.get("bot_id") or default_bot_id,
                "node_id": data.get("node_id") or default_node_id,
            }
        )
        abi_dict = validated.to_abi_dict()
        payload = abi_dict.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        else:
            # 对事件总线内透传负载保留业务文本，仅清洗显式凭据模式
            if validated.event_type == EventType.TASK_ERROR:
                payload = dict(redact_value(payload))
            else:
                payload = dict(payload)

        return cls(
            event_type=str(validated.event_type),
            node_id=validated.node_id or default_node_id,
            bot_id=validated.bot_id,
            session_id=validated.session_id,
            turn_id=default_turn_id,
            task_id=validated.task_id,
            ts_ms=validated.ts_ms,
            payload=payload,
        )


__all__ = [
    "AbiApprovalSource",
    "AdapterCapabilities",
    "AdapterError",
    "AdapterErrorCode",
    "AdapterManifest",
    "AdapterMaturity",
    "AgentStatusPayload",
    "ApprovalAck",
    "ApprovalDecision",
    "ApprovalDecisionValue",
    "ApprovalPromptPayload",
    "ApprovalSource",
    "AssistantCardPayload",
    "BOT_ID_PATTERN",
    "BotDescriptor",
    "BotListResult",
    "BotSwitchResult",
    "COMPATIBLE_HUB_PATTERN",
    "CancelAck",
    "CancelFinalState",
    "DeviceInvokePayload",
    "DispatchAck",
    "DispatchTaskStatus",
    "ENTRYPOINT_PATTERN",
    "ErrorEnvelope",
    "EventPayloadModel",
    "EventType",
    "ExtensionFallbackPlan",
    "HealthState",
    "HealthStatus",
    "HubEvent",
    "MAX_ERROR_MESSAGE_LENGTH",
    "MediaItem",
    "MediaKind",
    "NonBoolFloat",
    "NonBoolInt",
    "OfflineQueueState",
    "OriginWidget",
    "OutboundEvent",
    "RETRYABLE_ADAPTER_ERROR_CODES",
    "RiskLevel",
    "SEMVER_PATTERN",
    "SHA256_HEX_PATTERN",
    "StrictInt",
    "TaskDoneFinalState",
    "TaskDonePayload",
    "TerminalState",
    "TextDeltaPayload",
    "TtsAudioPayload",
    "TtsMimeType",
    "TurnAck",
    "TurnCancelResult",
    "TurnContext",
    "TurnModality",
    "TurnRequest",
    "UUID4_PATTERN",
    "VoiceCodec",
    "VoiceSession",
    "VoiceStreamHandle",
    "normalize_approval_decision",
    "normalize_approval_source",
    "project_approval_source",
]
