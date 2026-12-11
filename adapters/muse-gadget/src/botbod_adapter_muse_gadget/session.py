"""MUSE 主 Noise WebSocket 多路复用会话：订阅流、4B 小端控制流、15s 心跳与 /chat/stream。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import websockets
from websockets.exceptions import InvalidStatus, WebSocketException

from ._sdk_compat import AdapterErrorCode
from .config import MuseGadgetConfig
from .errors import MuseProtocolError, make_muse_error, map_muse_http_error
from .media_bridge import MAX_FS_RAW_BYTES, encode_control_frame, sanitize_vm_relative_path
from .noise_xx import NoiseCipherPair, NoiseHandshakeInitiator
from .reply_tracker import ReplyTracker
from .wire_codec import (
    DAEMON_SERVICE,
    GADGET_SERVICE,
    ApplicationRequest,
    ApplicationResponse,
    BodyChunk,
    Header,
    NoiseReassembler,
    Reset,
    ServiceFrame,
    decode_response_envelope,
    encode_request_envelope,
    split_to_noise_frames,
)

MAX_CONTROL_BUFFER_BYTES = 4 * 1024 * 1024
MAX_VOICE_MP3_BYTES = 8 * 1024 * 1024
MAX_STREAM_BODY_BYTES = 1024 * 1024
CHAT_UPLOAD_CHUNK_BYTES = 48 * 1024


@dataclass(slots=True)
class StreamResponse:
    """单次请求-响应流（如 /fs/raw 或 /api/voice/tts-stream）的完成载体。"""

    status: int
    headers: list[Header]
    body: bytes

    def header(self, name: str) -> str | None:
        target = name.lower()
        for item in self.headers:
            if item.key.lower() == target:
                return item.value
        return None


@dataclass(slots=True)
class _ActiveStream:
    path: str
    service: int
    limit: int
    complete: asyncio.Future[None] | None = None
    result: asyncio.Future[StreamResponse] | None = None
    status: int = 0
    headers: list[Header] = field(default_factory=list)
    body: bytearray = field(default_factory=bytearray)


def build_p0_commands_v2(*, include_camera: bool = False) -> dict[str, Any]:
    """构造 P0 基础阶段 link.register commands_v2 能力清单（向后兼容导出）。"""
    return build_commands_v2(
        include_camera=include_camera,
        include_p1_display=False,
        include_p1_clock=False,
    )


def build_commands_v2(
    *,
    include_camera: bool = False,
    include_p1_display: bool = True,
    include_p1_clock: bool = True,
) -> dict[str, Any]:
    """按能力诚实构造 link.register commands_v2（最高完整覆盖 12 条反向控制指令）。"""
    commands: dict[str, Any] = {
        "device.guide": {
            "description": (
                "This device's usage guide (Markdown): what it is, its controls and limits."
            ),
            "required": {},
            "optional": {},
        },
        "display.show_card": {
            "description": (
                "Show a short briefing card on this device: a label, title and concise body text."
            ),
            "required": {
                "title": {"type": "string", "description": "Short title."},
                "body": {"type": "string", "description": "Short body text."},
            },
            "optional": {
                "label": {"type": "string", "description": "Optional short uppercase label."},
                "duration_ms": {"type": "integer", "description": "Display duration in ms."},
            },
            "timeout_ms": 15000,
        },
        "display.show_weather": {
            "description": (
                "Show a weather summary card on this device alongside the spoken answer."
            ),
            "required": {
                "condition": {"type": "string", "description": "Short weather condition."},
                "temperature": {"type": "integer", "description": "Current temperature."},
            },
            "optional": {
                "location": {"type": "string", "description": "Place name."},
                "rain_percent": {"type": "integer", "description": "Chance of rain 0 to 100."},
                "wind": {"type": "string", "description": "Short wind summary."},
                "night": {"type": "boolean", "description": "True after dark."},
                "duration_ms": {"type": "integer", "description": "Display duration in ms."},
            },
            "timeout_ms": 15000,
        },
        "display.show_score": {
            "description": "Show a sports score summary card on this device.",
            "required": {
                "away_team": {"type": "string", "description": "Away team name or code."},
                "home_team": {"type": "string", "description": "Home team name or code."},
                "away_score": {"type": "integer"},
                "home_score": {"type": "integer"},
            },
            "optional": {
                "league": {"type": "string"},
                "status": {"type": "string"},
                "detail": {"type": "string"},
                "duration_ms": {"type": "integer"},
            },
            "timeout_ms": 15000,
        },
        "device.health": {
            "description": (
                "Report device health: battery level (percent), voltage, and charging or USB "
                "power state (each null if not measurable)."
            ),
            "timeout_ms": 15000,
        },
    }
    if include_p1_display:
        commands["display.show_image"] = {
            "description": (
                "Display an image file stored in the VM workspace on the device screen."
            ),
            "required": {
                "path": {"type": "string", "description": "Workspace-relative image path."},
            },
            "optional": {
                "duration_ms": {"type": "integer", "description": "Display duration in ms."},
            },
            "timeout_ms": 20000,
        }
        commands["display.draw_url"] = {
            "description": (
                "Fetch a public HTTPS image URL via the hub security guard and display it."
            ),
            "required": {
                "url": {"type": "string", "description": "Public HTTPS image URL."},
            },
            "optional": {
                "duration_ms": {"type": "integer", "description": "Display duration in ms."},
            },
            "timeout_ms": 20000,
        }
        commands["display.show_animation"] = {
            "description": (
                "Clear active cards or images and restore the idle companion avatar animation."
            ),
            "required": {},
            "optional": {
                "mode": {"type": "string", "description": "Optional animation state hint."},
            },
            "timeout_ms": 10000,
        }
    if include_p1_clock:
        commands["clock.set_timer"] = {
            "description": "Set a countdown timer on the device or hub clock service.",
            "required": {
                "seconds": {"type": "integer", "description": "Countdown duration (1..86400)."},
            },
            "optional": {
                "label": {"type": "string", "description": "Short timer label."},
            },
            "timeout_ms": 10000,
        }
        commands["clock.set_alarm"] = {
            "description": "Set an alarm for a local 24-hour clock time (hour and minute).",
            "required": {
                "hour": {"type": "integer", "description": "Hour 0..23."},
                "minute": {"type": "integer", "description": "Minute 0..59."},
            },
            "optional": {
                "label": {"type": "string", "description": "Short alarm label."},
            },
            "timeout_ms": 10000,
        }
        commands["clock.cancel_all"] = {
            "description": "Cancel all active timers and alarms for this device.",
            "required": {},
            "optional": {},
            "timeout_ms": 10000,
        }
    if include_camera:
        commands["camera.capture"] = {
            "description": (
                "Capture one still JPEG frame from an authorized device camera when explicitly "
                "requested by the owner."
            ),
            "timeout_ms": 30000,
        }
    return commands


class MuseSession:
    """单条 Noise XX + Protobuf 多路复用会话，承载订阅、控制流与对话请求。"""

    def __init__(
        self,
        *,
        config: MuseGadgetConfig,
        node_id: str,
        vm_id: str,
        vm_auth_token: str,
        reply_tracker: ReplyTracker,
        commands_v2: dict[str, Any] | None = None,
        on_link_invoke: Callable[[str, str, dict[str, Any]], Awaitable[None]] | None = None,
        on_unpaired: Callable[[str], Awaitable[None]] | None = None,
        on_disconnected: Callable[[str], Awaitable[None]] | None = None,
        ws_connector: Callable[..., Any] | None = None,
    ) -> None:
        self._config = config
        self._node_id = node_id
        self._vm_id = vm_id
        self._vm_auth_token = vm_auth_token
        self._replies = reply_tracker
        self._commands_v2 = commands_v2 if commands_v2 is not None else build_commands_v2()
        self._on_link_invoke = on_link_invoke
        self._on_unpaired = on_unpaired
        self._on_disconnected = on_disconnected
        self._ws_connector = ws_connector or websockets.connect

        self._ws: Any = None
        self._cipher: NoiseCipherPair | None = None
        self._reassembler = NoiseReassembler()
        self._ws_send_lock = asyncio.Lock()

        self._next_stream_id = 1
        self._streams: dict[int, _ActiveStream] = {}
        self._sub_stream_id = 0
        self._control_stream_id = 0
        self._register_req_id = ""
        self._control_buf = bytearray()

        self.registered = False
        self.unpaired = False
        self.closed = False
        self.ready_event = asyncio.Event()
        self.registered_event = asyncio.Event()
        self._ready_error: BaseException | None = None

        self._recv_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._disconnect_notified = False

    def _alloc_stream_id(self) -> int:
        sid = self._next_stream_id
        self._next_stream_id += 1
        return sid

    def _secrets(self) -> tuple[str, ...]:
        return (*self._config.secret_values(), self._vm_auth_token)

    def _track_bg(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def connect(self) -> None:
        """建连 WebSocket、完成 Noise XX 三步握手并打开订阅流与控制流。"""
        ws_url = self._config.build_noise_ws_url(self._vm_id)
        connect_kwargs: dict[str, Any] = {
            "additional_headers": {"Authorization": f"Bearer {self._vm_auth_token}"},
            "open_timeout": self._config.connect_timeout_s,
            "ping_interval": 20.0,
            "ping_timeout": 20.0,
            "max_size": None,
        }
        if not self._config.should_trust_env():
            connect_kwargs["proxy"] = None

        try:
            self._ws = await self._ws_connector(ws_url, **connect_kwargs)
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(status, int):
                raise map_muse_http_error(
                    status,
                    f"MUSE Noise 网关升级被拒绝 (HTTP {status})",
                    secrets=self._secrets(),
                ) from exc
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"MUSE Noise 网关握手失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "连接 MUSE Noise WebSocket 网关超时",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except (WebSocketException, OSError) as exc:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"连接 MUSE Noise 网关失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

        handshake = NoiseHandshakeInitiator()
        try:
            m1 = handshake.write_message_1()
            await self._ws.send(m1)
            raw_m2 = await asyncio.wait_for(
                self._ws.recv(), timeout=self._config.connect_timeout_s
            )
            if not isinstance(raw_m2, (bytes, bytearray)):
                raise MuseProtocolError("Noise 握手收到非二进制帧")
            m3, cipher_pair = handshake.read_message_2_and_write_message_3(bytes(raw_m2))
            await self._ws.send(m3)
            self._cipher = cipher_pair
        except MuseProtocolError as exc:
            handshake.destroy()
            await self.close()
            raise make_muse_error(
                AdapterErrorCode.PROTOCOL_ERROR,
                f"Noise XX 握手协议错误: {exc}",
                secrets=self._secrets(),
                retryable=False,
                cause=exc,
            ) from exc
        except TimeoutError as exc:
            handshake.destroy()
            await self.close()
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "Noise XX 握手超时",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except Exception as exc:  # noqa: BLE001
            handshake.destroy()
            await self.close()
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"Noise XX 握手异常中断: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

        self._recv_task = asyncio.create_task(self._recv_loop(), name=f"muse-recv-{self._node_id}")

        try:
            await self._open_subscription()
            await self._open_control_stream()
            await asyncio.wait_for(self.ready_event.wait(), timeout=self._config.connect_timeout_s)
            if self._ready_error is not None:
                raise self._ready_error
        except Exception as exc:
            await self.close()
            if hasattr(exc, "code"):
                raise
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                raise make_muse_error(
                    AdapterErrorCode.UPSTREAM_TIMEOUT,
                    "等待 /chat/subscribe 就绪超时",
                    secrets=self._secrets(),
                    retryable=True,
                    cause=exc,
                ) from exc
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"MUSE 会话初始化失败: {exc}",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc

    async def _send_envelope(self, frame: ServiceFrame, *, service: int = DAEMON_SERVICE) -> None:
        """在唯一异步发送锁内原子完成编码、64 KiB 分片、Noise 加密与 ws.send，严防 Nonce 乱序。"""
        async with self._ws_send_lock:
            if self.closed or self._ws is None or self._cipher is None:
                raise make_muse_error(
                    AdapterErrorCode.BRIDGE_DISCONNECTED,
                    "MUSE Noise 会话尚未建立或已关闭",
                    retryable=True,
                )
            envelope_bytes = encode_request_envelope(frame, service=service)
            chunks = split_to_noise_frames(envelope_bytes)
            for plain_chunk in chunks:
                ciphertext = self._cipher.encrypt_chunk(plain_chunk)
                await self._ws.send(ciphertext)

    async def _open_subscription(self) -> None:
        sid = self._alloc_stream_id()
        self._sub_stream_id = sid
        self._streams[sid] = _ActiveStream(
            path="/chat/subscribe",
            service=DAEMON_SERVICE,
            limit=MAX_STREAM_BODY_BYTES,
        )
        headers = [
            Header("x-app-id", "hatch-web"),
            Header("x-request-id", f"botbod-muse-{uuid.uuid4()}"),
            Header("content-type", "application/json"),
            Header("accept", "application/x-ndjson"),
        ]
        req = ApplicationRequest("POST", "/chat/subscribe", headers, b"{}", end=True)
        await self._send_envelope(ServiceFrame(sid, req), service=DAEMON_SERVICE)

    async def _send_link_register(self) -> None:
        self._register_req_id = str(uuid.uuid4())
        register_msg: dict[str, Any] = {
            "type": "req",
            "id": self._register_req_id,
            "method": "link.register",
            "params": {
                "node_id": self._node_id,
                "display_name": self._config.device_display_name,
                "platform": "linux",
                "version": "0.1.0",
                "device_family": "gadget",
                "model_id": "botbod-terminal",
                "metadata": {"model_name": self._config.device_display_name},
                "is_wakeup_supported": False,
                "commands_v2": self._commands_v2,
            },
        }
        await self.send_control_message(register_msg)

    async def update_commands_v2(self, commands_v2: dict[str, Any]) -> None:
        """动态更新控制流声明的 commands_v2 能力清单并重新执行 link.register。"""
        self._commands_v2 = dict(commands_v2)
        if self.closed or self._control_stream_id == 0:
            return
        await self._send_link_register()

    async def _open_control_stream(self) -> None:
        sid = self._alloc_stream_id()
        self._control_stream_id = sid
        self._control_buf.clear()
        req = ApplicationRequest("POST", "/api/gadget/control", [], b"", end=False)
        await self._send_envelope(ServiceFrame(sid, req), service=GADGET_SERVICE)

        await self._send_link_register()
        self._keepalive_task = asyncio.create_task(
            self._control_keepalive_loop(),
            name=f"muse-keepalive-{self._node_id}",
        )

    async def send_control_message(self, payload: dict[str, Any] | None) -> None:
        """经 service=6 控制流发送一条 4 字节小端 JSON 帧或空保活帧。"""
        if self.closed or self._control_stream_id == 0:
            return
        framed = encode_control_frame(payload)
        await self._send_envelope(
            ServiceFrame(self._control_stream_id, BodyChunk(framed, end=False)),
            service=GADGET_SERVICE,
        )

    async def send_link_result(
        self,
        request_id: str,
        *,
        ok: bool,
        payload: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """向 MUSE 控制流回传 link.result 执行回执。"""
        msg: dict[str, Any] = {
            "method": "link.result",
            "id": request_id,
            "ok": bool(ok),
        }
        if payload is not None:
            msg["payload"] = payload
        if error is not None:
            msg["error"] = error
        await self.send_control_message(msg)

    async def _control_keepalive_loop(self) -> None:
        interval = self._config.control_keepalive_interval_s
        try:
            while not self.closed and self._control_stream_id != 0:
                await asyncio.sleep(interval)
                if self.closed or self._control_stream_id == 0:
                    break
                await self.send_control_message(None)
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            return

    async def _recv_loop(self) -> None:
        reason = "connection_closed"
        try:
            assert self._ws is not None
            while not self.closed:
                raw_msg = await self._ws.recv()
                if not isinstance(raw_msg, (bytes, bytearray)):
                    raise MuseProtocolError("Noise 传输阶段收到非二进制 WebSocket 帧")
                assert self._cipher is not None
                plain_noise_frame = self._cipher.decrypt_chunk(bytes(raw_msg))
                assembled = self._reassembler.add(plain_noise_frame)
                if assembled is None:
                    continue
                service_frame = decode_response_envelope(assembled)
                await self._dispatch_service_frame(service_frame)
        except asyncio.CancelledError:
            return
        except MuseProtocolError as exc:
            reason = f"protocol_error:{exc}"
            self._fail_all(exc)
        except Exception as exc:  # noqa: BLE001
            reason = f"transport_closed:{type(exc).__name__}"
            self._fail_all(exc)
        finally:
            if not self.closed:
                await self._handle_unexpected_disconnect(reason)

    async def _handle_unexpected_disconnect(self, reason: str) -> None:
        if self._disconnect_notified:
            return
        self._disconnect_notified = True
        await self.close()
        if self._on_disconnected is not None:
            with contextlib.suppress(Exception):
                await self._on_disconnected(reason)

    async def _dispatch_service_frame(self, frame: ServiceFrame) -> None:
        if self._control_stream_id != 0 and frame.stream_id == self._control_stream_id:
            await self._handle_control_frame(frame)
            return

        stream = self._streams.get(frame.stream_id)
        if stream is None:
            return
        val = frame.value
        if isinstance(val, ApplicationResponse):
            stream.status = val.status
            stream.headers = val.headers
            self._append_stream_bytes(stream, val.body)
            if not (200 <= val.status < 300):
                self._finish_stream(frame.stream_id, stream)
                return
            if stream.path == "/chat/subscribe":
                self._consume_ndjson_lines(stream)
                self.ready_event.set()
            if val.end:
                self._finish_stream(frame.stream_id, stream)
        elif isinstance(val, BodyChunk):
            self._append_stream_bytes(stream, val.data)
            if stream.path == "/chat/subscribe":
                self._consume_ndjson_lines(stream)
            if val.end:
                self._finish_stream(frame.stream_id, stream)
        elif isinstance(val, Reset):
            self._streams.pop(frame.stream_id, None)
            err = make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                f"MUSE 流被远端重置 (code={val.code}, reason={val.reason})",
                secrets=self._secrets(),
                retryable=True,
            )
            if stream.complete is not None and not stream.complete.done():
                stream.complete.set_exception(err)
            if stream.result is not None and not stream.result.done():
                stream.result.set_exception(err)
            if frame.stream_id == self._sub_stream_id:
                self._fail_all(err)
                raise MuseProtocolError("订阅流被远端重置")

    def _append_stream_bytes(self, stream: _ActiveStream, data: bytes) -> None:
        if not data:
            return
        if len(stream.body) + len(data) > stream.limit:
            raise MuseProtocolError(f"流 {stream.path} 响应体超过上限 {stream.limit} 字节")
        stream.body.extend(data)

    def _consume_ndjson_lines(self, stream: _ActiveStream) -> None:
        while True:
            idx = stream.body.find(b"\n")
            if idx == -1:
                break
            raw_line = bytes(stream.body[:idx])
            del stream.body[: idx + 1]
            self._replies.feed_event(raw_line.decode("utf-8", errors="replace"))

    def _finish_stream(self, stream_id: int, stream: _ActiveStream) -> None:
        self._streams.pop(stream_id, None)
        body_bytes = bytes(stream.body)
        if stream.result is not None:
            if not stream.result.done():
                stream.result.set_result(
                    StreamResponse(status=stream.status, headers=stream.headers, body=body_bytes)
                )
            return

        if not (200 <= stream.status < 300):
            err = map_muse_http_error(
                stream.status,
                f"MUSE 流请求 {stream.path} 返回 HTTP {stream.status}",
                secrets=self._secrets(),
            )
            if stream.complete is not None and not stream.complete.done():
                stream.complete.set_exception(err)
            if stream_id == self._sub_stream_id:
                self._fail_all(err)
            return

        if stream.path == "/chat/stream":
            try:
                self._replies.ack(body_bytes.decode("utf-8", errors="replace"))
            except Exception as exc:  # noqa: BLE001
                if stream.complete is not None and not stream.complete.done():
                    stream.complete.set_exception(exc)
                return
            if stream.complete is not None and not stream.complete.done():
                stream.complete.set_result(None)
        elif stream.path == "/chat/subscribe":
            self._fail_all(MuseProtocolError("订阅流意外结束"))

    async def _handle_control_frame(self, frame: ServiceFrame) -> None:
        val = frame.value
        if isinstance(val, ApplicationResponse):
            if not (200 <= val.status < 300):
                self._close_control_only()
                return
            data = val.body
            ended = val.end
        elif isinstance(val, BodyChunk):
            data = val.data
            ended = val.end
        elif isinstance(val, Reset):
            self._close_control_only()
            return
        else:
            return

        if len(self._control_buf) + len(data) > MAX_CONTROL_BUFFER_BYTES:
            self._close_control_only()
            raise MuseProtocolError("控制流接收缓冲区超过 4 MiB 安全上限")
        self._control_buf.extend(data)

        while len(self._control_buf) >= 4:
            frame_len = struct.unpack_from("<I", self._control_buf, 0)[0]
            if frame_len > MAX_CONTROL_BUFFER_BYTES:
                self._close_control_only()
                raise MuseProtocolError(f"控制流单帧长度 {frame_len} 越界超过 4 MiB")
            if len(self._control_buf) < 4 + frame_len:
                break
            raw_payload = bytes(self._control_buf[4 : 4 + frame_len])
            del self._control_buf[: 4 + frame_len]
            if not raw_payload:
                # 零长度保活帧直接忽略
                continue
            try:
                msg = json.loads(raw_payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(msg, dict):
                await self._handle_control_message(msg)

        if ended:
            self._close_control_only()

    def _close_control_only(self) -> None:
        self._control_stream_id = 0
        self.registered = False
        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()

    async def _handle_control_message(self, msg: dict[str, Any]) -> None:
        if msg.get("id") == self._register_req_id and "method" not in msg:
            has_err = msg.get("error") is not None
            ok_false = "ok" in msg and msg.get("ok") is False
            if not has_err and not ok_false:
                self.registered = True
                self.registered_event.set()
            return

        event_name = str(msg.get("event") or "")
        if event_name in {"link.unpaired", "node.unpaired"}:
            self.unpaired = True
            self._close_control_only()
            if self._on_unpaired is not None:
                self._track_bg(self._on_unpaired(event_name))
            return

        if msg.get("method") == "link.invoke":
            req_id = str(msg.get("id") or "").strip()
            command = str(msg.get("command") or "").strip()
            raw_params = msg.get("params")
            params = raw_params if isinstance(raw_params, dict) else {}
            if not req_id or not command:
                return
            if self._on_link_invoke is not None:
                self._track_bg(self._on_link_invoke(req_id, command, params))
            else:
                await self.send_link_result(req_id, ok=False, error="unsupported_capability")

    def end_turn(self) -> None:
        """正常结束当前对话追踪窗口，确保后续无父消息的主动外推提醒不会被吞没。"""
        self._replies.end_turn()

    async def send_chat_stream(
        self,
        body_dict: dict[str, Any],
        *,
        cancel_event: asyncio.Event | None = None,
        on_stream_opened: Callable[[int], None] | None = None,
    ) -> tuple[int, str | None]:
        """按 48 KiB 分块发送 POST /chat/stream，返回 (stream_id, user_message_id)。"""
        if self.closed or not self.ready_event.is_set():
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 会话未就绪，无法发送对话请求",
                retryable=True,
            )

        payload_copy = dict(body_dict)
        if self.registered:
            payload_copy["device_id"] = self._node_id
        encoded_body = json.dumps(payload_copy, ensure_ascii=False).encode("utf-8")

        loop = asyncio.get_running_loop()
        completed_fut: asyncio.Future[None] = loop.create_future()
        sid = self._alloc_stream_id()
        if on_stream_opened is not None:
            on_stream_opened(sid)
        self._streams[sid] = _ActiveStream(
            path="/chat/stream",
            service=DAEMON_SERVICE,
            limit=MAX_STREAM_BODY_BYTES,
            complete=completed_fut,
        )
        self._replies.begin()

        headers = [
            Header("x-app-id", "hatch-web"),
            Header("x-request-id", f"botbod-muse-{uuid.uuid4()}"),
            Header("content-type", "application/json"),
        ]
        try:
            await self._send_envelope(
                ServiceFrame(
                    sid,
                    ApplicationRequest("POST", "/chat/stream", headers, b"", end=False),
                ),
                service=DAEMON_SERVICE,
            )
            offset = 0
            total = len(encoded_body)
            while offset < total:
                end_pos = min(total, offset + CHAT_UPLOAD_CHUNK_BYTES)
                chunk = encoded_body[offset:end_pos]
                await self._send_envelope(
                    ServiceFrame(sid, BodyChunk(chunk, end=(end_pos >= total))),
                    service=DAEMON_SERVICE,
                )
                offset = end_pos

            if cancel_event is not None:
                cancel_waiter = asyncio.create_task(cancel_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {completed_fut, cancel_waiter},
                        timeout=self._config.request_timeout_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not cancel_waiter.done():
                        cancel_waiter.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await cancel_waiter
                if cancel_event.is_set():
                    await self.reset_stream(sid, reason="cancelled")
                    self._replies.cancel()
                    raise asyncio.CancelledError("任务已被用户取消")
                if not done:
                    raise TimeoutError("chat stream ack timeout")
                completed_fut.result()
            else:
                await asyncio.wait_for(completed_fut, timeout=self._config.request_timeout_s)
        except asyncio.CancelledError:
            self._streams.pop(sid, None)
            with contextlib.suppress(Exception):
                await self.reset_stream(sid, reason="cancelled")
            self._replies.cancel()
            raise
        except TimeoutError as exc:
            self._streams.pop(sid, None)
            with contextlib.suppress(Exception):
                await self.reset_stream(sid, reason="cancelled")
            self._replies.cancel()
            raise make_muse_error(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                "等待 MUSE /chat/stream 轮次确认超时",
                secrets=self._secrets(),
                retryable=True,
                cause=exc,
            ) from exc
        except Exception:
            self._streams.pop(sid, None)
            with contextlib.suppress(Exception):
                await self.reset_stream(sid, reason="cancelled")
            self._replies.cancel()
            raise

        return sid, self._replies.user_message_id

    async def reset_stream(
        self, stream_id: int, *, code: int = 1, reason: str = "cancelled"
    ) -> None:
        """发送 ServiceFrame(Reset) 主动中止指定逻辑流。"""
        stream = self._streams.pop(stream_id, None)
        service = stream.service if stream is not None else DAEMON_SERVICE
        if self.closed:
            return
        await self._send_envelope(
            ServiceFrame(stream_id, Reset(code=code, reason=reason)),
            service=service,
        )

    async def _http_get(
        self,
        path: str,
        *,
        headers: list[Header] | None = None,
        limit: int = MAX_STREAM_BODY_BYTES,
        timeout_s: float = 30.0,
        service: int = DAEMON_SERVICE,
    ) -> StreamResponse:
        if self.closed:
            raise make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 会话已关闭",
                retryable=True,
            )
        loop = asyncio.get_running_loop()
        res_fut: asyncio.Future[StreamResponse] = loop.create_future()
        sid = self._alloc_stream_id()
        self._streams[sid] = _ActiveStream(
            path=path,
            service=service,
            limit=limit,
            result=res_fut,
        )
        req_headers = headers if headers is not None else []
        try:
            await self._send_envelope(
                ServiceFrame(sid, ApplicationRequest("GET", path, req_headers, b"", end=True)),
                service=service,
            )
            return await asyncio.wait_for(res_fut, timeout=timeout_s)
        finally:
            if sid in self._streams:
                self._streams.pop(sid, None)
                with contextlib.suppress(Exception):
                    await self._send_envelope(
                        ServiceFrame(sid, Reset(1, "cancelled")), service=service
                    )

    async def fetch_voice_mp3(self, message_id: str) -> bytes | None:
        """拉取 MUSE 原声 MP3（优先 /api/voice/tts-stream，404 自动回退 /voice/tts-stream）。"""
        if not message_id:
            return None
        encoded_id = quote(message_id, safe="")
        for prefix in ("/api/voice/tts-stream", "/voice/tts-stream"):
            headers = [
                Header("accept", "audio/mpeg"),
                Header("x-app-id", "hatch-web"),
                Header("x-request-id", f"botbod-muse-{uuid.uuid4()}"),
            ]
            reply = await self._http_get(
                f"{prefix}?message_id={encoded_id}",
                headers=headers,
                limit=MAX_VOICE_MP3_BYTES,
                timeout_s=min(45.0, self._config.request_timeout_s + 15.0),
                service=DAEMON_SERVICE,
            )
            if reply.status == 404 and prefix == "/api/voice/tts-stream":
                continue
            if 200 <= reply.status < 300 and reply.body:
                return reply.body
            return None
        return None

    async def fetch_vm_file(
        self, relative_path: str, *, limit: int = MAX_FS_RAW_BYTES
    ) -> bytes | None:
        """经 /fs/raw/<path> 读取云端虚拟机文件（强制路径防穿越与 6 MiB 上限）。"""
        safe_encoded = sanitize_vm_relative_path(relative_path)
        capped_limit = min(max(1, limit), MAX_FS_RAW_BYTES)
        reply = await self._http_get(
            f"/fs/raw/{safe_encoded}",
            headers=[Header("x-app-id", "hatch-web")],
            limit=capped_limit,
            timeout_s=45.0,
            service=DAEMON_SERVICE,
        )
        if 200 <= reply.status < 300 and reply.body:
            return reply.body
        return None

    async def read_history(self, *, after_seq: int | None = None, limit: int = 1) -> dict[str, Any]:
        """查询有界 /chat/history 游标。"""
        path = f"/chat/history?limit={max(1, limit)}"
        if after_seq is not None:
            path = f"{path}&after_seq={after_seq}"
        reply = await self._http_get(
            path,
            headers=[
                Header("x-app-id", "hatch-web"),
                Header("x-request-id", f"botbod-muse-{uuid.uuid4()}"),
            ],
            limit=MAX_STREAM_BODY_BYTES,
            timeout_s=5.0 if limit <= 1 else 15.0,
            service=DAEMON_SERVICE,
        )
        if not (200 <= reply.status < 300):
            return {"ok": False}
        try:
            parsed = json.loads(reply.body.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {"ok": False}
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"ok": False}

    def _fail_all(self, exc: BaseException) -> None:
        self._ready_error = exc
        self.ready_event.set()
        for stream in list(self._streams.values()):
            if stream.complete is not None and not stream.complete.done():
                stream.complete.set_exception(exc)
            if stream.result is not None and not stream.result.done():
                stream.result.set_exception(exc)
        self._streams.clear()

    async def close(self) -> None:
        """优雅关闭 WebSocket、心跳、接收任务并彻底清零 Noise 密钥。"""
        if self.closed:
            return
        self.closed = True
        self.registered = False
        self._control_stream_id = 0
        self._sub_stream_id = 0

        if self._keepalive_task is not None and not self._keepalive_task.done():
            self._keepalive_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._keepalive_task
        self._keepalive_task = None

        current_task = asyncio.current_task()
        if (
            self._recv_task is not None
            and self._recv_task is not current_task
            and not self._recv_task.done()
        ):
            self._recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recv_task
        self._recv_task = None

        for bg in list(self._background_tasks):
            if bg is not current_task and not bg.done():
                bg.cancel()
        self._background_tasks.clear()

        self._fail_all(
            make_muse_error(
                AdapterErrorCode.BRIDGE_DISCONNECTED,
                "MUSE 会话已关闭",
                retryable=True,
            )
        )

        if self._ws is not None:
            ws = self._ws
            self._ws = None
            with contextlib.suppress(Exception):
                await ws.close()

        if self._cipher is not None:
            self._cipher.destroy()
            self._cipher = None


__all__ = [
    "CHAT_UPLOAD_CHUNK_BYTES",
    "MAX_CONTROL_BUFFER_BYTES",
    "MAX_STREAM_BODY_BYTES",
    "MAX_VOICE_MP3_BYTES",
    "MuseSession",
    "StreamResponse",
    "build_commands_v2",
    "build_p0_commands_v2",
]
