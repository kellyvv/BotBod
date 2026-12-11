"""Meta MUSE 独立北向适配器主实现（严格遵循 Adapter-ABI/1.0 与零核心侵入红线）。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import random
import time
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpx

from ._sdk_compat import (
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
    MediaKind,
    OutboundEvent,
    RiskLevel,
    TaskDoneFinalState,
    TtsMimeType,
    TurnContext,
    TurnModality,
    VoiceCodec,
    VoiceSessionInput,
)
from .account_client import MuseAccountClient, VmDescriptor
from .config import BOT_ID, MuseGadgetConfig
from .credential_store import ActiveSessionFileLock, MuseCredentialStore, SecretPersister
from .errors import make_muse_error
from .media_bridge import (
    MAX_FS_RAW_BYTES,
    build_photo_chat_payload,
    prepare_voice_note_wav,
    resolve_media_item_bytes,
    strip_sandbox_image_markdown,
)
from .reply_tracker import ReplyTracker
from .session import MuseSession, build_commands_v2
from .voice_engine import (
    VOICE_DEFAULT_IDLE_TIMEOUT_S,
    VOICE_DEFAULT_MAX_DURATION_S,
    VOICE_HANDSHAKE_TIMEOUT_S,
    VOICE_NATIVE_SAMPLE_RATE,
    MuseRealtimeVoiceSession,
    MuseVoiceStreamHandle,
)

_BACKOFF_SCHEDULE_S: tuple[float, ...] = (2.0, 4.0, 8.0, 15.0, 20.0, 30.0)
_TTS_CHUNK_BYTES = 24 * 1024
_PROACTIVE_GRACE_WINDOW_S = 4.0
_DEFAULT_INVOKE_TIMEOUT_S = 15.0
_CONSOLE_PREVIEW_NODE = "console-preview"


@dataclass(slots=True)
class _ActiveTurnState:
    task_id: str
    session_id: str
    node_id: str | None
    voice_mode: bool
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    async_task: asyncio.Task[Any] | None = None
    stream_id: int | None = None
    reply_message_id: str | None = None
    buffered_chunks: list[str] = field(default_factory=list)
    streamed_chunks: list[str] = field(default_factory=list)
    pending_options: list[tuple[str, str, list[str]]] = field(default_factory=list)
    final_text: str = ""
    terminal_emitted: bool = False
    cancel_in_progress: bool = False


@dataclass(slots=True)
class _PendingOptionApproval:
    approval_id: str
    interaction_id: str
    muse_message_id: str
    muse_widget_id: str
    labels: list[str]
    node_id: str | None
    session_id: str
    created_at: float


@dataclass(slots=True)
class _PendingDeviceInvoke:
    invoke_id: str
    muse_req_id: str
    muse_command: str
    future: asyncio.Future[Any]


def _format_weather_card(params: dict[str, Any]) -> tuple[str, str]:
    location = str(params.get("location") or "当地").strip()
    condition = str(params.get("condition") or "").strip()
    temp = params.get("temperature")
    unit = str(params.get("unit") or "°").strip()
    title = f"{location}天气"[:128]
    lines: list[str] = []
    temp_str = f"{temp}{unit}" if temp is not None else ""
    summary = " ".join(p for p in (condition, temp_str) if p)
    if summary:
        lines.append(summary)
    rain = params.get("rain_percent")
    if isinstance(rain, int) and not isinstance(rain, bool):
        lines.append(f"降雨概率：{rain}%")
    wind = str(params.get("wind") or "").strip()
    if wind:
        lines.append(f"风力：{wind}")
    if params.get("night") is True:
        lines.append("时段：夜间")
    return title, ("\n".join(lines) or "天气信息已更新")[:2048]


def _format_score_card(params: dict[str, Any]) -> tuple[str, str]:
    league = str(params.get("league") or "比分").strip()
    away = str(params.get("away_team") or "客队").strip()
    home = str(params.get("home_team") or "主队").strip()
    away_s = params.get("away_score", "-")
    home_s = params.get("home_score", "-")
    status = str(params.get("status") or "").strip()
    detail = str(params.get("detail") or "").strip()
    title = f"{league}：{away} vs {home}"[:128]
    lines = [f"{away} {away_s} : {home_s} {home}"]
    if status:
        lines.append(f"状态：{status}")
    if detail:
        lines.append(detail)
    return title, "\n".join(lines)[:2048]


def _format_briefing_card(params: dict[str, Any]) -> tuple[str, str]:
    label = str(params.get("label") or "").strip()
    raw_title = str(params.get("title") or "简报").strip()
    title = (f"[{label}] {raw_title}" if label else raw_title)[:128]
    body = str(params.get("body") or raw_title).strip()[:2048]
    return title, body


class MuseGadgetAdapter(BotAdapter):
    """Meta MUSE 官方公开协议独立北向适配器（严格惰性构造，零中枢特判）。"""

    # 向南向网关声明原生实时语音优先采样率（24 kHz PCM16LE），网关单点重采样避免双次失真
    preferred_voice_sample_rate: int = VOICE_NATIVE_SAMPLE_RATE

    def __init__(
        self,
        config: Mapping[str, Any] | MuseGadgetConfig | None = None,
        *,
        media_resolver: Callable[[Any], Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        ws_connector: Callable[..., Any] | None = None,
        proactive_grace_s: float = _PROACTIVE_GRACE_WINDOW_S,
        voice_handshake_timeout_s: float | None = None,
        voice_idle_timeout_s: float = VOICE_DEFAULT_IDLE_TIMEOUT_S,
        voice_max_duration_s: float = VOICE_DEFAULT_MAX_DURATION_S,
        **kwargs: Any,
    ) -> None:
        # 硬性约束：__init__ 严禁拿 fcntl.flock 单活锁、严禁发起任何网络建连或令牌刷新
        self.config = MuseGadgetConfig.from_mapping(config, **kwargs)
        self._media_resolver = media_resolver
        self._ws_connector = ws_connector
        self._proactive_grace_s = max(0.0, float(proactive_grace_s))
        self._voice_handshake_timeout_s = (
            float(voice_handshake_timeout_s)
            if voice_handshake_timeout_s is not None
            else max(VOICE_HANDSHAKE_TIMEOUT_S, self.config.connect_timeout_s)
        )
        self._voice_idle_timeout_s = float(voice_idle_timeout_s)
        self._voice_max_duration_s = float(voice_max_duration_s)

        self._store = MuseCredentialStore(self.config)
        self._account = MuseAccountClient(self.config, self._store, http_client=http_client)

        self._sinks: list[EventSink] = []
        self._session_lock: ActiveSessionFileLock | None = None
        self._session_lifecycle_lock = asyncio.Lock()
        self._turn_serial_lock = asyncio.Lock()
        self._session: MuseSession | None = None
        self._last_vm: VmDescriptor | None = None
        self._connected_at: float = 0.0

        self._reconnect_task: asyncio.Task[None] | None = None
        self._wake_reconnect_event = asyncio.Event()
        self._last_attempt_at: float = 0.0
        self._consecutive_failures: int = 0
        self._recent_disconnects: list[float] = []
        self._conflict_error: AdapterError | None = None
        self._last_error_detail: str = ""
        self._closed = False

        self._active_turn: _ActiveTurnState | None = None
        self._active_tasks: dict[str, _ActiveTurnState] = {}
        self._finished_tasks: dict[str, str] = {}
        self._pending_options: dict[str, _PendingOptionApproval] = {}
        self._pending_invokes: dict[str, _PendingDeviceInvoke] = {}
        self._voice_sessions: dict[str, MuseRealtimeVoiceSession] = {}
        self._voice_handles: dict[str, MuseVoiceStreamHandle] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._emit_order_lock = asyncio.Lock()
        self._ordered_emit_tail: asyncio.Task[Any] | None = None
        self._camera_capability_enabled: bool = False
        self._state_synced = False

    def bind_secret_persister(self, persister: SecretPersister) -> None:
        """控制面可选通用钩子：绑定带 CAS 校验的轮转凭证回写回调。"""
        self._store.bind_secret_persister(persister)

    def clear_persisted_secrets(self, cleared_keys: Collection[str] | None = None) -> None:
        """控制面可选通用钩子：显式清除本地轮转状态文件，防止旧缓存复活。"""
        self._store.clear_persisted_secrets(cleared_keys)

    def _track_bg(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    async def _emit(self, event: OutboundEvent) -> None:
        async with self._emit_order_lock:
            for sink in list(self._sinks):
                await sink.emit(event)

    def _enqueue_ordered_emit(self, event: OutboundEvent) -> asyncio.Task[Any]:
        """将同步回调产生的事件严格按 FIFO 顺序串行排入异步发射链，杜绝乱序超车。"""
        prev = self._ordered_emit_tail

        async def _runner() -> None:
            if prev is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await prev
            await self._emit(event)

        task = self._track_bg(_runner())
        self._ordered_emit_tail = task
        return task

    async def _drain_ordered_emits(self) -> None:
        """等待此前通过同步回调入队的有序事件全部发射完毕。"""
        tail = self._ordered_emit_tail
        if tail is not None and not tail.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await tail

    def _ensure_state_synced(self) -> None:
        if not self._state_synced:
            self._store.resolve_and_sync()
            self._state_synced = True

    def _acquire_single_active_lock(self, node_id: str) -> None:
        if self._session_lock is not None and self._session_lock.acquired:
            return
        lock = ActiveSessionFileLock(self._store.state_path.parent, node_id)
        try:
            lock.acquire()
        except AdapterError as exc:
            self._conflict_error = exc
            self._last_error_detail = exc.message
            raise
        self._session_lock = lock
        self._conflict_error = None

    def _release_single_active_lock(self) -> None:
        if self._session_lock is not None:
            self._session_lock.release()
            self._session_lock = None

    async def subscribe_events(self, sink: EventSink) -> None:
        """注册中枢事件接收槽并按需拉起惰性后台建连与自动退避维护任务。"""
        if sink not in self._sinks:
            self._sinks.append(sink)
        self._ensure_state_synced()
        creds = self._store.current_credentials()
        if (
            not self._closed
            and creds is not None
            and creds.is_usable()
            and self._reconnect_task is None
        ):
            self._reconnect_task = asyncio.create_task(
                self._connection_supervisor_loop(),
                name=f"muse-supervisor-{creds.node_id}",
            )

    def _build_reply_tracker(self) -> ReplyTracker:
        return ReplyTracker(
            on_reply=self._on_tracker_reply,
            on_outside=self._on_tracker_outside,
            on_options=self._on_tracker_options,
            on_activity=self._on_tracker_activity,
            on_extra=self._on_tracker_extra,
        )

    async def _ensure_connected(self, *, wait_timeout_s: float | None = None) -> MuseSession:
        """在生命周期锁保护下保证单活锁已持有且 Noise 会话处于就绪态。"""
        self._ensure_state_synced()
        if self._closed:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 适配器已关闭",
                retryable=False,
            )
        if (
            self._session is not None
            and not self._session.closed
            and self._session.ready_event.is_set()
        ):
            return self._session
        if self._account.pairing_rejected:
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "MUSE 配对凭证已失效，请重新导入凭证或重新配对",
                retryable=False,
                upstream_status=401,
            )

        async def _connect_once() -> MuseSession:
            async with self._session_lifecycle_lock:
                if (
                    self._session is not None
                    and not self._session.closed
                    and self._session.ready_event.is_set()
                ):
                    return self._session
                creds = self._store.current_credentials() or self._store.resolve_and_sync()
                if creds is None or not creds.is_usable():
                    raise make_muse_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "尚未配置有效的 MUSE 配对凭证（access_token / refresh_token / node_id）",
                        retryable=False,
                    )

                self._acquire_single_active_lock(creds.node_id)
                self._last_attempt_at = time.monotonic()
                vm, active_creds = await self._account.discover_vm()
                self._last_vm = vm

                tracker = self._build_reply_tracker()
                session = MuseSession(
                    config=self.config,
                    node_id=active_creds.node_id,
                    vm_id=vm.vm_id,
                    vm_auth_token=vm.vm_auth_token,
                    reply_tracker=tracker,
                    commands_v2=build_commands_v2(
                        include_camera=self._camera_capability_enabled,
                    ),
                    on_link_invoke=self._handle_link_invoke,
                    on_unpaired=self._handle_unpaired_event,
                    on_disconnected=self._handle_session_disconnected,
                    ws_connector=self._ws_connector,
                )
                await session.connect()
                self._session = session
                self._connected_at = time.monotonic()
                self._consecutive_failures = 0
                self._last_error_detail = ""
                return session

        if wait_timeout_s is not None:
            return await asyncio.wait_for(_connect_once(), timeout=wait_timeout_s)
        return await _connect_once()

    async def _connection_supervisor_loop(self) -> None:
        """后台建连与阶梯退避循环（2/4/8/15/20/30s ±15% 抖动；鉴权失败立即止损）。"""
        while not self._closed:
            if self._account.pairing_rejected or self._conflict_error is not None:
                return
            if self._session is not None and not self._session.closed:
                self._wake_reconnect_event.clear()
                await self._wake_reconnect_event.wait()
                continue

            try:
                await self._ensure_connected()
                continue
            except asyncio.CancelledError:
                return
            except AdapterError as exc:
                self._consecutive_failures += 1
                self._last_error_detail = exc.message
                if exc.code == AdapterErrorCode.AUTH_INVALID or self._account.pairing_rejected:
                    await self._emit_auth_failure(exc)
                    return
                if exc.code == AdapterErrorCode.BRIDGE_DISCONNECTED and not exc.retryable:
                    return
                wait_s = self._compute_backoff_seconds(exc)
            except Exception as exc:  # noqa: BLE001
                self._consecutive_failures += 1
                self._last_error_detail = self.config.sanitize_text(str(exc))
                wait_s = self._compute_backoff_seconds(None)

            # 严禁发射 agent_status(state="offline")；休眠时仅反馈 idle 提示，多连失败发 error
            if self._account.last_vm_state.upper() == "SUSPENDED":
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=BOT_ID,
                        session_id="muse-lifecycle",
                        state=AgentLifecycleState.IDLE,
                        detail="MUSE 云端实例休眠中，正在后台退避唤醒",
                    )
                )
            elif self._consecutive_failures >= 4 and self._last_error_detail:
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=BOT_ID,
                        session_id="muse-lifecycle",
                        state=AgentLifecycleState.ERROR,
                        detail=self._last_error_detail[:256],
                    )
                )

            self._wake_reconnect_event.clear()
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_reconnect_event.wait(), timeout=wait_s)

    def _compute_backoff_seconds(self, error: AdapterError | None) -> float:
        idx = min(max(0, self._consecutive_failures - 1), len(_BACKOFF_SCHEDULE_S) - 1)
        base = _BACKOFF_SCHEDULE_S[idx]

        # 异地互踢防振荡：60 秒内频繁断开 >= 3 次拉高退避步长至最高 60 秒
        now = time.monotonic()
        self._recent_disconnects = [t for t in self._recent_disconnects if now - t <= 60.0]
        if len(self._recent_disconnects) >= 3:
            base = min(60.0, base * 2.0)

        if error is not None:
            if error.upstream_status in (401, 403):
                base = max(15.0, base)
            if error.retry_after_ms is not None:
                base = min(120.0, max(base, error.retry_after_ms / 1000.0))

        jitter = random.uniform(-0.15, 0.15)
        return max(0.5, base * (1.0 + jitter))

    async def _emit_auth_failure(self, err: AdapterError) -> None:
        await self._emit(
            OutboundEvent.task_error(
                bot_id=BOT_ID,
                session_id="muse-lifecycle",
                error=err,
            )
        )
        await self._emit(
            OutboundEvent.agent_status(
                bot_id=BOT_ID,
                session_id="muse-lifecycle",
                state=AgentLifecycleState.ERROR,
                detail="MUSE 配对凭证已失效，请重新导入或配对",
            )
        )

    async def _handle_unpaired_event(self, event_name: str) -> None:
        self._account.pairing_rejected = True
        err = make_muse_error(
            AdapterErrorCode.AUTH_INVALID,
            f"MUSE 设备已解绑 ({event_name})，请重新导入凭证或重新配对",
            retryable=False,
            upstream_status=401,
        )
        self._last_error_detail = err.message
        if self._session is not None:
            await self._session.close()
            self._session = None
        await self._emit_auth_failure(err)

    async def _handle_session_disconnected(self, reason: str) -> None:
        self._session = None
        now = time.monotonic()
        self._recent_disconnects.append(now)
        self._recent_disconnects = [t for t in self._recent_disconnects if now - t <= 60.0]
        if len(self._recent_disconnects) >= 3 and not self._closed:
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=BOT_ID,
                    session_id="muse-lifecycle",
                    state=AgentLifecycleState.IDLE,
                    detail="检测到同账号可能在其他设备活跃，已降低重连频率",
                )
            )
        if not self._closed and not self._account.pairing_rejected:
            self._wake_reconnect_event.set()
        del reason

    async def health_check(self) -> HealthStatus:
        """检查凭证配置、单活锁状态与 MUSE 云端实例在线态。"""
        start_ns = time.perf_counter_ns()
        self._ensure_state_synced()

        if self._conflict_error is not None:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=self._conflict_error.message[:512],
            )

        creds = self._store.current_credentials()
        if creds is None or not creds.is_usable():
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail="尚未配置 MUSE 配对凭证（请在控制台粘贴凭证包或填写访问/刷新令牌与节点号）",
            )

        if self._account.pairing_rejected:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail="MUSE 配对凭证已失效，请重新导入或重新配对",
            )

        if (
            self._session is not None
            and not self._session.closed
            and self._session.ready_event.is_set()
        ):
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            reg_note = "控制流已注册" if self._session.registered else "对话流已就绪"
            vm_state = self._account.last_vm_state or "RUNNING"
            import_hint = (
                "；已迁入本地导入文件，建议删除明文源文件"
                if self._store.imported_from_file
                else ""
            )
            return HealthStatus(
                healthy=True,
                status=HealthState.OK,
                latency_ms=latency_ms,
                detail=f"MUSE 已连接（{reg_note}，实例状态：{vm_state}{import_hint}）"[:512],
            )

        try:
            vm, _ = await self._account.discover_vm()
            self._last_vm = vm
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            if vm.vm_state.upper() == "SUSPENDED":
                return HealthStatus(
                    healthy=False,
                    status=HealthState.DEGRADED,
                    latency_ms=latency_ms,
                    detail="MUSE 云端实例休眠中，正在自动重试唤醒（也可在手机端打开唤醒）",
                )
            return HealthStatus(
                healthy=True,
                status=HealthState.OK,
                latency_ms=latency_ms,
                detail=f"MUSE 账号鉴权通过（实例状态：{vm.vm_state or 'READY'}）",
            )
        except AdapterError as exc:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            status = (
                HealthState.UNAVAILABLE
                if exc.code in {AdapterErrorCode.AUTH_INVALID, AdapterErrorCode.PERMISSION_DENIED}
                else HealthState.DEGRADED
            )
            return HealthStatus(
                healthy=False,
                status=status,
                latency_ms=latency_ms,
                detail=exc.message[:512],
            )

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """在 5 秒契约内受理交互上下文并异步发起 MUSE 对话。"""
        if self._closed:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 适配器已关闭，无法派发新轮次",
                retryable=False,
            )

        self._ensure_state_synced()
        creds = self._store.current_credentials()
        if creds is None or not creds.is_usable():
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "尚未配置完整的 MUSE 配对凭证，请先在控制台导入凭证",
                retryable=False,
            )
        if self._account.pairing_rejected:
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "MUSE 配对凭证已失效，请重新导入或重新配对",
                retryable=False,
                upstream_status=401,
            )

        # 基础载荷预检，拒绝空内容
        has_text = bool((turn_ctx.text or "").strip())
        has_audio = turn_ctx.audio_ref is not None
        has_images = bool(
            turn_ctx.media_items
            and any(item.kind == MediaKind.IMAGE for item in turn_ctx.media_items)
        )
        if not (has_text or has_audio or has_images):
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "交互上下文缺少文本、语音或图片内容",
                retryable=False,
            )

        # 若当前处于休眠退避期且距上次尝试 > 3s，唤醒后台快速重连
        if (
            self._session is None
            and self._account.last_vm_state.upper() == "SUSPENDED"
            and (time.monotonic() - self._last_attempt_at) > 3.0
        ):
            self._wake_reconnect_event.set()

        task_id = f"muse-{uuid.uuid4().hex[:16]}"
        is_preview = turn_ctx.node_id == _CONSOLE_PREVIEW_NODE
        voice_mode = bool(self.config.voice_replies_enabled and not is_preview)

        state = _ActiveTurnState(
            task_id=task_id,
            session_id=turn_ctx.session_id,
            node_id=turn_ctx.node_id,
            voice_mode=voice_mode,
        )
        self._active_tasks[task_id] = state
        state.async_task = asyncio.create_task(
            self._run_turn(state, turn_ctx),
            name=f"muse-turn-{task_id}",
        )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=int(time.time() * 1000),
        )

    async def _build_turn_payload(
        self, turn_ctx: TurnContext, *, voice_mode: bool
    ) -> dict[str, Any]:
        output_modality = "voice" if voice_mode else "text"
        text = (turn_ctx.text or "").strip()

        # 1. 图片或混合问答优先使用 PhotoPayload
        if turn_ctx.media_items:
            image_items = [m for m in turn_ctx.media_items if m.kind == MediaKind.IMAGE]
            if image_items:
                raw_img = await resolve_media_item_bytes(image_items[0], self._media_resolver)
                question = text or "请描述这张图片的内容。"
                payload = build_photo_chat_payload(
                    raw_img,
                    question,
                    output_modality=output_modality,
                    max_image_bytes=self.config.max_image_bytes,
                )
                return payload

        # 2. 语音留言原声上行（仅当无 STT 文本且提供 audio_ref 时走 WAV 文件直传）
        if turn_ctx.modality == TurnModality.VOICE and turn_ctx.audio_ref is not None and not text:
            raw_audio = await resolve_media_item_bytes(turn_ctx.audio_ref, self._media_resolver)
            wav_bytes = prepare_voice_note_wav(
                raw_audio,
                mime_type=turn_ctx.audio_ref.mime_type,
                max_bytes=self.config.max_voice_note_bytes,
            )
            return {
                "message": "",
                "output_modality": output_modality,
                "items": [
                    {
                        "type": "file",
                        "mime_type": "audio/wav",
                        "filename": "voice_note.wav",
                        "data_base64": base64.b64encode(wav_bytes).decode("ascii"),
                    }
                ],
            }

        if not text:
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次缺少有效消息文本",
                retryable=False,
            )

        payload = {
            "message": text,
            "output_modality": output_modality,
        }
        if turn_ctx.origin_widget is not None:
            origin = turn_ctx.origin_widget
            extra = origin.model_extra or {}
            msg_origin: dict[str, Any] = {
                "kind": str(extra.get("kind") or "options_widget"),
                "widget_id": origin.widget_id,
                "option_index": origin.option_index,
                "interaction_id": origin.interaction_id,
            }
            if origin.message_id:
                msg_origin["message_id"] = origin.message_id
            payload["metadata"] = {"message_origin": msg_origin}
        return payload

    async def _run_turn(self, state: _ActiveTurnState, turn_ctx: TurnContext) -> None:
        try:
            payload = await self._build_turn_payload(turn_ctx, voice_mode=state.voice_mode)
            await self._execute_turn_payload(state, payload)
        except asyncio.CancelledError:
            return
        except AdapterError as exc:
            await self._emit_turn_error(state, exc)
        except Exception as exc:  # noqa: BLE001
            err = make_muse_error(
                AdapterErrorCode.INTERNAL_ERROR,
                f"MUSE 对话执行异常: {exc}",
                secrets=self.config.secret_values(),
                cause=exc,
            )
            await self._emit_turn_error(state, err)
        finally:
            self._active_tasks.pop(state.task_id, None)

    async def _emit_turn_error(self, state: _ActiveTurnState, exc: AdapterError) -> None:
        if not state.terminal_emitted and not state.cancel_event.is_set():
            state.terminal_emitted = True
            self._finished_tasks[state.task_id] = "error"
            await self._drain_ordered_emits()
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=BOT_ID,
                    session_id=state.session_id,
                    task_id=state.task_id,
                    node_id=state.node_id,
                    error=exc,
                )
            )

    async def _execute_turn_payload(
        self,
        state: _ActiveTurnState,
        payload: dict[str, Any],
    ) -> None:
        """在串行锁保护下执行完整一轮 MUSE 对话（含选项回传与 P0 防双播/防乱序闭环）。"""
        async with self._turn_serial_lock:
            if state.cancel_event.is_set() or state.terminal_emitted:
                return
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=BOT_ID,
                    session_id=state.session_id,
                    task_id=state.task_id,
                    node_id=state.node_id,
                    state=AgentLifecycleState.THINKING,
                    detail="正在连接 Meta MUSE…",
                )
            )

            session = await self._ensure_connected()
            if state.cancel_event.is_set() or state.terminal_emitted:
                return

            self._active_turn = state
            try:
                stream_id, _user_msg_id = await session.send_chat_stream(
                    payload,
                    cancel_event=state.cancel_event,
                    on_stream_opened=lambda sid: setattr(state, "stream_id", sid),
                )
                state.stream_id = stream_id

                # 等待订阅流返回完整回复或被取消
                cancel_waiter = asyncio.create_task(state.cancel_event.wait())
                done_waiter = asyncio.create_task(state.done_event.wait())
                try:
                    finished, pending = await asyncio.wait(
                        {cancel_waiter, done_waiter},
                        timeout=max(self.config.request_timeout_s * 2.0, 60.0),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for p in pending:
                        p.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if state.cancel_event.is_set():
                        return
                    if not finished:
                        raise make_muse_error(
                            AdapterErrorCode.UPSTREAM_TIMEOUT,
                            "等待 MUSE 回复超时",
                            retryable=True,
                        )
                finally:
                    for waiter in (cancel_waiter, done_waiter):
                        if not waiter.done():
                            waiter.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await waiter

                if state.cancel_event.is_set() or state.terminal_emitted:
                    return

                # 冲刷此前异步入队的全部流式/状态回调，确保终态事件绝不超车
                await self._drain_ordered_emits()

                raw_final = state.final_text or "".join(state.buffered_chunks)
                clean_final, _sandbox_imgs = strip_sandbox_image_markdown(raw_final)

                # 严格顺序：流式字幕(suppress_auto_tts) -> 尾差 -> tts_audio -> 选项 -> task_done
                streamed_so_far = "".join(state.streamed_chunks)
                extra_text_flags: dict[str, Any] = (
                    {"suppress_auto_tts": True} if state.voice_mode else {}
                )
                if streamed_so_far:
                    # 已通过流式增量发出分片时，终态仅补发未推尾差或空串，防固件重复拼字
                    tail_delta = (
                        clean_final[len(streamed_so_far) :]
                        if clean_final.startswith(streamed_so_far)
                        else ""
                    )
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=BOT_ID,
                            session_id=state.session_id,
                            task_id=state.task_id,
                            node_id=state.node_id,
                            text=tail_delta,
                            final=True,
                            **extra_text_flags,
                        )
                    )
                elif clean_final:
                    await self._emit(
                        OutboundEvent.text_delta(
                            bot_id=BOT_ID,
                            session_id=state.session_id,
                            task_id=state.task_id,
                            node_id=state.node_id,
                            text=clean_final,
                            final=True,
                            **extra_text_flags,
                        )
                    )

                if state.voice_mode and state.reply_message_id and not state.cancel_event.is_set():
                    mp3_bytes = await self._safe_fetch_voice_mp3(session, state.reply_message_id)
                    if mp3_bytes and not state.cancel_event.is_set():
                        await self._emit_mp3_chunks(
                            mp3_bytes,
                            session_id=state.session_id,
                            task_id=state.task_id,
                            node_id=state.node_id,
                            message_id=state.reply_message_id,
                        )

                # 在 task_done 之前发射本轮捕获到的选项控件，确保状态机稳妥停留在 WAITING_APPROVAL
                if state.pending_options and not state.cancel_event.is_set():
                    for opt_msg_id, opt_widget_id, opt_labels in state.pending_options:
                        await self._emit_option_widget(
                            message_id=opt_msg_id,
                            widget_id=opt_widget_id,
                            labels=opt_labels,
                            session_id=state.session_id,
                            task_id=state.task_id,
                            node_id=state.node_id,
                        )

                if not state.terminal_emitted and not state.cancel_event.is_set():
                    state.terminal_emitted = True
                    self._finished_tasks[state.task_id] = TaskDoneFinalState.COMPLETED.value
                    await self._emit(
                        OutboundEvent.task_done(
                            bot_id=BOT_ID,
                            session_id=state.session_id,
                            task_id=state.task_id,
                            node_id=state.node_id,
                            final_state=TaskDoneFinalState.COMPLETED,
                            summary_text=clean_final or None,
                        )
                    )
            finally:
                # 务必结束 ReplyTracker 本轮活跃态，防止吞掉后续无父消息的主动外推提醒
                session.end_turn()
                if self._active_turn is state:
                    self._active_turn = None

    async def _safe_fetch_voice_mp3(self, session: MuseSession, message_id: str) -> bytes | None:
        try:
            return await session.fetch_voice_mp3(message_id)
        except Exception:  # noqa: BLE001
            # 拉取原声失败时静默返回 None，交由中枢在 task_done 自动降级本地 TTS 补读
            return None

    async def _emit_mp3_chunks(
        self,
        mp3_bytes: bytes,
        *,
        session_id: str,
        task_id: str | None,
        node_id: str | None,
        message_id: str,
    ) -> None:
        total = len(mp3_bytes)
        for offset in range(0, total, _TTS_CHUNK_BYTES):
            piece = mp3_bytes[offset : offset + _TTS_CHUNK_BYTES]
            is_last = offset + _TTS_CHUNK_BYTES >= total
            await self._emit(
                OutboundEvent.tts_audio(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    mime_type=TtsMimeType.AUDIO_MPEG,
                    chunk_b64=base64.b64encode(piece).decode("ascii"),
                    final=is_last,
                    message_id=message_id,
                )
            )

    def _on_tracker_reply(self, message_id: str, text: str, done: bool) -> None:
        state = self._active_turn
        if state is None or state.cancel_event.is_set():
            return
        state.reply_message_id = message_id
        if not done:
            if text:
                state.buffered_chunks.append(text)
                state.streamed_chunks.append(text)
                extra_flags: dict[str, Any] = (
                    {"suppress_auto_tts": True} if state.voice_mode else {}
                )
                self._enqueue_ordered_emit(
                    OutboundEvent.text_delta(
                        bot_id=BOT_ID,
                        session_id=state.session_id,
                        task_id=state.task_id,
                        node_id=state.node_id,
                        text=text,
                        final=False,
                        **extra_flags,
                    )
                )
        else:
            if text:
                state.final_text = text
            state.done_event.set()

    def _on_tracker_outside(self, message_id: str, text: str, unprompted: bool) -> None:
        del unprompted
        # 建连冷启动宽限窗内丢弃历史回放，避免重启吵醒设备
        if (time.monotonic() - self._connected_at) < self._proactive_grace_s:
            return
        cleaned, _ = strip_sandbox_image_markdown(text)
        if not cleaned:
            return
        self._track_bg(self._emit_proactive_message(message_id, cleaned))

    async def _emit_proactive_message(self, message_id: str, text: str) -> None:
        session_id = "muse-proactive"
        extra_flags: dict[str, Any] = (
            {"suppress_auto_tts": True} if self.config.voice_replies_enabled else {}
        )
        await self._emit(
            OutboundEvent.text_delta(
                bot_id=BOT_ID,
                session_id=session_id,
                task_id=None,
                node_id=None,
                text=text,
                final=True,
                **extra_flags,
            )
        )
        if (
            self.config.voice_replies_enabled
            and self._session is not None
            and not self._session.closed
        ):
            mp3_bytes = await self._safe_fetch_voice_mp3(self._session, message_id)
            if mp3_bytes:
                await self._emit_mp3_chunks(
                    mp3_bytes,
                    session_id=session_id,
                    task_id=None,
                    node_id=None,
                    message_id=message_id,
                )
        await self._emit(
            OutboundEvent.task_done(
                bot_id=BOT_ID,
                session_id=session_id,
                task_id=None,
                node_id=None,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=text,
            )
        )

    def _build_option_widget_event(
        self,
        *,
        message_id: str,
        widget_id: str,
        labels: list[str],
        session_id: str,
        task_id: str | None,
        node_id: str | None,
    ) -> OutboundEvent:
        # P1：2..8 选项全量走标准 approval_prompt（UUIDv4），配合 selected_option_index 无损闭环
        if 2 <= len(labels) <= 8:
            approval_id = str(uuid.uuid4())
            interaction_id = str(uuid.uuid4())
            self._pending_options[approval_id] = _PendingOptionApproval(
                approval_id=approval_id,
                interaction_id=interaction_id,
                muse_message_id=message_id,
                muse_widget_id=widget_id,
                labels=list(labels),
                node_id=node_id,
                session_id=session_id,
                created_at=time.monotonic(),
            )
            summary = " / ".join(f"{idx + 1}. {lbl}" for idx, lbl in enumerate(labels))[:512]
            return OutboundEvent.approval_prompt(
                bot_id=BOT_ID,
                session_id=session_id,
                task_id=task_id,
                node_id=node_id,
                approval_id=approval_id,
                interaction_id=interaction_id,
                title="请选择回复选项",
                summary=summary,
                risk_level=RiskLevel.LOW,
                options=list(labels),
                ttl_seconds=120,
                action="select_option",
            )

        numbered = "\n".join(f"{idx + 1}. {lbl}" for idx, lbl in enumerate(labels))
        card_id = f"opt-{uuid.uuid4().hex[:12]}"
        return OutboundEvent.assistant_card(
            bot_id=BOT_ID,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            card_id=card_id,
            title="可选回复",
            body=numbered[:2048],
            ttl_seconds=120,
        )

    async def _emit_option_widget(
        self,
        *,
        message_id: str,
        widget_id: str,
        labels: list[str],
        session_id: str,
        task_id: str | None,
        node_id: str | None,
    ) -> None:
        ev = self._build_option_widget_event(
            message_id=message_id,
            widget_id=widget_id,
            labels=labels,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
        )
        await self._emit(ev)

    def _on_tracker_options(self, message_id: str, widget_id: str, labels: list[str]) -> None:
        turn = self._active_turn
        if turn is not None and not turn.cancel_event.is_set() and not turn.terminal_emitted:
            # 活跃轮次内暂存选项，在 text_delta/tts_audio 之后、task_done 之前确定顺序发射
            turn.pending_options.append((message_id, widget_id, list(labels)))
            return

        # 主动外推消息上的选项受冷启动宽限窗约束后经有序发射链推送
        if (time.monotonic() - self._connected_at) < self._proactive_grace_s:
            return
        ev = self._build_option_widget_event(
            message_id=message_id,
            widget_id=widget_id,
            labels=labels,
            session_id="muse-proactive",
            task_id=None,
            node_id=None,
        )
        self._enqueue_ordered_emit(ev)

    def _on_tracker_activity(self, activity_code: str, detail: str) -> None:
        turn = self._active_turn
        session_id = turn.session_id if turn is not None else "muse-lifecycle"
        task_id = turn.task_id if turn is not None else None
        node_id = turn.node_id if turn is not None else None

        if activity_code == "working":
            self._enqueue_ordered_emit(
                OutboundEvent.agent_status(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    state=AgentLifecycleState.THINKING,
                    detail=(detail or "MUSE 思考处理中")[:256],
                )
            )
        elif activity_code == "online" and turn is None:
            self._enqueue_ordered_emit(
                OutboundEvent.agent_status(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    state=AgentLifecycleState.IDLE,
                )
            )

    def _on_tracker_extra(self, kind: str, data: dict[str, Any]) -> None:
        turn = self._active_turn
        session_id = turn.session_id if turn is not None else "muse-proactive"
        task_id = turn.task_id if turn is not None else None
        node_id = turn.node_id if turn is not None else None

        if kind == "browser":
            title = str(data.get("title") or "浏览网页").strip()
            domain = str(data.get("domain") or "").strip()
            detail = f"浏览中：{title} ({domain})" if domain else f"浏览中：{title}"
            self._enqueue_ordered_emit(
                OutboundEvent.agent_status(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    state=AgentLifecycleState.THINKING,
                    detail=detail[:256],
                )
            )
        elif kind == "card":
            body = str(data.get("text") or "").strip()
            if not body:
                return
            cid = str(data.get("id") or f"card-{uuid.uuid4().hex[:12]}")[:64]
            self._enqueue_ordered_emit(
                OutboundEvent.assistant_card(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    card_id=cid,
                    title="结果卡片",
                    body=body[:2048],
                )
            )

    async def cancel_task(self, task_id: str) -> CancelAck:
        """原子抢占终态、发送 Reset(1, cancelled) 并确保绝不双发 task_done。"""
        state = self._active_tasks.get(task_id)
        if state is None:
            if task_id in self._finished_tasks:
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )
            raise make_muse_error(
                AdapterErrorCode.TASK_NOT_FOUND,
                f"未找到可取消的 MUSE 任务: {task_id}",
                retryable=False,
            )

        if state.terminal_emitted:
            return CancelAck(
                task_id=task_id,
                cancelled=False,
                final_state=CancelFinalState.ALREADY_FINISHED,
            )

        state.cancel_in_progress = True
        state.cancel_event.set()
        state.terminal_emitted = True
        self._finished_tasks[task_id] = TaskDoneFinalState.CANCELLED.value

        if self._session is not None and state.stream_id is not None:
            with contextlib.suppress(Exception):
                await self._session.reset_stream(state.stream_id, code=1, reason="cancelled")

        if state.async_task is not None and not state.async_task.done():
            state.async_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await state.async_task

        if self._session is not None and self._active_turn is state:
            self._session.end_turn()
            self._active_turn = None

        await self._drain_ordered_emits()
        await self._emit(
            OutboundEvent.task_done(
                bot_id=BOT_ID,
                session_id=state.session_id,
                task_id=state.task_id,
                node_id=state.node_id,
                final_state=TaskDoneFinalState.CANCELLED,
            )
        )
        self._active_tasks.pop(task_id, None)
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        """接收选项按钮或物理审批裁决，拼装 metadata.message_origin 回发 MUSE。"""
        pending = self._pending_options.pop(approval_id, None)
        if pending is None:
            raise make_muse_error(
                AdapterErrorCode.APPROVAL_EXPIRED,
                f"选项交互或审批已过期或不存在: {approval_id}",
                retryable=False,
            )
        if decision.interaction_id != pending.interaction_id:
            raise make_muse_error(
                AdapterErrorCode.APPROVAL_EXPIRED,
                "审批 interaction_id 不匹配，按故障闭锁拒绝",
                retryable=False,
            )

        # P1：优先使用强类型 selected_option_index / selected_option_label，兼容 2 选项传统回退
        extra = getattr(decision, "model_extra", None) or {}
        selected_idx: int | None = None
        raw_idx = getattr(decision, "selected_option_index", None)
        if raw_idx is None:
            raw_idx = extra.get("selected_option_index")
        if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
            selected_idx = raw_idx

        if selected_idx is None:
            raw_label = getattr(decision, "selected_option_label", None)
            if raw_label is None:
                raw_label = extra.get("selected_option_label")
            if isinstance(raw_label, str) and raw_label.strip():
                target_lbl = raw_label.strip()
                for idx, candidate in enumerate(pending.labels):
                    if candidate == target_lbl:
                        selected_idx = idx
                        break

        if decision.decision == ApprovalDecisionValue.APPROVE:
            option_index = selected_idx if selected_idx is not None else 0
        elif (
            decision.decision == ApprovalDecisionValue.DENY
            and len(pending.labels) == 2
            and selected_idx is None
        ):
            # 仅保留 P0 传统二选一物理右按钮回退；3~8 选项 DENY/timeout/cancelled 一律故障闭锁
            option_index = 1
        else:
            # deny(3~8项) / timeout / cancelled / 非法索引 -> 故障闭锁，仅清理挂起态不发误选消息
            return ApprovalAck(accepted=True, approval_id=approval_id)

        if not (0 <= option_index < len(pending.labels)):
            return ApprovalAck(accepted=True, approval_id=approval_id)

        chosen_label = pending.labels[option_index]
        origin_payload = {
            "kind": "options_widget",
            "widget_id": pending.muse_widget_id,
            "message_id": pending.muse_message_id,
            "option_index": option_index,
            "interaction_id": pending.interaction_id,
        }
        self._track_bg(
            self._send_option_reply(
                label=chosen_label,
                origin_payload=origin_payload,
                session_id=pending.session_id,
                node_id=pending.node_id,
            )
        )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def _send_option_reply(
        self,
        *,
        label: str,
        origin_payload: dict[str, Any],
        session_id: str,
        node_id: str | None,
    ) -> None:
        """经串行锁与完整 _ActiveTurnState 闭环回传选项并接收渲染后续云端回复与原声。"""
        task_id = f"muse-opt-{uuid.uuid4().hex[:12]}"
        voice_mode = bool(self.config.voice_replies_enabled and node_id != _CONSOLE_PREVIEW_NODE)
        state = _ActiveTurnState(
            task_id=task_id,
            session_id=session_id,
            node_id=node_id,
            voice_mode=voice_mode,
        )
        self._active_tasks[task_id] = state
        payload: dict[str, Any] = {
            "message": label,
            "output_modality": "voice" if voice_mode else "text",
            "metadata": {"message_origin": origin_payload},
        }
        try:
            await self._execute_turn_payload(state, payload)
        except asyncio.CancelledError:
            return
        except AdapterError as exc:
            await self._emit_turn_error(state, exc)
        except Exception as exc:  # noqa: BLE001
            err = make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"回传选项交互失败: {exc}",
                secrets=self.config.secret_values(),
                cause=exc,
            )
            await self._emit_turn_error(state, err)
        finally:
            self._active_tasks.pop(task_id, None)

    async def resolve_device_invoke(self, invoke_id: str, output: Any) -> bool:
        """中枢执行完 botbod_* 桥接工具后的标准回填入口。"""
        pending = self._pending_invokes.pop(invoke_id, None)
        if pending is None:
            return False
        if not pending.future.done():
            pending.future.set_result(output)
        return True

    async def _call_hub_tool(
        self,
        *,
        muse_req_id: str,
        muse_command: str,
        hub_command: str,
        params: dict[str, Any],
        timeout_s: float = _DEFAULT_INVOKE_TIMEOUT_S,
    ) -> Any:
        invoke_id = f"inv-{uuid.uuid4().hex[:16]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending_invokes[invoke_id] = _PendingDeviceInvoke(
            invoke_id=invoke_id,
            muse_req_id=muse_req_id,
            muse_command=muse_command,
            future=fut,
        )
        turn = self._active_turn
        session_id = turn.session_id if turn is not None else "muse-control"
        task_id = turn.task_id if turn is not None else None
        node_id = turn.node_id if turn is not None else None

        try:
            await self._emit(
                OutboundEvent.device_invoke(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    invoke_id=invoke_id,
                    command=hub_command,
                    params=params,
                )
            )
            return await asyncio.wait_for(fut, timeout=timeout_s)
        finally:
            self._pending_invokes.pop(invoke_id, None)

    @staticmethod
    def _parse_tool_output(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
                return {"result": parsed}
            except json.JSONDecodeError:
                return {"text": raw}
        return {"result": raw}

    async def _handle_link_invoke(
        self,
        request_id: str,
        command: str,
        params: dict[str, Any],
    ) -> None:
        """将 12 条 MUSE link.invoke 反向控制指令全量映射为品牌中立 botbod_* 工具经策略引擎执行。"""
        session = self._session
        if session is None or session.closed:
            return

        try:
            if command == "device.guide":
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_list_devices",
                    params={"include_guide": True},
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "list_devices_failed")[:256],
                    )
                    return
                await self._sync_camera_capability_from_devices(session, parsed)
                guide_md = self._render_device_guide(parsed)
                await session.send_link_result(
                    request_id,
                    ok=True,
                    payload={"format": "markdown", "guide": guide_md[:4096]},
                )
                return

            if command in {"display.show_card", "display.show_weather", "display.show_score"}:
                if command == "display.show_weather":
                    title, body = _format_weather_card(params)
                    template = "weather"
                elif command == "display.show_score":
                    title, body = _format_score_card(params)
                    template = "score"
                else:
                    title, body = _format_briefing_card(params)
                    template = "briefing"
                card_params: dict[str, Any] = {
                    "title": title,
                    "body": body,
                    "template": template,
                    "structured_data": dict(params),
                    "urgency": "normal",
                    "ttl_seconds": 120,
                }
                if isinstance(params.get("label"), str) and params["label"].strip():
                    card_params["label"] = params["label"].strip()
                raw_dur = params.get("duration_ms")
                if isinstance(raw_dur, int) and not isinstance(raw_dur, bool):
                    card_params["duration_ms"] = raw_dur
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_show_card",
                    params=card_params,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "show_card_failed")[:256],
                    )
                else:
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload={"shown": True, "card_id": parsed.get("card_id", "")},
                    )
                return

            if command == "display.show_image":
                rel_path = str(params.get("path") or "").strip()
                if not rel_path:
                    await session.send_link_result(
                        request_id, ok=False, error="invalid_params: missing path"
                    )
                    return
                raw_img = await session.fetch_vm_file(rel_path, limit=MAX_FS_RAW_BYTES)
                if not raw_img:
                    await session.send_link_result(
                        request_id, ok=False, error="vm_file_not_found_or_empty"
                    )
                    return
                img_params: dict[str, Any] = {
                    "data_b64": base64.b64encode(raw_img).decode("ascii"),
                    "urgency": "normal",
                }
                raw_dur = params.get("duration_ms")
                if isinstance(raw_dur, int) and not isinstance(raw_dur, bool):
                    img_params["duration_ms"] = raw_dur
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_show_image",
                    params=img_params,
                    timeout_s=20.0,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "show_image_failed")[:256],
                    )
                else:
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload={
                            "displayed": True,
                            "bytes": parsed.get("bytes", len(raw_img)),
                            "shown_for_ms": parsed.get(
                                "shown_for_ms", img_params.get("duration_ms", 8000)
                            ),
                        },
                    )
                return

            if command == "display.draw_url":
                target_url = str(params.get("url") or "").strip()
                if not target_url:
                    await session.send_link_result(
                        request_id, ok=False, error="invalid_params: missing url"
                    )
                    return
                url_params: dict[str, Any] = {
                    "url": target_url,
                    "urgency": "normal",
                }
                raw_dur = params.get("duration_ms")
                if isinstance(raw_dur, int) and not isinstance(raw_dur, bool):
                    url_params["duration_ms"] = raw_dur
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_show_image",
                    params=url_params,
                    timeout_s=20.0,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "draw_url_failed")[:256],
                    )
                else:
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload={
                            "displayed": True,
                            "bytes": parsed.get("bytes", 0),
                            "shown_for_ms": parsed.get(
                                "shown_for_ms", url_params.get("duration_ms", 8000)
                            ),
                            "download_ms": parsed.get("download_ms", 0),
                        },
                    )
                return

            if command == "display.show_animation":
                clear_params: dict[str, Any] = {}
                if isinstance(params.get("mode"), str) and params["mode"].strip():
                    clear_params["mode"] = params["mode"].strip()
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_clear_display",
                    params=clear_params,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "clear_display_failed")[:256],
                    )
                else:
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload={"restored": True},
                    )
                return

            if command in {"clock.set_timer", "clock.set_alarm", "clock.cancel_all"}:
                action_name = command.split(".", 1)[1]
                clock_params: dict[str, Any] = {"action": action_name}
                if action_name == "set_timer":
                    if "seconds" in params:
                        clock_params["seconds"] = params["seconds"]
                    if isinstance(params.get("label"), str) and params["label"].strip():
                        clock_params["label"] = params["label"].strip()
                elif action_name == "set_alarm":
                    if "hour" in params:
                        clock_params["hour"] = params["hour"]
                    if "minute" in params:
                        clock_params["minute"] = params["minute"]
                    if isinstance(params.get("label"), str) and params["label"].strip():
                        clock_params["label"] = params["label"].strip()
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_clock_control",
                    params=clock_params,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or f"{command}_failed")[:256],
                    )
                    return
                if action_name == "cancel_all":
                    removed = parsed.get("cancelled_count")
                    if not isinstance(removed, int):
                        removed = parsed.get("removed", 0)
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload={"removed": int(removed or 0)},
                    )
                else:
                    rings_at_ms = parsed.get("trigger_at_unix_ms")
                    if rings_at_ms is None:
                        rings_at_ms = parsed.get("rings_at_ms")
                    res_payload: dict[str, Any] = {"rings_at_ms": rings_at_ms}
                    if parsed.get("alarm_id"):
                        res_payload["alarm_id"] = parsed["alarm_id"]
                    if parsed.get("source"):
                        res_payload["source"] = parsed["source"]
                    await session.send_link_result(
                        request_id,
                        ok=True,
                        payload=res_payload,
                    )
                return

            if command == "device.health":
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_read_sensors",
                    params={},
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "read_sensors_failed")[:256],
                    )
                    return
                sensors = (
                    parsed.get("sensors") if isinstance(parsed.get("sensors"), dict) else parsed
                )
                metrics = {
                    "battery_pct": sensors.get("battery_pct"),
                    "battery_mv": sensors.get("battery_mv"),
                    "charging": sensors.get("charging"),
                    "usb_power": sensors.get("usb_present")
                    if "usb_present" in sensors
                    else sensors.get("usb_power"),
                }
                await session.send_link_result(
                    request_id,
                    ok=True,
                    payload={"metrics": metrics, "version": "0.1.0"},
                )
                return

            if command == "camera.capture":
                raw_out = await self._call_hub_tool(
                    muse_req_id=request_id,
                    muse_command=command,
                    hub_command="botbod_capture_snapshot",
                    params={
                        "resolution": str(params.get("resolution") or "640x480"),
                        "reason": "Meta MUSE camera.capture request",
                    },
                    timeout_s=30.0,
                )
                parsed = self._parse_tool_output(raw_out)
                if parsed.get("error") or parsed.get("ok") is False:
                    await session.send_link_result(
                        request_id,
                        ok=False,
                        error=str(parsed.get("error") or "camera_capture_denied")[:256],
                    )
                    return
                data_b64 = parsed.get("data_b64") or parsed.get("data_base64")
                if not isinstance(data_b64, str) or not data_b64:
                    await session.send_link_result(
                        request_id, ok=False, error="camera_capture_missing_image"
                    )
                    return
                byte_len = parsed.get("bytes")
                if not isinstance(byte_len, int):
                    with contextlib.suppress(Exception):
                        byte_len = len(base64.b64decode(data_b64))
                await session.send_link_result(
                    request_id,
                    ok=True,
                    payload={
                        "format": "jpeg-base64",
                        "data_base64": data_b64,
                        "bytes": byte_len or 0,
                    },
                )
                return

            await session.send_link_result(request_id, ok=False, error="unknown command")
        except TimeoutError:
            with contextlib.suppress(Exception):
                await session.send_link_result(request_id, ok=False, error="timeout")
        except Exception as exc:  # noqa: BLE001
            safe_err = self.config.sanitize_text(str(exc))[:256]
            with contextlib.suppress(Exception):
                await session.send_link_result(
                    request_id, ok=False, error=safe_err or "internal_error"
                )

    async def _sync_camera_capability_from_devices(
        self, session: MuseSession, hub_devices: dict[str, Any]
    ) -> None:
        """根据真实在线设备的相机与授权状态动态裁剪 link.register commands_v2。"""
        devices = hub_devices.get("devices")
        if not isinstance(devices, list):
            return
        has_authorized_camera = any(
            isinstance(d, dict)
            and bool(d.get("online"))
            and bool(d.get("has_camera"))
            and d.get("camera_authorized") is not False
            for d in devices
        )
        if has_authorized_camera == self._camera_capability_enabled:
            return
        self._camera_capability_enabled = has_authorized_camera
        with contextlib.suppress(Exception):
            await session.update_commands_v2(
                build_commands_v2(include_camera=has_authorized_camera)
            )

    def _render_device_guide(self, hub_devices: dict[str, Any]) -> str:
        name = self.config.device_display_name
        devices = hub_devices.get("devices")
        lines = [
            f"# {name} (BotBod)",
            "",
            "A standalone BotBod companion hardware terminal connected through BotBod Hub.",
            "Supports push-to-talk voice turns, streaming text subtitles, original voice audio "
            "playback, status animations, briefing/weather/score cards, and device health queries.",
        ]
        if isinstance(devices, list) and devices:
            online_devs = [d for d in devices if isinstance(d, dict) and d.get("online")]
            target = online_devs[0] if online_devs else devices[0]
            if isinstance(target, dict):
                guide_summary = str(target.get("guide_summary") or "").strip()
                if guide_summary:
                    lines.extend(["", "## Device Summary", guide_summary])
                has_cam = bool(target.get("has_camera"))
                cam_desc = (
                    "available (requires owner authorization)"
                    if has_cam
                    else "not available on this hardware"
                )
                lines.append(f"- Camera: {cam_desc}.")
        lines.append("- Keep replies concise for comfortable reading on a compact screen.")
        return "\n".join(lines)[:4096]

    def _lookup_voice_session(self, stream_or_session_id: str) -> MuseRealtimeVoiceSession | None:
        return self._voice_sessions.get(stream_or_session_id)

    def _unregister_voice_session(
        self, stream_id: str, session_id: str, voice_session: MuseRealtimeVoiceSession
    ) -> None:
        if self._voice_sessions.get(stream_id) is voice_session:
            self._voice_sessions.pop(stream_id, None)
        if self._voice_sessions.get(session_id) is voice_session:
            self._voice_sessions.pop(session_id, None)
        handle = self._voice_handles.pop(stream_id, None)
        if handle is not None:
            handle.active = False
        if self._voice_handles.get(session_id) is handle:
            self._voice_handles.pop(session_id, None)

    async def open_voice_stream(self, session: VoiceSessionInput) -> MuseVoiceStreamHandle:
        """建立第二条 app_id=hatch-web 独立 Noise 连接并开启 24 kHz PCM16LE 实时语音通话。"""
        if self._closed:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 适配器已关闭，无法开启实时语音通话",
                retryable=False,
            )
        if session.codec != VoiceCodec.PCM16LE:
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"MUSE 实时语音原生仅支持 pcm16le 编码，不支持 {session.codec}",
                retryable=False,
            )
        if session.channels != 1:
            raise make_muse_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"MUSE 实时语音仅支持单声道，收到 channels={session.channels}",
                retryable=False,
            )

        self._ensure_state_synced()
        creds = self._store.current_credentials() or self._store.resolve_and_sync()
        if creds is None or not creds.is_usable():
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "尚未配置有效的 MUSE 配对凭证，无法开启实时语音流",
                retryable=False,
            )
        if self._account.pairing_rejected:
            raise make_muse_error(
                AdapterErrorCode.AUTH_INVALID,
                "MUSE 配对凭证已失效，无法开启实时语音流",
                retryable=False,
                upstream_status=401,
            )

        # 复用近期已发现的 VM 凭证或主动向账号面查询一次最新有效 VM
        used_cached_vm = False
        vm = self._last_vm
        if vm is None or not vm.vm_id or not vm.vm_auth_token:
            vm, creds = await self._account.discover_vm()
            self._last_vm = vm
        else:
            used_cached_vm = True

        # 若同 session_id 已存在旧实时通话，先优雅关闭释放云端槽位
        existing = self._voice_sessions.get(session.session_id)
        if existing is not None:
            await existing.close(reason="replaced_by_new_session")

        target_node = session.node_id
        session_id = session.session_id

        async def _refresh_vm_token() -> tuple[str, str]:
            fresh_vm, _ = await self._account.discover_vm()
            self._last_vm = fresh_vm
            return fresh_vm.vm_id, fresh_vm.vm_auth_token

        def _on_voice_transcript(delta_text: str) -> None:
            self._enqueue_ordered_emit(
                OutboundEvent.text_delta(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    node_id=target_node,
                    text=delta_text,
                    final=False,
                    suppress_auto_tts=True,
                )
            )

        def _on_voice_error(code: str, safe_msg: str) -> None:
            err = make_muse_error(
                AdapterErrorCode.INTERNAL_ERROR,
                f"[{code}] {safe_msg}",
                retryable=True,
            )
            self._enqueue_ordered_emit(
                OutboundEvent.task_error(
                    bot_id=BOT_ID,
                    session_id=session_id,
                    node_id=target_node,
                    error=err,
                )
            )

        voice_sess: MuseRealtimeVoiceSession

        async def _on_voice_closed(reason: str) -> None:
            self._unregister_voice_session(voice_sess.stream_id_str, session_id, voice_sess)
            if not self._closed:
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=BOT_ID,
                        session_id=session_id,
                        node_id=target_node,
                        state=AgentLifecycleState.IDLE,
                        detail=f"实时语音已结束 ({reason})"[:256],
                    )
                )

        def _make_voice_session(cur_vm: VmDescriptor, node: str) -> MuseRealtimeVoiceSession:
            return MuseRealtimeVoiceSession(
                config=self.config,
                node_id=node,
                vm_id=cur_vm.vm_id,
                vm_auth_token=cur_vm.vm_auth_token,
                session_id=session_id,
                input_sample_rate=int(session.sample_rate),
                ws_connector=self._ws_connector,
                on_transcript=_on_voice_transcript,
                on_error=_on_voice_error,
                on_closed=_on_voice_closed,
                refresh_vm_token=_refresh_vm_token,
                handshake_timeout_s=self._voice_handshake_timeout_s,
                idle_timeout_s=self._voice_idle_timeout_s,
                max_call_duration_s=self._voice_max_duration_s,
            )

        voice_sess = _make_voice_session(vm, creds.node_id)
        try:
            await voice_sess.connect()
        except AdapterError as exc:
            # 若复用了缓存的陈旧 vm_auth_token 且遇 401，立即刷新账号实例凭证重试一次
            is_stale_auth = exc.upstream_status == 401 or exc.code in {
                AdapterErrorCode.AUTH_EXPIRED,
                AdapterErrorCode.AUTH_INVALID,
            }
            if used_cached_vm and is_stale_auth and not self._closed:
                vm, creds = await self._account.discover_vm()
                self._last_vm = vm
                voice_sess = _make_voice_session(vm, creds.node_id)
                await voice_sess.connect()
            else:
                raise

        # 防止在 connect() 挂起期间 adapter.close() 并发完成导致新连接与看门狗协程泄漏
        if self._closed:
            await voice_sess.close(reason="adapter_closed_during_connect")
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 适配器在实时语音建连期间已关闭",
                retryable=False,
            )

        handle = MuseVoiceStreamHandle(
            stream_id=voice_sess.stream_id_str,
            session_id=session_id,
            active=True,
            codec=VoiceCodec.PCM16LE,
            sample_rate=VOICE_NATIVE_SAMPLE_RATE,
        ).bind_session(voice_sess)

        self._voice_sessions[voice_sess.stream_id_str] = voice_sess
        self._voice_sessions[session_id] = voice_sess
        self._voice_handles[voice_sess.stream_id_str] = handle
        self._voice_handles[session_id] = handle

        await self._emit(
            OutboundEvent.agent_status(
                bot_id=BOT_ID,
                session_id=session_id,
                node_id=target_node,
                state=AgentLifecycleState.LISTENING,
                detail="MUSE 实时语音通话已接通",
            )
        )
        return handle

    async def send_voice_audio(self, stream_or_session_id: str, audio_bytes: bytes) -> None:
        """通过实时语音流会话发送上行 PCM16LE 音频。"""
        voice_sess = self._lookup_voice_session(stream_or_session_id)
        if voice_sess is None:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"未找到活跃的 MUSE 实时语音流: {stream_or_session_id}",
                retryable=False,
            )
        await voice_sess.send_audio(audio_bytes)

    async def interrupt_voice_stream(
        self, stream_or_session_id: str, *, reason: str = "user_interrupt"
    ) -> None:
        """触发实时语音流百毫秒级打断清空并维持连接。"""
        voice_sess = self._lookup_voice_session(stream_or_session_id)
        if voice_sess is None:
            return
        await voice_sess.interrupt(reason=reason)

    async def close_voice_stream(self, stream_or_session_id: str) -> None:
        """优雅关闭指定实时语音流并向云端补发 /voice/end-call。"""
        voice_sess = self._lookup_voice_session(stream_or_session_id)
        if voice_sess is None:
            return
        self._unregister_voice_session(voice_sess.stream_id_str, voice_sess.session_id, voice_sess)
        await voice_sess.close(reason="adapter_close_voice_stream")

    async def close(self) -> None:
        """停止后台重连、在途任务与全部实时语音会话，关闭 Noise 连接并释放跨进程单活锁。"""
        if self._closed:
            return
        self._closed = True
        self._wake_reconnect_event.set()

        unique_voice_sessions = list({id(v): v for v in self._voice_sessions.values()}.values())
        self._voice_sessions.clear()
        for handle in list({id(h): h for h in self._voice_handles.values()}.values()):
            handle.active = False
        self._voice_handles.clear()
        for vs in unique_voice_sessions:
            with contextlib.suppress(Exception):
                await vs.close(reason="adapter_shutdown")

        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task
        self._reconnect_task = None

        for state in list(self._active_tasks.values()):
            state.cancel_event.set()
            if state.async_task is not None and not state.async_task.done():
                state.async_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await state.async_task
        self._active_tasks.clear()

        for pending in list(self._pending_invokes.values()):
            if not pending.future.done():
                pending.future.cancel()
        self._pending_invokes.clear()

        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._background_tasks.clear()

        if self._session is not None:
            session = self._session
            self._session = None
            await session.close()

        # 等待可能正在进行的令牌轮转原子落盘完成，再关闭 HTTP 客户端与单活锁
        with contextlib.suppress(Exception):
            await self._store.wait_inflight_refresh()
        await self._account.aclose()
        self._release_single_active_lock()


def create_adapter(
    config: Mapping[str, Any] | MuseGadgetConfig | None = None,
    *,
    media_resolver: Callable[[Any], Any] | None = None,
    **kwargs: Any,
) -> MuseGadgetAdapter:
    """标准适配器工厂函数。"""
    return MuseGadgetAdapter(config=config, media_resolver=media_resolver, **kwargs)


__all__ = [
    "MuseGadgetAdapter",
    "create_adapter",
]
