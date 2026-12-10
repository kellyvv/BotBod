"""扣子（Coze）Realtime WebSocket 全双工语音引擎与百毫秒级打断控制器。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import websockets
from pydantic import PrivateAttr
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ._sdk_compat import (
    AdapterError,
    AdapterErrorCode,
    AgentLifecycleState,
    OutboundEvent,
    TtsMimeType,
    VoiceCodec,
    VoiceSessionInput,
    VoiceStreamHandle,
)
from .config import CozeConfig, is_loopback_url
from .errors import make_coze_error, map_coze_business_code


def _codec_to_mime_type(codec: VoiceCodec) -> TtsMimeType:
    if codec == VoiceCodec.OPUS:
        return TtsMimeType.AUDIO_OPUS
    return TtsMimeType.AUDIO_PCM


class CozeRealtimeVoiceSession:
    """管理单条 Coze Realtime WebSocket 全双工语音连接、双向队列与快速打断。"""

    def __init__(
        self,
        *,
        stream_id: str,
        session: VoiceSessionInput,
        config: CozeConfig,
        emit: Callable[[OutboundEvent], Awaitable[None]],
        on_closed: Callable[[str], None] | None = None,
    ) -> None:
        self.stream_id = stream_id
        self.session = session
        self.config = config
        self._emit = emit
        self._on_closed = on_closed
        self._mime_type = _codec_to_mime_type(session.codec)

        self._ws: Any = None
        self._send_lock = asyncio.Lock()
        self._interrupt_lock = asyncio.Lock()
        self._uplink_queue: asyncio.Queue[tuple[int, bytes | str]] = asyncio.Queue(maxsize=128)
        self._uplink_task: asyncio.Task[None] | None = None
        self._downlink_task: asyncio.Task[None] | None = None

        self._generation_id: int = 0
        self._drop_downlink_audio: bool = False
        self._awaiting_interrupted_ack: bool = False
        self._interrupt_fallback_deadline: float = 0.0
        self._interrupt_ack_fallback_s: float = 0.35
        self._closing: bool = False
        self._connected: bool = False
        self._interrupted_ack_event = asyncio.Event()
        self._closed_event = asyncio.Event()
        self._handle: CozeVoiceStreamHandle | None = None

    def _should_drop_downlink(self, msg_gen: Any = None) -> bool:
        """判断当前下行帧是否应被丢弃（拦截旧代际及打断确认前的无代际在途残片）。"""
        if self._drop_downlink_audio:
            return True
        if isinstance(msg_gen, int) and not isinstance(msg_gen, bool):
            if msg_gen < self._generation_id:
                return True
            if msg_gen == self._generation_id and self._awaiting_interrupted_ack:
                # 服务端已明确附带最新代际编号，确认进入新轮次响应
                self._awaiting_interrupted_ack = False
                return False
        if self._awaiting_interrupted_ack:
            if time.monotonic() < self._interrupt_fallback_deadline:
                return True
            # 若对端长期未返回 response.interrupted 确认帧，超时后自动回退解锁以免永久失声
            self._awaiting_interrupted_ack = False
        return False

    @property
    def generation_id(self) -> int:
        return self._generation_id

    @property
    def is_connected(self) -> bool:
        return self._connected and not self._closing

    def bind_handle(self, handle: CozeVoiceStreamHandle) -> None:
        self._handle = handle

    def _sync_handle_active(self, active: bool) -> None:
        if self._handle is not None:
            self._handle.active = active

    async def connect(self) -> None:
        """建立 Realtime WebSocket 连接并启动上下行协程。"""
        if not self.config.access_token:
            raise make_coze_error(
                AdapterErrorCode.AUTH_INVALID,
                "未配置有效的 Coze 访问令牌，无法建立实时语音连接",
                secrets=self.config.secret_values,
                retryable=False,
            )

        ws_url = self.config.build_ws_url()
        connect_kwargs: dict[str, Any] = {
            "additional_headers": self.config.auth_headers(),
            "open_timeout": self.config.connect_timeout_s,
            "close_timeout": 2.0,
        }
        use_proxy = (
            self.config.trust_env
            if self.config.trust_env is not None
            else not is_loopback_url(ws_url)
        )
        if not use_proxy:
            connect_kwargs["proxy"] = None
        try:
            self._ws = await websockets.connect(ws_url, **connect_kwargs)
        except InvalidStatus as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            if status_code == 401:
                raise make_coze_error(
                    AdapterErrorCode.AUTH_INVALID,
                    "Coze Realtime WebSocket 鉴权失败 (HTTP 401)",
                    secrets=self.config.secret_values,
                    upstream_status=401,
                    cause=exc,
                ) from exc
            if status_code == 403:
                raise make_coze_error(
                    AdapterErrorCode.PERMISSION_DENIED,
                    "Coze Realtime WebSocket 权限不足 (HTTP 403)",
                    secrets=self.config.secret_values,
                    upstream_status=403,
                    cause=exc,
                ) from exc
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Coze Realtime WebSocket 握手被拒 (HTTP {status_code})",
                secrets=self.config.secret_values,
                retryable=True,
                upstream_status=status_code if isinstance(status_code, int) else None,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"Coze Realtime WebSocket 建连超时: {exc}",
                secrets=self.config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc
        except OSError as exc:
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Coze Realtime WebSocket 网络不可达: {exc}",
                secrets=self.config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc
        except Exception as exc:
            raise make_coze_error(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Coze Realtime WebSocket 建连异常: {exc}",
                secrets=self.config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc

        self._connected = True
        self._closing = False
        self._uplink_task = asyncio.create_task(
            self._uplink_loop(), name=f"coze-ws-up-{self.stream_id}"
        )
        self._downlink_task = asyncio.create_task(
            self._downlink_loop(), name=f"coze-ws-down-{self.stream_id}"
        )

        await self._emit(
            OutboundEvent.agent_status(
                bot_id=self.config.bot_id,
                session_id=self.session.session_id,
                node_id=self.session.node_id,
                state=AgentLifecycleState.LISTENING,
                detail=f"实时语音流已连接 ({self.session.sample_rate}Hz)",
            )
        )

    async def send_audio(self, audio_bytes: bytes) -> None:
        """发送一帧上行音频，自动解除打断屏蔽窗口以开启新一轮语音对话。"""
        if not self.is_connected or self._ws is None:
            raise make_coze_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "实时语音流未连接或已关闭",
                secrets=self.config.secret_values,
                retryable=True,
            )
        if not audio_bytes:
            return

        # 开始上行新音频时立即恢复允许接收本新轮次的下行音频分片
        self._drop_downlink_audio = False
        gen = self._generation_id
        payload: bytes | str
        if self.config.voice_uplink_mode == "json_base64":
            payload = json.dumps(
                {
                    "event_type": "input_audio_buffer.append",
                    "data": {
                        "delta": base64.b64encode(audio_bytes).decode("ascii"),
                    },
                }
            )
        else:
            payload = bytes(audio_bytes)

        if self._uplink_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._uplink_queue.get_nowait()
        await self._uplink_queue.put((gen, payload))

    async def send_control(self, payload: Mapping[str, Any]) -> None:
        """向 Realtime WebSocket 发送文本 JSON 控制帧。"""
        if not self.is_connected or self._ws is None:
            raise make_coze_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "实时语音流未连接或已关闭",
                secrets=self.config.secret_values,
                retryable=True,
            )
        msg_type = str(payload.get("type") or payload.get("event_type") or "")
        if msg_type in {"response.cancel", "interrupt", "abort"}:
            await self.interrupt(reason=str(payload.get("reason") or msg_type))
            return

        text_frame = json.dumps(dict(payload), ensure_ascii=False)
        try:
            async with self._send_lock:
                if not self.is_connected or self._ws is None:
                    raise make_coze_error(
                        AdapterErrorCode.BRIDGE_DISCONNECTED,
                        "实时语音流未连接或已关闭",
                        secrets=self.config.secret_values,
                        retryable=True,
                    )
                await self._ws.send(text_frame)
        except AdapterError:
            raise
        except (ConnectionClosed, OSError) as exc:
            self._connected = False
            self._sync_handle_active(False)
            raise make_coze_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"实时语音控制帧发送失败，连接已断开: {exc}",
                secrets=self.config.secret_values,
                retryable=True,
                cause=exc,
            ) from exc

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        """执行百毫秒级打断：自增代际、开启打断确认门控、排空队列、直发取消帧、保留连接支持续聊。"""
        async with self._interrupt_lock:
            self._generation_id += 1
            self._drop_downlink_audio = True
            self._awaiting_interrupted_ack = True
            self._interrupt_fallback_deadline = time.monotonic() + self._interrupt_ack_fallback_s
            self._interrupted_ack_event.clear()

            # 瞬时排空所有积压的旧轮次上行待发帧
            while not self._uplink_queue.empty():
                try:
                    self._uplink_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

            if self._ws is not None and not self._closing:
                cancel_frame = json.dumps(
                    {
                        "type": "response.cancel",
                        "event_type": "response.cancel",
                        "session_id": self.session.session_id,
                        "generation_id": self._generation_id,
                        "reason": reason,
                    },
                    ensure_ascii=False,
                )
                try:
                    async with self._send_lock:
                        await self._ws.send(cancel_frame)
                except (ConnectionClosed, OSError):
                    self._connected = False
                    self._sync_handle_active(False)

            await self._emit(
                OutboundEvent.tts_audio(
                    bot_id=self.config.bot_id,
                    session_id=self.session.session_id,
                    node_id=self.session.node_id,
                    mime_type=self._mime_type,
                    chunk_b64="",
                    final=True,
                    interrupted=True,
                )
            )
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.config.bot_id,
                    session_id=self.session.session_id,
                    node_id=self.session.node_id,
                    state=AgentLifecycleState.LISTENING,
                    detail=f"语音播报已打断 ({reason})",
                )
            )

    async def wait_interrupted_ack(self, timeout_s: float = 0.5) -> bool:
        """等待服务端返回 response.interrupted 确认帧（主要用于测试与状态核验）。"""
        try:
            await asyncio.wait_for(self._interrupted_ack_event.wait(), timeout=timeout_s)
            return True
        except TimeoutError:
            return False

    async def _uplink_loop(self) -> None:
        try:
            while not self._closing:
                item_gen, payload = await self._uplink_queue.get()
                if item_gen != self._generation_id:
                    continue
                if self._ws is None or self._closing:
                    break
                async with self._send_lock:
                    if item_gen != self._generation_id:
                        continue
                    await self._ws.send(payload)
        except asyncio.CancelledError:
            raise
        except ConnectionClosed:
            self._connected = False
            self._sync_handle_active(False)
        except Exception as exc:
            if not self._closing:
                err = make_coze_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    f"实时语音上行发送异常: {exc}",
                    secrets=self.config.secret_values,
                    retryable=True,
                    cause=exc,
                )
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        error=err,
                    )
                )

    async def _cancel_uplink_and_close_ws(self) -> None:
        """排空上行队列、取消并等待上行发送协程结束，并关闭底层 WebSocket。"""
        while not self._uplink_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._uplink_queue.get_nowait()

        uplink_task = self._uplink_task
        if uplink_task is not None and not uplink_task.done():
            uplink_task.cancel()
        if uplink_task is not None:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await uplink_task

        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None

    async def _downlink_loop(self) -> None:
        pending_events: list[OutboundEvent] = []
        try:
            assert self._ws is not None
            async for raw_msg in self._ws:
                if self._closing:
                    break
                if isinstance(raw_msg, bytes):
                    if self._should_drop_downlink(None):
                        continue
                    await self._emit(
                        OutboundEvent.tts_audio(
                            bot_id=self.config.bot_id,
                            session_id=self.session.session_id,
                            node_id=self.session.node_id,
                            mime_type=self._mime_type,
                            chunk_b64=base64.b64encode(raw_msg).decode("ascii"),
                            final=False,
                        )
                    )
                    continue

                if not isinstance(raw_msg, str) or not raw_msg.strip():
                    continue
                try:
                    data = json.loads(raw_msg)
                except json.JSONDecodeError:
                    continue
                if not isinstance(data, dict):
                    continue

                ev_type = str(data.get("event_type") or data.get("type") or "")

                if ev_type in {"response.interrupted", "conversation.interrupted"}:
                    self._awaiting_interrupted_ack = False
                    self._interrupted_ack_event.set()
                    continue

                if ev_type in {"response.audio.delta", "conversation.audio.delta"}:
                    if self._should_drop_downlink(data.get("generation_id")):
                        continue
                    nested_data = data.get("data")
                    nested_dict = nested_data if isinstance(nested_data, Mapping) else {}
                    chunk_b64 = str(
                        data.get("chunk_b64")
                        or data.get("delta")
                        or nested_dict.get("content")
                        or ""
                    )
                    if chunk_b64:
                        await self._emit(
                            OutboundEvent.tts_audio(
                                bot_id=self.config.bot_id,
                                session_id=self.session.session_id,
                                node_id=self.session.node_id,
                                mime_type=self._mime_type,
                                chunk_b64=chunk_b64,
                                final=False,
                            )
                        )
                    continue

                if ev_type in {
                    "response.audio_transcript.delta",
                    "conversation.audio_transcript.delta",
                    "conversation.message.delta",
                    "response.text.delta",
                }:
                    if self._should_drop_downlink(data.get("generation_id")):
                        continue
                    nested_data = data.get("data")
                    nested_dict = nested_data if isinstance(nested_data, Mapping) else {}
                    text_part = str(
                        data.get("delta")
                        or data.get("text")
                        or data.get("content")
                        or nested_dict.get("content")
                        or ""
                    )
                    if text_part:
                        await self._emit(
                            OutboundEvent.text_delta(
                                bot_id=self.config.bot_id,
                                session_id=self.session.session_id,
                                node_id=self.session.node_id,
                                text=text_part,
                                final=False,
                            )
                        )
                    continue

                if ev_type in {"response.audio.done", "response.done"}:
                    if not self._should_drop_downlink(data.get("generation_id")):
                        await self._emit(
                            OutboundEvent.tts_audio(
                                bot_id=self.config.bot_id,
                                session_id=self.session.session_id,
                                node_id=self.session.node_id,
                                mime_type=self._mime_type,
                                chunk_b64="",
                                final=True,
                            )
                        )
                        await self._emit(
                            OutboundEvent.agent_status(
                                bot_id=self.config.bot_id,
                                session_id=self.session.session_id,
                                node_id=self.session.node_id,
                                state=AgentLifecycleState.LISTENING,
                            )
                        )
                    continue

                if ev_type == "error":
                    nested_err = data.get("error")
                    err_obj = nested_err if isinstance(nested_err, Mapping) else data
                    err = map_coze_business_code(
                        err_obj.get("code"),
                        str(err_obj.get("msg") or err_obj.get("message") or "语音流错误"),
                        secrets=self.config.secret_values,
                    )
                    await self._emit(
                        OutboundEvent.task_error(
                            bot_id=self.config.bot_id,
                            session_id=self.session.session_id,
                            node_id=self.session.node_id,
                            error=err,
                        )
                    )

            # 对端正常关闭连接而退出迭代时，补充离线状态事件
            if not self._closing:
                pending_events.append(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        state=AgentLifecycleState.OFFLINE,
                    )
                )
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            self._connected = False
            self._sync_handle_active(False)
            if not self._closing:
                rcvd = getattr(exc, "rcvd", None)
                close_code = getattr(rcvd, "code", None) if rcvd is not None else None
                if close_code == 4401:
                    err = make_coze_error(
                        AdapterErrorCode.AUTH_INVALID,
                        "Coze Realtime WebSocket 鉴权被拒 (4401)",
                        secrets=self.config.secret_values,
                        upstream_status=401,
                        cause=exc,
                    )
                else:
                    err = make_coze_error(
                        AdapterErrorCode.BRIDGE_DISCONNECTED,
                        f"Coze Realtime WebSocket 连接断开 (code={close_code})",
                        secrets=self.config.secret_values,
                        retryable=True,
                        cause=exc,
                    )
                pending_events.append(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        state=AgentLifecycleState.OFFLINE,
                    )
                )
                pending_events.append(
                    OutboundEvent.task_error(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        error=err,
                    )
                )
        except Exception as exc:
            self._connected = False
            self._sync_handle_active(False)
            if not self._closing:
                err = make_coze_error(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"Coze Realtime WebSocket 下行协议处理异常: {exc}",
                    secrets=self.config.secret_values,
                    retryable=False,
                    cause=exc,
                )
                pending_events.append(
                    OutboundEvent.agent_status(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        state=AgentLifecycleState.ERROR,
                        detail=err.message[:256],
                    )
                )
                pending_events.append(
                    OutboundEvent.task_error(
                        bot_id=self.config.bot_id,
                        session_id=self.session.session_id,
                        node_id=self.session.node_id,
                        error=err,
                    )
                )
        finally:
            self._connected = False
            self._sync_handle_active(False)
            if not self._closing:
                self._closing = True
                try:
                    # 必须在发射断开/错误事件前彻底回收 _uplink_task，防止泄漏协程
                    await self._cancel_uplink_and_close_ws()
                    if self._on_closed is not None:
                        self._on_closed(self.stream_id)
                    for ev in pending_events:
                        with contextlib.suppress(Exception):
                            await self._emit(ev)
                finally:
                    self._closed_event.set()

    async def close(self) -> None:
        """优雅关闭 WebSocket 连接并清理上下行协程与队列。"""
        if self._closing:
            await self._closed_event.wait()
            return
        self._closing = True
        self._connected = False
        self._sync_handle_active(False)
        try:
            while not self._uplink_queue.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._uplink_queue.get_nowait()

            for task in (self._uplink_task, self._downlink_task):
                if task is not None and not task.done():
                    task.cancel()
            for task in (self._uplink_task, self._downlink_task):
                if task is not None:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

            if self._ws is not None:
                with contextlib.suppress(Exception):
                    await self._ws.close()
                self._ws = None

            if self._on_closed is not None:
                self._on_closed(self.stream_id)
        finally:
            self._closed_event.set()


class CozeVoiceStreamHandle(VoiceStreamHandle):
    """继承标准 ABI VoiceStreamHandle，通过 PrivateAttr 持有实时语音会话控制能力。"""

    _session: CozeRealtimeVoiceSession | None = PrivateAttr(default=None)

    @classmethod
    def from_session(cls, session_obj: CozeRealtimeVoiceSession) -> CozeVoiceStreamHandle:
        """基于已连接会话构造句柄实例并绑定双向引用。"""
        handle = cls(
            stream_id=session_obj.stream_id,
            session_id=session_obj.session.session_id,
            active=True,
            codec=session_obj.session.codec,
            sample_rate=session_obj.session.sample_rate,
        )
        handle._session = session_obj
        session_obj.bind_handle(handle)
        return handle

    @property
    def generation_id(self) -> int:
        return self._session.generation_id if self._session is not None else 0

    @property
    def is_connected(self) -> bool:
        return bool(self._session and self._session.is_connected)

    async def send_audio(self, audio_bytes: bytes) -> None:
        """上行发送一帧原始音频数据。"""
        if self._session is None:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "语音流句柄未绑定有效会话",
                retryable=True,
            )
        await self._session.send_audio(audio_bytes)

    async def send_control(self, payload: Mapping[str, Any]) -> None:
        """发送实时语音控制信令帧。"""
        if self._session is None:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "语音流句柄未绑定有效会话",
                retryable=True,
            )
        await self._session.send_control(payload)

    async def interrupt(self, reason: str = "user_interrupt") -> None:
        """触发百毫秒级打断清空并保留连接。"""
        if self._session is None:
            raise AdapterError(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "语音流句柄未绑定有效会话",
                retryable=True,
            )
        await self._session.interrupt(reason=reason)

    async def wait_interrupted_ack(self, timeout_s: float = 0.5) -> bool:
        """等待服务端打断确认回执。"""
        if self._session is None:
            return False
        return await self._session.wait_interrupted_ack(timeout_s=timeout_s)

    async def close(self) -> None:
        """关闭语音流连接并释放资源。"""
        self.active = False
        if self._session is not None:
            await self._session.close()


def validate_voice_session_input(
    raw_session: VoiceSessionInput | Mapping[str, Any],
    *,
    secrets: tuple[str, ...] = (),
) -> VoiceSessionInput:
    """严格校验 VoiceSessionInput（采样率仅限 16000|24000|48000），失败抛 INVALID_TURN_CONTEXT。"""
    if isinstance(raw_session, VoiceSessionInput):
        return raw_session
    try:
        return VoiceSessionInput.model_validate(dict(raw_session))
    except Exception as exc:
        raise make_coze_error(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            f"实时语音会话参数非法（采样率仅支持 16000/24000/48000 Hz）: {exc}",
            secrets=secrets,
            retryable=False,
            cause=exc,
        ) from exc


def create_voice_stream_id(session_id: str) -> str:
    """生成符合 1..128 长度约束的全局唯一语音流编号。"""
    suffix = uuid.uuid4().hex[:10]
    prefix = f"coze-vs-{session_id}"[:110]
    return f"{prefix}-{suffix}"


__all__ = [
    "CozeRealtimeVoiceSession",
    "CozeVoiceStreamHandle",
    "create_voice_stream_id",
    "validate_voice_session_input",
]
