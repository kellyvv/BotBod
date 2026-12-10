"""adapters/local-companion 离线测试共用仿真守护进程与数据构造辅助函数。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from botbod_adapter_sdk import (
    ApprovalDecisionInput,
    ApprovalDecisionValue,
    ApprovalSource,
    MediaItem,
    MediaKind,
    TurnContext,
    TurnModality,
)


class FakeCompanionSocketServer:
    """模拟本机伴侣 Unix 域套接字守护进程的轻量离线仿真桩。"""

    def __init__(self, socket_path: Path, *, companion_name: str = "我的本地伴侣") -> None:
        self.socket_path = Path(socket_path)
        self.companion_name = companion_name
        self.connected_to_companion: bool = True
        self.heartbeat_ok: bool = True
        self.respond_stream_heartbeat: bool = True
        self.next_reply_text: str | None = None
        self.next_message_id: str = "msg-daemon-001"
        self.next_send_error: str | None = None
        self.subscribe_error_on_connect: str | None = None
        self.corrupt_next_response: bool = False
        self.custom_next_raw_reply: bytes | None = None
        self.auto_push_chat_event_on_message: bool = False
        self.received_messages: list[dict[str, Any]] = []

        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._subscribers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        if self._server is not None:
            return
        assert len(str(self.socket_path).encode("utf-8")) < 100, "AF_UNIX 路径超长"
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self.socket_path),
            limit=4 * 1024 * 1024,
        )
        os.chmod(self.socket_path, 0o660)

    async def stop(self) -> None:
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                os.chmod(self.socket_path, 0o600)
        await self.disconnect_all()
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            self._server = None
        if self.socket_path.exists():
            with contextlib.suppress(OSError):
                self.socket_path.unlink()

    async def disconnect_all(self) -> None:
        writers = list(self._writers)
        self._writers.clear()
        self._subscribers.clear()
        for writer in writers:
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

    def set_permissions(self, mode: int) -> None:
        if self.socket_path.exists():
            os.chmod(self.socket_path, mode)

    async def push_frame(self, payload: Mapping[str, Any]) -> None:
        raw = (json.dumps(dict(payload), ensure_ascii=False) + "\n").encode("utf-8")
        dead: list[asyncio.StreamWriter] = []
        for writer in list(self._subscribers):
            try:
                writer.write(raw)
                await writer.drain()
            except Exception:  # noqa: BLE001
                dead.append(writer)
        for writer in dead:
            self._subscribers.discard(writer)
            self._writers.discard(writer)

    async def push_error_and_close(self, error_text: str) -> None:
        await self.push_frame({"type": "error", "error": error_text})
        await self.disconnect_all()

    async def _send_line(self, writer: asyncio.StreamWriter, payload: Mapping[str, Any]) -> None:
        raw = (json.dumps(dict(payload), ensure_ascii=False) + "\n").encode("utf-8")
        writer.write(raw)
        await writer.drain()

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        self._writers.add(writer)
        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if self.corrupt_next_response:
                    self.corrupt_next_response = False
                    writer.write(b"{not-valid-json\n")
                    await writer.drain()
                    break

                if self.custom_next_raw_reply is not None:
                    raw_custom = self.custom_next_raw_reply
                    self.custom_next_raw_reply = None
                    req = json.loads(text)
                    self.received_messages.append(req)
                    writer.write(raw_custom)
                    await writer.drain()
                    continue

                req = json.loads(text)
                self.received_messages.append(req)
                op = req.get("op")

                if op == "companion_info":
                    if not self.connected_to_companion:
                        await self._send_line(
                            writer,
                            {"ok": False, "error": "not connected to local companion"},
                        )
                    else:
                        await self._send_line(
                            writer,
                            {"ok": True, "companion_name": self.companion_name},
                        )
                elif op == "heartbeat":
                    if writer in self._subscribers:
                        if self.respond_stream_heartbeat:
                            await self._send_line(writer, {"type": "pong"})
                    else:
                        await self._send_line(writer, {"ok": self.heartbeat_ok})
                elif op == "subscribe_chat":
                    if self.subscribe_error_on_connect:
                        await self._send_line(
                            writer,
                            {"type": "error", "error": self.subscribe_error_on_connect},
                        )
                        break
                    self._subscribers.add(writer)
                    await self._send_line(writer, {"type": "ready"})
                elif "message" in req:
                    if self.next_send_error:
                        err = self.next_send_error
                        self.next_send_error = None
                        await self._send_line(writer, {"ok": False, "error": err})
                        continue
                    if self.auto_push_chat_event_on_message:
                        sess_id = str(req.get("session_id", "default"))
                        sim_reply = self.next_reply_text or "已由本地伴侣守护进程处理完成。"
                        await self._send_line(
                            writer,
                            {
                                "ok": True,
                                "session_id": sess_id,
                                "reply": sim_reply,
                            },
                        )
                        await self.push_frame(
                            {
                                "type": "chat_event",
                                "session_id": sess_id,
                                "text": sim_reply,
                                "final": False,
                            }
                        )
                        continue
                    resp: dict[str, Any] = {
                        "ok": True,
                        "status": 200,
                        "response": {
                            "message_id": self.next_message_id,
                            "session_id": req.get("session_id"),
                        },
                    }
                    if self.next_reply_text is not None:
                        resp["reply"] = self.next_reply_text
                    await self._send_line(writer, resp)
                else:
                    await self._send_line(writer, {"ok": True})
        except Exception:  # noqa: BLE001
            pass
        finally:
            self._subscribers.discard(writer)
            self._writers.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()


def make_turn(
    *,
    turn_id: str = "turn-001",
    node_id: str = "node-esp32-01",
    session_id: str = "sess-001",
    text: str | None = "你好，本地伴侣",
    modality: TurnModality = TurnModality.TEXT,
    media_items: list[MediaItem] | None = None,
) -> TurnContext:
    return TurnContext(
        turn_id=turn_id,
        node_id=node_id,
        bot_id="local-companion",
        session_id=session_id,
        modality=modality,
        text=text,
        media_items=media_items,
    )


def make_image_item(
    raw_bytes: bytes,
    *,
    mime_type: str = "image/png",
    use_data_uri: bool = True,
    override_byte_length: int | None = None,
    override_sha256: str | None = None,
    override_ref_uri: str | None = None,
) -> MediaItem:
    sha = override_sha256 or hashlib.sha256(raw_bytes).hexdigest()
    byte_len = len(raw_bytes) if override_byte_length is None else override_byte_length
    ref_uri = override_ref_uri
    if ref_uri is None and use_data_uri:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        ref_uri = f"data:{mime_type};base64,{b64}"
    return MediaItem(
        kind=MediaKind.IMAGE,
        mime_type=mime_type,
        byte_length=byte_len,
        sha256=sha,
        ref_uri=ref_uri,
    )


def make_approval_decision(
    *,
    approval_id: str = "11111111-1111-4111-8111-111111111111",
    interaction_id: str = "22222222-2222-4222-8222-222222222222",
    decision: ApprovalDecisionValue = ApprovalDecisionValue.APPROVE,
    nonce_token: str = "nonce-" + ("a" * 32),
    source: ApprovalSource = ApprovalSource.PHYSICAL_BUTTON,
) -> ApprovalDecisionInput:
    return ApprovalDecisionInput(
        approval_id=approval_id,
        interaction_id=interaction_id,
        decision=decision,
        nonce_token=nonce_token,
        source=source,
    )
