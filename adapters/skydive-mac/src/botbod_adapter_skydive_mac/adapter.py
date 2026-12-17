"""Skydive for Mac 独立北向适配器（遵循 Adapter-ABI/1.0 契约）。"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import re
import secrets
import sys
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ._sdk_compat import (
    UUID4_PATTERN,
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    VoiceSessionInput,
    VoiceStreamHandle,
)
from .config import (
    DEFAULT_BOT_ID,
    DEFAULT_HOST_BUNDLE_ID,
    DEFAULT_SKYDIVE_BUNDLE_ID,
    DEFAULT_TEAM_IDENTIFIER,
    SkydiveMacConfig,
    redact_skydive_text,
)
from .intents import ParsedIntent, SkydiveAction, classify_turn
from .policy import evaluate_prompt, summarize_for_approval
from .transport import (
    HostCallError,
    ReverseWsHostTransport,
    SkydiveTransport,
    StdioHostTransport,
    UnixSocketHostTransport,
)

_UUID4_RE = re.compile(UUID4_PATTERN)
_VALID_DECISIONS: frozenset[str] = frozenset(item.value for item in ApprovalDecisionValue)
_RETRYABLE_UNSUBMITTED_KINDS: frozenset[str] = frozenset({"busy", "lock_busy"})
_MAX_TRACKED_HISTORY = 2048
_MAX_PENDING_EVENTS = 512
_START_VOICE_MIN_TIMEOUT_S = 55.0
_PRE_SUBMIT_STAGES: frozenset[str] = frozenset(
    {"launching", "opening_composer", "reply_opened", "focus_verified"}
)
_HOST_ERROR_CODE_MAP: dict[str, AdapterErrorCode] = {
    "timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "task_timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "reply_timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "start_voice_timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "skydive_launch_timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "host_launch_timeout": AdapterErrorCode.UPSTREAM_TIMEOUT,
    "busy": AdapterErrorCode.RATE_LIMITED,
    "lock_busy": AdapterErrorCode.RATE_LIMITED,
    "permission_denied": AdapterErrorCode.PERMISSION_DENIED,
    "accessibility_denied": AdapterErrorCode.PERMISSION_DENIED,
    "post_event_denied": AdapterErrorCode.PERMISSION_DENIED,
    "automation_denied": AdapterErrorCode.PERMISSION_DENIED,
    "unverified_host": AdapterErrorCode.PERMISSION_DENIED,
    "signature_mismatch": AdapterErrorCode.PERMISSION_DENIED,
    "skydive_signature_invalid": AdapterErrorCode.PERMISSION_DENIED,
    "host_signature_invalid": AdapterErrorCode.PERMISSION_DENIED,
    "unsupported": AdapterErrorCode.UNSUPPORTED_CAPABILITY,
    "unsupported_platform": AdapterErrorCode.UNSUPPORTED_CAPABILITY,
    "voice_disabled": AdapterErrorCode.UNSUPPORTED_CAPABILITY,
    "tasks_disabled": AdapterErrorCode.UNSUPPORTED_CAPABILITY,
    "invalid_request": AdapterErrorCode.PROTOCOL_ERROR,
    "unknown_op": AdapterErrorCode.PROTOCOL_ERROR,
    "target_config_override_forbidden": AdapterErrorCode.PERMISSION_DENIED,
    "frame_too_large": AdapterErrorCode.PROTOCOL_ERROR,
    "protocol_error": AdapterErrorCode.PROTOCOL_ERROR,
    "host_exited": AdapterErrorCode.BRIDGE_DISCONNECTED,
    "socket_unavailable": AdapterErrorCode.BRIDGE_DISCONNECTED,
    "transport_closed": AdapterErrorCode.BRIDGE_DISCONNECTED,
    "disconnected": AdapterErrorCode.BRIDGE_DISCONNECTED,
    "edge_offline": AdapterErrorCode.BRIDGE_DISCONNECTED,
}
_RUN_TASK_OUTER_GRACE_S = 60.0
_STOP_TIMEOUT_CAP_S = 10.0


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clip_detail(text: str, *, max_len: int = 512) -> str:
    safe = redact_skydive_text(text).strip()
    if len(safe) <= max_len:
        return safe
    return f"{safe[: max_len - 3]}..."


def _normalize_turn_context(turn_ctx: Any) -> TurnContext:
    """兼容不同包路径传入的回合上下文模型或映射。"""
    if isinstance(turn_ctx, TurnContext):
        return turn_ctx
    try:
        to_abi = getattr(turn_ctx, "to_abi_dict", None)
        if callable(to_abi):
            return TurnContext.model_validate(to_abi())
        model_dump = getattr(turn_ctx, "model_dump", None)
        if callable(model_dump):
            return TurnContext.model_validate(model_dump(mode="python"))
        if isinstance(turn_ctx, Mapping):
            return TurnContext.model_validate(dict(turn_ctx))
        return TurnContext.model_validate(turn_ctx, from_attributes=True)
    except Exception as exc:  # noqa: BLE001
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"回合上下文格式非法: {redact_skydive_text(str(exc))}",
            retryable=False,
            cause=exc,
        ) from exc


@dataclass(frozen=True, slots=True)
class _DecisionFields:
    approval_id: str
    interaction_id: str
    decision: str
    nonce_token: str
    source: str


def _read_field(obj: Any, name: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _extract_decision_fields(decision: Any) -> _DecisionFields:
    """兼容中枢模型、底座模型与字典格式的审批裁决入参。"""
    raw_approval_id = _read_field(decision, "approval_id")
    raw_interaction_id = _read_field(decision, "interaction_id")
    raw_decision = _read_field(decision, "decision")
    raw_nonce = _read_field(decision, "nonce_token")
    raw_source = _read_field(decision, "source")

    if hasattr(raw_decision, "value"):
        raw_decision = raw_decision.value
    if hasattr(raw_source, "value"):
        raw_source = raw_source.value

    if not isinstance(raw_approval_id, str) or not _UUID4_RE.fullmatch(raw_approval_id):
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "审批裁决缺少合法的 approval_id",
            retryable=False,
        )
    if not isinstance(raw_interaction_id, str) or not _UUID4_RE.fullmatch(raw_interaction_id):
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "审批裁决缺少合法的 interaction_id",
            retryable=False,
        )
    if not isinstance(raw_decision, str) or raw_decision not in _VALID_DECISIONS:
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "审批裁决 decision 取值非法",
            retryable=False,
        )
    if not isinstance(raw_nonce, str) or not (32 <= len(raw_nonce) <= 128):
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "审批裁决 nonce_token 格式非法",
            retryable=False,
        )
    source_str = str(raw_source) if raw_source is not None else ""
    return _DecisionFields(
        approval_id=raw_approval_id,
        interaction_id=raw_interaction_id,
        decision=raw_decision,
        nonce_token=raw_nonce,
        source=source_str,
    )


@dataclass(slots=True)
class _PendingApprovalRecord:
    approval_id: str
    interaction_id: str
    nonce_token: str
    task_id: str
    session_id: str
    node_id: str
    expires_at_ms: int
    future: asyncio.Future[str]


@dataclass(slots=True)
class _ActiveTaskRecord:
    task_id: str
    session_id: str
    node_id: str
    turn_id: str
    action: SkydiveAction
    bg_task: asyncio.Task[None] | None = None
    approval_id: str | None = None
    executing_run_task: bool = False
    executing_start_voice: bool = False
    stop_sent: bool = False
    submitted: bool = False
    cancelled: bool = False
    terminal_emitted: bool = False


def _format_status_summary(data: Mapping[str, Any]) -> str:
    """将桥接核返回的 status 字典整理为简洁中文播报文本。"""
    if bool(data.get("screen_locked", False)) or data.get("desktop_unlocked") is False:
        return "Skydive 当前不可用，Mac 屏幕已锁定。"
    if bool(data.get("onboarding_required", False)):
        return "Skydive 需要先在桌面完成首次引导。"
    state = str(data.get("state") or "").strip().lower()
    voice_active = bool(data.get("voice_active", False))
    running = data.get("running", data.get("skydive_running"))
    ready = bool(data.get("ready", False))
    detail = str(data.get("detail") or data.get("message") or "").strip()

    if voice_active or state in {"listening", "voice_active"}:
        base = "Skydive 语音会话正在监听中。"
    elif state in {"busy", "running", "thinking", "working"}:
        base = "Skydive 正在执行桌面任务。"
    elif running is False:
        base = "Skydive 当前未运行，已准备好按需拉起。"
    elif ready or state in {"idle", "ready", "open"}:
        base = "Skydive 已就绪，当前空闲。"
    elif state:
        base = f"Skydive 当前状态为 {redact_skydive_text(state)}。"
    else:
        base = "Skydive 当前未就绪。"

    if detail:
        return _clip_detail(f"{base} {detail}", max_len=256)
    return base


def _map_host_error(err: HostCallError) -> AdapterError:
    """将桥接核错误映射为标准 AdapterError，严格执行已提交禁重试铁律。"""
    kind = err.kind.strip().lower()
    code = _HOST_ERROR_CODE_MAP.get(kind, AdapterErrorCode.UPSTREAM_UNAVAILABLE)
    message = redact_skydive_text(err.message)

    if err.submitted:
        retryable = False
        if "核对桌面" not in message:
            message = (
                f"{message}；指令可能已提交至 Skydive，请先核对桌面实际状态后再决定是否重新发起。"
            )
    else:
        retryable = kind in _RETRYABLE_UNSUBMITTED_KINDS

    return AdapterError(code, _clip_detail(message), retryable=retryable, cause=err)


class SkydiveMacAdapter(BotAdapter):
    """面向 macOS 上 Skydive 应用的纯自主本地桥接适配器。"""

    bot_id: str = DEFAULT_BOT_ID

    def __init__(
        self,
        config: SkydiveMacConfig | Mapping[str, Any] | None = None,
        *,
        bot_id: str | None = None,
        env: Mapping[str, str] | None = None,
        fail_fast: bool = False,
        transport: SkydiveTransport | None = None,
        edge_bridge: Any | None = None,
        **extra_kwargs: Any,
    ) -> None:
        self._config_violation: AdapterError | None = None
        self._config: SkydiveMacConfig | None = None
        self._custom_transport: SkydiveTransport | None = transport
        self._transport: SkydiveTransport | None = transport
        self._edge_bridge: Any | None = edge_bridge

        self._sink: EventSink | None = None
        self._pending_events: deque[OutboundEvent] = deque(maxlen=_MAX_PENDING_EVENTS)
        self._active_tasks: dict[str, _ActiveTaskRecord] = {}
        self._finished_tasks: OrderedDict[str, None] = OrderedDict()
        # 遵循中枢约定：仅维护适配器内部挂起审批表，避免非本适配器发起的审批误投递
        self._pending_approvals: dict[str, _PendingApprovalRecord] = {}
        self._consumed_approvals: OrderedDict[str, None] = OrderedDict()
        self._used_nonces: OrderedDict[str, None] = OrderedDict()
        self._approval_lock = asyncio.Lock()
        self._run_lock = asyncio.Lock()
        self._voice_active: bool = False
        self._voice_node_id: str | None = None
        self._voice_session_id: str | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed: bool = False

        if (
            isinstance(config, SkydiveMacConfig)
            and bot_id is None
            and env is None
            and not extra_kwargs
        ):
            self._config = config
            self.bot_id = config.bot_id
        else:
            merged: dict[str, Any]
            if isinstance(config, SkydiveMacConfig):
                merged = config.to_mapping(include_edge_token=True)
            elif isinstance(config, Mapping):
                merged = dict(config)
            else:
                merged = {}
            merged.update(extra_kwargs)

            # 兼容中枢为多台 Mac 自定义实例注入 config["bot_id"] 的约定
            cfg_bot_id: str | None = None
            if "bot_id" in merged and isinstance(merged["bot_id"], str):
                cfg_bot_id = merged.pop("bot_id")
            target_bot_id = (
                bot_id
                or cfg_bot_id
                or (config.bot_id if isinstance(config, SkydiveMacConfig) else DEFAULT_BOT_ID)
            )
            try:
                parsed = SkydiveMacConfig.from_mapping(merged, bot_id=target_bot_id, env=env)
                self._config = parsed
                self.bot_id = parsed.bot_id
            except AdapterError as exc:
                if fail_fast:
                    raise
                self._config_violation = exc
                cleaned_target = (
                    target_bot_id.strip()
                    if isinstance(target_bot_id, str) and target_bot_id.strip()
                    else DEFAULT_BOT_ID
                )
                self.bot_id = cleaned_target

        if self._transport is None and self._config is not None:
            if self._config.transport_mode == "unix_socket":
                assert self._config.socket_path is not None
                self._transport = UnixSocketHostTransport(
                    self._config.socket_path,
                    connect_timeout_s=min(self._config.request_timeout_s, 10.0),
                )
            elif self._config.transport_mode == "reverse_ws":
                if edge_bridge is None:
                    err = AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        "reverse_ws 模式需要中枢注入 edge_bridge 反向通道服务",
                        retryable=False,
                    )
                    if fail_fast:
                        raise err
                    self._config_violation = err
                else:
                    assert self._config.edge_token is not None
                    self._transport = ReverseWsHostTransport(
                        bot_id=self.bot_id,
                        edge_token=self._config.edge_token,
                        edge_bridge=edge_bridge,
                    )
            else:
                extra_args: list[str] = []
                if self._config.host_bundle_id != DEFAULT_HOST_BUNDLE_ID:
                    extra_args.extend(["--host-bundle-id", self._config.host_bundle_id])
                if self._config.skydive_bundle_id != DEFAULT_SKYDIVE_BUNDLE_ID:
                    extra_args.extend(["--skydive-bundle-id", self._config.skydive_bundle_id])
                if self._config.team_identifier != DEFAULT_TEAM_IDENTIFIER:
                    extra_args.extend(["--team-identifier", self._config.team_identifier])
                if self._config.allow_unverified_host:
                    extra_args.append("--allow-unverified-host")
                self._transport = StdioHostTransport(
                    self._config.resolve_host_binary_path(),
                    extra_args=extra_args,
                )

    @property
    def config(self) -> SkydiveMacConfig | None:
        return self._config

    @property
    def transport(self) -> SkydiveTransport | None:
        return self._transport

    def _require_ready(self) -> tuple[SkydiveMacConfig, SkydiveTransport]:
        if self._config_violation is not None:
            raise self._config_violation
        if self._closed:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "skydive-mac 适配器已关闭",
                retryable=False,
            )
        assert self._config is not None and self._transport is not None
        return self._config, self._transport

    def _is_remote_or_custom_transport(self) -> bool:
        if self._custom_transport is not None:
            return True
        return self._config is not None and self._config.transport_mode == "reverse_ws"

    def _check_platform_supported(self) -> None:
        if not self._is_remote_or_custom_transport() and sys.platform != "darwin":
            raise AdapterError(
                AdapterErrorCode.UNSUPPORTED_CAPABILITY,
                "skydive-mac 仅支持在 macOS 主机上运行原生桥接核",
                retryable=False,
            )

    def _get_edge_peer_id(self) -> str | None:
        info: Any = None
        if isinstance(self._transport, ReverseWsHostTransport):
            info = self._transport.get_peer_info()
        elif self._edge_bridge is not None:
            getter = getattr(self._edge_bridge, "get_peer_info", None)
            if callable(getter):
                info = getter(self.bot_id)
        if not isinstance(info, Mapping):
            return None
        raw_id = info.get("edge_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            return None
        return _clip_detail(raw_id, max_len=64) or None

    async def _ensure_transport(self) -> tuple[SkydiveMacConfig, SkydiveTransport]:
        cfg, transport = self._require_ready()
        if not transport.is_connected:
            await transport.start(self._on_transport_event)
        return cfg, transport

    async def _emit_or_buffer(self, event: OutboundEvent) -> None:
        sink = self._sink
        if sink is not None:
            await sink.emit(event)
        else:
            self._pending_events.append(event)

    async def _emit_task_done_once(
        self,
        rec: _ActiveTaskRecord,
        final_state: TaskDoneFinalState,
        summary_text: str | None = None,
    ) -> None:
        if rec.terminal_emitted:
            return
        rec.terminal_emitted = True
        await self._emit_or_buffer(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                final_state=final_state,
                summary_text=summary_text,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )

    async def _emit_task_error_once(self, rec: _ActiveTaskRecord, err: AdapterError) -> None:
        if rec.terminal_emitted:
            return
        rec.terminal_emitted = True
        await self._emit_or_buffer(
            OutboundEvent.task_error(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                error=err,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )

    @staticmethod
    def _remember_bounded(store: OrderedDict[str, None], key: str) -> None:
        if key in store:
            store.move_to_end(key)
            return
        store[key] = None
        while len(store) > _MAX_TRACKED_HISTORY:
            store.popitem(last=False)

    def _mark_task_finished(self, task_id: str) -> None:
        rec = self._active_tasks.pop(task_id, None)
        if rec is not None and rec.approval_id is not None:
            pending = self._pending_approvals.pop(rec.approval_id, None)
            if pending is not None and not pending.future.done():
                pending.future.set_result(ApprovalDecisionValue.CANCELLED.value)
        self._remember_bounded(self._finished_tasks, task_id)

    async def _on_transport_event(self, frame: dict[str, Any]) -> None:
        """处理原生桥接核主动推送的 ready、stage 与 state_changed 事件。"""
        if self._closed:
            return
        event_type = str(frame.get("type") or "").strip().lower()
        if event_type == "stage":
            task_id = str(frame.get("task_id") or "").strip()
            rec = self._active_tasks.get(task_id)
            if rec is None or rec.cancelled or rec.terminal_emitted:
                return
            stage = str(frame.get("stage") or "").strip()
            detail_raw = str(frame.get("detail") or stage or "处理中").strip()
            if rec.executing_run_task and stage.lower() not in _PRE_SUBMIT_STAGES:
                rec.submitted = True
            extra_fields: dict[str, Any] = {"stage": stage} if stage else {}
            await self._emit_or_buffer(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=rec.session_id,
                    state=AgentLifecycleState.THINKING,
                    detail=_clip_detail(detail_raw, max_len=256) or "处理中",
                    task_id=rec.task_id,
                    node_id=rec.node_id,
                    **extra_fields,
                )
            )
            return

        if event_type == "state_changed":
            state = str(frame.get("state") or "").strip().lower()
            voice_flag = frame.get("voice_active")
            if voice_flag is True and state not in {"idle", "closed"}:
                self._voice_active = True
                return
            if self._voice_active and (state in {"idle", "closed"} or voice_flag is False):
                node_id = self._voice_node_id
                session_id = self._voice_session_id or "skydive-voice"
                self._voice_active = False
                self._voice_node_id = None
                self._voice_session_id = None
                if node_id:
                    await self._emit_or_buffer(
                        OutboundEvent.agent_status(
                            bot_id=self.bot_id,
                            session_id=session_id,
                            state=AgentLifecycleState.IDLE,
                            detail="companion_voice_idle",
                            task_id=None,
                            node_id=node_id,
                        )
                    )

    async def health_check(self) -> HealthStatus:
        """探测本机原生桥接核及 Skydive 宿主运行与权限状态。"""
        started = time.perf_counter()
        if self._config_violation is not None:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=_clip_detail(self._config_violation.message),
            )
        if not self._is_remote_or_custom_transport() and sys.platform != "darwin":
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail="skydive-mac 仅支持在 macOS 主机上运行原生桥接核",
            )
        try:
            cfg, transport = await self._ensure_transport()
            if cfg.transport_mode == "reverse_ws" and not transport.is_connected:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                    detail=(
                        "远端 macOS 边缘代理尚未连接"
                        f"（请在 Mac 运行 relay 连向 /ws/edge/v1/{self.bot_id}）"
                    ),
                )
            data = await transport.request(
                "health",
                cfg.base_host_params(),
                timeout_s=cfg.request_timeout_s,
            )
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            status = self._interpret_health_data(data, latency_ms=latency)
            if cfg.transport_mode == "reverse_ws":
                edge_id = self._get_edge_peer_id()
                if edge_id:
                    return HealthStatus(
                        healthy=status.healthy,
                        status=status.status,
                        latency_ms=status.latency_ms,
                        detail=_clip_detail(f"{status.detail}（边缘节点: {edge_id}）"),
                    )
            return status
        except HostCallError as exc:
            mapped = _map_host_error(exc)
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=_clip_detail(mapped.message),
            )
        except AdapterError as exc:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=_clip_detail(exc.message),
            )
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                detail=_clip_detail(f"skydive-mac 健康检查异常: {exc}"),
            )

    def _interpret_health_data(
        self,
        data: Mapping[str, Any],
        *,
        latency_ms: float,
    ) -> HealthStatus:
        ready = bool(data.get("ready", False))
        detail_raw = str(data.get("detail") or data.get("message") or "").strip()
        if ready:
            return HealthStatus(
                healthy=True,
                status=HealthState.OK,
                latency_ms=latency_ms,
                detail=_clip_detail(detail_raw or "Skydive 原生桥接核已就绪"),
            )

        if bool(data.get("screen_locked", False)) or data.get("desktop_unlocked") is False:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=_clip_detail(detail_raw or "Mac 屏幕处于锁定状态，Skydive 暂不可用"),
            )

        host_exists = (
            bool(data.get("host_found", True))
            and bool(data.get("host_installed", True))
            and bool(data.get("host_present", True))
            and bool(data.get("skydive_installed", True))
        )
        if not host_exists:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=_clip_detail(detail_raw or "未检测到 Skydive 或宿主应用，请先确认安装"),
            )

        accessibility_ok = bool(data.get("accessibility", data.get("accessibility_granted", True)))
        post_event_ok = bool(data.get("post_event", True))
        automation_ok = bool(data.get("automation_granted", True))
        permissions_flag = data.get("permissions_ok")
        permissions_ok = (
            accessibility_ok
            and post_event_ok
            and automation_ok
            and (True if permissions_flag is None else bool(permissions_flag))
        )
        if not permissions_ok:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=_clip_detail(
                    detail_raw
                    or "缺少 macOS 辅助功能、输入事件投递或自动化权限，请在系统设置中授权"
                ),
            )

        if bool(data.get("onboarding_required", False)):
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=latency_ms,
                detail=_clip_detail(detail_raw or "Skydive 需要先在桌面完成首次引导"),
            )

        running = data.get("running", data.get("skydive_running"))
        if running is False:
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=latency_ms,
                detail=_clip_detail(
                    detail_raw or "Skydive 尚未启动，宿主应用与权限齐备，可在派发时自动拉起"
                ),
            )

        return HealthStatus(
            healthy=False,
            status=HealthState.UNAVAILABLE,
            latency_ms=latency_ms,
            detail=_clip_detail(detail_raw or "Skydive 当前未就绪"),
        )

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """快速受理入站回合并在后台协程中异步执行。"""
        self._require_ready()
        self._check_platform_supported()
        ctx = _normalize_turn_context(turn_ctx)
        intent = classify_turn(ctx)

        task_id = f"sdm-{uuid.uuid4().hex[:12]}"
        rec = _ActiveTaskRecord(
            task_id=task_id,
            session_id=ctx.session_id,
            node_id=ctx.node_id,
            turn_id=ctx.turn_id,
            action=intent.action,
        )
        self._active_tasks[task_id] = rec

        bg_task = asyncio.create_task(
            self._execute_turn(rec, intent),
            name=f"skydive-mac-{task_id}",
        )
        rec.bg_task = bg_task
        self._bg_tasks.add(bg_task)
        bg_task.add_done_callback(self._bg_tasks.discard)

        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=_now_ms(),
        )

    async def _execute_turn(self, rec: _ActiveTaskRecord, intent: ParsedIntent) -> None:
        try:
            if intent.reason == "empty_punctuation":
                hint = "未识别到有效指令内容，请重新说明。"
                await self._emit_or_buffer(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=rec.session_id,
                        text=hint,
                        final=True,
                        task_id=rec.task_id,
                        node_id=rec.node_id,
                    )
                )
                await self._emit_task_done_once(
                    rec, TaskDoneFinalState.COMPLETED, summary_text=hint
                )
                return
            if intent.action == SkydiveAction.START_VOICE:
                await self._handle_start_voice(rec)
            elif intent.action == SkydiveAction.STOP_SESSION:
                await self._handle_stop_session(rec, quit_app=intent.quit)
            elif intent.action == SkydiveAction.QUERY_STATUS:
                await self._handle_query_status(rec)
            else:
                await self._handle_run_task(rec, intent.prompt)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await self._emit_task_done_once(
                    rec,
                    TaskDoneFinalState.CANCELLED,
                    summary_text="任务已取消。",
                )
            raise
        except HostCallError as exc:
            if not rec.cancelled:
                await self._emit_task_error_once(rec, _map_host_error(exc))
            else:
                await self._emit_task_done_once(
                    rec,
                    TaskDoneFinalState.CANCELLED,
                    summary_text="任务已取消。",
                )
        except AdapterError as exc:
            if not rec.cancelled:
                await self._emit_task_error_once(rec, exc)
            else:
                await self._emit_task_done_once(
                    rec,
                    TaskDoneFinalState.CANCELLED,
                    summary_text="任务已取消。",
                )
        except Exception as exc:  # noqa: BLE001
            if not rec.cancelled:
                wrapped = AdapterError(
                    AdapterErrorCode.INTERNAL_ERROR,
                    _clip_detail(f"skydive-mac 执行异常: {exc}"),
                    retryable=False,
                    cause=exc,
                )
                await self._emit_task_error_once(rec, wrapped)
        finally:
            self._mark_task_finished(rec.task_id)

    async def _best_effort_stop_after_abort(
        self, cfg: SkydiveMacConfig, transport: SkydiveTransport
    ) -> None:
        if not transport.is_connected:
            return
        with contextlib.suppress(Exception):
            await transport.request(
                "stop",
                self._build_stop_params(cfg, quit_app=False),
                timeout_s=min(cfg.request_timeout_s, _STOP_TIMEOUT_CAP_S),
            )

    async def _handle_start_voice(self, rec: _ActiveTaskRecord) -> None:
        cfg, transport = await self._ensure_transport()
        params = {
            "launch_if_needed": cfg.launch_if_needed,
            "restore_host_focus": cfg.restore_host_focus,
            **cfg.base_host_params(),
        }
        # 宿主冷启动链路最长约 41.5 秒，start_voice 外层超时至少保留 55 秒避免误超时
        voice_timeout_s = max(cfg.request_timeout_s, _START_VOICE_MIN_TIMEOUT_S)
        rec.executing_start_voice = True
        try:
            await transport.request("start_voice", params, timeout_s=voice_timeout_s)
        except HostCallError as exc:
            if exc.kind == "timeout" and not rec.stop_sent:
                rec.stop_sent = True
                await self._best_effort_stop_after_abort(cfg, transport)
            raise
        finally:
            rec.executing_start_voice = False
        if rec.cancelled:
            if not rec.stop_sent:
                rec.stop_sent = True
                await self._best_effort_stop_after_abort(cfg, transport)
            await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "任务已取消。")
            return

        self._voice_active = True
        self._voice_node_id = rec.node_id
        self._voice_session_id = rec.session_id

        reply = "已打开 Skydive 语音，可以直接说。"
        await self._emit_or_buffer(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                text=reply,
                final=True,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )
        await self._emit_task_done_once(rec, TaskDoneFinalState.COMPLETED, summary_text=reply)
        # 让出一次事件循环，使中枢先完成 task_done 回到 IDLE，再沿 IDLE -> LISTENING 合法边切换
        await asyncio.sleep(0)
        if (
            self._voice_active
            and not self._closed
            and not rec.cancelled
            and self._voice_node_id == rec.node_id
        ):
            await self._emit_or_buffer(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=rec.session_id,
                    state=AgentLifecycleState.LISTENING,
                    detail="companion_voice_active",
                    task_id=None,
                    node_id=rec.node_id,
                )
            )

    async def _cancel_other_active_work(self, *, exclude_task_id: str) -> None:
        others = [item for tid, item in list(self._active_tasks.items()) if tid != exclude_task_id]
        for other in others:
            other.cancelled = True
            if other.approval_id is not None:
                pending = self._pending_approvals.pop(other.approval_id, None)
                self._remember_bounded(self._consumed_approvals, other.approval_id)
                if pending is not None and not pending.future.done():
                    pending.future.set_result(ApprovalDecisionValue.CANCELLED.value)
            if other.bg_task is not None and not other.bg_task.done():
                other.bg_task.cancel()
        for other in others:
            if other.bg_task is not None and not other.bg_task.done():
                with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                    await asyncio.wait_for(other.bg_task, timeout=1.0)
            await self._emit_task_done_once(other, TaskDoneFinalState.CANCELLED, "任务已取消。")
            self._mark_task_finished(other.task_id)

        # 清理任何游离的挂起审批记录
        for approval_id, pending in list(self._pending_approvals.items()):
            self._pending_approvals.pop(approval_id, None)
            self._remember_bounded(self._consumed_approvals, approval_id)
            if not pending.future.done():
                pending.future.set_result(ApprovalDecisionValue.CANCELLED.value)

    def _build_stop_params(self, cfg: SkydiveMacConfig, *, quit_app: bool) -> dict[str, Any]:
        return {
            "hide_composer": True,
            "quit": bool(quit_app),
            **cfg.base_host_params(),
        }

    async def _handle_stop_session(self, rec: _ActiveTaskRecord, *, quit_app: bool) -> None:
        await self._cancel_other_active_work(exclude_task_id=rec.task_id)
        cfg, transport = await self._ensure_transport()
        await transport.request(
            "stop",
            self._build_stop_params(cfg, quit_app=quit_app),
            timeout_s=cfg.request_timeout_s,
        )
        self._voice_active = False
        self._voice_node_id = None
        self._voice_session_id = None

        reply = "已停止 Skydive。"
        await self._emit_or_buffer(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                text=reply,
                final=True,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )
        await self._emit_task_done_once(rec, TaskDoneFinalState.COMPLETED, summary_text=reply)
        await asyncio.sleep(0)
        if not self._closed and not self._voice_active:
            await self._emit_or_buffer(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=rec.session_id,
                    state=AgentLifecycleState.IDLE,
                    detail="companion_voice_idle",
                    task_id=None,
                    node_id=rec.node_id,
                )
            )

    async def _handle_query_status(self, rec: _ActiveTaskRecord) -> None:
        cfg, transport = await self._ensure_transport()
        data = await transport.request(
            "status",
            cfg.base_host_params(),
            timeout_s=cfg.request_timeout_s,
        )
        if rec.cancelled:
            await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "任务已取消。")
            return
        summary = _format_status_summary(data)
        await self._emit_or_buffer(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                text=summary,
                final=True,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )
        await self._emit_task_done_once(rec, TaskDoneFinalState.COMPLETED, summary_text=summary)

    async def _await_write_approval(
        self,
        rec: _ActiveTaskRecord,
        cfg: SkydiveMacConfig,
        raw_prompt: str,
        risk_level: Any,
    ) -> bool:
        approval_id = str(uuid.uuid4())
        interaction_id = str(uuid.uuid4())
        nonce_token = secrets.token_hex(20)
        expires_at_ms = _now_ms() + int(cfg.approval_timeout_s * 1000)
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()

        record = _PendingApprovalRecord(
            approval_id=approval_id,
            interaction_id=interaction_id,
            nonce_token=nonce_token,
            task_id=rec.task_id,
            session_id=rec.session_id,
            node_id=rec.node_id,
            expires_at_ms=expires_at_ms,
            future=fut,
        )
        async with self._approval_lock:
            self._pending_approvals[approval_id] = record
            rec.approval_id = approval_id

        await self._emit_or_buffer(
            OutboundEvent.approval_prompt(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                approval_id=approval_id,
                interaction_id=interaction_id,
                title="确认 Skydive 桌面写操作",
                summary=summarize_for_approval(raw_prompt),
                risk_level=risk_level,
                task_id=rec.task_id,
                node_id=rec.node_id,
                nonce_token=nonce_token,
                expires_at_ms=expires_at_ms,
                ttl_seconds=max(10, min(300, int(round(cfg.approval_timeout_s)))),
                action="skydive_run_task",
            )
        )

        try:
            outcome = await asyncio.wait_for(fut, timeout=cfg.approval_timeout_s)
        except TimeoutError:
            async with self._approval_lock:
                self._pending_approvals.pop(approval_id, None)
                self._remember_bounded(self._consumed_approvals, approval_id)
                rec.approval_id = None
            await self._emit_task_error_once(
                rec,
                AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    "桌面写操作审批超时，已按安全策略自动拒绝执行。",
                    retryable=False,
                ),
            )
            return False
        finally:
            async with self._approval_lock:
                self._pending_approvals.pop(approval_id, None)
                if rec.approval_id == approval_id:
                    rec.approval_id = None

        if rec.cancelled or outcome == ApprovalDecisionValue.CANCELLED.value:
            await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "操作已取消。")
            return False
        if outcome == ApprovalDecisionValue.TIMEOUT.value:
            await self._emit_task_error_once(
                rec,
                AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    "桌面写操作审批已超时，未执行该任务。",
                    retryable=False,
                ),
            )
            return False
        if outcome != ApprovalDecisionValue.APPROVE.value:
            await self._emit_task_error_once(
                rec,
                AdapterError(
                    AdapterErrorCode.PERMISSION_DENIED,
                    "用户已拒绝该桌面写操作，未向 Skydive 发送指令。",
                    retryable=False,
                ),
            )
            return False
        return True

    async def _handle_run_task(self, rec: _ActiveTaskRecord, raw_prompt: str) -> None:
        cfg, _ = self._require_ready()
        policy = evaluate_prompt(raw_prompt)
        if not policy.allowed:
            await self._emit_task_error_once(
                rec,
                AdapterError(
                    policy.error_code,
                    policy.blocked_reason or "请求已被安全策略拦截。",
                    retryable=False,
                ),
            )
            return

        if policy.requires_approval and cfg.require_approval_for_write:
            approved = await self._await_write_approval(rec, cfg, raw_prompt, policy.risk_level)
            if not approved:
                return

        async with self._run_lock:
            if rec.cancelled:
                await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "任务已取消。")
                return
            cfg, transport = await self._ensure_transport()
            rec.executing_run_task = True
            params = {
                "task_id": rec.task_id,
                "prompt": policy.effective_prompt,
                "timeout_s": cfg.task_timeout_s,
                "reply_mode": cfg.reply_mode,
                "keep_open": cfg.keep_open,
                "launch_if_needed": cfg.launch_if_needed,
                "restore_host_focus": cfg.restore_host_focus,
                **cfg.base_host_params(),
            }
            data = await transport.request(
                "run_task",
                params,
                timeout_s=cfg.task_timeout_s + _RUN_TASK_OUTER_GRACE_S,
            )
            rec.submitted = True

        if rec.cancelled:
            await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "任务已取消。")
            return

        if bool(data.get("blocked", False)):
            reason = str(
                data.get("reason")
                or data.get("answer")
                or data.get("detail")
                or data.get("fallback_reason")
                or "Skydive 返回该操作已被阻塞或无法完成。"
            ).strip()
            await self._emit_task_error_once(
                rec,
                AdapterError(
                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    _clip_detail(reason),
                    retryable=False,
                ),
            )
            return

        answer = str(data.get("answer") or data.get("text") or "").strip()
        safe_answer = redact_skydive_text(answer) or "任务已完成，但未返回文本答复。"
        await self._emit_or_buffer(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=rec.session_id,
                text=safe_answer,
                final=True,
                task_id=rec.task_id,
                node_id=rec.node_id,
            )
        )
        await self._emit_task_done_once(
            rec,
            TaskDoneFinalState.COMPLETED,
            summary_text=safe_answer[:512],
        )

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        """校验防重放凭证与交互标识后唤醒等待中的高风险写操作。"""
        if not isinstance(approval_id, str) or not _UUID4_RE.fullmatch(approval_id):
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "submit_approval 入参 approval_id 必须为合法的 UUID4 字符串",
                retryable=False,
            )
        fields = _extract_decision_fields(decision)
        if fields.approval_id != approval_id:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "submit_approval 入参 approval_id 与 decision.approval_id 不一致",
                retryable=False,
            )

        async with self._approval_lock:
            if approval_id in self._consumed_approvals or fields.nonce_token in self._used_nonces:
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"审批请求 {approval_id} 已处理或防重放凭证已消费",
                    retryable=False,
                )
            pending = self._pending_approvals.get(approval_id)
            if pending is None:
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"审批请求 {approval_id} 不存在或已过期",
                    retryable=False,
                )
            if _now_ms() > pending.expires_at_ms:
                self._pending_approvals.pop(approval_id, None)
                self._remember_bounded(self._consumed_approvals, approval_id)
                if not pending.future.done():
                    pending.future.set_result(ApprovalDecisionValue.TIMEOUT.value)
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"审批请求 {approval_id} 已超过有效时间窗",
                    retryable=False,
                )
            nonce_ok = hmac.compare_digest(fields.nonce_token, pending.nonce_token)
            interaction_ok = hmac.compare_digest(fields.interaction_id, pending.interaction_id)
            if not (nonce_ok and interaction_ok):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "审批防重放凭证或交互标识校验不匹配",
                    retryable=False,
                )

            self._pending_approvals.pop(approval_id, None)
            self._remember_bounded(self._consumed_approvals, approval_id)
            self._remember_bounded(self._used_nonces, fields.nonce_token)
            if not pending.future.done():
                pending.future.set_result(fields.decision)
            return ApprovalAck(accepted=True, approval_id=approval_id)

    async def cancel_task(self, task_id: str) -> CancelAck:
        """取消挂起审批或运行中的后台任务；若已派发给桥接核则主动发送 stop。"""
        if task_id in self._finished_tasks:
            return CancelAck(
                task_id=task_id,
                cancelled=False,
                final_state=CancelFinalState.ALREADY_FINISHED,
            )
        rec = self._active_tasks.get(task_id)
        if rec is None:
            raise AdapterError(
                AdapterErrorCode.TASK_NOT_FOUND,
                f"未找到活跃任务: {redact_skydive_text(str(task_id))}",
                retryable=False,
            )

        rec.cancelled = True
        if rec.approval_id is not None:
            async with self._approval_lock:
                pending = self._pending_approvals.pop(rec.approval_id, None)
                self._remember_bounded(self._consumed_approvals, rec.approval_id)
                rec.approval_id = None
                if pending is not None and not pending.future.done():
                    pending.future.set_result(ApprovalDecisionValue.CANCELLED.value)

        needs_reconnect_stop = rec.submitted or rec.executing_run_task
        should_stop = needs_reconnect_stop or rec.executing_start_voice
        bg_task = rec.bg_task
        current = asyncio.current_task()
        if bg_task is not None and bg_task is not current and not bg_task.done():
            bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError, Exception):
                await asyncio.wait_for(bg_task, timeout=1.0)

        if (
            should_stop
            and not rec.stop_sent
            and self._transport is not None
            and self._config is not None
        ):
            rec.stop_sent = True
            with contextlib.suppress(Exception):
                if not self._transport.is_connected and needs_reconnect_stop:
                    await self._transport.start(self._on_transport_event)
                if self._transport.is_connected:
                    await self._transport.request(
                        "stop",
                        self._build_stop_params(self._config, quit_app=False),
                        timeout_s=min(self._config.request_timeout_s, _STOP_TIMEOUT_CAP_S),
                    )

        await self._emit_task_done_once(rec, TaskDoneFinalState.CANCELLED, "任务已取消。")
        self._mark_task_finished(task_id)
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def subscribe_events(self, sink: EventSink) -> None:
        """绑定出站事件接收槽；在 reverse_ws 模式下立即注册反向通道，并刷出缓冲事件。"""
        self._sink = sink
        if (
            self._config_violation is None
            and not self._closed
            and self._config is not None
            and self._config.transport_mode == "reverse_ws"
            and self._transport is not None
        ):
            await self._ensure_transport()
        while self._pending_events:
            pending = self._pending_events.popleft()
            await sink.emit(pending)

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        """Skydive 原生语音会话不通过中枢透传原始音频帧，严格拒绝建流。"""
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"skydive-mac 未开启实时语音流能力 (session={session.session_id})",
            retryable=False,
        )

    async def close(self) -> None:
        """取消全部后台任务、清理挂起审批并关闭底层传输。"""
        self._closed = True
        async with self._approval_lock:
            for approval_id, pending in list(self._pending_approvals.items()):
                self._pending_approvals.pop(approval_id, None)
                self._remember_bounded(self._consumed_approvals, approval_id)
                if not pending.future.done():
                    pending.future.set_result(ApprovalDecisionValue.CANCELLED.value)

        tasks = list(self._bg_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)

        self._bg_tasks.clear()
        self._active_tasks.clear()
        self._pending_events.clear()
        self._voice_active = False
        self._voice_node_id = None
        self._voice_session_id = None

        if self._transport is not None:
            with contextlib.suppress(Exception):
                await self._transport.close()
