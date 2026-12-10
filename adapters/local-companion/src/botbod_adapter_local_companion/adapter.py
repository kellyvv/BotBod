"""本地伴侣守护进程 Unix 域套接字适配器（Adapter-ABI/1.0 标准实现）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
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
    LocalCompanionConfig,
    MediaBytesResolver,
    build_message_payload,
    redact_companion_text,
    validate_session_id,
)
from .mapper import (
    ActiveTaskRecord,
    EchoFilter,
    map_chat_frame_to_events,
    sanitize_text,
)
from .protocol import LocalCompanionProtocol

_UUID4_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
_MAX_CANCELLED_PLACEHOLDERS = 64


class LocalCompanionAdapter(BotAdapter):
    """基于本机 Unix 域套接字的本地伴侣守护桥接适配器。"""

    bot_id: str = DEFAULT_BOT_ID

    def __init__(
        self,
        config: LocalCompanionConfig | Mapping[str, Any] | None = None,
        *,
        socket_path: str | Path | None = None,
        media_resolver: MediaBytesResolver | None = None,
        env: Mapping[str, str] | None = None,
        fail_fast: bool = False,
        **extra_kwargs: Any,
    ) -> None:
        self._media_resolver = media_resolver
        self._config_violation: AdapterError | None = None
        self._config: LocalCompanionConfig | None = None
        self._protocol: LocalCompanionProtocol | None = None

        self._active_tasks: dict[str, ActiveTaskRecord] = {}
        self._finished_tasks: set[str] = set()
        self._approvals: dict[str, str] = {}
        self._approval_lock = asyncio.Lock()
        self._consumed_approvals: set[str] = set()
        self._used_approval_nonces: set[str] = set()
        self._echo_filter = EchoFilter()
        self._cancelled_filter = EchoFilter()

        self._sink: EventSink | None = None
        self._pending_events: list[OutboundEvent] = []
        self._sub_task: asyncio.Task[None] | None = None
        self._sub_done_event = asyncio.Event()
        self._sub_done_event.set()
        self._sub_faulted: bool = False
        self._sub_closing: bool = False
        self._stream_error_notified_tasks: set[str] = set()
        self._last_stream_error: AdapterError | None = None
        self._last_companion_name: str | None = None

        if (
            isinstance(config, LocalCompanionConfig)
            and not extra_kwargs
            and socket_path is None
            and env is None
        ):
            self._config = config
            self.bot_id = config.bot_id
        else:
            merged_cfg: dict[str, Any]
            target_bot_id = DEFAULT_BOT_ID
            if isinstance(config, LocalCompanionConfig):
                target_bot_id = config.bot_id
                merged_cfg = {
                    "socket_path": str(config.socket_path),
                    "max_line_bytes": config.max_line_bytes,
                    "connect_timeout_s": config.connect_timeout_s,
                    "request_timeout_s": config.request_timeout_s,
                    "write_timeout_s": config.write_timeout_s,
                    "heartbeat_interval_s": config.heartbeat_interval_s,
                    "reply_wait_s": config.reply_wait_s,
                    "subscribe_session_id": config.subscribe_session_id,
                    "realtime_voice": config.realtime_voice,
                }
            elif isinstance(config, Mapping):
                merged_cfg = dict(config)
            else:
                merged_cfg = {}

            extra = dict(extra_kwargs)
            if "bot_id" in extra and isinstance(extra["bot_id"], str):
                target_bot_id = extra.pop("bot_id")
            merged_cfg.update(extra)
            try:
                parsed = LocalCompanionConfig.from_mapping(
                    merged_cfg,
                    socket_path=socket_path,
                    env=env,
                    bot_id=target_bot_id,
                )
                self._config = parsed
                self.bot_id = parsed.bot_id
            except AdapterError as exc:
                if fail_fast:
                    raise
                # 在中枢加载阶段保留脱敏违规错误，并在健康检查与派活入口立即拒收
                self._config_violation = exc

        if self._config is not None:
            self._protocol = LocalCompanionProtocol(
                self._config.socket_path,
                connect_timeout_s=self._config.connect_timeout_s,
                request_timeout_s=self._config.request_timeout_s,
                write_timeout_s=self._config.write_timeout_s,
                max_line_bytes=self._config.max_line_bytes,
                heartbeat_interval_s=self._config.heartbeat_interval_s,
            )

    @property
    def config(self) -> LocalCompanionConfig | None:
        return self._config

    @property
    def protocol(self) -> LocalCompanionProtocol | None:
        return self._protocol

    @property
    def last_stream_error(self) -> AdapterError | None:
        return self._last_stream_error

    @property
    def last_companion_name(self) -> str | None:
        """返回最近一次健康检查获取到的本地伴侣名称（已脱敏）。"""
        return self._last_companion_name

    def _require_ready_protocol(self) -> tuple[LocalCompanionConfig, LocalCompanionProtocol]:
        if self._config_violation is not None:
            raise self._config_violation
        assert self._config is not None and self._protocol is not None
        return self._config, self._protocol

    def _mark_task_finished(self, task_id: str | None) -> None:
        if not task_id:
            return
        self._active_tasks.pop(task_id, None)
        self._finished_tasks.add(task_id)

    def _prune_cancelled_placeholders(self) -> None:
        cancelled_keys = [tid for tid, rec in self._active_tasks.items() if rec.cancelled]
        while len(cancelled_keys) > _MAX_CANCELLED_PLACEHOLDERS:
            oldest = cancelled_keys.pop(0)
            self._active_tasks.pop(oldest, None)

    async def _emit_or_buffer(self, event: OutboundEvent) -> None:
        if self._sink is not None:
            await self._sink.emit(event)
        else:
            self._pending_events.append(event)

    def _build_bridge_disconnected_error(self) -> AdapterError:
        """构造用于阻断故障态派发的标准化 BRIDGE_DISCONNECTED 异常。"""
        if (
            self._last_stream_error is not None
            and self._last_stream_error.code == AdapterErrorCode.BRIDGE_DISCONNECTED
        ):
            return AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                redact_companion_text(self._last_stream_error.message),
                retryable=True,
                cause=self._last_stream_error,
            )
        detail = (
            redact_companion_text(self._last_stream_error.message)
            if self._last_stream_error is not None
            else "本机伴侣订阅事件流已意外断开"
        )
        return AdapterError(
            AdapterErrorCode.BRIDGE_DISCONNECTED,
            f"本机伴侣订阅事件流处于故障断流态: {detail}",
            retryable=True,
            cause=self._last_stream_error,
        )

    async def _abort_turn_on_broken_subscription(
        self,
        *,
        task_id: str,
        session_id: str,
        node_id: str,
    ) -> AdapterError:
        """在订阅流故障态下终止当前回合：保障单次投递关联 task_error 并清理活跃任务。"""
        bridge_err = self._build_bridge_disconnected_error()
        already_notified = task_id in self._stream_error_notified_tasks
        self._stream_error_notified_tasks.discard(task_id)
        self._mark_task_finished(task_id)
        if not already_notified:
            with contextlib.suppress(Exception):
                await self._emit_or_buffer(
                    OutboundEvent.task_error(
                        bot_id=self.bot_id,
                        session_id=session_id,
                        error=bridge_err,
                        task_id=task_id,
                        node_id=node_id,
                    )
                )
        return bridge_err

    async def ping_heartbeat(self) -> bool:
        """主动向本地伴侣守护进程发起单行心跳探测。"""
        _, proto = self._require_ready_protocol()
        return await proto.send_heartbeat()

    async def health_check(self) -> HealthStatus:
        """发送 {"op": "companion_info"} 核验本机伴侣套接字连通性与就绪状态。"""
        started = time.perf_counter()
        if self._config_violation is not None:
            self._last_companion_name = None
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency,
                detail=redact_companion_text(self._config_violation.message),
            )

        assert self._protocol is not None
        try:
            connected, companion_name, err_detail = await self._protocol.query_companion_info()
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            if connected:
                safe_name = (
                    redact_companion_text(companion_name) if companion_name is not None else None
                )
                self._last_companion_name = safe_name
                display = safe_name or "未命名本地伴侣"
                if len(display) > 420:
                    display = display[:420] + "..."
                return HealthStatus(
                    healthy=True,
                    status=HealthState.OK,
                    latency_ms=latency,
                    detail=f"本机伴侣守护进程已就绪 ({display})",
                )
            self._last_companion_name = None
            safe_err = redact_companion_text(err_detail or "not connected")
            if len(safe_err) > 450:
                safe_err = safe_err[:450] + "..."
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=latency,
                detail=f"本机套接字已开启但伴侣尚未连线: {safe_err}",
            )
        except AdapterError as exc:
            self._last_companion_name = None
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency,
                detail=redact_companion_text(exc.message),
            )
        except Exception as exc:  # noqa: BLE001
            self._last_companion_name = None
            latency = round((time.perf_counter() - started) * 1000.0, 2)
            wrapped = AdapterError(
                AdapterErrorCode.INTERNAL_ERROR,
                f"local-companion 健康检查出现异常: {redact_companion_text(str(exc))}",
                cause=exc,
            )
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency,
                detail=wrapped.message,
            )

    async def dispatch_turn(self, turn_ctx: TurnContext) -> DispatchAck:
        """执行本地前瞻安全拦截后，预注册任务并通过单行 NDJSON 派发对话回合。"""
        cfg, proto = self._require_ready_protocol()

        _, encoded_line = await build_message_payload(
            turn_ctx,
            config=cfg,
            media_resolver=self._media_resolver,
        )

        # 清理同会话旧的已取消占位记录，避免抑制新一轮对话事件
        stale_cancelled = [
            tid
            for tid, rec in self._active_tasks.items()
            if rec.session_id == turn_ctx.session_id and rec.cancelled
        ]
        for tid in stale_cancelled:
            self._active_tasks.pop(tid, None)

        # 在写入套接字之前预先注册活跃任务，彻底消除发送后即刻推流的竞态丢失
        task_id = f"lc-{uuid.uuid4().hex[:12]}"
        task_record = ActiveTaskRecord(
            task_id=task_id,
            session_id=turn_ctx.session_id,
            node_id=turn_ctx.node_id,
            message_id=None,
        )
        self._active_tasks[task_id] = task_record

        # 若订阅通道已处于故障断流态，立即快速失败并投递关联 task_error，禁止派发或伪造完成
        if self._sub_faulted:
            bridge_err = await self._abort_turn_on_broken_subscription(
                task_id=task_id,
                session_id=turn_ctx.session_id,
                node_id=turn_ctx.node_id,
            )
            raise bridge_err

        try:
            resp = await proto.send_message(encoded_line, wait_s=cfg.reply_wait_s)
        except BaseException:
            self._stream_error_notified_tasks.discard(task_id)
            self._active_tasks.pop(task_id, None)
            raise

        raw_resp_obj = resp.get("response")
        if isinstance(raw_resp_obj, dict) and raw_resp_obj.get("message_id"):
            msg_id_str = str(raw_resp_obj["message_id"]).strip()
            if msg_id_str:
                task_record.message_id = msg_id_str

        # send_message 挂起期间若已被显式取消，立即抑制并返回非完成态
        if task_record.cancelled:
            self._stream_error_notified_tasks.discard(task_id)
            if task_record.message_id:
                self._cancelled_filter.remember(task_record.message_id)
            self._mark_task_finished(task_id)
            return DispatchAck(
                accepted=False,
                task_id=task_id,
                status=DispatchTaskStatus.QUEUED,
                accepted_at_ms=int(time.time() * 1000),
            )

        # send_message 期间若订阅流突发报错或意外断流退出，严禁回退同步 reply 或返回 RUNNING
        if self._sub_faulted:
            bridge_err = await self._abort_turn_on_broken_subscription(
                task_id=task_id,
                session_id=turn_ctx.session_id,
                node_id=turn_ctx.node_id,
            )
            raise bridge_err

        if self._active_tasks.get(task_id) is not task_record:
            if task_record.message_id:
                self._cancelled_filter.remember(task_record.message_id)
            self._mark_task_finished(task_id)
            return DispatchAck(
                accepted=False,
                task_id=task_id,
                status=DispatchTaskStatus.QUEUED,
                accepted_at_ms=int(time.time() * 1000),
            )

        # 若服务端在单行应答中直接附带同步 reply 且当前无活跃订阅流，主动推流至事件槽
        raw_reply = resp.get("reply")
        inline_reply = sanitize_text(raw_reply) if isinstance(raw_reply, str) else ""
        is_partial = bool(resp.get("partial", False))
        sub_active = self._sub_task is not None and not self._sub_task.done()
        if inline_reply and not sub_active:
            if is_partial:
                await self._emit_or_buffer(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        text=inline_reply,
                        final=False,
                        task_id=task_id,
                        node_id=turn_ctx.node_id,
                    )
                )
                detail_raw = resp.get("detail")
                detail_txt = (
                    sanitize_text(detail_raw, max_len=256)
                    if isinstance(detail_raw, str)
                    else ""
                )
                await self._emit_or_buffer(
                    OutboundEvent.agent_status(
                        bot_id=self.bot_id,
                        session_id=turn_ctx.session_id,
                        state=AgentLifecycleState.THINKING,
                        detail=detail_txt or None,
                        task_id=task_id,
                        node_id=turn_ctx.node_id,
                    )
                )
                return DispatchAck(
                    accepted=True,
                    task_id=task_id,
                    status=DispatchTaskStatus.RUNNING,
                    accepted_at_ms=int(time.time() * 1000),
                )

            await self._emit_or_buffer(
                OutboundEvent.text_delta(
                    bot_id=self.bot_id,
                    session_id=turn_ctx.session_id,
                    text=inline_reply,
                    final=True,
                    task_id=task_id,
                    node_id=turn_ctx.node_id,
                )
            )
            await self._emit_or_buffer(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=turn_ctx.session_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=inline_reply,
                    task_id=task_id,
                    node_id=turn_ctx.node_id,
                )
            )
            self._mark_task_finished(task_id)
            return DispatchAck(
                accepted=True,
                task_id=task_id,
                status=DispatchTaskStatus.COMPLETED,
                accepted_at_ms=int(time.time() * 1000),
            )

        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
            accepted_at_ms=int(time.time() * 1000),
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        """标记取消活跃任务并阻断后续推流，严格返回 CancelAck。"""
        self._require_ready_protocol()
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
                f"未找到活跃任务: {redact_companion_text(str(task_id))}",
                retryable=False,
            )
        rec.cancelled = True
        if rec.message_id:
            self._cancelled_filter.remember(rec.message_id)
            self._mark_task_finished(task_id)
        else:
            # 守护进程应答未带 message_id 时保留短期已取消占位，拦截迟到无标识推流
            self._finished_tasks.add(task_id)
            self._prune_cancelled_placeholders()
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    def register_approval_session(self, approval_id: str, session_id: str) -> None:
        """显式登记审批标识（UUID4）与对应会话标识的关联关系。"""
        if not isinstance(approval_id, str) or not _UUID4_RE.fullmatch(approval_id):
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "approval_id 必须为合法的 UUID4 字符串",
                retryable=False,
            )
        self._approvals[approval_id] = validate_session_id(session_id)

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> ApprovalAck:
        """前置校验后转发脱敏物理审批裁决（绝不向套接字发送 nonce_token 原文）。"""
        cfg, proto = self._require_ready_protocol()

        if not isinstance(approval_id, str) or not _UUID4_RE.fullmatch(approval_id):
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "submit_approval 入参 approval_id 必须为合法的 UUID4 字符串",
                retryable=False,
            )
        if not isinstance(decision, ApprovalDecisionInput):
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "submit_approval 入参 decision 类型非法",
                retryable=False,
            )
        if approval_id != decision.approval_id:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "submit_approval 入参 approval_id 与 decision.approval_id 不一致",
                retryable=False,
            )

        async with self._approval_lock:
            if (
                approval_id in self._consumed_approvals
                or decision.nonce_token in self._used_approval_nonces
            ):
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"审批请求 {approval_id} 已处理或防重放凭证已消费",
                    retryable=False,
                )

            session_id = self._approvals.get(approval_id)
            if session_id is None:
                raise AdapterError(
                    AdapterErrorCode.APPROVAL_EXPIRED,
                    f"未找到审批请求 {approval_id} 对应的有效会话或已失效",
                    retryable=False,
                )

            validate_session_id(session_id)
            # 仅发送脱敏后的决策语义摘要，绝对不将 nonce_token 原文写入本机套接字
            summary_msg = (
                f"[BotBod 物理审批回执] approval_id={approval_id} "
                f"decision={decision.decision} source={decision.source}"
            )
            payload: dict[str, Any] = {
                "message": summary_msg,
                "session_id": session_id,
            }
            encoded_line = (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            if len(encoded_line) > cfg.max_line_bytes:
                raise AdapterError(
                    AdapterErrorCode.INVALID_TURN_CONTEXT,
                    "审批回执单行大小超出限制",
                    retryable=False,
                )

            await proto.send_message(encoded_line)
            self._approvals.pop(approval_id, None)
            self._consumed_approvals.add(approval_id)
            self._used_approval_nonces.add(decision.nonce_token)
            return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: EventSink) -> None:
        """连接本机 subscribe_chat 套接字并持续向 EventSink 转发标准化事件。"""
        self._sink = sink
        while self._pending_events:
            pending = self._pending_events.pop(0)
            await sink.emit(pending)

        if self._config_violation is not None:
            self._sub_done_event.set()
            await self._emit_stream_error(sink, self._config_violation)
            raise self._config_violation

        assert self._config is not None and self._protocol is not None

        await self._cancel_subscription_task()
        self._sub_done_event = asyncio.Event()
        self._last_stream_error = None
        self._sub_faulted = False
        self._sub_closing = False
        self._stream_error_notified_tasks.clear()

        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer, initial_frame = await self._protocol.open_chat_stream(
                session_id=self._config.subscribe_session_id,
            )
            self._sub_task = asyncio.create_task(
                self._run_subscription_loop(sink, reader, writer, initial_frame),
                name=f"local-companion-sub-{self.bot_id}",
            )
        except AdapterError as exc:
            self._last_stream_error = exc
            if exc.code in {
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                AdapterErrorCode.PROTOCOL_ERROR,
                AdapterErrorCode.INTERNAL_ERROR,
            }:
                self._sub_faulted = True
            self._sub_done_event.set()
            await self._emit_stream_error(sink, exc)
            raise
        except BaseException:
            try:
                if writer is not None:
                    with contextlib.suppress(Exception):
                        writer.close()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
            finally:
                self._sub_done_event.set()
            raise

    async def wait_subscription_stopped(self, *, timeout: float = 5.0) -> None:
        """等待后台事件订阅循环结束；未启动订阅时立即返回。"""
        if self._sub_task is None and self._sub_done_event.is_set():
            return
        await asyncio.wait_for(self._sub_done_event.wait(), timeout=timeout)

    async def _emit_stream_error(self, sink: EventSink, err: AdapterError) -> None:
        default_sid = (
            self._config.subscribe_session_id
            if self._config is not None and self._config.subscribe_session_id
            else "default"
        )
        safe_err = err
        redacted_msg = redact_companion_text(err.message)
        if redacted_msg != err.message:
            safe_err = AdapterError(
                err.code,
                redacted_msg,
                retryable=err.retryable,
                retry_after_ms=err.retry_after_ms,
                upstream_status=err.upstream_status,
                cause=err.cause,
            )
        active_records = [rec for rec in self._active_tasks.values() if not rec.cancelled]
        if active_records:
            for rec in active_records:
                if rec.task_id in self._stream_error_notified_tasks:
                    self._mark_task_finished(rec.task_id)
                    continue
                with contextlib.suppress(Exception):
                    await sink.emit(
                        OutboundEvent.task_error(
                            bot_id=self.bot_id,
                            session_id=rec.session_id,
                            error=safe_err,
                            task_id=rec.task_id,
                            node_id=rec.node_id,
                        )
                    )
                self._stream_error_notified_tasks.add(rec.task_id)
                self._mark_task_finished(rec.task_id)
            return

        with contextlib.suppress(Exception):
            await sink.emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=default_sid,
                    error=safe_err,
                    task_id=None,
                    node_id=None,
                )
            )

    async def _run_subscription_loop(
        self,
        sink: EventSink,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        initial_frame: dict[str, Any] | None,
    ) -> None:
        assert self._protocol is not None and self._config is not None
        default_sid = self._config.subscribe_session_id or "default"
        try:
            async for frame in self._protocol.iter_chat_frames(
                reader,
                writer,
                initial_frame=initial_frame,
            ):
                events, finished_id = map_chat_frame_to_events(
                    frame,
                    bot_id=self.bot_id,
                    active_tasks_by_id=self._active_tasks,
                    echo_filter=self._echo_filter,
                    cancelled_filter=self._cancelled_filter,
                    default_session_id=default_sid,
                )
                for ev in events:
                    await sink.emit(ev)
                self._mark_task_finished(finished_id)
        except asyncio.CancelledError:
            raise
        except AdapterError as exc:
            self._last_stream_error = exc
            if not self._sub_closing:
                self._sub_faulted = True
            await self._emit_stream_error(sink, exc)
        except Exception as exc:  # noqa: BLE001
            wrapped = AdapterError(
                AdapterErrorCode.INTERNAL_ERROR,
                f"local-companion 事件流处理异常: {redact_companion_text(str(exc))}",
                cause=exc,
            )
            self._last_stream_error = wrapped
            if not self._sub_closing:
                self._sub_faulted = True
            await self._emit_stream_error(sink, wrapped)
        else:
            if not self._sub_closing:
                unexpected_eof = AdapterError(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "本机伴侣守护进程事件流意外结束",
                    retryable=True,
                )
                self._last_stream_error = unexpected_eof
                self._sub_faulted = True
                await self._emit_stream_error(sink, unexpected_eof)
        finally:
            self._sub_done_event.set()

    async def _cancel_subscription_task(self) -> None:
        self._sub_closing = True
        task = self._sub_task
        self._sub_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=2.0)

    async def open_voice_stream(self, session: VoiceSessionInput) -> VoiceStreamHandle:
        """默认 realtime_voice=false 下严格抛出 UNSUPPORTED_CAPABILITY。"""
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            "local-companion 伴侣插件未开启实时语音流能力 (realtime_voice=false)",
            retryable=False,
        )

    async def close(self) -> None:
        """关闭后台订阅任务与活跃状态台账，确保无未回收协程残留。"""
        await self._cancel_subscription_task()
        self._active_tasks.clear()
        self._approvals.clear()
        self._pending_events.clear()
        self._stream_error_notified_tasks.clear()
        self._sub_faulted = False
        self._last_stream_error = None
        self._sub_closing = False
        self._sub_done_event.set()
