"""adapters/coze 自包含离线仿真测试助手与契约 Schema 校验工具。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import websockets
from websockets.exceptions import ConnectionClosed

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parents[2]
_COZE_SRC = _TESTS_DIR.parent / "src"
_SDK_SRC = _REPO_ROOT / "adapters" / "_sdk" / "src"
for _path in (_TESTS_DIR, _COZE_SRC, _SDK_SRC, _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))


def _load_schema(filename: str) -> dict[str, Any]:
    schema_path = _REPO_ROOT / "spec" / "adapter-abi" / "v1" / filename
    return json.loads(schema_path.read_text(encoding="utf-8"))


MANIFEST_SCHEMA = _load_schema("manifest.schema.json")
EVENTS_SCHEMA = _load_schema("events.schema.json")
ERRORS_SCHEMA = _load_schema("errors.schema.json")
INTERFACE_SCHEMA = _load_schema("interface.schema.json")


def assert_valid_outbound_event(event: Any) -> dict[str, Any]:
    """校验 OutboundEvent 导出字典 100% 符合 Adapter-ABI/1.0 events.schema.json。"""
    data = event.to_abi_dict() if hasattr(event, "to_abi_dict") else dict(event)
    jsonschema.validate(instance=data, schema=EVENTS_SCHEMA)
    return data


def assert_valid_error_envelope(err_or_dict: Any) -> dict[str, Any]:
    """校验 AdapterError 或异常信封 100% 符合 Adapter-ABI/1.0 errors.schema.json。"""
    data = err_or_dict.to_dict() if hasattr(err_or_dict, "to_dict") else dict(err_or_dict)
    jsonschema.validate(instance=data, schema=ERRORS_SCHEMA)
    return data


def assert_valid_voice_handle(handle: Any) -> dict[str, Any]:
    """校验 VoiceStreamHandle 导出字典符合 interface.schema.json。"""
    data = handle.to_abi_dict() if hasattr(handle, "to_abi_dict") else dict(handle)
    sub_schema = {
        "$schema": INTERFACE_SCHEMA["$schema"],
        "$defs": INTERFACE_SCHEMA["$defs"],
        "$ref": "#/$defs/voiceStreamHandle",
    }
    jsonschema.validate(instance=data, schema=sub_schema)
    return data


class LocalCozeHttpServer:
    """纯标准库 asyncio HTTP/1.1 + SSE 回环测试服务器（支持真实 TCP 中断注入）。"""

    def __init__(self, *, access_token: str = "pat_offline_coze_token") -> None:
        self.access_token = access_token
        self.base_url: str = ""
        self._server: asyncio.Server | None = None

        self.chat_requests: list[dict[str, Any]] = []
        self.tool_submissions: list[dict[str, Any]] = []
        self.health_probes: int = 0

        self.fault_status_code: int = 200
        self.health_status_code: int = 404  # 模拟无 /healthz 路由的服务端
        self.retry_after_header: str | None = None
        self.break_after_deltas: int | None = None
        self.include_ping_and_unknown: bool = True
        self.use_crlf: bool = False
        self.multiline_data: bool = False
        self.oversized_event: bool = False
        self.require_action_tool_names: list[str] = []
        self.delta_chunks: list[str] = ["你好，", "这里是扣子", "离线仿真流。"]
        self.delta_interval_s: float = 0.005

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_conn, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    @staticmethod
    def _format_sse(
        event_name: str,
        data_text: str,
        *,
        use_crlf: bool = False,
        multiline: bool = False,
    ) -> bytes:
        sep = "\r\n" if use_crlf else "\n"
        if multiline and '", "' in data_text:
            split_idx = data_text.index('", "') + 2
            data_block = f"data: {data_text[:split_idx]}{sep}data:{data_text[split_idx:]}"
        else:
            data_block = f"data: {data_text}"
        return f"event: {event_name}{sep}{data_block}{sep}{sep}".encode()

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = [
            f"HTTP/1.1 {status} {'OK' if status == 200 else 'Error'}",
            "Content-Type: application/json; charset=utf-8",
            f"Content-Length: {len(raw)}",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                headers.append(f"{k}: {v}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + raw)
        await writer.drain()

    async def _handle_conn(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return

        try:
            head_text = raw_head.decode("utf-8", errors="replace")
            lines = head_text.split("\r\n")
            req_line = lines[0].split(" ")
            method = req_line[0].upper()
            path = req_line[1].split("?", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            content_len = int(headers.get("content-length", "0") or "0")
            body_bytes = await reader.readexactly(content_len) if content_len > 0 else b""

            auth = headers.get("authorization", "")
            if method == "GET":
                self.health_probes += 1
                if self.health_status_code in {401, 403} or auth != f"Bearer {self.access_token}":
                    await self._send_json(
                        writer,
                        401 if auth != f"Bearer {self.access_token}" else self.health_status_code,
                        {"code": 4100, "msg": "unauthorized"},
                    )
                    return
                await self._send_json(
                    writer,
                    self.health_status_code,
                    {"code": 0 if self.health_status_code < 400 else 404, "msg": "probe"},
                )
                return

            if self.fault_status_code == 401 or auth != f"Bearer {self.access_token}":
                await self._send_json(writer, 401, {"code": 4100, "msg": "unauthorized"})
                return
            if self.fault_status_code != 200:
                extra = (
                    {"Retry-After": self.retry_after_header}
                    if self.retry_after_header is not None
                    else None
                )
                await self._send_json(
                    writer,
                    self.fault_status_code,
                    {"code": 5000, "msg": "injected_upstream_error"},
                    extra_headers=extra,
                )
                return

            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            if path in {"/v3/chat", "/v1/conversation/chat"}:
                await self._serve_chat_sse(writer, body)
                return
            if path == "/v3/chat/submit_tool_outputs":
                await self._serve_tool_resume_sse(writer, body)
                return

            await self._send_json(writer, 404, {"code": 4040, "msg": "route_not_found"})
        except Exception:
            pass
        finally:
            if not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

    async def _start_sse_headers(self, writer: asyncio.StreamWriter) -> None:
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head)
        await writer.drain()

    async def _serve_chat_sse(self, writer: asyncio.StreamWriter, body: dict[str, Any]) -> None:
        self.chat_requests.append(body)
        session_id = str(body.get("session_id") or body.get("conversation_id") or "default")
        chat_id = f"chat_{uuid.uuid4().hex[:10]}"
        await self._start_sse_headers(writer)

        writer.write(
            self._format_sse(
                "conversation.chat.created",
                json.dumps(
                    {"id": chat_id, "session_id": session_id, "status": "in_progress"},
                    ensure_ascii=False,
                ),
                use_crlf=self.use_crlf,
            )
        )
        await writer.drain()

        if self.oversized_event:
            huge_text = "A" * (1024 * 1024 + 256)
            writer.write(
                self._format_sse(
                    "conversation.message.delta",
                    json.dumps({"content": huge_text}, ensure_ascii=False),
                )
            )
            await writer.drain()
            return

        if self.include_ping_and_unknown:
            sep = "\r\n" if self.use_crlf else "\n"
            writer.write(f": ping{sep}{sep}".encode())
            writer.write(
                self._format_sse(
                    "conversation.future.beta",
                    json.dumps({"id": chat_id, "note": "future_ext"}, ensure_ascii=False),
                    use_crlf=self.use_crlf,
                )
            )
            await writer.drain()

        if self.require_action_tool_names:
            tool_calls = [
                {
                    "id": f"call_{idx}_{uuid.uuid4().hex[:6]}",
                    "function": {"name": name, "arguments": json.dumps({"seq": idx})},
                }
                for idx, name in enumerate(self.require_action_tool_names)
            ]
            writer.write(
                self._format_sse(
                    "conversation.chat.requires_action",
                    json.dumps(
                        {
                            "id": chat_id,
                            "session_id": session_id,
                            "required_action": {
                                "type": "submit_tool_outputs",
                                "tool_calls": tool_calls,
                            },
                        },
                        ensure_ascii=False,
                    ),
                    use_crlf=self.use_crlf,
                )
            )
            await writer.drain()
            return

        full_parts: list[str] = []
        for idx, chunk in enumerate(self.delta_chunks, start=1):
            await asyncio.sleep(self.delta_interval_s)
            part = f"[{session_id}] {chunk}" if idx == 1 and body.get("echo_session") else chunk
            full_parts.append(part)
            writer.write(
                self._format_sse(
                    "conversation.message.delta",
                    json.dumps(
                        {
                            "id": f"msg_{idx}",
                            "chat_id": chat_id,
                            "session_id": session_id,
                            "role": "assistant",
                            "type": "answer",
                            "content": part,
                        },
                        ensure_ascii=False,
                    ),
                    use_crlf=self.use_crlf,
                    multiline=self.multiline_data,
                )
            )
            await writer.drain()
            if self.break_after_deltas is not None and idx >= self.break_after_deltas:
                # 强制底层传输重置，模拟真实 TCP 中途未收 completed 即断流
                writer.transport.abort()
                return

        writer.write(
            self._format_sse(
                "conversation.message.completed",
                json.dumps(
                    {
                        "id": f"msg_{len(self.delta_chunks)}",
                        "chat_id": chat_id,
                        "session_id": session_id,
                        "role": "assistant",
                        "type": "answer",
                        "content": "".join(full_parts),
                    },
                    ensure_ascii=False,
                ),
                use_crlf=self.use_crlf,
            )
        )
        writer.write(
            self._format_sse(
                "conversation.chat.completed",
                json.dumps(
                    {"id": chat_id, "session_id": session_id, "status": "completed"},
                    ensure_ascii=False,
                ),
                use_crlf=self.use_crlf,
            )
        )
        writer.write(b'event: done\ndata: "[DONE]"\n\n')
        await writer.drain()

    async def _serve_tool_resume_sse(
        self,
        writer: asyncio.StreamWriter,
        body: dict[str, Any],
    ) -> None:
        self.tool_submissions.append(body)
        chat_id = str(body.get("chat_id") or "chat_resumed")
        outputs = body.get("tool_outputs") or []
        summary = ";".join(str(item.get("output", "")) for item in outputs)
        await self._start_sse_headers(writer)

        writer.write(
            self._format_sse(
                "conversation.message.delta",
                json.dumps(
                    {
                        "id": "msg_resumed",
                        "chat_id": chat_id,
                        "role": "assistant",
                        "type": "answer",
                        "content": f"工具执行完毕，结果={summary}",
                    },
                    ensure_ascii=False,
                ),
            )
        )
        writer.write(
            self._format_sse(
                "conversation.chat.completed",
                json.dumps({"id": chat_id, "status": "completed"}, ensure_ascii=False),
            )
        )
        await writer.drain()


class LocalCozeWsServer:
    """基于 websockets.serve 的纯离线 Realtime WebSocket 语音仿真服务器。"""

    def __init__(self, *, access_token: str = "pat_offline_coze_token") -> None:
        self.access_token = access_token
        self.ws_base_url: str = ""
        self._server: Any = None
        self.voice_frames_received: list[bytes] = []
        self.controls_received: list[dict[str, Any]] = []
        self.interrupted_count: int = 0
        self.burst_chunks_per_frame: int = 4
        self.chunk_interval_s: float = 0.02
        self.emit_transcript: bool = True

    async def start(self) -> None:
        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.ws_base_url = f"ws://127.0.0.1:{port}"

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handler(self, websocket: Any) -> None:
        req = getattr(websocket, "request", None)
        headers = req.headers if req is not None else {}
        auth = headers.get("authorization", "")
        if auth != f"Bearer {self.access_token}":
            await websocket.close(code=4401, reason="unauthorized")
            return

        outbound_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        stop_event = asyncio.Event()
        turn_seq = 0

        async def _sender() -> None:
            while not stop_event.is_set():
                try:
                    item = await asyncio.wait_for(outbound_queue.get(), timeout=0.02)
                except TimeoutError:
                    continue
                await asyncio.sleep(self.chunk_interval_s)
                await websocket.send(json.dumps(item, ensure_ascii=False))

        sender_task = asyncio.create_task(_sender())
        try:
            async for raw_msg in websocket:
                if isinstance(raw_msg, bytes):
                    self.voice_frames_received.append(raw_msg)
                    turn_seq += 1
                    if self.emit_transcript:
                        await outbound_queue.put(
                            {
                                "event_type": "response.audio_transcript.delta",
                                "delta": f"语音回复第{turn_seq}轮",
                            }
                        )
                    for seq in range(self.burst_chunks_per_frame):
                        await outbound_queue.put(
                            {
                                "event_type": "response.audio.delta",
                                "seq": seq,
                                "turn": turn_seq,
                                "chunk_b64": base64.b64encode(
                                    f"frame-{turn_seq}-{seq}".encode("ascii")
                                ).decode("ascii"),
                            }
                        )
                elif isinstance(raw_msg, str):
                    ctrl = json.loads(raw_msg)
                    self.controls_received.append(ctrl)
                    ctrl_type = ctrl.get("type") or ctrl.get("event_type")
                    if ctrl_type in {"response.cancel", "interrupt", "abort"}:
                        self.interrupted_count += 1
                        while not outbound_queue.empty():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                outbound_queue.get_nowait()
                        await websocket.send(
                            json.dumps(
                                {
                                    "event_type": "response.interrupted",
                                    "cleared_queue": True,
                                    "interrupted_count": self.interrupted_count,
                                },
                                ensure_ascii=False,
                            )
                        )
                    else:
                        await websocket.send(
                            json.dumps({"event_type": "ack", "echo": ctrl}, ensure_ascii=False)
                        )
        except ConnectionClosed:
            pass
        finally:
            stop_event.set()
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender_task
