"""BotBod 中枢核心运行时门面：串联安全底座、设备注册表、媒体管线、状态机与多 Bot 路由。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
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
from botbod_hub.core.errors import CoreError, CoreErrorCode, sanitize_core_text
from botbod_hub.core.event_bus import EventBus, EventSubscription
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
from botbod_hub.core.router import BotRouter
from botbod_hub.core.state_machine import (
    TerminalStateMachine,
    normalize_terminal_state,
)
from botbod_hub.media.errors import MediaPipelineError
from botbod_hub.media.pipeline import (
    MAX_STAGED_IMAGE_BYTES,
    MAX_STAGED_TEXT_BYTES,
    MediaPipeline,
)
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
from botbod_hub.security.policy import PolicyContext, PolicyEngine, ReplayGuard
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())


def _now_ms() -> int:
    return int(time.time() * 1000)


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
        "botbod_capture_snapshot",
        "botbod_read_sensors",
    }
)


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

        self.router = router or BotRouter(
            config,
            registry=self.registry,
            memory=self.memory,
            event_bus=self.event_bus,
            state_machine=self.state_machine,
            media_resolver=self._resolve_media_item,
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
        # 双向 MCP 硬件语音收件箱（只接收用户主动按键说话，绝不远程静默开麦）
        self.voice_inbox = HardwareVoiceInbox()
        # MCP 2.0 事件订阅与 Standard Webhooks 投递管理器挂载位（按需惰性装配，避免循环依赖）
        self.mcp_events: Any = None
        # 审批裁决内部只读监听器（仅广播脱敏摘要，严禁泄露 nonce_token，零干扰南向事件总线）
        self._approval_resolved_listeners: list[Callable[[dict[str, Any]], Any]] = []
        self._notified_resolved_approvals: OrderedDict[str, float] = OrderedDict()

    def add_approval_resolved_listener(
        self, listener: Callable[[dict[str, Any]], Any]
    ) -> None:
        """注册物理审批终态脱敏摘要只读监听器。"""
        with self._lock:
            if listener not in self._approval_resolved_listeners:
                self._approval_resolved_listeners.append(listener)

    def remove_approval_resolved_listener(
        self, listener: Callable[[dict[str, Any]], Any]
    ) -> None:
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
        if not listeners:
            return
        payload: dict[str, Any] = {
            "approval_id": approval_id,
            "interaction_id": interaction_id,
            "node_id": node_id,
            "bot_id": bot_id,
            "decision": decision,
            "source": source,
            "selected_option_index": selected_option_index,
            "selected_option_label": selected_option_label,
            "decided_at_ms": decided_at_ms if decided_at_ms is not None else _now_ms(),
        }
        for listener in listeners:
            try:
                listener(dict(payload))
            except Exception as exc:  # noqa: BLE001
                logger.warning("物理审批裁决监听器执行异常已隔离: %s", exc)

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

        for task in bg_tasks:
            if not task.done():
                task.cancel()
        for task in bg_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        for nid in tts_nodes:
            await self._interrupt_node_tts_streams(nid)

        if self.mcp_events is not None and callable(getattr(self.mcp_events, "aclose", None)):
            with contextlib.suppress(Exception):
                await self.mcp_events.aclose()

        await self.router.close_all()
        await self.media.aclose()
        self.event_bus.close_all()
        self.memory.close()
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
                result_payload = await self.mcp_show_card(
                    node_id=target_node,
                    bot_id=bot_id,
                    title=str(params.get("title") or "通知"),
                    body=str(params.get("body") or " "),
                    urgency=str(params.get("urgency") or "normal"),
                    ttl_seconds=int(params.get("ttl_seconds", 120)),
                    actions=actions,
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
                    result_payload = live_payload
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
                            "sensors": list(rec.sensors),
                            "sensors_supported": bool(rec.capabilities.sensors),
                            "last_seen_at_ms": rec.last_seen_at_ms,
                            "source": "device_registry_telemetry",
                            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
                        }
                    else:
                        raise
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
        if (
            node_id
            and turn_id
            and event.event_type not in {"task_done", "task_error"}
            and self.state_machine.is_turn_cancelled(node_id, bot_id, turn_id)
        ):
            # 忽略已取消回合的迟到适配器推流，防止将已归零设备拉回响应或播报态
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
                            if not had_adapter_tts:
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
                            if (
                                not self._turn_reply_text_buf.get(reply_key)
                                and not self._turn_stream_tts_emitted.get(reply_key, False)
                            ):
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
                reply_key = (node_id, bot_id, turn_id or event.task_id or event.session_id or "_")
                with self._lock:
                    self._turn_had_tts[reply_key] = True
                    self._turn_had_tts.move_to_end(reply_key)
                    while len(self._turn_had_tts) > 512:
                        self._turn_had_tts.popitem(last=False)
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
                recs = self.state_machine.fail_and_recover(
                    node_id,
                    bot_id,
                    error_message=err_msg,
                    turn_id=turn_id,
                    task_id=event.task_id,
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
    ) -> DeviceRecord:
        """注册或重连物理设备，并将状态机与节点激活路由游标初始化上线。"""
        loop = asyncio.get_running_loop()
        reg_done: asyncio.Future[None] = loop.create_future()
        with self._lock:
            self._inflight_registrations.add(reg_done)
        try:
            record = await self.registry.aregister_or_update(registration, protocol=protocol)
            active_bot = record.active_bot_id
            if active_bot and active_bot in self.router.loaded_plugins:
                self.router.bind_node_initial_bot(record.node_id, active_bot)
            else:
                active_bot = self.router.get_active_bot(record.node_id)

            self.state_machine.mark_online(record.node_id, active_bot_id=active_bot)
            await self.event_bus.apublish(
                HubEvent(
                    event_type="agent_status",
                    node_id=record.node_id,
                    bot_id=active_bot,
                    payload={"state": TerminalState.IDLE.value, "detail": "device_registered"},
                )
            )
            return record
        finally:
            with self._lock:
                self._inflight_registrations.discard(reg_done)
            if not reg_done.done():
                reg_done.set_result(None)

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
        with self._lock:
            in_cancelled = (node_id, turn_id) in self._cancelled_turns
        return in_cancelled or self.state_machine.is_turn_cancelled(node_id, bot_id, turn_id)

    async def submit_turn(self, request: TurnRequest) -> TurnAck:
        """受理南向入站对话轮次（含上行 STT 转写、记忆保存、取消拦截与适配器派发）。"""
        self._require_online_device(request.node_id)
        explicit_or_alias_bot = request.bot_id
        if explicit_or_alias_bot is None and request.text:
            matched_alias = self.router.match_voice_alias(request.text)
            if matched_alias is not None:
                explicit_or_alias_bot = matched_alias
        target_bot_id = self.router.resolve_bot_for_turn(
            request.node_id,
            explicit_bot_id=explicit_or_alias_bot,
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
                    stt_res = await self.media.transcribe(
                        request.audio_bytes,
                        mime_type=request.audio_mime_type,
                        codec_hint=request.audio_codec,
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
                    # 若未显式指定 bot_id，在音频转写完成后按语音口语点名别名动态切流
                    if request.bot_id is None and merged_text:
                        alias_target = self.router.match_voice_alias(merged_text)
                        if alias_target is not None and alias_target != target_bot_id:
                            prev_bot_id = target_bot_id
                            target_bot_id = alias_target
                            session_id = (
                                request.session_id or f"sess-{request.node_id}-{target_bot_id}"
                            )
                            self.state_machine.begin_turn(
                                request.node_id,
                                target_bot_id,
                                request.turn_id,
                                offline_queued=request.offline_queued,
                            )
                            with self._lock:
                                self._inflight_turn_bots[turn_key] = (target_bot_id, session_id)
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

            audio_ref = request.audio_ref
            media_items: list[MediaItem] | None = list(request.items) if request.items else None
            effective_text = merged_text if merged_text else None
            if (
                request.modality == TurnModality.VOICE
                and effective_text is None
                and audio_ref is None
            ):
                if media_items:
                    audio_ref = next(
                        (m for m in media_items if m.kind == MediaKind.AUDIO),
                        None,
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
                user_intent_summary=request.user_intent_summary,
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
            if task_tuple is None:
                self._mark_turn_cancelled_locked(node_id, turn_id)

        target_bot_id = (
            bot_id
            or (task_tuple[0] if task_tuple is not None else None)
            or (inflight_tuple[0] if inflight_tuple is not None else None)
            or self.router.get_active_bot(node_id)
        )
        if not target_bot_id:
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
        interrupted = await self._interrupt_turn_tts_streams(
            node_id,
            effective_session,
            turn_id,
        )

        # 清理该轮次可能残留的流式自动播报文本缓冲，避免打断后串入下轮播报
        with self._lock:
            cleanup_keys = {
                (node_id, target_bot_id, k)
                for k in (turn_id, task_id, effective_session, "_")
                if k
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

    async def switch_bot(
        self,
        node_id: str,
        target_bot_id: str,
        *,
        reason: str = "manual",
    ) -> BotSwitchResult:
        """动态切换节点激活 Bot（目标不存在返回 BOT_NOT_FOUND，且不破坏旧 Bot 挂起审批）。"""
        return self.router.switch_bot(node_id, target_bot_id, reason=reason)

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
        try:
            synthesized = await self.media.synthesize(
                clean,
                output_format="wav",
                sample_rate_hz=16000,
            )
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
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验策略、DND 豁免与音量限幅后，合成 TTS 音频流并向终端播报。"""
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_speak",
                node_id=target_node,
                bot_id=bot_id,
                params={
                    "text": text,
                    "urgency": urgency,
                    "volume_pct": volume_pct,
                },
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        applied_vol = int(decision.applied_params.get("applied_volume_pct", volume_pct))
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        message_id = f"tts-{uuid.uuid4().hex[:12]}"
        speak_session_id = f"mcp-speak-{target_node}"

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

        await self.event_bus.apublish(
            HubEvent(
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
                },
            )
        )
        if self.state_machine.get_state(target_node, effective_bot) == TerminalState.SPEAKING:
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
            "delivered": True,
            "node_id": target_node,
            "message_id": message_id,
            "applied_volume_pct": applied_vol,
            "duration_ms_est": synthesized.duration_ms,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }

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
        user_request: str | None = None,
    ) -> dict[str, Any]:
        """校验 DND、滑窗频控与按钮 <=191 UTF-8 字节后下发屏幕卡片事件。"""
        if actions is not None:
            for item in actions:
                label = str(item.get("label", ""))
                if not label or len(label.encode("utf-8")) > 191:
                    raise SecurityPolicyError(
                        InternalSecurityErrorCode.POLICY_BLOCKED,
                        "卡片按钮 label 必须非空且不超过 191 UTF-8 字节",
                        node_id=node_id,
                    )
        target_node = node_id.strip() if isinstance(node_id, str) and node_id.strip() else None
        policy_state = self.registry.get_policy_state(target_node) if target_node else None
        decision = self.policy.evaluate_or_raise(
            PolicyContext(
                command="botbod_show_card",
                node_id=target_node,
                bot_id=bot_id,
                params={
                    "title": title,
                    "body": body,
                    "urgency": urgency,
                    "ttl_seconds": ttl_seconds,
                    "actions": [dict(a) for a in actions] if actions else [],
                },
                device=policy_state,
                user_request=user_request,
            )
        )
        assert target_node is not None
        card_id = f"card-{uuid.uuid4().hex[:12]}"
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
        await self.event_bus.apublish(
            HubEvent(
                event_type="assistant_card",
                node_id=target_node,
                bot_id=effective_bot,
                payload={
                    "card_id": card_id,
                    "title": title,
                    "body": body,
                    "urgency": urgency,
                    "ttl_seconds": ttl_seconds,
                    "actions": [dict(a) for a in actions] if actions else [],
                },
            )
        )
        return {
            "delivered": True,
            "card_id": card_id,
            "node_id": target_node,
            "audit_entry_hash": decision.audit_entry_hash or ("0" * 64),
        }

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
        effective_bot = bot_id or self.router.get_active_bot(target_node) or "system"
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
    ) -> dict[str, Any]:
        """校验传感器白名单后，经事件总线读取设备传感器实时数据。"""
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


__all__ = ["HubCore"]
