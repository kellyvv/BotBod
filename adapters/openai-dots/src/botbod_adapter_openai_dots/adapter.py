"""OpenAI Dots 核心适配器编排层（实现 Adapter-ABI/1.0 六大异步契约）。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from ._sdk_compat import botbod_adapter_sdk
from .config import OpenAIDotsConfig
from .transport import (
    DotsTransport,
    TransportCallbackAction,
    TransportSendRequest,
    create_dots_transport,
)

AdapterError = botbod_adapter_sdk.AdapterError
AdapterErrorCode = botbod_adapter_sdk.AdapterErrorCode
AgentLifecycleState = botbod_adapter_sdk.AgentLifecycleState
ApprovalAck = botbod_adapter_sdk.ApprovalAck
ApprovalDecisionInput = botbod_adapter_sdk.ApprovalDecisionInput
BotAdapter = botbod_adapter_sdk.BotAdapter
CancelAck = botbod_adapter_sdk.CancelAck
CancelFinalState = botbod_adapter_sdk.CancelFinalState
DispatchAck = botbod_adapter_sdk.DispatchAck
DispatchTaskStatus = botbod_adapter_sdk.DispatchTaskStatus
EventSink = botbod_adapter_sdk.EventSink
HealthStatus = botbod_adapter_sdk.HealthStatus
OutboundEvent = botbod_adapter_sdk.OutboundEvent
TaskDoneFinalState = botbod_adapter_sdk.TaskDoneFinalState
TurnContext = botbod_adapter_sdk.TurnContext
VoiceSessionInput = botbod_adapter_sdk.VoiceSessionInput
VoiceStreamHandle = botbod_adapter_sdk.VoiceStreamHandle

LOGGER = logging.getLogger("botbod.adapters.openai_dots")
_MAX_AUDIT_RECORDS = 500


@dataclass
class _TaskRecord:
    task_id: str
    turn_id: str
    session_id: str
    node_id: str
    bot_id: str
    channel_ref: str
    thread_ref: str
    status: str
    created_at_ms: int


class OpenAIDotsAdapter(BotAdapter):
    """OpenAI Dots 北向混合桥接适配器，核心逻辑仅依赖 DotsTransport 抽象接口。"""

    def __init__(
        self,
        config: OpenAIDotsConfig | Mapping[str, Any] | None = None,
        *,
        transport: DotsTransport | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(config, OpenAIDotsConfig):
            self._config = config
        elif config is None:
            self._config = OpenAIDotsConfig()
        else:
            self._config = OpenAIDotsConfig.model_validate(config)

        self._transport = transport or create_dots_transport(
            self._config,
            http_transport=http_transport,
            sleep_fn=sleep_fn,
            clock=clock,
        )
        self._sinks: list[EventSink] = []
        self._tasks: dict[str, _TaskRecord] = {}
        self._session_bindings: dict[str, tuple[str, str, str | None]] = {}
        self._thread_to_session: dict[tuple[str, str], tuple[str, str | None, str | None]] = {}
        self._processed_approvals: dict[str, ApprovalDecisionInput] = {}
        self._used_approval_nonces: set[str] = set()
        self._approval_lock = asyncio.Lock()
        self._cancel_locks: dict[str, asyncio.Lock] = {}
        self._audit_records: list[dict[str, Any]] = []

    @property
    def config(self) -> OpenAIDotsConfig:
        """返回只读配置实例。"""
        return self._config

    @property
    def transport(self) -> DotsTransport:
        """返回当前绑定的 DotsTransport 实现实例。"""
        return self._transport

    @property
    def audit_records(self) -> tuple[dict[str, Any], ...]:
        """汇总适配器自身与传输层的脱敏审计记录快照。"""
        transport_audits = getattr(self._transport, "audit_records", ())
        return tuple(list(self._audit_records) + list(transport_audits))

    def _append_audit_record(self, detail: dict[str, Any]) -> None:
        self._audit_records.append(detail)
        if len(self._audit_records) > _MAX_AUDIT_RECORDS:
            self._audit_records = self._audit_records[-_MAX_AUDIT_RECORDS:]

    def _sanitize_adapter_error(self, exc: AdapterError) -> AdapterError:
        return AdapterError(
            exc.code,
            self._config.redact_sensitive_text(exc.message),
            retryable=exc.retryable,
            retry_after_ms=exc.retry_after_ms,
            upstream_status=exc.upstream_status,
            http_status=exc.http_status,
            cause=None,
        )

    async def _emit(self, event: OutboundEvent) -> None:
        for sink in list(self._sinks):
            await sink.emit(event)

    async def health_check(self) -> HealthStatus:
        return await self._transport.health_check()

    def _extract_turn_text(self, turn_ctx: TurnContext) -> str:
        if turn_ctx.text is not None:
            cleaned = turn_ctx.text.strip()
            if cleaned:
                return cleaned
            if turn_ctx.user_intent_summary and turn_ctx.user_intent_summary.strip():
                return turn_ctx.user_intent_summary.strip()
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "轮次文本不能为纯空白字符串",
            )

        if turn_ctx.user_intent_summary and turn_ctx.user_intent_summary.strip():
            return turn_ctx.user_intent_summary.strip()

        if turn_ctx.audio_ref is not None or turn_ctx.media_items:
            return f"[BotBod 多模态输入: modality={turn_ctx.modality}]"

        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            "TurnContext 必须提供非空 text、user_intent_summary 或媒体引用",
        )

    def _allocate_task_id(self, turn_id: str) -> str:
        candidate = f"task_{turn_id}"
        if candidate not in self._tasks:
            return candidate
        return f"task_{turn_id}_{uuid.uuid4().hex[:6]}"

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        text_to_send = self._extract_turn_text(turn_ctx)
        task_id = self._allocate_task_id(turn_ctx.turn_id)
        bound = self._session_bindings.get(turn_ctx.session_id)

        req = TransportSendRequest(
            session_id=turn_ctx.session_id,
            turn_id=turn_ctx.turn_id,
            text=text_to_send,
            channel_ref=bound[0] if bound else None,
            thread_ref=bound[1] if bound else None,
            media_items=list(turn_ctx.media_items or []),
            metadata={
                "node_id": turn_ctx.node_id,
                "bot_id": turn_ctx.bot_id,
                "modality": str(turn_ctx.modality),
            },
        )

        try:
            res = await self._transport.send_message(req)
        except AdapterError as exc:
            safe_exc = self._sanitize_adapter_error(exc)
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=turn_ctx.bot_id,
                    session_id=turn_ctx.session_id,
                    error=safe_exc,
                    task_id=task_id,
                    node_id=turn_ctx.node_id,
                )
            )
            raise safe_exc from None

        self._session_bindings[turn_ctx.session_id] = (
            res.channel_ref,
            res.thread_ref,
            turn_ctx.node_id,
        )
        self._thread_to_session[(res.channel_ref, res.thread_ref)] = (
            turn_ctx.session_id,
            turn_ctx.node_id,
            task_id,
        )
        self._tasks[task_id] = _TaskRecord(
            task_id=task_id,
            turn_id=turn_ctx.turn_id,
            session_id=turn_ctx.session_id,
            node_id=turn_ctx.node_id,
            bot_id=turn_ctx.bot_id,
            channel_ref=res.channel_ref,
            thread_ref=res.thread_ref,
            status=DispatchTaskStatus.RUNNING.value,
            created_at_ms=res.accepted_at_ms,
        )

        await self._emit(
            OutboundEvent.agent_status(
                bot_id=turn_ctx.bot_id,
                session_id=turn_ctx.session_id,
                state=AgentLifecycleState.THINKING,
                detail="指令已通过 Dots 传输层投递，等待响应",
                task_id=task_id,
                node_id=turn_ctx.node_id,
            )
        )
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=res.accepted_at_ms,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        rec = self._tasks.get(task_id)
        if rec is None:
            raise AdapterError(
                AdapterErrorCode.TASK_NOT_FOUND,
                f"未找到任务 {task_id}",
            )

        lock = self._cancel_locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            rec = self._tasks.get(task_id)
            if rec is None:
                raise AdapterError(
                    AdapterErrorCode.TASK_NOT_FOUND,
                    f"未找到任务 {task_id}",
                )
            if rec.status in {"completed", "cancelled"}:
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )

            try:
                await self._transport.cancel_remote_task(
                    task_id,
                    channel_ref=rec.channel_ref,
                    thread_ref=rec.thread_ref,
                )
            except AdapterError as exc:
                raise self._sanitize_adapter_error(exc) from None
            rec.status = "cancelled"

        await self._emit(
            OutboundEvent.task_done(
                bot_id=rec.bot_id,
                session_id=rec.session_id,
                final_state=TaskDoneFinalState.CANCELLED,
                summary_text=f"任务 {task_id} 已取消",
                task_id=task_id,
                node_id=rec.node_id,
            )
        )
        await self._emit(
            OutboundEvent.agent_status(
                bot_id=rec.bot_id,
                session_id=rec.session_id,
                state=AgentLifecycleState.IDLE,
                detail="任务取消完成",
                task_id=task_id,
                node_id=rec.node_id,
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
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        if approval_id != decision.approval_id:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "submit_approval 入参 approval_id 与 decision.approval_id 不一致",
            )
        async with self._approval_lock:
            if (
                approval_id in self._processed_approvals
                or decision.nonce_token in self._used_approval_nonces
            ):
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"审批请求 {approval_id} 已提交或防重放凭证已消费",
                )

            latest_channel: str | None = None
            latest_thread: str | None = None
            if self._session_bindings:
                latest_channel, latest_thread, _ = next(
                    reversed(self._session_bindings.values())
                )

            try:
                ack = await self._transport.submit_approval_feedback(
                    approval_id,
                    decision,
                    channel_ref=latest_channel,
                    thread_ref=latest_thread,
                )
            except AdapterError as exc:
                raise self._sanitize_adapter_error(exc) from None
            self._processed_approvals[approval_id] = decision
            self._used_approval_nonces.add(decision.nonce_token)
            return ack

    async def subscribe_events(self, sink: EventSink) -> None:
        if sink not in self._sinks:
            self._sinks.append(sink)

    def _resolve_session_for_thread(
        self,
        channel_ref: str | None,
        thread_ref: str | None,
    ) -> tuple[str, str | None, str | None]:
        if channel_ref and thread_ref:
            found = self._thread_to_session.get((channel_ref, thread_ref))
            if found is not None:
                return found

        if thread_ref:
            for (bound_ch, bound_th), binding in self._thread_to_session.items():
                if bound_th == thread_ref and (channel_ref is None or bound_ch == channel_ref):
                    return binding

        if len(self._session_bindings) == 1:
            only_session, (_, _, only_node) = next(iter(self._session_bindings.items()))
            return only_session, only_node, None

        fallback_ch = channel_ref or self._config.default_channel_id or "default"
        fallback_th = thread_ref or "main"
        return f"slack:{fallback_ch}:{fallback_th}", None, None

    async def _emit_inbound_message(
        self,
        *,
        text: str,
        title: str,
        channel_ref: str | None,
        thread_ref: str | None,
        session_id: str | None = None,
        node_id: str | None = None,
        task_id: str | None = None,
        ts_ms: int | None = None,
    ) -> list[OutboundEvent]:
        cleaned_text = (text or "").strip()
        if not cleaned_text:
            return []

        resolved_session, resolved_node, resolved_task = self._resolve_session_for_thread(
            channel_ref,
            thread_ref,
        )
        final_session = session_id or resolved_session
        final_node = node_id if node_id is not None else resolved_node
        final_task = task_id if task_id is not None else resolved_task

        if final_task is not None:
            rec = self._tasks.get(final_task)
            if rec is not None:
                if rec.status == "cancelled":
                    return []
                rec.status = "completed"

        safe_title = (title or "OpenAI Dots 回复").strip()[:128] or "OpenAI Dots 回复"
        safe_body = cleaned_text[: self._config.max_card_body_chars]
        card_id = f"dots_{uuid.uuid4().hex[:12]}"

        emitted = [
            OutboundEvent.text_delta(
                bot_id=self._config.bot_id,
                session_id=final_session,
                text=cleaned_text,
                final=True,
                task_id=final_task,
                node_id=final_node,
                ts_ms=ts_ms,
            ),
            OutboundEvent.assistant_card(
                bot_id=self._config.bot_id,
                session_id=final_session,
                card_id=card_id,
                title=safe_title,
                body=safe_body,
                task_id=final_task,
                node_id=final_node,
                ts_ms=ts_ms,
            ),
            OutboundEvent.task_done(
                bot_id=self._config.bot_id,
                session_id=final_session,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=safe_body[:256],
                task_id=final_task,
                node_id=final_node,
                ts_ms=ts_ms,
            ),
        ]
        for event in emitted:
            await self._emit(event)
        return emitted

    async def handle_slack_event(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> tuple[int, dict[str, Any]]:
        """处理来自 Slack Events API 的入站回调，返回 (HTTP 状态码, JSON 字典)。"""
        try:
            result = await self._transport.verify_and_parse_callback(headers, raw_body)
        except AdapterError as exc:
            safe_exc = self._sanitize_adapter_error(exc)
            status_code = safe_exc.http_status or (
                401
                if safe_exc.code
                in {AdapterErrorCode.AUTH_INVALID, AdapterErrorCode.AUTH_EXPIRED}
                else 400
            )
            return status_code, {"ok": False, "error": safe_exc.to_dict()}

        if result.action == TransportCallbackAction.CHALLENGE:
            return 200, dict(result.challenge_response or {})

        if result.action == TransportCallbackAction.IGNORE:
            if result.audit_detail:
                self._append_audit_record(result.audit_detail)
            return 200, {
                "ok": True,
                "ignored": True,
                "reason": result.ignore_reason or "ignored",
            }

        cleaned_text = (result.text or "").strip()
        if not cleaned_text:
            return 200, {
                "ok": True,
                "ignored": True,
                "reason": "empty_content",
                "accepted": False,
                "event_id": result.event_id,
                "emitted_count": 0,
            }

        emitted = await self._emit_inbound_message(
            text=cleaned_text,
            title=result.title or "OpenAI Dots 回复",
            channel_ref=result.channel_ref,
            thread_ref=result.thread_ref,
        )
        return 200, {
            "ok": True,
            "accepted": bool(emitted),
            "event_id": result.event_id,
            "emitted_count": len(emitted),
        }

    async def handle_webhook_event(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> tuple[int, dict[str, Any]]:
        """通用入站回调处理入口别名，委托至 handle_slack_event。"""
        return await self.handle_slack_event(headers, raw_body)

    async def pull_thread_replies(
        self,
        channel_ref: str,
        thread_ref: str,
        *,
        session_id: str | None = None,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[OutboundEvent]:
        """主动经传输层拉取指定线程增量回复并投递至中枢事件总线。"""
        try:
            messages = await self._transport.fetch_thread_context(
                channel_ref,
                thread_ref,
                oldest=oldest,
                limit=limit,
            )
        except AdapterError as exc:
            raise self._sanitize_adapter_error(exc) from None
        all_events: list[OutboundEvent] = []
        for msg in messages:
            cleaned_text = (msg.text or "").strip()
            if msg.is_self_echo or not cleaned_text:
                continue
            emitted = await self._emit_inbound_message(
                text=cleaned_text,
                title="OpenAI Dots 线程回复",
                channel_ref=msg.channel_ref,
                thread_ref=msg.thread_ref,
                session_id=session_id,
                ts_ms=msg.ts_ms,
            )
            all_events.extend(emitted)
        return all_events

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"OpenAI Dots 适配器暂不支持实时双工语音流 (session={session.session_id})",
        )

    async def close(self) -> None:
        await self._transport.close()


OpenAiDotsAdapter = OpenAIDotsAdapter


def create_adapter(
    config: OpenAIDotsConfig | Mapping[str, Any] | None = None,
    *,
    transport: DotsTransport | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] | None = None,
) -> OpenAIDotsAdapter:
    """创建 OpenAIDotsAdapter 实例的标准工厂函数。"""
    return OpenAIDotsAdapter(
        config,
        transport=transport,
        http_transport=http_transport,
        sleep_fn=sleep_fn,
        clock=clock,
    )


__all__ = [
    "OpenAIDotsAdapter",
    "OpenAiDotsAdapter",
    "create_adapter",
]
