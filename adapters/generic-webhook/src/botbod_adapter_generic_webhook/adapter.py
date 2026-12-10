"""通用双向 HTTP Webhook 智能体适配器（完整实现 Adapter-ABI/1.0 六大方法与入站回调）。"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping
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
    RiskLevel,
    TaskDoneFinalState,
    TurnContext,
    TurnModality,
)
from pydantic import ValidationError

from .config import (
    GenericWebhookConfig,
    compute_hmac_sha256_signature,
    extract_reply_text,
    is_loopback_url,
    verify_hmac_sha256_signature,
)

_MAX_TASKS = 4096
_MAX_DEDUP_IDS = 4096
_TERMINAL_STATES = frozenset({"completed", "cancelled", "error"})


def _get_header_ci(headers: Mapping[str, str], name: str) -> str:
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return str(v).strip()
    return ""


class GenericWebhookAdapter(BotAdapter):
    """通用双向 Webhook 智能体适配器：支持任意 HTTP Webhook Bot 与同步/异步双向闭环。"""

    def __init__(
        self,
        config: Mapping[str, Any] | GenericWebhookConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = GenericWebhookConfig.from_mapping(config)
        self.bot_id: str = self._config.bot_id
        self._owns_client = http_client is None
        trust_env = not is_loopback_url(self._config.webhook_url)
        self._client = http_client or httpx.AsyncClient(
            transport=http_transport,
            timeout=self._config.timeout_s,
            trust_env=trust_env,
        )
        self._sinks: list[EventSink] = []
        self._pending_events: list[OutboundEvent] = []
        self._events_lock = asyncio.Lock()
        self._tasks_lock = asyncio.Lock()
        self._tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._bg_tasks: dict[str, asyncio.Task[None]] = {}
        self._seen_event_ids: OrderedDict[str, float] = OrderedDict()

    @property
    def config(self) -> GenericWebhookConfig:
        return self._config

    async def _emit(self, event: OutboundEvent) -> None:
        async with self._events_lock:
            if not self._sinks:
                self._pending_events.append(event)
                return
            targets = list(self._sinks)
        for sink in targets:
            await sink.emit(event)

    def _build_outbound_headers(self, body_bytes: bytes) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": f"BotBod-GenericWebhook/{self.bot_id}",
            **self._config.parsed_extra_headers(),
        }
        mode = self._config.auth_mode
        if mode == "bearer" and self._config.auth_token:
            headers["Authorization"] = f"Bearer {self._config.auth_token}"
        elif mode == "custom_header" and self._config.auth_token:
            hdr_name = self._config.auth_header_name or "X-Webhook-Token"
            headers[hdr_name] = self._config.auth_token
        elif mode == "hmac_sha256" and self._config.hmac_secret:
            sig_hdr = self._config.hmac_header_name or "X-BotBod-Signature"
            headers[sig_hdr] = compute_hmac_sha256_signature(self._config.hmac_secret, body_bytes)
        return headers

    def _verify_inbound_auth(self, headers: Mapping[str, str], raw_body: bytes) -> None:
        mode = self._config.auth_mode
        if mode == "none":
            return
        if mode == "bearer":
            if not self._config.auth_token:
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "未配置入站校验 Bearer 令牌",
                    retryable=False,
                )
            auth = _get_header_ci(headers, "authorization")
            if not auth.lower().startswith("bearer "):
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "入站回调缺少 Authorization Bearer 令牌",
                    retryable=False,
                )
            provided = auth[7:].strip()
            if not hmac.compare_digest(
                provided.encode("utf-8"),
                self._config.auth_token.encode("utf-8"),
            ):
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "入站回调 Bearer 令牌校验失败",
                    retryable=False,
                )
            return
        if mode == "custom_header":
            if not self._config.auth_token:
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "未配置自定义请求头鉴权密钥",
                    retryable=False,
                )
            hdr_name = self._config.auth_header_name or "X-Webhook-Token"
            provided = _get_header_ci(headers, hdr_name)
            if not provided or not hmac.compare_digest(
                provided.encode("utf-8"),
                self._config.auth_token.encode("utf-8"),
            ):
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    f"入站回调请求头 {hdr_name} 校验失败",
                    retryable=False,
                )
            return
        if mode == "hmac_sha256":
            if not self._config.hmac_secret:
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "未配置入站 HMAC-SHA256 验签密钥",
                    retryable=False,
                )
            sig_hdr = self._config.hmac_header_name or "X-BotBod-Signature"
            provided_sig = _get_header_ci(headers, sig_hdr)
            if not verify_hmac_sha256_signature(self._config.hmac_secret, raw_body, provided_sig):
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    f"入站回调 {sig_hdr} HMAC-SHA256 签名校验失败",
                    retryable=False,
                )

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        if not self._config.webhook_url:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=0.0,
                detail="尚未配置目标 Bot Webhook 地址（webhook_url）",
            )
        if self._config.auth_mode in {"bearer", "custom_header"} and not self._config.auth_token:
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=0.0,
                detail=f"鉴权模式 {self._config.auth_mode} 尚未填写访问令牌（auth_token）",
            )
        if self._config.auth_mode == "hmac_sha256" and not self._config.hmac_secret:
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=0.0,
                detail="鉴权模式 hmac_sha256 尚未填写签名密钥（hmac_secret）",
            )
        if self._config.health_url:
            try:
                resp = await self._client.get(
                    self._config.health_url,
                    headers=self._build_outbound_headers(b""),
                )
                elapsed = (time.monotonic() - start) * 1000.0
                if 200 <= resp.status_code < 400:
                    return HealthStatus(
                        healthy=True,
                        status=HealthState.OK,
                        latency_ms=elapsed,
                        detail=f"健康探测端点正常（HTTP {resp.status_code}）",
                    )
                return HealthStatus(
                    healthy=False,
                    status=HealthState.DEGRADED,
                    latency_ms=elapsed,
                    detail=f"健康探测端点返回 HTTP {resp.status_code}",
                )
            except httpx.HTTPError as exc:
                return HealthStatus(
                    healthy=False,
                    status=HealthState.UNAVAILABLE,
                    latency_ms=(time.monotonic() - start) * 1000.0,
                    detail=f"健康探测不可达：{self._config.sanitize_text(str(exc))}",
                )
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=(time.monotonic() - start) * 1000.0,
            detail=(
                f"通用 Webhook 配置就绪"
                f"（模式：{self._config.auth_mode} / {self._config.response_mode}）"
            ),
        )

    async def _deliver_turn_background(
        self,
        *,
        task_id: str,
        ctx: TurnContext,
        payload_dict: dict[str, Any],
    ) -> None:
        body_bytes = json.dumps(payload_dict, ensure_ascii=False, separators=(",", ":")).encode()
        headers = self._build_outbound_headers(body_bytes)
        try:
            await self._emit(
                OutboundEvent.agent_status(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    state=AgentLifecycleState.THINKING,
                    detail="已派发至 Webhook Bot",
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
            resp = await self._client.post(
                self._config.webhook_url,
                content=body_bytes,
                headers=headers,
            )
            if resp.status_code >= 400:
                err_code = (
                    AdapterErrorCode.AUTH_INVALID
                    if resp.status_code in {401, 403}
                    else (
                        AdapterErrorCode.RATE_LIMITED
                        if resp.status_code == 429
                        else AdapterErrorCode.UPSTREAM_UNAVAILABLE
                    )
                )
                err = AdapterError(
                    err_code,
                    self._config.sanitize_text(
                        f"上游 Webhook 返回 HTTP {resp.status_code}: {resp.text[:200]}"
                    ),
                    upstream_status=resp.status_code,
                )
                await self._mark_task_state(task_id, "error")
                await self._emit(
                    OutboundEvent.task_error(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        error=err,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
                return

            if self._config.response_mode == "async_callback":
                return

            reply_text = ""
            raw_content = resp.content[: self._config.max_body_bytes]
            if raw_content:
                ctype = resp.headers.get("content-type", "").lower()
                if "json" in ctype:
                    try:
                        parsed = json.loads(raw_content.decode("utf-8", errors="ignore"))
                        reply_text = extract_reply_text(
                            parsed,
                            reply_json_path=self._config.reply_json_path,
                        )
                    except ValueError:
                        reply_text = ""
                elif "text/" in ctype:
                    reply_text = raw_content.decode("utf-8", errors="ignore").strip()

            if reply_text:
                await self._mark_task_state(task_id, "completed")
                await self._emit(
                    OutboundEvent.text_delta(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        text=reply_text,
                        final=True,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
                await self._emit(
                    OutboundEvent.task_done(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        final_state=TaskDoneFinalState.COMPLETED,
                        summary_text=reply_text[:256],
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
            elif self._config.response_mode == "sync":
                await self._mark_task_state(task_id, "completed")
                await self._emit(
                    OutboundEvent.task_done(
                        bot_id=self.bot_id,
                        session_id=ctx.session_id,
                        final_state=TaskDoneFinalState.COMPLETED,
                        task_id=task_id,
                        node_id=ctx.node_id,
                    )
                )
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException as exc:
            err = AdapterError(
                AdapterErrorCode.UPSTREAM_TIMEOUT,
                f"上游 Webhook 响应超时: {self._config.sanitize_text(str(exc))}",
                retryable=True,
                cause=exc,
            )
            await self._mark_task_state(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=err,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        except httpx.HTTPError as exc:
            err = AdapterError(
                AdapterErrorCode.UPSTREAM_UNAVAILABLE,
                f"上游 Webhook 不可达: {self._config.sanitize_text(str(exc))}",
                retryable=True,
                cause=exc,
            )
            await self._mark_task_state(task_id, "error")
            await self._emit(
                OutboundEvent.task_error(
                    bot_id=self.bot_id,
                    session_id=ctx.session_id,
                    error=err,
                    task_id=task_id,
                    node_id=ctx.node_id,
                )
            )
        finally:
            async with self._tasks_lock:
                self._bg_tasks.pop(task_id, None)

    async def _mark_task_state(self, task_id: str, status: str) -> None:
        async with self._tasks_lock:
            entry = self._tasks.get(task_id)
            if entry is not None and entry.get("status") not in _TERMINAL_STATES:
                entry["status"] = status

    async def dispatch_turn(self, turn_ctx: TurnContext | Mapping[str, Any]) -> DispatchAck:
        if not self._config.webhook_url:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "通用 Webhook 适配器尚未配置 webhook_url",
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
                "TurnContext 校验失败",
                retryable=False,
                cause=exc,
            ) from exc

        text_val = (ctx.text or "").strip()
        if ctx.modality == TurnModality.TEXT and not text_val:
            raise AdapterError(
                AdapterErrorCode.INVALID_TURN_CONTEXT,
                "文本轮次不能为空",
                retryable=False,
            )

        task_id = f"gwh-{uuid.uuid4().hex[:16]}"
        accepted_at_ms = int(time.time() * 1000)

        text_key = self._config.text_field.strip() or "text"
        payload: dict[str, Any] = {
            "event": "botbod.turn",
            "bot_id": self.bot_id,
            "task_id": task_id,
            "turn_id": ctx.turn_id,
            "node_id": ctx.node_id,
            "session_id": ctx.session_id,
            "modality": str(ctx.modality),
            "text": text_val,
            "ts_ms": accepted_at_ms,
        }
        payload[text_key] = text_val

        async with self._tasks_lock:
            self._tasks[task_id] = {
                "task_id": task_id,
                "session_id": ctx.session_id,
                "node_id": ctx.node_id,
                "status": "running",
            }
            while len(self._tasks) > _MAX_TASKS:
                self._tasks.popitem(last=False)
            bg = asyncio.create_task(
                self._deliver_turn_background(task_id=task_id, ctx=ctx, payload_dict=payload),
                name=f"botbod-gwh-{task_id}",
            )
            self._bg_tasks[task_id] = bg

        return DispatchAck(
            accepted=True,
            task_id=task_id,
            status=DispatchTaskStatus.RUNNING,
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
            bg = self._bg_tasks.pop(task_id, None)
            session_id = str(entry["session_id"])
            node_id = str(entry["node_id"])

        if bg is not None and not bg.done():
            bg.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await bg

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
                "approval_id 与裁决载荷不一致",
                retryable=False,
            )
        if self._config.webhook_url:
            body_bytes = json.dumps(
                {
                    "event": "botbod.approval_decision",
                    "bot_id": self.bot_id,
                    "approval_id": model.approval_id,
                    "interaction_id": model.interaction_id,
                    "decision": str(model.decision),
                    "source": str(model.source),
                },
                ensure_ascii=False,
            ).encode()
            with contextlib.suppress(httpx.HTTPError):
                await self._client.post(
                    self._config.webhook_url,
                    content=body_bytes,
                    headers=self._build_outbound_headers(body_bytes),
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

    async def handle_webhook(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
    ) -> dict[str, Any]:
        """接收上游 Bot 异步回调（POST /adapters/<bot_id>/webhook），验签后推送给硬件。"""
        self._verify_inbound_auth(headers, raw_body)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "入站 Webhook 载荷非合法 JSON",
                retryable=False,
                cause=exc,
            ) from exc
        if not isinstance(payload, Mapping):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "入站 Webhook 顶层必须为 JSON 对象",
                retryable=False,
            )

        event_id = str(
            payload.get("event_id") or _get_header_ci(headers, "x-event-id") or ""
        ).strip()
        if event_id:
            if event_id in self._seen_event_ids:
                return {"status_code": 200, "body": {"ok": True, "duplicate": True}}
            self._seen_event_ids[event_id] = time.time()
            while len(self._seen_event_ids) > _MAX_DEDUP_IDS:
                self._seen_event_ids.popitem(last=False)

        task_id = str(payload.get("task_id") or "").strip() or None
        node_id = str(payload.get("node_id") or "").strip() or None
        session_id = str(payload.get("session_id") or node_id or "webhook-session").strip()
        if task_id and task_id in self._tasks:
            task_rec = self._tasks[task_id]
            node_id = node_id or str(task_rec.get("node_id") or "") or None
            session_id = str(task_rec.get("session_id") or session_id)

        ev_kind = str(payload.get("type") or payload.get("event") or "reply").strip().lower()

        if ev_kind == "approval_prompt" and payload.get("approval_id"):
            raw_risk = str(payload.get("risk_level") or "high").strip().lower()
            valid_risks = {"low", "medium", "high", "critical"}
            risk = RiskLevel(raw_risk) if raw_risk in valid_risks else RiskLevel.HIGH
            await self._emit(
                OutboundEvent.approval_prompt(
                    bot_id=self.bot_id,
                    session_id=session_id,
                    approval_id=str(payload["approval_id"]),
                    interaction_id=str(payload.get("interaction_id") or uuid.uuid4()),
                    title=str(payload.get("title") or "操作确认")[:96],
                    summary=str(payload.get("summary") or payload.get("body") or "请确认是否执行")[
                        :512
                    ],
                    risk_level=risk,
                    task_id=task_id,
                    node_id=node_id,
                )
            )
            return {"status_code": 200, "body": {"ok": True, "dispatched": "approval_prompt"}}

        if ev_kind == "card" or (payload.get("title") and payload.get("body")):
            await self._emit(
                OutboundEvent.assistant_card(
                    bot_id=self.bot_id,
                    session_id=session_id,
                    card_id=str(payload.get("card_id") or f"card-{uuid.uuid4().hex[:8]}"),
                    title=str(payload.get("title") or "通知")[:128],
                    body=str(payload.get("body") or " ")[:2048],
                    task_id=task_id,
                    node_id=node_id,
                )
            )
            return {"status_code": 200, "body": {"ok": True, "dispatched": "assistant_card"}}

        reply_text = extract_reply_text(
            payload,
            reply_json_path=self._config.reply_json_path,
        )
        if reply_text:
            await self._emit(
                OutboundEvent.text_delta(
                    bot_id=self.bot_id,
                    session_id=session_id,
                    text=reply_text,
                    final=True,
                    task_id=task_id,
                    node_id=node_id,
                )
            )
            if task_id:
                await self._mark_task_state(task_id, "completed")
            await self._emit(
                OutboundEvent.task_done(
                    bot_id=self.bot_id,
                    session_id=session_id,
                    final_state=TaskDoneFinalState.COMPLETED,
                    summary_text=reply_text[:256],
                    task_id=task_id,
                    node_id=node_id,
                )
            )
            return {"status_code": 200, "body": {"ok": True, "dispatched": "text_reply"}}

        return {"status_code": 200, "body": {"ok": True, "dispatched": "noop"}}

    async def close(self) -> None:
        async with self._tasks_lock:
            tasks = list(self._bg_tasks.values())
            self._bg_tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self._owns_client:
            await self._client.aclose()


__all__ = ["GenericWebhookAdapter"]
