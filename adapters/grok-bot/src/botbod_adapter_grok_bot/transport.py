"""xAI Grok Bot 传输层抽象、Standard Webhooks 通道与可选 Slack 线程兜底通道。"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
import uuid
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from botbod_adapter_sdk.errors import (
    MAX_ERROR_MESSAGE_LENGTH,
    AdapterError,
    AdapterErrorCode,
)
from botbod_adapter_sdk.http_client import SafeHttpClient, parse_retry_after_ms
from botbod_adapter_sdk.im_bridge import (
    EventDeduplicator,
    handle_challenge_request,
    verify_hmac_sha256_hex,
    verify_timestamp_window,
)
from botbod_adapter_sdk.models import (
    ApprovalDecisionInput,
    HealthState,
    HealthStatus,
    OutboundEvent,
    TurnContext,
)
from botbod_adapter_sdk.webhooks import (
    HEADER_WEBHOOK_ID,
    ReplayGuard,
    WebhookBadRequestError,
    WebhookReplayError,
    WebhookUnauthorizedError,
    decode_webhook_secret,
    sign_webhook,
    verify_webhook,
)

from .config import GrokBotConfig
from .events import (
    normalize_inbound_events_detailed,
    normalize_slack_event,
)
from .redaction import redact_grok_text, sanitize_adapter_error


def _to_raw_bytes(raw_body: bytes | str) -> bytes:
    if isinstance(raw_body, bytes):
        return raw_body
    if isinstance(raw_body, str):
        return raw_body.encode("utf-8")
    raise WebhookBadRequestError("入站回调请求体必须为 bytes 或 str")


def _extract_header(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, val in headers.items():
        if isinstance(key, str) and key.lower() == target and isinstance(val, str):
            return val.strip()
    return ""


def _map_slack_error(
    error_code: str,
    *,
    retry_after_ms: int | None = None,
    config: GrokBotConfig | None = None,
) -> AdapterError:
    cleaned_code = redact_grok_text(
        error_code.strip() or "unknown_slack_error",
        config=config,
        max_length=MAX_ERROR_MESSAGE_LENGTH,
    )
    normalized = cleaned_code.lower()
    if normalized in {"invalid_auth", "not_authed", "account_inactive", "token_revoked"}:
        return AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            f"Slack 鉴权失败: {normalized}",
            retryable=False,
            upstream_status=401,
        )
    if normalized == "token_expired":
        return AdapterError(
            AdapterErrorCode.AUTH_EXPIRED,
            "Slack 访问令牌已过期",
            retryable=False,
            upstream_status=401,
        )
    if normalized in {"missing_scope", "not_in_channel", "restricted_action", "is_archived"}:
        return AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            f"Slack 频道权限不足: {normalized}",
            retryable=False,
            upstream_status=403,
        )
    if normalized == "ratelimited":
        return AdapterError(
            AdapterErrorCode.RATE_LIMITED,
            "Slack 接口触发限流",
            retryable=True,
            retry_after_ms=retry_after_ms,
            upstream_status=429,
        )
    if normalized in {"channel_not_found", "thread_not_found"}:
        return AdapterError(
            AdapterErrorCode.TASK_NOT_FOUND,
            f"Slack 目标频道或线程不存在: {normalized}",
            retryable=False,
            upstream_status=404,
        )
    return AdapterError(
        AdapterErrorCode.PROTOCOL_ERROR,
        f"Slack 接口返回业务错误: {cleaned_code}",
        retryable=False,
    )


class GrokTransport(ABC):
    """xAI Grok Bot 传输层统一抽象，解耦 Webhook 主通道与 Slack 线程兜底通道。"""

    @abstractmethod
    async def health_check(self) -> HealthStatus:
        """检查当前通道关键配置与凭据就绪状态。"""

    @abstractmethod
    async def send_turn(self, turn_ctx: TurnContext, *, task_id: str) -> str:
        """发送一轮交互唤醒请求，返回本次出站投递唯一标识。"""

    @abstractmethod
    async def send_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> str:
        """发送物理审批裁决回执，返回本次投递唯一标识。"""

    @abstractmethod
    async def send_cancel(
        self,
        task_id: str,
        *,
        reason: str = "user_cancel",
        session_id: str | None = None,
        node_id: str | None = None,
    ) -> str:
        """发送任务取消通知，返回本次投递唯一标识。"""

    @abstractmethod
    async def handle_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[OutboundEvent]]:
        """校验入站回调请求并返回响应字典与标准化事件列表。"""

    async def handle_inbound_with_context(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[tuple[OutboundEvent, bool]]]:
        """校验入站回调并返回事件及入站是否显式携带 session_id 的标志列表。"""
        result, events = await self.handle_inbound(
            headers,
            raw_body,
            now=now,
            raise_on_replay=raise_on_replay,
        )
        detailed = [
            (
                ev,
                ev.session_id not in {ev.task_id, ev.node_id, "grok-session-default"},
            )
            for ev in events
        ]
        return result, detailed

    @abstractmethod
    async def aclose(self) -> None:
        """释放底层异步 HTTP 连接资源。"""


class StandardWebhookTransport(GrokTransport):
    """基于 Standard Webhooks 双向签名与 Bearer 例程令牌双模式的默认传输通道。"""

    def __init__(
        self,
        config: GrokBotConfig,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        replay_guard: ReplayGuard | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._http = SafeHttpClient(
            timeout_s=config.timeout_s,
            max_body_bytes=config.max_body_bytes,
            max_error_bytes=config.max_error_bytes,
            max_retries=config.max_retries,
            base_retry_delay_s=config.base_retry_delay_s,
            transport=http_transport,
            client=http_client,
            sleep_fn=sleep_fn,
        )
        ttl_s = float(max(config.tolerance_seconds, 1))
        self._replay_guard = replay_guard or ReplayGuard(ttl_seconds=ttl_s, clock=clock)

    def _validate_outbound_ready(self) -> None:
        if self._config.webhook_auth_mode == "bearer":
            # Bearer 模式下强校验非空访问令牌，禁止缺省或明文降级发送
            if not self._config.webhook_bearer_token:
                raise AdapterError(
                    AdapterErrorCode.AUTH_INVALID,
                    "未配置 webhook_bearer_token，禁止降级明文发送出站请求",
                    retryable=False,
                    http_status=401,
                )
        else:
            # 严格校验签名密钥格式，禁止缺省或明文降级发送
            decode_webhook_secret(self._config.webhook_secret)
        url = self._config.webhook_url
        if not url or not url.startswith(("http://", "https://")):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "未配置合法的 webhook_url 出站目标地址",
                retryable=False,
            )

    async def _post_signed_json(self, payload: Mapping[str, Any]) -> str:
        self._validate_outbound_ready()
        raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if self._config.webhook_auth_mode == "bearer":
            delivery_id = f"msg_{uuid.uuid4().hex}"
            headers = {
                "Authorization": f"Bearer {self._config.webhook_bearer_token}",
                "Content-Type": "application/json",
            }
        else:
            signed_headers = sign_webhook(self._config.webhook_secret, raw_body)
            delivery_id = signed_headers[HEADER_WEBHOOK_ID]
            headers = {**signed_headers, "content-type": "application/json"}
        try:
            await self._http.post(self._config.webhook_url, content=raw_body, headers=headers)
        except AdapterError as exc:
            raise sanitize_adapter_error(exc, config=self._config) from exc
        return delivery_id

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        problems: list[str] = []
        if not self._config.webhook_url or not self._config.webhook_url.startswith(
            ("http://", "https://")
        ):
            problems.append("未配置合法 webhook_url")
        if self._config.webhook_auth_mode == "bearer":
            if not self._config.webhook_bearer_token:
                problems.append("未配置 webhook_bearer_token")
        else:
            try:
                decode_webhook_secret(self._config.webhook_secret)
            except AdapterError as exc:
                problems.append(redact_grok_text(exc.message, config=self._config))

        latency_ms = max(0.0, (time.monotonic() - start) * 1000.0)
        if problems:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=redact_grok_text(
                    "；".join(problems),
                    config=self._config,
                    max_length=MAX_ERROR_MESSAGE_LENGTH,
                ),
            )
        detail = (
            "Bearer Webhook 通道就绪"
            if self._config.webhook_auth_mode == "bearer"
            else "Standard Webhooks 通道就绪"
        )
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=latency_ms,
            detail=detail,
        )

    async def send_turn(self, turn_ctx: TurnContext, *, task_id: str) -> str:
        payload = turn_ctx.to_abi_dict()
        payload["type"] = "turn.dispatch"
        payload["task_id"] = task_id
        return await self._post_signed_json(payload)

    async def send_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> str:
        payload = {
            "type": "approval_decision",
            "approval_id": approval_id,
            "interaction_id": decision.interaction_id,
            "decision": str(decision.decision),
            "nonce_token": decision.nonce_token,
            "source": str(decision.source),
            "recorded_at_ms": int(time.time() * 1000),
        }
        return await self._post_signed_json(payload)

    async def send_cancel(
        self,
        task_id: str,
        *,
        reason: str = "user_cancel",
        session_id: str | None = None,
        node_id: str | None = None,
    ) -> str:
        payload: dict[str, Any] = {
            "type": "task.cancel",
            "task_id": task_id,
            "reason": reason,
        }
        if session_id:
            payload["session_id"] = session_id
        if node_id:
            payload["node_id"] = node_id
        return await self._post_signed_json(payload)

    async def _process_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[tuple[OutboundEvent, bool]]]:
        secrets = self._config.active_webhook_secrets()
        if secrets:
            raw_bytes = _to_raw_bytes(raw_body)
            try:
                verified = verify_webhook(
                    headers,
                    raw_bytes,
                    secrets,
                    tolerance_seconds=self._config.tolerance_seconds,
                    now=now,
                    replay_guard=self._replay_guard,
                )
            except WebhookReplayError:
                if raise_on_replay:
                    raise
                msg_id = _extract_header(headers, HEADER_WEBHOOK_ID)
                return {
                    "ok": True,
                    "accepted": False,
                    "duplicate": True,
                    "webhook_id": msg_id,
                }, []
            payload_bytes = verified.payload
            resolved_msg_id: str | None = verified.msg_id
        elif self._config.webhook_auth_mode == "bearer" and self._config.webhook_bearer_token:
            auth_header = _extract_header(headers, "authorization")
            if not auth_header:
                raise WebhookUnauthorizedError("缺失 Authorization Bearer 凭据")
            parts = auth_header.split(None, 1)
            if len(parts) != 2 or parts[0].lower() != "bearer":
                raise WebhookUnauthorizedError("Authorization 请求头必须使用 Bearer 认证方案")
            presented_token = parts[1].strip()
            if not presented_token or not hmac.compare_digest(
                presented_token.encode("utf-8"),
                self._config.webhook_bearer_token.encode("utf-8"),
            ):
                raise WebhookUnauthorizedError("Bearer 令牌校验未通过")

            payload_bytes = _to_raw_bytes(raw_body)
            replay_id = _extract_header(headers, HEADER_WEBHOOK_ID) or _extract_header(
                headers, "x-request-id"
            )
            if replay_id and not self._replay_guard.check_and_record_sync(replay_id):
                if raise_on_replay:
                    raise WebhookReplayError(f"检测到重复投递的请求标识: {replay_id}")
                return {
                    "ok": True,
                    "accepted": False,
                    "duplicate": True,
                    "webhook_id": replay_id,
                }, []
            resolved_msg_id = replay_id or None
        else:
            raise WebhookUnauthorizedError("未配置任何有效的 webhook 验签密钥")

        try:
            parsed = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            safe_detail = redact_grok_text(
                str(exc),
                config=self._config,
                max_length=MAX_ERROR_MESSAGE_LENGTH,
            )
            raise WebhookBadRequestError(
                f"入站回调 JSON 解析失败: {safe_detail}",
                cause=exc,
            ) from exc

        if not isinstance(parsed, (Mapping, list)):
            raise WebhookBadRequestError("入站回调 JSON 顶层必须为对象或事件列表")

        detailed = normalize_inbound_events_detailed(parsed, config=self._config)
        return {
            "ok": True,
            "accepted": True,
            "duplicate": False,
            "webhook_id": resolved_msg_id,
            "event_count": len(detailed),
        }, detailed

    async def handle_inbound_with_context(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[tuple[OutboundEvent, bool]]]:
        return await self._process_inbound(
            headers,
            raw_body,
            now=now,
            raise_on_replay=raise_on_replay,
        )

    async def handle_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[OutboundEvent]]:
        result, detailed = await self._process_inbound(
            headers,
            raw_body,
            now=now,
            raise_on_replay=raise_on_replay,
        )
        return result, [event for event, _has_explicit_session in detailed]

    async def aclose(self) -> None:
        await self._http.aclose()


class SlackThreadTransport(GrokTransport):
    """可选 Slack 线程兜底传输通道，支持多轮 thread_ts 延续与安全回声过滤。"""

    def __init__(
        self,
        config: GrokBotConfig,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        deduplicator: EventDeduplicator | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._http = SafeHttpClient(
            timeout_s=config.timeout_s,
            max_body_bytes=config.max_body_bytes,
            max_error_bytes=config.max_error_bytes,
            max_retries=config.max_retries,
            base_retry_delay_s=config.base_retry_delay_s,
            transport=http_transport,
            client=http_client,
            sleep_fn=sleep_fn,
        )
        ttl_s = float(max(config.tolerance_seconds, 1))
        self._deduplicator = deduplicator or EventDeduplicator(ttl_seconds=ttl_s, clock=clock)
        self._thread_lock = asyncio.Lock()
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_threads: OrderedDict[str, str] = OrderedDict()
        self._thread_sessions: OrderedDict[str, str] = OrderedDict()
        self._max_thread_entries = 10_000

    async def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        async with self._thread_lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            return lock

    async def _bind_session_thread(self, session_id: str, resolved_thread: str) -> None:
        async with self._thread_lock:
            if session_id not in self._session_threads:
                self._session_threads[session_id] = resolved_thread
            self._session_threads.move_to_end(session_id)

            if resolved_thread not in self._thread_sessions:
                self._thread_sessions[resolved_thread] = session_id
            self._thread_sessions.move_to_end(resolved_thread)

            while len(self._session_threads) > self._max_thread_entries:
                old_sess, _ = self._session_threads.popitem(last=False)
                old_lock = self._session_locks.get(old_sess)
                if old_lock is not None and not old_lock.locked():
                    self._session_locks.pop(old_sess, None)
            while len(self._thread_sessions) > self._max_thread_entries:
                self._thread_sessions.popitem(last=False)

    async def _send_slack_post(
        self,
        endpoint: str,
        *,
        body: Mapping[str, Any],
        headers: Mapping[str, str],
    ) -> tuple[Mapping[str, Any], str]:
        try:
            resp = await self._http.post(endpoint, json=body, headers=headers)
            data = resp.json()
        except AdapterError as exc:
            raise sanitize_adapter_error(exc, config=self._config) from exc

        if not isinstance(data, Mapping):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "Slack chat.postMessage 响应格式非法",
                upstream_status=resp.status_code,
            )

        if not data.get("ok", False):
            retry_after_ms = parse_retry_after_ms(resp.headers.get("retry-after"))
            err_slug = str(data.get("error") or "slack_error")
            raise _map_slack_error(
                err_slug,
                retry_after_ms=retry_after_ms,
                config=self._config,
            )

        msg_ts = str(data.get("ts") or "")
        return data, msg_ts

    def _validate_outbound_ready(self) -> None:
        if not self._config.slack_bot_token:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "未配置 Slack Bot 令牌，禁止发送出站消息",
                retryable=False,
                http_status=401,
            )
        if not self._config.slack_api_base or not self._config.slack_api_base.startswith(
            ("http://", "https://")
        ):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "未配置合法的 slack_api_base 地址",
                retryable=False,
            )
        if not self._config.slack_channel:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "未配置目标 slack_channel 频道编号",
                retryable=False,
            )

    async def _post_chat_message(
        self,
        *,
        session_id: str | None,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
    ) -> str:
        self._validate_outbound_ready()
        endpoint = f"{self._config.slack_api_base.rstrip('/')}/api/chat.postMessage"
        headers = {
            "Authorization": f"Bearer {self._config.slack_bot_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        body: dict[str, Any] = {
            "channel": self._config.slack_channel,
            "text": text,
        }
        if blocks:
            body["blocks"] = blocks

        existing_thread: str | None = None
        if session_id:
            async with self._thread_lock:
                existing_thread = self._session_threads.get(session_id)

        if not existing_thread and self._config.slack_thread_ts:
            existing_thread = self._config.slack_thread_ts

        # 若某会话尚未确定 thread_ts，按 session_id 序列化首发建线程请求，避免并发分裂成多条根消息
        if session_id and not existing_thread:
            session_lock = await self._get_session_lock(session_id)
            async with session_lock:
                async with self._thread_lock:
                    existing_thread = self._session_threads.get(session_id)
                if not existing_thread:
                    data, msg_ts = await self._send_slack_post(
                        endpoint,
                        body=body,
                        headers=headers,
                    )
                    msg_obj = data.get("message")
                    msg_thread_ts = ""
                    if isinstance(msg_obj, Mapping):
                        msg_thread_ts = str(msg_obj.get("thread_ts") or "")
                    resolved_thread = msg_thread_ts or msg_ts
                    if resolved_thread:
                        await self._bind_session_thread(session_id, resolved_thread)
                    return msg_ts or resolved_thread or "slack-posted"

        if existing_thread:
            body["thread_ts"] = existing_thread

        data, msg_ts = await self._send_slack_post(endpoint, body=body, headers=headers)
        msg_obj = data.get("message")
        msg_thread_ts = ""
        if isinstance(msg_obj, Mapping):
            msg_thread_ts = str(msg_obj.get("thread_ts") or "")
        resolved_thread = existing_thread or msg_thread_ts or msg_ts

        if session_id and resolved_thread:
            await self._bind_session_thread(session_id, resolved_thread)

        return msg_ts or resolved_thread or "slack-posted"

    async def get_thread_ts(self, session_id: str) -> str | None:
        """查询指定会话已绑定的 Slack 线程根时间戳。"""
        async with self._thread_lock:
            return self._session_threads.get(session_id)

    async def health_check(self) -> HealthStatus:
        start = time.monotonic()
        problems: list[str] = []
        if not self._config.slack_api_base or not self._config.slack_api_base.startswith(
            ("http://", "https://")
        ):
            problems.append("未配置合法 slack_api_base")
        if not self._config.slack_bot_token:
            problems.append("未配置 slack_bot_token")
        if not self._config.slack_signing_secret:
            problems.append("未配置 slack_signing_secret")
        if not self._config.slack_channel:
            problems.append("未配置 slack_channel")

        latency_ms = max(0.0, (time.monotonic() - start) * 1000.0)
        if problems:
            return HealthStatus(
                healthy=False,
                status=HealthState.UNAVAILABLE,
                latency_ms=latency_ms,
                detail=redact_grok_text(
                    "；".join(problems),
                    config=self._config,
                    max_length=MAX_ERROR_MESSAGE_LENGTH,
                ),
            )
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=latency_ms,
            detail="Slack 线程兜底通道就绪",
        )

    async def send_turn(self, turn_ctx: TurnContext, *, task_id: str) -> str:
        summary = turn_ctx.text or turn_ctx.user_intent_summary or "[媒体交互轮次]"
        formatted = f"[{turn_ctx.node_id}][turn:{turn_ctx.turn_id}][task:{task_id}] {summary}"
        return await self._post_chat_message(session_id=turn_ctx.session_id, text=formatted)

    async def send_approval(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
    ) -> str:
        text = (
            f"[approval_decision] approval_id={approval_id} "
            f"interaction_id={decision.interaction_id} "
            f"decision={decision.decision} source={decision.source}"
        )
        return await self._post_chat_message(session_id=None, text=text)

    async def send_cancel(
        self,
        task_id: str,
        *,
        reason: str = "user_cancel",
        session_id: str | None = None,
        node_id: str | None = None,
    ) -> str:
        node_tag = f"[{node_id}]" if node_id else ""
        text = f"{node_tag}[task.cancel] task_id={task_id} reason={reason}"
        return await self._post_chat_message(session_id=session_id, text=text)

    async def handle_inbound(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        now: int | None = None,
        raise_on_replay: bool = False,
    ) -> tuple[dict[str, Any], list[OutboundEvent]]:
        if not self._config.slack_signing_secret:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "未配置 slack_signing_secret 验签密钥",
                retryable=False,
                http_status=401,
            )

        raw_bytes = _to_raw_bytes(raw_body)
        ts_raw = _extract_header(headers, "x-slack-request-timestamp")
        sig_raw = _extract_header(headers, "x-slack-signature")
        if not ts_raw or not sig_raw:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "缺失 Slack 签名或时间戳请求头",
                retryable=False,
                http_status=400,
            )

        ts_val = verify_timestamp_window(
            ts_raw,
            tolerance_seconds=self._config.tolerance_seconds,
            now=now,
        )
        basestring = f"v0:{ts_val}:".encode() + raw_bytes
        if not verify_hmac_sha256_hex(
            self._config.slack_signing_secret,
            basestring,
            sig_raw,
            prefix="v0=",
        ):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "Slack 请求签名校验未通过",
                retryable=False,
                http_status=401,
            )

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            safe_detail = redact_grok_text(
                str(exc),
                config=self._config,
                max_length=MAX_ERROR_MESSAGE_LENGTH,
            )
            raise WebhookBadRequestError(
                f"Slack 回调 JSON 解析失败: {safe_detail}",
                cause=exc,
            ) from exc

        if not isinstance(payload, Mapping):
            raise WebhookBadRequestError("Slack 回调载荷必须为 JSON 对象")

        expected_tok = self._config.slack_verification_token or None
        challenge = handle_challenge_request(payload, expected_token=expected_tok)
        if challenge is not None:
            return challenge, []

        event_obj = payload.get("event")
        if not isinstance(event_obj, Mapping):
            return {"ok": True, "accepted": False, "ignored": "no_event"}, []

        raw_channel = event_obj.get("channel")
        channel = raw_channel.strip() if isinstance(raw_channel, str) else ""
        if self._config.slack_channel and channel != self._config.slack_channel:
            return {
                "ok": True,
                "accepted": False,
                "ignored": "channel_mismatch",
                "ignored_reason": "channel_mismatch",
            }, []

        bot_user = self._config.slack_bot_user_id
        if bot_user and (
            str(event_obj.get("bot_id") or "") == bot_user
            or str(event_obj.get("user") or "") == bot_user
        ):
            return {"ok": True, "accepted": False, "ignored": "self_echo"}, []

        dedup_id = str(
            payload.get("event_id") or event_obj.get("client_msg_id") or event_obj.get("ts") or ""
        ).strip()
        if dedup_id and not self._deduplicator.accept_once_sync(dedup_id, namespace="slack"):
            if raise_on_replay:
                raise WebhookReplayError(f"检测到重复投递的 Slack 事件: {dedup_id}")
            return {
                "ok": True,
                "accepted": False,
                "duplicate": True,
                "event_id": dedup_id,
            }, []

        thread_ts = str(event_obj.get("thread_ts") or event_obj.get("ts") or "").strip()
        mapped_session: str | None = None
        if thread_ts:
            async with self._thread_lock:
                mapped_session = self._thread_sessions.get(thread_ts)

        events = normalize_slack_event(
            payload,
            session_id=mapped_session,
            config=self._config,
        )
        return {
            "ok": True,
            "accepted": True,
            "duplicate": False,
            "event_id": dedup_id or None,
            "event_count": len(events),
        }, events

    async def aclose(self) -> None:
        await self._http.aclose()


__all__ = [
    "GrokTransport",
    "SlackThreadTransport",
    "StandardWebhookTransport",
]
