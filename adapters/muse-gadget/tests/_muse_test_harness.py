"""Meta MUSE 100% 离线本地回环仿真服务端：真实 Noise XX 响应方 + 多连接并发控制/订阅/实时语音流。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import websockets
from botbod_adapter_muse_gadget.noise_xx import NoiseCipherPair, NoiseHandshakeResponder
from botbod_adapter_muse_gadget.wire_codec import (
    DAEMON_SERVICE,
    GADGET_SERVICE,
    ApplicationRequest,
    ApplicationResponse,
    BodyChunk,
    Header,
    NoiseReassembler,
    Reset,
    ServiceFrame,
    decode_request_envelope,
    encode_response_envelope,
    split_to_noise_frames,
)


def frame_control_json(obj: dict[str, Any] | None) -> bytes:
    """按 4 字节小端长度前缀打包控制帧。"""
    if obj is None:
        return b"\x00\x00\x00\x00"
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


@dataclass(slots=True)
class _ServerStreamBuf:
    service: int
    verb: str
    path: str
    headers: list[Header]
    body: bytearray = field(default_factory=bytearray)


@dataclass(eq=False)
class _ConnContext:
    """每条入站 WebSocket 连接独立的 Noise 加密上下文与多路复用流状态。"""

    ws: Any
    meta: dict[str, Any]
    cipher: NoiseCipherPair | None = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sub_stream_id: int = 0
    ctrl_stream_id: int = 0
    voice_stream_id: int = 0
    ctrl_buf: bytearray = field(default_factory=bytearray)
    voice_buf: bytearray = field(default_factory=bytearray)
    req_streams: dict[int, _ServerStreamBuf] = field(default_factory=dict)

    async def send_service_frame(self, frame: ServiceFrame) -> None:
        async with self.send_lock:
            if self.cipher is None:
                return
            env = encode_response_envelope(frame)
            for plain_chunk in split_to_noise_frames(env):
                ct = self.cipher.encrypt_chunk(plain_chunk)
                await self.ws.send(ct)


class LocalMuseNoiseServer:
    """运行在 127.0.0.1 随机端口的多连接离线 Noise XX + Protobuf 仿真服务端。"""

    def __init__(self) -> None:
        self._server: Any = None
        self.port: int = 0
        self.ws_url: str = ""

        self.received_connections: list[dict[str, Any]] = []
        self.received_auth_headers: list[str] = []
        self.received_register_msgs: list[dict[str, Any]] = []
        self.received_control_keepalives: int = 0
        self.received_link_results: list[dict[str, Any]] = []
        self.received_chat_requests: list[dict[str, Any]] = []
        self.received_resets: list[tuple[int, int, str]] = []
        self.received_get_paths: list[str] = []
        self.received_voice_events: list[dict[str, Any]] = []
        self.received_end_calls: list[dict[str, Any]] = []

        self.auto_ack_register: bool = True
        self.reject_register: bool = False
        self.tts_primary_404: bool = False
        self.voice_realtime_status: int = 200
        self.voice_mp3_by_id: dict[str, bytes] = {}
        self.vm_files: dict[str, bytes] = {}
        self.auto_reply_fn: Any = None

        self._conns: set[_ConnContext] = set()
        self._sub_conn: _ConnContext | None = None
        self._ctrl_conn: _ConnContext | None = None
        self._voice_conn: _ConnContext | None = None
        self._seq: int = 1

        self.connected_event = asyncio.Event()
        self.register_received_event = asyncio.Event()
        self.link_result_event = asyncio.Event()
        self.keepalive_event = asyncio.Event()
        self.reset_event = asyncio.Event()
        self.voice_stream_opened_event = asyncio.Event()
        self.voice_audio_received_event = asyncio.Event()
        self.end_call_received_event = asyncio.Event()

    async def start(self) -> None:
        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        sock = next(iter(self._server.sockets))
        self.port = int(sock.getsockname()[1])
        self.ws_url = f"ws://127.0.0.1:{self.port}/v1/noise"

    async def stop(self) -> None:
        for conn in list(self._conns):
            with contextlib.suppress(Exception):
                await conn.ws.close()
        self._conns.clear()
        self._sub_conn = None
        self._ctrl_conn = None
        self._voice_conn = None
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def push_subscribe_event(
        self,
        event_name: str,
        payload: dict[str, Any],
        *,
        seq: int | None = None,
    ) -> None:
        conn = self._sub_conn
        if conn is None or conn.sub_stream_id == 0:
            return
        use_seq = self._seq if seq is None else seq
        if seq is None:
            self._seq += 1
        line = (
            json.dumps(
                {"type": "event", "seq": use_seq, "event": event_name, "payload": payload},
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")
        await conn.send_service_frame(
            ServiceFrame(conn.sub_stream_id, BodyChunk(line, end=False))
        )

    async def push_control_message(self, payload: dict[str, Any] | None) -> None:
        conn = self._ctrl_conn
        if conn is None or conn.ctrl_stream_id == 0:
            return
        framed = frame_control_json(payload)
        await conn.send_service_frame(
            ServiceFrame(conn.ctrl_stream_id, BodyChunk(framed, end=False))
        )

    async def push_control_raw(self, raw_bytes: bytes) -> None:
        conn = self._ctrl_conn
        if conn is None or conn.ctrl_stream_id == 0:
            return
        await conn.send_service_frame(
            ServiceFrame(conn.ctrl_stream_id, BodyChunk(raw_bytes, end=False))
        )

    async def push_voice_event(self, payload: dict[str, Any]) -> None:
        """向当前活跃的 `/voice/realtime` 实时语音流下发一行 NDJSON 事件。"""
        conn = self._voice_conn
        if conn is None or conn.voice_stream_id == 0:
            return
        line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        await conn.send_service_frame(
            ServiceFrame(conn.voice_stream_id, BodyChunk(line, end=False))
        )

    async def force_drop_voice_connection(self) -> None:
        """主动强制断开当前第二条实时语音 WebSocket 连接以测试异常恢复与 /voice/end-call。"""
        conn = self._voice_conn
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.ws.close(code=1011, reason="simulated_drop")

    async def _handler(self, ws: Any) -> None:
        req = getattr(ws, "request", None)
        req_path = str(getattr(req, "path", "") or "")
        parsed = urlsplit(req_path)
        query_map = {k: v[0] for k, v in parse_qs(parsed.query).items() if v}
        req_headers = getattr(req, "headers", None)
        auth = req_headers.get("Authorization") if req_headers is not None else None
        if auth:
            self.received_auth_headers.append(auth)

        conn_meta: dict[str, Any] = {
            "raw_path": req_path,
            "path": parsed.path,
            "query": query_map,
            "app_id": query_map.get("app_id"),
            "vm_id": query_map.get("vm_id"),
            "auth": auth,
            "opened_paths": [],
            "control_methods": [],
        }
        self.received_connections.append(conn_meta)
        conn = _ConnContext(ws=ws, meta=conn_meta)
        self._conns.add(conn)

        responder = NoiseHandshakeResponder()
        reasm = NoiseReassembler()
        try:
            raw_m1 = await ws.recv()
            assert isinstance(raw_m1, (bytes, bytearray))
            m2 = responder.read_message_1_and_write_message_2(bytes(raw_m1))
            await ws.send(m2)
            raw_m3 = await ws.recv()
            assert isinstance(raw_m3, (bytes, bytearray))
            conn.cipher = responder.read_message_3(bytes(raw_m3))
            self.connected_event.set()

            async for msg in ws:
                if not isinstance(msg, (bytes, bytearray)):
                    break
                plain = conn.cipher.decrypt_chunk(bytes(msg))
                assembled = reasm.add(plain)
                if assembled is None:
                    continue
                service, frame = decode_request_envelope(assembled)
                await self._handle_client_frame(conn, service, frame)
        except Exception:  # noqa: BLE001
            pass
        finally:
            if conn.cipher is not None:
                conn.cipher.destroy()
                conn.cipher = None
            self._conns.discard(conn)
            if self._sub_conn is conn:
                self._sub_conn = None
            if self._ctrl_conn is conn:
                self._ctrl_conn = None
            if self._voice_conn is conn:
                self._voice_conn = None

    async def _handle_client_frame(
        self, conn: _ConnContext, service: int, frame: ServiceFrame
    ) -> None:
        val = frame.value
        if isinstance(val, Reset):
            self.received_resets.append((frame.stream_id, val.code, val.reason))
            self.reset_event.set()
            conn.req_streams.pop(frame.stream_id, None)
            return

        if isinstance(val, ApplicationRequest):
            conn.meta["opened_paths"].append((service, val.verb, val.path))

            if val.path == "/chat/subscribe" and service == DAEMON_SERVICE:
                conn.sub_stream_id = frame.stream_id
                self._sub_conn = conn
                await conn.send_service_frame(
                    ServiceFrame(
                        frame.stream_id,
                        ApplicationResponse(
                            200, [Header("content-type", "application/x-ndjson")], b"", end=False
                        ),
                    )
                )
                return

            if val.path == "/api/gadget/control" and service == GADGET_SERVICE:
                conn.ctrl_stream_id = frame.stream_id
                self._ctrl_conn = conn
                await conn.send_service_frame(
                    ServiceFrame(frame.stream_id, ApplicationResponse(200, [], b"", end=False))
                )
                if val.body:
                    await self._feed_control_bytes(conn, val.body)
                return

            if (
                val.verb == "POST"
                and val.path.startswith("/voice/realtime")
                and service == DAEMON_SERVICE
            ):
                conn.voice_stream_id = frame.stream_id
                self._voice_conn = conn
                status = self.voice_realtime_status
                await conn.send_service_frame(
                    ServiceFrame(
                        frame.stream_id,
                        ApplicationResponse(
                            status,
                            [Header("content-type", "application/x-ndjson")],
                            b"",
                            end=(status >= 400),
                        ),
                    )
                )
                self.voice_stream_opened_event.set()
                if val.body:
                    self._feed_voice_bytes(conn, val.body)
                return

            buf = _ServerStreamBuf(
                service=service,
                verb=val.verb,
                path=val.path,
                headers=val.headers,
                body=bytearray(val.body),
            )
            if val.end:
                await self._complete_request(conn, frame.stream_id, buf)
            else:
                conn.req_streams[frame.stream_id] = buf
            return

        if isinstance(val, BodyChunk):
            if conn.ctrl_stream_id != 0 and frame.stream_id == conn.ctrl_stream_id:
                await self._feed_control_bytes(conn, val.data)
                return
            if conn.voice_stream_id != 0 and frame.stream_id == conn.voice_stream_id:
                if val.data:
                    self._feed_voice_bytes(conn, val.data)
                return
            buf = conn.req_streams.get(frame.stream_id)
            if buf is None:
                return
            buf.body.extend(val.data)
            if val.end:
                conn.req_streams.pop(frame.stream_id, None)
                await self._complete_request(conn, frame.stream_id, buf)

    def _feed_voice_bytes(self, conn: _ConnContext, data: bytes) -> None:
        conn.voice_buf.extend(data)
        while True:
            idx = conn.voice_buf.find(b"\n")
            if idx == -1:
                break
            raw_line = bytes(conn.voice_buf[:idx]).strip()
            del conn.voice_buf[: idx + 1]
            if not raw_line:
                continue
            with contextlib.suppress(Exception):
                obj = json.loads(raw_line.decode("utf-8"))
                if isinstance(obj, dict):
                    self.received_voice_events.append(obj)
                    if obj.get("type") == "input_audio_buffer.append":
                        self.voice_audio_received_event.set()

    async def _feed_control_bytes(self, conn: _ConnContext, data: bytes) -> None:
        conn.ctrl_buf.extend(data)
        while len(conn.ctrl_buf) >= 4:
            length = struct.unpack_from("<I", conn.ctrl_buf, 0)[0]
            if len(conn.ctrl_buf) < 4 + length:
                break
            raw = bytes(conn.ctrl_buf[4 : 4 + length])
            del conn.ctrl_buf[: 4 + length]
            if not raw:
                self.received_control_keepalives += 1
                self.keepalive_event.set()
                continue
            msg = json.loads(raw.decode("utf-8"))
            method = msg.get("method")
            if method:
                conn.meta["control_methods"].append(method)
            if method == "link.register":
                self.received_register_msgs.append(msg)
                self.register_received_event.set()
                if self.auto_ack_register:
                    ack = (
                        {"id": msg["id"], "ok": False, "error": "rejected"}
                        if self.reject_register
                        else {"id": msg["id"], "ok": True}
                    )
                    await self.push_control_message(ack)
            elif method == "link.result":
                self.received_link_results.append(msg)
                self.link_result_event.set()

    async def _complete_request(
        self, conn: _ConnContext, stream_id: int, buf: _ServerStreamBuf
    ) -> None:
        if buf.verb == "POST" and buf.path == "/voice/end-call":
            req_json = json.loads(buf.body.decode("utf-8")) if buf.body else {}
            self.received_end_calls.append(req_json)
            self.end_call_received_event.set()
            ack_bytes = json.dumps({"ok": True}).encode("utf-8")
            await conn.send_service_frame(
                ServiceFrame(
                    stream_id,
                    ApplicationResponse(
                        200, [Header("content-type", "application/json")], ack_bytes, end=True
                    ),
                )
            )
            return

        if buf.verb == "POST" and buf.path == "/chat/stream":
            req_json = json.loads(buf.body.decode("utf-8"))
            self.received_chat_requests.append(req_json)
            user_msg_id = f"u-{len(self.received_chat_requests)}"
            ack_bytes = json.dumps({"result": {"message_id": user_msg_id}}).encode("utf-8")
            await conn.send_service_frame(
                ServiceFrame(
                    stream_id,
                    ApplicationResponse(
                        200, [Header("content-type", "application/json")], ack_bytes, end=True
                    ),
                )
            )
            if self.auto_reply_fn is not None:
                asyncio.create_task(self.auto_reply_fn(req_json, user_msg_id, self))
            return

        if buf.verb == "GET":
            self.received_get_paths.append(buf.path)
            if buf.path.startswith("/api/voice/tts-stream?message_id="):
                msg_id = buf.path.split("message_id=", 1)[1]
                if self.tts_primary_404 or msg_id not in self.voice_mp3_by_id:
                    await conn.send_service_frame(
                        ServiceFrame(stream_id, ApplicationResponse(404, [], b"", end=True))
                    )
                else:
                    await conn.send_service_frame(
                        ServiceFrame(
                            stream_id,
                            ApplicationResponse(
                                200,
                                [Header("content-type", "audio/mpeg")],
                                self.voice_mp3_by_id[msg_id],
                                end=True,
                            ),
                        )
                    )
                return

            if buf.path.startswith("/voice/tts-stream?message_id="):
                msg_id = buf.path.split("message_id=", 1)[1]
                mp3 = self.voice_mp3_by_id.get(msg_id)
                if mp3 is None:
                    await conn.send_service_frame(
                        ServiceFrame(stream_id, ApplicationResponse(404, [], b"", end=True))
                    )
                else:
                    await conn.send_service_frame(
                        ServiceFrame(
                            stream_id,
                            ApplicationResponse(
                                200, [Header("content-type", "audio/mpeg")], mp3, end=True
                            ),
                        )
                    )
                return

            if buf.path.startswith("/fs/raw/"):
                rel = buf.path[len("/fs/raw/") :]
                blob = self.vm_files.get(rel)
                if blob is None:
                    await conn.send_service_frame(
                        ServiceFrame(stream_id, ApplicationResponse(404, [], b"", end=True))
                    )
                else:
                    await conn.send_service_frame(
                        ServiceFrame(
                            stream_id,
                            ApplicationResponse(
                                200,
                                [Header("content-type", "application/octet-stream")],
                                blob,
                                end=True,
                            ),
                        )
                    )
                return

            if buf.path.startswith("/chat/history"):
                body = json.dumps({"ok": True, "result": {"chat_events": []}}).encode("utf-8")
                await conn.send_service_frame(
                    ServiceFrame(stream_id, ApplicationResponse(200, [], body, end=True))
                )
                return

        await conn.send_service_frame(
            ServiceFrame(stream_id, ApplicationResponse(404, [], b"not found", end=True))
        )


def make_mock_account_http_client(
    *,
    valid_access_tokens: set[str],
    valid_refresh_tokens: dict[str, tuple[str, str]],
    vm_list: list[dict[str, Any]] | None = None,
    calls_log: list[tuple[str, str, dict[str, Any]]] | None = None,
) -> httpx.AsyncClient:
    """构造 100% 离线的 httpx.MockTransport 模拟账号控制面。"""
    default_vms = vm_list if vm_list is not None else [
        {
            "vm_id": "vm-test-001",
            "vm_auth_token": "vm_tok_offline_001",
            "vm_ws_url": "wss://127.0.0.1/v1/noise",
            "vm_state": "RUNNING",
            "default": True,
        }
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        auth = request.headers.get("Authorization", "")
        body_json: dict[str, Any] = {}
        if request.content:
            with contextlib.suppress(Exception):
                body_json = json.loads(request.content.decode("utf-8"))
        if calls_log is not None:
            calls_log.append((request.method, path, {"auth": auth, "body": body_json}))

        if request.method == "GET" and path.endswith("/fetch_vms"):
            token = auth.removeprefix("Bearer ").strip()
            if token not in valid_access_tokens:
                return httpx.Response(401, json={"error": "unauthorized"})
            return httpx.Response(200, json={"vm_list": default_vms})

        if request.method == "POST" and path.endswith("/device_token/refresh"):
            if not auth.startswith("Bearer hatch_refresh:"):
                return httpx.Response(401, json={"error": "bad_refresh_header"})
            raw_ref = auth.removeprefix("Bearer hatch_refresh:").strip()
            if raw_ref not in valid_refresh_tokens:
                return httpx.Response(401, json={"error": "pairing_rejected"})
            next_acc, next_ref = valid_refresh_tokens.pop(raw_ref)
            valid_access_tokens.add(next_acc)
            return httpx.Response(
                200,
                json={
                    "payload": {
                        "access_token": next_acc,
                        "refresh_token": f"hatch_refresh:{next_ref}",
                    }
                },
            )

        return httpx.Response(404, json={"error": "not_found"})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))
