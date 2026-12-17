"""BotBod 品牌中立通用北向边缘反向桥接网关注册表（WS /ws/edge/v1/{bot_id}）。

用于支持“云端常驻中枢 + 远端边缘主机（如用户本机 macOS、云端 Mac、树莓派等）”部署形态：
- 边缘主机无需公网 IP 或开放任何入站端口，主动经加密 WSS 与高熵 Bearer 令牌反向出站连向中枢；
- 中枢与边缘之间透传单行 UTF-8 JSON 文本帧，不解析厂商业务字段；
- 严格采用 SHA-256 摘要与常数时间比对校验令牌，拒绝通过 URL 查询参数传递令牌，
  日志与状态快照严禁暴露令牌原文；
- 同一 bot_id 强制单活：新连接鉴权通过后平滑关闭旧连接（4001），令牌轮转关闭旧连接（4003）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(f, RedactingLogFilter) for f in logger.filters):
    logger.addFilter(RedactingLogFilter())

EDGE_BRIDGE_SUBPROTOCOL = "botbod-edge.v1"
EDGE_MIN_TOKEN_LENGTH = 32
EDGE_MAX_FRAME_BYTES = 4 * 1024 * 1024  # 4 MiB 单帧上限
_BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
_SAFE_HEADER_RE = re.compile(r"[^A-Za-z0-9._:@/-]+")

EdgeMessageCallback = Callable[[str], Awaitable[None]]
EdgeStateCallback = Callable[[bool, dict[str, Any]], Awaitable[None]]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def _token_fingerprint(token_digest: bytes) -> str:
    return token_digest.hex()[:12]


def _sanitize_header_value(raw: str | None, *, max_len: int = 64, default: str = "") -> str:
    cleaned = _SAFE_HEADER_RE.sub("-", (raw or "").strip()).strip("-")
    if not cleaned:
        return default
    return cleaned[:max_len]


def _extract_bearer_token(auth_header: str | None) -> str | None:
    raw = (auth_header or "").strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


@dataclass
class _EdgeChannelSlot:
    """单个 bot_id 对应的边缘反向通道槽位。"""

    bot_id: str
    token_digest: bytes
    on_message: EdgeMessageCallback
    on_state_change: EdgeStateCallback | None = None
    websocket: WebSocket | None = None
    connected_at_ms: int | None = None
    peer_info: dict[str, Any] | None = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class EdgeBridgeRegistry:
    """线程/协程安全的通用北向边缘反向 WebSocket 通道注册表。"""

    def __init__(self, *, ledger: Any | None = None) -> None:
        self._ledger = ledger
        self._lock = threading.RLock()
        self._slots: dict[str, _EdgeChannelSlot] = {}

    def _audit(
        self,
        *,
        command: str,
        bot_id: str,
        final: str,
        reason: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self._ledger is None:
            return
        params: dict[str, Any] = {"bot_id": bot_id}
        if extra:
            params.update(extra)
        with contextlib.suppress(Exception):
            self._ledger.append(
                command=command,
                params=params,
                layer1="allow" if final == "allow" else "block",
                layer2="allow" if final == "allow" else "block",
                final=final,
                reason=reason,
            )

    @staticmethod
    def _schedule_close(ws: WebSocket, *, code: int, reason: str) -> None:
        async def _close() -> None:
            with contextlib.suppress(Exception):
                await ws.close(code=code, reason=reason)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_close())
        except RuntimeError:
            pass

    def register_channel(
        self,
        bot_id: str,
        *,
        token: str,
        on_message: EdgeMessageCallback,
        on_state_change: EdgeStateCallback | None = None,
    ) -> None:
        """注册或刷新指定 bot_id 的边缘反向通道；若令牌发生轮转则平滑踢掉旧连接。"""
        clean_id = (bot_id or "").strip()
        if not _BOT_ID_RE.match(clean_id):
            raise ValueError(f"非法边缘通道 bot_id: {clean_id!r}")
        if not isinstance(token, str) or len(token.strip()) < EDGE_MIN_TOKEN_LENGTH:
            raise ValueError(f"边缘通道鉴权令牌长度不得少于 {EDGE_MIN_TOKEN_LENGTH} 个字符")
        digest = _hash_token(token.strip())
        stale_ws: WebSocket | None = None
        with self._lock:
            existing = self._slots.get(clean_id)
            if existing is None:
                self._slots[clean_id] = _EdgeChannelSlot(
                    bot_id=clean_id,
                    token_digest=digest,
                    on_message=on_message,
                    on_state_change=on_state_change,
                )
            else:
                rotated = not hmac.compare_digest(existing.token_digest, digest)
                existing.token_digest = digest
                existing.on_message = on_message
                existing.on_state_change = on_state_change
                if rotated and existing.websocket is not None:
                    stale_ws = existing.websocket
                    existing.websocket = None
                    existing.connected_at_ms = None
                    existing.peer_info = None
        if stale_ws is not None:
            self._audit(
                command="edge_bridge.token_rotated",
                bot_id=clean_id,
                final="allow",
                reason="边缘通道令牌已轮转，已断开旧连接",
            )
            self._schedule_close(stale_ws, code=4003, reason="token_rotated")

    async def unregister_channel(self, bot_id: str) -> None:
        """注销指定 bot_id 的边缘反向通道并关闭当前活跃连接。"""
        clean_id = (bot_id or "").strip()
        ws: WebSocket | None = None
        with self._lock:
            slot = self._slots.pop(clean_id, None)
            if slot is not None:
                ws = slot.websocket
                slot.websocket = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close(code=1001, reason="channel_unregistered")

    def verify_token(self, bot_id: str, presented_token: str | None) -> bool:
        """常数时间比对指定 bot_id 的边缘 Bearer 令牌。"""
        clean_id = (bot_id or "").strip()
        if not presented_token:
            return False
        with self._lock:
            slot = self._slots.get(clean_id)
            expected = slot.token_digest if slot is not None else None
        if expected is None:
            return False
        presented_digest = _hash_token(presented_token.strip())
        return hmac.compare_digest(expected, presented_digest)

    def is_registered(self, bot_id: str) -> bool:
        with self._lock:
            return (bot_id or "").strip() in self._slots

    def is_connected(self, bot_id: str) -> bool:
        with self._lock:
            slot = self._slots.get((bot_id or "").strip())
            return slot is not None and slot.websocket is not None

    def get_peer_info(self, bot_id: str) -> dict[str, Any] | None:
        """返回指定边缘通道当前活跃对端的脱敏元信息（不含令牌或敏感请求头）。"""
        with self._lock:
            slot = self._slots.get((bot_id or "").strip())
            if slot is None or slot.websocket is None or slot.peer_info is None:
                return None
            return dict(slot.peer_info)

    async def send_text(self, bot_id: str, payload: str) -> None:
        """向指定 bot_id 当前连接的边缘代理发送单帧 UTF-8 JSON 文本。"""
        clean_id = (bot_id or "").strip()
        encoded_len = len(payload.encode("utf-8"))
        if encoded_len > EDGE_MAX_FRAME_BYTES:
            raise ValueError(f"边缘下行帧超过上限（{encoded_len} > {EDGE_MAX_FRAME_BYTES} 字节）")
        with self._lock:
            slot = self._slots.get(clean_id)
            ws = slot.websocket if slot is not None else None
            send_lock = slot.send_lock if slot is not None else None
        if ws is None or send_lock is None:
            raise ConnectionError(f"边缘通道 {clean_id} 当前未连接")
        async with send_lock:
            try:
                await ws.send_text(payload)
            except Exception as exc:  # noqa: BLE001
                raise ConnectionError(f"边缘通道 {clean_id} 发送失败: {exc}") from exc

    async def handle_websocket(self, bot_id: str, websocket: WebSocket) -> None:
        """处理 FastAPI /ws/edge/v1/{bot_id} 边缘代理反向 WebSocket 完整生命周期。"""
        clean_id = (bot_id or "").strip()
        if not _BOT_ID_RE.match(clean_id):
            await websocket.close(code=1008, reason="invalid_bot_id")
            return

        # 严禁通过 URL 查询参数传递令牌，防止反向代理或网关访问日志泄露凭据
        if any(
            k.lower() in {"token", "access_token", "auth", "authorization", "api_key"}
            for k in websocket.query_params.keys()
        ):
            self._audit(
                command="edge_bridge.connect",
                bot_id=clean_id,
                final="block",
                reason="拒绝通过查询参数传递边缘鉴权令牌",
            )
            await websocket.close(code=1008, reason="query_token_forbidden")
            return

        presented = _extract_bearer_token(websocket.headers.get("authorization"))
        if not self.verify_token(clean_id, presented):
            self._audit(
                command="edge_bridge.connect",
                bot_id=clean_id,
                final="block",
                reason="边缘通道未注册或 Bearer 令牌校验失败",
                extra={"token_present": bool(presented)},
            )
            await websocket.close(code=1008, reason="unauthorized")
            return

        requested_protos = [
            p.strip()
            for p in (websocket.headers.get("sec-websocket-protocol") or "").split(",")
            if p.strip()
        ]
        chosen_proto = (
            EDGE_BRIDGE_SUBPROTOCOL if EDGE_BRIDGE_SUBPROTOCOL in requested_protos else None
        )
        await websocket.accept(subprotocol=chosen_proto)

        now_ms = _now_ms()
        client_host = websocket.client.host if websocket.client is not None else ""
        peer_info: dict[str, Any] = {
            "connected": True,
            "connected_at_ms": now_ms,
            "edge_id": _sanitize_header_value(
                websocket.headers.get("x-botbod-edge-id"), default="edge"
            ),
            "client_version": _sanitize_header_value(
                websocket.headers.get("x-botbod-edge-version"), default="unknown"
            ),
            "platform": _sanitize_header_value(
                websocket.headers.get("x-botbod-edge-platform"), default="unknown"
            ),
            "remote_hint": _sanitize_header_value(client_host, default="unknown"),
            "token_fingerprint": _token_fingerprint(_hash_token(presented or "")),
        }

        replaced_ws: WebSocket | None = None
        state_cb: EdgeStateCallback | None = None
        with self._lock:
            slot = self._slots.get(clean_id)
            if slot is None:
                await websocket.close(code=1008, reason="unregistered")
                return
            replaced_ws = slot.websocket
            slot.websocket = websocket
            slot.connected_at_ms = now_ms
            slot.peer_info = peer_info
            state_cb = slot.on_state_change

        if replaced_ws is not None and replaced_ws is not websocket:
            with contextlib.suppress(Exception):
                await replaced_ws.close(code=4001, reason="replaced")

        self._audit(
            command="edge_bridge.connect",
            bot_id=clean_id,
            final="allow",
            reason="边缘反向通道鉴权建连成功",
            extra={
                "edge_id": peer_info["edge_id"],
                "platform": peer_info["platform"],
                "token_fingerprint": peer_info["token_fingerprint"],
            },
        )
        if state_cb is not None:
            with contextlib.suppress(Exception):
                await state_cb(True, dict(peer_info))

        try:
            while True:
                raw_text = await websocket.receive_text()
                if len(raw_text.encode("utf-8")) > EDGE_MAX_FRAME_BYTES:
                    await websocket.close(code=1009, reason="message_too_large")
                    break
                stripped = raw_text.strip()
                if not stripped:
                    continue
                # 拦截协议级心跳，不打扰上层适配器
                if '"edge_ping"' in stripped:
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict) and parsed.get("type") == "edge_ping":
                            pong = json.dumps(
                                {"type": "edge_pong", "ts_ms": _now_ms()},
                                separators=(",", ":"),
                            )
                            await self.send_text(clean_id, pong)
                            continue
                    except ValueError:
                        pass
                with self._lock:
                    cur_slot = self._slots.get(clean_id)
                    if cur_slot is None or cur_slot.websocket is not websocket:
                        break
                    msg_cb = cur_slot.on_message
                with contextlib.suppress(Exception):
                    await msg_cb(stripped)
        except WebSocketDisconnect:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.debug("边缘通道 %s 接收异常: %s", clean_id, exc)
        finally:
            should_notify = False
            with self._lock:
                cur_slot = self._slots.get(clean_id)
                if cur_slot is not None and cur_slot.websocket is websocket:
                    cur_slot.websocket = None
                    cur_slot.connected_at_ms = None
                    cur_slot.peer_info = None
                    state_cb = cur_slot.on_state_change
                    should_notify = True
            if should_notify:
                self._audit(
                    command="edge_bridge.disconnect",
                    bot_id=clean_id,
                    final="allow",
                    reason="边缘反向通道已断开",
                    extra={"edge_id": peer_info["edge_id"]},
                )
                if state_cb is not None:
                    with contextlib.suppress(Exception):
                        await state_cb(
                            False,
                            {"connected": False, "edge_id": peer_info["edge_id"]},
                        )

    async def close_all(self) -> None:
        """关闭所有已注册的边缘反向连接（中枢停机时调用）。"""
        with self._lock:
            sockets = [s.websocket for s in self._slots.values() if s.websocket is not None]
            for s in self._slots.values():
                s.websocket = None
                s.connected_at_ms = None
                s.peer_info = None
        for ws in sockets:
            with contextlib.suppress(Exception):
                await ws.close(code=1001, reason="hub_shutdown")


__all__ = [
    "EDGE_BRIDGE_SUBPROTOCOL",
    "EDGE_MAX_FRAME_BYTES",
    "EDGE_MIN_TOKEN_LENGTH",
    "EdgeBridgeRegistry",
]
