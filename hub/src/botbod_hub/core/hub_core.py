"""BotBod 中枢核心运行时门面：串联安全底座、设备注册表、媒体管线、状态机与多 Bot 路由。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import datetime
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from botbod_hub.config import ConfigError, HubConfig
from botbod_hub.core.collaboration import ControlledCollaborationOrchestrator
from botbod_hub.core.delivery import DeliveryStage, DeliveryTracker
from botbod_hub.core.edge_bridge import EdgeBridgeRegistry
from botbod_hub.core.emotion import resolve_speech_cue
from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.event_bus import EventBus, EventSubscription
from botbod_hub.core.identity import CompanionIdentityManager
from botbod_hub.core.jobs import (
    FocusSession,
    JobManager,
    JobStatus,
    OutboxCommand,
    OutboxStatus,
    ReceiptKind,
    RecoveryReport,
)
from botbod_hub.core.long_memory import LongTermMemoryManager
from botbod_hub.core.memory import SessionMemoryStore
from botbod_hub.core.models import (
    AdapterErrorCode,
    ApprovalAck,
    ApprovalDecision,
    BotListResult,
    BotSwitchResult,
    ExtensionFallbackPlan,
    HubEvent,
    MediaItem,
    MediaKind,
    OfflineQueueState,
    OriginWidget,
    OutboundEvent,
    TerminalState,
    TurnAck,
    TurnCancelResult,
    TurnContext,
    TurnModality,
    TurnRequest,
    normalize_approval_source,
)
from botbod_hub.core.plugin_loader import normalize_webhook_response
from botbod_hub.core.router import BotRouter, VoiceRouteMatch
from botbod_hub.core.rules import (
    ControlIntentKind,
    DeterministicRuleEngine,
    RuleTriggerMatch,
)
from botbod_hub.core.state_machine import (
    TerminalStateMachine,
    normalize_terminal_state,
)
from botbod_hub.core.wardrobe import (
    WardrobeAutoRules,
    WardrobeStore,
    default_wardrobe_state,
    describe_wardrobe,
    evaluate_auto_wardrobe_rule,
    merge_wardrobe_state,
    normalize_effect_value,
    parse_wardrobe_voice_intent,
    validate_outfit_id,
)
from botbod_hub.core.wardrobe_studio import WardrobeCustomJob, WardrobeStudio
from botbod_hub.i18n import detect_text_lang, normalize_lang, pick_text, t
from botbod_hub.media.errors import MediaPipelineError
from botbod_hub.media.image_prep import MAX_RAW_IMAGE_BYTES, prepare_display_image
from botbod_hub.media.pipeline import (
    MAX_STAGED_IMAGE_BYTES,
    MAX_STAGED_TEXT_BYTES,
    MediaPipeline,
)
from botbod_hub.media.playout import (
    AdaptiveBufferAdvisor,
    PlayoutClockCoordinator,
    VoicePipelineTracer,
)
from botbod_hub.network.mdns import detect_lan_ipv4
from botbod_hub.northbridge.mcp_inbox import HardwareVoiceInbox
from botbod_hub.registry.models import DeviceProtocol, DeviceRecord, DeviceRegistrationInput
from botbod_hub.registry.store import DeviceRegistry
from botbod_hub.security.approval import (
    ApprovalGate,
    ApprovalPendingPrompt,
    ApprovalResult,
)
from botbod_hub.security.errors import (
    AuditLedgerError,
    InternalSecurityErrorCode,
    SecurityPolicyError,
)
from botbod_hub.security.ledger import AuditLedger
from botbod_hub.security.net_guard import (
    NetGuardError,
    safe_fetch_remote_image,
    summarize_url_for_audit,
)
from botbod_hub.security.policy import PolicyContext, PolicyEngine, ReplayGuard
from botbod_hub.security.redaction import RedactingLogFilter
from botbod_hub.storage.sqlite import UnifiedStorage

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())


def _now_ms() -> int:
    return int(time.time() * 1000)


_EXPLICIT_CANCEL_ACTIVE_TURN_RE = re.compile(
    r"^(?:请)?(?:帮我)?(?:立即|马上)?(?:停止|终止|取消|停掉|中断)"
    r"(?:当前|正在运行|正在执行|刚才)(?:的)?(?:操作|执行|动作|控制|桌面操作)"
    r"[。!！\s]*$",
    re.IGNORECASE,
)

_PROACTIVE_INBOUND_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "text_delta",
        "assistant_card",
        "approval_prompt",
        "device_invoke",
        "tts_audio",
        "agent_status",
        "task_done",
        "task_error",
    }
)
_ADAPTER_BRIDGED_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "botbod_list_devices",
        "botbod_speak",
        "botbod_show_card",
        "botbod_show_image",
        "botbod_clear_display",
        "botbod_clock_control",
        "botbod_capture_snapshot",
        "botbod_read_sensors",
        "botbod_set_wardrobe",
    }
)
_UUID4_STRICT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
_CTRL_TEXT_RE = re.compile(r"[\x00-\x1f\x7f]")
_EDGE_OFFLINE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])edge_offline(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_MAX_HOSTED_CLOCKS_PER_NODE = 8


class HubCore:
    """BotBod 中枢唯一运行时核心门面（向南向网关与远端物理 MCP 服务提供统一契约）。"""

    def __init__(
        self,
        config: HubConfig,
        *,
        ledger: AuditLedger | None = None,
        replay_guard: ReplayGuard | None = None,
        policy: PolicyEngine | None = None,
        approval_gate: ApprovalGate | None = None,
        registry: DeviceRegistry | None = None,
        media: MediaPipeline | None = None,
        memory: SessionMemoryStore | None = None,
        event_bus: EventBus | None = None,
        state_machine: TerminalStateMachine | None = None,
        router: BotRouter | None = None,
        edge_bridge: EdgeBridgeRegistry | None = None,
    ) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._started = False
        self._loop: asyncio.AbstractEventLoop | None = None

        self.ledger = ledger or AuditLedger(
            jsonl_path=config.audit_ledger_path,
            db_path=config.db_path,
        )
        self.replay_guard = replay_guard or ReplayGuard()
        self.policy = policy or PolicyEngine(
            config=config,
            ledger=self.ledger,
            replay_guard=self.replay_guard,
        )
        self.event_bus = event_bus or EventBus()
        self.state_machine = state_machine or TerminalStateMachine()
        self.memory = memory or SessionMemoryStore(config.db_path)
        self.media = media or MediaPipeline.from_hub_config(config)

        self.approval_gate: ApprovalGate | None = approval_gate
        self.registry = registry or DeviceRegistry(
            config,
            ledger=self.ledger,
            on_node_offline=self._handle_registry_offline_sync,
        )
        if self.approval_gate is None:
            self.approval_gate = ApprovalGate(
                config=config,
                ledger=self.ledger,
                replay_guard=self.replay_guard,
                is_node_online=self.registry.is_node_online,
            )

        self.edge_bridge = edge_bridge or EdgeBridgeRegistry(ledger=self.ledger)
        self.router = router or BotRouter(
            config,
            registry=self.registry,
            memory=self.memory,
            event_bus=self.event_bus,
            state_machine=self.state_machine,
            media_resolver=self._resolve_media_item,
            edge_bridge=self.edge_bridge,
        )

        # 任务、轮次、设备反向控制、活跃 TTS 流与审批来源跟踪表
        self._turn_to_task: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._inflight_turn_bots: dict[tuple[str, str], tuple[str, str]] = {}
        self._cancelled_turns: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._task_to_context: dict[str, tuple[str, str, str, str]] = {}
        self._task_to_user_request: dict[str, str] = {}
        self._pending_invokes: dict[str, tuple[str, asyncio.Future[dict[str, Any]]]] = {}
        # 按 node_id 索引活跃 TTS 流：node_id -> {message_id: (session_id, turn_id)}
        self._active_tts_streams: dict[str, dict[str, tuple[str | None, str | None]]] = {}
        # 审批来源映射：approval_id -> ("mcp" | "adapter", bot_id)
        self._approval_origins: dict[str, tuple[str, str]] = {}
        self._approval_notify_adapter: dict[str, bool] = {}
        self._approval_sessions: dict[str, str] = {}
        self._resolved_adapter_approvals: dict[str, str] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_registrations: set[asyncio.Future[None]] = set()
        self._sensor_probe_timeout_s: float = self._resolve_sensor_probe_timeout_s(config)
        # 按 (node_id, bot_id, turn_key) 追踪纯文字 Bot 回复缓存与是否已发语音，支撑边吐字边自动朗读
        self._turn_reply_text_buf: OrderedDict[tuple[str, str, str], list[str]] = OrderedDict()
        self._turn_stream_tts_buf: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._turn_stream_tts_emitted: OrderedDict[tuple[str, str, str], bool] = OrderedDict()
        self._turn_had_tts: OrderedDict[tuple[str, str, str], bool] = OrderedDict()
        # 记录最近一次语音持久切换的前序活跃助手（用于边缘离线 task_error 时回滚，保持品牌中立）
        self._last_voice_switch_prev: OrderedDict[str, tuple[str, str]] = OrderedDict()
        # 双向 MCP 硬件语音收件箱（只接收用户主动按键说话，绝不远程静默开麦）
        self.voice_inbox = HardwareVoiceInbox()
        # 消息送达与设备播放回执持久化追踪器
        self.delivery_tracker = DeliveryTracker(db_path=config.db_path)
        # 第二、三、四阶段统一存储、伙伴主体与播放时钟/分阶段语音追踪器
        self.unified_storage = UnifiedStorage(config.db_path)
        self.identity = CompanionIdentityManager(self.unified_storage)
        self.playout_clock = PlayoutClockCoordinator()
        self.voice_tracer = VoicePipelineTracer()
        self.buffer_advisor = AdaptiveBufferAdvisor()
        # 第三、四阶段演进管理器装配（jobs / rules / long_memory / collaboration）
        self.jobs = JobManager(self.unified_storage, identity_manager=self.identity)
        self.rules = DeterministicRuleEngine(self.unified_storage, identity_manager=self.identity)
        self.long_memory = LongTermMemoryManager(
            self.unified_storage, identity_manager=self.identity
        )
        self.collaboration = ControlledCollaborationOrchestrator(self.unified_storage)
        # MCP 2.0 事件订阅与 Standard Webhooks 投递管理器挂载位（按需惰性装配，避免循环依赖）
        self.mcp_events: Any = None
        # 审批裁决内部只读监听器（仅广播脱敏摘要，严禁泄露 nonce_token，零干扰南向事件总线）
        self._approval_resolved_listeners: list[Callable[[dict[str, Any]], Any]] = []
        self._notified_resolved_approvals: OrderedDict[str, float] = OrderedDict()
        # 通用互动卡片索引：card_id -> 归属节点/Bot/控件元信息与按钮表（有界 TTL）
        self._interactive_cards: OrderedDict[str, dict[str, Any]] = OrderedDict()
        # 品牌中立中枢托管定时闹钟兜底表：node_id -> {alarm_id -> entry}
        self._hosted_clocks: dict[str, dict[str, dict[str, Any]]] = {}
        # 节点全身 60 FPS 衣橱状态缓存、换装前快照（用于失败回滚）、局域网流下载基址与上报语言缓存
        self._node_wardrobe_states: dict[str, dict[str, Any]] = {}
        self._node_wardrobe_prev_states: dict[str, dict[str, Any]] = {}
        self._node_http_bases: dict[str, str] = {}
        self._node_langs: dict[str, str] = {}
        self.wardrobe_store = WardrobeStore(config.db_path.parent / "wardrobe")
        self.wardrobe_studio = WardrobeStudio(
            self.wardrobe_store,
            on_job_updated=self._on_wardrobe_job_updated,
            on_install_ready=self._on_wardrobe_studio_install_ready,
        )
        self._wardrobe_auto_task: asyncio.Task[None] | None = None
        self._jobs_scheduler_task: asyncio.Task[None] | None = None
        self._focus_timer_tasks: dict[str, asyncio.Task[None]] = {}
        self._last_job_recovery: RecoveryReport | None = None
        self._ui_state_cb_id: str | None = self.event_bus.add_callback(
            self._on_internal_ui_state_event,
            event_types=("ui_state",),
        )

    def has_active_mcp_listener(
        self,
        bot_id: str,
        *,
        node_id: str | None = None,
    ) -> bool:
        """只读检测双向 MCP Bot 当前是否存在活跃的 MCP Events 订阅或在线语音信箱监听者。"""
        clean_bot = (bot_id or "").strip()
        if not clean_bot:
            return False
        if self.voice_inbox.has_active_waiter(bot_id=clean_bot, node_id=node_id):
            return True
        mcp_events = getattr(self, "mcp_events", None)
        if mcp_events is not None and not getattr(mcp_events, "closed", False):
            checker = getattr(mcp_events, "has_active_subscription", None)
            if callable(checker):
                try:
                    if bool(
                        checker(
                            bot_id=clean_bot,
                            event_name="hardware.voice_message",
                            node_id=node_id,
                        )
                    ):
                        return True
                except Exception:  # noqa: BLE001
                    pass
        return False

    def add_approval_resolved_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        """注册物理审批终态脱敏摘要只读监听器。"""
        with self._lock:
            if listener not in self._approval_resolved_listeners:
                self._approval_resolved_listeners.append(listener)

    def remove_approval_resolved_listener(self, listener: Callable[[dict[str, Any]], Any]) -> None:
        """注销物理审批终态只读监听器。"""
        with self._lock:
            try:
                self._approval_resolved_listeners.remove(listener)
            except ValueError:
                pass

    def _notify_approval_resolved(
        self,
        *,
        approval_id: str,
        interaction_id: str | None,
        node_id: str,
        bot_id: str | None,
        decision: str,
        source: str,
        selected_option_index: int | None = None,
        selected_option_label: str | None = None,
        decided_at_ms: int | None = None,
    ) -> None:
        """按 approval_id 幂等去重通知物理审批终态（严格剥离 nonce_token）。"""
        with self._lock:
            if approval_id in self._notified_resolved_approvals:
                return
            self._notified_resolved_approvals[approval_id] = time.monotonic()
            while len(self._notified_resolved_approvals) > 2048:
                self._notified_resolved_approvals.popitem(last=False)
            listeners = list(self._approval_resolved_listeners)
        payload: dict[str, Any] = {
            "approval_id": approval_id,
            "interaction_id": interaction_id,
            "node_id": node_id,
            "bot_id": bot_id,
            "decision": decision,
            "source": source,
            "revoked": str(decision).strip().lower() in {"timeout", "cancelled"},
            "selected_option_index": selected_option_index,
            "selected_option_label": selected_option_label,
            "decided_at_ms": decided_at_ms if decided_at_ms is not None else _now_ms(),
        }
        # 同步广播给南向网关（用于下发 approval.revoke / approval.result 通知终端清理或确认卡片）
        bus = getattr(self, "event_bus", None)
        if bus is not None and callable(getattr(bus, "publish", None)):
            try:
                bus.publish(
                    HubEvent(
                        event_type="approval_resolved",
                        node_id=node_id,
                        bot_id=bot_id,
                        payload=dict(payload),
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("广播审批终态至事件总线失败已忽略: %s", exc)
        if not listeners:
            return
        for listener in listeners:
            try:
                listener(dict(payload))
            except Exception as exc:  # noqa: BLE001
                logger.warning("物理审批裁决监听器执行异常已隔离: %s", exc)

    def get_delivery_receipt(self, message_id: str) -> dict[str, Any] | None:
        """按消息编号查询中枢记录的真实送达与播放回执。"""
        tracker = getattr(self, "delivery_tracker", None)
        return tracker.get(message_id) if tracker is not None else None

    def list_delivery_receipts(
        self,
        *,
        node_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出近期交付与设备回执记录。"""
        tracker = getattr(self, "delivery_tracker", None)
        return tracker.list_recent(node_id=node_id, limit=limit) if tracker is not None else []

    async def report_audio_progress(
        self,
        *,
        node_id: str,
        message_id: str,
        played_samples: int,
        buffer_ms: int = 0,
        underruns: int = 0,
        generation: int | None = None,
        sample_rate_hz: int | None = None,
        state: str = "playing",
    ) -> dict[str, Any] | None:
        """吸收设备实报的播放采样点与缓冲余量，更新声画同步时钟与首声延迟追踪。"""
        clock = getattr(self, "playout_clock", None)
        snap = (
            clock.report_progress(
                node_id=node_id,
                message_id=message_id,
                played_samples=played_samples,
                buffer_ms=buffer_ms,
                underruns=underruns,
                generation=generation,
                sample_rate_hz=sample_rate_hz,
            )
            if clock is not None
            else None
        )
        tracer = getattr(self, "voice_tracer", None)
        if tracer is not None and played_samples > 0:
            turn_key = str((snap or {}).get("turn_id") or message_id)
            tracer.mark_stage(
                turn_key,
                "device_first_audio",
                node_id=node_id,
                buffer_ms=buffer_ms,
                underruns=underruns,
            )
        if snap is not None and getattr(self, "event_bus", None) is not None:
            raw_tid = str(snap.get("turn_id") or "").strip()
            await self.event_bus.apublish(
                HubEvent(
                    event_type="audio_progress",
                    node_id=node_id,
                    turn_id=raw_tid or None,
                    payload={**snap, "state": str(state or "playing")},
                )
            )
        return snap

    async def report_audio_played(
        self,
        *,
        node_id: str,
        message_id: str,
        played_samples: int | None = None,
        buffer_ms: int = 0,
        underruns: int = 0,
        generation: int | None = None,
        sample_rate_hz: int | None = None,
        stopped_by_user: bool = False,
        detail: str | None = None,
    ) -> dict[str, Any]:
        """处理设备真实播完或本地按停回执：更新交付账本、播放时钟、联动取消/代次失权并自适应调整缓冲。"""
        stage = DeliveryStage.CANCELLED if stopped_by_user else DeliveryStage.PLAYED
        clock = getattr(self, "playout_clock", None)
        snap = (
            clock.report_progress(
                node_id=node_id,
                message_id=message_id,
                played_samples=max(0, int(played_samples or 0)),
                buffer_ms=buffer_ms,
                underruns=underruns,
                generation=generation,
                sample_rate_hz=sample_rate_hz,
                stopped_by_user=stopped_by_user,
                completed=not stopped_by_user,
            )
            if clock is not None
            else None
        )
        new_generation: int | None = None
        if stopped_by_user:
            # 停声时立即递增播放代次并打断节点所有在途流与对应回合，彻底杜绝旧音频继续推帧复播
            if clock is not None:
                new_generation = clock.invalidate_node(node_id, stopped_by_user=True)
            turn_key_to_cancel = str((snap or {}).get("turn_id") or "").strip()
            if not turn_key_to_cancel:
                with self._lock:
                    stream_meta = self._active_tts_streams.get(node_id, {}).get(message_id)
                    if stream_meta is not None and stream_meta[1]:
                        turn_key_to_cancel = str(stream_meta[1])
            tracer_pre = getattr(self, "voice_tracer", None)
            if tracer_pre is not None:
                tracer_pre.mark_stage(
                    turn_key_to_cancel or message_id,
                    "interrupt_requested",
                    node_id=node_id,
                )
            if turn_key_to_cancel:
                with contextlib.suppress(CoreError, Exception):
                    await self.cancel_turn(
                        node_id,
                        turn_key_to_cancel,
                        reason="user_stopped_playout",
                    )
            await self._interrupt_node_tts_streams(node_id)

        receipt = await self.confirm_delivery_receipt(
            message_id,
            node_id=node_id,
            stage=stage,
            played_samples=played_samples,
            detail=detail or ("user_stopped_playout" if stopped_by_user else "device_audio_played"),
        )
        # 同步将硬件播放回执回写至第三阶段任务系统
        # （支持跨端交接的 stopped_by_user 与 played_samples 证据链）
        await self._sync_job_receipt_from_audio_played(
            node_id=node_id,
            message_id=message_id,
            played_samples=played_samples,
            stopped_by_user=stopped_by_user,
            detail=detail or "",
        )
        tracer = getattr(self, "voice_tracer", None)
        if tracer is not None:
            turn_key = str((snap or {}).get("turn_id") or message_id)
            tracer.mark_stage(
                turn_key,
                "interrupt_confirmed" if stopped_by_user else "playout_done",
                node_id=node_id,
                played_samples=played_samples,
                underruns=underruns,
                stopped_by_user=stopped_by_user,
            )
        advisor = getattr(self, "buffer_advisor", None)
        buf_decision_dict: dict[str, Any] | None = None
        if advisor is not None:
            decision = advisor.observe_playout(
                node_id,
                underruns=max(0, int(underruns)),
                buffer_ms=buffer_ms,
                stopped_by_user=stopped_by_user,
            )
            eff_gen = new_generation if new_generation is not None else (generation or 0)
            buf_decision_dict = decision.to_payload(generation=eff_gen)
            if decision.changed:
                await self.push_audio_buffer_config(
                    node_id,
                    prebuf_ms=decision.prebuf_ms,
                    rebuf_ms=decision.rebuf_ms,
                    short_eos_immediate=decision.short_eos_immediate,
                    reason=decision.reason,
                    generation=eff_gen,
                )
        return {
            "receipt": receipt,
            "playout": snap,
            "buffer_decision": buf_decision_dict,
            "invalidated_generation": new_generation,
        }

    async def _sync_job_receipt_from_audio_played(
        self,
        *,
        node_id: str,
        message_id: str,
        played_samples: int | None,
        stopped_by_user: bool,
        detail: str,
    ) -> None:
        """将终端真实播放完成或用户按停采样点同步回写至第三阶段持久任务账本。"""
        jobs_mgr = getattr(self, "jobs", None)
        if jobs_mgr is None:
            return
        with contextlib.suppress(Exception):
            recent_jobs = jobs_mgr.list_jobs(node_id=node_id, limit=15)
            for job in recent_jobs:
                if job.status not in {
                    JobStatus.DISPATCHED,
                    JobStatus.DEVICE_RECEIVED,
                    JobStatus.RUNNING,
                    JobStatus.CANCELLING,
                }:
                    continue
                cmd_id = job.notify_fact.command_id
                if not cmd_id:
                    continue
                cmd = jobs_mgr.get_command(cmd_id)
                if cmd is None or cmd.generation != job.generation:
                    continue
                # 必须精确匹配到本次任务出箱命令绑定的语音 message_id 或 command_id，
                # 严禁普通闲聊/无关语音的 audio.played 误把活跃专注或构建任务结单
                ev_mid = str(cmd.evidence.get("message_id") or "").strip()
                if message_id not in {ev_mid, cmd_id}:
                    continue
                next_seq = cmd.last_receipt_seq + 1
                if job.status == JobStatus.DISPATCHED:
                    jobs_mgr.apply_receipt(
                        job_id=job.job_id,
                        command_id=cmd_id,
                        node_id=node_id,
                        generation=job.generation,
                        receipt_seq=next_seq,
                        kind=ReceiptKind.RECEIVED,
                        detail="device_audio_stream_received",
                    )
                    next_seq += 1
                    job = jobs_mgr.get_job(job.job_id) or job
                if job.status == JobStatus.DEVICE_RECEIVED:
                    jobs_mgr.apply_receipt(
                        job_id=job.job_id,
                        command_id=cmd_id,
                        node_id=node_id,
                        generation=job.generation,
                        receipt_seq=next_seq,
                        kind=ReceiptKind.STARTED,
                        detail="device_audio_stream_started",
                    )
                    next_seq += 1
                    job = jobs_mgr.get_job(job.job_id) or job
                if stopped_by_user:
                    jobs_mgr.apply_receipt(
                        job_id=job.job_id,
                        command_id=cmd_id,
                        node_id=node_id,
                        generation=job.generation,
                        receipt_seq=next_seq,
                        kind=ReceiptKind.STOPPED,
                        played_samples=max(0, int(played_samples or 0)),
                        stopped_by_user=True,
                        card_retained=True,
                        local_interrupt=True,
                        detail=detail or "user_stopped_playout",
                    )
                else:
                    jobs_mgr.apply_receipt(
                        job_id=job.job_id,
                        command_id=cmd_id,
                        node_id=node_id,
                        generation=job.generation,
                        receipt_seq=next_seq,
                        kind=ReceiptKind.COMPLETED,
                        played_samples=played_samples,
                        detail=detail or "device_audio_played",
                    )
                break

    async def push_audio_buffer_config(
        self,
        node_id: str,
        *,
        prebuf_ms: int,
        rebuf_ms: int | None = None,
        short_eos_immediate: bool = True,
        reason: str = "adaptive",
        generation: int = 0,
    ) -> dict[str, Any]:
        """向终端下发自适应音频预缓冲档位配置（120 / 240 / 560 ms）。"""
        advisor = getattr(self, "buffer_advisor", None)
        if advisor is not None:
            decision = advisor.set_tier(node_id, int(prebuf_ms), reason=reason)
            payload = decision.to_payload(generation=generation)
            if rebuf_ms is not None:
                payload["rebuf_ms"] = max(80, min(560, int(rebuf_ms)))
            payload["short_eos_immediate"] = bool(short_eos_immediate)
        else:
            payload = {
                "prebuf_ms": int(prebuf_ms),
                "rebuf_ms": int(rebuf_ms if rebuf_ms is not None else 180),
                "short_eos_immediate": bool(short_eos_immediate),
                "generation": max(0, int(generation)),
                "reason": str(reason)[:128],
            }
        await self.event_bus.apublish(
            HubEvent(
                event_type="audio_config",
                node_id=node_id,
                payload=payload,
            )
        )
        return payload

    async def send_proactive_notice(
        self,
        *,
        node_id: str,
        title: str,
        summary: str = "",
        category: str = "proactive",
        urgency: str = "normal",
        job_id: str = "",
        command_id: str = "",
        generation: int = 1,
        source: str = "",
        reason: str = "",
        hour_24: int | None = None,
        silent_only: bool | None = None,
        wake_screen: bool | None = None,
        badge_count: int = 1,
        speak_when_allowed: bool = False,
        bot_id: str = "system",
        bypass_focus: bool = False,
        approval_id: str = "",
        deadline_ms: int | None = None,
    ) -> dict[str, Any]:
        """分级发送主动消息：结合设备授权、免打扰、夜间静默时段与专注状态决定折叠、静默待阅还是语音提示。"""
        clean_node = str(node_id or "").strip()
        norm_cat = str(category or "proactive").strip().lower()
        allowed_cats = {"reply", "proactive", "approval", "focus", "build"}
        if norm_cat not in allowed_cats:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"不支持的主动消息分类 '{norm_cat}'，仅允许：{', '.join(sorted(allowed_cats))}",
                node_id=clean_node or None,
            )
        norm_urg = str(urgency or "normal").strip().lower()
        if norm_urg not in {"low", "normal", "high", "critical"}:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                f"不支持的主动消息紧急度 '{norm_urg}'",
                node_id=clean_node or None,
            )

        dev = self.registry.get_device(clean_node) if getattr(self, "registry", None) else None
        dev_dnd = bool(getattr(dev, "dnd_enabled", False)) if dev is not None else False
        profile = self.identity.get_profile() if getattr(self, "identity", None) else None
        dev_grant = (
            self.identity.get_device_grant(clean_node)
            if getattr(self, "identity", None) is not None and clean_node
            else None
        )
        if dev_grant is not None and not dev_grant.can_display and not dev_grant.can_speak:
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"设备 {clean_node} 已被伙伴设备授权禁止展示与播报主动消息",
                node_id=clean_node,
            )

        now_hour = int(hour_24) % 24 if hour_24 is not None else datetime.datetime.now().hour
        in_quiet_hours = bool(profile.is_quiet_hour(now_hour)) if profile is not None else False
        effective_silent = (
            bool(silent_only)
            if silent_only is not None
            else (dev_dnd or in_quiet_hours or norm_urg == "low")
        )
        if (dev_dnd or in_quiet_hours) and norm_urg != "critical":
            effective_silent = True
        if dev_grant is not None and not dev_grant.can_speak:
            effective_silent = True
        effective_wake = bool(wake_screen) if wake_screen is not None else (not effective_silent)
        if effective_silent and norm_urg != "critical":
            effective_wake = False

        notice_id = f"ntc_{uuid.uuid4().hex[:12]}"
        payload: dict[str, Any] = {
            "notice_id": notice_id,
            "job_id": str(job_id or "")[:128],
            "command_id": str(command_id or "")[:128],
            "generation": max(0, int(generation)),
            "category": norm_cat,
            "urgency": norm_urg,
            "title": sanitize_core_text(title, max_chars=128) or "通知",
            "summary": sanitize_core_text(summary, max_chars=1024),
            "silent_only": effective_silent,
            "wake_screen": effective_wake,
            "badge_count": max(0, int(badge_count)),
            "source": sanitize_core_text(source, max_chars=128),
            "reason": sanitize_core_text(reason, max_chars=256),
        }

        # 专注模式路由门控：普通主动消息在专注期内自动折叠归档不打扰；高危审批直接穿透放行
        jobs_mgr = getattr(self, "jobs", None)
        if not bypass_focus and norm_cat != "focus" and jobs_mgr is not None and clean_node:
            focus_decision = jobs_mgr.route_notice_during_focus(
                node_id=clean_node,
                notice_id=notice_id,
                title=payload["title"],
                body=payload["summary"],
                source=payload["source"] or "proactive",
                is_high_risk_approval=(norm_cat == "approval" or bool(approval_id)),
                approval_id=approval_id,
                deadline_ms=deadline_ms,
                related_job_id=payload["job_id"],
            )
            if focus_decision.action == "buffered":
                return {
                    "notice": payload,
                    "delivered_to_bus": False,
                    "buffered_by_focus": True,
                    "focus_session_id": focus_decision.session_id,
                    "buffered_count": focus_decision.buffered_count,
                    "spoken": False,
                    "quiet_suppressed": True,
                }

        display_allowed = dev_grant is None or bool(dev_grant.can_display)
        if display_allowed:
            pub_report = await self.event_bus.apublish_with_report(
                HubEvent(
                    event_type="proactive_notice",
                    node_id=clean_node,
                    bot_id=bot_id,
                    payload=payload,
                )
            )
            delivered_to_bus = (
                pub_report.clean_node_deliveries > 0 and pub_report.dropped_node_new_count == 0
            )
        else:
            delivered_to_bus = False
        spoken_result: dict[str, Any] | None = None
        speak_error: str | None = None
        if speak_when_allowed and not effective_silent and dev is not None and dev.online:
            speak_text = payload["summary"] or payload["title"]
            # 解析对目标节点具备合法白名单权限的播报智能体，避免 "system" 被白名单拦截吞错
            resolved_speak_bot: str | None = bot_id
            if not resolved_speak_bot or resolved_speak_bot == "system":
                active_node_bot = self.router.get_active_bot(clean_node)
                if active_node_bot and self.router.is_bot_allowed_for_node(
                    clean_node, active_node_bot
                ):
                    resolved_speak_bot = active_node_bot
                elif getattr(dev, "allowed_bots", None):
                    resolved_speak_bot = str(dev.allowed_bots[0])
                else:
                    resolved_speak_bot = None
            elif not self.router.is_bot_allowed_for_node(clean_node, resolved_speak_bot):
                if getattr(dev, "allowed_bots", None):
                    resolved_speak_bot = str(dev.allowed_bots[0])
                else:
                    resolved_speak_bot = None
            try:
                spoken_result = await self.mcp_speak(
                    node_id=clean_node,
                    bot_id=resolved_speak_bot,
                    text=speak_text,
                    urgency=norm_urg if norm_urg in {"low", "normal", "critical"} else "normal",
                )
            except Exception as exc:  # noqa: BLE001
                speak_error = sanitize_core_text(str(exc), max_chars=240, fallback="speak_failed")
                logger.warning(
                    "主动通知语音播报失败 (node=%s, title=%s): %s",
                    clean_node,
                    payload["title"],
                    speak_error,
                )

        spoken_mid = (
            str(spoken_result.get("message_id") or "") if isinstance(spoken_result, Mapping) else ""
        )
        out: dict[str, Any] = {
            "notice": payload,
            "delivered_to_bus": delivered_to_bus,
            "display_suppressed": not display_allowed,
            "buffered_by_focus": False,
            "spoken": spoken_result is not None and bool(spoken_result.get("delivered")),
            "spoken_message_id": spoken_mid,
            "quiet_suppressed": effective_silent,
        }
        if speak_error:
            out["speak_error"] = speak_error
        return out

    async def confirm_delivery_receipt(
        self,
        message_id: str,
        *,
        node_id: str,
        stage: DeliveryStage | str,
        played_samples: int | None = None,
        detail: str | None = None,
    ) -> dict[str, Any] | None:
        """接收南向网关或物理终端回报的下发/播放完成回执，并在播完时推进状态机归零。"""
        tracker = getattr(self, "delivery_tracker", None)
        updated = (
            tracker.transition(
                message_id,
                stage,
                node_id=node_id,
                played_samples=played_samples,
                detail=detail,
            )
            if tracker is not None
            else None
        )
        norm_stage = str(DeliveryStage(stage))
        if norm_stage in {str(DeliveryStage.PLAYED), str(DeliveryStage.CANCELLED)}:
            owner_bot = (
                str(updated["bot_id"])
                if updated is not None and updated.get("bot_id")
                else (self.router.get_active_bot(node_id) or "system")
            )
            idle_reason = (
                "device_playback_cancelled"
                if norm_stage == str(DeliveryStage.CANCELLED)
                else "device_playback_confirmed"
            )
            cur_sm = self.state_machine.get_state(node_id, owner_bot)
            if cur_sm in {
                TerminalState.SPEAKING,
                TerminalState.RESPONDING,
                TerminalState.THINKING,
            }:
                try:
                    self.state_machine.transition(
                        node_id,
                        owner_bot,
                        TerminalState.IDLE,
                        reason=idle_reason,
                        allow_same=True,
                    )
                except CoreError:
                    pass
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="agent_status",
                        node_id=node_id,
                        bot_id=owner_bot,
                        payload={
                            "state": TerminalState.IDLE.value,
                            "detail": idle_reason,
                            "message_id": message_id,
                        },
                    )
                )
        return updated

    # ------------------------------------------------------------------
    # 第三、四阶段任务出箱调度、专注到期、构建通知、跨端交接与确定性规则执行闭环
    # ------------------------------------------------------------------

    def _schedule_focus_timer(self, session: FocusSession) -> None:
        """为活跃专注会话注册后台到期定时任务（中枢独立计时，不随终端断线中断）。"""
        if self._loop is None or self._loop.is_closed():
            return
        sid = session.session_id
        with self._lock:
            old = self._focus_timer_tasks.get(sid)
            if old is not None and not old.done():
                return

        delay_s = max(0.05, (session.ends_at_ms - _now_ms()) / 1000.0)

        async def _wait_and_complete() -> None:
            try:
                await asyncio.sleep(delay_s)
                await self.complete_focus_session(sid, cancelled=False)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("专注会话 %s 到期自动完成失败: %s", sid, exc)
            finally:
                with self._lock:
                    self._focus_timer_tasks.pop(sid, None)

        task = self._loop.create_task(_wait_and_complete(), name=f"botbod-focus-{sid}")
        with self._lock:
            self._focus_timer_tasks[sid] = task

    async def _jobs_scheduler_loop(self) -> None:
        """周期巡检已到期专注会话与在线设备待发出箱命令（绝不重放 unknown_outcome）。"""
        while True:
            try:
                await asyncio.sleep(2.0)
                if getattr(self, "jobs", None) is None:
                    continue
                now = _now_ms()
                for fs in self.jobs.list_focus_sessions(status="active", limit=50):
                    if now >= fs.ends_at_ms:
                        await self.complete_focus_session(fs.session_id, cancelled=False)
                await self.flush_pending_job_outbox()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("持久任务后台调度巡检异常已隔离: %s", exc)

    async def execute_rule_matches(
        self,
        matches: Sequence[RuleTriggerMatch],
        *,
        fallback_node_id: str | None = None,
        event_hour_24: int | None = None,
    ) -> list[dict[str, Any]]:
        """执行确定性规则命中后生成的安全提醒动作，绝不静默丢弃命中结果。"""
        executed: list[dict[str, Any]] = []
        for match in matches:
            targets = list(match.target_nodes)
            if not targets:
                if fallback_node_id:
                    targets = [fallback_node_id]
                else:
                    online_devs = self.registry.list_devices(include_offline=False)
                    if online_devs:
                        targets = [online_devs[0].node_id]
            if not targets:
                continue
            text_body = match.display_text or match.speak_text or match.rule_name
            cat = "build" if match.trigger_type == "build_finished" else "proactive"
            for nid in targets:
                if not match.will_display and not match.will_speak and not match.badge_only:
                    continue
                try:
                    res = await self.send_proactive_notice(
                        node_id=nid,
                        title=match.rule_name,
                        summary=text_body,
                        category=cat,
                        urgency="high" if match.branch == "day_failure" else "normal",
                        job_id=match.job_id,
                        source=f"rule:{match.rule_id}",
                        reason=f"{match.trigger_type}:{match.branch}",
                        hour_24=event_hour_24,
                        silent_only=not match.will_speak,
                        wake_screen=match.wake_screen,
                        speak_when_allowed=match.will_speak,
                    )
                    executed.append(
                        {
                            "rule_id": match.rule_id,
                            "node_id": nid,
                            "branch": match.branch,
                            "result": res,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "规则 %s 命中动作下发至 %s 失败: %s",
                        match.rule_id,
                        nid,
                        exc,
                    )
        return executed

    async def dispatch_job_outbox_command(self, cmd: OutboxCommand) -> dict[str, Any]:
        """将单条处于 pending 的任务出箱命令真实下发至在线设备，仅成功投递后才标记 dispatched。"""
        jobs_mgr = getattr(self, "jobs", None)
        if jobs_mgr is None:
            return {"dispatched": False, "reason": "jobs_disabled"}
        if cmd.status != OutboxStatus.PENDING:
            return {"dispatched": False, "reason": f"status_{cmd.status}"}
        job = jobs_mgr.get_job(cmd.job_id)
        if job is None or job.generation != cmd.generation:
            return {"dispatched": False, "reason": "stale_generation_or_missing"}

        dev = self.registry.get_device(cmd.node_id)
        if dev is None or not dev.online:
            jobs_mgr.mark_command_deferred(cmd.command_id, reason="device_offline")
            return {"dispatched": False, "reason": "device_offline"}

        payload = dict(cmd.payload or {})
        action = str(cmd.action or "")
        if action == "enter_focus_quiet":
            title = str(payload.get("purpose") or job.purpose or "专注计时")
            focus_mins = int(payload.get("duration_sec") or 0) // 60
            summary = f"已进入专注模式（{focus_mins} 分钟），期间普通提醒自动收起"
            category = "focus"
            urgency = "low"
            silent_only = True
            wake_screen = False
            speak_when_allowed = False
            bypass_focus = True
        elif action == "focus_summary":
            title = "专注计时已结束"
            summary = str(payload.get("summary_text") or job.task_fact.summary or "专注已结束")
            category = "focus"
            urgency = "normal"
            silent_only = bool(payload.get("silent_only", False))
            wake_screen = bool(payload.get("wake_screen", True))
            speak_when_allowed = not silent_only
            bypass_focus = True
        elif action == "notify_build_result":
            proj = str(payload.get("project") or job.task_fact.project or "项目")
            bno = str(payload.get("build_number") or job.task_fact.build_number or "")
            title = str(payload.get("title") or (f"{proj} #{bno}" if bno else proj))
            summary = str(
                payload.get("text") or payload.get("summary") or job.task_fact.summary or ""
            )
            outcome = str(payload.get("outcome") or job.task_fact.status or "")
            category = "build"
            urgency = "high" if outcome in {"failed", "error"} else "low"
            silent_only = bool(payload.get("silent_only", False))
            wake_screen = bool(payload.get("wake_screen", not silent_only))
            speak_when_allowed = bool(payload.get("speak", False))
            bypass_focus = False
        else:
            title = str(payload.get("title") or job.purpose or "任务提醒")
            summary = str(
                payload.get("text") or payload.get("summary") or job.task_fact.summary or ""
            )
            category = "proactive"
            urgency = str(payload.get("urgency") or "normal")
            silent_only = bool(payload.get("silent_only", False))
            wake_screen = bool(payload.get("wake_screen", not silent_only))
            speak_when_allowed = bool(payload.get("speak", not silent_only))
            bypass_focus = False

        raw_local_hour = payload.get("local_hour")
        if raw_local_hour is None and isinstance(job.task_fact.extra, Mapping):
            raw_local_hour = job.task_fact.extra.get("local_hour")
        resolved_hour_24 = (
            int(raw_local_hour) % 24
            if isinstance(raw_local_hour, int) and not isinstance(raw_local_hour, bool)
            else None
        )

        res = await self.send_proactive_notice(
            node_id=cmd.node_id,
            title=title,
            summary=summary,
            category=category,
            urgency=urgency,
            job_id=cmd.job_id,
            command_id=cmd.command_id,
            generation=cmd.generation,
            source=job.source or "jobs",
            reason=action,
            hour_24=resolved_hour_24,
            silent_only=silent_only,
            wake_screen=wake_screen,
            speak_when_allowed=speak_when_allowed,
            bot_id=cmd.bot_id or "system",
            bypass_focus=bypass_focus,
        )
        if res.get("buffered_by_focus"):
            return {"dispatched": False, "reason": "buffered_by_focus", "notice_result": res}
        if res.get("delivered_to_bus") or res.get("spoken"):
            dispatch_ev: dict[str, Any] = {}
            notice_obj = res.get("notice")
            if isinstance(notice_obj, Mapping) and notice_obj.get("notice_id"):
                dispatch_ev["notice_id"] = str(notice_obj["notice_id"])
            spoken_mid = str(res.get("spoken_message_id") or "").strip()
            if spoken_mid:
                dispatch_ev["message_id"] = spoken_mid
            tr = jobs_mgr.mark_command_dispatched(cmd.command_id, evidence=dispatch_ev)
            return {
                "dispatched": bool(tr.accepted),
                "reason": tr.reason,
                "notice_result": res,
            }
        jobs_mgr.mark_command_deferred(cmd.command_id, reason="no_active_subscriber")
        return {
            "dispatched": False,
            "reason": "no_active_subscriber",
            "notice_result": res,
        }

    async def flush_pending_job_outbox(self, *, node_id: str | None = None) -> list[dict[str, Any]]:
        """轮询并尝试真实投递待发出箱命令（离线或无订阅者维持 pending 绝不伪造已发）。"""
        jobs_mgr = getattr(self, "jobs", None)
        if jobs_mgr is None:
            return []
        pending = jobs_mgr.list_pending_outbox(node_id=node_id)
        results: list[dict[str, Any]] = []
        for cmd in pending:
            r = await self.dispatch_job_outbox_command(cmd)
            results.append({"command_id": cmd.command_id, "job_id": cmd.job_id, **r})
        return results

    async def start_focus_session(
        self,
        *,
        node_id: str,
        duration_sec: int,
        purpose: str | None = None,
        bot_id: str = "",
    ) -> tuple[FocusSession, Any, OutboxCommand, dict[str, Any]]:
        """启动专注计时会话：持久化落库、尝试真实下发安静指令并注册中枢到期定时任务。"""
        focus, job, cmd = self.jobs.start_focus_session(
            node_id=node_id,
            duration_sec=duration_sec,
            purpose=purpose,
            bot_id=bot_id,
        )
        self._schedule_focus_timer(focus)
        dispatch_res = await self.dispatch_job_outbox_command(cmd)
        latest_job = self.jobs.get_job(job.job_id) or job
        latest_cmd = self.jobs.get_command(cmd.command_id) or cmd
        return focus, latest_job, latest_cmd, dispatch_res

    async def complete_focus_session(
        self,
        session_id: str,
        *,
        cancelled: bool = False,
    ) -> tuple[Any, dict[str, Any] | None, list[dict[str, Any]]]:
        """结束专注会话：落库汇总、真实投递汇总通知，并触发 timer_finished 确定性规则评估。"""
        with self._lock:
            task = self._focus_timer_tasks.pop(session_id, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

        res = self.jobs.complete_focus_session(session_id, cancelled=cancelled)
        dispatch_res: dict[str, Any] | None = None
        if res.command is not None and not res.already_finished:
            dispatch_res = await self.dispatch_job_outbox_command(res.command)

        rule_execs: list[dict[str, Any]] = []
        if not res.already_finished and not cancelled and getattr(self, "rules", None) is not None:
            matches = self.rules.evaluate_event(
                "timer_finished",
                f"focus:{res.session.session_id}",
                {
                    "timer_id": res.session.session_id,
                    "label": res.session.purpose or "专注计时",
                    "timer_name": res.session.purpose or "专注计时",
                    "session_id": res.session.session_id,
                    "duration_sec": res.session.duration_sec,
                    "status": "finished",
                },
            )
            if matches:
                rule_execs = await self.execute_rule_matches(
                    matches, fallback_node_id=res.session.node_id
                )
        return res, dispatch_res, rule_execs

    async def ingest_build_event_and_notify(
        self,
        *,
        source: str,
        source_event_id: str,
        project: str,
        build_number: str,
        outcome: str,
        error_reason: str | None = None,
        raw_ref: str = "",
        target_node_id: str | None = None,
        watch_job_id: str | None = None,
        local_hour: int | None = None,
        device_dnd: bool = False,
        raw_body: bytes | str | None = None,
        signature: str | None = None,
        webhook_secret: str | None = None,
    ) -> dict[str, Any]:
        """统一摄入构建结果事件：落库、真实投递待发通知（含白天失败正文朗读）并执行命中规则。"""
        res = self.jobs.ingest_build_event(
            source=source,
            source_event_id=source_event_id,
            project=project,
            build_number=build_number,
            outcome=outcome,
            error_reason=error_reason,
            raw_ref=raw_ref,
            target_node_id=target_node_id,
            watch_job_id=watch_job_id,
            local_hour=local_hour,
            device_dnd=device_dnd,
            raw_body=raw_body,
            signature=signature,
            webhook_secret=webhook_secret,
        )
        dispatch_res: dict[str, Any] | None = None
        if res.command is not None and not res.deduplicated:
            dispatch_res = await self.dispatch_job_outbox_command(res.command)

        rule_status = (
            "failed"
            if res.job.task_fact.status == "failed"
            else ("cancelled" if res.job.task_fact.status == "cancelled" else "passed")
        )
        rule_matches = self.rules.evaluate_event(
            "build_finished",
            source_event_id,
            {
                "project": project,
                "build_id": build_number,
                "build_number": build_number,
                "outcome": res.job.task_fact.status,
                "status": rule_status,
                "error_reason": error_reason or "",
            },
            event_hour_24=local_hour,
        )
        rule_execs = (
            await self.execute_rule_matches(
                rule_matches,
                fallback_node_id=res.job.target_node_id,
                event_hour_24=local_hour,
            )
            if rule_matches
            else []
        )
        refreshed_job = self.jobs.get_job(res.job.job_id) or res.job
        ingest_dict = res.to_dict()
        ingest_dict["job"] = refreshed_job.to_dict()
        if res.command is not None:
            latest_cmd = self.jobs.get_command(res.command.command_id)
            if latest_cmd is not None:
                ingest_dict["command"] = latest_cmd.to_dict()
        return {
            "ingest": ingest_dict,
            "dispatch": dispatch_res,
            "rule_matches": [m.to_dict() for m in rule_matches],
            "rule_executions": rule_execs,
        }

    async def handoff_job(
        self,
        job_id: str,
        *,
        new_node_id: str,
        new_deadline_ms: int | None = None,
    ) -> dict[str, Any]:
        """跨端交接任务：若原端正在播报/执行中，先主动停原端声音与递增代次，严禁双端齐鸣。"""
        existing = self.jobs.get_job(job_id)
        origin_stop_sent = False
        if (
            existing is not None
            and existing.target_node_id
            and existing.target_node_id != new_node_id
        ):
            old_node = existing.target_node_id
            if existing.status in {
                JobStatus.ACCEPTED,
                JobStatus.DISPATCHED,
                JobStatus.DEVICE_RECEIVED,
                JobStatus.RUNNING,
                JobStatus.CANCELLING,
            }:
                new_gen = self.playout_clock.invalidate_node(old_node, stopped_by_user=True)
                await self._interrupt_node_tts_streams(old_node)
                tier = self.buffer_advisor.get_tier(old_node)
                await self.push_audio_buffer_config(
                    old_node,
                    prebuf_ms=tier.prebuf_ms,
                    rebuf_ms=tier.rebuf_ms,
                    short_eos_immediate=tier.short_eos_immediate,
                    reason="handoff_stop_origin",
                    generation=new_gen,
                )
                origin_stop_sent = True

        res = self.jobs.handoff_job(
            job_id,
            new_node_id=new_node_id,
            new_deadline_ms=new_deadline_ms,
        )
        if res.accepted and existing is not None and existing.approval_id:
            await self.event_bus.apublish(
                HubEvent(
                    event_type="approval_revoked",
                    node_id=existing.target_node_id,
                    payload={
                        "approval_id": existing.approval_id,
                        "decision": "cancelled",
                        "revoked": True,
                        "reason": "handoff_reconfirm_required",
                    },
                )
            )
        out = res.to_dict()
        out["origin_stop_requested"] = origin_stop_sent
        return out

    @staticmethod
    def _resolve_sensor_probe_timeout_s(config: HubConfig) -> float:
        """解析传感器实时探测超时秒数，支持 extra_sections['mcp'] 覆盖。"""
        raw_base = getattr(config, "sensor_probe_timeout_s", 0.35)
        if isinstance(raw_base, bool):
            raise ConfigError("sensor_probe_timeout_s 不接受布尔值")
        try:
            timeout_s = float(raw_base)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ConfigError(f"sensor_probe_timeout_s 必须为浮点数: {raw_base!r}") from exc
        if not math.isfinite(timeout_s) or timeout_s <= 0.0:
            raise ConfigError(f"sensor_probe_timeout_s 必须为大于 0 的有限浮点数: {raw_base!r}")

        extra_sections = getattr(config, "extra_sections", None)
        if isinstance(extra_sections, Mapping):
            mcp_sec = extra_sections.get("mcp")
            if isinstance(mcp_sec, Mapping) and "sensor_probe_timeout_s" in mcp_sec:
                override_raw = mcp_sec["sensor_probe_timeout_s"]
                if override_raw is not None:
                    if isinstance(override_raw, bool):
                        raise ConfigError("extra_sections.mcp.sensor_probe_timeout_s 不接受布尔值")
                    try:
                        override_val = float(override_raw)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ConfigError(
                            "extra_sections.mcp.sensor_probe_timeout_s 必须为浮点数: "
                            f"{override_raw!r}"
                        ) from exc
                    if not math.isfinite(override_val) or override_val <= 0.0:
                        raise ConfigError(
                            "extra_sections.mcp.sensor_probe_timeout_s 必须为大于 0 的有限浮点数: "
                            f"{override_raw!r}"
                        )
                    timeout_s = override_val
        return timeout_s

    def _resolve_media_item(self, item: Any) -> bytes:
        """向受控北向适配器提供的仅按 SHA-256 索引提取受控暂存字节的解析器。"""
        if isinstance(item, Mapping):
            raw_kind = item.get("kind")
            raw_mime = item.get("mime_type")
        else:
            raw_kind = getattr(item, "kind", None)
            raw_mime = getattr(item, "mime_type", None)

        norm_kind = (
            raw_kind.value
            if isinstance(raw_kind, MediaKind)
            else str(raw_kind or "").strip().lower()
        )
        norm_mime = str(raw_mime or "").split(";", 1)[0].strip().lower()
        max_bytes = (
            MAX_STAGED_TEXT_BYTES
            if norm_kind == MediaKind.FILE.value and norm_mime == "text/plain"
            else MAX_STAGED_IMAGE_BYTES
        )
        return self.media.resolve_staged_media(item, max_bytes=max_bytes)

    def _track_tts_stream(
        self,
        node_id: str | None,
        message_id: str | None,
        session_id: str | None,
        turn_id: str | None,
    ) -> None:
        if not node_id or not message_id:
            return
        mid = str(message_id).strip()
        if not mid:
            return
        with self._lock:
            node_map = self._active_tts_streams.setdefault(node_id, {})
            node_map[mid] = (session_id, turn_id)

    def _untrack_tts_streams(self, node_id: str, message_ids: Iterable[str]) -> None:
        with self._lock:
            node_map = self._active_tts_streams.get(node_id)
            if not node_map:
                return
            for mid in message_ids:
                node_map.pop(mid, None)
            if not node_map:
                self._active_tts_streams.pop(node_id, None)

    async def _interrupt_node_tts_streams(self, node_id: str) -> int:
        with self._lock:
            tracked_mids = list(self._active_tts_streams.pop(node_id, {}).keys())
            session_candidates = {
                sess
                for (nid, _tid), (_bid, _task_id, sess) in self._turn_to_task.items()
                if nid == node_id and sess
            }

        interrupted = 0
        for mid in tracked_mids:
            interrupted += await self.media.interrupt_playback(message_id=mid)
        for sid in session_candidates:
            interrupted += await self.media.interrupt_playback(session_id=sid)
        return interrupted

    async def _interrupt_turn_tts_streams(
        self,
        node_id: str,
        session_id: str | None,
        turn_id: str | None,
    ) -> int:
        interrupted = await self.media.interrupt_playback(
            session_id=session_id,
            turn_id=turn_id,
        )

        with self._lock:
            node_map = dict(self._active_tts_streams.get(node_id, {}))

        candidate_mids: list[str] = []
        for mid, (entry_sess, entry_turn) in node_map.items():
            if turn_id is not None and entry_turn == turn_id:
                candidate_mids.append(mid)
            elif entry_turn is None and (
                session_id is None or entry_sess is None or entry_sess == session_id
            ):
                candidate_mids.append(mid)

        # 兜底覆盖未经过 HubCore 登记、直接写入 TtsStreamStore 且省略 turn_id=None 的同会话流
        if session_id is not None:
            raw_entries = getattr(self.media.tts_store, "_entries", None)
            if isinstance(raw_entries, dict):
                for mid, entry in list(raw_entries.items()):
                    if (
                        getattr(entry, "session_id", None) == session_id
                        and getattr(entry, "turn_id", None) is None
                        and mid not in candidate_mids
                    ):
                        candidate_mids.append(mid)

        untrack_ids: list[str] = []
        for mid in candidate_mids:
            cnt = await self.media.interrupt_playback(message_id=mid)
            interrupted += cnt
            untrack_ids.append(mid)

        if turn_id is not None:
            for mid, (_entry_sess, entry_turn) in node_map.items():
                if entry_turn == turn_id and mid not in untrack_ids:
                    untrack_ids.append(mid)

        if untrack_ids:
            self._untrack_tts_streams(node_id, untrack_ids)
        return interrupted

    def _cancel_node_pending_invokes_in_loop(self, node_id: str, reason: str) -> None:
        del reason
        with self._lock:
            matched = [
                (inv_id, fut)
                for inv_id, (owner_node, fut) in self._pending_invokes.items()
                if owner_node == node_id
            ]
        for inv_id, fut in matched:
            if not fut.done():
                fut.set_exception(
                    CoreError(
                        CoreErrorCode.DEVICE_OFFLINE,
                        f"设备 {node_id} 已离线，取消挂起控制调用 {inv_id}",
                        node_id=node_id,
                    )
                )

    # ------------------------------------------------------------------
    # 生命周期与同步断线桥接
    # ------------------------------------------------------------------

    def _notify_offline_closed_approvals(
        self,
        node_id: str,
        pending_pairs: list[tuple[str, str | None]],
    ) -> None:
        """对设备离线时被强制闭锁的全部挂起审批（含门控与适配器发起）统一触发脱敏终态通知。"""
        if not pending_pairs:
            return
        seen: set[str] = set()
        for approval_id, bot_id in pending_pairs:
            if not approval_id or approval_id in seen:
                continue
            seen.add(approval_id)
            interaction_id: str | None = None
            if self.approval_gate is not None:
                gate_res = self.approval_gate.get_result(approval_id)
                if gate_res is not None:
                    interaction_id = gate_res.interaction_id
            resolved_bot = bot_id
            if not resolved_bot:
                with self._lock:
                    origin = self._approval_origins.get(approval_id)
                if origin is not None:
                    resolved_bot = origin[1]
            self._notify_approval_resolved(
                approval_id=approval_id,
                interaction_id=interaction_id,
                node_id=node_id,
                bot_id=resolved_bot,
                decision="cancelled",
                source="timeout_fail_closed",
                decided_at_ms=_now_ms(),
            )

    def _handle_registry_offline_sync(self, node_id: str, reason: str) -> None:
        """DeviceRegistry.set_offline/unregister 的同步锁外回调：立即闭锁审批并调度异步清理。"""
        if reason == "console_unpaired":
            self.router.set_authoritative_node_binding(node_id, None)
        offline_pending: list[tuple[str, str | None]] = list(
            self.state_machine.list_pending_approvals_for_node(node_id)
        )
        if self.approval_gate is not None:
            try:
                closed_ids = self.approval_gate.fail_close_node(node_id, reason=reason)
                for aid in closed_ids:
                    offline_pending.append((aid, None))
            except Exception as exc:  # noqa: BLE001
                logger.warning("节点 %s 离线故障闭锁审批异常: %s", node_id, exc)

        records = self.state_machine.mark_offline(node_id, reason=reason)
        if getattr(self, "playout_clock", None) is not None:
            with contextlib.suppress(Exception):
                self.playout_clock.invalidate_node(node_id)
        if getattr(self, "jobs", None) is not None:
            with contextlib.suppress(Exception):
                self.jobs.mark_node_disconnected(node_id)
        self._notify_offline_closed_approvals(node_id, offline_pending)
        for rec in records:
            self.event_bus.publish(
                HubEvent(
                    event_type="agent_status",
                    node_id=node_id,
                    bot_id=rec.bot_id,
                    payload={"state": TerminalState.OFFLINE.value, "detail": reason},
                )
            )

        # 仅取消归属于该离线节点的挂起 device.invoke，绝不波及其他在线设备
        with self._lock:
            pending_items = [
                (inv_id, fut)
                for inv_id, (owner_node, fut) in self._pending_invokes.items()
                if owner_node == node_id
            ]

        def _schedule_async_cleanup() -> None:
            for inv_id, fut in pending_items:
                if not fut.done():
                    fut.set_exception(
                        CoreError(
                            CoreErrorCode.DEVICE_OFFLINE,
                            f"设备 {node_id} 已离线，取消挂起控制调用 {inv_id}",
                            node_id=node_id,
                        )
                    )
            try:
                asyncio.create_task(self._interrupt_node_tts_streams(node_id))
            except Exception:  # noqa: BLE001
                pass

        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _schedule_async_cleanup()
            else:
                loop.call_soon_threadsafe(_schedule_async_cleanup)

    async def startup(self) -> None:
        """幂等启动中枢核心：加载插件并桥接全部适配器事件总线。"""
        self._loop = asyncio.get_running_loop()
        if self._started:
            return
        self.router.load_all()
        await self.router.subscribe_all_events(self._on_adapter_outbound_event)
        if getattr(self, "jobs", None) is not None:
            with contextlib.suppress(Exception):
                recovery = self.jobs.recover_after_restart(auto_complete_due_focus=False)
                self._last_job_recovery = recovery
                for due_fs in recovery.due_focus_sessions:
                    await self.complete_focus_session(due_fs.session_id)
                for active_fs in recovery.active_focus_sessions:
                    self._schedule_focus_timer(active_fs)
                if recovery.pending_outbox_commands:
                    await self.flush_pending_job_outbox()
        if self._jobs_scheduler_task is None or self._jobs_scheduler_task.done():
            self._jobs_scheduler_task = asyncio.create_task(
                self._jobs_scheduler_loop(),
                name="botbod-jobs-scheduler",
            )
        if self._wardrobe_auto_task is None or self._wardrobe_auto_task.done():
            self._wardrobe_auto_task = asyncio.create_task(
                self._wardrobe_auto_scheduler_loop(),
                name="botbod-wardrobe-auto-scheduler",
            )
        self._started = True

    async def shutdown(self) -> None:
        """幂等关闭中枢核心：闭锁活跃审批、取消挂起调用并释放适配器与媒体连接池。"""
        if self.approval_gate is not None:
            for aid in list(self.approval_gate.get_pending_ids()):
                # 按节点维度批量触发故障闭锁
                owner = self.state_machine.get_approval_owner(aid)
                if owner is not None:
                    self.approval_gate.fail_close_node(owner[0], reason="hub_shutdown")

        with self._lock:
            tts_nodes = list(self._active_tts_streams.keys())
            for _owner_node, fut in self._pending_invokes.values():
                if not fut.done():
                    fut.cancel()
            self._pending_invokes.clear()
            bg_tasks = list(self._background_tasks)
            self._background_tasks.clear()
            clock_tasks: list[asyncio.Task[Any]] = []
            for node_clocks in self._hosted_clocks.values():
                for entry in node_clocks.values():
                    t = entry.get("task")
                    if isinstance(t, asyncio.Task):
                        clock_tasks.append(t)
            self._hosted_clocks.clear()
            self._interactive_cards.clear()

        for task in [*bg_tasks, *clock_tasks]:
            if not task.done():
                task.cancel()
        for task in [*bg_tasks, *clock_tasks]:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        for nid in tts_nodes:
            await self._interrupt_node_tts_streams(nid)

        if self._jobs_scheduler_task is not None and not self._jobs_scheduler_task.done():
            self._jobs_scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._jobs_scheduler_task
        self._jobs_scheduler_task = None
        with self._lock:
            focus_tasks = list(self._focus_timer_tasks.values())
            self._focus_timer_tasks.clear()
        for ft in focus_tasks:
            if not ft.done():
                ft.cancel()
        for ft in focus_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ft

        if self._wardrobe_auto_task is not None and not self._wardrobe_auto_task.done():
            self._wardrobe_auto_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._wardrobe_auto_task
        self._wardrobe_auto_task = None
        with contextlib.suppress(Exception):
            await self.wardrobe_studio.shutdown()

        if self.mcp_events is not None and callable(getattr(self.mcp_events, "aclose", None)):
            with contextlib.suppress(Exception):
                await self.mcp_events.aclose()

        await self.router.close_all()
        await self.edge_bridge.close_all()
        await self.media.aclose()
        self.event_bus.close_all()
        self.memory.close()
        if getattr(self, "unified_storage", None) is not None:
            with contextlib.suppress(Exception):
                self.unified_storage.close()
        self._started = False

    def _require_online_device(self, node_id: str) -> DeviceRecord:
        rec = self.registry.get_device(node_id)
        if rec is None or rec.unregistered:
            raise CoreError(
                CoreErrorCode.DEVICE_NOT_REGISTERED,
                f"设备 {node_id} 尚未注册",
                node_id=node_id,
            )
        if not rec.online:
            raise CoreError(
                CoreErrorCode.DEVICE_OFFLINE,
                f"设备 {node_id} 当前离线",
                node_id=node_id,
            )
        if self.state_machine.get_state(node_id) == TerminalState.OFFLINE:
            self.state_machine.mark_online(node_id, active_bot_id=rec.active_bot_id)
        return rec

    # ------------------------------------------------------------------
    # 适配器出站事件 -> 状态机与会话记忆桥接
    # ------------------------------------------------------------------

    def _resolve_proactive_target_nodes(self, bot_id: str) -> list[str]:
        """为无事先出站回合的主动入站推流筛选当前在线且激活 Bot 匹配的设备节点。"""
        try:
            online_devices = self.registry.list_devices(include_offline=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("查询主动入站路由目标节点失败: %s", exc)
            return []
        matched: list[str] = []
        seen: set[str] = set()
        for dev in online_devices:
            nid = dev.node_id
            if nid in seen:
                continue
            try:
                active_bot = self.router.get_active_bot(nid)
            except Exception:  # noqa: BLE001
                active_bot = None
            if active_bot == bot_id:
                seen.add(nid)
                matched.append(nid)
        return matched

    async def _execute_adapter_device_invoke(
        self,
        *,
        bot_id: str,
        node_id: str | None,
        task_id: str | None,
        invoke_id: str,
        command: str,
        params: dict[str, Any],
    ) -> None:
        """对适配器发出的 device_invoke 执行策略与审计校验，执行真实读取并回填适配器。"""
        with self._lock:
            user_req = self._task_to_user_request.get(task_id or "") if task_id else None
        raw_user_req = params.get("user_request")
        effective_user_req = (
            str(raw_user_req)
            if isinstance(raw_user_req, str) and raw_user_req.strip()
            else user_req
        )

        result_payload: dict[str, Any]
        try:
            if command == "botbod_list_devices":
                result_payload = await self.mcp_list_devices(
                    include_offline=bool(params.get("include_offline", False)),
                    include_guide=bool(params.get("include_guide", False)),
                    bot_id=bot_id,
                    user_request=effective_user_req,
                )
            elif command == "botbod_speak":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                result_payload = await self.mcp_speak(
                    node_id=target_node,
                    bot_id=bot_id,
                    text=str(params.get("text") or ""),
                    urgency=str(params.get("urgency") or "normal"),
                    volume_pct=int(params.get("volume_pct", 70)),
                    voice_id=(
                        str(params["voice_id"])
                        if isinstance(params.get("voice_id"), str) and params["voice_id"]
                        else None
                    ),
                    emotion=(
                        str(params["emotion"])
                        if isinstance(params.get("emotion"), str) and params["emotion"].strip()
                        else None
                    ),
                    gesture=(
                        str(params["gesture"])
                        if isinstance(params.get("gesture"), str) and params["gesture"].strip()
                        else None
                    ),
                    user_request=effective_user_req,
                )
            elif command == "botbod_show_card":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                raw_actions = params.get("actions")
                actions = (
                    raw_actions
                    if isinstance(raw_actions, Sequence)
                    and not isinstance(raw_actions, (str, bytes))
                    else None
                )
                raw_structured = params.get("structured_data")
                structured_data = raw_structured if isinstance(raw_structured, Mapping) else None
                raw_duration = params.get("duration_ms")
                duration_ms = (
                    int(raw_duration)
                    if isinstance(raw_duration, int) and not isinstance(raw_duration, bool)
                    else None
                )
                result_payload = await self.mcp_show_card(
                    node_id=target_node,
                    bot_id=bot_id,
                    title=str(
                        params.get("title")
                        or t(
                            "device.fallback.notice_title",
                            lang=self.get_node_lang(target_node),
                        )
                    ),
                    body=str(params.get("body") or " "),
                    urgency=str(params.get("urgency") or "normal"),
                    ttl_seconds=int(params.get("ttl_seconds", 120)),
                    actions=actions,
                    template=(
                        str(params["template"])
                        if isinstance(params.get("template"), str) and params["template"].strip()
                        else None
                    ),
                    structured_data=structured_data,
                    label=(
                        str(params["label"])
                        if isinstance(params.get("label"), str) and params["label"].strip()
                        else None
                    ),
                    duration_ms=duration_ms,
                    user_request=effective_user_req,
                )
            elif command == "botbod_show_image":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                raw_dur = params.get("duration_ms", 8000)
                dur_ms = (
                    int(raw_dur)
                    if isinstance(raw_dur, int) and not isinstance(raw_dur, bool)
                    else 8000
                )
                result_payload = await self.mcp_show_image(
                    node_id=target_node,
                    bot_id=bot_id,
                    data_b64=(
                        str(params["data_b64"])
                        if isinstance(params.get("data_b64"), str) and params["data_b64"]
                        else None
                    ),
                    url=(
                        str(params["url"])
                        if isinstance(params.get("url"), str) and params["url"]
                        else None
                    ),
                    mime_type=(
                        str(params["mime_type"])
                        if isinstance(params.get("mime_type"), str) and params["mime_type"]
                        else None
                    ),
                    duration_ms=dur_ms,
                    urgency=str(params.get("urgency") or "normal"),
                    user_request=effective_user_req,
                )
            elif command == "botbod_clear_display":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                result_payload = await self.mcp_clear_display(
                    node_id=target_node,
                    bot_id=bot_id,
                    mode=(
                        str(params["mode"])
                        if isinstance(params.get("mode"), str) and params["mode"].strip()
                        else None
                    ),
                    user_request=effective_user_req,
                )
            elif command == "botbod_clock_control":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                result_payload = await self.mcp_clock_control(
                    node_id=target_node,
                    bot_id=bot_id,
                    action=str(params.get("action") or ""),
                    seconds=params.get("seconds"),
                    hour=params.get("hour"),
                    minute=params.get("minute"),
                    label=str(params.get("label") or ""),
                    user_request=effective_user_req,
                )
            elif command == "botbod_capture_snapshot":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                result_payload = await self.mcp_capture_snapshot(
                    node_id=target_node,
                    bot_id=bot_id,
                    resolution=str(params.get("resolution") or "640x480"),
                    reason=str(params.get("reason") or ""),
                    user_request=effective_user_req,
                )
            elif command == "botbod_read_sensors":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                raw_sensors = params.get("sensor_names")
                requested_list = (
                    list(raw_sensors)
                    if isinstance(raw_sensors, Sequence)
                    and not isinstance(raw_sensors, (str, bytes))
                    else None
                )
                policy_state = self.registry.get_policy_state(target_node) if target_node else None
                decision = self.policy.evaluate_or_raise(
                    PolicyContext(
                        command="botbod_read_sensors",
                        node_id=target_node,
                        bot_id=bot_id,
                        params=(
                            {"sensor_names": requested_list} if requested_list is not None else {}
                        ),
                        device=policy_state,
                        user_request=effective_user_req,
                    )
                )
                assert target_node is not None
                default_sensors = list(policy_state.sensors if policy_state else ())
                try:
                    live_payload = await self._dispatch_device_invoke(
                        node_id=target_node,
                        bot_id=bot_id,
                        command="sensors.read",
                        params={"sensor_names": requested_list or default_sensors},
                        timeout_s=self._sensor_probe_timeout_s,
                    )
                    live_payload.setdefault("node_id", target_node)
                    live_payload["audit_entry_hash"] = decision.audit_entry_hash or ("0" * 64)
                    from botbod_hub.mcp_server.tools import normalize_sensor_readings_payload

                    normalized = normalize_sensor_readings_payload(
                        live_payload,
                        node_id=target_node,
                        sensor_names=requested_list,
                    )
                    result_payload = {"ok": True, **normalized}
                except CoreError as invoke_exc:
                    if invoke_exc.code != CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
                        raise
                    rec = self.registry.get_device(target_node)
                    if (
                        rec is not None
                        and rec.online
                        and not rec.unregistered
                        and (rec.capabilities.sensors or rec.sensors)
                    ):
                        result_payload = {
                            "ok": True,
                            "node_id": rec.node_id,
                            "online": rec.online,
                            "battery_pct": rec.battery_pct,
                            "battery_mv": rec.battery_mv,
                            "charging": rec.charging,
                            "usb_present": rec.usb_present,
                            "battery_present": rec.battery_present,
                            "sensors": list(rec.sensors),
                            "sensors_supported": bool(rec.capabilities.sensors),
                            "last_seen_at_ms": rec.last_seen_at_ms,
                            "source": "device_registry_telemetry",
                            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
                        }
                    else:
                        raise
            elif command == "botbod_set_wardrobe":
                raw_node = params.get("node_id")
                target_node = (
                    str(raw_node).strip()
                    if isinstance(raw_node, str) and raw_node.strip()
                    else node_id
                )
                result_payload = await self.mcp_set_wardrobe(
                    node_id=target_node,
                    bot_id=bot_id,
                    outfit_id=params.get("outfit_id"),
                    custom_prompt=params.get("custom_prompt"),
                    effect=params.get("effect"),
                    auto_enabled=params.get("auto_enabled"),
                    clear_all=bool(params.get("clear_all", False)),
                    user_request=effective_user_req,
                )
            else:
                return
        except SecurityPolicyError as exc:
            result_payload = {
                "ok": False,
                "code": str(exc.mcp_code),
                "internal_code": str(exc.internal_code),
                "error": exc.message,
                "audit_entry_hash": exc.audit_entry_hash,
            }
        except CoreError as exc:
            result_payload = {
                "ok": False,
                "code": str(exc.code),
                "error": exc.message,
            }
        except Exception as exc:  # noqa: BLE001
            result_payload = {
                "ok": False,
                "code": "INTERNAL_ERROR",
                "error": sanitize_core_text(
                    str(exc), max_chars=256, fallback="tool execution failed"
                ),
            }

        try:
            proxy = self.router.get_proxy(bot_id)
            await proxy.resolve_device_invoke(
                invoke_id,
                json.dumps(result_payload, ensure_ascii=False),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "向适配器 %s 回填工具调用 %s 结果失败: %s",
                bot_id,
                invoke_id,
                exc,
            )

    def _schedule_adapter_device_invoke(
        self,
        *,
        bot_id: str,
        node_id: str | None,
        task_id: str | None,
        hub_ev: HubEvent,
    ) -> bool:
        payload = hub_ev.payload or {}
        invoke_id = str(payload.get("invoke_id") or "").strip()
        command = str(payload.get("command") or "").strip()
        if not invoke_id or command not in _ADAPTER_BRIDGED_MCP_TOOLS:
            return False
        try:
            proxy = self.router.get_proxy(bot_id)
        except CoreError:
            return False
        if not callable(getattr(proxy.adapter, "resolve_device_invoke", None)):
            return False
        raw_params = payload.get("params")
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        task = asyncio.create_task(
            self._execute_adapter_device_invoke(
                bot_id=bot_id,
                node_id=node_id,
                task_id=task_id,
                invoke_id=invoke_id,
                command=command,
                params=params,
            ),
            name=f"hub-adapter-tool-{invoke_id}",
        )
        with self._lock:
            self._background_tasks.add(task)
        task.add_done_callback(lambda done: self._background_tasks.discard(done))
        return True

    async def _on_adapter_outbound_event(self, event: OutboundEvent) -> None:
        node_id = event.node_id
        turn_id: str | None = None
        if event.task_id:
            with self._lock:
                ctx_info = self._task_to_context.get(event.task_id)
            if ctx_info is not None:
                mapped_node, _, mapped_turn, _ = ctx_info
                node_id = node_id or mapped_node
                turn_id = mapped_turn

        if node_id is None and event.event_type in _PROACTIVE_INBOUND_EVENT_TYPES:
            with self._lock:
                pending_regs = [f for f in self._inflight_registrations if not f.done()]
            if pending_regs:
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(
                        asyncio.gather(*pending_regs, return_exceptions=True),
                        timeout=1.0,
                    )
                await asyncio.sleep(0)
            proactive_nodes = self._resolve_proactive_target_nodes(event.bot_id)
            if proactive_nodes:
                for idx, target_node in enumerate(proactive_nodes):
                    await self._process_single_outbound_event(
                        event,
                        node_id=target_node,
                        turn_id=turn_id,
                        dispatch_adapter_tool=(idx == 0),
                    )
                return

        await self._process_single_outbound_event(
            event,
            node_id=node_id,
            turn_id=turn_id,
            dispatch_adapter_tool=True,
        )

    async def _process_single_outbound_event(
        self,
        event: OutboundEvent,
        *,
        node_id: str | None,
        turn_id: str | None,
        dispatch_adapter_tool: bool,
    ) -> None:
        hub_ev = HubEvent.from_adapter_event(
            event,
            default_bot_id=event.bot_id,
            default_node_id=node_id,
            default_turn_id=turn_id,
        )

        bot_id = event.bot_id
        # 若该设备对发起 Bot 已被撤权，丢弃在途迟到出站回复，防止撤权后继续发声或弹卡
        router_obj = getattr(self, "router", None)
        if (
            node_id
            and bot_id
            and router_obj is not None
            and callable(getattr(router_obj, "is_bot_allowed_for_node", None))
            and not router_obj.is_bot_allowed_for_node(node_id, bot_id)
        ):
            reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
            with self._lock:
                self._turn_had_tts.pop(reply_key, None)
                self._turn_reply_text_buf.pop(reply_key, None)
                self._turn_stream_tts_buf.pop(reply_key, None)
                self._turn_stream_tts_emitted.pop(reply_key, None)
            logger.warning(
                "已拦截被撤权路由 (%s <- %s) 的迟到出站事件 %s",
                node_id,
                bot_id,
                event.event_type,
            )
            return

        if node_id and turn_id and self._is_turn_cancelled_any(node_id, bot_id, turn_id):
            # 无论事件类型为何，已取消回合仅允许静默清理缓冲，严禁补读摘要或重推音频
            if event.event_type in {"task_done", "task_error"}:
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                with self._lock:
                    self._turn_had_tts.pop(reply_key, None)
                    self._turn_reply_text_buf.pop(reply_key, None)
                    self._turn_stream_tts_buf.pop(reply_key, None)
                    self._turn_stream_tts_emitted.pop(reply_key, None)
                    turn_to_task = getattr(self, "_turn_to_task", None)
                    if isinstance(turn_to_task, dict):
                        turn_to_task.pop((node_id, turn_id), None)
                    task_to_ctx = getattr(self, "_task_to_context", None)
                    if isinstance(task_to_ctx, dict) and event.task_id:
                        task_to_ctx.pop(event.task_id, None)
            return

        if node_id and self.state_machine.get_state(node_id) != TerminalState.OFFLINE:
            if event.event_type == "agent_status":
                try:
                    target = normalize_terminal_state(str(hub_ev.payload.get("state", "")))
                    if target != TerminalState.OFFLINE:
                        self.state_machine.transition(
                            node_id,
                            bot_id,
                            target,
                            reason=str(hub_ev.payload.get("detail") or "adapter_status"),
                            turn_id=turn_id,
                            task_id=event.task_id,
                            allow_same=True,
                        )
                except CoreError:
                    pass
            elif event.event_type == "text_delta":
                tracer_td = getattr(self, "voice_tracer", None)
                if (
                    tracer_td is not None
                    and turn_id
                    and str(hub_ev.payload.get("text") or "").strip()
                ):
                    tracer_td.mark_stage(
                        turn_id,
                        "first_token",
                        node_id=node_id,
                        bot_id=bot_id,
                    )
                cur_st = self.state_machine.get_state(node_id, bot_id)
                if cur_st in {TerminalState.LISTENING, TerminalState.THINKING}:
                    try:
                        self.state_machine.transition(
                            node_id,
                            bot_id,
                            TerminalState.RESPONDING,
                            reason="adapter_text_delta",
                            turn_id=turn_id,
                            task_id=event.task_id,
                            allow_same=True,
                        )
                    except CoreError:
                        pass
                delta_text = str(hub_ev.payload.get("text") or "")
                is_final_delta = hub_ev.payload.get("final") is True
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                ready_sentences: list[str] = []
                if delta_text and self.media.config.auto_tts_on_bot_reply:
                    with self._lock:
                        had_adapter_tts = self._turn_had_tts.get(reply_key, False)
                        if not is_final_delta:
                            buf = self._turn_reply_text_buf.setdefault(reply_key, [])
                            buf.append(delta_text)
                            self._turn_reply_text_buf.move_to_end(reply_key)
                            while len(self._turn_reply_text_buf) > 512:
                                self._turn_reply_text_buf.popitem(last=False)
                            if (
                                not had_adapter_tts
                                and hub_ev.payload.get("suppress_auto_tts") is not True
                            ):
                                prev_pending = self._turn_stream_tts_buf.get(reply_key, "")
                                pending_str = prev_pending + delta_text
                                ready_sentences, pending_str = self._pop_ready_tts_sentences(
                                    pending_str
                                )
                                self._turn_stream_tts_buf[reply_key] = pending_str
                                self._turn_stream_tts_buf.move_to_end(reply_key)
                                while len(self._turn_stream_tts_buf) > 512:
                                    self._turn_stream_tts_buf.popitem(last=False)
                                if ready_sentences:
                                    self._turn_stream_tts_emitted[reply_key] = True
                                    self._turn_stream_tts_emitted.move_to_end(reply_key)
                                    while len(self._turn_stream_tts_emitted) > 512:
                                        self._turn_stream_tts_emitted.popitem(last=False)
                        else:
                            # 仅在未收到前序流式增量分片时记录完整文本，防止流式汇总帧重复朗读
                            if not self._turn_reply_text_buf.get(
                                reply_key
                            ) and not self._turn_stream_tts_emitted.get(reply_key, False):
                                buf = self._turn_reply_text_buf.setdefault(reply_key, [])
                                buf.append(delta_text)
                                self._turn_reply_text_buf.move_to_end(reply_key)
                                while len(self._turn_reply_text_buf) > 512:
                                    self._turn_reply_text_buf.popitem(last=False)
                if ready_sentences and self._has_real_tts_engine():
                    for sentence in ready_sentences:
                        await self._synthesize_and_publish_auto_tts(
                            text=sentence,
                            node_id=node_id,
                            bot_id=bot_id,
                            session_id=event.session_id,
                            turn_id=turn_id,
                            task_id=event.task_id,
                            final=False,
                            source="auto_bot_reply_stream",
                        )
                if is_final_delta:
                    text_val = delta_text
                    if text_val:
                        await self.memory.aappend_message(
                            node_id=node_id,
                            bot_id=bot_id,
                            session_id=event.session_id,
                            turn_id=turn_id or event.task_id or "adapter-turn",
                            role="assistant",
                            content=text_val,
                            modality="text",
                        )
            elif event.event_type == "assistant_card":
                raw_actions = hub_ev.payload.get("actions")
                if (
                    isinstance(raw_actions, Sequence)
                    and not isinstance(raw_actions, (str, bytes))
                    and raw_actions
                ):
                    self._register_interactive_card(
                        card_id=str(hub_ev.payload.get("card_id") or ""),
                        node_id=node_id,
                        bot_id=bot_id,
                        session_id=event.session_id,
                        actions=raw_actions,
                        ttl_seconds=int(hub_ev.payload.get("ttl_seconds") or 120),
                        widget_id=str(hub_ev.payload.get("widget_id") or "").strip() or None,
                        message_id=str(hub_ev.payload.get("message_id") or "").strip() or None,
                        interaction_id=(
                            str(hub_ev.payload.get("interaction_id") or "").strip() or None
                        ),
                    )
            elif event.event_type == "approval_prompt":
                aid = str(hub_ev.payload.get("approval_id") or "").strip()
                if aid:
                    with self._lock:
                        self._approval_origins[aid] = ("adapter", bot_id)
                        if event.session_id:
                            self._approval_sessions[aid] = event.session_id
                    try:
                        self.state_machine.register_approval(
                            node_id,
                            bot_id,
                            aid,
                            turn_id=turn_id,
                            task_id=event.task_id,
                        )
                    except CoreError:
                        pass
            elif event.event_type == "tts_audio":
                tracer_tts = getattr(self, "voice_tracer", None)
                if tracer_tts is not None:
                    trace_key = str(turn_id or hub_ev.payload.get("message_id") or "").strip()
                    if trace_key:
                        tracer_tts.mark_stage(
                            trace_key,
                            "first_token",
                            node_id=node_id,
                            bot_id=bot_id,
                        )
                        tracer_tts.mark_stage(
                            trace_key,
                            "tts_ready",
                            node_id=node_id,
                            bot_id=bot_id,
                        )
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                with self._lock:
                    self._turn_had_tts[reply_key] = True
                    self._turn_had_tts.move_to_end(reply_key)
                    while len(self._turn_had_tts) > 512:
                        self._turn_had_tts.popitem(last=False)
                if "avatar_cue" not in hub_ev.payload:
                    adapter_spoken = str(hub_ev.payload.get("text") or "").strip()
                    if adapter_spoken:
                        hub_ev.payload["avatar_cue"] = resolve_speech_cue(
                            adapter_spoken,
                            urgency=str(hub_ev.payload.get("urgency") or "normal"),
                        )
                msg_id = hub_ev.payload.get("message_id")
                if msg_id:
                    self._track_tts_stream(
                        node_id,
                        str(msg_id),
                        event.session_id,
                        turn_id,
                    )
                cur_st = self.state_machine.get_state(node_id, bot_id)
                if cur_st in {
                    TerminalState.IDLE,
                    TerminalState.THINKING,
                    TerminalState.RESPONDING,
                }:
                    try:
                        self.state_machine.transition(
                            node_id,
                            bot_id,
                            TerminalState.SPEAKING,
                            reason="adapter_tts_audio",
                            turn_id=turn_id,
                            task_id=event.task_id,
                            allow_same=True,
                        )
                    except CoreError:
                        pass
            elif event.event_type == "task_done":
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                auto_speak_text = ""
                tts_source = "auto_bot_reply"
                if self.media.config.auto_tts_on_bot_reply:
                    with self._lock:
                        had_tts = self._turn_had_tts.pop(reply_key, False)
                        buffered_parts = self._turn_reply_text_buf.pop(reply_key, [])
                        stream_tail = self._turn_stream_tts_buf.pop(reply_key, "").strip()
                        stream_emitted = self._turn_stream_tts_emitted.pop(reply_key, False)
                    if not had_tts:
                        if stream_emitted:
                            auto_speak_text = stream_tail
                            tts_source = "auto_bot_reply_stream"
                        else:
                            joined = "".join(buffered_parts).strip()
                            summary = str(hub_ev.payload.get("summary_text") or "").strip()
                            auto_speak_text = joined or summary
                else:
                    with self._lock:
                        self._turn_had_tts.pop(reply_key, None)
                        self._turn_reply_text_buf.pop(reply_key, None)
                        self._turn_stream_tts_buf.pop(reply_key, None)
                        self._turn_stream_tts_emitted.pop(reply_key, None)
                if auto_speak_text and self._has_real_tts_engine():
                    await self._synthesize_and_publish_auto_tts(
                        text=auto_speak_text,
                        node_id=node_id,
                        bot_id=bot_id,
                        session_id=event.session_id,
                        turn_id=turn_id,
                        task_id=event.task_id,
                        final=True,
                        source=tts_source,
                    )
                if router_obj is not None and callable(
                    getattr(router_obj, "record_turn_success", None)
                ):
                    router_obj.record_turn_success(bot_id)
                cur_st = self.state_machine.get_state(node_id, bot_id)
                if cur_st not in {TerminalState.WAITING_APPROVAL, TerminalState.OFFLINE}:
                    try:
                        self.state_machine.transition(
                            node_id,
                            bot_id,
                            TerminalState.IDLE,
                            reason="task_done",
                            turn_id=turn_id,
                            task_id=event.task_id,
                            allow_same=True,
                        )
                    except CoreError:
                        pass
            elif event.event_type == "task_error":
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                with self._lock:
                    self._turn_had_tts.pop(reply_key, None)
                    self._turn_reply_text_buf.pop(reply_key, None)
                    self._turn_stream_tts_buf.pop(reply_key, None)
                    self._turn_stream_tts_emitted.pop(reply_key, None)
                err_msg = str(hub_ev.payload.get("message") or "adapter_task_error")
                err_code = str(hub_ev.payload.get("code") or "").strip().lower()
                is_edge_offline = err_code in {"bridge_disconnected", "edge_offline"} or (
                    err_code in {"", "upstream_unavailable"}
                    and (
                        bool(_EDGE_OFFLINE_TOKEN_RE.search(err_msg))
                        or "边缘代理尚未连接" in err_msg
                        or "边缘代理连接已断开" in err_msg
                    )
                )
                recs = self.state_machine.fail_and_recover(
                    node_id,
                    bot_id,
                    error_message=err_msg,
                    turn_id=turn_id,
                    task_id=event.task_id,
                )
                if is_edge_offline and router_obj is not None:
                    prev_to_restore: str | None = None
                    with self._lock:
                        sw_rec = self._last_voice_switch_prev.get(node_id)
                        if sw_rec is not None and sw_rec[0] == bot_id:
                            prev_to_restore = sw_rec[1]
                            self._last_voice_switch_prev.pop(node_id, None)
                    if (
                        prev_to_restore
                        and prev_to_restore != bot_id
                        and prev_to_restore in router_obj.loaded_plugins
                        and router_obj.get_active_bot(node_id) == bot_id
                    ):
                        router_obj.switch_bot(node_id, prev_to_restore, reason="error_rollback")
                if self.media.config.auto_tts_on_bot_reply and self._has_real_tts_engine():
                    disp = (
                        router_obj.get_bot_display_name(bot_id)
                        if router_obj is not None
                        else bot_id
                    )
                    tts_hint = (
                        f"{disp} 当前离线，未能完成请求。"
                        if is_edge_offline
                        else f"{disp} 执行失败，请稍后重试。"
                    )
                    with contextlib.suppress(Exception):
                        await self._synthesize_and_publish_auto_tts(
                            text=tts_hint,
                            node_id=node_id,
                            bot_id=bot_id,
                            session_id=event.session_id,
                            turn_id=turn_id,
                            task_id=event.task_id,
                            final=True,
                            source="auto_task_error",
                        )
                await self.event_bus.apublish(hub_ev)
                for rec in recs:
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="agent_status",
                            node_id=node_id,
                            bot_id=bot_id,
                            session_id=event.session_id,
                            turn_id=turn_id,
                            task_id=event.task_id,
                            payload={
                                "state": rec.to_state.value,
                                "detail": rec.reason,
                            },
                        )
                    )
                return

        if event.event_type == "device_invoke":
            if dispatch_adapter_tool and self._schedule_adapter_device_invoke(
                bot_id=bot_id,
                node_id=node_id,
                task_id=event.task_id,
                hub_ev=hub_ev,
            ):
                return
            if not dispatch_adapter_tool:
                raw_cmd = str((hub_ev.payload or {}).get("command") or "").strip()
                if raw_cmd in _ADAPTER_BRIDGED_MCP_TOOLS:
                    return

        await self.event_bus.apublish(hub_ev)

    # ------------------------------------------------------------------
    # 面向南向网关的核心业务接口
    # ------------------------------------------------------------------

    async def register_device(
        self,
        registration: DeviceRegistrationInput | Mapping[str, Any],
        *,
        protocol: DeviceProtocol | str | None = None,
        defer_online_hooks: bool = False,
    ) -> DeviceRecord:
        """注册或重连物理设备，并将状态机与节点激活路由游标初始化上线。"""
        loop = asyncio.get_running_loop()
        reg_done: asyncio.Future[None] = loop.create_future()
        with self._lock:
            self._inflight_registrations.add(reg_done)
        try:
            record = await self.registry.aregister_or_update(registration, protocol=protocol)
            authoritative_bot = self.router.get_authoritative_node_binding(record.node_id)
            if authoritative_bot:
                # 控制台权威绑定优先：绝不允许设备旧 NVS 缓存里的 active_bot_id 反向覆写
                if record.active_bot_id != authoritative_bot:
                    try:
                        record = self.registry.set_active_bot(record.node_id, authoritative_bot)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "将设备 %s 控制台权威绑定 %s 写回注册表失败: %s",
                            record.node_id,
                            authoritative_bot,
                            exc,
                        )
                        record = record.model_copy(update={"active_bot_id": authoritative_bot})
                self.router.bind_node_initial_bot(
                    record.node_id,
                    authoritative_bot,
                    authoritative=True,
                )
                active_bot: str | None = authoritative_bot
            else:
                active_bot = record.active_bot_id
                if (
                    active_bot
                    and active_bot in self.router.loaded_plugins
                    and self.router.is_bot_allowed_for_node(record.node_id, active_bot)
                ):
                    self.router.bind_node_initial_bot(record.node_id, active_bot)
                else:
                    active_bot = self.router.get_active_bot(record.node_id)
                    if (
                        active_bot
                        and record.active_bot_id
                        and (
                            record.active_bot_id not in self.router.loaded_plugins
                            or not self.router.is_bot_allowed_for_node(
                                record.node_id, record.active_bot_id
                            )
                        )
                    ):
                        try:
                            record = self.registry.set_active_bot(record.node_id, active_bot)
                        except Exception:  # noqa: BLE001
                            pass

            self.state_machine.mark_online(record.node_id, active_bot_id=active_bot)
            reported_lang = (
                (record.extra_metadata or {}).get("lang")
                or (record.extra_metadata or {}).get("locale")
                or (record.capabilities.extra or {}).get("lang")
                or (record.capabilities.extra or {}).get("locale")
            )
            if isinstance(reported_lang, str) and reported_lang.strip():
                self.set_node_lang(record.node_id, reported_lang)
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=record.node_id,
                    bot_id=active_bot,
                    payload={"state": TerminalState.IDLE.value, "detail": "device_registered"},
                )
            )
            # 接线第三/四阶段上线闭环：先与终端核对断线未知记录（绝不盲重放）；
            # 若调用方需先建立下行订阅通道（如 BBP-Lite 首次握手），
            # 则延后至 on_device_channel_ready 触发防止首包漏发
            if getattr(self, "jobs", None) is not None:
                raw_final_records = (
                    (record.extra_metadata or {}).get("final_command_records")
                    or (record.capabilities.extra or {}).get("final_command_records")
                    or []
                )
                if isinstance(raw_final_records, (list, dict)):
                    with contextlib.suppress(Exception):
                        self.jobs.reconcile_on_reconnect(record.node_id, raw_final_records)
            if not defer_online_hooks:
                await self.on_device_channel_ready(record.node_id)
            return record
        finally:
            with self._lock:
                self._inflight_registrations.discard(reg_done)
            if not reg_done.done():
                reg_done.set_result(None)

    async def on_device_channel_ready(self, node_id: str) -> None:
        """设备下行事件通道订阅就绪后，安全冲刷待发出箱命令并触发 device_online 规则。"""
        clean_node = str(node_id or "").strip()
        if not clean_node:
            return
        record = self.registry.get_device(clean_node)
        if getattr(self, "jobs", None) is not None:
            with contextlib.suppress(Exception):
                await self.flush_pending_job_outbox(node_id=clean_node)
        if getattr(self, "rules", None) is not None:
            with contextlib.suppress(Exception):
                last_seen = getattr(record, "last_seen_ms", None) if record is not None else None
                display_name = (
                    getattr(record, "display_name", clean_node)
                    if record is not None
                    else clean_node
                )
                online_matches = self.rules.evaluate_event(
                    "device_online",
                    f"online:{clean_node}:{last_seen or _now_ms()}",
                    {
                        "device_id": clean_node,
                        "device_name": display_name,
                        "status": "online",
                    },
                )
                if online_matches:
                    await self.execute_rule_matches(online_matches, fallback_node_id=clean_node)

    async def mark_device_offline(
        self,
        node_id: str,
        *,
        unregister: bool = False,
        reason: str = "disconnected",
    ) -> None:
        """将设备置离线或注销，立即执行审批故障闭锁、精准媒体打断与状态离线化。"""
        if unregister:
            await self.registry.aunregister(node_id, reason=reason)
        else:
            await self.registry.aset_offline(node_id, reason=reason)

        # 兜底确保自定义注入 registry 未绑定回调时仍严格执行安全闭锁与本节点挂起调用取消
        offline_pending: list[tuple[str, str | None]] = list(
            self.state_machine.list_pending_approvals_for_node(node_id)
        )
        if self.approval_gate is not None:
            closed_ids = self.approval_gate.fail_close_node(node_id, reason=reason)
            for aid in closed_ids:
                offline_pending.append((aid, None))
        self.state_machine.mark_offline(node_id, reason=reason)
        self._notify_offline_closed_approvals(node_id, offline_pending)
        self._cancel_node_pending_invokes_in_loop(node_id, reason=reason)
        await self._interrupt_node_tts_streams(node_id)
        if getattr(self, "jobs", None) is not None:
            with contextlib.suppress(Exception):
                self.jobs.mark_node_disconnected(node_id, reason=reason)

    def _mark_turn_cancelled_locked(self, node_id: str, turn_id: str) -> None:
        """在锁内登记尚未完成派发的已取消回合（有限容量 LRU 淘汰）。"""
        key = (node_id, turn_id)
        if key in self._cancelled_turns:
            self._cancelled_turns.move_to_end(key)
        else:
            if len(self._cancelled_turns) >= 4096:
                self._cancelled_turns.popitem(last=False)
            self._cancelled_turns[key] = time.monotonic()

    def _is_turn_cancelled_any(self, node_id: str, bot_id: str, turn_id: str) -> bool:
        cancelled_map = getattr(self, "_cancelled_turns", None)
        with self._lock:
            in_cancelled = (
                (node_id, turn_id) in cancelled_map if isinstance(cancelled_map, Mapping) else False
            )
        return in_cancelled or self.state_machine.is_turn_cancelled(node_id, bot_id, turn_id)

    def _clear_stale_listening_state(
        self,
        node_id: str,
        bot_id: str,
        turn_id: str,
        *,
        reason: str = "voice_alias_rerouted",
    ) -> None:
        """清理原默认 Bot 残留的 LISTENING 态，防止语音切流后旧上下文永驻监听态。"""
        with contextlib.suppress(CoreError):
            if self.state_machine.get_state(node_id, bot_id) == TerminalState.LISTENING:
                self.state_machine.transition(
                    node_id,
                    bot_id,
                    TerminalState.IDLE,
                    reason=reason,
                    turn_id=turn_id,
                    allow_same=True,
                )

    def _list_active_dispatched_turns(
        self,
        node_id: str,
        *,
        exclude_turn_id: str,
    ) -> list[tuple[str, str]]:
        """返回指定节点除当前回合外，仍处于执行或待审批态的 (bot_id, turn_id) 列表。"""
        active_states = {
            TerminalState.THINKING,
            TerminalState.RESPONDING,
            TerminalState.WAITING_APPROVAL,
        }
        results: list[tuple[str, str]] = []
        for bot_id in list(self.router.loaded_plugins.keys()):
            ctx = self.state_machine.get_context(node_id, bot_id)
            if (
                ctx.active_turn_id
                and ctx.active_turn_id != exclude_turn_id
                and ctx.state in active_states
            ):
                results.append((bot_id, ctx.active_turn_id))
        return results

    async def _finish_local_turn_reply(
        self,
        *,
        request: TurnRequest,
        bot_id: str,
        session_id: str,
        task_prefix: str,
        reason: str,
        reply_text: str,
        transcript_text: str | None,
        extra_payload: Mapping[str, Any] | None = None,
    ) -> TurnAck:
        """在不派发远端适配器的前提下完成本地语音控制回复并复位终端状态机。"""
        local_task_id = f"{task_prefix}-{uuid.uuid4().hex[:10]}"
        await self.memory.aappend_message(
            node_id=request.node_id,
            bot_id=bot_id,
            session_id=session_id,
            turn_id=request.turn_id,
            role="assistant",
            content=reply_text,
            modality="text",
        )
        with contextlib.suppress(CoreError):
            if self.state_machine.get_state(request.node_id, bot_id) == TerminalState.LISTENING:
                self.state_machine.mark_turn_dispatched(
                    request.node_id,
                    bot_id,
                    request.turn_id,
                    local_task_id,
                )
            self.state_machine.transition(
                request.node_id,
                bot_id,
                TerminalState.RESPONDING,
                reason=f"{reason}_reply",
                turn_id=request.turn_id,
                task_id=local_task_id,
                allow_same=True,
            )
        await self.event_bus.apublish(
            HubEvent(
                event_type="text_delta",
                node_id=request.node_id,
                bot_id=bot_id,
                session_id=session_id,
                turn_id=request.turn_id,
                task_id=local_task_id,
                payload={"text": reply_text, "final": True},
            )
        )
        if self.media.config.auto_tts_on_bot_reply and reply_text and self._has_real_tts_engine():
            with contextlib.suppress(Exception):
                await self._synthesize_and_publish_auto_tts(
                    text=reply_text,
                    node_id=request.node_id,
                    bot_id=bot_id,
                    session_id=session_id,
                    turn_id=request.turn_id,
                    task_id=local_task_id,
                    final=True,
                    source=reason,
                )
        with contextlib.suppress(CoreError):
            self.state_machine.transition(
                request.node_id,
                bot_id,
                TerminalState.IDLE,
                reason=f"{reason}_done",
                turn_id=request.turn_id,
                task_id=local_task_id,
                allow_same=True,
            )
        done_payload: dict[str, Any] = {"ok": True, "summary_text": reply_text}
        if extra_payload:
            done_payload.update(extra_payload)
        await self.event_bus.apublish(
            HubEvent(
                event_type="task_done",
                node_id=request.node_id,
                bot_id=bot_id,
                session_id=session_id,
                turn_id=request.turn_id,
                task_id=local_task_id,
                payload=done_payload,
            )
        )
        return TurnAck(
            turn_id=request.turn_id,
            node_id=request.node_id,
            bot_id=bot_id,
            session_id=session_id,
            accepted=True,
            task_id=local_task_id,
            state=TerminalState.IDLE,
            queue_status=None,
            transcript_text=transcript_text,
        )

    async def submit_turn(self, request: TurnRequest) -> TurnAck:
        """受理南向入站对话轮次（含上行 STT 转写、记忆保存、取消拦截与适配器派发）。"""
        self._require_online_device(request.node_id)
        explicit_or_alias_bot = request.bot_id
        pre_rerouted_prev_bot: str | None = None
        voice_route: VoiceRouteMatch | None = None
        if explicit_or_alias_bot is None and request.text:
            voice_route = self.router.parse_voice_routing(request.text)
            if voice_route is not None and voice_route.bot_id is not None:
                default_bot_before = self.router.resolve_bot_for_turn(
                    request.node_id,
                    explicit_bot_id=None,
                )
                if voice_route.bot_id != default_bot_before:
                    pre_rerouted_prev_bot = default_bot_before
                explicit_or_alias_bot = voice_route.bot_id
        target_bot_id = self.router.resolve_bot_for_turn(
            request.node_id,
            explicit_bot_id=explicit_or_alias_bot,
        )
        if pre_rerouted_prev_bot is not None and pre_rerouted_prev_bot != target_bot_id:
            self._clear_stale_listening_state(
                request.node_id,
                pre_rerouted_prev_bot,
                request.turn_id,
                reason="voice_alias_rerouted",
            )
        session_id = request.session_id or f"sess-{request.node_id}-{target_bot_id}"

        # 若该 turn_id 已被前置显式取消，直接拦截（不启动 listening、不跑 STT、不写记忆）
        if self._is_turn_cancelled_any(request.node_id, target_bot_id, request.turn_id):
            return TurnAck(
                turn_id=request.turn_id,
                node_id=request.node_id,
                bot_id=target_bot_id,
                session_id=session_id,
                accepted=False,
                task_id="",
                state=TerminalState.IDLE,
                queue_status=None,
                transcript_text=None,
            )

        rec_listen = self.state_machine.begin_turn(
            request.node_id,
            target_bot_id,
            request.turn_id,
            offline_queued=request.offline_queued,
        )
        if rec_listen.reason == "turn_already_cancelled":
            return TurnAck(
                turn_id=request.turn_id,
                node_id=request.node_id,
                bot_id=target_bot_id,
                session_id=session_id,
                accepted=False,
                task_id="",
                state=TerminalState.IDLE,
                queue_status=None,
                transcript_text=None,
            )

        turn_key = (request.node_id, request.turn_id)
        with self._lock:
            if turn_key in self._cancelled_turns:
                return TurnAck(
                    turn_id=request.turn_id,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    accepted=False,
                    task_id="",
                    state=TerminalState.IDLE,
                    queue_status=None,
                    transcript_text=None,
                )
            self._inflight_turn_bots[turn_key] = (target_bot_id, session_id)

        try:
            tracer_st = getattr(self, "voice_tracer", None)
            if tracer_st is not None:
                tracer_st.start_trace(
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    turn_id=request.turn_id,
                    lang=self.get_node_lang(request.node_id, default=""),
                )
                tracer_st.mark_stage(
                    request.turn_id,
                    "capture_end",
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                )
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    turn_id=request.turn_id,
                    payload={
                        "state": TerminalState.LISTENING.value,
                        "detail": rec_listen.reason,
                        **(
                            {"queue_status": rec_listen.queue_status.value}
                            if rec_listen.queue_status
                            else {}
                        ),
                    },
                )
            )

            # 上行音频转写链路
            merged_text = request.text or ""
            transcript_text: str | None = None
            if request.audio_bytes:
                try:
                    device_lang = self.get_node_lang(request.node_id, default=None)
                    stt_res = await self.media.transcribe(
                        request.audio_bytes,
                        mime_type=request.audio_mime_type,
                        codec_hint=request.audio_codec,
                        language=device_lang,
                    )
                    transcript_text = sanitize_core_text(stt_res.text)
                    if transcript_text:
                        merged_text = (
                            f"{merged_text}\n{transcript_text}".strip()
                            if merged_text
                            else transcript_text
                        )
                    # 先检查在 STT 阻塞期间是否已被短按取消：若已取消，绝不写脏记忆、绝不派发
                    if self._is_turn_cancelled_any(request.node_id, target_bot_id, request.turn_id):
                        return TurnAck(
                            turn_id=request.turn_id,
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            accepted=False,
                            task_id="",
                            state=TerminalState.IDLE,
                            queue_status=None,
                            transcript_text=transcript_text,
                        )
                    # 未显式指定 bot_id 时，转写完成后按结构化口语路由切流并核验设备授权
                    if request.bot_id is None and merged_text:
                        voice_route = self.router.parse_voice_routing(merged_text)
                        alias_target = voice_route.bot_id if voice_route is not None else None
                        if alias_target is not None and alias_target != target_bot_id:
                            try:
                                self.router.assert_bot_allowed_for_node(
                                    request.node_id, alias_target
                                )
                            except CoreError as auth_exc:
                                self.state_machine.fail_and_recover(
                                    request.node_id,
                                    target_bot_id,
                                    error_message=auth_exc.message,
                                    turn_id=request.turn_id,
                                )
                                raise
                            prev_bot_id = target_bot_id
                            target_bot_id = alias_target
                            session_id = (
                                request.session_id or f"sess-{request.node_id}-{target_bot_id}"
                            )
                            self._clear_stale_listening_state(
                                request.node_id,
                                prev_bot_id,
                                request.turn_id,
                                reason="voice_alias_rerouted",
                            )
                            self.state_machine.begin_turn(
                                request.node_id,
                                target_bot_id,
                                request.turn_id,
                                offline_queued=request.offline_queued,
                            )
                            with self._lock:
                                self._inflight_turn_bots[turn_key] = (target_bot_id, session_id)
                            if voice_route is not None and voice_route.mode == "single_turn":
                                await self.event_bus.apublish(
                                    HubEvent(
                                        event_type="bot_switched",
                                        node_id=request.node_id,
                                        bot_id=target_bot_id,
                                        session_id=session_id,
                                        turn_id=request.turn_id,
                                        payload={
                                            "ok": True,
                                            "active_bot_id": target_bot_id,
                                            "previous_bot_id": prev_bot_id,
                                            "reason": "voice_alias",
                                        },
                                    )
                                )
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="stt_result",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            turn_id=request.turn_id,
                            payload={
                                "text": transcript_text,
                                "engine_id": stt_res.engine_id,
                                "codec": stt_res.codec,
                                "sample_rate_hz": stt_res.sample_rate_hz,
                            },
                        )
                    )
                    if tracer_st is not None:
                        tracer_st.mark_stage(
                            request.turn_id,
                            "stt_done",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            engine_id=stt_res.engine_id,
                        )
                except MediaPipelineError as exc:
                    self.state_machine.fail_and_recover(
                        request.node_id,
                        target_bot_id,
                        error_message=exc.message,
                        turn_id=request.turn_id,
                    )
                    raise CoreError(
                        CoreErrorCode.MEDIA_PIPELINE_ERROR,
                        exc.message,
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        http_status=exc.http_status,
                        retryable=exc.retryable,
                        cause=exc,
                    ) from exc

            if tracer_st is not None and not request.audio_bytes:
                tracer_st.mark_stage(
                    request.turn_id,
                    "stt_done",
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                )

            # 若在 listening 期间已被短按取消，绝不写入会话记忆且严禁派发到适配器
            if self._is_turn_cancelled_any(request.node_id, target_bot_id, request.turn_id):
                return TurnAck(
                    turn_id=request.turn_id,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    accepted=False,
                    task_id="",
                    state=TerminalState.IDLE,
                    queue_status=None,
                    transcript_text=transcript_text,
                )

            # 写入隔离会话记忆（自动脱敏与编码清洗）
            if merged_text or request.modality != TurnModality.TEXT:
                await self.memory.aappend_message(
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    turn_id=request.turn_id,
                    role="user",
                    content=merged_text or f"[{request.modality}]",
                    modality=str(request.modality),
                )

            # 品牌中立语音持久切换、退回默认与 session_wake 空载唤醒处理（ADR-0007）
            is_session_wake = False
            if voice_route is not None and voice_route.mode == "switch_default":
                default_bot = self.router.default_bot_id
                if not default_bot or default_bot not in self.router.loaded_plugins:
                    return await self._finish_local_turn_reply(
                        request=request,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        task_prefix="vsw",
                        reason="voice_switch_default",
                        reply_text="当前尚未设置可用的默认智能体。",
                        transcript_text=transcript_text,
                    )
                try:
                    self.router.assert_bot_allowed_for_node(request.node_id, default_bot)
                except CoreError as auth_exc:
                    self.state_machine.fail_and_recover(
                        request.node_id,
                        target_bot_id,
                        error_message=auth_exc.message,
                        turn_id=request.turn_id,
                    )
                    raise
                prev_active = self.router.get_active_bot(request.node_id)
                if prev_active and prev_active != default_bot:
                    self._clear_stale_listening_state(
                        request.node_id,
                        prev_active,
                        request.turn_id,
                        reason="voice_switch_default",
                    )
                    self.router.switch_bot(
                        request.node_id,
                        default_bot,
                        reason="voice_switch_default",
                    )
                self.clear_voice_switch_prev(request.node_id)
                disp = self.router.get_bot_display_name(default_bot)
                return await self._finish_local_turn_reply(
                    request=request,
                    bot_id=default_bot,
                    session_id=request.session_id or f"sess-{request.node_id}-{default_bot}",
                    task_prefix="vsw",
                    reason="voice_switch_default",
                    reply_text=f"已切回默认智能体{disp}。",
                    transcript_text=transcript_text,
                    extra_payload={
                        "voice_switch": {
                            "active_bot_id": default_bot,
                            "previous_bot_id": prev_active,
                            "reason": "voice_switch_default",
                        }
                    },
                )

            if voice_route is not None and voice_route.mode == "switch_active":
                prev_active = self.router.get_active_bot(request.node_id)
                # 通用边缘反向通道预检：目标代理已注册但离线时直接语音提示并保持原助手，避免静默切入
                if self.edge_bridge.is_registered(
                    target_bot_id
                ) and not self.edge_bridge.is_connected(target_bot_id):
                    if prev_active and prev_active != target_bot_id:
                        self._clear_stale_listening_state(
                            request.node_id,
                            prev_active,
                            request.turn_id,
                            reason="edge_offline",
                        )
                    disp = self.router.get_bot_display_name(target_bot_id)
                    return await self._finish_local_turn_reply(
                        request=request,
                        bot_id=prev_active or target_bot_id,
                        session_id=session_id,
                        task_prefix="vsw",
                        reason="edge_offline",
                        reply_text=f"{disp} 当前离线，请先在对应设备上启动边缘代理后再试。",
                        transcript_text=transcript_text,
                    )
                if prev_active != target_bot_id:
                    if prev_active:
                        self._clear_stale_listening_state(
                            request.node_id,
                            prev_active,
                            request.turn_id,
                            reason="voice_switch",
                        )
                        with self._lock:
                            self._last_voice_switch_prev[request.node_id] = (
                                target_bot_id,
                                prev_active,
                            )
                            self._last_voice_switch_prev.move_to_end(request.node_id)
                            while len(self._last_voice_switch_prev) > 256:
                                self._last_voice_switch_prev.popitem(last=False)
                    self.router.switch_bot(
                        request.node_id,
                        target_bot_id,
                        reason="voice_switch",
                    )
                if not voice_route.stripped_text:
                    if voice_route.wake_requested and self.router.has_bot_capability(
                        target_bot_id, "session_wake"
                    ):
                        is_session_wake = True
                    else:
                        disp = self.router.get_bot_display_name(target_bot_id)
                        return await self._finish_local_turn_reply(
                            request=request,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            task_prefix="vsw",
                            reason="voice_switch",
                            reply_text=f"已切换到{disp}。",
                            transcript_text=transcript_text,
                            extra_payload={
                                "voice_switch": {
                                    "active_bot_id": target_bot_id,
                                    "previous_bot_id": prev_active,
                                    "reason": "voice_switch",
                                }
                            },
                        )

            skip_generic_control = bool(
                is_session_wake or (voice_route is not None and voice_route.mode == "stop_target")
            )

            # 第四阶段四句控制指令语音主路径精准拦截与执行（严守停声/撤单/停规则/删记忆四边界）
            if (
                merged_text
                and not skip_generic_control
                and getattr(self, "rules", None) is not None
            ):
                mems_for_intent = (
                    [
                        m.to_dict()
                        for m in self.long_memory.list_memories(
                            confirmed_only=False, include_expired=False
                        )
                    ]
                    if getattr(self, "long_memory", None) is not None
                    else []
                )
                ctrl_res = self.rules.classify_user_control_intent(
                    merged_text,
                    memories=mems_for_intent,
                )
                if ctrl_res.intent != ControlIntentKind.UNKNOWN and ctrl_res.confidence >= 0.9:
                    ctrl_task_id = f"ctrl-{uuid.uuid4().hex[:10]}"
                    ctrl_reply = ""
                    ctrl_action_data: dict[str, Any] = {
                        "intent": str(ctrl_res.intent),
                        "requires_disambiguation": ctrl_res.requires_disambiguation,
                    }
                    if ctrl_res.intent == ControlIntentKind.STOP_PLAYOUT:
                        new_gen = self.playout_clock.invalidate_node(
                            request.node_id, stopped_by_user=True
                        )
                        interrupted_cnt = await self._interrupt_node_tts_streams(request.node_id)
                        tier = self.buffer_advisor.get_tier(request.node_id)
                        await self.push_audio_buffer_config(
                            request.node_id,
                            prebuf_ms=tier.prebuf_ms,
                            rebuf_ms=tier.rebuf_ms,
                            short_eos_immediate=tier.short_eos_immediate,
                            reason="voice_stop_playout",
                            generation=new_gen,
                        )
                        ctrl_action_data.update(
                            {"generation": new_gen, "interrupted_streams": interrupted_cnt}
                        )
                        ctrl_reply = "已立即停止当前播报，原任务与长期规则均保留不变。"
                    elif ctrl_res.intent == ControlIntentKind.CANCEL_JOB:
                        active_jobs = [
                            j
                            for j in self.jobs.list_jobs(node_id=request.node_id, limit=10)
                            if j.status
                            not in {
                                JobStatus.COMPLETED,
                                JobStatus.FAILED,
                                JobStatus.CANCELLED,
                                JobStatus.EXPIRED,
                            }
                        ]
                        if active_jobs:
                            target_job = active_jobs[0]
                            cancelled_ok = False
                            if target_job.kind == "focus_timer":
                                matched_focus = next(
                                    (
                                        fs
                                        for fs in self.jobs.list_focus_sessions(
                                            node_id=request.node_id, status="active"
                                        )
                                        if fs.job_id == target_job.job_id
                                    ),
                                    None,
                                )
                                if matched_focus is not None:
                                    f_res, _, _ = await self.complete_focus_session(
                                        matched_focus.session_id, cancelled=True
                                    )
                                    cancelled_ok = not f_res.already_finished
                                else:
                                    c_res = self.jobs.cancel_job(
                                        target_job.job_id,
                                        node_id=request.node_id,
                                        reason="voice_cancel_job",
                                    )
                                    cancelled_ok = c_res.accepted
                            else:
                                c_res = self.jobs.cancel_job(
                                    target_job.job_id,
                                    node_id=request.node_id,
                                    reason="voice_cancel_job",
                                )
                                cancelled_ok = c_res.accepted
                            ctrl_action_data["cancelled_job_id"] = target_job.job_id
                            ctrl_action_data["cancelled"] = cancelled_ok
                            ctrl_reply = (
                                f"已取消本次任务跟进（{target_job.purpose or target_job.job_id}），"
                                "长期规则与长期偏好不受影响。"
                            )
                        else:
                            ctrl_action_data["cancelled"] = False
                            ctrl_reply = "当前没有正在跟进的单次任务需要取消。"
                    elif ctrl_res.intent == ControlIntentKind.PAUSE_RULE:
                        if (
                            not ctrl_res.requires_disambiguation
                            and len(ctrl_res.candidate_rule_ids) == 1
                        ):
                            paused_rule = self.rules.pause_rule(ctrl_res.candidate_rule_ids[0])
                            ctrl_action_data["paused_rule_id"] = paused_rule.rule_id
                            ctrl_reply = (
                                f"已暂停长期规则「{paused_rule.name}」，"
                                "已记录的任务事实与长期偏好均保留。"
                            )
                        elif len(ctrl_res.candidate_rule_ids) > 1:
                            names = "、".join(
                                str(item.get("name") or item.get("rule_id"))
                                for item in ctrl_res.candidate_rules[:5]
                            )
                            ctrl_action_data["candidate_rule_ids"] = list(
                                ctrl_res.candidate_rule_ids
                            )
                            ctrl_reply = f"匹配到多条生效规则（{names}），请指明要暂停哪一条。"
                        else:
                            ctrl_reply = "当前没有正在生效的自动化规则需要暂停。"
                    elif ctrl_res.intent == ControlIntentKind.FORGET_MEMORY:
                        if (
                            not ctrl_res.requires_disambiguation
                            and len(ctrl_res.candidate_memory_ids) == 1
                        ):
                            del_receipt = self.long_memory.delete_memory(
                                ctrl_res.candidate_memory_ids[0]
                            )
                            ctrl_action_data["deleted_memory_id"] = del_receipt.memory_id
                            ctrl_action_data["paused_rule_ids"] = list(del_receipt.paused_rule_ids)
                            paused_note = (
                                f"，并自动暂停了 {len(del_receipt.paused_rule_ids)} 条依赖规则"
                                if del_receipt.paused_rule_ids
                                else ""
                            )
                            ctrl_reply = f"已彻底清除对应长期偏好{paused_note}。"
                        elif len(ctrl_res.candidate_memory_ids) > 1:
                            ctrl_action_data["candidate_memory_ids"] = list(
                                ctrl_res.candidate_memory_ids
                            )
                            ctrl_reply = "匹配到多条长期偏好，请指明要删除哪一条偏好。"
                        else:
                            ctrl_reply = "当前没有匹配的长期偏好记录需要删除。"

                    await self.memory.aappend_message(
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        turn_id=request.turn_id,
                        role="assistant",
                        content=ctrl_reply,
                        modality="text",
                    )
                    self.state_machine.mark_turn_dispatched(
                        request.node_id,
                        target_bot_id,
                        request.turn_id,
                        f"control:{ctrl_task_id}",
                    )
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="text_delta",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            turn_id=request.turn_id,
                            task_id=ctrl_task_id,
                            payload={
                                "text": ctrl_reply,
                                "final": True,
                                "suppress_auto_tts": ctrl_res.intent
                                == ControlIntentKind.STOP_PLAYOUT,
                            },
                        )
                    )
                    with contextlib.suppress(CoreError):
                        self.state_machine.transition(
                            request.node_id,
                            target_bot_id,
                            TerminalState.IDLE,
                            reason=f"control_intent:{ctrl_res.intent}",
                            turn_id=request.turn_id,
                            task_id=ctrl_task_id,
                            allow_same=True,
                        )
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="task_done",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            turn_id=request.turn_id,
                            task_id=ctrl_task_id,
                            payload={
                                "ok": True,
                                "control_intent": ctrl_action_data,
                                "summary_text": ctrl_reply,
                            },
                        )
                    )
                    return TurnAck(
                        turn_id=request.turn_id,
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        accepted=True,
                        task_id=ctrl_task_id,
                        state=TerminalState.IDLE,
                        queue_status=None,
                        transcript_text=transcript_text,
                    )

            # 显式在途回合取消（不改变第四阶段四句控制指令边界，仅取消明确指代的活跃适配器操作）
            if (
                merged_text
                and not skip_generic_control
                and voice_route is None
                and _EXPLICIT_CANCEL_ACTIVE_TURN_RE.match(merged_text.strip())
            ):
                active_turns = self._list_active_dispatched_turns(
                    request.node_id,
                    exclude_turn_id=request.turn_id,
                )
                if active_turns:
                    cancelled_ids: list[str] = []
                    for prev_bid, prev_tid in active_turns:
                        await self.cancel_turn(
                            request.node_id,
                            prev_tid,
                            bot_id=prev_bid,
                            reason="voice_cancel_turn",
                        )
                        cancelled_ids.append(prev_tid)
                    return await self._finish_local_turn_reply(
                        request=request,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        task_prefix="vcan",
                        reason="voice_cancel_turn",
                        reply_text="已请求停止当前执行。",
                        transcript_text=transcript_text,
                        extra_payload={"cancelled_turns": cancelled_ids},
                    )
                return await self._finish_local_turn_reply(
                    request=request,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    task_prefix="vcan",
                    reason="voice_cancel_turn",
                    reply_text="当前没有正在执行的操作。",
                    transcript_text=transcript_text,
                    extra_payload={"cancelled_turns": []},
                )

            # 本地秒级语音/文本全身衣橱变装闭环（已有套装立即无线变身，未知新造型后台 AI 现做）
            wd_intent = (
                parse_wardrobe_voice_intent(
                    merged_text,
                    known_outfits=self.wardrobe_store.list_outfits(),
                )
                if merged_text and not skip_generic_control
                else None
            )
            if wd_intent is not None:
                wd_task_id = f"wd-{uuid.uuid4().hex[:10]}"
                reply_lang = self._resolve_node_lang(
                    request.node_id,
                    text_hint=merged_text,
                )
                try:
                    # 采用非阻塞下发+后台确认，杜绝 BBP-Lite 单读循环自死锁白等超时
                    wd_res = await self.mcp_set_wardrobe(
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        outfit_id=wd_intent.outfit_id,
                        custom_prompt=wd_intent.custom_prompt,
                        effect=wd_intent.effect,
                        clear_all=wd_intent.clear_all,
                        user_request=merged_text,
                        wait_device_timeout_s=1.5,
                        wait_device_result=False,
                        lang=reply_lang,
                    )
                except Exception as exc:  # noqa: BLE001
                    err_msg = sanitize_core_text(
                        str(exc),
                        max_chars=512,
                        fallback=exc.__class__.__name__,
                    )
                    recs = self.state_machine.fail_and_recover(
                        request.node_id,
                        target_bot_id,
                        error_message=err_msg,
                        turn_id=request.turn_id,
                    )
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="task_error",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            turn_id=request.turn_id,
                            task_id=wd_task_id,
                            payload={
                                "code": str(
                                    getattr(exc, "mcp_code", None)
                                    or getattr(exc, "code", "WARDROBE_FAILED")
                                ),
                                "message": err_msg,
                                "retryable": False,
                            },
                        )
                    )
                    for rec in recs:
                        await self.event_bus.apublish(
                            HubEvent(
                                event_type="agent_status",
                                node_id=request.node_id,
                                bot_id=target_bot_id,
                                session_id=session_id,
                                turn_id=request.turn_id,
                                payload={"state": rec.to_state.value, "detail": rec.reason},
                            )
                        )
                    raise
                reply_text = wd_intent.reply_for(reply_lang) or str(
                    wd_res.get("summary") or t("wardrobe.summary.updated_fallback", lang=reply_lang)
                )
                await self.memory.aappend_message(
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    turn_id=request.turn_id,
                    role="assistant",
                    content=reply_text,
                    modality="text",
                )
                self.state_machine.mark_turn_dispatched(
                    request.node_id,
                    target_bot_id,
                    request.turn_id,
                    f"wardrobe:{wd_task_id}",
                )
                with contextlib.suppress(CoreError):
                    self.state_machine.transition(
                        request.node_id,
                        target_bot_id,
                        TerminalState.RESPONDING,
                        reason="wardrobe_voice_reply",
                        turn_id=request.turn_id,
                        task_id=wd_task_id,
                        allow_same=True,
                    )
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="text_delta",
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        turn_id=request.turn_id,
                        task_id=wd_task_id,
                        payload={"text": reply_text, "final": True},
                    )
                )
                if self.media.config.auto_tts_on_bot_reply and reply_text:
                    with contextlib.suppress(Exception):
                        await self.mcp_speak(
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            text=reply_text,
                            priority="normal",
                            interrupt=False,
                            user_request=merged_text,
                        )
                with contextlib.suppress(CoreError):
                    self.state_machine.transition(
                        request.node_id,
                        target_bot_id,
                        TerminalState.IDLE,
                        reason="wardrobe_voice_done",
                        turn_id=request.turn_id,
                        task_id=wd_task_id,
                        allow_same=True,
                    )
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="task_done",
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        turn_id=request.turn_id,
                        task_id=wd_task_id,
                        payload={
                            "ok": True,
                            "wardrobe": wd_res.get("wardrobe"),
                            "job_id": wd_res.get("job_id"),
                            "summary_text": reply_text,
                        },
                    )
                )
                return TurnAck(
                    turn_id=request.turn_id,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    accepted=True,
                    task_id=wd_task_id,
                    state=TerminalState.IDLE,
                    queue_status=None,
                    transcript_text=transcript_text,
                )

            audio_ref = request.audio_ref
            media_items: list[MediaItem] | None = list(request.items) if request.items else None
            if is_session_wake:
                effective_text: str | None = None
            elif voice_route is not None and voice_route.mode == "stop_target":
                effective_text = voice_route.stripped_text or voice_route.matched_prefix or "停止"
            elif (
                voice_route is not None
                and voice_route.mode == "switch_active"
                and voice_route.stripped_text
            ):
                effective_text = voice_route.stripped_text
            elif (
                voice_route is not None
                and voice_route.mode == "single_turn"
                and voice_route.stripped_text
                and (
                    self.router.has_bot_capability(target_bot_id, "strip_voice_prefix")
                    or self.router.has_bot_capability(target_bot_id, "session_wake")
                )
            ):
                effective_text = voice_route.stripped_text
            else:
                effective_text = merged_text if merged_text else None
            if (
                request.modality == TurnModality.VOICE
                and not is_session_wake
                and effective_text is None
                and audio_ref is None
            ):
                if media_items:
                    audio_ref = next(
                        (m for m in media_items if m.kind == MediaKind.AUDIO),
                        None,
                    )

            # 第四阶段跨智能体最小授权长期记忆摘要注入（严禁附带历史原始对话）
            resolved_intent_summary = request.user_intent_summary
            if is_session_wake:
                resolved_intent_summary = (
                    f"session_wake\n{resolved_intent_summary}"
                    if resolved_intent_summary
                    else "session_wake"
                )
            if getattr(self, "long_memory", None) is not None:
                with contextlib.suppress(Exception):
                    handoff_summary = self.long_memory.build_authorized_handoff_summary(
                        bot_id=target_bot_id,
                        node_id=request.node_id,
                    )
                    if (
                        handoff_summary.items
                        and handoff_summary.summary_text
                        and not handoff_summary.blocked_by_device_grant
                    ):
                        mem_prefix = f"[已授权长期偏好摘要] {handoff_summary.summary_text}"
                        resolved_intent_summary = (
                            f"{resolved_intent_summary}\n{mem_prefix}"
                            if resolved_intent_summary
                            else mem_prefix
                        )

            turn_ctx = TurnContext(
                turn_id=request.turn_id,
                node_id=request.node_id,
                bot_id=target_bot_id,
                session_id=session_id,
                modality=request.modality,
                text=effective_text,
                audio_ref=audio_ref,
                media_items=media_items,
                origin_widget=request.origin_widget,
                user_intent_summary=resolved_intent_summary,
            )

            # 在即将派发适配器前推进状态机为 thinking 并推进 OFFLINE_QUEUED -> DISPATCHED
            trans_rec = self.state_machine.mark_turn_dispatched(
                request.node_id,
                target_bot_id,
                request.turn_id,
                f"dispatching:{request.turn_id}",
            )
            if trans_rec is None or self._is_turn_cancelled_any(
                request.node_id, target_bot_id, request.turn_id
            ):
                return TurnAck(
                    turn_id=request.turn_id,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    accepted=False,
                    task_id="",
                    state=TerminalState.IDLE,
                    queue_status=None,
                    transcript_text=transcript_text,
                )

            queue_status = (
                trans_rec.queue_status
                if trans_rec is not None
                else (OfflineQueueState.DISPATCHED if request.offline_queued else None)
            )
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    turn_id=request.turn_id,
                    payload={
                        "state": TerminalState.THINKING.value,
                        "detail": "turn_dispatched",
                        **({"queue_status": queue_status.value} if queue_status else {}),
                    },
                )
            )

            try:
                dispatch_ack = await self.router.dispatch_turn(turn_ctx)
            except Exception as exc:  # noqa: BLE001
                err_msg = sanitize_core_text(
                    str(exc),
                    max_chars=512,
                    fallback=exc.__class__.__name__,
                )
                if not self._is_turn_cancelled_any(request.node_id, target_bot_id, request.turn_id):
                    recs = self.state_machine.fail_and_recover(
                        request.node_id,
                        target_bot_id,
                        error_message=err_msg,
                        turn_id=request.turn_id,
                    )
                else:
                    recs = []
                err_code = str(getattr(exc, "code", "INTERNAL_ERROR"))
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="task_error",
                        node_id=request.node_id,
                        bot_id=target_bot_id,
                        session_id=session_id,
                        turn_id=request.turn_id,
                        payload={
                            "code": err_code,
                            "message": err_msg,
                            "retryable": bool(getattr(exc, "retryable", True)),
                            "retry_after_ms": getattr(exc, "retry_after_ms", None),
                            "upstream_status": getattr(exc, "upstream_status", None),
                        },
                    )
                )
                for rec in recs:
                    await self.event_bus.apublish(
                        HubEvent(
                            event_type="agent_status",
                            node_id=request.node_id,
                            bot_id=target_bot_id,
                            session_id=session_id,
                            turn_id=request.turn_id,
                            payload={"state": rec.to_state.value, "detail": rec.reason},
                        )
                    )
                raise CoreError(
                    CoreErrorCode.ADAPTER_DISPATCH_ERROR,
                    err_msg,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    detail={"adapter_error_code": err_code},
                    cause=exc,
                ) from exc

            # 慢派发阻塞期间若已被并发 cancel_turn 取消，立即撤回远端孤儿任务并归零返回
            if self._is_turn_cancelled_any(request.node_id, target_bot_id, request.turn_id):
                if dispatch_ack.task_id:
                    try:
                        await self.router.cancel_task(target_bot_id, dispatch_ack.task_id)
                    except Exception as cancel_exc:  # noqa: BLE001
                        logger.warning(
                            "慢派发期间回合 %s 已取消，补撤回远端任务 %s 失败: %s",
                            request.turn_id,
                            dispatch_ack.task_id,
                            cancel_exc,
                        )
                return TurnAck(
                    turn_id=request.turn_id,
                    node_id=request.node_id,
                    bot_id=target_bot_id,
                    session_id=session_id,
                    accepted=False,
                    task_id=dispatch_ack.task_id,
                    state=TerminalState.IDLE,
                    queue_status=None,
                    transcript_text=transcript_text,
                )

            with self._lock:
                self._turn_to_task[turn_key] = (
                    target_bot_id,
                    dispatch_ack.task_id,
                    session_id,
                )
                self._task_to_context[dispatch_ack.task_id] = (
                    request.node_id,
                    target_bot_id,
                    request.turn_id,
                    session_id,
                )
                if effective_text:
                    if len(self._task_to_user_request) >= 4096:
                        oldest_key = next(iter(self._task_to_user_request))
                        self._task_to_user_request.pop(oldest_key, None)
                    self._task_to_user_request[dispatch_ack.task_id] = sanitize_core_text(
                        effective_text,
                        max_chars=512,
                    )

            # 仅当状态机仍停留在 thinking 时回填真实 task_id，绝不倒退已推进或已完结状态
            if (
                self.state_machine.get_state(request.node_id, target_bot_id)
                == TerminalState.THINKING
            ):
                self.state_machine.mark_turn_dispatched(
                    request.node_id,
                    target_bot_id,
                    request.turn_id,
                    dispatch_ack.task_id,
                )

            return TurnAck(
                turn_id=request.turn_id,
                node_id=request.node_id,
                bot_id=target_bot_id,
                session_id=session_id,
                accepted=dispatch_ack.accepted,
                task_id=dispatch_ack.task_id,
                state=TerminalState.THINKING,
                queue_status=queue_status,
                transcript_text=transcript_text,
            )
        finally:
            with self._lock:
                self._inflight_turn_bots.pop(turn_key, None)

    async def cancel_turn(
        self,
        node_id: str,
        turn_id: str,
        *,
        bot_id: str | None = None,
        session_id: str | None = None,
        reason: str = "user_interrupt",
    ) -> TurnCancelResult:
        """取消回合或打断播报：listening 直回 idle 零派发；speaking 立即停止流并复位 idle。"""
        with self._lock:
            task_tuple = self._turn_to_task.get((node_id, turn_id))
            inflight_tuple = self._inflight_turn_bots.get((node_id, turn_id))
            # 无论是否已派发，均登记取消标记，确保后续合成返回与迟到完成事件统一拦截
            self._mark_turn_cancelled_locked(node_id, turn_id)

        target_bot_id = (
            bot_id
            or (task_tuple[0] if task_tuple is not None else None)
            or (inflight_tuple[0] if inflight_tuple is not None else None)
            or self.router.get_active_bot(node_id)
        )
        if not target_bot_id:
            # 用户按停无回合流（如系统提醒或 mcp_speak）时，若节点尚无激活 Bot 则安全停流不弹误报错
            has_playout = getattr(self, "playout_clock", None) is not None and (
                self.playout_clock.get_message_snapshot(turn_id) is not None
                or self.playout_clock.get_node_snapshot(node_id) is not None
            )
            if reason in {"user_interrupt", "user_stopped_playout"} and has_playout:
                self.playout_clock.invalidate_node(node_id, stopped_by_user=True)
                interrupted = await self._interrupt_node_tts_streams(node_id)
                return TurnCancelResult(
                    turn_id=turn_id,
                    node_id=node_id,
                    bot_id="system",
                    cancelled=True,
                    dispatched=False,
                    final_state=TerminalState.IDLE,
                    task_id=None,
                    interrupted_streams=interrupted,
                    reason=reason,
                )
            raise CoreError(
                CoreErrorCode.BOT_NOT_FOUND,
                f"节点 {node_id} 无匹配激活 Bot",
                node_id=node_id,
            )

        task_id = task_tuple[1] if task_tuple is not None else None
        effective_session = session_id or (
            task_tuple[2]
            if task_tuple is not None
            else (inflight_tuple[1] if inflight_tuple is not None else None)
        )

        dispatched, _ = self.state_machine.cancel_turn(
            node_id,
            target_bot_id,
            turn_id,
            reason=reason,
        )
        tracer_cancel = getattr(self, "voice_tracer", None)
        if tracer_cancel is not None:
            tracer_cancel.mark_stage(
                turn_id,
                "interrupt_requested",
                node_id=node_id,
                bot_id=target_bot_id,
                reason=reason,
            )
        if getattr(self, "playout_clock", None) is not None:
            self.playout_clock.invalidate_node(
                node_id,
                stopped_by_user=(reason in {"user_interrupt", "user_stopped_playout"}),
            )
        interrupted = await self._interrupt_turn_tts_streams(
            node_id,
            effective_session,
            turn_id,
        )

        # 清理该轮次可能残留的流式自动播报文本缓冲，避免打断后串入下轮播报
        with self._lock:
            cleanup_keys = {
                (node_id, target_bot_id, k) for k in (turn_id, task_id, effective_session, "_") if k
            }
            for ck in cleanup_keys:
                self._turn_reply_text_buf.pop(ck, None)
                self._turn_stream_tts_buf.pop(ck, None)
                self._turn_stream_tts_emitted.pop(ck, None)
                self._turn_had_tts.pop(ck, None)

        if dispatched and task_id:
            try:
                await self.router.cancel_task(target_bot_id, task_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("取消远端任务 %s 失败已忽略: %s", task_id, exc)

        await self.event_bus.apublish(
            HubEvent(
                event_type="agent_status",
                node_id=node_id,
                bot_id=target_bot_id,
                session_id=effective_session,
                turn_id=turn_id,
                task_id=task_id,
                payload={"state": TerminalState.IDLE.value, "detail": reason},
            )
        )
        return TurnCancelResult(
            turn_id=turn_id,
            node_id=node_id,
            bot_id=target_bot_id,
            cancelled=True,
            dispatched=bool(dispatched and task_id),
            final_state=TerminalState.IDLE,
            task_id=task_id,
            interrupted_streams=interrupted,
            reason=reason,
        )

    def reject_orphan_turn_end(
        self, node_id: str, turn_id: str, *, bot_id: str | None = None
    ) -> None:
        """当设备处于 idle 态收到孤立 turn.end 时，拒绝非法终结并维持 idle。"""
        target_bot = bot_id or self.router.get_active_bot(node_id) or "unknown"
        self.state_machine.reject_orphan_turn_end(node_id, target_bot, turn_id)

    async def list_bots(self, node_id: str | None = None) -> BotListResult:
        """返回全部可用 Bot 列表与当前节点唯一激活标记。"""
        return self.router.list_bots(node_id=node_id)

    def clear_voice_switch_prev(self, node_id: str) -> None:
        """清除指定节点记录的前序语音切换目标，防止显式切换后旧记录误触发回滚。"""
        with self._lock:
            self._last_voice_switch_prev.pop(node_id, None)

    async def switch_bot(
        self,
        node_id: str,
        target_bot_id: str,
        *,
        reason: str = "manual",
    ) -> BotSwitchResult:
        """动态切换节点激活 Bot（目标不存在返回 BOT_NOT_FOUND，且不破坏旧 Bot 挂起审批）。"""
        res = self.router.switch_bot(node_id, target_bot_id, reason=reason)
        if res.ok and reason != "voice_switch":
            self.clear_voice_switch_prev(node_id)
        return res

    def _sanitize_adapter_session_id(self, raw_session_id: str | None, node_id: str) -> str:
        candidate = raw_session_id or f"mcp-{node_id}"
        cleaned = re.sub(r"[^A-Za-z0-9-]", "-", candidate).strip("-")[:64]
        return cleaned or "mcp-approval"

    async def submit_approval_decision(
        self,
        *,
        approval_id: str,
        node_id: str,
        decision: str,
        interaction_id: str,
        nonce_token: str,
        source: str | None = None,
        origin_kind: str | None = None,
        channel: str | None = None,
        selected_option_index: int | None = None,
        selected_option_label: str | None = None,
    ) -> ApprovalAck:
        """核验并提交物理审批裁决，精准区分来源并路由回原发起 Bot 与适配器。"""
        assert self.approval_gate is not None
        with self._lock:
            approval_origin = self._approval_origins.get(approval_id)
            notify_adapter = self._approval_notify_adapter.get(approval_id, True)
            recorded_session = self._approval_sessions.get(approval_id)

        known_in_gate = (
            approval_id in self.approval_gate.get_pending_ids()
            or self.approval_gate.get_result(approval_id) is not None
        )
        sm_pending = self.state_machine.has_pending_approval(node_id, approval_id=approval_id)

        # 仅当审批在门控器与适配器来源表中均完全未知时，对 idle 态执行孤立拒收守卫
        if not known_in_gate and not sm_pending and approval_origin is None:
            active_bot = self.router.get_active_bot(node_id)
            cur_state = self.state_machine.get_state(node_id, active_bot)
            if cur_state == TerminalState.IDLE:
                raise CoreError(
                    CoreErrorCode.INVALID_STATE_TRANSITION,
                    f"设备 {node_id} 处于 idle 态且无挂起审批 {approval_id}，拒绝非法审批推进",
                    node_id=node_id,
                    bot_id=active_bot,
                )

        norm_source = normalize_approval_source(
            source,
            origin_kind=origin_kind,
            channel=channel,
        )
        decision_model = ApprovalDecision(
            approval_id=approval_id,
            interaction_id=interaction_id,
            decision=decision,
            nonce_token=nonce_token,
            source=norm_source,
            node_id=node_id,
            origin_kind=origin_kind,
            channel=channel,
            selected_option_index=selected_option_index,
            selected_option_label=selected_option_label,
            decided_at_ms=_now_ms(),
        )

        owner_bot: str | None = None
        origin_type = approval_origin[0] if approval_origin is not None else "mcp"
        if approval_origin is not None and approval_origin[0] == "adapter" and not known_in_gate:
            # 适配器主动发起（approval_prompt）的审批链路
            sm_owner = self.state_machine.get_approval_owner(approval_id)
            if sm_owner is None:
                resolved_node = self._resolved_adapter_approvals.get(approval_id)
                if resolved_node is not None and resolved_node != node_id:
                    self.ledger.append(
                        command="botbod_ask_approval.resolve",
                        params={
                            "approval_id": approval_id,
                            "node_id": node_id,
                            "expected_node_id": resolved_node,
                        },
                        layer1="block",
                        layer2="block",
                        final="block",
                        reason=f"跨节点越权提交已决适配器审批: {node_id} != {resolved_node}",
                    )
                    raise CoreError(
                        CoreErrorCode.APPROVAL_FAILED,
                        f"[{InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH}] "
                        f"节点 {node_id} 无权代答属于 {resolved_node} 的审批请求",
                        node_id=node_id,
                        http_status=403,
                        retryable=False,
                        security_error_code=InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH,
                        detail={
                            "security_error_code": str(
                                InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH
                            )
                        },
                    )
                self.ledger.append(
                    command="botbod_ask_approval.resolve",
                    params={"approval_id": approval_id, "node_id": node_id},
                    layer1="block",
                    layer2="allow",
                    final="block",
                    reason=f"适配器审批 {approval_id} 已处于终态，拒绝重复裁决",
                )
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    f"[{InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED}] "
                    f"审批 {approval_id} 已处理或已失效",
                    node_id=node_id,
                    http_status=409,
                    retryable=False,
                    security_error_code=InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED,
                    detail={
                        "security_error_code": str(
                            InternalSecurityErrorCode.APPROVAL_ALREADY_RESOLVED
                        )
                    },
                )
            owner_node, expected_bot = sm_owner
            if owner_node != node_id:
                self.ledger.append(
                    command="botbod_ask_approval.resolve",
                    params={
                        "approval_id": approval_id,
                        "node_id": node_id,
                        "expected_node_id": owner_node,
                    },
                    layer1="block",
                    layer2="block",
                    final="block",
                    reason=f"跨节点越权提交适配器审批: {node_id} != {owner_node}",
                )
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    f"[{InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH}] "
                    f"节点 {node_id} 无权代答属于 {owner_node} 的审批请求",
                    node_id=node_id,
                    http_status=403,
                    retryable=False,
                    security_error_code=InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH,
                    detail={
                        "security_error_code": str(InternalSecurityErrorCode.APPROVAL_NODE_MISMATCH)
                    },
                )
            try:
                self.replay_guard.consume_interaction(decision_model.interaction_id)
                self.replay_guard.consume_nonce(decision_model.nonce_token)
            except SecurityPolicyError as exc:
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    f"[{exc.internal_code}] {exc.message}",
                    node_id=node_id,
                    http_status=exc.http_status,
                    retryable=exc.retryable,
                    security_error_code=exc.internal_code,
                    detail={"security_error_code": str(exc.internal_code)},
                    cause=exc,
                ) from exc

            owner_bot, rec = self.state_machine.resolve_approval(
                node_id,
                approval_id,
                decision=str(decision_model.decision),
            )
            with self._lock:
                self._resolved_adapter_approvals[approval_id] = node_id
            self.ledger.append(
                command="botbod_ask_approval",
                params={
                    "approval_id": approval_id,
                    "interaction_id": decision_model.interaction_id,
                    "nonce_token": decision_model.nonce_token,
                    "node_id": node_id,
                    "bot_id": expected_bot,
                    "decision": str(decision_model.decision),
                    "source": decision_model.to_security_source(),
                },
                layer1="confirm",
                layer2="allow",
                final="allow" if str(decision_model.decision) == "approve" else "block",
                reason=f"适配器发起物理审批裁决={decision_model.decision}",
            )
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=node_id,
                    bot_id=owner_bot,
                    payload={"state": rec.to_state.value, "detail": rec.reason},
                )
            )
        else:
            try:
                self.approval_gate.resolve(
                    approval_id=decision_model.approval_id,
                    node_id=node_id,
                    decision=str(decision_model.decision),
                    interaction_id=decision_model.interaction_id,
                    nonce_token=decision_model.nonce_token,
                    source=decision_model.to_security_source(),
                    selected_option_index=selected_option_index,
                    selected_option_label=selected_option_label,
                )
            except SecurityPolicyError as exc:
                raise CoreError(
                    CoreErrorCode.APPROVAL_FAILED,
                    f"[{exc.internal_code}] {exc.message}",
                    node_id=node_id,
                    http_status=exc.http_status,
                    retryable=exc.retryable,
                    security_error_code=exc.internal_code,
                    detail={"security_error_code": str(exc.internal_code)},
                    cause=exc,
                ) from exc

            if self.state_machine.has_pending_approval(node_id, approval_id=approval_id):
                owner_bot, rec = self.state_machine.resolve_approval(
                    node_id,
                    approval_id,
                    decision=str(decision_model.decision),
                )
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="agent_status",
                        node_id=node_id,
                        bot_id=owner_bot,
                        payload={"state": rec.to_state.value, "detail": rec.reason},
                    )
                )

        if owner_bot and owner_bot in self.router.loaded_plugins:
            if origin_type == "adapter":
                try:
                    await self.router.submit_approval(owner_bot, approval_id, decision_model)
                except Exception as exc:  # noqa: BLE001
                    raise CoreError(
                        CoreErrorCode.APPROVAL_FAILED,
                        f"向发起适配器 {owner_bot} 回传审批结果失败: {exc}",
                        node_id=node_id,
                        bot_id=owner_bot,
                        cause=exc,
                    ) from exc
            elif notify_adapter:
                proxy = self.router.get_proxy(owner_bot)
                raw_adapter = proxy.adapter
                private_pending = getattr(raw_adapter, "_pending_approvals", None)
                if isinstance(private_pending, Mapping) and approval_id not in private_pending:
                    logger.debug(
                        "MCP 发起审批 %s 跳过向仅维护内部挂起表的适配器 %s 外部回传",
                        approval_id,
                        owner_bot,
                    )
                else:
                    reg_session_fn = getattr(raw_adapter, "register_approval_session", None)
                    if (
                        callable(reg_session_fn)
                        and getattr(raw_adapter, "_config_violation", None) is None
                    ):
                        existing_approvals = getattr(raw_adapter, "_approvals", None)
                        if not (
                            isinstance(existing_approvals, Mapping)
                            and approval_id in existing_approvals
                        ):
                            raw_cfg = getattr(raw_adapter, "config", None)
                            cfg_sid = (
                                getattr(raw_cfg, "subscribe_session_id", None)
                                if raw_cfg is not None
                                else None
                            )
                            safe_sid = self._sanitize_adapter_session_id(
                                recorded_session or cfg_sid,
                                node_id,
                            )
                            try:
                                reg_session_fn(approval_id, safe_sid)
                            except Exception as reg_exc:  # noqa: BLE001
                                logger.debug(
                                    "为适配器 %s 预登记 MCP 审批会话跳过: %s",
                                    owner_bot,
                                    reg_exc,
                                )
                    try:
                        await self.router.submit_approval(owner_bot, approval_id, decision_model)
                    except Exception as exc:  # noqa: BLE001
                        err_code = getattr(exc, "code", None)
                        if str(err_code) in {
                            str(AdapterErrorCode.APPROVAL_EXPIRED),
                            str(AdapterErrorCode.BRIDGE_DISCONNECTED),
                        }:
                            logger.debug(
                                "MCP 审批 %s 向适配器 %s 同步回执被预期跳过 (%s): %s",
                                approval_id,
                                owner_bot,
                                err_code,
                                exc,
                            )
                        else:
                            logger.warning(
                                "向适配器 %s 同步 MCP 审批结果失败已记录: %s",
                                owner_bot,
                                exc,
                            )

        resolved_bot = owner_bot or (approval_origin[1] if approval_origin is not None else None)
        self._notify_approval_resolved(
            approval_id=decision_model.approval_id,
            interaction_id=decision_model.interaction_id,
            node_id=node_id,
            bot_id=resolved_bot,
            decision=str(decision_model.decision),
            source=decision_model.to_security_source(),
            selected_option_index=decision_model.selected_option_index,
            selected_option_label=decision_model.selected_option_label,
            decided_at_ms=decision_model.decided_at_ms,
        )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def synthesize_tts_for_message(
        self,
        message_id: str,
        text: str,
        *,
        node_id: str | None = None,
        bot_id: str | None = None,
        output_format: str = "mp3",
        sample_rate_hz: int = 24000,
        session_id: str | None = None,
        turn_id: str | None = None,
        voice_id: str | None = None,
        wait_for_completion: bool = False,
    ) -> str:
        """合成消息级 TTS 流至 TtsStreamStore，供南向网关 /api/voice/tts-stream 拉取。"""
        effective_bot = bot_id or (self.router.get_active_bot(node_id) if node_id else None)
        if node_id and effective_bot:
            try:
                cur_st = self.state_machine.get_state(node_id, effective_bot)
                if cur_st != TerminalState.OFFLINE:
                    self.state_machine.transition(
                        node_id,
                        effective_bot,
                        TerminalState.SPEAKING,
                        reason="tts_stream_started",
                        turn_id=turn_id,
                        allow_same=True,
                    )
            except CoreError:
                pass
        self._track_tts_stream(node_id, message_id, session_id, turn_id)
        mid = await self.media.synthesize_to_store(
            message_id,
            text,
            voice_id=voice_id,
            output_format=output_format,
            sample_rate_hz=sample_rate_hz,
            session_id=session_id,
            turn_id=turn_id,
            wait_for_completion=wait_for_completion,
        )
        if node_id:
            with contextlib.suppress(MediaPipelineError):
                entry = self.media.tts_store.get_entry(mid)
                if entry.node_id is None:
                    entry.node_id = node_id
        return mid

    def supports_botbod_extensions(self, node_id: str) -> bool:
        """判断设备是否支持 botbod.* 扩展指令集。"""
        return self.registry.supports_botbod_extensions(node_id)

    def get_extension_fallback_plan(self, node_id: str) -> ExtensionFallbackPlan:
        """计算针对上游原版与扩展固件的切换与物理审批投递策略。"""
        supports = self.registry.supports_botbod_extensions(node_id)
        return ExtensionFallbackPlan(
            node_id=node_id,
            supports_extensions=supports,
            switch_strategy="botbod_command" if supports else "virtual_vms",
            approval_strategy="botbod_command" if supports else "options_widget",
        )

    def subscribe_events(
        self,
        *,
        node_id: str | None = None,
        session_id: str | None = None,
        bot_id: str | None = None,
        event_types: Iterable[str] | None = None,
    ) -> EventSubscription:
        """向事件总线注册南向或观察订阅句柄。"""
        return self.event_bus.subscribe(
            node_id=node_id,
            session_id=session_id,
            bot_id=bot_id,
            event_types=event_types,
            is_device_channel=bool(node_id),
        )

    async def submit_device_result(
        self,
        *,
        node_id: str,
        invoke_id: str,
        ok: bool,
        payload: Mapping[str, Any] | None = None,
        error: Mapping[str, Any] | None = None,
    ) -> None:
        """南向回传 device.result，严格校验归属节点后解除拍照或传感器等待中的 Future。"""
        with self._lock:
            entry = self._pending_invokes.get(invoke_id)
        if entry is None:
            return
        owner_node, fut = entry
        if owner_node != node_id:
            logger.warning(
                "安全告警：拒绝跨设备越权回传 device.result (invoke_id=%s submitter=%s owner=%s)",
                invoke_id,
                node_id,
                owner_node,
            )
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"设备 {node_id} 无权回传属于节点 {owner_node} 的控制调用 {invoke_id}",
                node_id=node_id,
            )
        if fut.done():
            return
        if ok:
            fut.set_result(dict(payload or {}))
        else:
            err_msg = sanitize_core_text(
                str((error or {}).get("message") or "device_invoke failed"),
                max_chars=512,
                fallback="device_invoke failed",
            )
            fut.set_exception(
                CoreError(
                    CoreErrorCode.DEVICE_INVOKE_TIMEOUT,
                    err_msg,
                    node_id=node_id,
                )
            )

    async def handle_adapter_webhook(
        self,
        bot_id: str,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> dict[str, Any]:
        """将网关收到的适配器入站 Webhook 转发至对应托管代理并规范解包。"""
        res = await self.router.handle_webhook(bot_id, headers, raw_body)
        return normalize_webhook_response(res)

    # ------------------------------------------------------------------
    # 面向 M2-5 远端物理 MCP 服务（mcp_server）的统一物理执行接口
    # ------------------------------------------------------------------

    async def mcp_list_devices(
        self,
        *,
        include_offline: bool = False,
        include_guide: bool = False,
        bot_id: str | None = None,
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """执行策略与审计后返回严格脱敏的设备公开摘要列表。"""
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_list_devices",
                bot_id=bot_id,
                params={"include_offline": include_offline, "include_guide": include_guide},
                user_request=user_request,
            )
        )
        devices = await self.registry.alist_devices(
            include_offline=include_offline,
            include_guide=include_guide,
            bot_id=bot_id,
        )
        return {
            "devices": [d.model_dump(mode="json", exclude_none=True) for d in devices],
            "audit_entry_hash": decision.audit_entry_hash,
        }

    def mark_task_tts_delivered(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        task_id: str | None = None,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        """登记指定轮次/任务已通过主动播报路径发声，避免 task_done 自动朗读造成双重播报。"""
        clean_node = (node_id or "").strip()
        clean_bot = (bot_id or "").strip()
        if not clean_node or not clean_bot:
            return
        resolved_turn = (turn_id or "").strip() or None
        with self._lock:
            if task_id and task_id in self._task_to_context:
                _mapped_node, _mapped_bot, mapped_turn, _mapped_sess = self._task_to_context[
                    task_id
                ]
                resolved_turn = resolved_turn or mapped_turn
            keys = {
                (clean_node, clean_bot, k)
                for k in (resolved_turn, task_id, session_id)
                if isinstance(k, str) and k.strip()
            }
            for key in keys:
                self._turn_had_tts[key] = True
                self._turn_had_tts.move_to_end(key)
                while len(self._turn_had_tts) > 512:
                    self._turn_had_tts.popitem(last=False)

    def _has_real_tts_engine(self) -> bool:
        """判断当前激活的 TTS 引擎是否为真实人声引擎（非离线测试桩）。"""
        from botbod_hub.media.engines import DeterministicStubTtsEngine

        try:
            engine = self.media.engines.get_tts()
        except MediaPipelineError:
            return False
        return not isinstance(engine, DeterministicStubTtsEngine)

    @staticmethod
    def _pop_ready_tts_sentences(
        buffer_text: str,
        *,
        min_chars: int = 8,
        soft_clause_threshold: int = 48,
        soft_clause_min_chars: int = 20,
    ) -> tuple[list[str], str]:
        """按中英文句末标点（及超长句次级停顿）切分流式句子，实现边吐字边合成 TTS。"""
        sentences: list[str] = []
        remaining = buffer_text
        boundary_chars = "。！？!?；;\n"
        clause_chars = "，,、：:"
        while remaining:
            split_idx = -1
            n = len(remaining)
            for idx, ch in enumerate(remaining):
                if (idx + 1) < min_chars:
                    continue
                if ch in boundary_chars:
                    split_idx = idx
                    break
                # 英文句号：仅在后接空白或位于缓冲末尾且非数字小数点/缩写时切分
                if ch == ".":
                    prev_ch = remaining[idx - 1] if idx > 0 else ""
                    next_ch = remaining[idx + 1] if (idx + 1) < n else ""
                    if (
                        not (prev_ch.isdigit() and next_ch.isdigit())
                        and (next_ch == "" or next_ch.isspace())
                        and not (idx >= 2 and prev_ch.isalpha() and remaining[idx - 2] == ".")
                    ):
                        split_idx = idx
                        break
            # 若无句末标点但缓冲已较长，允许在逗号/冒号处柔和分段降低首字延迟
            if split_idx < 0 and n >= soft_clause_threshold:
                for idx, ch in enumerate(remaining):
                    if (idx + 1) >= soft_clause_min_chars and ch in clause_chars:
                        split_idx = idx
                        break
            if split_idx < 0:
                break
            chunk = remaining[: split_idx + 1].strip()
            remaining = remaining[split_idx + 1 :].lstrip()
            if chunk:
                sentences.append(chunk)
        return sentences, remaining

    async def _synthesize_and_publish_auto_tts(
        self,
        *,
        text: str,
        node_id: str,
        bot_id: str,
        session_id: str,
        turn_id: str | None,
        task_id: str | None,
        final: bool,
        source: str,
    ) -> None:
        """合成单句或完整自动朗读语音并推送至目标硬件事件总线。"""
        clean = (text or "").strip()
        if not clean:
            return
        if turn_id and self._is_turn_cancelled_any(node_id, bot_id, turn_id):
            return
        try:
            synthesized = await self.media.synthesize(
                clean,
                output_format="wav",
                sample_rate_hz=16000,
            )
            # 合成耗时返回后再次复查取消状态，严禁旧回合音频复播
            if turn_id and self._is_turn_cancelled_any(node_id, bot_id, turn_id):
                return
            msg_id = f"tts-{uuid.uuid4().hex[:12]}"
            await self.media.tts_store.put_bytes(
                msg_id,
                synthesized.audio_bytes,
                mime_type=synthesized.mime_type,
                codec=synthesized.codec,
                engine_id=synthesized.engine_id,
                session_id=session_id,
                turn_id=turn_id,
                node_id=node_id,
            )
            self._track_tts_stream(node_id, msg_id, session_id, turn_id)
            tracer_auto = getattr(self, "voice_tracer", None)
            if tracer_auto is not None and turn_id:
                tracer_auto.mark_stage(
                    turn_id,
                    "tts_ready",
                    node_id=node_id,
                    bot_id=bot_id,
                    message_id=msg_id,
                )
            cue = resolve_speech_cue(clean)
            await self.event_bus.apublish(
                HubEvent(
                    event_type="tts_audio",
                    node_id=node_id,
                    bot_id=bot_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    task_id=task_id,
                    payload={
                        "mime_type": synthesized.mime_type,
                        "chunk_b64": base64.b64encode(synthesized.audio_bytes).decode("ascii"),
                        "final": final,
                        "message_id": msg_id,
                        "text": clean,
                        "source": source,
                        "engine_id": synthesized.engine_id,
                        "avatar_cue": cue,
                    },
                )
            )
        except MediaPipelineError:
            pass

    async def mcp_speak(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        text: str,
        urgency: str = "normal",
        volume_pct: int = 70,
        voice_id: str | None = None,
        emotion: str | None = None,
        gesture: str | None = None,
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验策略、DND 豁免与音量限幅后，合成 TTS 音频流并向终端播报。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        cue = resolve_speech_cue(
            text,
            emotion=emotion,
            gesture=gesture,
            urgency=urgency,
        )
        policy_params: dict[str, Any] = {
            "text": text,
            "urgency": urgency,
            "volume_pct": volume_pct,
        }
        if emotion is not None:
            policy_params["emotion"] = emotion
        if gesture is not None:
            policy_params["gesture"] = gesture
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_speak",
                node_id=target_node,
                bot_id=bot_id,
                params=policy_params,
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_speak:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止语音播报",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        applied_vol = int(decision.applied_params.get("applied_volume_pct", volume_pct))
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        message_id = f"tts-{uuid.uuid4().hex[:12]}"
        speak_session_id = f"mcp-speak-{target_node}"

        tracer_spk = getattr(self, "voice_tracer", None)
        if tracer_spk is not None:
            tracer_spk.start_trace(
                node_id=target_node,
                bot_id=effective_bot,
                turn_id=message_id,
                lang=self.get_node_lang(target_node, default=""),
            )
            tracer_spk.mark_stage(
                message_id, "capture_end", node_id=target_node, bot_id=effective_bot
            )
            tracer_spk.mark_stage(message_id, "stt_done", node_id=target_node, bot_id=effective_bot)
            tracer_spk.mark_stage(
                message_id, "first_token", node_id=target_node, bot_id=effective_bot
            )

        # 真实 TTS 引擎直出 16kHz 单声道 WAV 供硬件无损直放；离线桩维持 MP3 兼容旧测试契约
        use_real_tts = self._has_real_tts_engine()
        target_fmt = "wav" if use_real_tts else "mp3"
        target_sr = 16000 if use_real_tts else 24000
        synthesized = await self.media.synthesize(
            text,
            voice_id=voice_id,
            output_format=target_fmt,
            sample_rate_hz=target_sr,
        )
        if tracer_spk is not None:
            tracer_spk.mark_stage(
                message_id,
                "tts_ready",
                node_id=target_node,
                bot_id=effective_bot,
                engine_id=synthesized.engine_id,
            )
        self._track_tts_stream(target_node, message_id, speak_session_id, None)
        await self.media.tts_store.put_bytes(
            message_id,
            synthesized.audio_bytes,
            mime_type=synthesized.mime_type,
            codec=synthesized.codec,
            engine_id=synthesized.engine_id,
            session_id=speak_session_id,
            node_id=target_node,
        )

        if self.state_machine.get_state(target_node) != TerminalState.OFFLINE:
            try:
                self.state_machine.transition(
                    target_node,
                    effective_bot,
                    TerminalState.SPEAKING,
                    reason="mcp_speak",
                    allow_same=True,
                )
            except CoreError:
                pass

        tts_event = HubEvent(
            event_type="tts_audio",
            node_id=target_node,
            bot_id=effective_bot,
            payload={
                "mime_type": synthesized.mime_type,
                "chunk_b64": base64.b64encode(synthesized.audio_bytes).decode("ascii"),
                "final": True,
                "message_id": message_id,
                "text": text,
                "applied_volume_pct": applied_vol,
                "urgency": urgency,
                "source": "mcp_speak",
                "engine_id": synthesized.engine_id,
                "avatar_cue": cue,
            },
        )
        if callable(getattr(self.event_bus, "apublish_with_report", None)):
            pub_report = await self.event_bus.apublish_with_report(tts_event)
            for evicted_ev in pub_report.evicted_events:
                evicted_mid = str((evicted_ev.payload or {}).get("message_id") or "").strip()
                if evicted_mid and getattr(self, "delivery_tracker", None) is not None:
                    self.delivery_tracker.mark_evicted(
                        evicted_mid,
                        reason="tts_queue_overflow_evicted",
                    )
            has_receiver = pub_report.matched_node_subscribers > 0
            node_dropped_new = getattr(
                pub_report, "dropped_node_new_count", pub_report.dropped_new_count
            )
            had_overflow = pub_report.overflow_node_deliveries > 0 or node_dropped_new > 0
            delivered_ok = (
                has_receiver and pub_report.clean_node_deliveries > 0 and not had_overflow
            )
            active_consumer_present = pub_report.active_node_consumers > 0
            if not has_receiver:
                delivery_stage = DeliveryStage.NO_RECEIVER
                detail_msg = "no_active_node_subscriber"
            elif node_dropped_new > 0:
                delivery_stage = DeliveryStage.DROPPED
                detail_msg = "subscriber_queue_dropped_newest"
            elif pub_report.overflow_node_deliveries > 0:
                delivery_stage = DeliveryStage.OVERFLOWED
                detail_msg = "subscriber_queue_overflow_evicted_oldest"
            else:
                delivery_stage = DeliveryStage.QUEUED
                detail_msg = "queued_for_device_gateway"
            if getattr(self, "delivery_tracker", None) is not None:
                self.delivery_tracker.record(
                    message_id=message_id,
                    node_id=target_node,
                    bot_id=effective_bot,
                    kind="speak",
                    stage=delivery_stage,
                    matched_subscribers=pub_report.matched_node_subscribers,
                    overflow_count=pub_report.overflow_node_deliveries + node_dropped_new,
                    detail=detail_msg,
                )
        else:
            await self.event_bus.apublish(tts_event)
            delivered_ok = True
            active_consumer_present = True
            delivery_stage = DeliveryStage.QUEUED

        # 修复状态机双重矛盾：
        # 1. 无接收端或队列溢出丢弃（not delivered_ok）：立即从 SPEAKING 回滚至 IDLE，严禁永久卡死；
        # 2. 有接收端干净入队且终端声明支持真实硬件播放完成回执（audio_played_ack=true）：
        #    保持 SPEAKING 状态，等待硬件上报 audio.played 或停声后，
        #    再由 confirm_delivery_receipt 推回 IDLE；
        # 3. 仅对不具备播放完成回执能力的旧式无回执终端在入队后兼容回落 IDLE。
        target_dev = self.registry.get_device(target_node)
        dev_caps_extra = (
            getattr(getattr(target_dev, "capabilities", None), "extra", None)
            if target_dev is not None
            else None
        )
        expects_hw_played_ack = bool(
            isinstance(dev_caps_extra, Mapping)
            and (
                dev_caps_extra.get("audio_played_ack") is True
                or dev_caps_extra.get("playout_receipt") is True
            )
        )
        cur_sm_state = self.state_machine.get_state(target_node, effective_bot)
        if not delivered_ok:
            if cur_sm_state == TerminalState.SPEAKING:
                with contextlib.suppress(CoreError):
                    self.state_machine.transition(
                        target_node,
                        effective_bot,
                        TerminalState.IDLE,
                        reason="mcp_speak_not_delivered",
                        allow_same=True,
                    )
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="agent_status",
                        node_id=target_node,
                        bot_id=effective_bot,
                        payload={
                            "state": TerminalState.IDLE.value,
                            "detail": "mcp_speak_not_delivered",
                            "message_id": message_id,
                        },
                    )
                )
        elif (
            active_consumer_present
            and not expects_hw_played_ack
            and cur_sm_state == TerminalState.SPEAKING
        ):
            try:
                self.state_machine.transition(
                    target_node,
                    effective_bot,
                    TerminalState.IDLE,
                    reason="mcp_speak_completed",
                    allow_same=True,
                )
            except CoreError:
                pass
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=target_node,
                    bot_id=effective_bot,
                    payload={
                        "state": TerminalState.IDLE.value,
                        "detail": "mcp_speak_completed",
                    },
                )
            )
        return {
            "delivered": delivered_ok,
            "delivery_status": str(delivery_stage),
            "node_id": target_node,
            "message_id": message_id,
            "applied_volume_pct": applied_vol,
            "duration_ms_est": synthesized.duration_ms,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
            "emotion": cue["emotion"],
            "gesture": cue["gesture"],
            "avatar_cue": cue,
        }

    def _register_interactive_card(
        self,
        *,
        card_id: str,
        node_id: str,
        bot_id: str,
        session_id: str | None,
        actions: Sequence[Any],
        ttl_seconds: int = 120,
        widget_id: str | None = None,
        message_id: str | None = None,
        interaction_id: str | None = None,
    ) -> None:
        """登记带交互按钮的卡片上下文（有界 TTL），供 ui.state 回传映射为 origin_widget。"""
        clean_card = str(card_id or "").strip()
        if not clean_card or not node_id or not bot_id:
            return
        parsed_actions: list[tuple[str, str]] = []
        for idx, item in enumerate(list(actions)[:8]):
            if isinstance(item, Mapping):
                aid = str(item.get("action_id") or f"opt_{idx}").strip()
                lbl = str(item.get("label") or "").strip()
                if aid and lbl:
                    parsed_actions.append((aid, lbl))
        if not parsed_actions:
            return
        valid_iid = (
            interaction_id
            if interaction_id and _UUID4_STRICT_RE.fullmatch(interaction_id)
            else str(uuid.uuid4())
        )
        now = time.monotonic()
        bounded_ttl = max(5, min(int(ttl_seconds or 120), 3600))
        with self._lock:
            expired = [k for k, v in self._interactive_cards.items() if v["expires_at"] < now]
            for k in expired:
                self._interactive_cards.pop(k, None)
            self._interactive_cards[clean_card] = {
                "card_id": clean_card,
                "node_id": node_id,
                "bot_id": bot_id,
                "session_id": session_id,
                "widget_id": (widget_id or clean_card)[:79],
                "message_id": message_id[:79] if message_id else None,
                "interaction_id": valid_iid,
                "actions": parsed_actions,
                "expires_at": now + bounded_ttl,
            }
            self._interactive_cards.move_to_end(clean_card)
            while len(self._interactive_cards) > 512:
                self._interactive_cards.popitem(last=False)

    async def _on_internal_ui_state_event(self, event: HubEvent) -> None:
        """消费南向网关回投的 ui_state 内部事件：处理主动通知回执/圆屏已阅确认及按钮卡片交互。"""
        payload = event.payload or {}
        widget_id = str(payload.get("widget_id") or "").strip()
        card_id = str(payload.get("card_id") or "").strip()
        ui_state = str(payload.get("state") or "").strip().lower()
        node_id = str(event.node_id or payload.get("node_id") or "").strip()

        # P1-3：处理固件上报的 proactive.notice 到达、静默展示与用户已阅确认回执，
        # 闭环回写 jobs.notify_fact 与 user_ack
        if widget_id == "proactive.notice" and node_id and getattr(self, "jobs", None) is not None:
            job_id = str(payload.get("job_id") or "").strip()
            cmd_id = str(payload.get("command_id") or "").strip()
            raw_gen = payload.get("generation")
            gen_val = (
                int(raw_gen)
                if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 0
                else None
            )
            selected_action_id = str(payload.get("selected_action_id") or "").strip().lower()
            is_user_ack = (
                ui_state == "acknowledged"
                or ui_state == "dismissed"
                or (
                    ui_state == "interacted"
                    and selected_action_id in {"proactive_ack", "ack", "mark_read", "acknowledged"}
                )
            )
            if is_user_ack:
                if job_id:
                    ack_text = str(payload.get("ack_text") or "圆屏已阅")[:128]
                    with contextlib.suppress(Exception):
                        self.jobs.record_user_ack(
                            job_id,
                            ack_text=ack_text,
                            ack_node_id=node_id,
                        )
                return
            if job_id and cmd_id:
                with contextlib.suppress(Exception):
                    job = self.jobs.get_job(job_id)
                    cmd = self.jobs.get_command(cmd_id)
                    if job is not None and cmd is not None:
                        eff_gen = (
                            gen_val if (gen_val is not None and gen_val > 0) else cmd.generation
                        )
                        seq = cmd.last_receipt_seq + 1
                        if job.status == JobStatus.ACCEPTED and cmd.status == OutboxStatus.PENDING:
                            self.jobs.mark_command_dispatched(cmd_id)
                            job = self.jobs.get_job(job_id) or job
                        if job.status == JobStatus.DISPATCHED:
                            self.jobs.apply_receipt(
                                job_id=job_id,
                                command_id=cmd_id,
                                node_id=node_id,
                                generation=eff_gen,
                                receipt_seq=seq,
                                kind=ReceiptKind.RECEIVED,
                                detail=f"proactive_ui_{ui_state or 'received'}",
                            )
                            seq += 1
                            job = self.jobs.get_job(job_id) or job
                        if job.status == JobStatus.DEVICE_RECEIVED:
                            self.jobs.apply_receipt(
                                job_id=job_id,
                                command_id=cmd_id,
                                node_id=node_id,
                                generation=eff_gen,
                                receipt_seq=seq,
                                kind=ReceiptKind.STARTED,
                                detail=f"proactive_ui_{ui_state or 'shown'}",
                            )
                            seq += 1
                            job = self.jobs.get_job(job_id) or job
                        is_silent_only = bool(
                            payload.get("silent_only", False)
                            or job.notify_fact.silent_only
                            or ui_state == "silent_badge"
                        )
                        if job.status == JobStatus.RUNNING and is_silent_only:
                            self.jobs.apply_receipt(
                                job_id=job_id,
                                command_id=cmd_id,
                                node_id=node_id,
                                generation=eff_gen,
                                receipt_seq=seq,
                                kind=ReceiptKind.COMPLETED,
                                detail=f"proactive_ui_{ui_state or 'shown'}",
                            )
            return

        if not card_id or not node_id:
            return
        if ui_state in {"dismissed", "expired"}:
            with self._lock:
                entry = self._interactive_cards.get(card_id)
                if entry is not None and entry.get("node_id") == node_id:
                    self._interactive_cards.pop(card_id, None)
            return
        if ui_state != "interacted":
            return

        selected_action_id = str(payload.get("selected_action_id") or "").strip()
        if not selected_action_id:
            return

        now = time.monotonic()
        with self._lock:
            entry = self._interactive_cards.get(card_id)
            if entry is None:
                return
            if entry.get("node_id") != node_id:
                return
            if entry["expires_at"] < now:
                self._interactive_cards.pop(card_id, None)
                return
            entry_bot = str(entry.get("bot_id") or "").strip()
            active_bot = self.router.get_active_bot(node_id)
            if (
                not entry_bot
                or entry_bot not in self.router.loaded_plugins
                or (active_bot is not None and active_bot != entry_bot)
            ):
                # 活跃 Bot 已切换或原 Bot 已卸载，丢弃滞后旧卡片交互，严防跨 Bot 串台
                self._interactive_cards.pop(card_id, None)
                return
            actions: list[tuple[str, str]] = list(entry.get("actions") or [])
            matched_idx: int | None = None
            matched_label: str | None = None
            for idx, (aid, lbl) in enumerate(actions):
                if aid == selected_action_id:
                    matched_idx = idx
                    matched_label = lbl
                    break
            if matched_idx is None or matched_label is None:
                return
            self._interactive_cards.pop(card_id, None)

        origin = OriginWidget(
            widget_id=str(entry["widget_id"]),
            interaction_id=str(entry["interaction_id"]),
            option_index=matched_idx,
            message_id=entry.get("message_id"),
        )
        turn_req = TurnRequest(
            turn_id=f"ui-{uuid.uuid4().hex[:12]}",
            node_id=node_id,
            bot_id=str(entry["bot_id"]),
            session_id=entry.get("session_id"),
            modality=TurnModality.TEXT,
            text=matched_label,
            origin_widget=origin,
        )
        try:
            await self.submit_turn(turn_req)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "ui.state 按钮交互 (card_id=%s) 派发回合失败: %s",
                card_id,
                exc,
            )

    async def mcp_show_card(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        title: str,
        body: str,
        urgency: str = "normal",
        ttl_seconds: int = 120,
        actions: Sequence[Mapping[str, str]] | None = None,
        template: str | None = None,
        structured_data: Mapping[str, Any] | None = None,
        label: str | None = None,
        duration_ms: int | None = None,
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验策略与频控后下发卡片；设备支持模板点分命令时走 device.invoke，否则回退 ui.card。"""
        if actions is not None:
            for item in actions:
                act_label = str(item.get("label", ""))
                if not act_label or len(act_label.encode("utf-8")) > 191:
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.POLICY_BLOCKED,
                        "卡片按钮 label 必须非空且不超过 191 UTF-8 字节",
                        node_id=node_id,
                    )
        norm_template: str | None = None
        if isinstance(template, str) and template.strip():
            raw_tpl = template.strip().lower()
            if raw_tpl == "card":
                raw_tpl = "briefing"
            if raw_tpl not in {"briefing", "weather", "score"}:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"不支持的卡片模板类型: {template!r}（仅支持 briefing/weather/score）",
                    node_id=node_id,
                )
            norm_template = raw_tpl

        clean_structured: dict[str, Any] | None = None
        if structured_data is not None:
            clean_structured = dict(structured_data)
            if len(json.dumps(clean_structured, ensure_ascii=False).encode("utf-8")) > 1800:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    "结构化卡片载荷超出单帧安全字节上限",
                    node_id=node_id,
                )

        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        policy_params: dict[str, Any] = {
            "title": title,
            "body": body,
            "urgency": urgency,
            "ttl_seconds": ttl_seconds,
            "actions": [dict(a) for a in actions] if actions else [],
        }
        if norm_template is not None:
            policy_params["template"] = norm_template
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_show_card",
                node_id=target_node,
                bot_id=bot_id,
                params=policy_params,
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_display:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止屏幕展示卡片",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        card_id = f"card-{uuid.uuid4().hex[:12]}"
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        bounded_ttl = (
            max(5, min(int(ttl_seconds), 3600))
            if isinstance(ttl_seconds, int) and not isinstance(ttl_seconds, bool)
            else 120
        )
        bounded_duration = (
            max(1000, min(int(duration_ms), 120_000))
            if isinstance(duration_ms, int) and not isinstance(duration_ms, bool)
            else max(1000, min(bounded_ttl * 1000, 120_000))
        )

        # P1：依据目标设备 capabilities.supported_commands 分流点分全屏卡或回退 ui.card
        rec = self.registry.get_device(target_node)
        supported_cmds = rec.supported_commands if rec is not None else frozenset()
        template_to_cmd = {
            "briefing": "display.show_card",
            "weather": "display.show_weather",
            "score": "display.show_score",
        }
        dot_cmd = template_to_cmd.get(norm_template or "")
        if dot_cmd and dot_cmd in supported_cmds and not actions:
            invoke_params: dict[str, Any] = {}
            if clean_structured is not None:
                for sk, sv in clean_structured.items():
                    invoke_params[sk] = (
                        _CTRL_TEXT_RE.sub(" ", sv).strip() if isinstance(sv, str) else sv
                    )
            if dot_cmd == "display.show_card":
                invoke_params.setdefault("title", self._truncate_utf8_text(title, max_bytes=64))
                invoke_params.setdefault(
                    "body", self._truncate_utf8_text(body, max_bytes=512, preserve_newlines=True)
                )
                if label and "label" not in invoke_params:
                    invoke_params["label"] = self._truncate_utf8_text(label, max_bytes=24)
            invoke_params.setdefault("duration_ms", bounded_duration)
            # 严格校验合并后最终参数 JSON 不超过 C99 BBP_RAW_JSON_BUF_SIZE (2048 B) 安全上限
            encoded_invoke_params = json.dumps(invoke_params, ensure_ascii=False).encode("utf-8")
            if len(encoded_invoke_params) > 1900:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"结构化卡片载荷 ({len(encoded_invoke_params)}B) 超过终端 2048B 帧上限",
                    node_id=target_node,
                )
            res = await self._dispatch_device_invoke(
                node_id=target_node,
                bot_id=effective_bot,
                command=dot_cmd,
                params=invoke_params,
                timeout_s=15.0,
            )
            return {
                "delivered": True,
                "shown": True,
                "card_id": card_id,
                "node_id": target_node,
                "command": dot_cmd,
                "device_result": res,
                "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
            }

        card_payload: dict[str, Any] = {
            "card_id": card_id,
            "title": title,
            "body": body,
            "urgency": urgency,
            "ttl_seconds": ttl_seconds,
            "actions": [dict(a) for a in actions] if actions else [],
        }
        if norm_template is not None:
            card_payload["template"] = norm_template
        if clean_structured is not None:
            card_payload["structured_data"] = clean_structured
        if actions:
            self._register_interactive_card(
                card_id=card_id,
                node_id=target_node,
                bot_id=effective_bot,
                session_id=None,
                actions=actions,
                ttl_seconds=ttl_seconds,
            )
        await self.event_bus.apublish(
            HubEvent(
                event_type="assistant_card",
                node_id=target_node,
                bot_id=effective_bot,
                payload=card_payload,
            )
        )
        return {
            "delivered": True,
            "card_id": card_id,
            "node_id": target_node,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }

    async def mcp_show_image(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        data_b64: str | None = None,
        url: str | None = None,
        mime_type: str | None = None,
        duration_ms: int = 8000,
        urgency: str = "normal",
        user_request: str | None = None,
        net_guard_kwargs: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """校验防 SSRF/体积/像素炸弹并按屏转码为 <=64 KiB Baseline JPEG，经受控短链推屏。"""
        has_b64 = isinstance(data_b64, str) and bool(data_b64.strip())
        has_url = isinstance(url, str) and bool(url.strip())
        if has_b64 == has_url:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                "botbod_show_image 必须且仅能提供 data_b64 或 url 二者之一",
                node_id=node_id,
            )

        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        # 严格使用 data_b64 与脱敏 url_summary 入参策略引擎，确保审计账本绝不落明文图或外链凭据
        policy_params: dict[str, Any] = {
            "urgency": urgency,
            "duration_ms": duration_ms,
        }
        if has_b64:
            policy_params["data_b64"] = data_b64
            if mime_type:
                policy_params["mime_type"] = mime_type
        else:
            policy_params["url_summary"] = summarize_url_for_audit(str(url))

        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_show_image",
                node_id=target_node,
                bot_id=bot_id,
                params=policy_params,
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        rec = self.registry.get_device(target_node)
        if rec is None or not rec.online or rec.unregistered:
            raise CoreError(
                CoreErrorCode.DEVICE_OFFLINE,
                f"目标物理设备 {target_node} 当前离线或未注册",
                node_id=target_node,
                bot_id=effective_bot,
            )
        if "display.show_image" not in rec.supported_commands:
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"unsupported_capability: 设备 {target_node} 未声明支持 display.show_image",
                node_id=target_node,
                bot_id=effective_bot,
            )

        download_ms = 0
        if has_url:
            try:
                fetch_res = await safe_fetch_remote_image(
                    str(url).strip(),
                    audit_ledger=self.ledger,
                    audit_node_id=target_node,
                    audit_bot_id=effective_bot,
                    **dict(net_guard_kwargs or {}),
                )
            except NetGuardError as exc:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"[{exc.code}] {exc.message}",
                    node_id=target_node,
                ) from exc
            raw_bytes = fetch_res.data
            download_ms = fetch_res.download_ms
        else:
            try:
                raw_bytes = base64.b64decode(str(data_b64).strip(), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"图片 data_b64 编码非法: {exc}",
                    node_id=target_node,
                ) from exc
            if len(raw_bytes) > MAX_RAW_IMAGE_BYTES:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"原始图片大小 ({len(raw_bytes)} 字节) 超过 6 MiB 上限",
                    node_id=target_node,
                )

        target_w = rec.screen.width if (rec.screen.has_screen and rec.screen.width > 0) else 466
        target_h = rec.screen.height if (rec.screen.has_screen and rec.screen.height > 0) else 466
        try:
            prepared = await asyncio.to_thread(
                prepare_display_image,
                raw_bytes,
                target_width=target_w,
                target_height=target_h,
            )
        except MediaPipelineError as exc:
            raise CoreError(
                CoreErrorCode.INVALID_TURN_CONTEXT,
                exc.message,
                node_id=target_node,
                bot_id=effective_bot,
                cause=exc,
            ) from exc

        sha256, _ref = self.media.stage_media_bytes(
            prepared.jpeg_bytes,
            mime_type=prepared.mime_type,
        )
        tok = self.media.issue_staged_download_ticket(
            node_id=target_node,
            sha256=sha256,
            ttl_seconds=60.0,
        )
        bounded_duration = (
            max(1000, min(int(duration_ms), 120_000))
            if isinstance(duration_ms, int) and not isinstance(duration_ms, bool)
            else 8000
        )
        invoke_params = {
            "media_path": f"/v1/media/staged/{sha256}?tok={tok}",
            "sha256": sha256,
            "mime_type": prepared.mime_type,
            "width": prepared.width,
            "height": prepared.height,
            "duration_ms": bounded_duration,
        }
        dev_res = await self._dispatch_device_invoke(
            node_id=target_node,
            bot_id=effective_bot,
            command="display.show_image",
            params=invoke_params,
            timeout_s=15.0,
        )
        return {
            "ok": True,
            "displayed": True,
            "node_id": target_node,
            "sha256": sha256,
            "bytes": prepared.byte_length,
            "width": prepared.width,
            "height": prepared.height,
            "shown_for_ms": bounded_duration,
            "download_ms": download_ms,
            "device_result": dev_res,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }

    async def mcp_clear_display(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        mode: str | None = None,
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验设备在线与审计后清屏恢复待机形象（支持设备点分命令与 ui.state 优雅回退）。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_clear_display",
                node_id=target_node,
                bot_id=bot_id,
                params={"mode": mode} if mode else {},
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        rec = self.registry.get_device(target_node)
        supported = rec.supported_commands if rec is not None else frozenset()
        for cmd in ("display.show_animation", "display.clear"):
            if cmd in supported:
                dev_res = await self._dispatch_device_invoke(
                    node_id=target_node,
                    bot_id=effective_bot,
                    command=cmd,
                    params={"mode": mode} if mode else {},
                    timeout_s=5.0,
                )
                return {
                    "ok": True,
                    "restored": True,
                    "node_id": target_node,
                    "command": cmd,
                    "device_result": dev_res,
                    "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
                }

        await self.event_bus.apublish(
            HubEvent(
                event_type="agent_status",
                node_id=target_node,
                bot_id=effective_bot,
                payload={"state": TerminalState.IDLE.value, "detail": "clear_display"},
            )
        )
        return {
            "ok": True,
            "restored": True,
            "node_id": target_node,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }

    @staticmethod
    def _truncate_utf8_text(
        raw_text: str,
        *,
        max_bytes: int,
        preserve_newlines: bool = False,
    ) -> str:
        """按 UTF-8 字节上限安全清洗并截断文本（绝不截断多字节字符中间）。"""
        text = str(raw_text or "")
        if preserve_newlines:
            cleaned = "".join(
                ch if (ch in ("\n", "\t") or ord(ch) >= 0x20 and ord(ch) != 0x7F) else " "
                for ch in text
            ).strip()
        else:
            cleaned = _CTRL_TEXT_RE.sub(" ", text).strip()
        encoded = cleaned.encode("utf-8")
        if len(encoded) <= max_bytes:
            return cleaned
        trimmed = encoded[:max_bytes]
        while trimmed:
            try:
                return trimmed.decode("utf-8")
            except UnicodeDecodeError:
                trimmed = trimmed[:-1]
        return ""

    @staticmethod
    def _sanitize_clock_label(raw_label: str) -> str:
        cleaned = _CTRL_TEXT_RE.sub(" ", str(raw_label or "")).strip()[:40]
        return HubCore._truncate_utf8_text(cleaned, max_bytes=64)

    @staticmethod
    def _compute_next_alarm_trigger_ms(hour: int, minute: int) -> tuple[int, float]:
        now_dt = datetime.datetime.now().astimezone()
        target_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target_dt <= now_dt:
            target_dt = target_dt + datetime.timedelta(days=1)
        delay_s = max(1.0, (target_dt - now_dt).total_seconds())
        return int(target_dt.timestamp() * 1000), delay_s

    async def _fire_hosted_clock(
        self,
        *,
        node_id: str,
        bot_id: str,
        alarm_id: str,
        kind: str,
        label: str,
        delay_s: float,
    ) -> None:
        try:
            await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            return
        with self._lock:
            node_map = self._hosted_clocks.get(node_id)
            if node_map is None or alarm_id not in node_map:
                return
            node_map.pop(alarm_id, None)
            if not node_map:
                self._hosted_clocks.pop(node_id, None)

        dev_lang = self.get_node_lang(node_id)
        title = t(
            "device.clock.timer_title" if kind == "timer" else "device.clock.alarm_title",
            lang=dev_lang,
        )
        body = label or t(
            "device.clock.timer_body_default"
            if kind == "timer"
            else "device.clock.alarm_body_default",
            lang=dev_lang,
        )
        speak_text = t("device.clock.speak_template", lang=dev_lang, title=title, body=body)
        with contextlib.suppress(Exception):
            await self.event_bus.apublish(
                HubEvent(
                    event_type="assistant_card",
                    node_id=node_id,
                    bot_id=bot_id,
                    payload={
                        "card_id": f"clk-{alarm_id}",
                        "title": title,
                        "body": body,
                        "urgency": "high",
                        "ttl_seconds": 60,
                    },
                )
            )
            if self.registry.is_node_online(node_id):
                await self.mcp_speak(
                    node_id=node_id,
                    bot_id=bot_id,
                    text=speak_text,
                    urgency="critical",
                    user_request=t("device.clock.hosted_reason", lang=dev_lang),
                )
        if getattr(self, "rules", None) is not None:
            with contextlib.suppress(Exception):
                timer_matches = self.rules.evaluate_event(
                    "timer_finished",
                    f"clock:{alarm_id}",
                    {
                        "timer_id": alarm_id,
                        "label": label or title,
                        "timer_name": label or title,
                        "alarm_id": alarm_id,
                        "kind": kind,
                        "status": "finished",
                    },
                )
                if timer_matches:
                    await self.execute_rule_matches(timer_matches, fallback_node_id=node_id)

    async def mcp_clock_control(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        action: str,
        seconds: Any = None,
        hour: Any = None,
        minute: Any = None,
        label: str = "",
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """品牌中立通用闹钟/倒计时控制：设备声明 clock.* 则下发固件，否则中枢托管兜底。"""
        clean_action = str(action or "").strip().lower()
        if clean_action not in {"set_timer", "set_alarm", "cancel_all", "list"}:
            raise SecurityPolicyError(
                InternalSecurityErrorCode.POLICY_BLOCKED,
                f"不支持的时钟操作 action: {action!r}",
                node_id=node_id,
            )
        clean_label = self._sanitize_clock_label(label)
        policy_params: dict[str, Any] = {"action": clean_action}
        if clean_label:
            policy_params["label"] = clean_label

        valid_seconds: int | None = None
        valid_hour: int | None = None
        valid_minute: int | None = None
        if clean_action == "set_timer":
            if (
                isinstance(seconds, bool)
                or not isinstance(seconds, int)
                or not (1 <= seconds <= 86400)
            ):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"set_timer 的 seconds 必须为 1..86400 的整数: {seconds!r}",
                    node_id=node_id,
                )
            valid_seconds = seconds
            policy_params["seconds"] = valid_seconds
        elif clean_action == "set_alarm":
            if isinstance(hour, bool) or not isinstance(hour, int) or not (0 <= hour <= 23):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"set_alarm 的 hour 必须为 0..23 的整数: {hour!r}",
                    node_id=node_id,
                )
            if isinstance(minute, bool) or not isinstance(minute, int) or not (0 <= minute <= 59):
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"set_alarm 的 minute 必须为 0..59 的整数: {minute!r}",
                    node_id=node_id,
                )
            valid_hour = hour
            valid_minute = minute
            policy_params["hour"] = valid_hour
            policy_params["minute"] = valid_minute

        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_clock_control",
                node_id=target_node,
                bot_id=bot_id,
                params=policy_params,
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        rec = self.registry.get_device(target_node)
        supported = rec.supported_commands if rec is not None else frozenset()
        dot_cmd = f"clock.{clean_action}"

        # 路径 A：设备固件原生声明支持对应 clock.* 指令，直接下发离线 NVS 闹钟
        if dot_cmd in supported:
            invoke_params: dict[str, Any] = {}
            if clean_action == "set_timer":
                assert valid_seconds is not None
                invoke_params = {"seconds": valid_seconds}
                if clean_label:
                    invoke_params["label"] = clean_label
            elif clean_action == "set_alarm":
                assert valid_hour is not None and valid_minute is not None
                trig_ms, _delay = self._compute_next_alarm_trigger_ms(valid_hour, valid_minute)
                invoke_params = {
                    "hour": valid_hour,
                    "minute": valid_minute,
                    "trigger_at_unix_ms": trig_ms,
                }
                if clean_label:
                    invoke_params["label"] = clean_label
            dev_res = await self._dispatch_device_invoke(
                node_id=target_node,
                bot_id=effective_bot,
                command=dot_cmd,
                params=invoke_params,
                timeout_s=5.0,
            )
            out = dict(dev_res)
            out.setdefault("ok", True)
            out.setdefault("node_id", target_node)
            out["source"] = "device_local"
            out["audit_entry_hash"] = decision.audit_entry_hash or ("0" * 64)
            return out

        # 路径 B：老固件未声明 clock.* 时，由中枢按 node_id 隔离托管兜底
        if clean_action == "list":
            with self._lock:
                node_map = self._hosted_clocks.get(target_node, {})
                items = [
                    {
                        "alarm_id": e["alarm_id"],
                        "kind": e["kind"],
                        "label": e["label"],
                        "trigger_at_unix_ms": e["trigger_at_unix_ms"],
                    }
                    for e in node_map.values()
                ]
            return {
                "ok": True,
                "node_id": target_node,
                "alarms": items,
                "source": "hub_hosted",
                "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
            }

        if clean_action == "cancel_all":
            with self._lock:
                removed_map = self._hosted_clocks.pop(target_node, {})
            for entry in removed_map.values():
                t = entry.get("task")
                if isinstance(t, asyncio.Task) and not t.done():
                    t.cancel()
            return {
                "ok": True,
                "node_id": target_node,
                "cancelled_count": len(removed_map),
                "source": "hub_hosted",
                "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
            }

        with self._lock:
            node_map = self._hosted_clocks.setdefault(target_node, {})
            if len(node_map) >= _MAX_HOSTED_CLOCKS_PER_NODE:
                raise SecurityPolicyError(
                    InternalSecurityErrorCode.POLICY_BLOCKED,
                    f"设备 {target_node} 活跃定时闹钟数量已达上限 ({_MAX_HOSTED_CLOCKS_PER_NODE})",
                    node_id=target_node,
                )
            if clean_action == "set_timer":
                assert valid_seconds is not None
                alarm_id = f"tmr-{uuid.uuid4().hex[:8]}"
                kind = "timer"
                delay_s = float(valid_seconds)
                trigger_ms = _now_ms() + valid_seconds * 1000
            else:
                assert valid_hour is not None and valid_minute is not None
                alarm_id = f"alm-{uuid.uuid4().hex[:8]}"
                kind = "alarm"
                trigger_ms, delay_s = self._compute_next_alarm_trigger_ms(valid_hour, valid_minute)
            task = asyncio.create_task(
                self._fire_hosted_clock(
                    node_id=target_node,
                    bot_id=effective_bot,
                    alarm_id=alarm_id,
                    kind=kind,
                    label=clean_label,
                    delay_s=delay_s,
                ),
                name=f"hub-clock-{target_node}-{alarm_id}",
            )
            node_map[alarm_id] = {
                "alarm_id": alarm_id,
                "kind": kind,
                "label": clean_label,
                "trigger_at_unix_ms": trigger_ms,
                "task": task,
            }

        res_dict: dict[str, Any] = {
            "ok": True,
            "node_id": target_node,
            "alarm_id": alarm_id,
            "kind": kind,
            "label": clean_label,
            "trigger_at_unix_ms": trigger_ms,
            "source": "hub_hosted",
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }
        if clean_action == "set_timer":
            res_dict["remaining_s"] = valid_seconds
        return res_dict

    async def mcp_ask_approval(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        action: str,
        title: str,
        summary: str,
        risk_level: str,
        timeout_seconds: float | None = None,
        options: Sequence[str] | None = None,
        user_request: str | None = None,
        notify_adapter: bool = True,
        session_id: str | None = None,
    ) -> ApprovalResult:
        """发起物理确认审批：校验策略、同步推进旧 Bot 状态机至 waiting_approval 并阻塞等待结果。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_ask_approval",
                node_id=target_node,
                bot_id=bot_id,
                params={
                    "action": action,
                    "title": title,
                    "summary": summary,
                    "risk_level": risk_level,
                    "options": list(options) if options else None,
                },
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        assert self.approval_gate is not None

        async def _on_created(prompt: ApprovalPendingPrompt) -> None:
            with self._lock:
                self._approval_origins[prompt.approval_id] = ("mcp", effective_bot)
                self._approval_notify_adapter[prompt.approval_id] = bool(notify_adapter)
                if session_id:
                    self._approval_sessions[prompt.approval_id] = session_id
            if self.state_machine.get_state(target_node) != TerminalState.OFFLINE:
                self.state_machine.register_approval(
                    target_node,
                    effective_bot,
                    prompt.approval_id,
                )
            fallback_plan = self.get_extension_fallback_plan(target_node)
            await self.event_bus.apublish(
                HubEvent(
                    event_type="approval_prompt",
                    node_id=target_node,
                    bot_id=effective_bot,
                    payload={
                        "approval_id": prompt.approval_id,
                        "interaction_id": prompt.interaction_id,
                        "nonce_token": prompt.nonce_token,
                        "action": prompt.action,
                        "title": prompt.title,
                        "summary": prompt.summary,
                        "risk_level": prompt.risk_level,
                        "ttl_seconds": prompt.ttl_seconds,
                        "expires_at_ms": prompt.expires_at_ms,
                        "options": list(prompt.options) if prompt.options else None,
                        "approval_strategy": fallback_plan.approval_strategy,
                    },
                )
            )
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=target_node,
                    bot_id=effective_bot,
                    payload={
                        "state": TerminalState.WAITING_APPROVAL.value,
                        "detail": f"approval:{prompt.approval_id}",
                    },
                )
            )

        result = await self.approval_gate.create_and_wait(
            node_id=target_node,
            bot_id=effective_bot,
            action=action,
            title=title,
            summary=summary,
            risk_level=risk_level,
            timeout_seconds=timeout_seconds,
            options=options,
            on_created=_on_created,
        )
        # 若因超时或故障闭锁结束且状态机仍挂起该审批，自动推进离开 waiting_approval
        if self.state_machine.has_pending_approval(target_node, approval_id=result.approval_id):
            try:
                _, rec = self.state_machine.resolve_approval(
                    target_node,
                    result.approval_id,
                    decision=str(result.decision),
                )
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="agent_status",
                        node_id=target_node,
                        bot_id=effective_bot,
                        payload={"state": rec.to_state.value, "detail": rec.reason},
                    )
                )
            except CoreError:
                pass
        self._notify_approval_resolved(
            approval_id=result.approval_id,
            interaction_id=result.interaction_id,
            node_id=target_node,
            bot_id=effective_bot,
            decision=str(result.decision),
            source=str(result.source),
            selected_option_index=result.selected_option_index,
            selected_option_label=result.selected_option_label,
            decided_at_ms=None,
        )
        return result

    async def _dispatch_device_invoke(
        self,
        *,
        node_id: str,
        bot_id: str | None,
        command: str,
        params: dict[str, Any],
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        invoke_id = f"inv-{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            self._pending_invokes[invoke_id] = (node_id, fut)

        effective_bot = bot_id or self.router.get_active_bot(node_id) or "system"
        await self.event_bus.apublish(
            HubEvent(
                event_type="device_invoke",
                node_id=node_id,
                bot_id=effective_bot,
                payload={
                    "invoke_id": invoke_id,
                    "command": command,
                    "params": params,
                    "timeout_ms": int(timeout_s * 1000),
                },
            )
        )
        try:
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            raise CoreError(
                CoreErrorCode.DEVICE_INVOKE_TIMEOUT,
                f"设备控制指令 {command} 等待回传超时 ({timeout_s:.1f}s)",
                node_id=node_id,
                bot_id=effective_bot,
                cause=exc,
            ) from exc
        finally:
            with self._lock:
                self._pending_invokes.pop(invoke_id, None)

    async def mcp_capture_snapshot(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        resolution: str = "640x480",
        reason: str = "",
        timeout_s: float = 5.0,
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验相机本地授权开关后，经事件总线请求终端抓拍并严格验证亮灯回传。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_capture_snapshot",
                node_id=target_node,
                bot_id=bot_id,
                params={"resolution": resolution, "reason": reason},
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        if getattr(self.config, "require_approval_for_camera", False):
            approval_res = await self.mcp_ask_approval(
                node_id=target_node,
                bot_id=effective_bot,
                action="camera.capture",
                title="请求使用相机拍照",
                summary=sanitize_core_text(
                    reason or f"智能体 {effective_bot} 请求在设备 {target_node} 上拍摄一张照片",
                    max_chars=256,
                    fallback="请求使用相机拍照",
                ),
                risk_level="high",
                timeout_seconds=30.0,
                user_request=user_request,
                notify_adapter=False,
            )
            if str(approval_res.decision) != "approve":
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"物理拍照审批未通过 (decision={approval_res.decision})，已按故障闭锁拒绝",
                    node_id=target_node,
                    bot_id=effective_bot,
                    http_status=403,
                    retryable=False,
                    security_error_code=InternalSecurityErrorCode.CAMERA_UNAUTHORIZED,
                )
            # 消除审批等待窗口期 TOCTOU 竞态：审批通过后再次校验设备在线、锁屏与相机本地授权态
            post_state = self.registry.get_policy_state(target_node)
            if post_state is None or not post_state.online:
                raise CoreError(
                    CoreErrorCode.DEVICE_OFFLINE,
                    f"设备 {target_node} 在拍照审批期间已离线，已中止抓拍",
                    node_id=target_node,
                    bot_id=effective_bot,
                )
            if post_state.screen_locked:
                self.policy.evaluate_or_raise(
                    PolicyContext(
                        command="botbod_capture_snapshot",
                        node_id=target_node,
                        bot_id=effective_bot,
                        params={"resolution": resolution, "reason": f"{reason} (post-approval)"},
                        device=post_state,
                        user_request=user_request,
                    )
                )
            if not (
                post_state.has_camera
                and (
                    post_state.camera_authorized
                    or target_node in self.config.camera_authorized_nodes
                    or "*" in self.config.camera_authorized_nodes
                )
            ):
                self.policy.evaluate_or_raise(
                    PolicyContext(
                        command="botbod_capture_snapshot",
                        node_id=target_node,
                        bot_id=effective_bot,
                        params={"resolution": resolution, "reason": f"{reason} (post-approval)"},
                        device=post_state,
                        user_request=user_request,
                    )
                )
        res_payload = await self._dispatch_device_invoke(
            node_id=target_node,
            bot_id=bot_id,
            command="camera.capture",
            params={"resolution": resolution, "reason": reason, "led_indicator_lit": True},
            timeout_s=timeout_s,
        )
        # 严格校验物理指示灯回传必须为严格布尔 True，严禁任何缺失、False 或非布尔值静默洗白放行
        raw_led = res_payload.get("led_indicator_lit")
        if raw_led is not True:
            safe_led = (
                raw_led
                if raw_led is None or isinstance(raw_led, (bool, int, float))
                else sanitize_core_text(str(raw_led), max_chars=64)
            )
            deny_reason = (
                f"设备 {target_node} 拍照回传未确认硬件指示灯已点亮 "
                f"(led_indicator_lit={safe_led!r})，触发 CAMERA_DISABLED 拒绝"
            )
            try:
                audit_hash = self.ledger.append(
                    command="botbod_capture_snapshot",
                    params={
                        "node_id": target_node,
                        "bot_id": effective_bot,
                        "resolution": resolution,
                        "reason": reason,
                        "led_indicator_lit": safe_led,
                    },
                    layer1="block",
                    layer2=str(decision.layer2),
                    final="block",
                    reason=deny_reason,
                )
            except (AuditLedgerError, Exception) as exc:  # noqa: BLE001
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"拍照亮灯校验拒绝写入审计账本失败触发故障闭锁: {exc}",
                    node_id=target_node,
                    bot_id=effective_bot,
                    http_status=500,
                    retryable=False,
                    security_error_code=InternalSecurityErrorCode.AUDIT_LEDGER_FAILURE,
                    cause=exc,
                ) from exc
            raise CoreError(
                CoreErrorCode.POLICY_DENIED,
                f"[{InternalSecurityErrorCode.CAMERA_DISABLED}] {deny_reason}",
                node_id=target_node,
                bot_id=effective_bot,
                http_status=403,
                retryable=False,
                security_error_code=InternalSecurityErrorCode.CAMERA_DISABLED,
                detail={
                    "security_error_code": str(InternalSecurityErrorCode.CAMERA_DISABLED),
                    "audit_entry_hash": audit_hash,
                },
            )
        res_payload.setdefault("node_id", target_node)
        res_payload["audit_entry_hash"] = decision.audit_entry_hash or ("0" * 64)
        return res_payload

    async def mcp_read_sensors(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        sensor_names: Sequence[str] | None = None,
        timeout_s: float = 5.0,
        user_request: str | None = None,
        fallback_to_registry: bool = False,
    ) -> dict[str, Any]:
        """校验传感器白名单后，经事件总线读取设备传感器实时数据（可选超时回退注册表电源遥测）。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        requested_list = list(sensor_names) if sensor_names is not None else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_read_sensors",
                node_id=target_node,
                bot_id=bot_id,
                params={"sensor_names": requested_list} if requested_list is not None else {},
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        default_sensors = list(policy_state.sensors if policy_state else ())
        try:
            res_payload = await self._dispatch_device_invoke(
                node_id=target_node,
                bot_id=bot_id,
                command="sensors.read",
                params={"sensor_names": requested_list or default_sensors},
                timeout_s=timeout_s,
            )
            res_payload.setdefault("node_id", target_node)
            res_payload["audit_entry_hash"] = decision.audit_entry_hash or ("0" * 64)
            return res_payload
        except CoreError as invoke_exc:
            if not fallback_to_registry or invoke_exc.code != CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
                raise
            rec = self.registry.get_device(target_node)
            if (
                rec is not None
                and rec.online
                and not rec.unregistered
                and (rec.capabilities.sensors or rec.sensors)
            ):
                return {
                    "ok": True,
                    "node_id": rec.node_id,
                    "online": rec.online,
                    "battery_pct": rec.battery_pct,
                    "battery_mv": rec.battery_mv,
                    "charging": rec.charging,
                    "usb_present": rec.usb_present,
                    "battery_present": rec.battery_present,
                    "sensors": list(rec.sensors),
                    "sensors_supported": bool(rec.capabilities.sensors),
                    "last_seen_at_ms": rec.last_seen_at_ms,
                    "source": "device_registry_telemetry",
                    "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
                }
            raise

    @staticmethod
    def is_loopback_http_url(url: str | None) -> bool:
        """判断给定 HTTP 基址是否指向本机回环地址（严禁误覆盖真实局域网路由）。"""
        if not url:
            return False
        from urllib.parse import urlparse

        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").strip().lower()
        return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0", "testserver"}

    def get_node_http_base(self, node_id: str) -> str | None:
        """读取物理终端最近一次握手记录的可达中枢 HTTP 基址。"""
        clean_node = str(node_id or "").strip()
        if not clean_node:
            return None
        with self._lock:
            return self._node_http_bases.get(clean_node)

    def set_node_http_base(self, node_id: str, base_url: str | None) -> None:
        """记录物理终端连接所用的中枢局域网 HTTP 基址（绝不被回环控制台地址覆盖）。"""
        clean_node = str(node_id or "").strip()
        clean_base = str(base_url or "").strip().rstrip("/")
        if clean_node and clean_base.startswith(("http://", "https://")):
            with self._lock:
                existing = self._node_http_bases.get(clean_node)
                if (
                    existing
                    and not self.is_loopback_http_url(existing)
                    and self.is_loopback_http_url(clean_base)
                ):
                    return
                self._node_http_bases[clean_node] = clean_base

    def resolve_wardrobe_stream_base_url(
        self,
        node_id: str | None = None,
        *,
        override_base_url: str | None = None,
    ) -> str:
        """解析设备可达的中枢下载基址（非回环覆盖 -> 设备握手非回环 -> 局域网 IPv4 -> 兜底）。"""
        recorded: str | None = None
        if node_id:
            with self._lock:
                recorded = self._node_http_bases.get(node_id.strip())
        clean_override = (
            override_base_url.strip().rstrip("/")
            if override_base_url and override_base_url.strip().startswith(("http://", "https://"))
            else None
        )
        if clean_override and not self.is_loopback_http_url(clean_override):
            return clean_override
        if recorded and not self.is_loopback_http_url(recorded):
            return recorded
        scheme = "https" if getattr(self.config, "tls_enabled", False) else "http"
        port = int(getattr(self.config, "http_port", 8080) or 8080)
        host = str(getattr(self.config, "http_host", "127.0.0.1") or "127.0.0.1").strip()
        if host in {"0.0.0.0", "::", ""}:
            lan_ip = detect_lan_ipv4()
            if lan_ip:
                return f"{scheme}://{lan_ip}:{port}"
            host = "127.0.0.1"
        if recorded:
            return recorded
        if clean_override:
            return clean_override
        return f"{scheme}://{host}:{port}"

    def set_node_lang(self, node_id: str, lang: str | None) -> str | None:
        """记录物理终端在 device.manifest 或状态事件中上报的界面语言。"""
        clean_node = str(node_id or "").strip()
        if not clean_node or not isinstance(lang, str) or not lang.strip():
            return None
        normalized = normalize_lang(lang)
        with self._lock:
            self._node_langs[clean_node] = normalized
        return normalized

    def _lookup_explicit_node_lang(self, node_id: str | None) -> str | None:
        clean_node = str(node_id or "").strip()
        if not clean_node:
            return None
        with self._lock:
            cached = self._node_langs.get(clean_node)
        if cached:
            return cached
        dev = self.registry.get_device(clean_node)
        if dev is not None:
            raw_meta_lang = (
                (dev.extra_metadata or {}).get("lang")
                or (dev.extra_metadata or {}).get("locale")
                or (dev.capabilities.extra or {}).get("lang")
                or (dev.capabilities.extra or {}).get("locale")
            )
            if isinstance(raw_meta_lang, str) and raw_meta_lang.strip():
                normalized = normalize_lang(raw_meta_lang)
                with self._lock:
                    self._node_langs[clean_node] = normalized
                return normalized
        return None

    def get_node_lang(self, node_id: str | None, *, default: str = "zh-CN") -> str:
        """获取物理终端当前生效语言；未上报时回退默认值。"""
        explicit = self._lookup_explicit_node_lang(node_id)
        if explicit is not None:
            return explicit
        return normalize_lang(None, default=default)

    def _resolve_node_lang(
        self,
        node_id: str | None,
        *,
        explicit_lang: str | None = None,
        text_hint: str | None = None,
        default: str = "zh-CN",
    ) -> str:
        """按 显式请求语言 > 设备上报语言 > 输入语句语种 > 默认值 推导回复语言。"""
        if isinstance(explicit_lang, str) and explicit_lang.strip():
            return normalize_lang(explicit_lang, default=default)
        dev_lang = self._lookup_explicit_node_lang(node_id)
        if dev_lang is not None:
            return dev_lang
        if isinstance(text_hint, str) and text_hint.strip():
            return detect_text_lang(text_hint, default=default)
        return normalize_lang(None, default=default)

    def get_wardrobe_state(self, node_id: str, *, lang: str | None = None) -> dict[str, Any]:
        """读取指定物理终端当前已同步的全身衣橱穿搭状态。"""
        clean_node = str(node_id or "").strip()
        resolved_lang = self._resolve_node_lang(clean_node, explicit_lang=lang)
        with self._lock:
            saved = self._node_wardrobe_states.get(clean_node)
            state = dict(saved) if saved is not None else default_wardrobe_state()
        rules = self.wardrobe_store.get_auto_rules()
        state["auto_enabled"] = bool(rules.auto_enabled)
        rec = self.wardrobe_store.get_outfit(str(state.get("outfit_id") or "default"))
        if rec is not None:
            state["outfit_name"] = rec.display_name(resolved_lang)
            if not state.get("pack_id"):
                state["pack_id"] = rec.pack_id
        return state

    def clear_wardrobe_cache(self, node_id: str) -> None:
        """解除绑定设备时清理其内存衣橱状态与基址缓存。"""
        clean_node = str(node_id or "").strip()
        if clean_node:
            with self._lock:
                self._node_wardrobe_states.pop(clean_node, None)
                self._node_wardrobe_prev_states.pop(clean_node, None)
                self._node_http_bases.pop(clean_node, None)
                self._node_langs.pop(clean_node, None)

    def get_wardrobe_catalog_view(self, *, lang: str | None = None) -> dict[str, Any]:
        """返回完整衣橱目录、定制工坊任务进度与自动穿搭规则。"""
        return self.wardrobe_store.build_catalog_payload(
            jobs=self.wardrobe_studio.list_jobs(limit=20, lang=lang),
        )

    async def sync_wardrobe_state(
        self,
        node_id: str,
        *,
        timeout_s: float = 0.6,
        lang: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """经 BBP-Lite 向在线设备查询 wardrobe.get 实况并刷新缓存，超时回退缓存。"""
        clean_node = str(node_id or "").strip()
        dev = self.registry.get_device(clean_node)
        cached = self.get_wardrobe_state(clean_node, lang=lang)
        if dev is None or not dev.online:
            return cached, "hub_cached"
        effective_bot = dev.active_bot_id or self.router.get_active_bot(clean_node) or "system"
        try:
            dev_res = await self._dispatch_device_invoke(
                node_id=clean_node,
                bot_id=effective_bot,
                command="wardrobe.get",
                params={},
                timeout_s=timeout_s,
            )
            dev_wd = dev_res.get("wardrobe") if isinstance(dev_res, Mapping) else None
            if isinstance(dev_wd, Mapping):
                synced = merge_wardrobe_state(cached, dev_wd)
                with self._lock:
                    self._node_wardrobe_states[clean_node] = dict(synced)
                return self.get_wardrobe_state(clean_node, lang=lang), "device_live"
        except CoreError:
            pass
        return cached, "hub_cached"

    async def push_wardrobe_catalog_to_device(
        self,
        node_id: str,
        *,
        wait_result: bool = False,
        timeout_s: float = 1.0,
    ) -> bool:
        """向指定在线设备同步最新全身套装清单、AI 定制进度摘要与自动穿搭总开关。"""
        clean_node = str(node_id or "").strip()
        dev = self.registry.get_device(clean_node)
        if dev is None or not dev.online:
            return False
        effective_bot = dev.active_bot_id or self.router.get_active_bot(clean_node) or "system"
        outfits = [rec.to_device_catalog_entry() for rec in self.wardrobe_store.list_outfits()[:12]]
        custom_zh, custom_en = self.wardrobe_studio.active_job_summary()
        rules = self.wardrobe_store.get_auto_rules()
        params = {
            "outfits": outfits,
            "custom_status_zh": custom_zh,
            "custom_status_en": custom_en,
            "auto_enabled": bool(rules.auto_enabled),
        }
        if wait_result:
            try:
                await self._dispatch_device_invoke(
                    node_id=clean_node,
                    bot_id=effective_bot,
                    command="wardrobe.sync_catalog",
                    params=params,
                    timeout_s=timeout_s,
                )
                return True
            except CoreError:
                return False
        await self.event_bus.apublish(
            HubEvent(
                event_type="device_invoke",
                node_id=clean_node,
                bot_id=effective_bot,
                payload={
                    "invoke_id": f"inv-{uuid.uuid4().hex[:12]}",
                    "command": "wardrobe.sync_catalog",
                    "params": params,
                    "timeout_ms": int(timeout_s * 1000),
                },
            )
        )
        return True

    async def _broadcast_wardrobe_catalog_online(self) -> None:
        for dev in self.registry.list_devices():
            if dev.online:
                with contextlib.suppress(Exception):
                    await self.push_wardrobe_catalog_to_device(dev.node_id, wait_result=False)

    async def _on_wardrobe_job_updated(self, job: WardrobeCustomJob) -> None:
        await self.event_bus.apublish(
            HubEvent(
                event_type="wardrobe_job_updated",
                node_id=job.node_id,
                bot_id=None,
                payload=job.to_dict(),
            )
        )
        await self._broadcast_wardrobe_catalog_online()

    async def _on_wardrobe_studio_install_ready(
        self,
        node_id: str,
        outfit_id: str,
        default_effect: str,
    ) -> None:
        dev = self.registry.get_device(node_id)
        if dev is None or not dev.online:
            return
        await self.mcp_set_wardrobe(
            node_id=node_id,
            bot_id=dev.active_bot_id or self.router.get_active_bot(node_id) or "system",
            outfit_id=outfit_id,
            effect=default_effect if default_effect != "none" else None,
            user_request=f"wardrobe_studio_ready:{outfit_id}",
            wait_device_result=False,
        )

    async def handle_device_wardrobe_event(
        self,
        node_id: str,
        payload: Mapping[str, Any],
        *,
        base_url: str | None = None,
    ) -> None:
        """处理物理圆屏上行的 wardrobe.event（目录同步、触屏选装、自动开关、变身回执）。"""
        clean_node = str(node_id or "").strip()
        if base_url:
            self.set_node_http_base(clean_node, base_url)
        raw_evt_lang = payload.get("lang") or payload.get("locale")
        if isinstance(raw_evt_lang, str) and raw_evt_lang.strip():
            self.set_node_lang(clean_node, raw_evt_lang)
        dev_lang = self.get_node_lang(clean_node)
        action = str(payload.get("action") or "").strip().lower()
        dev = self.registry.get_device(clean_node)
        effective_bot = (
            (dev.active_bot_id if dev is not None else None)
            or self.router.get_active_bot(clean_node)
            or "system"
        )

        if action == "catalog_req":
            oid = str(payload.get("outfit_id") or "").strip().lower()
            if oid:
                cur = self.get_wardrobe_state(clean_node)
                merged = merge_wardrobe_state(cur, {"outfit_id": oid, "installing": False})
                with self._lock:
                    self._node_wardrobe_states[clean_node] = dict(merged)
            await self.push_wardrobe_catalog_to_device(clean_node, wait_result=False)
            return

        if action == "select_outfit":
            oid = str(payload.get("outfit_id") or "").strip().lower()
            if oid:
                with contextlib.suppress(CoreError, SecurityPolicyError, ValueError):
                    await self.mcp_set_wardrobe(
                        node_id=clean_node,
                        bot_id=effective_bot,
                        outfit_id=oid,
                        user_request=f"device_touch_select:{oid}",
                        wait_device_result=False,
                        base_url=base_url,
                    )
            return

        if action == "set_auto":
            auto_on = bool(payload.get("auto_enabled"))
            await self.update_wardrobe_auto_rules(
                {"auto_enabled": auto_on},
                apply_now=auto_on,
                base_url=base_url,
            )
            return

        if action == "set_effect":
            raw_fx = str(payload.get("effect") or "").strip().lower()
            if raw_fx:
                cur = self.get_wardrobe_state(clean_node)
                merged = merge_wardrobe_state(cur, {"effect": raw_fx})
                with self._lock:
                    self._node_wardrobe_states[clean_node] = dict(merged)
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="wardrobe_updated",
                        node_id=clean_node,
                        bot_id=effective_bot,
                        payload={
                            "node_id": clean_node,
                            "wardrobe": dict(merged),
                            "summary": describe_wardrobe(merged, lang=dev_lang),
                            "source": "device_touch_effect",
                        },
                    )
                )
            return

        if action == "install_done":
            ok = bool(payload.get("ok"))
            oid = str(payload.get("outfit_id") or "").strip().lower()
            cur_dev_oid = str(payload.get("current_outfit_id") or "").strip().lower()
            pack_id = str(payload.get("pack_id") or "").strip()
            elapsed_ms = int(payload.get("elapsed_ms") or 0)
            err_text = str(payload.get("error") or "").strip()
            cur = self.get_wardrobe_state(clean_node)
            with self._lock:
                prev_state = self._node_wardrobe_prev_states.pop(clean_node, None)
            if ok:
                patch: dict[str, Any] = {
                    "installing": False,
                    "progress_pct": 100,
                }
                if oid:
                    patch["outfit_id"] = oid
                    rec = self.wardrobe_store.get_outfit(oid)
                    if rec is not None:
                        patch["outfit_name"] = rec.display_name(dev_lang)
                        patch["pack_id"] = pack_id or rec.pack_id
                elif pack_id:
                    patch["pack_id"] = pack_id
                merged = merge_wardrobe_state(cur, patch)
            else:
                # 换装失败时回滚到设备实态（清零回退保底则切 default，未触盘则还原旧装）
                fallback_base = dict(prev_state) if prev_state is not None else dict(cur)
                resolved_oid = cur_dev_oid or str(fallback_base.get("outfit_id") or "default")
                rec_fb = self.wardrobe_store.get_outfit(resolved_oid)
                fail_patch: dict[str, Any] = {
                    "outfit_id": resolved_oid,
                    "outfit_name": (
                        rec_fb.display_name(dev_lang) if rec_fb is not None else resolved_oid
                    ),
                    "installing": False,
                    "progress_pct": 0,
                    "pack_id": pack_id
                    if pack_id
                    else (
                        "" if cur_dev_oid == "default" else str(fallback_base.get("pack_id") or "")
                    ),
                }
                merged = merge_wardrobe_state(fallback_base, fail_patch)
            with self._lock:
                self._node_wardrobe_states[clean_node] = dict(merged)
            summary = (
                t(
                    "wardrobe.install_done.ok",
                    lang=dev_lang,
                    summary=describe_wardrobe(merged, lang=dev_lang),
                    elapsed_ms=elapsed_ms,
                )
                if ok
                else t(
                    "wardrobe.install_done.failed",
                    lang=dev_lang,
                    error=(err_text or t("wardrobe.install_done.fallback_reason", lang=dev_lang)),
                    outfit_name=merged["outfit_name"],
                )
            )
            await self.event_bus.apublish(
                HubEvent(
                    event_type="wardrobe_updated",
                    node_id=clean_node,
                    bot_id=effective_bot,
                    payload={
                        "node_id": clean_node,
                        "wardrobe": dict(merged),
                        "summary": summary,
                        "source": "device_install_done",
                        "install_ok": ok,
                        "elapsed_ms": elapsed_ms,
                        "error": err_text or None,
                    },
                )
            )
            await self.push_wardrobe_catalog_to_device(clean_node, wait_result=False)

    async def submit_custom_wardrobe_outfit(
        self,
        *,
        prompt: str,
        name_zh: str | None = None,
        name_en: str | None = None,
        node_id: str | None = None,
        auto_install: bool = True,
        base_url: str | None = None,
        lang: str | None = None,
    ) -> dict[str, Any]:
        """提交 AI 无限衣橱后台定制任务（完成后自动入库并可选无线推送目标设备）。"""
        resolved_lang = self._resolve_node_lang(node_id, explicit_lang=lang)
        if node_id and base_url:
            self.set_node_http_base(node_id, base_url)
        try:
            job = await self.wardrobe_studio.submit_custom_job(
                prompt=prompt,
                name_zh=name_zh,
                name_en=name_en,
                node_id=node_id,
                auto_install=auto_install,
            )
        except ValueError as exc:
            raise CoreError(CoreErrorCode.INVALID_ARGUMENT, str(exc), node_id=node_id) from exc
        job_display_name = pick_text(job.name_zh, job.name_en, resolved_lang)
        return {
            "ok": True,
            "job": job.to_dict(),
            "summary": t(
                "console.wardrobe.custom_started",
                lang=resolved_lang,
                name=job_display_name,
            ),
        }

    async def update_wardrobe_auto_rules(
        self,
        patch: Mapping[str, Any],
        *,
        apply_now: bool = False,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        """更新每日/昼夜/天气自动换装规则，并同步全部在线微雪终端。"""
        rules = self.wardrobe_store.update_auto_rules(patch)
        await self._broadcast_wardrobe_catalog_online()
        applied_nodes: list[dict[str, Any]] = []
        if apply_now and rules.auto_enabled:
            applied_nodes = await self.evaluate_and_apply_auto_wardrobe(base_url=base_url)
        return {
            "ok": True,
            "auto_rules": rules.to_dict(),
            "applied_nodes": applied_nodes,
        }

    async def evaluate_and_apply_auto_wardrobe(
        self,
        *,
        node_id: str | None = None,
        now: Any = None,
        weather: str | None = None,
        base_url: str | None = None,
    ) -> list[dict[str, Any]]:
        """按当前自动换装规则对指定或全部在线终端评估并触发无线换装。"""
        rules: WardrobeAutoRules = self.wardrobe_store.get_auto_rules()
        if not rules.auto_enabled:
            return []
        outfits = self.wardrobe_store.list_outfits()
        targets = (
            [self.registry.get_device(node_id)] if node_id else list(self.registry.list_devices())
        )
        applied: list[dict[str, Any]] = []
        for dev in targets:
            if dev is None or not dev.online:
                continue
            cur = self.get_wardrobe_state(dev.node_id)
            if cur.get("installing"):
                continue
            rec = evaluate_auto_wardrobe_rule(
                rules,
                outfits,
                now=now,
                weather=weather,
                current_outfit=str(cur.get("outfit_id") or "default"),
                current_effect=str(cur.get("effect") or "none"),
            )
            if rec is None:
                continue
            effective_bot = (
                getattr(dev, "active_bot_id", None)
                or self.router.get_active_bot(dev.node_id)
                or "system"
            )
            try:
                await self.mcp_set_wardrobe(
                    node_id=dev.node_id,
                    bot_id=effective_bot,
                    outfit_id=rec.outfit_id if rec.outfit_id != cur.get("outfit_id") else None,
                    effect=rec.effect,
                    user_request=f"auto_wardrobe:{rec.reason_code}",
                    wait_device_result=False,
                    base_url=base_url,
                )
                applied.append(
                    {
                        "node_id": dev.node_id,
                        "outfit_id": rec.outfit_id,
                        "effect": rec.effect,
                        "reason_code": rec.reason_code,
                        "reason_zh": rec.reason_zh,
                        "reason_en": rec.reason_en,
                    }
                )
            except (CoreError, SecurityPolicyError):
                continue
        return applied

    async def _wardrobe_auto_scheduler_loop(self) -> None:
        """中枢后台轻量自动穿搭周期评估器（每 60 秒巡检一次，零性能开销）。"""
        try:
            while True:
                await asyncio.sleep(60.0)
                with contextlib.suppress(Exception):
                    await self.evaluate_and_apply_auto_wardrobe()
        except asyncio.CancelledError:
            raise

    async def mcp_set_wardrobe(
        self,
        *,
        node_id: str | None,
        bot_id: str | None,
        outfit_id: str | None = None,
        custom_prompt: str | None = None,
        effect: str | None = None,
        auto_enabled: bool | None = None,
        clear_all: bool = False,
        user_request: str | None = None,
        wait_device_timeout_s: float = 1.5,
        wait_device_result: bool = True,
        base_url: str | None = None,
        lang: str | None = None,
    ) -> dict[str, Any]:
        """品牌中立全身衣橱统一入口：无线切换全身 60 FPS 套装、AI 现做新衣、氛围粒子与自动规则。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        resolved_lang = self._resolve_node_lang(target_node, explicit_lang=lang)
        if target_node and base_url:
            self.set_node_http_base(target_node, base_url)

        clean_outfit_id: str | None = None
        clean_effect: str | None = None
        clean_prompt: str | None = None

        try:
            if clear_all:
                clean_outfit_id = "default"
                clean_effect = "none"
            if outfit_id is not None and str(outfit_id).strip():
                clean_outfit_id = validate_outfit_id(outfit_id)
            if effect is not None and str(effect).strip():
                clean_effect = normalize_effect_value(effect)
            if custom_prompt is not None and str(custom_prompt).strip():
                clean_prompt = str(custom_prompt).strip()
                if len(clean_prompt) < 2 or len(clean_prompt) > 120:
                    raise ValueError(
                        t("console.wardrobe.prompt_length_invalid", lang=resolved_lang)
                    )
        except ValueError as exc:
            raise CoreError(
                CoreErrorCode.INVALID_ARGUMENT,
                str(exc),
                node_id=target_node,
                bot_id=bot_id,
            ) from exc

        policy_params: dict[str, Any] = {}
        if clean_outfit_id is not None:
            policy_params["outfit_id"] = clean_outfit_id
        if clean_prompt is not None:
            policy_params["custom_prompt"] = clean_prompt
        if clean_effect is not None:
            policy_params["effect"] = clean_effect
        if auto_enabled is not None:
            policy_params["auto_enabled"] = bool(auto_enabled)
        if clear_all:
            policy_params["clear_all"] = True

        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_set_wardrobe",
                node_id=target_node,
                bot_id=bot_id,
                params=policy_params,
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        if getattr(self, "identity", None) is not None:
            dev_grant = self.identity.get_device_grant(target_node)
            if dev_grant is not None and not dev_grant.can_approve:
                raise CoreError(
                    CoreErrorCode.POLICY_DENIED,
                    f"设备 {target_node} 已被伙伴设备授权禁止物理审批确认",
                    node_id=target_node,
                    bot_id=bot_id,
                )
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        audit_hash = decision.audit_entry_hash or ("0" * 64)

        if auto_enabled is not None:
            self.wardrobe_store.update_auto_rules({"auto_enabled": bool(auto_enabled)})

        # 分支 A：触发 AI 后台定制新衣工坊
        if clean_prompt is not None:
            job_res = await self.submit_custom_wardrobe_outfit(
                prompt=clean_prompt,
                node_id=target_node,
                auto_install=True,
                base_url=base_url,
                lang=resolved_lang,
            )
            cur_state = self.get_wardrobe_state(target_node, lang=resolved_lang)
            job_obj = job_res["job"]
            job_name = pick_text(
                str(job_obj.get("name_zh") or ""),
                str(job_obj.get("name_en") or ""),
                resolved_lang,
            )
            summary = t(
                "console.wardrobe.custom_running_summary",
                lang=resolved_lang,
                name=job_name,
            )
            return {
                "ok": True,
                "applied": True,
                "mode": "custom_job",
                "node_id": target_node,
                "wardrobe": cur_state,
                "job_id": job_obj["job_id"],
                "job": job_obj,
                "summary": summary,
                "source": "wardrobe_studio",
                "audit_entry_hash": audit_hash,
            }

        cur_state = self.get_wardrobe_state(target_node, lang=resolved_lang)
        merged_state = dict(cur_state)
        if auto_enabled is not None:
            merged_state["auto_enabled"] = bool(auto_enabled)

        mode = "noop"
        source = "hub_cached"

        # 分支 B：无线热写切换全身 60 FPS 套装（携带受控一次性令牌流 URL + 字节长度 + SHA-256）
        if clean_outfit_id is not None:
            try:
                tok, rec = self.wardrobe_store.issue_stream_token(clean_outfit_id, target_node)
            except ValueError as exc:
                raise CoreError(
                    CoreErrorCode.INVALID_ARGUMENT,
                    str(exc),
                    node_id=target_node,
                    bot_id=bot_id,
                ) from exc

            stream_base = self.resolve_wardrobe_stream_base_url(
                target_node,
                override_base_url=base_url,
            )
            stream_url = f"{stream_base}/v1/wardrobe/outfits/{rec.id}/stream?tok={tok}"
            eff_to_apply = clean_effect if clean_effect is not None else rec.default_effect
            device_lang = self.get_node_lang(target_node, default=resolved_lang)
            install_params: dict[str, Any] = {
                "outfit_id": rec.id,
                "name": rec.display_name(device_lang),
                "url": stream_url,
                "size_bytes": int(rec.size_bytes),
                "sha256": rec.sha256,
                "effect": eff_to_apply,
            }
            mode = "install_outfit"
            with self._lock:
                # 记录换装前状态，若无线写盘中途失败可精确回滚，绝不残留错误的新套装名
                if not cur_state.get("installing"):
                    self._node_wardrobe_prev_states[target_node] = dict(cur_state)
            merged_state = merge_wardrobe_state(
                merged_state,
                {
                    "outfit_id": rec.id,
                    "outfit_name": rec.display_name(resolved_lang),
                    "effect": eff_to_apply,
                    "installing": True,
                    "progress_pct": 5,
                    "pack_id": rec.pack_id,
                },
            )
            if wait_device_result:
                try:
                    await self._dispatch_device_invoke(
                        node_id=target_node,
                        bot_id=effective_bot,
                        command="wardrobe.install_outfit",
                        params=install_params,
                        timeout_s=wait_device_timeout_s,
                    )
                    source = "device_installing"
                except CoreError as exc:
                    if exc.code != CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
                        raise
                    source = "hub_pushed"
            else:
                source = "hub_pushed"
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="device_invoke",
                        node_id=target_node,
                        bot_id=effective_bot,
                        payload={
                            "invoke_id": f"inv-{uuid.uuid4().hex[:12]}",
                            "command": "wardrobe.install_outfit",
                            "params": install_params,
                            "timeout_ms": int(wait_device_timeout_s * 1000),
                        },
                    )
                )

        # 分支 C：仅切换极简纯程序化氛围粒子或自动穿搭总开关
        elif clean_effect is not None or auto_enabled is not None:
            mode = "set_effect" if clean_effect is not None else "auto_config"
            set_params: dict[str, Any] = {}
            if clean_effect is not None:
                set_params["effect"] = clean_effect
                merged_state["effect"] = clean_effect
            if auto_enabled is not None:
                set_params["auto_enabled"] = bool(auto_enabled)
                merged_state["auto_enabled"] = bool(auto_enabled)
            if clear_all:
                set_params["clear_all"] = True
            if wait_device_result:
                try:
                    dev_res = await self._dispatch_device_invoke(
                        node_id=target_node,
                        bot_id=effective_bot,
                        command="wardrobe.set",
                        params=set_params,
                        timeout_s=wait_device_timeout_s,
                    )
                    dev_wd = dev_res.get("wardrobe") if isinstance(dev_res, Mapping) else None
                    if isinstance(dev_wd, Mapping):
                        merged_state = merge_wardrobe_state(merged_state, dev_wd)
                    source = "device_local"
                except CoreError as exc:
                    if exc.code != CoreErrorCode.DEVICE_INVOKE_TIMEOUT:
                        raise
                    source = "hub_pushed"
            else:
                source = "hub_pushed"
                await self.event_bus.apublish(
                    HubEvent(
                        event_type="device_invoke",
                        node_id=target_node,
                        bot_id=effective_bot,
                        payload={
                            "invoke_id": f"inv-{uuid.uuid4().hex[:12]}",
                            "command": "wardrobe.set",
                            "params": set_params,
                            "timeout_ms": int(wait_device_timeout_s * 1000),
                        },
                    )
                )

        with self._lock:
            self._node_wardrobe_states[target_node] = dict(merged_state)

        summary = describe_wardrobe(merged_state, lang=resolved_lang)
        await self.event_bus.apublish(
            HubEvent(
                event_type="wardrobe_updated",
                node_id=target_node,
                bot_id=effective_bot,
                payload={
                    "node_id": target_node,
                    "wardrobe": dict(merged_state),
                    "mode": mode,
                    "summary": summary,
                    "source": source,
                },
            )
        )
        return {
            "ok": True,
            "applied": True,
            "mode": mode,
            "node_id": target_node,
            "wardrobe": dict(merged_state),
            "summary": summary,
            "source": source,
            "audit_entry_hash": audit_hash,
        }


__all__ = ["HubCore"]
