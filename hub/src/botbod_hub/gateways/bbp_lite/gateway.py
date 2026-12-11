"""BBP-Lite/1.0 WSS 网关会话管理、双路由挂载与生命周期清理。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from botbod_hub.gateways.bbp_lite.auth import (
    BbpAuthContext,
    authenticate_bbp_websocket,
    resolve_runtime,
)
from botbod_hub.gateways.bbp_lite.models import build_bbp_error_frame
from botbod_hub.gateways.bbp_lite.translator import BbpLiteTranslator, TunnelUplinkHook
from botbod_hub.registry.tunnel import TUNNEL_HALF_OPEN_TIMEOUT_S
from botbod_hub.security.redaction import RedactingLogFilter

logger = logging.getLogger(__name__)
if not any(isinstance(flt, RedactingLogFilter) for flt in logger.filters):
    logger.addFilter(RedactingLogFilter())


@dataclass(frozen=True, slots=True)
class BbpLiteGatewayConfig:
    """BBP-Lite/1.0 网关配置参数。"""

    max_text_bytes: int = 256 * 1024
    ping_interval_s: float = 25.0


class BbpLiteSessionManager:
    """管理所有活跃 BBP-Lite WebSocket 会话，确保同节点重连切换不误触发旧会话离线清理。"""

    def __init__(self) -> None:
        self._active_by_node: dict[str, BbpLiteSession] = {}
        self._lock = asyncio.Lock()

    async def register_active(self, node_id: str, session: BbpLiteSession) -> None:
        async with self._lock:
            prev = self._active_by_node.get(node_id)
            if prev is not None and prev is not session:
                prev.mark_superseded()
            self._active_by_node[node_id] = session

    async def unregister_if_current(self, node_id: str, session: BbpLiteSession) -> bool:
        async with self._lock:
            current = self._active_by_node.get(node_id)
            if current is session:
                self._active_by_node.pop(node_id, None)
                return True
            return False

    def get_active(self, node_id: str) -> BbpLiteSession | None:
        return self._active_by_node.get(node_id)


class BbpLiteSession:
    """单条 BBP-Lite/1.0 长连接会话生命周期封装。"""

    def __init__(
        self,
        *,
        websocket: WebSocket,
        core: Any,
        auth_ctx: BbpAuthContext,
        manager: BbpLiteSessionManager,
        tunnel_uplink_hook: TunnelUplinkHook | None = None,
        tunnel_half_open_timeout_s: float = float(TUNNEL_HALF_OPEN_TIMEOUT_S),
    ) -> None:
        self.websocket = websocket
        self.core = core
        self.auth_ctx = auth_ctx
        self.manager = manager

        self._send_lock = asyncio.Lock()
        self._seq = 0
        self._closed = False
        self._superseded = False
        self._subscription: Any = None
        self._event_task: asyncio.Task[None] | None = None
        self._registered_node_id: str | None = None
        self._http_base_url = self._derive_http_base_url(websocket)

        self.translator = BbpLiteTranslator(
            core=core,
            auth_device_id=auth_ctx.device_id,
            send_json=self._send_json,
            send_bytes=self._send_bytes,
            next_seq=self._next_seq,
            on_registered=self._on_device_registered,
            tunnel_uplink_hook=tunnel_uplink_hook,
            tunnel_half_open_timeout_s=tunnel_half_open_timeout_s,
            http_base_url=self._http_base_url,
        )

    @staticmethod
    def _derive_http_base_url(websocket: WebSocket) -> str | None:
        host = (websocket.headers.get("host") or "").strip()
        if not host:
            return None
        ws_scheme = str(getattr(websocket.url, "scheme", "ws") or "ws").lower()
        http_scheme = "https" if ws_scheme in {"wss", "https"} else "http"
        return f"{http_scheme}://{host}"

    def mark_superseded(self) -> None:
        self._superseded = True

    def _next_seq(self) -> int:
        val = self._seq
        self._seq += 1
        return val

    async def _send_json(self, data: dict[str, Any]) -> None:
        if self._closed:
            return
        raw_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            if not self._closed:
                await self.websocket.send_text(raw_text)

    async def _send_bytes(self, data: bytes) -> None:
        if self._closed:
            return
        async with self._send_lock:
            if not self._closed:
                await self.websocket.send_bytes(data)

    async def _ensure_event_subscription(self, node_id: str) -> None:
        await self.manager.register_active(node_id, self)
        if self._registered_node_id == node_id and self._event_task is not None:
            return
        self._registered_node_id = node_id

        if self._event_task is not None and not self._event_task.done():
            self._event_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._event_task
        if self._subscription is not None:
            with contextlib.suppress(Exception):
                self._subscription.close()

        self._subscription = self.core.subscribe_events(node_id=node_id)
        self._event_task = asyncio.create_task(
            self._outbound_event_loop(),
            name=f"bbp-lite-events-{node_id}",
        )

    async def _on_device_registered(self, node_id: str) -> None:
        if self._http_base_url and hasattr(self.core, "set_node_http_base"):
            self.core.set_node_http_base(node_id, self._http_base_url)
        await self._ensure_event_subscription(node_id)

    async def _outbound_event_loop(self) -> None:
        assert self._subscription is not None
        try:
            async for event in self._subscription:
                if self._closed:
                    break
                try:
                    await self.translator.handle_outbound_event(event)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if not self._closed:
                        logger.warning("BBP-Lite 下行单条事件投影异常已跳过: %s", exc)
        except asyncio.CancelledError:
            raise

    async def run(self) -> None:
        """运行单连接主收包循环并保证异常隔离与断连清理。"""
        await self.websocket.accept()
        if self.auth_ctx.device_id:
            await self._ensure_event_subscription(self.auth_ctx.device_id)
        try:
            while not self._closed:
                message = await self.websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    logger.warning(
                        "BBP-Lite 客户端断开连接 (node=%s, code=%s)",
                        self._registered_node_id,
                        message.get("code"),
                    )
                    break
                if msg_type != "websocket.receive":
                    continue

                if "text" in message and message["text"] is not None:
                    raw_text = message["text"]
                    try:
                        parsed = json.loads(raw_text)
                    except json.JSONDecodeError as exc:
                        await self._send_json(
                            build_bbp_error_frame(
                                "INVALID_JSON",
                                f"控制帧 JSON 解析失败: {exc.msg}",
                                seq=self._next_seq(),
                            )
                        )
                        continue
                    mtype = parsed.get("type") if isinstance(parsed, dict) else None
                    if mtype in ("turn.start", "turn.end", "turn.cancel", "bot.switch"):
                        pl = parsed.get("payload")
                        tid = pl.get("turn_id") if isinstance(pl, dict) else None
                        logger.info(
                            "BBP-Lite 收到控制帧 (node=%s, type=%s, turn_id=%s)",
                            self._registered_node_id,
                            mtype,
                            tid,
                        )
                    await self.translator.handle_inbound_envelope(parsed)
                elif "bytes" in message and message["bytes"] is not None:
                    raw_b = bytes(message["bytes"])
                    cnt = getattr(self, "_dbg_bin_cnt", 0) + 1
                    self._dbg_bin_cnt = cnt
                    if cnt <= 3 or cnt % 50 == 0:
                        logger.debug(
                            "BBP-Lite 收到音频帧 #%d (node=%s, len=%d)",
                            cnt,
                            self._registered_node_id,
                            len(raw_b),
                        )
                    await self.translator.handle_inbound_binary(raw_b)
        except WebSocketDisconnect as exc:
            logger.warning(
                "BBP-Lite WebSocketDisconnect (node=%s, code=%s)",
                self._registered_node_id,
                getattr(exc, "code", None),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "BBP-Lite 会话主循环异常退出 (node=%s): %s",
                self._registered_node_id,
                exc,
            )
        finally:
            await self.cleanup()

    async def cleanup(self) -> None:
        """断连清理：标记关闭、释放翻译器语音/隧道资源、撤销事件订阅与任务，并触发中枢离线故障闭锁。"""
        self._closed = True
        with contextlib.suppress(Exception):
            await self.translator.cleanup()
        if self._event_task is not None and not self._event_task.done():
            self._event_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._event_task
        self._event_task = None

        if self._subscription is not None:
            with contextlib.suppress(Exception):
                self._subscription.close()
            self._subscription = None

        node_id = self._registered_node_id
        if node_id:
            is_owner = await self.manager.unregister_if_current(node_id, self)
            if is_owner and not self._superseded:
                with contextlib.suppress(Exception):
                    await self.core.mark_device_offline(node_id, reason="ws_disconnected")


def create_bbp_lite_router(
    runtime: Any,
    *,
    token_validator: Callable[..., Any] | None = None,
    session_manager: BbpLiteSessionManager | None = None,
    tunnel_uplink_hook: TunnelUplinkHook | None = None,
    tunnel_half_open_timeout_s: float = float(TUNNEL_HALF_OPEN_TIMEOUT_S),
) -> APIRouter:
    """构建挂载 /v1/bbp-lite 与 /ws/bbp-lite/v1 的 BBP-Lite/1.0 FastAPI 路由器。"""
    core, _config, _resolved_runtime = resolve_runtime(runtime)
    manager = session_manager or BbpLiteSessionManager()
    router = APIRouter(tags=["bbp-lite"])

    async def _handle_bbp_ws(websocket: WebSocket) -> None:
        auth_ctx = await authenticate_bbp_websocket(
            websocket,
            runtime,
            token_validator=token_validator,
        )
        session = BbpLiteSession(
            websocket=websocket,
            core=core,
            auth_ctx=auth_ctx,
            manager=manager,
            tunnel_uplink_hook=tunnel_uplink_hook,
            tunnel_half_open_timeout_s=tunnel_half_open_timeout_s,
        )
        await session.run()

    @router.websocket("/v1/bbp-lite")
    async def bbp_lite_v1_alias(websocket: WebSocket) -> None:
        await _handle_bbp_ws(websocket)

    @router.websocket("/ws/bbp-lite/v1")
    async def bbp_lite_ws_primary(websocket: WebSocket) -> None:
        await _handle_bbp_ws(websocket)

    return router


__all__ = [
    "BbpLiteGatewayConfig",
    "BbpLiteSession",
    "BbpLiteSessionManager",
    "create_bbp_lite_router",
]
