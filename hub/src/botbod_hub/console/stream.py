"""BotBod 控制面实时事件流缓存与多客户端安全广播器。"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import Any

from fastapi import WebSocket

from botbod_hub.core.event_bus import EventBus
from botbod_hub.core.models import HubEvent
from botbod_hub.i18n import normalize_lang, t
from botbod_hub.security.redaction import redact_value

logger = logging.getLogger(__name__)

_EVENT_TYPE_MAP: dict[str, tuple[str, str]] = {
    "turn_dispatched": ("turn", "console.stream.turn_dispatched"),
    "reply_chunk": ("turn", "console.stream.reply_chunk"),
    "reply_final": ("turn", "console.stream.reply_final"),
    "bot_switched": ("bot", "console.stream.bot_switched"),
    "agent_status": ("device", "console.stream.agent_status"),
    "approval_requested": ("approval", "console.stream.approval_requested"),
    "approval_resolved": ("approval", "console.stream.approval_resolved"),
    "device_invoke": ("device", "console.stream.device_invoke"),
    "wardrobe_updated": ("device", "console.stream.wardrobe_updated"),
    "wardrobe_job_updated": ("device", "console.stream.wardrobe_job_updated"),
}


def _localize_stream_entry(entry: Mapping[str, Any], lang: str | None) -> dict[str, Any]:
    """按目标语言动态渲染控制台事件流标题（仅对标准 raw_event_type 条目本地化）。"""
    out = dict(entry)
    resolved_lang = normalize_lang(lang)
    raw_type = out.get("raw_event_type")
    if isinstance(raw_type, str) and raw_type:
        mapped = _EVENT_TYPE_MAP.get(raw_type)
        if mapped is not None:
            out["title"] = t(mapped[1], lang=resolved_lang)
        else:
            out["title"] = t(
                "console.stream.default_event",
                lang=resolved_lang,
                event_type=raw_type,
            )
    return out


class ConsoleEventStream:
    """订阅中枢全局事件总线并向网页控制台实时推送脱敏后的状态与对话流。"""

    def __init__(self, event_bus: EventBus, *, max_history: int = 200) -> None:
        self._event_bus = event_bus
        self._history: deque[dict[str, Any]] = deque(maxlen=max(20, max_history))
        self._lock = threading.RLock()
        self._clients: dict[WebSocket, str] = {}
        self._bridge_task: asyncio.Task[None] | None = None
        self._subscription: Any = None

    def record_and_broadcast_sync(
        self,
        *,
        event_type: str,
        title: str,
        summary: str,
        node_id: str | None = None,
        bot_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入一条受控脱敏控制台事件并在有活跃事件循环时异步广播。"""
        entry = redact_value(
            {
                "type": event_type,
                "timestamp_ms": int(time.time() * 1000),
                "node_id": node_id,
                "bot_id": bot_id,
                "title": title,
                "summary": summary,
                "payload": dict(payload or {}),
            }
        )
        with self._lock:
            self._history.append(entry)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast(entry))
        except RuntimeError:
            pass
        return entry

    def get_history(self, *, limit: int = 40, lang: str | None = None) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 200))
        with self._lock:
            items = list(self._history)[-bounded:]
        if lang is None:
            return items
        return [_localize_stream_entry(item, lang) for item in items]

    def _format_hub_event(self, event: HubEvent, *, lang: str | None = None) -> dict[str, Any]:
        mapped = _EVENT_TYPE_MAP.get(event.event_type)
        if mapped is not None:
            category, title_key = mapped
            default_title = t(title_key, lang=lang)
        else:
            category = "system"
            default_title = t(
                "console.stream.default_event",
                lang=lang,
                event_type=event.event_type,
            )
        safe_payload = redact_value(dict(event.payload or {}))
        summary = str(
            safe_payload.get("text")
            or safe_payload.get("summary")
            or safe_payload.get("detail")
            or safe_payload.get("state")
            or safe_payload.get("reason")
            or event.event_type
        )[:240]
        return {
            "type": category,
            "raw_event_type": event.event_type,
            "timestamp_ms": int(time.time() * 1000),
            "node_id": event.node_id,
            "bot_id": event.bot_id,
            "title": default_title,
            "summary": summary,
            "payload": safe_payload,
        }

    async def start(self) -> None:
        """启动后台订阅循环，将 HubCore 事件流桥接到控制台。"""
        if self._bridge_task is not None and not self._bridge_task.done():
            return
        self._subscription = self._event_bus.subscribe(
            maxsize=256,
            overflow_policy="drop_oldest",
        )
        self._bridge_task = asyncio.create_task(self._pump_loop())

    async def stop(self) -> None:
        if self._subscription is not None:
            self._subscription.close()
            self._subscription = None
        if self._bridge_task is not None:
            self._bridge_task.cancel()
            try:
                await self._bridge_task
            except asyncio.CancelledError:
                pass
            self._bridge_task = None

    async def _pump_loop(self) -> None:
        sub = self._subscription
        if sub is None:
            return
        try:
            async for event in sub:
                entry = self._format_hub_event(event)
                with self._lock:
                    self._history.append(entry)
                await self.broadcast(entry)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("控制面事件流泵循环异常退出: %s", exc)

    async def register_client(self, ws: WebSocket, *, lang: str | None = None) -> None:
        with self._lock:
            self._clients[ws] = normalize_lang(lang)

    async def update_client_lang(self, ws: WebSocket, lang: str | None) -> str:
        """在不中断 WebSocket 长连接的前提下实时切换该客户端的推送语种。"""
        resolved = normalize_lang(lang)
        with self._lock:
            if ws in self._clients:
                self._clients[ws] = resolved
        return resolved

    async def unregister_client(self, ws: WebSocket) -> None:
        with self._lock:
            self._clients.pop(ws, None)

    async def broadcast(self, entry: Mapping[str, Any]) -> None:
        with self._lock:
            targets = list(self._clients.items())
        if not targets:
            return
        stale: list[WebSocket] = []
        for ws, client_lang in targets:
            try:
                localized = _localize_stream_entry(entry, client_lang)
                await ws.send_json(localized)
            except Exception:  # noqa: BLE001
                stale.append(ws)
        if stale:
            with self._lock:
                for ws in stale:
                    self._clients.pop(ws, None)
