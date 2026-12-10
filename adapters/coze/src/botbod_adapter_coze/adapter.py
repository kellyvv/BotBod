"""字节扣子（Coze）北向适配器主实现（严格对齐 Adapter-ABI/1.0）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import Callable, Mapping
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
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    VoiceSessionInput,
)
from .config import CozeConfig, is_loopback_url
from .errors import make_coze_error
from .sse_engine import run_sse_chat_turn
from .voice_engine import (
    CozeRealtimeVoiceSession,
    CozeVoiceStreamHandle,
    create_voice_stream_id,
    validate_voice_session_input,
)


@dataclass(slots=True)
class _ActiveTaskState:
    task_id: str
    session_id: str
    node_id: str
    cancel_event: asyncio.Event
    async_task: asyncio.Task[Any]
    terminal_emitted: bool = False
    cancel_in_progress: bool = False
    cancel_done_event: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(slots=True)
class _PendingInvokeState:
    invoke_id: str
    call_id: str
    future: asyncio.Future[str]
    meta: dict[str, Any]


@dataclass(slots=True)
class _PendingApprovalState:
    approval_id: str
    interaction_id: str
    invoke_id: str
    future: asyncio.Future[str]


class CozeAdapter(BotAdapter):
    """字节扣子（Coze）OpenAPI v3 SSE 与 Realtime WebSocket 全双工对照适配器。"""

    def __init__(
        self,
        config: Mapping[str, Any] | CozeConfig | None = None,
        *,
        tool_executor: Callable[..., Any] | None = None,
        http_client: httpx.AsyncClient | None = None,
        **kwargs: Any,
    ) -> None:
        self.config = CozeConfig.from_mapping(config, **kwargs)
        self._tool_executor = tool_executor
        self._owns_http_client = http_client is None
        use_trust_env = (
            self.config.trust_env
            if self.config.trust_env is not None
            else not is_loopback_url(self.config.api_base)
        )
        self._http_client = http_client or httpx.AsyncClient(
            timeout=self.config.request_timeout_s,
            follow_redirects=False,
            trust_env=use_trust_env,
        )

        self._sinks: list[EventSink] = []
        self._active_tasks: dict[str, _ActiveTaskState] = {}
        self._cancelling_tasks: dict[str, _ActiveTaskState] = {}
        self._finished_tasks: dict[str, str] = {}
        self._pending_invokes: dict[str, _PendingInvokeState] = {}
        self._pending_approvals: dict[str, _PendingApprovalState] = {}
        self._task_batch_waiters: dict[str, asyncio.Future[list[dict[str, str]]]] = {}

        self._voice_sessions: dict[str, CozeRealtimeVoiceSession] = {}
        self._voice_by_session: dict[str, str] = {}

    async def subscribe_events(self, sink: EventSink) -> None:
        """注册出站事件接收槽（重复注册同一对象自动去重）。"""
        if sink not in self._sinks:
            self._sinks.append(sink)

    async def _emit(self, event: OutboundEvent) -> None:
        for sink in list(self._sinks):
            await sink.emit(event)

    async def health_check(self) -> HealthStatus:
        """检查凭据有效性及 Coze 上游端点网络可达性。"""
        start_ns = time.perf_counter_ns()
        if not self.config.access_token:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail="未配置有效的 Coze 访问令牌",
            )

        probe_path = self.config.health_path or "/"
        probe_url = self.config.build_http_url(probe_path)
        try:
            response = await self._http_client.get(
                probe_url,
                headers=self.config.auth_headers(),
                timeout=self.config.connect_timeout_s,
            )
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            if response.status_code in {401, 403}:
                detail = self.config.sanitize_text(
                    f"Coze 鉴权或权限检查失败 (HTTP {response.status_code})"
                )
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=latency_ms,
                    detail=detail[:512],
                )
            if response.status_code >= 500:
                detail = self.config.sanitize_text(
                    f"Coze 上游服务异常 (HTTP {response.status_code})"
                )
                return HealthStatus(
                    healthy=False,
                    status=HealthState.DEGRADED,
                    latency_ms=latency_ms,
                    detail=detail[:512],
                )
            # 服务端进程已响应且非 401/403/5xx（含 200/404/405）均证明网关可达
            return HealthStatus(
                healthy=True,
                status=HealthState.OK,
                latency_ms=latency_ms,
                detail="Coze 上游端点可达且令牌格式有效",
            )
        except httpx.TimeoutException as exc:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=self.config.sanitize_text(f"Coze 健康探测超时: {exc}")[:512],
            )
        except httpx.HTTPError as exc:
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=self.config.sanitize_text(f"Coze 健康探测不可达: {exc}")[:512],
            )

    def _register_pending_invoke(
        self,
        invoke_id: str,
        call_id: str,
        future: asyncio.Future[str],
        meta: dict[str, Any],
    ) -> None:
        self._pending_invokes[invoke_id] = _PendingInvokeState(
            invoke_id=invoke_id,
            call_id=call_id,
            future=future,
            meta=meta,
        )

    def _register_pending_approval(
        self,
        approval_id: str,
        interaction_id: str,
        invoke_id: str,
        future: asyncio.Future[str],
    ) -> None:
        self._pending_approvals[approval_id] = _PendingApprovalState(
            approval_id=approval_id,
            interaction_id=interaction_id,
            invoke_id=invoke_id,
            future=future,
        )

    def _register_task_waiter(
        self,
        task_id: str,
        future: asyncio.Future[list[dict[str, str]]],
    ) -> None:
        self._task_batch_waiters[task_id] = future

    def _clear_task_waiters(self, task_id: str) -> None:
        self._task_batch_waiters.pop(task_id, None)
        for inv_id in [
            key
            for key, st in self._pending_invokes.items()
            if st.meta.get("task_id") == task_id
        ]:
            self._pending_invokes.pop(inv_id, None)
        for app_id in [
            key
            for key, st in self._pending_approvals.items()
            if st.invoke_id not in self._pending_invokes
        ]:
            self._pending_approvals.pop(app_id, None)

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        """派发一轮标准化交互并异步启动 Coze v3 SSE 对话流。"""
        if isinstance(turn_ctx, TurnContext):
            validated_ctx = turn_ctx
        else:
            try:
                validated_ctx = TurnContext.model_validate(dict(turn_ctx))
            except Exception as exc:
                raise make_coze_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    f"TurnContext 参数校验失败: {exc}",
                    secrets=self.config.secret_values,
                    retryable=False,
                    cause=exc,
                ) from exc

        if not self.config.access_token:
            raise make_coze_error(
                AdapterErrorCode.AUTH_INVALID,
                "未配置有效的 Coze 访问令牌",
                secrets=self.config.secret_values,
                retryable=False,
            )

        task_id = f"coze-{validated_ctx.turn_id}-{uuid.uuid4().hex[:8]}"[:128]
        cancel_event = asyncio.Event()
        state_ref: list[_ActiveTaskState] = []

        def _claim_terminal() -> bool:
            st = state_ref[0]
            if st.cancel_in_progress or st.terminal_emitted:
                return False
            st.terminal_emitted = True
            return True

        async def _task_runner() -> None:
            st = state_ref[0]
            try:
                await run_sse_chat_turn(
                    config=self.config,
                    http_client=self._http_client,
                    turn_ctx=validated_ctx,
                    task_id=task_id,
                    emit=self._emit,
                    cancel_event=cancel_event,
                    tool_executor=self._tool_executor,
                    register_pending_invoke=self._register_pending_invoke,
                    register_pending_approval=self._register_pending_approval,
                    register_task_waiter=self._register_task_waiter,
                    clear_task_waiters=self._clear_task_waiters,
                    claim_terminal=_claim_terminal,
                )
                if not st.cancel_in_progress:
                    self._finished_tasks[task_id] = "completed"
            except asyncio.CancelledError:
                if not st.cancel_in_progress:
                    self._finished_tasks.setdefault(task_id, "cancelled")
                raise
            except AdapterError as exc:
                if not _claim_terminal():
                    return
                self._finished_tasks[task_id] = "failed"
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=validated_ctx.session_id,
                        task_id=task_id,
                        node_id=validated_ctx.node_id,
                        state=AgentLifecycleState.ERROR,
                        detail=self.config.sanitize_text(exc.message)[:256],
                    )
                )
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.config.bot_id,
                        session_id=validated_ctx.session_id,
                        task_id=task_id,
                        node_id=validated_ctx.node_id,
                        error=exc,
                    )
                )
            except Exception as exc:
                if not _claim_terminal():
                    return
                self._finished_tasks[task_id] = "failed"
                wrapped = make_coze_error(
                    AdapterErrorCode.INTERNAL_ERROR,
                    f"Coze 任务执行内部异常: {exc}",
                    secrets=self.config.secret_values,
                    retryable=False,
                    cause=exc,
                )
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=validated_ctx.session_id,
                        task_id=task_id,
                        node_id=validated_ctx.node_id,
                        state=AgentLifecycleState.ERROR,
                        detail=wrapped.message[:256],
                    )
                )
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.config.bot_id,
                        session_id=validated_ctx.session_id,
                        task_id=task_id,
                        node_id=validated_ctx.node_id,
                        error=wrapped,
                    )
                )
            finally:
                self._active_tasks.pop(task_id, None)
                self._clear_task_waiters(task_id)

        async_task = asyncio.create_task(_task_runner(), name=f"coze-turn-{task_id}")
        state = _ActiveTaskState(
            task_id=task_id,
            session_id=validated_ctx.session_id,
            node_id=validated_ctx.node_id,
            cancel_event=cancel_event,
            async_task=async_task,
        )
        state_ref.append(state)
        self._active_tasks[task_id] = state

        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=int(time.time() * 1000),
        )

    async def wait_for_task(self, task_id: str, *, timeout_s: float | None = None) -> None:
        """等待指定后台任务执行结束（主要供离线测试与同步调用方使用）。"""
        state = self._active_tasks.get(task_id)
        if state is not None:
            with contextlib.suppress(asyncio.CancelledError):
                if timeout_s is not None:
                    await asyncio.wait_for(asyncio.shield(state.async_task), timeout=timeout_s)
                else:
                    await state.async_task
            return

        cancelling = self._cancelling_tasks.get(task_id)
        if cancelling is not None:
            with contextlib.suppress(asyncio.CancelledError):
                if timeout_s is not None:
                    await asyncio.wait_for(cancelling.cancel_done_event.wait(), timeout=timeout_s)
                else:
                    await cancelling.cancel_done_event.wait()

    async def cancel_task(self, task_id: str) -> CancelAck:
        """取消运行中的任务（原子抢占终态并同步打断同会话语音播报），返回标准 CancelAck。"""
        cancelling = self._cancelling_tasks.get(task_id)
        if cancelling is not None:
            await cancelling.cancel_done_event.wait()
            return CancelAck(
                task_id=task_id,
                cancelled=False,
                final_state=CancelFinalState.ALREADY_FINISHED,
            )

        state = self._active_tasks.get(task_id)
        if state is not None:
            if state.cancel_in_progress or state.terminal_emitted:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await state.async_task
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )

            # 同步原子区抢占取消与终态发射权，确保并发 cancel_task 绝不双发 task_done
            state.cancel_in_progress = True
            state.terminal_emitted = True
            state.cancel_event.set()
            self._active_tasks.pop(task_id, None)
            self._cancelling_tasks[task_id] = state

            try:
                # 如果该会话存在活跃语音流，同步触发百毫秒打断
                stream_id = self._voice_by_session.get(state.session_id)
                if stream_id and stream_id in self._voice_sessions:
                    await self._voice_sessions[stream_id].interrupt(
                        reason=f"task_cancelled:{task_id}"
                    )

                state.async_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await state.async_task

                self._clear_task_waiters(task_id)
                self._finished_tasks[task_id] = "cancelled"

                await self._emit(
                    OutboundEvent.task_done(
                        bot_id=self.config.bot_id,
                        session_id=state.session_id,
                        task_id=task_id,
                        node_id=state.node_id,
                        final_state=TaskDoneFinalState.CANCELLED,
                        summary_text="任务已取消",
                    )
                )
                await self._emit(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=state.session_id,
                        task_id=task_id,
                        node_id=state.node_id,
                        state=AgentLifecycleState.IDLE,
                    )
                )
                return CancelAck(
                    task_id=task_id,
                    cancelled=True,
                    final_state=CancelFinalState.CANCELLED,
                )
            finally:
                self._cancelling_tasks.pop(task_id, None)
                state.cancel_done_event.set()

        if task_id in self._finished_tasks:
            return CancelAck(
                task_id=task_id,
                cancelled=False,
                final_state=CancelFinalState.ALREADY_FINISHED,
            )

        raise make_coze_error(
            AdapterErrorCode.TASK_NOT_FOUND,
            f"未找到待取消的任务: {task_id}",
            secrets=self.config.secret_values,
            retryable=False,
        )

    async def resolve_device_invoke(self, invoke_id: str, output: Any) -> bool:
        """外部执行完 device_invoke 后回传单条工具结果以唤醒 requires_action 续接。"""
        pending = self._pending_invokes.get(invoke_id)
        if pending is None or pending.future.done():
            return False
        text_out = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
        pending.future.set_result(text_out)
        return True

    async def submit_tool_outputs(
        self,
        task_id: str,
        tool_outputs: list[dict[str, Any]],
    ) -> bool:
        """外部按任务批量提交工具执行结果以唤醒 requires_action 续接。"""
        waiter = self._task_batch_waiters.get(task_id)
        if waiter is None or waiter.done():
            return False
        normalized = [
            {
                "tool_call_id": str(item["tool_call_id"]),
                "output": (
                    item["output"]
                    if isinstance(item["output"], str)
                    else json.dumps(item["output"], ensure_ascii=False)
                ),
            }
            for item in tool_outputs
        ]
        waiter.set_result(normalized)
        return True

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput | Mapping[str, Any],
    ) -> ApprovalAck:
        """回传终端物理审批裁决，严格遵循 fail-closed 原则。"""
        if isinstance(decision, ApprovalDecisionInput):
            validated = decision
        else:
            try:
                validated = ApprovalDecisionInput.model_validate(dict(decision))
            except Exception as exc:
                raise make_coze_error(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    f"ApprovalDecisionInput 参数非法: {exc}",
                    secrets=self.config.secret_values,
                    retryable=False,
                    cause=exc,
                ) from exc

        if validated.approval_id != approval_id:
            raise make_coze_error(
                AdapterErrorCode.APPROVAL_EXPIRED,
                "审批编号不匹配，拒绝生效",
                secrets=self.config.secret_values,
                retryable=False,
            )

        pending = self._pending_approvals.get(approval_id)
        if pending is None or pending.interaction_id != validated.interaction_id:
            raise make_coze_error(
                AdapterErrorCode.APPROVAL_EXPIRED,
                f"审批单不存在或已过期: {approval_id}",
                secrets=self.config.secret_values,
                retryable=False,
            )
        self._pending_approvals.pop(approval_id, None)

        if not pending.future.done():
            approved = validated.decision == ApprovalDecisionValue.APPROVE
            payload = {
                "approved": approved,
                "decision": str(validated.decision),
                "source": str(validated.source),
            }
            pending.future.set_result(json.dumps(payload, ensure_ascii=False))

        return ApprovalAck(accepted=True, approval_id=validated.approval_id)

    async def open_voice_stream(
        self,
        session: VoiceSessionInput | Mapping[str, Any],
    ) -> CozeVoiceStreamHandle:
        """打开 Coze Realtime WebSocket 全双工语音流；非法采样率抛出 INVALID_TURN_CONTEXT。"""
        validated_session = validate_voice_session_input(
            session,
            secrets=self.config.secret_values,
        )
        stream_id = create_voice_stream_id(validated_session.session_id)

        def _on_closed(closed_stream_id: str) -> None:
            removed = self._voice_sessions.pop(closed_stream_id, None)
            if removed is not None:
                sess_id = removed.session.session_id
                if self._voice_by_session.get(sess_id) == closed_stream_id:
                    self._voice_by_session.pop(sess_id, None)

        voice_session = CozeRealtimeVoiceSession(
            stream_id=stream_id,
            session=validated_session,
            config=self.config,
            emit=self._emit,
            on_closed=_on_closed,
        )
        await voice_session.connect()
        self._voice_sessions[stream_id] = voice_session
        self._voice_by_session[validated_session.session_id] = stream_id
        return CozeVoiceStreamHandle.from_session(voice_session)

    def _resolve_voice_session(self, stream_or_session_id: str) -> CozeRealtimeVoiceSession:
        sess = self._voice_sessions.get(stream_or_session_id)
        if sess is None:
            mapped_stream = self._voice_by_session.get(stream_or_session_id)
            if mapped_stream:
                sess = self._voice_sessions.get(mapped_stream)
        if sess is None:
            raise make_coze_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"未找到活跃的实时语音流: {stream_or_session_id}",
                secrets=self.config.secret_values,
                retryable=True,
            )
        return sess

    async def send_voice_audio(self, stream_or_session_id: str, audio_bytes: bytes) -> None:
        """通过 stream_id 或 session_id 发送上行音频帧。"""
        sess = self._resolve_voice_session(stream_or_session_id)
        await sess.send_audio(audio_bytes)

    async def interrupt_voice_stream(
        self,
        stream_or_session_id: str,
        *,
        reason: str = "user_interrupt",
    ) -> None:
        """通过 stream_id 或 session_id 触发实时语音百毫秒级打断。"""
        sess = self._resolve_voice_session(stream_or_session_id)
        await sess.interrupt(reason=reason)

    async def close_voice_stream(self, stream_or_session_id: str) -> None:
        """通过 stream_id 或 session_id 关闭实时语音流。"""
        sess = self._resolve_voice_session(stream_or_session_id)
        await sess.close()

    @property
    def active_task_count(self) -> int:
        return len(self._active_tasks)

    @property
    def active_voice_stream_count(self) -> int:
        return len(self._voice_sessions)

    async def close(self) -> None:
        """释放所有活动任务、实时语音连接与内部 HTTP 客户端。"""
        for task_id in list(self._active_tasks):
            state = self._active_tasks.pop(task_id, None)
            if state is not None:
                state.cancel_in_progress = True
                state.terminal_emitted = True
                state.cancel_event.set()
                state.async_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await state.async_task

        for cancelling in list(self._cancelling_tasks.values()):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await cancelling.cancel_done_event.wait()

        for stream_id in list(self._voice_sessions):
            sess = self._voice_sessions.pop(stream_id, None)
            if sess is not None:
                await sess.close()
        self._voice_by_session.clear()

        if self._owns_http_client:
            await self._http_client.aclose()


def create_adapter(
    config: Mapping[str, Any] | CozeConfig | None = None,
    **kwargs: Any,
) -> CozeAdapter:
    """工厂函数：创建 CozeAdapter 实例。"""
    return CozeAdapter(config, **kwargs)


__all__ = [
    "CozeAdapter",
    "create_adapter",
]
