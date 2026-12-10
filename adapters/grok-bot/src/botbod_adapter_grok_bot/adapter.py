"""xAI Grok Bot 北向适配器核心实现（严格对齐 Adapter-ABI/1.0 异步契约）。"""

from __future__ import annotations

import asyncio
import time
import unicodedata
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from botbod_adapter_sdk.errors import (
    MAX_ERROR_MESSAGE_LENGTH,
    AdapterError,
    AdapterErrorCode,
    ErrorEnvelope,
)
from botbod_adapter_sdk.models import (
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    EventType,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
    VoiceSessionInput,
    VoiceStreamHandle,
)
from botbod_adapter_sdk.webhooks import ReplayGuard
from pydantic import ValidationError

from .config import GrokBotConfig
from .redaction import (
    format_validation_error,
    redact_grok_text,
    sanitize_adapter_error,
    sanitize_grok_error_message,
)
from .transport import GrokTransport, SlackThreadTransport, StandardWebhookTransport

_MAX_HISTORY_ENTRIES = 10_000
_TERMINAL_TASK_STATES = frozenset({"completed", "cancelled", "error"})


def _has_meaningful_text(text: str | None) -> bool:
    """过滤空白、Unicode 控制字符(Cc)与格式/零宽字符(Cf)后判断是否存在有效文本。"""
    if not text:
        return False
    for ch in text:
        if ch.isspace():
            continue
        if unicodedata.category(ch) in {"Cc", "Cf"}:
            continue
        return True
    return False


