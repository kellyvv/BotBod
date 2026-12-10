"""字节小豆适配器核心实现（严格对齐 Adapter-ABI/1.0 六大异步接口）。"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    ApprovalAck,
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventDeduplicator,
    EventSink,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
    VoiceSessionInput,
    VoiceStreamHandle,
    truncate_text_utf8_bytes,
)
from .config import XiaodouConfig
from .models import InboundEventKind, PendingApprovalRecord, TaskRecord
from .redaction import (
    build_sanitized_error,
    install_xiaodou_log_filter,
    redact_xiaodou_text,
)
from .transport import XiaodouTransport, create_transport

_LOGGER = logging.getLogger(__name__)
_TRUNCATE_SUFFIX = "...[已截断]"
_MAX_CARD_BODY_CHARS = 2048
_MAX_TRACKED_TASKS = 4096
_MAX_TRACKED_APPROVALS = 4096
_MAX_EVICTED_ABORTED_IDS = 65536


class XiaodouAdapter(BotAdapter):
    """字节小豆合规过渡适配器（飞书/钉钉双端桥接 + 开放连接器演进预留）。"""

    def __init__(
        self,
        config: XiaodouConfig | Mapping[str, Any] | None = None,
        *,
        transport: XiaodouTransport | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        if config is None:
            self._config = XiaodouConfig()
        elif isinstance(config, XiaodouConfig):
            self._config = config
        else:
            self._config = XiaodouConfig.model_validate(dict(config))

        self._clock = clock or time.time
        self._redacting_filter = install_xiaodou_log_filter(self._config.collect_all_secrets())

        self._transport = transport or create_transport(
            self._config,
            http_transport=http_transport,
            clock=self._clock,
            sleep_fn=sleep_fn,
        )
        self._deduplicator = EventDeduplicator(
            ttl_seconds=self._config.dedup_ttl_seconds,
            clock=self._clock,
        )
        self._sinks: list[EventSink] = []
        self._tasks: dict[str, TaskRecord] = {}
        self._cancel_locks: dict[str, asyncio.Lock] = {}
        self._approvals: dict[str, PendingApprovalRecord] = {}
        self._evicted_aborted_ids: OrderedDict[str, None] = OrderedDict()

    @property
    def config(self) -> XiaodouConfig:
        return self._config

    @property
    def transport(self) -> XiaodouTransport:
        return self._transport

    def _prune_tasks(self) -> None:
        if len(self._tasks) < _MAX_TRACKED_TASKS:
            return
        finished_keys = [
            tid
            for tid, rec in self._tasks.items()
            if rec.cancelled or rec.status == DispatchTaskStatus.COMPLETED
        ]
        for tid in finished_keys:
            if len(self._tasks) < _MAX_TRACKED_TASKS:
                break
            self._tasks.pop(tid, None)
            self._cancel_locks.pop(tid, None)
        while len(self._tasks) >= _MAX_TRACKED_TASKS:
            oldest_key = next(iter(self._tasks))
            self._tasks.pop(oldest_key, None)
            self._cancel_locks.pop(oldest_key, None)

    def _record_evicted_approval(
        self,
        approval_id: str,
        record: PendingApprovalRecord | None,
    ) -> None:
        if record is None or not record.aborted:
            return
        self._evicted_aborted_ids[approval_id] = None
        self._evicted_aborted_ids.move_to_end(approval_id)
        while len(self._evicted_aborted_ids) > _MAX_EVICTED_ABORTED_IDS:
            self._evicted_aborted_ids.popitem(last=False)

    def _prune_approvals(self) -> None:
        if len(self._approvals) < _MAX_TRACKED_APPROVALS:
            return
        approved_keys = [
            aid
            for aid, rec in self._approvals.items()
            if rec.resolved and not rec.aborted
        ]
        for aid in approved_keys:
            if len(self._approvals) < _MAX_TRACKED_APPROVALS:
                break
            self._approvals.pop(aid, None)
        resolved_keys = [aid for aid, rec in self._approvals.items() if rec.resolved]
        for aid in resolved_keys:
            if len(self._approvals) < _MAX_TRACKED_APPROVALS:
                break
            rec = self._approvals.pop(aid, None)
            self._record_evicted_approval(aid, rec)
        while len(self._approvals) >= _MAX_TRACKED_APPROVALS:
            oldest_key = next(iter(self._approvals))
            rec = self._approvals.pop(oldest_key, None)
            self._record_evicted_approval(oldest_key, rec)

    def register_pending_approval(
        self,
        *,
        approval_id: str,
        session_id: str,
        pending_text: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """登记待物理终端审批的挂起外部发送动作。"""
        if approval_id in self._evicted_aborted_ids:
            raise build_sanitized_error(
                AdapterErrorCode.PERMISSION_DENIED,
                f"物理审批 {approval_id} 已处于不可逆中止终态，禁止重新登记覆盖",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )
        existing = self._approvals.get(approval_id)
        if existing is not None and (existing.aborted or existing.resolved):
            err_code = (
                AdapterErrorCode.PERMISSION_DENIED
                if existing.aborted
                else AdapterErrorCode.APPROVAL_EXPIRED
            )
            raise build_sanitized_error(
                err_code,
                f"物理审批 {approval_id} 已处于终态，禁止重新登记覆盖",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )
        if existing is None:
            self._prune_approvals()
        self._approvals[approval_id] = PendingApprovalRecord(
            approval_id=approval_id,
            session_id=session_id,
            task_id=task_id,
            pending_text=pending_text,
            aborted=False,
            resolved=False,
        )

    async def health_check(self) -> HealthStatus:
        started = time.monotonic()
        if not self._transport.is_configured():
            elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round(elapsed_ms, 3),
                detail=(
                    f"字节小豆适配器 ({self._transport.platform_name}) 尚未配置有效凭据，"
                    "已安全隔离且不影响其余适配器运行"
                ),
            )
        try:
            return await self._transport.check_health()
        except Exception as exc:
            elapsed_ms = max(0.0, (time.monotonic() - started) * 1000.0)
            safe_detail = redact_xiaodou_text(
                f"健康检查异常: {exc}",
                extra_secrets=self._config.collect_all_secrets(),
            )
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=round(elapsed_ms, 3),
                detail=safe_detail[:512],
            )

    def _clip_for_device(self, text: str, *, max_chars: int | None = None) -> str:
        clipped = truncate_text_utf8_bytes(
            text,
            self._config.max_device_text_bytes,
            suffix=_TRUNCATE_SUFFIX,
        )
        if max_chars is not None and len(clipped) > max_chars:
            suffix = _TRUNCATE_SUFFIX
            limit = max(0, max_chars - len(suffix))
            clipped = (
                f"{clipped[:limit]}{suffix}"
                if max_chars > len(suffix)
                else clipped[:max_chars]
            )
            clipped = truncate_text_utf8_bytes(
                clipped,
                self._config.max_device_text_bytes,
                suffix=_TRUNCATE_SUFFIX,
            )
        return clipped

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        if not self._transport.is_configured():
            raise build_sanitized_error(
                AdapterErrorCode.AUTH_INVALID,
                f"字节小豆 ({self._transport.platform_name}) 凭据未配置，无法派发交互回合",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        if turn_ctx.modality == TurnModality.TEXT and (
            not turn_ctx.text or not turn_ctx.text.strip()
        ):
            raise build_sanitized_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本模态请求缺少有效的非空文本内容",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        # 若上下文显式关联审批单且已被物理审批拒绝，则硬拦截绝不向外发送业务消息
        approval_id_hint: str | None = None
        if turn_ctx.origin_widget is not None:
            extras = turn_ctx.origin_widget.model_extra or {}
            if isinstance(extras.get("approval_id"), str):
                approval_id_hint = extras["approval_id"]
        if approval_id_hint and (
            approval_id_hint in self._evicted_aborted_ids
            or (
                approval_id_hint in self._approvals
                and self._approvals[approval_id_hint].aborted
            )
        ):
            raise build_sanitized_error(
                AdapterErrorCode.PERMISSION_DENIED,
                f"物理审批 {approval_id_hint} 已被拒绝或中止，已阻断外部消息发送",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        task_id = f"xiaodou-{turn_ctx.turn_id}-{uuid.uuid4().hex[:8]}"[:128]
        outbound_text = (
            turn_ctx.text
            if turn_ctx.text and turn_ctx.text.strip()
            else (turn_ctx.user_intent_summary or f"[{turn_ctx.modality}] 硬件交互请求")
        )
        clipped_outbound = self._clip_for_device(outbound_text)

        self._prune_tasks()
        self._tasks[task_id] = TaskRecord(
            task_id=task_id,
            turn_id=turn_ctx.turn_id,
            session_id=turn_ctx.session_id,
            node_id=turn_ctx.node_id,
            bot_id=turn_ctx.bot_id,
            status=DispatchTaskStatus.RUNNING,
            approval_id=approval_id_hint,
        )

        sanitized_dispatch_err: AdapterError | None = None
        try:
            await self._transport.send_message(
                session_id=turn_ctx.session_id,
                text=clipped_outbound,
                task_id=task_id,
                metadata={"node_id": turn_ctx.node_id, "turn_id": turn_ctx.turn_id},
            )
        except AdapterError as exc:
            self._tasks.pop(task_id, None)
            sanitized_dispatch_err = build_sanitized_error(
                exc.code,
                exc.message,
                extra_secrets=self._config.collect_all_secrets(),
                retryable=exc.retryable,
                retry_after_ms=exc.retry_after_ms,
                upstream_status=exc.upstream_status,
                http_status=exc.http_status,
                cause=exc.cause,
            )
        except Exception as exc:
            self._tasks.pop(task_id, None)
            sanitized_dispatch_err = build_sanitized_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"字节小豆派发消息至开放通道失败: {exc}",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=True,
                cause=exc,
            )
        if sanitized_dispatch_err is not None:
            raise sanitized_dispatch_err from sanitized_dispatch_err.cause

        accepted_ms = int(self._clock() * 1000)
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=max(0, accepted_ms),
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        if not task_id or not task_id.strip():
            raise build_sanitized_error(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "取消任务时 task_id 不能为空",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        record = self._tasks.get(task_id)
        if record is None:
            raise build_sanitized_error(
                AdapterErrorCode.TASK_NOT_FOUND,
                f"未找到指定任务 {task_id}",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        lock = self._cancel_locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            record = self._tasks.get(task_id)
            if record is None:
                raise build_sanitized_error(
                    AdapterErrorCode.TASK_NOT_FOUND,
                    f"未找到指定任务 {task_id}",
                    extra_secrets=self._config.collect_all_secrets(),
                    retryable=False,
                )
            if record.cancelled or record.status == DispatchTaskStatus.COMPLETED:
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )

            await self._transport.cancel_task(task_id=task_id)
            record.cancelled = True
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
            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"审批单号不匹配: 参数 {approval_id} 与裁决载荷 {decision.approval_id} 不一致",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        if approval_id in self._evicted_aborted_ids:
            raise build_sanitized_error(
                AdapterErrorCode.PERMISSION_DENIED,
                f"物理审批 {approval_id} 已处于不可逆中止终态，拒绝重放裁决",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        record = self._approvals.get(approval_id)
        if record is not None and (record.resolved or record.aborted):
            # 终态不可逆守卫：已拒绝或已裁决的审批单禁止重放覆写翻盘
            if record.aborted:
                raise build_sanitized_error(
                    AdapterErrorCode.PERMISSION_DENIED,
                    f"物理审批 {approval_id} 已处于不可逆中止终态，拒绝重放裁决",
                    extra_secrets=self._config.collect_all_secrets(),
                    retryable=False,
                )
            raise build_sanitized_error(
                AdapterErrorCode.APPROVAL_EXPIRED,
                f"物理审批 {approval_id} 已完成终态裁决，禁止重复提交",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )

        if record is None:
            self._prune_approvals()
            record = PendingApprovalRecord(
                approval_id=approval_id,
                session_id=f"approval-{approval_id}",
            )
            self._approvals[approval_id] = record

        record.decision = decision.decision
        record.resolved = True

        if decision.decision in {
            ApprovalDecisionValue.DENY,
            ApprovalDecisionValue.TIMEOUT,
            ApprovalDecisionValue.CANCELLED,
        }:
            # 拒绝/超时/取消：立刻清理待发业务文本并标记中止，确保外发业务消息端点零调用
            record.aborted = True
            record.pending_text = None
            await self._transport.send_approval_decision(
                approval_id=approval_id,
                decision=decision,
                aborted_outbound=True,
                task_id=record.task_id,
            )
            await self._emit_to_sinks(
                OutboundEvent.task_done(
                    bot_id=self._config.bot_id,
                    session_id=record.session_id,
                    task_id=record.task_id,
                    final_state=TaskDoneFinalState.CANCELLED,
                    summary_text=f"物理审批 {approval_id} 已拒绝/中止，未发送外部业务消息",
                )
            )
            return ApprovalAck(accepted=True, approval_id=approval_id)

        # 审批通过：放行待发业务消息（若存在）并同步审批放行状态
        pending_text = record.pending_text
        record.aborted = False
        record.pending_text = None
        if pending_text is not None and pending_text.strip():
            await self._transport.send_message(
                session_id=record.session_id,
                text=self._clip_for_device(pending_text),
                task_id=record.task_id,
                metadata={"approval_id": approval_id},
            )

        await self._transport.send_approval_decision(
            approval_id=approval_id,
            decision=decision,
            aborted_outbound=False,
            task_id=record.task_id,
        )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: EventSink) -> None:
        if not isinstance(sink, EventSink):
            raise build_sanitized_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                "subscribe_events 需要实现 EventSink 协议的接收槽对象",
                extra_secrets=self._config.collect_all_secrets(),
                retryable=False,
            )
        if sink not in self._sinks:
            self._sinks.append(sink)

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        raise build_sanitized_error(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            f"字节小豆过渡适配器暂未开启实时语音流能力 (session={session.session_id})",
            extra_secrets=self._config.collect_all_secrets(),
            retryable=False,
        )

    async def _emit_to_sinks(self, event: OutboundEvent) -> None:
        for sink in list(self._sinks):
            await sink.emit(event)

    async def handle_inbound_callback(
        self,
        headers: Mapping[str, str],
        body: bytes | str,
        *,
        now: int | None = None,
    ) -> dict[str, Any]:
        """处理来自飞书或钉钉开放平台的入站回调：验签 -> 握手 -> 去重 -> 转换推送。"""
        outcome = await self._transport.verify_and_parse_callback(
            headers=headers,
            body=body,
            now=now,
        )
        if outcome.is_challenge:
            assert outcome.challenge_response is not None
            return outcome.challenge_response

        parsed = outcome.event
        if parsed is None:
            return {"accepted": True, "deduplicated": False, "emitted_count": 0, "events": []}

        # 仅在身份验签成功后执行幂等去重，按平台分命名空间防碰撞
        is_first = await self._deduplicator.accept_once(
            parsed.event_id,
            namespace=self._transport.platform_name,
        )
        if not is_first:
            return {"accepted": True, "deduplicated": True, "emitted_count": 0, "events": []}

        emitted: list[OutboundEvent] = []
        ts_ms = max(0, int(self._clock() * 1000))

        if parsed.kind == InboundEventKind.TEXT:
            safe_text = self._clip_for_device(parsed.text)
            emitted.append(
                OutboundEvent.text_delta(
                    bot_id=self._config.bot_id,
                    session_id=parsed.session_id,
                    text=safe_text,
                    final=True,
                    task_id=parsed.task_id,
                    ts_ms=ts_ms,
                    platform=self._transport.platform_name,
                    event_id=parsed.event_id,
                )
            )
        elif parsed.kind == InboundEventKind.INTERACTIVE_CARD:
            safe_title = (parsed.card_title or "交互卡片")[:128]
            raw_body = parsed.card_body or parsed.text or safe_title
            safe_body = self._clip_for_device(raw_body, max_chars=_MAX_CARD_BODY_CHARS)
            emitted.append(
                OutboundEvent.assistant_card(
                    bot_id=self._config.bot_id,
                    session_id=parsed.session_id,
                    card_id=(parsed.card_id or parsed.event_id)[:64],
                    title=safe_title,
                    body=safe_body,
                    task_id=parsed.task_id,
                    ts_ms=ts_ms,
                    platform=self._transport.platform_name,
                    event_id=parsed.event_id,
                )
            )
        else:
            # 损坏或残缺卡片安全降级为文本错误提示，严禁抛异常崩掉网关
            safe_notice = self._clip_for_device(
                parsed.text or "外部交互卡片解析失败，已安全降级为文本提示"
            )
            emitted.append(
                OutboundEvent.text_delta(
                    bot_id=self._config.bot_id,
                    session_id=parsed.session_id,
                    text=safe_notice,
                    final=True,
                    task_id=parsed.task_id,
                    ts_ms=ts_ms,
                    platform=self._transport.platform_name,
                    degraded_from_card=True,
                    reason=parsed.raw_error_reason or "card_parse_degraded",
                )
            )

        for event in emitted:
            await self._emit_to_sinks(event)

        return {
            "accepted": True,
            "deduplicated": False,
            "emitted_count": len(emitted),
            "events": [ev.to_abi_dict() for ev in emitted],
        }

    async def close(self) -> None:
        await self._transport.close()


ByteDanceXiaodouAdapter = XiaodouAdapter

__all__ = [
    "ByteDanceXiaodouAdapter",
    "XiaodouAdapter",
]
