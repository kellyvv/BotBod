"""免公网穿透 IM 长连适配器实现（Telegram getUpdates 长轮询 + Slack Socket Mode）。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from botbod_adapter_sdk.errors import AdapterError, AdapterErrorCode
from botbod_adapter_sdk.models import (
    AgentLifecycleState,
    ApprovalAck,
    ApprovalDecisionInput,
    BotAdapter,
    CancelAck,
    CancelFinalState,
    DispatchAck,
    DispatchTaskStatus,
    EventSink,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)
from pydantic import ValidationError

from .config import ImSocketConfig, is_loopback_url

_MAX_TRACKED_ITEMS = 2048
_TERMINAL_STATES = frozenset({"completed", "cancelled", "error"})


class ImSocketAdapter(BotAdapter):
    """免公网穿透双向 IM 机器人适配器，支持 Telegram 长轮询与 Slack Socket Mode。"""

    def __init__(
        self,
        config: Mapping[str, Any] | ImSocketConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        ws_connector: Callable[[str], Any] | None = None,
    ) -> None:
        self._config = ImSocketConfig.from_mapping(config)
        self.bot_id: str = self._config.bot_id
        self._owns_client = http_client is None
        base_for_env = (
            self._config.telegram_api_base
            if self._config.provider == "telegram_polling"
            else self._config.slack_api_base
        )
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=max(self._config.timeout_s, float(self._config.telegram_poll_timeout_s) + 5.0),
            trust_env=not is_loopback_url(base_for_env),
        )
        self._ws_connector = ws_connector

        self._sinks: list[EventSink] = []
        self._pending_events: list[OutboundEvent] = []
        self._events_lock = asyncio.Lock()
        self._tasks_lock = asyncio.Lock()
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._latest_context: dict[str, str] = {}

        # 防自身回声与游标去重缓存
        self._sent_tg_message_ids: OrderedDict[int, float] = OrderedDict()
        self._sent_slack_ts: OrderedDict[str, float] = OrderedDict()
        self._tg_offset: int | None = None
        self._listener_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def config(self) -> ImSocketConfig:
        return self._config

    async def _emit(self, event: OutboundEvent) -> None:
        async with self._events_lock:
            if not self._sinks:
                self._pending_events.append(event)
                return
            targets = list(self._sinks)
        for sink in targets:
            await sink.emit(event)

    def _format_outgoing_text(self, text: str) -> str:
        prefix = self._config.message_prefix.strip()
        return f"{prefix} {text}".strip() if prefix else text

    async def _resolve_reply_target(self) -> tuple[str | None, str | None, str]:
        async with self._tasks_lock:
            for tid, info in reversed(self._tasks.items()):
                if info.get("status") not in _TERMINAL_STATES:
                    info["status"] = "completed"
                    return tid, info.get("node_id"), str(info.get("session_id") or "im-session")
            return (
                None,
                self._latest_context.get("node_id") or None,
                self._latest_context.get("session_id") or f"im-{self.bot_id}",
            )

    async def _emit_inbound_reply(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        task_id, node_id, session_id = await self._resolve_reply_target()
        await self._emit(
            OutboundEvent.text_delta(
                bot_id=self.bot_id,
                session_id=session_id,
                text=clean,
                final=True,
                task_id=task_id,
                node_id=node_id,
            )
        )
        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=session_id,
                final_state=TaskDoneFinalState.COMPLETED,
                summary_text=clean[:256],
                task_id=task_id,
                node_id=node_id,
            )
        )

    # ---------------- Telegram 长轮询 ----------------

    def _tg_url(self, method: str) -> str:
        return f"{self._config.telegram_api_base}/bot{self._config.telegram_bot_token}/{method}"

    def _tg_self_bot_id(self) -> int | None:
        prefix = self._config.telegram_bot_token.split(":", 1)[0].strip()
        return int(prefix) if prefix.isdigit() else None

    def _decode_json_body(self, resp: httpx.Response, *, context: str) -> Mapping[str, Any]:
        try:
            parsed = resp.json()
        except ValueError as exc:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self._config.sanitize_text(f"{context} 返回非合法 JSON 响应"),
                upstream_status=resp.status_code,
                cause=exc,
            ) from exc
        if not isinstance(parsed, Mapping):
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self._config.sanitize_text(f"{context} 响应结构非法"),
                upstream_status=resp.status_code,
            )
        return parsed

    async def poll_telegram_once(self) -> int:
        """执行单次 Telegram getUpdates 长轮询拉取，返回本次转发给中枢的消息条数。"""
        params: dict[str, Any] = {
            "timeout": self._config.telegram_poll_timeout_s,
            "allowed_updates": '["message","channel_post"]',
        }
        if self._tg_offset is not None:
            params["offset"] = self._tg_offset

        resp = await self._client.get(self._tg_url("getUpdates"), params=params)
        if resp.status_code >= 400:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self._config.sanitize_text(f"Telegram getUpdates 返回 HTTP {resp.status_code}"),
                upstream_status=resp.status_code,
            )
        data = self._decode_json_body(resp, context="Telegram getUpdates")
        if not data.get("ok"):
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                self._config.sanitize_text(f"Telegram getUpdates 失败: {data}"),
            )

        updates = data.get("result") or []
        dispatched = 0
        target_chat = str(self._config.telegram_chat_id).strip()
        self_bot_uid = self._tg_self_bot_id()
        for item in updates:
            if not isinstance(item, Mapping):
                continue
            uid = item.get("update_id")
            if isinstance(uid, int):
                self._tg_offset = uid + 1
            msg = item.get("message") or item.get("channel_post")
            if not isinstance(msg, Mapping):
                continue
            chat = msg.get("chat") or {}
            chat_id_str = str(chat.get("id", "")).strip() if isinstance(chat, Mapping) else ""
            if target_chat and chat_id_str != target_chat:
                continue
            sender = msg.get("from")
            if (
                self_bot_uid is not None
                and isinstance(sender, Mapping)
                and sender.get("id") == self_bot_uid
            ):
                continue
            msg_id = msg.get("message_id")
            if isinstance(msg_id, int) and msg_id in self._sent_tg_message_ids:
                continue
            text = str(msg.get("text") or msg.get("caption") or "").strip()
            if not text:
                continue
            await self._emit_inbound_reply(text)
            dispatched += 1
        return dispatched

    async def _telegram_poll_loop(self) -> None:
        backoff = 1.0
        while not self._closed:
            try:
                await self.poll_telegram_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 20.0)

    # ---------------- Slack Socket Mode ----------------

    async def process_slack_envelope(
        self, raw_payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, bool]:
        """解析单条 Slack Socket Mode 封包，返回 (应回发的 ACK 字典, 是否触发了消息回流)。"""
        envelope_id = str(raw_payload.get("envelope_id") or "").strip()
        ack = {"envelope_id": envelope_id} if envelope_id else None
        if str(raw_payload.get("type") or "") != "events_api":
            return ack, False
        payload = raw_payload.get("payload")
        if not isinstance(payload, Mapping):
            return ack, False
        event = payload.get("event")
        if not isinstance(event, Mapping):
            return ack, False
        if str(event.get("type") or "") not in {"message", "app_mention"}:
            return ack, False
        if event.get("subtype") in {"message_deleted", "message_changed"}:
            return ack, False

        channel = str(event.get("channel") or "").strip()
        if self._config.slack_channel_id and channel != self._config.slack_channel_id:
            return ack, False

        ts = str(event.get("ts") or "").strip()
        if ts and ts in self._sent_slack_ts:
            return ack, False

        sender_user = str(event.get("user") or "").strip()
        if self._config.slack_bot_user_id and sender_user == self._config.slack_bot_user_id:
            return ack, False

        if self._config.slack_thread_ts:
            ev_thread = str(event.get("thread_ts") or "").strip()
            if ev_thread != self._config.slack_thread_ts:
                return ack, False

        text = str(event.get("text") or "").strip()
        if not text:
            return ack, False
        await self._emit_inbound_reply(text)
        return ack, True

    async def run_slack_socket_once(self) -> int:
        """通过 apps.connections.open 建立一次 Slack Socket Mode 长连并消费入站事件。"""
        resp = await self._client.post(
            f"{self._config.slack_api_base}/apps.connections.open",
            headers={
                "Authorization": f"Bearer {self._config.slack_app_token}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code >= 400:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID
                if resp.status_code in {401, 403}
                else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"Slack apps.connections.open 返回 HTTP {resp.status_code}",
                upstream_status=resp.status_code,
            )
        body = self._decode_json_body(resp, context="Slack apps.connections.open")
        if not body.get("ok") or not body.get("url"):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                self._config.sanitize_text(f"Slack Socket Mode 握手失败: {body}"),
            )
        ws_url = str(body["url"]).strip()

        if self._ws_connector is not None:
            connector_cm = self._ws_connector(ws_url)
        else:
            import websockets

            connector_cm = websockets.connect(ws_url, ping_interval=20, ping_timeout=15)

        dispatched = 0
        async with connector_cm as ws:
            async for raw_msg in ws:
                if self._closed:
                    break
                if isinstance(raw_msg, bytes):
                    text_frame = raw_msg.decode("utf-8", errors="ignore")
                else:
                    text_frame = str(raw_msg)
                try:
                    parsed = json.loads(text_frame)
                except ValueError:
                    continue
                if not isinstance(parsed, Mapping):
                    continue
                ack, emitted = await self.process_slack_envelope(parsed)
                if ack is not None:
                    await ws.send(json.dumps(ack))
                if emitted:
                    dispatched += 1
        return dispatched

    async def _slack_socket_loop(self) -> None:
        backoff = 1.0
        while not self._closed:
            try:
                await self.run_slack_socket_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 20.0)

    def _ensure_listener_started(self) -> None:
        if self._closed or not self._config.auto_start_listener or not self._config.is_configured():
            return
        if self._listener_task is not None and not self._listener_task.done():
            return
        coro = (
            self._telegram_poll_loop()
            if self._config.provider == "telegram_polling"
            else self._slack_socket_loop()
        )
        self._listener_task = asyncio.create_task(
            coro,
            name=f"botbod-im-socket-{self.bot_id}",
        )

    # ---------------- Adapter-ABI/1.0 六大标准接口 ----------------

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if self._config.provider == "telegram_polling":
            if not self._config.telegram_bot_token or not self._config.telegram_chat_id:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=0.0,
                    detail="尚未配置 Telegram Bot Token 或目标 Chat ID",
                )
            try:
                resp = await self._client.get(self._tg_url("getMe"))
                elapsed = (time.monotonic() - start) * 1000.0
                try:
                    data = resp.json() if resp.status_code == 200 else {}
                except ValueError:
                    data = {}
                if resp.status_code == 200 and isinstance(data, Mapping) and data.get("ok"):
                    username = (
                        data.get("result", {}).get("username", "")
                        if isinstance(data.get("result"), Mapping)
                        else ""
                    )
                    return HealthStatus(
                        healthy=True,
                        status=HealthState.OK,
                        latency_ms=elapsed,
                        detail=f"Telegram 长轮询已就绪（@{username or 'bot'}）",
                    )
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=elapsed,
                    detail=f"Telegram getMe 校验失败（HTTP {resp.status_code}）",
                )
            except httpx.HTTPError as exc:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=(time.monotonic() - start) * 1000.0,
                    detail=f"Telegram API 不可达：{self._config.sanitize_text(str(exc))}",
                )

        # slack_socket
        if (
            not self._config.slack_bot_token
            or not self._config.slack_app_token
            or not self._config.slack_channel_id
        ):
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail="尚未配置完整的 Slack Bot Token、App-Level Token 或频道 ID",
            )
        try:
            resp = await self._client.post(
                f"{self._config.slack_api_base}/auth.test",
                headers={"Authorization": f"Bearer {self._config.slack_bot_token}"},
            )
            elapsed = (time.monotonic() - start) * 1000.0
            try:
                data = resp.json() if resp.status_code == 200 else {}
            except ValueError:
                data = {}
            if resp.status_code == 200 and isinstance(data, Mapping) and data.get("ok"):
                if not self._config.slack_bot_user_id and data.get("user_id"):
                    self._config.slack_bot_user_id = str(data["user_id"])
                return HealthStatus(
                    healthy=True,
                    status=HealthState.OK,
                    latency_ms=elapsed,
                    detail=f"Slack Socket Mode 凭据校验通过（team={data.get('team', '-')}）",
                )
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=elapsed,
                detail=f"Slack auth.test 校验失败（HTTP {resp.status_code}）",
            )
        except httpx.HTTPError as exc:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=(time.monotonic() - start) * 1000.0,
                detail=f"Slack API 不可达：{self._config.sanitize_text(str(exc))}",
            )

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        if not self._config.is_configured():
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                f"免穿透 IM 适配器（{self._config.provider}）尚未填齐凭据与目标会话",
                retryable=False,
            )
        try:
            ctx = (
                turn_ctx
                if isinstance(turn_ctx, TurnContext)
                else TurnContext.model_validate(turn_ctx)
            )
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "TurnContext 参数非法",
                retryable=False,
                cause=exc,
            ) from exc

        raw_text = (ctx.text or "").strip()
        if ctx.modality == TurnModality.TEXT and not raw_text:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次内容不能为空",
                retryable=False,
            )

        outbound_text = self._format_outgoing_text(raw_text)
        task_id = f"ims-{uuid.uuid4().hex[:16]}"
        accepted_at_ms = int(time.time() * 1000)

        try:
            if self._config.provider == "telegram_polling":
                resp = await self._client.post(
                    self._tg_url("sendMessage"),
                    json={
                        "chat_id": self._config.telegram_chat_id,
                        "text": outbound_text,
                    },
                )
                if resp.status_code >= 400:
                    raise AdapterError(
                        AdapterErrorCode.AUTH_INVALID
                        if resp.status_code in {401, 403}
                        else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self._config.sanitize_text(
                            f"Telegram sendMessage 返回 HTTP {resp.status_code}"
                        ),
                        upstream_status=resp.status_code,
                    )
                body = self._decode_json_body(resp, context="Telegram sendMessage")
                if not body.get("ok"):
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self._config.sanitize_text(f"Telegram sendMessage 失败: {body}"),
                    )
                sent_id = (
                    body.get("result", {}).get("message_id")
                    if isinstance(body.get("result"), Mapping)
                    else None
                )
                if isinstance(sent_id, int):
                    self._sent_tg_message_ids[sent_id] = time.time()
                    while len(self._sent_tg_message_ids) > _MAX_TRACKED_ITEMS:
                        self._sent_tg_message_ids.popitem(last=False)
            else:
                slack_payload: dict[str, Any] = {
                    "channel": self._config.slack_channel_id,
                    "text": outbound_text,
                }
                if self._config.slack_thread_ts:
                    slack_payload["thread_ts"] = self._config.slack_thread_ts
                resp = await self._client.post(
                    f"{self._config.slack_api_base}/chat.postMessage",
                    json=slack_payload,
                    headers={"Authorization": f"Bearer {self._config.slack_bot_token}"},
                )
                if resp.status_code >= 400:
                    raise AdapterError(
                        AdapterErrorCode.AUTH_INVALID
                        if resp.status_code in {401, 403}
                        else AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        f"Slack chat.postMessage 返回 HTTP {resp.status_code}",
                        upstream_status=resp.status_code,
                    )
                body = self._decode_json_body(resp, context="Slack chat.postMessage")
                if not body.get("ok"):
                    raise AdapterError(
                        AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                        self._config.sanitize_text(f"Slack chat.postMessage 失败: {body}"),
                    )
                sent_ts = str(body.get("ts") or "").strip()
                if sent_ts:
                    self._sent_slack_ts[sent_ts] = time.time()
                    while len(self._sent_slack_ts) > _MAX_TRACKED_ITEMS:
                        self._sent_slack_ts.popitem(last=False)
        except AdapterError:
            raise
        except httpx.TimeoutException as exc:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"发送 IM 消息超时: {self._config.sanitize_text(str(exc))}",
                retryable=True,
                cause=exc,
            ) from exc
        except httpx.HTTPError as exc:
            raise AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"IM 上游不可达: {self._config.sanitize_text(str(exc))}",
                retryable=True,
                cause=exc,
            ) from exc

        async with self._tasks_lock:
            self._tasks[task_id] = {
                "task_id": task_id,
                "session_id": ctx.session_id,
                "node_id": ctx.node_id,
                "status": "running",
            }
            self._latest_context = {"node_id": ctx.node_id, "session_id": ctx.session_id}
            while len(self._tasks) > _MAX_TRACKED_ITEMS:
                self._tasks.popitem(last=False)

        await self._emit(
            OutboundEvent.agent_status(
                bot_id=self.bot_id,
                session_id=ctx.session_id,
                state=AgentLifecycleState.THINKING,
                detail=f"已发送至 {self._config.provider} 等待回复",
                task_id=task_id,
                node_id=ctx.node_id,
            )
        )
        self._ensure_listener_started()
        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.QUEUED,
            accepted_at_ms=accepted_at_ms,
        )

    async def cancel_task(self, task_id: str) -> CancelAck:
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            if entry is None:
                raise AdapterError(
                    AdapterErrorCode.TASK_NOT_FOUND,
                    f"未找到任务: {task_id}",
                    retryable=False,
                )
            if entry["status"] in _TERMINAL_STATES:
                return CancelAck(
                    task_id=task_id,
                    cancelled=False,
                    final_state=CancelFinalState.ALREADY_FINISHED,
                )
            entry["status"] = "cancelled"
            session_id = str(entry["session_id"])
            node_id = str(entry["node_id"])

        await self._emit(
            OutboundEvent.task_done(
                bot_id=self.bot_id,
                session_id=session_id,
                final_state=TaskDoneFinalState.CANCELLED,
                summary_text="任务已取消",
                task_id=task_id,
                node_id=node_id,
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
        decision: ApprovalDecisionInput | Mapping[str, Any],
    ) -> ApprovalAck:
        try:
            model = (
                decision
                if isinstance(decision, ApprovalDecisionInput)
                else ApprovalDecisionInput.model_validate(decision)
            )
        except ValidationError as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "审批裁决参数非法",
                retryable=False,
                cause=exc,
            ) from exc
        if model.approval_id != approval_id:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "approval_id 不一致",
                retryable=False,
            )
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def subscribe_events(self, sink: EventSink) -> None:
        async with self._events_lock:
            if sink not in self._sinks:
                self._sinks.append(sink)
            buffered = list(self._pending_events)
            self._pending_events.clear()
        for ev in buffered:
            await sink.emit(ev)
        self._ensure_listener_started()

    async def close(self) -> None:
        self._closed = True
        task = self._listener_task
        self._listener_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._owns_client:
            await self._client.aclose()


__all__ = ["ImSocketAdapter"]