class GrokBotAdapter(BotAdapter):
    """xAI Grok Bot 北向适配器，实现标准 Webhook 双向回调与可选 Slack 线程兜底。"""

    bot_id: str = "grok-bot"

    def __init__(
        self,
        config: Mapping[str, Any] | GrokBotConfig | None = None,
        *,
        transport: GrokTransport | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        replay_guard: ReplayGuard | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
        max_history_entries: int = _MAX_HISTORY_ENTRIES,
    ) -> None:
        if max_history_entries < 1:
            raise ValueError("max_history_entries 必须大于等于 1")
        self._max_history_entries = max_history_entries
        self._config = GrokBotConfig.from_mapping(config)
        if transport is not None:
            self._transport = transport
        elif self._config.transport == "slack_thread":
            self._transport = SlackThreadTransport(
                self._config,
                http_transport=http_transport,
                http_client=http_client,
                sleep_fn=sleep_fn,
                clock=clock,
            )
        else:
            self._transport = StandardWebhookTransport(
                self._config,
                http_transport=http_transport,
                http_client=http_client,
                replay_guard=replay_guard,
                sleep_fn=sleep_fn,
                clock=clock,
            )

        self._tasks_lock = asyncio.Lock()
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._approvals: OrderedDict[str, dict[str, Any]] = OrderedDict()

        self._emit_lock = asyncio.Lock()
        self._events_lock = asyncio.Lock()
        self._sinks: list[EventSink] = []
        self._pending_events: list[OutboundEvent] = []

    @property
    def config(self) -> GrokBotConfig:
        """返回只读脱敏友好配置对象。"""
        return self._config

    @property
    def transport(self) -> GrokTransport:
        """返回当前激活的传输通道实例。"""
        return self._transport

    def _sanitize_error(self, err: AdapterError) -> AdapterError:
        return sanitize_adapter_error(err, config=self._config)

    def _sanitize_outbound_event(self, event: OutboundEvent) -> OutboundEvent:
        if event.event_type == EventType.TASK_ERROR and isinstance(event.payload, ErrorEnvelope):
            cleaned_msg = sanitize_grok_error_message(
                event.payload.message,
                config=self._config,
            )
            if cleaned_msg != event.payload.message:
                safe_envelope = event.payload.model_copy(update={"message": cleaned_msg})
                return event.model_copy(update={"payload": safe_envelope})
        return event

    def _prune_finished_tasks_locked(self) -> None:
        """仅在已完结任务超过上限时按 FIFO 顺序淘汰最旧终态条目，绝不误删活跃任务。"""
        finished_count = sum(
            1 for entry in self._tasks.values() if entry.get("status") in _TERMINAL_TASK_STATES
        )
        if finished_count <= self._max_history_entries:
            return
        to_evict = finished_count - self._max_history_entries
        for tid, entry in list(self._tasks.items()):
            if to_evict <= 0:
                break
            if entry.get("status") in _TERMINAL_TASK_STATES:
                self._tasks.pop(tid, None)
                lock = self._task_locks.get(tid)
                if lock is not None and not lock.locked():
                    self._task_locks.pop(tid, None)
                to_evict -= 1

    def _prune_approvals_locked(self) -> None:
        while len(self._approvals) > self._max_history_entries:
            self._approvals.popitem(last=False)

    async def _emit_event(self, event: OutboundEvent) -> None:
        safe_event = self._sanitize_outbound_event(event)
        async with self._emit_lock:
            async with self._events_lock:
                if not self._sinks:
                    self._pending_events.append(safe_event)
                    return
                targets = list(self._sinks)

            for sink in targets:
                await sink.emit(safe_event)

    async def health_check(self) -> HealthStatus:
        """检查当前通道配置与凭据就绪状态。"""
        try:
            status = await self._transport.health_check()
        except AdapterError as exc:
            raise self._sanitize_error(exc) from exc
        except Exception as exc:  # noqa: BLE001
            safe_detail = redact_grok_text(
                str(exc),
                config=self._config,
                max_length=MAX_ERROR_MESSAGE_LENGTH,
            )
            raise AdapterError(
                AdapterErrorCode.INTERNAL_ERROR,
                f"健康检查执行异常: {safe_detail}",
                cause=exc,
            ) from exc

        cleaned_detail = redact_grok_text(
            status.detail,
            config=self._config,
            max_length=MAX_ERROR_MESSAGE_LENGTH,
        )
        if cleaned_detail != status.detail:
            return status.model_copy(update={"detail": cleaned_detail})
        return status

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        """校验交互上下文后向远端通道派发一轮异步交互，并发安全零串台。"""
        try:
            ctx = (
                turn_ctx
                if isinstance(turn_ctx, TurnContext)
                else TurnContext.model_validate(turn_ctx)
            )
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                f"TurnContext 参数校验失败: {format_validation_error(exc, config=self._config)}",
                retryable=False,
                cause=exc,
            ) from exc

        # 本地强拦截：过滤空白、Unicode 控制/零宽字符，以及无载体非文本请求
        has_text = _has_meaningful_text(ctx.text)
        has_media = ctx.audio_ref is not None or bool(ctx.media_items)
        if ctx.modality == TurnModality.TEXT and not has_text:
            err = AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本交互轮次必须提供有效非空文本",
                retryable=False,
            )
            await self._emit_event(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=err,
                    node_id=ctx.node_id,
                )
            )
            raise err
        if ctx.modality != TurnModality.TEXT and not (has_text or has_media):
            err = AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "非文本交互轮次必须包含有效文本或音频/媒体附件",
                retryable=False,
            )
            await self._emit_event(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=err,
                    node_id=ctx.node_id,
                )
            )
            raise err

        task_id = f"grok-task-{uuid.uuid4().hex}"
        accepted_at_ms = int(time.time() * 1000)

        async with self._tasks_lock:
            self._tasks[task_id] = {
                "task_id": task_id,
                "turn_id": ctx.turn_id,
                "session_id": ctx.session_id,
                "node_id": ctx.node_id,
                "status": "dispatching",
                "created_at_ms": accepted_at_ms,
                "delivery_id": None,
            }
            self._task_locks[task_id] = asyncio.Lock()

        try:
            delivery_id = await self._transport.send_turn(ctx, task_id=task_id)
        except AdapterError as exc:
            safe_exc = self._sanitize_error(exc)
            async with self._tasks_lock:
                if task_id in self._tasks:
                    self._tasks[task_id]["status"] = "error"
                    self._prune_finished_tasks_locked()
            await self._emit_event(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=safe_exc,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
            raise safe_exc from exc
        except Exception as exc:  # noqa: BLE001
            safe_detail = redact_grok_text(
                str(exc),
                config=self._config,
                max_length=MAX_ERROR_MESSAGE_LENGTH,
            )
            wrapped = AdapterError(
                AdapterErrorCode.INTERNAL_ERROR,
                f"派发对话轮次发生未预期错误: {safe_detail}",
                cause=exc,
            )
            async with self._tasks_lock:
                if task_id in self._tasks:
                    self._tasks[task_id]["status"] = "error"
                    self._prune_finished_tasks_locked()
            await self._emit_event(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=wrapped,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
            raise wrapped from exc

        async with self._tasks_lock:
            if task_id in self._tasks:
                # 若派发返回期间入站回调已先更新终态，保持终态不被倒退覆写
                if self._tasks[task_id]["status"] not in _TERMINAL_TASK_STATES:
                    self._tasks[task_id]["status"] = DispatchTaskStatus.QUEUED.value
                self._tasks[task_id]["delivery_id"] = delivery_id

        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=accepted_at_ms,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        """取消运行中的异步任务；并发幂等仅执行一次远端取消且绝不覆写已完结终态。"""
        if not isinstance(task_id, str) or not task_id.strip():
            raise AdapterError(
                AdapterErrorCode.TASK_NOT_FOUND,
                "任务标识 task_id 不能为空",
                retryable=False,
            )

        async with self._tasks_lock:
            if task_id not in self._tasks:
                raise AdapterError(
                    AdapterErrorCode.TASK_NOT_FOUND,
                    f"未找到任务: {redact_grok_text(task_id, config=self._config)}",
                    retryable=False,
                )
            task_lock = self._task_locks.get(task_id)
            if task_lock is None:
                task_lock = asyncio.Lock()
                self._task_locks[task_id] = task_lock

        async with task_lock:
            async with self._tasks_lock:
                task_info = self._tasks.get(task_id)
                if task_info is None:
                    raise AdapterError(
                        AdapterErrorCode.TASK_NOT_FOUND,
                        f"未找到任务: {redact_grok_text(task_id, config=self._config)}",
                        retryable=False,
                    )
                current_status = str(task_info.get("status") or "")
                if current_status in _TERMINAL_TASK_STATES:
                    return CancelAck(
                        task_id=task_id,
                        cancelled=False,
                        final_state=CancelFinalState.ALREADY_FINISHED,
                    )
                prior_status = current_status
                task_info["status"] = "cancelling"
                session_id = str(task_info["session_id"])
                node_id = str(task_info["node_id"])

            try:
                await self._transport.send_cancel(
                    task_id,
                    reason="user_cancel",
                    session_id=session_id,
                    node_id=node_id,
                )
            except AdapterError as exc:
                async with self._tasks_lock:
                    latest = self._tasks.get(task_id)
                    if latest is not None and latest.get("status") == "cancelling":
                        latest["status"] = prior_status
                raise self._sanitize_error(exc) from exc
            except Exception as exc:  # noqa: BLE001
                async with self._tasks_lock:
                    latest = self._tasks.get(task_id)
                    if latest is not None and latest.get("status") == "cancelling":
                        latest["status"] = prior_status
                safe_detail = redact_grok_text(
                    str(exc),
                    config=self._config,
                    max_length=MAX_ERROR_MESSAGE_LENGTH,
                )
                raise AdapterError(
                    AdapterErrorCode.INTERNAL_ERROR,
                    f"取消任务发生未预期错误: {safe_detail}",
                    cause=exc,
                ) from exc

            async with self._tasks_lock:
                latest = self._tasks.get(task_id)
                if latest is None or latest.get("status") in _TERMINAL_TASK_STATES:
                    return CancelAck(
                        task_id=task_id,
                        cancelled=False,
                        final_state=CancelFinalState.ALREADY_FINISHED,
                    )
                latest["status"] = "cancelled"
                self._tasks.move_to_end(task_id)
                self._prune_finished_tasks_locked()

            await self._emit_event(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=session_id,
                    final_state=TaskDoneFinalState.CANCELLED,
                    summary_text="任务已取消",
                    task_id=task_id,
                    node_id=node_id,
                )
            )
            return CancelAck(
                task_id=task_id,
                cancelled=True,
                final_state=CancelFinalState.CANCELLED,
            )

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput | Mapping[str, Any],
    ) -> ApprovalAck:
        """提交终端物理审批裁决并回传给上游通道。"""
        try:
            decision_model = (
                decision
                if isinstance(decision, ApprovalDecisionInput)
                else ApprovalDecisionInput.model_validate(decision)
            )
        except ValidationError as exc:
            err_detail = format_validation_error(exc, config=self._config)
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"ApprovalDecisionInput 参数校验失败: {err_detail}",
                retryable=False,
                cause=exc,
            ) from exc

        if decision_model.approval_id != approval_id:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "approval_id 参数与裁决载荷中的 approval_id 不一致",
                retryable=False,
            )

        try:
            delivery_id = await self._transport.send_approval(approval_id, decision_model)
        except AdapterError as exc:
            raise self._sanitize_error(exc) from exc
        except Exception as exc:  # noqa: BLE001
            safe_detail = redact_grok_text(
                str(exc),
                config=self._config,
                max_length=MAX_ERROR_MESSAGE_LENGTH,
            )
            raise AdapterError(
                AdapterErrorCode.INTERNAL_ERROR,
                f"提交审批裁决发生未预期错误: {safe_detail}",
                cause=exc,
            ) from exc

        async with self._tasks_lock:
            self._approvals[approval_id] = {
                "approval_id": approval_id,
                "interaction_id": decision_model.interaction_id,
                "decision": str(decision_model.decision),
                "source": str(decision_model.source),
                "delivery_id": delivery_id,
                "recorded_at_ms": int(time.time() * 1000),
            }
            self._approvals.move_to_end(approval_id)
            self._prune_approvals_locked()
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: EventSink) -> None:
        """注册事件接收槽并按严格 FIFO 串行顺序冲刷未订阅前的积压事件。"""
        if not isinstance(sink, EventSink):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "事件接收槽必须实现异步 emit(event) 方法",
                retryable=False,
            )

        async with self._emit_lock:
            async with self._events_lock:
                if sink not in self._sinks:
                    self._sinks.append(sink)
                buffered = list(self._pending_events)
                self._pending_events.clear()

            for event in buffered:
                await sink.emit(event)

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        """Grok Bot 适配器未启用实时双工语音流能力，固定抛出 UNSUPPORTED_CAPABILITY。"""
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"xAI Grok Bot 适配器未启用 realtime_voice 能力 (session={session.session_id})",
            retryable=False,
        )

    async def handle_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> dict[str, Any]:
        """接收并校验入站回调请求，回填任务上下文并将 OutboundEvent 推送给订阅接收槽。"""
        try:
            result, detailed_events = await self._transport.handle_inbound_with_context(
                headers,
                raw_body,
                now=now,
                raise_on_replay=raise_on_replay,
            )
        except AdapterError as exc:
            raise self._sanitize_error(exc) from exc

        for event, has_explicit_session in detailed_events:
            enriched_event = event
            if event.task_id:
                async with self._tasks_lock:
                    task_entry = self._tasks.get(event.task_id)
                    if task_entry is not None:
                        updates: dict[str, Any] = {}
                        if not has_explicit_session and task_entry.get("session_id"):
                            updates["session_id"] = str(task_entry["session_id"])
                        if event.node_id is None and task_entry.get("node_id"):
                            updates["node_id"] = str(task_entry["node_id"])
                        if updates:
                            enriched_event = event.model_copy(update=updates)

                        if event.event_type == EventType.TASK_DONE:
                            final_state = str(getattr(event.payload, "final_state", "completed"))
                            if task_entry.get("status") not in {"cancelled", "error"}:
                                task_entry["status"] = final_state
                                self._tasks.move_to_end(event.task_id)
                                self._prune_finished_tasks_locked()
                        elif event.event_type == EventType.TASK_ERROR:
                            task_entry["status"] = "error"
                            self._tasks.move_to_end(event.task_id)
                            self._prune_finished_tasks_locked()

            await self._emit_event(enriched_event)

        return result

    async def handle_inbound_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> dict[str, Any]:
        """handle_webhook 的兼容别名入口。"""
        return await self.handle_webhook(
            headers,
            raw_body,
            now=now,
            raise_on_replay=raise_on_replay,
        )

    async def get_task_snapshot(self, task_id: str) -> dict[str, Any] | None:
        """获取指定任务的只读状态快照（用于状态诊断与并发验证）。"""
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            return dict(entry) if entry is not None else None

    async def close(self) -> None:
        """释放传输层持有的异步客户端连接。"""
        await self._transport.aclose()

    def __repr__(self) -> str:
        return f"GrokBotAdapter(bot_id={self.bot_id!r}, config={self._config!r})"


def create_adapter(config: Mapping[str, Any] | GrokBotConfig | None = None) -> GrokBotAdapter:
    """适配器标准动态加载工厂函数。"""
    return GrokBotAdapter(config=config)


__all__ = ["GrokBotAdapter", "create_adapter"]
