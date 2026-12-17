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
_CLOSE_TIMEOUT_S = 3.0
_BG_TASKS: set[asyncio.Task[Any]] = set()
_BG_TASKS_LOCK = threading.Lock()


def _track_bg_task(task: asyncio.Task[Any]) -> None:
    """保持后台关闭/通知任务的强引用直至结束，防止被垃圾回收提前取消。"""
    with _BG_TASKS_LOCK:
        _BG_TASKS.add(task)

    def _done(finished: asyncio.Task[Any]) -> None:
        with _BG_TASKS_LOCK:
            _BG_TASKS.discard(finished)

    task.add_done_callback(_done)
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
    generation: int = 0
    owner: Any | None = None
    loop: asyncio.AbstractEventLoop | None = None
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
    def _schedule_coro(
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        async def _runner() -> None:
            with contextlib.suppress(Exception):
                await coro_factory()

        def _spawn(target_loop: asyncio.AbstractEventLoop) -> None:
            with contextlib.suppress(RuntimeError):
                _track_bg_task(target_loop.create_task(_runner()))

        try:
            running = asyncio.get_running_loop()
            if loop is None or loop is running:
                _spawn(running)
                return
        except RuntimeError:
            pass

        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_spawn, loop)

    @classmethod
    def _schedule_close(
        cls,
        ws: WebSocket,
        *,
        code: int,
        reason: str,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        cls._schedule_coro(
            lambda: asyncio.wait_for(ws.close(code=code, reason=reason), timeout=_CLOSE_TIMEOUT_S),
            loop=loop,
        )

    @classmethod
    def _schedule_state_change(
        cls,
        cb: EdgeStateCallback | None,
        connected: bool,
        info: dict[str, Any],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        if cb is None:
            return
        payload = dict(info)
        cls._schedule_coro(lambda: cb(connected, payload), loop=loop)

    def register_channel(
        self,
        bot_id: str,
        *,
        token: str,
        on_message: EdgeMessageCallback,
        on_state_change: EdgeStateCallback | None = None,
        owner: Any | None = None,
    ) -> None:
        """注册或刷新指定 bot_id 的边缘反向通道；若令牌发生轮转则平滑踢掉旧连接并通知旧代次断连。"""
        clean_id = (bot_id or "").strip()
        if not _BOT_ID_RE.match(clean_id):
            raise ValueError(f"非法边缘通道 bot_id: {clean_id!r}")
        if not isinstance(token, str) or len(token.strip()) < EDGE_MIN_TOKEN_LENGTH:
            raise ValueError(f"边缘通道鉴权令牌长度不得少于 {EDGE_MIN_TOKEN_LENGTH} 个字符")
        digest = _hash_token(token.strip())
        try:
            cur_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        stale_ws: WebSocket | None = None
        stale_cb: EdgeStateCallback | None = None
        stale_loop: asyncio.AbstractEventLoop | None = None
        stale_info: dict[str, Any] = {}
        with self._lock:
            existing = self._slots.get(clean_id)
            if existing is None:
                self._slots[clean_id] = _EdgeChannelSlot(
                    bot_id=clean_id,
                    token_digest=digest,
                    on_message=on_message,
                    on_state_change=on_state_change,
                    owner=owner,
                    loop=cur_loop,
                )
            else:
                rotated = not hmac.compare_digest(existing.token_digest, digest)
                prev_cb = existing.on_state_change
                prev_loop = existing.loop
                existing.token_digest = digest
                existing.on_message = on_message
                existing.on_state_change = on_state_change
                # 无条件刷新属主（含重置为 None），避免旧属主误注销新调用方槽位
                existing.owner = owner
                if cur_loop is not None:
                    existing.loop = cur_loop
                if rotated and existing.websocket is not None:
                    stale_ws = existing.websocket
                    stale_cb = prev_cb
                    stale_loop = prev_loop or existing.loop
                    prev_peer = dict(existing.peer_info or {})
                    stale_info = {
                        "connected": False,
                        "reason": "token_rotated",
                        "edge_id": prev_peer.get("edge_id", "edge"),
                        "generation": existing.generation,
                    }
                    existing.generation += 1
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
            self._schedule_state_change(stale_cb, False, stale_info, loop=stale_loop)
            self._schedule_close(stale_ws, code=4003, reason="token_rotated", loop=stale_loop)

    def rotate_close_if_token_changed(self, bot_id: str, new_token: str) -> bool:
        """热重载卸载旧适配器前检测令牌变更：若已轮转则以 4003 主动关闭旧连接，避免误发 1001。"""
        clean_id = (bot_id or "").strip()
        clean_tok = (new_token or "").strip()
        if not clean_id or len(clean_tok) < EDGE_MIN_TOKEN_LENGTH:
            return False
        new_digest = _hash_token(clean_tok)
        stale_ws: WebSocket | None = None
        stale_cb: EdgeStateCallback | None = None
        stale_loop: asyncio.AbstractEventLoop | None = None
        stale_info: dict[str, Any] = {}
        with self._lock:
            slot = self._slots.get(clean_id)
            if slot is None or hmac.compare_digest(slot.token_digest, new_digest):
                return False
            slot.token_digest = new_digest
            if slot.websocket is not None:
                stale_ws = slot.websocket
                stale_cb = slot.on_state_change
                stale_loop = slot.loop
                prev_peer = dict(slot.peer_info or {})
                stale_info = {
                    "connected": False,
                    "reason": "token_rotated",
                    "edge_id": prev_peer.get("edge_id", "edge"),
                    "generation": slot.generation,
                }
                slot.generation += 1
                slot.websocket = None
                slot.connected_at_ms = None
                slot.peer_info = None
        if stale_ws is not None:
            self._audit(
                command="edge_bridge.token_rotated",
                bot_id=clean_id,
                final="allow",
                reason="边缘通道令牌已轮转，已断开旧连接",
            )
            self._schedule_state_change(stale_cb, False, stale_info, loop=stale_loop)
            self._schedule_close(stale_ws, code=4003, reason="token_rotated", loop=stale_loop)
            return True
        return False

    async def unregister_channel(self, bot_id: str, *, owner: Any | None = None) -> None:
        """注销指定 bot_id 的边缘反向通道并关闭当前活跃连接；传入 owner 时仅允许属主注销。"""
        clean_id = (bot_id or "").strip()
        ws: WebSocket | None = None
        state_cb: EdgeStateCallback | None = None
        slot_loop: asyncio.AbstractEventLoop | None = None
        info: dict[str, Any] = {}
        with self._lock:
            slot = self._slots.get(clean_id)
            if slot is None:
                return
            if owner is not None and slot.owner is not owner:
                return
            self._slots.pop(clean_id, None)
            ws = slot.websocket
            state_cb = slot.on_state_change
            slot_loop = slot.loop
            prev_peer = dict(slot.peer_info or {})
            info = {
                "connected": False,
                "reason": "channel_unregistered",
                "edge_id": prev_peer.get("edge_id", "edge"),
                "generation": slot.generation,
            }
            slot.generation += 1
            slot.websocket = None
        if ws is not None:
            running_loop = asyncio.get_running_loop()
            if (
                slot_loop is not None
                and slot_loop is not running_loop
                and not slot_loop.is_closed()
            ):
                self._schedule_state_change(state_cb, False, info, loop=slot_loop)
                self._schedule_close(
                    ws, code=1001, reason="channel_unregistered", loop=slot_loop
                )
            else:
                if state_cb is not None:
                    with contextlib.suppress(Exception):
                        await state_cb(False, info)
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        ws.close(code=1001, reason="channel_unregistered"),
                        timeout=_CLOSE_TIMEOUT_S,
                    )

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

        presented_digest = _hash_token((presented or "").strip())
        now_ms = _now_ms()
        running_loop = asyncio.get_running_loop()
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
            "token_fingerprint": _token_fingerprint(presented_digest),
        }

        reject_code: int | None = None
        reject_reason = ""
        replaced_ws: WebSocket | None = None
        replaced_cb: EdgeStateCallback | None = None
        replaced_info: dict[str, Any] = {}
        state_cb: EdgeStateCallback | None = None
        conn_gen = 0
        with self._lock:
            slot = self._slots.get(clean_id)
            if slot is None:
                reject_code = 1008
                reject_reason = "unregistered"
            elif not hmac.compare_digest(slot.token_digest, presented_digest):
                # accept() 期间发生令牌轮转：在锁内二次核验并拒绝绑定，锁外关闭
                reject_code = 4003
                reject_reason = "token_rotated"
            else:
                if slot.websocket is not None and slot.websocket is not websocket:
                    replaced_ws = slot.websocket
                    replaced_cb = slot.on_state_change
                    prev_peer = dict(slot.peer_info or {})
                    replaced_info = {
                        "connected": False,
                        "reason": "replaced",
                        "edge_id": prev_peer.get("edge_id", "edge"),
                        "generation": slot.generation,
                    }
                slot.generation += 1
                conn_gen = slot.generation
                peer_info["generation"] = conn_gen
                slot.websocket = websocket
                slot.connected_at_ms = now_ms
                slot.peer_info = peer_info
                slot.loop = running_loop
                state_cb = slot.on_state_change

        if reject_code is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    websocket.close(code=reject_code, reason=reject_reason),
                    timeout=_CLOSE_TIMEOUT_S,
                )
            return

        if replaced_ws is not None:
            if replaced_cb is not None:
                with contextlib.suppress(Exception):
                    await replaced_cb(False, replaced_info)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    replaced_ws.close(code=4001, reason="replaced"),
                    timeout=_CLOSE_TIMEOUT_S,
                )

        self._audit(
            command="edge_bridge.connect",
            bot_id=clean_id,
            final="allow",
            reason="边缘反向通道鉴权建连成功",
            extra={
                "edge_id": peer_info["edge_id"],
                "platform": peer_info["platform"],
                "token_fingerprint": peer_info["token_fingerprint"],
                "generation": conn_gen,
            },
        )
        with self._lock:
            cur_slot = self._slots.get(clean_id)
            still_current = (
                cur_slot is not None
                and cur_slot.websocket is websocket
                and cur_slot.generation == conn_gen
            )
        if still_current and state_cb is not None:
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
                    if (
                        cur_slot is None
                        or cur_slot.websocket is not websocket
                        or cur_slot.generation != conn_gen
                    ):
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
                if (
                    cur_slot is not None
                    and cur_slot.websocket is websocket
                    and cur_slot.generation == conn_gen
                ):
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
                    extra={"edge_id": peer_info["edge_id"], "generation": conn_gen},
                )
                if state_cb is not None:
                    with contextlib.suppress(Exception):
                        await state_cb(
                            False,
                            {
                                "connected": False,
                                "edge_id": peer_info["edge_id"],
                                "generation": conn_gen,
                            },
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
