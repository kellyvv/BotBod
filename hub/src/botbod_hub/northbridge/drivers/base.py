"""BotBod 北桥 5 大协议引擎共享基类与安全脱敏/URL 校验辅助模块。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

from botbod_hub.core.models import (
    AdapterError,
    AdapterErrorCode,
    ApprovalAck,
    ApprovalDecision,
    CancelAck,
    CancelFinalState,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
)
from botbod_hub.i18n import t
from botbod_hub.security.redaction import mask_secrets

_MAX_TRACKED_TASKS = 1024
_TERMINAL_STATES = frozenset({"completed", "cancelled", "error"})


def is_loopback_url(url: str) -> bool:
    """判断 URL 是否指向本机回环地址，便于在本地请求时绕过系统代理。"""
    parsed = urlsplit((url or "").strip())
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"} or host.startswith("127.")


def validate_http_url(url: str, *, field_name: str = "base_url", lang: str | None = None) -> str:
    """校验 HTTP/HTTPS 地址合法性并拒绝内嵌账号凭据或控制字符。"""
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            t("northbridge.driver_err.missing_url_field", lang=lang, field_name=field_name),
            retryable=False,
        )
    if any(ch in cleaned for ch in ("\r", "\n", "\t", " ")):
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            t("northbridge.driver_err.invalid_url_whitespace", lang=lang, field_name=field_name),
            retryable=False,
        )
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            t("northbridge.driver_err.invalid_url_scheme", lang=lang, field_name=field_name),
            retryable=False,
        )
    if parsed.username or parsed.password:
        raise AdapterError(
            AdapterErrorCode.PROTOCOL_ERROR,
            t("northbridge.driver_err.url_embedded_creds", lang=lang, field_name=field_name),
            retryable=False,
        )
    return cleaned


def validate_turn_context(
    turn_ctx: TurnContext | Mapping[str, Any], *, lang: str | None = None
) -> TurnContext:
    """将输入归一化为标准 TurnContext 模型，非法时抛出 INVALID_TURN_CONTEXT。"""
    if isinstance(turn_ctx, TurnContext):
        return turn_ctx
    try:
        return TurnContext.model_validate(dict(turn_ctx))
    except Exception as exc:  # noqa: BLE001
        raise AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            t("northbridge.driver_err.invalid_turn_context", lang=lang, error=exc),
            retryable=False,
            cause=exc,
        ) from exc


class NorthbridgeDriverBase:
    """北桥协议引擎公共基类：统一事件发射槽、后台任务管理、取消与密钥脱敏。"""

    def __init__(self, *, bot_id: str, secrets_to_mask: Iterable[str] = ()) -> None:
        self.bot_id: str = bot_id.strip()
        self._secrets_to_mask: tuple[str, ...] = tuple(
            s.strip() for s in secrets_to_mask if isinstance(s, str) and len(s.strip()) >= 4
        )
        self._sinks: list[Any] = []
        self._pending_events: list[OutboundEvent] = []
        self._events_lock = asyncio.Lock()
        self._tasks_lock = asyncio.Lock()
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}
        self._closed = False

    def register_secrets(self, values: Iterable[str]) -> None:
        merged = list(self._secrets_to_mask)
        for item in values:
            if isinstance(item, str) and len(item.strip()) >= 4 and item.strip() not in merged:
                merged.append(item.strip())
        self._secrets_to_mask = tuple(merged)

    def sanitize_text(self, text: str, *, max_length: int = 400) -> str:
        safe = mask_secrets(str(text or ""))
        for sec in self._secrets_to_mask:
            if sec in safe:
                safe = safe.replace(sec, "***")
        return safe[:max_length]

    async def _emit(self, event: OutboundEvent) -> None:
        async with self._events_lock:
            if not self._sinks:
                self._pending_events.append(event)
                if len(self._pending_events) > 256:
                    self._pending_events = self._pending_events[-256:]
                return
            targets = list(self._sinks)
        for sink in targets:
            res = sink.emit(event)
            if inspect.isawaitable(res):
                await res

    async def subscribe_events(self, sink: Any) -> None:
        """绑定中枢事件槽并冲刷订阅前缓存的待发事件。"""
        async with self._events_lock:
            if sink not in self._sinks:
                self._sinks.append(sink)
            buffered = list(self._pending_events)
            self._pending_events.clear()
        for ev in buffered:
            res = sink.emit(ev)
            if inspect.isawaitable(res):
                await res

    async def _track_task(
        self,
        *,
        task_id: str,
        session_id: str,
        node_id: str,
        status: str = "running",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        async with self._tasks_lock:
            info: dict[str, Any] = {
                "task_id": task_id,
                "session_id": session_id,
                "node_id": node_id,
                "status": status,
                "created_at_ms": int(time.time() * 1000),
            }
            if extra:
                info.update(extra)
            self._tasks[task_id] = info
            while len(self._tasks) > _MAX_TRACKED_TASKS:
                self._tasks.popitem(last=False)

    def _spawn_task_coro(self, task_id: str, coro: Any) -> asyncio.Task[Any]:
        bg = asyncio.create_task(coro, name=f"nb-{self.bot_id}-{task_id}")
        self._bg_tasks[task_id] = bg
        bg.add_done_callback(lambda _done, tid=task_id: self._bg_tasks.pop(tid, None))
        return bg

    async def _mark_task_status(self, task_id: str, status: str) -> None:
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            if entry is not None:
                entry["status"] = status

    async def cancel_task(self, task_id: str) -> CancelAck:
        """取消正在运行的后台流式或异步任务。"""
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            if entry is None:
                raise AdapterError(
                    AdapterErrorCode.TASK_NOT_FOUND,
                    t("northbridge.driver_err.task_not_found", task_id=task_id),
                    retryable=False,
                )
            if entry.get("status") in _TERMINAL_STATES:
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )
            entry["status"] = "cancelled"
            session_id = str(entry.get("session_id") or "default")
            node_id = str(entry.get("node_id") or "")

        bg = self._bg_tasks.pop(task_id, None)
        if bg is not None and not bg.done():
            bg.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await bg

        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=session_id,
                final_state=TaskDoneFinalState.CANCELLED,
                summary_text=t("northbridge.driver_err.task_cancelled"),
                task_id=task_id,
                node_id=node_id or None,
            )
        )
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def submit_approval(
        self,
        approval_id: str,
        decision: ApprovalDecision | Mapping[str, Any],
    ) -> ApprovalAck:
        """默认审批回传（支持原生审批的子类可覆写）。"""
        if isinstance(decision, ApprovalDecision):
            aid = decision.approval_id
        elif isinstance(decision, Mapping):
            aid = str(decision.get("approval_id") or approval_id)
        else:
            aid = approval_id
        if aid != approval_id:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                t("northbridge.driver_err.approval_id_mismatch"),
                retryable=False,
            )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def open_voice_stream(self, session: Any) -> Any:
        del session
        raise AdapterError(
            AdapterErrorCode.UNSUPPORTED_CAPABILITY,
            t("northbridge.driver_err.no_voice_stream", bot_id=self.bot_id),
            retryable=False,
        )

    async def close(self) -> None:
        """优雅取消所有挂起后台任务。"""
        self._closed = True
        running = list(self._bg_tasks.values())
        self._bg_tasks.clear()
        for task in running:
            if not task.done():
                task.cancel()
        for task in running:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


__all__ = [
    "NorthbridgeDriverBase",
    "is_loopback_url",
    "validate_http_url",
    "validate_turn_context",
]
