"""扣子（Coze）OpenAPI v3 异步行级 SSE 解析器与多轮工具续接引擎。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    OutboundEvent,
    RiskLevel,
    TaskDoneFinalState,
    TurnContext,
    read_bounded_bytes,
)
from .config import CozeConfig
from .errors import make_coze_error, map_coze_business_code, map_coze_http_error


@dataclass(slots=True)
class SseEvent:
    """解析后的单条 SSE 事件结构。"""

    event: str = "message"
    data: str = ""
    event_id: str | None = None


@dataclass(slots=True)
class CozeSseParser:
    """无共享状态的字节流行级 SSE 解析器，严格执行单事件内存上限防护。"""

    max_event_bytes: int = 1024 * 1024
    _line_buf: bytearray = field(default_factory=bytearray)
    _pending_cr: bool = False
    _event_name: str = ""
    _data_lines: list[str] = field(default_factory=list)
    _event_id: str | None = None
    _event_bytes: int = 0

    def _reset_event(self) -> None:
        self._event_name = ""
        self._data_lines.clear()
        self._event_id = None
        self._event_bytes = 0

    def _consume_line(self, raw_line: bytes) -> SseEvent | None:
        line = raw_line.decode("utf-8", errors="replace")
        # 空行触发事件派发
        if line == "":
            if not self._data_lines:
                self._reset_event()
                return None
            ev = SseEvent(
                event=self._event_name or "message",
                data="\n".join(self._data_lines),
                event_id=self._event_id,
            )
            self._reset_event()
            return ev

        # 以冒号开头的注释行（如 : ping）直接跳过且不累加事件载荷字节
        if line.startswith(":"):
            return None

        self._event_bytes += len(raw_line)
        if self._event_bytes > self.max_event_bytes:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"Coze SSE 单事件载荷超过 {self.max_event_bytes} 字节安全上限",
                retryable=False,
            )

        if ":" in line:
            field_name, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field_name, value = line, ""

        if field_name == "event":
            self._event_name = value.strip()
        elif field_name == "data":
            self._data_lines.append(value)
        elif field_name == "id" and "\x00" not in value:
            self._event_id = value

        return None

    def feed_bytes(self, chunk: bytes) -> list[SseEvent]:
        """向解析器喂入一段字节分片，兼容 \\r\\n、\\n、\\r 换行并产出完整事件列表。"""
        events: list[SseEvent] = []
        if not chunk:
            return events

        idx = 0
        length = len(chunk)
        if self._pending_cr:
            self._pending_cr = False
            if chunk[0] == 0x0A:  # \r\n 跨分片拼接
                idx = 1

        while idx < length:
            byte = chunk[idx]
            if byte == 0x0A:  # \n
                ev = self._consume_line(bytes(self._line_buf))
                self._line_buf.clear()
                if ev is not None:
                    events.append(ev)
                idx += 1
            elif byte == 0x0D:  # \r
                ev = self._consume_line(bytes(self._line_buf))
                self._line_buf.clear()
                if ev is not None:
                    events.append(ev)
                if idx + 1 < length and chunk[idx + 1] == 0x0A:
                    idx += 2
                else:
                    if idx + 1 == length:
                        self._pending_cr = True
                    idx += 1
            else:
                self._line_buf.append(byte)
                if len(self._line_buf) > self.max_event_bytes:
                    raise AdapterError(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        f"Coze SSE 单行长度超过 {self.max_event_bytes} 字节安全上限",
                        retryable=False,
                    )
                idx += 1

        return events

    def finish(self) -> list[SseEvent]:
        """在传输流结束时冲刷未带尾空行的残留事件。"""
        events: list[SseEvent] = []
        self._pending_cr = False
        if self._line_buf:
            ev = self._consume_line(bytes(self._line_buf))
            self._line_buf.clear()
            if ev is not None:
                events.append(ev)
        if self._data_lines:
            events.append(
                SseEvent(
                    event=self._event_name or "message",
                    data="\n".join(self._data_lines),
                    event_id=self._event_id,
                )
            )
            self._reset_event()
        return events


def _build_chat_payload(config: CozeConfig, turn_ctx: TurnContext) -> dict[str, Any]:
    """构造 Coze OpenAPI v3 /v3/chat 流式请求体。"""
    prompt_parts: list[str] = []
    if turn_ctx.text:
        prompt_parts.append(turn_ctx.text)
    if turn_ctx.user_intent_summary and not turn_ctx.text:
        prompt_parts.append(turn_ctx.user_intent_summary)
    if turn_ctx.media_items:
        media_desc = ", ".join(
            f"{item.kind}:{item.mime_type}({item.byte_length}B)" for item in turn_ctx.media_items
        )
        prompt_parts.append(f"[附带媒体: {media_desc}]")
    content_text = "\n".join(prompt_parts) if prompt_parts else ""

    payload: dict[str, Any] = {
        "bot_id": config.coze_bot_id or config.bot_id,
        "user_id": turn_ctx.node_id or config.user_id,
        "stream": True,
        "auto_save_history": True,
        "session_id": turn_ctx.session_id,
        "conversation_id": turn_ctx.session_id,
        "additional_messages": [
            {
                "role": "user",
                "content": content_text,
                "content_type": "text",
            }
        ],
    }
    if config.echo_session:
        payload["echo_session"] = True
    return payload


def _parse_tool_arguments(raw_args: Any) -> dict[str, Any]:
    """安全解析工具调用 JSON 参数为字典，非法时降级包裹为 raw_arguments。"""
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str):
        stripped = raw_args.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            return {"raw_arguments": stripped}
    return {}


def _needs_approval_prompt(tool_name: str, params: dict[str, Any]) -> bool:
    """判断该工具调用是否需要同步推送物理审批提示事件。"""
    lowered = tool_name.lower()
    if any(kw in lowered for kw in ("approve", "approval", "confirm", "unlock", "pay", "transfer")):
        return True
    return bool(params.get("requires_approval") or params.get("risk_level"))


async def _invoke_tool_executor(
    tool_executor: Callable[..., Any],
    *,
    tool_name: str,
    arguments: dict[str, Any],
    invoke_id: str,
    call_id: str,
    task_id: str,
    session_id: str,
) -> str:
    """灵活兼容同步与异步 tool_executor 回调签名并序列化返回值。"""
    sig = inspect.signature(tool_executor)
    params = sig.parameters
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    optional_ctx = {
        "invoke_id": invoke_id,
        "call_id": call_id,
        "task_id": task_id,
        "session_id": session_id,
    }
    for key, val in optional_ctx.items():
        if accepts_varkw or key in params:
            kwargs[key] = val

    positional_params = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional_params) >= 2:
        outcome = tool_executor(tool_name, arguments, **kwargs)
    elif len(positional_params) == 1:
        outcome = tool_executor({"name": tool_name, "arguments": arguments, **kwargs})
    else:
        outcome = tool_executor(**kwargs)

    if inspect.isawaitable(outcome):
        outcome = await outcome
    if isinstance(outcome, str):
        return outcome
    return json.dumps(outcome, ensure_ascii=False)


async def run_sse_chat_turn(
    *,
    config: CozeConfig,
    http_client: httpx.AsyncClient,
    turn_ctx: TurnContext,
    task_id: str,
    emit: Callable[[OutboundEvent], Awaitable[None]],
    cancel_event: asyncio.Event,
    tool_executor: Callable[..., Any] | None,
    register_pending_invoke: Callable[
        [str, str, asyncio.Future[str], dict[str, Any]], Awaitable[None] | None
    ],
    register_pending_approval: Callable[[str, str, str, asyncio.Future[str]], None],
    register_task_waiter: Callable[[str, asyncio.Future[list[dict[str, str]]]], None],
    clear_task_waiters: Callable[[str], None],
    claim_terminal: Callable[[], bool] | None = None,
) -> str:
    """执行单轮 Coze SSE 对话流（支持心跳/未知事件跳过、requires_action 续接与断流清理）。"""
    bot_id = config.bot_id
    session_id = turn_ctx.session_id
    node_id = turn_ctx.node_id

    await emit(
        OutboundEvent.agent_status(
            bot_id=bot_id,
            session_id=session_id,
            task_id=task_id,
            node_id=node_id,
            state=AgentLifecycleState.THINKING,
            detail="正在连接扣子对话流",
        )
    )

    accumulated_parts: list[str] = []
    chat_id: str | None = None
    responding_emitted = False
    tool_round = 0

    next_url = config.build_http_url(config.chat_path)
    next_body = _build_chat_payload(config, turn_ctx)

    while True:
        if cancel_event.is_set():
            raise asyncio.CancelledError

        parser = CozeSseParser(max_event_bytes=config.max_sse_event_bytes)
        round_terminal = False
        round_requires_action: dict[str, Any] | None = None
        saw_done_marker = False

        async def _handle_sse_event(sse_ev: SseEvent) -> None:
            nonlocal chat_id, responding_emitted, round_terminal, round_requires_action
            nonlocal saw_done_marker

            ev_name = sse_ev.event.strip()
            raw_data = sse_ev.data.strip()

            if ev_name == "done" or raw_data in {"[DONE]", '"[DONE]"'}:
                saw_done_marker = True
                if chat_id is not None or accumulated_parts:
                    round_terminal = True
                return

            if not raw_data:
                return

            try:
                data = json.loads(raw_data, strict=False)
            except json.JSONDecodeError as exc:
                if ev_name.startswith("conversation.chat.") or ev_name.startswith(
                    "conversation.message."
                ):
                    raise make_coze_error(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        f"Coze SSE 事件 {ev_name} JSON 解析失败: {exc}",
                        secrets=config.secret_values,
                        retryable=False,
                        cause=exc,
                    ) from exc
                # 未知扩展事件即便载荷非标准 JSON 也优雅跳过
                return

            if not isinstance(data, dict):
                return

            if ev_name in {"conversation.chat.created", "conversation.chat.in_progress"}:
                chat_id = str(data.get("id") or chat_id or "") or chat_id
                return

            if ev_name == "conversation.message.delta":
                msg_type = str(data.get("type") or "answer")
                if msg_type not in {"answer", ""}:
                    return
                if not chat_id and data.get("chat_id"):
                    chat_id = str(data["chat_id"])
                delta_text = str(data.get("content") or "")
                if delta_text:
                    if not responding_emitted:
                        responding_emitted = True
                        await emit(
                            OutboundEvent.agent_status(
                                bot_id=bot_id,
                                session_id=session_id,
                                task_id=task_id,
                                node_id=node_id,
                                state=AgentLifecycleState.RESPONDING,
                            )
                        )
                    accumulated_parts.append(delta_text)
                    await emit(
                        OutboundEvent.text_delta(
                            bot_id=bot_id,
                            session_id=session_id,
                            task_id=task_id,
                            node_id=node_id,
                            text=delta_text,
                            final=False,
                        )
                    )
                return

            if ev_name == "conversation.message.completed":
                msg_type = str(data.get("type") or "answer")
                if msg_type == "answer" and not accumulated_parts:
                    full_text = str(data.get("content") or "")
                    if full_text:
                        if not responding_emitted:
                            responding_emitted = True
                            await emit(
                                OutboundEvent.agent_status(
                                    bot_id=bot_id,
                                    session_id=session_id,
                                    task_id=task_id,
                                    node_id=node_id,
                                    state=AgentLifecycleState.RESPONDING,
                                )
                            )
                        accumulated_parts.append(full_text)
                        await emit(
                            OutboundEvent.text_delta(
                                bot_id=bot_id,
                                session_id=session_id,
                                task_id=task_id,
                                node_id=node_id,
                                text=full_text,
                                final=False,
                            )
                        )
                return

            if ev_name == "conversation.chat.requires_action":
                chat_id = str(data.get("id") or chat_id or "") or chat_id
                req_action = data.get("required_action")
                if not isinstance(req_action, dict):
                    raise make_coze_error(
                        AdapterErrorCode.PROTOCOL_ERROR,
                        "Coze requires_action 事件缺少 required_action 对象",
                        secrets=config.secret_values,
                        retryable=False,
                    )
                round_requires_action = req_action
                return

            if ev_name in {"conversation.chat.completed", "completed"}:
                chat_id = str(data.get("id") or chat_id or "") or chat_id
                round_terminal = True
                return

            if ev_name == "conversation.chat.failed":
                last_err = data.get("last_error")
                if isinstance(last_err, dict):
                    raise map_coze_business_code(
                        last_err.get("code"),
                        str(last_err.get("msg") or last_err.get("message") or ""),
                        secrets=config.secret_values,
                    )
                raise make_coze_error(
                    AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                    "Coze 对话流返回失败状态",
                    secrets=config.secret_values,
                    retryable=True,
                )

            if ev_name == "error":
                raise map_coze_business_code(
                    data.get("code"),
                    str(data.get("msg") or data.get("message") or "SSE 错误事件"),
                    secrets=config.secret_values,
                )

            # 未知扩展事件（如 conversation.future.beta）优雅跳过

        try:
            async with http_client.stream(
                "POST",
                next_url,
                json=next_body,
                headers=config.auth_headers(),
                timeout=config.request_timeout_s,
            ) as response:
                if response.status_code >= 400:
                    err_bytes, _ = await read_bounded_bytes(response, max_bytes=64 * 1024)
                    raise map_coze_http_error(
                        response.status_code,
                        err_bytes.decode("utf-8", errors="replace"),
                        response.headers.get("retry-after"),
                        secrets=config.secret_values,
                    )

                async for chunk in response.aiter_bytes():
                    if cancel_event.is_set():
                        raise asyncio.CancelledError
                    for sse_ev in parser.feed_bytes(chunk):
                        await _handle_sse_event(sse_ev)
                        if round_requires_action is not None:
                            break
                    if round_requires_action is not None:
                        break

                if round_requires_action is None:
                    for sse_ev in parser.finish():
                        await _handle_sse_event(sse_ev)
                        if round_requires_action is not None:
                            break
        except AdapterError:
            raise
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"Coze SSE 对话流超时: {exc}",
                secrets=config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc
        except (httpx.HTTPError, ConnectionResetError, BrokenPipeError, OSError) as exc:
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Coze SSE 对话流连接中断: {exc}",
                secrets=config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc

        if round_requires_action is not None:
            tool_round += 1
            if tool_round > config.max_tool_rounds:
                raise make_coze_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"Coze requires_action 续接轮数超过上限 ({config.max_tool_rounds})",
                    secrets=config.secret_values,
                    retryable=False,
                )

            raw_calls = round_requires_action.get("tool_calls") or []
            if not isinstance(raw_calls, list) or not raw_calls:
                raise make_coze_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    "Coze requires_action 缺少有效 tool_calls 列表",
                    secrets=config.secret_values,
                    retryable=False,
                )

            loop = asyncio.get_running_loop()
            batch_future: asyncio.Future[list[dict[str, str]]] = loop.create_future()
            register_task_waiter(task_id, batch_future)
            tool_outputs: list[dict[str, str]] = []

            try:
                per_call_futures: list[tuple[str, str, dict[str, Any], asyncio.Future[str]]] = []
                for idx, call in enumerate(raw_calls):
                    if not isinstance(call, dict):
                        continue
                    call_id = str(call.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    tool_name = str(fn.get("name") or call.get("name") or f"tool_{idx}")
                    arguments = _parse_tool_arguments(fn.get("arguments") or call.get("arguments"))
                    invoke_id = call_id[:64]

                    await emit(
                        OutboundEvent.device_invoke(
                            bot_id=bot_id,
                            session_id=session_id,
                            task_id=task_id,
                            node_id=node_id,
                            invoke_id=invoke_id,
                            command=tool_name[:128],
                            params=arguments,
                        )
                    )

                    call_future: asyncio.Future[str] = loop.create_future()
                    maybe_awaitable = register_pending_invoke(
                        invoke_id,
                        call_id,
                        call_future,
                        {"task_id": task_id, "command": tool_name, "params": arguments},
                    )
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable

                    if _needs_approval_prompt(tool_name, arguments):
                        approval_id = str(uuid.uuid4())
                        interaction_id = str(uuid.uuid4())
                        risk_raw = str(arguments.get("risk_level") or "high").lower()
                        risk_level = (
                            risk_raw
                            if risk_raw in {"low", "medium", "high", "critical"}
                            else RiskLevel.HIGH
                        )
                        register_pending_approval(
                            approval_id,
                            interaction_id,
                            invoke_id,
                            call_future,
                        )
                        await emit(
                            OutboundEvent.agent_status(
                                bot_id=bot_id,
                                session_id=session_id,
                                task_id=task_id,
                                node_id=node_id,
                                state=AgentLifecycleState.WAITING_APPROVAL,
                                detail=f"等待确认执行 {tool_name}",
                            )
                        )
                        await emit(
                            OutboundEvent.approval_prompt(
                                bot_id=bot_id,
                                session_id=session_id,
                                task_id=task_id,
                                node_id=node_id,
                                approval_id=approval_id,
                                interaction_id=interaction_id,
                                title=f"确认执行 {tool_name}"[:96],
                                summary=f"扣子请求执行物理能力 {tool_name}"[:512],
                                risk_level=risk_level,
                            )
                        )

                    per_call_futures.append((call_id, tool_name, arguments, call_future))

                if tool_executor is not None:
                    for call_id, tool_name, arguments, call_future in per_call_futures:
                        if cancel_event.is_set():
                            raise asyncio.CancelledError
                        out_str = await _invoke_tool_executor(
                            tool_executor,
                            tool_name=tool_name,
                            arguments=arguments,
                            invoke_id=call_id[:64],
                            call_id=call_id,
                            task_id=task_id,
                            session_id=session_id,
                        )
                        if not call_future.done():
                            call_future.set_result(out_str)
                        tool_outputs.append({"tool_call_id": call_id, "output": out_str})
                else:
                    # 等待外部通过 submit_tool_outputs(task_id, ...) 或逐条 resolve_device_invoke
                    wait_calls = asyncio.gather(*(item[3] for item in per_call_futures))
                    wait_calls_fut = asyncio.ensure_future(wait_calls)
                    try:
                        done_set, _ = await asyncio.wait(
                            {wait_calls_fut, batch_future},
                            timeout=config.tool_wait_timeout_s,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if cancel_event.is_set():
                            raise asyncio.CancelledError
                        if not done_set:
                            raise make_coze_error(
                                AdapterErrorCode.UPSTREAM_TIMEOUT,
                                "等待外部工具执行结果回传超时",
                                secrets=config.secret_values,
                                retryable=True,
                            )
                        if batch_future in done_set:
                            tool_outputs = await batch_future
                        else:
                            results = await wait_calls_fut
                            tool_outputs = [
                                {"tool_call_id": item[0], "output": str(res)}
                                for item, res in zip(per_call_futures, results, strict=True)
                            ]
                    finally:
                        if not wait_calls_fut.done():
                            wait_calls_fut.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await wait_calls_fut
                        if not batch_future.done():
                            batch_future.cancel()
                        for _, _, _, call_fut in per_call_futures:
                            if not call_fut.done():
                                call_fut.cancel()
            finally:
                clear_task_waiters(task_id)

            next_url = config.build_http_url(config.submit_tool_outputs_path)
            next_body = {
                "conversation_id": session_id,
                "chat_id": chat_id or f"chat_{task_id}",
                "session_id": session_id,
                "tool_outputs": tool_outputs,
                "stream": True,
            }
            continue

        if round_terminal or saw_done_marker:
            summary_text = "".join(accumulated_parts)
            # 先在同步临界区争抢任务终态发射权，防止与并发 cancel_task 交叠双发 task_done
            if claim_terminal is not None and not claim_terminal():
                return summary_text
            await emit(
                OutboundEvent.text_delta(
                    bot_id=bot_id,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    text="",
                    final=True,
                )
            )
            await emit(
                OutboundEvent.task_done(
                    bot_id=bot_id,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=summary_text,
                )
            )
            await emit(
                OutboundEvent.agent_status(
                    bot_id=bot_id,
                    session_id=session_id,
                    task_id=task_id,
                    node_id=node_id,
                    state=AgentLifecycleState.IDLE,
                )
            )
            return summary_text

        raise make_coze_error(
            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
            "Coze SSE 流未收到完成事件即提前结束",
            secrets=config.secret_values,
            retryable=True,
        )


__all__ = [
    "CozeSseParser",
    "SseEvent",
    "run_sse_chat_turn",
]
