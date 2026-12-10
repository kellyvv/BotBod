"""OpenAI Dots 的 Slack 私有频道桥接传输实现（Web API 与 Events API）。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from ._sdk_compat import botbod_adapter_sdk
from .config import OpenAIDotsConfig
from .transport import (
    DotsTransport,
    TransportCallbackAction,
    TransportCallbackResult,
    TransportMessageResult,
    TransportSendRequest,
    TransportThreadMessage,
)

AdapterError = botbod_adapter_sdk.AdapterError
AdapterErrorCode = botbod_adapter_sdk.AdapterErrorCode
ApprovalAck = botbod_adapter_sdk.ApprovalAck
ApprovalDecisionInput = botbod_adapter_sdk.ApprovalDecisionInput
CancelAck = botbod_adapter_sdk.CancelAck
CancelFinalState = botbod_adapter_sdk.CancelFinalState
EventDeduplicator = botbod_adapter_sdk.EventDeduplicator
HealthState = botbod_adapter_sdk.HealthState
HealthStatus = botbod_adapter_sdk.HealthStatus
SafeHttpClient = botbod_adapter_sdk.SafeHttpClient
handle_challenge_request = botbod_adapter_sdk.handle_challenge_request
mask_secret = botbod_adapter_sdk.mask_secret
parse_retry_after_ms = botbod_adapter_sdk.parse_retry_after_ms
truncate_text_utf8_bytes = botbod_adapter_sdk.truncate_text_utf8_bytes
verify_hmac_sha256_hex = botbod_adapter_sdk.verify_hmac_sha256_hex
verify_timestamp_window = botbod_adapter_sdk.verify_timestamp_window

LOGGER = logging.getLogger("botbod.adapters.openai_dots.slack")
_MAX_OUTER_RETRY_DELAY_S = 30.0

_SLACK_IGNORED_SUBTYPES: frozenset[str] = frozenset(
    {
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
    }
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize_slack_endpoint(base_url: str, method_name: str) -> str:
    """将基础地址归一化为标准 Slack Web API 端点，兼容含或不含 /api 后缀的地址。"""
    cleaned = base_url.strip().rstrip("/")
    method = method_name.lstrip("/")
    if cleaned.endswith("/api"):
        return f"{cleaned}/{method}"
    return f"{cleaned}/api/{method}"


def _slack_ts_to_ms(ts_raw: Any) -> int:
    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
        return max(0, int(float(ts_raw) * 1000))
    if isinstance(ts_raw, str):
        try:
            return max(0, int(float(ts_raw.strip()) * 1000))
        except ValueError:
            return _now_ms()
    return _now_ms()


def _collect_rich_text_fragments(node: Any, parts: list[str]) -> None:
    """递归提取 Slack Block Kit 富文本节点中的可读文本片段。"""
    if isinstance(node, str):
        stripped = node.strip()
        if stripped:
            parts.append(stripped)
        return
    if isinstance(node, list):
        for item in node:
            _collect_rich_text_fragments(item, parts)
        return
    if not isinstance(node, Mapping):
        return

    node_type = node.get("type")
    if node_type in {"text", "plain_text", "mrkdwn", "emoji"}:
        if node_type == "emoji":
            name = _clean_str(node.get("name"))
            if name:
                parts.append(f":{name}:")
            return
        text_val = _clean_str(node.get("text"))
        if text_val:
            parts.append(text_val)
        return

    for key in ("text", "title", "elements", "fields", "accessory"):
        if key in node:
            _collect_rich_text_fragments(node.get(key), parts)


def extract_slack_blocks_text(blocks: Any) -> str:
    """提取 Slack blocks 数组中的所有有效文本；空块或无文本时返回空字符串。"""
    if not isinstance(blocks, list) or not blocks:
        return ""
    parts: list[str] = []
    for block in blocks:
        _collect_rich_text_fragments(block, parts)
    return " ".join(parts).strip()


def extract_slack_attachments_text(attachments: Any) -> str:
    """提取 Slack attachments 数组中的回退或正文文本。"""
    if not isinstance(attachments, list) or not attachments:
        return ""
    parts: list[str] = []
    for item in attachments:
        if not isinstance(item, Mapping):
            continue
        for key in ("title", "text", "fallback"):
            candidate = _clean_str(item.get(key))
            if candidate:
                parts.append(candidate)
    return "\n".join(parts).strip()


def extract_slack_message_text(event: Mapping[str, Any]) -> str:
    """按 text -> blocks -> attachments 优先级提取 Slack 消息有效正文。"""
    direct_text = _clean_str(event.get("text"))
    if direct_text:
        return direct_text

    blocks_text = extract_slack_blocks_text(event.get("blocks"))
    if blocks_text:
        return blocks_text

    return extract_slack_attachments_text(event.get("attachments"))


def map_slack_api_error(
    error_name: str,
    *,
    config: OpenAIDotsConfig | None = None,
    upstream_status: int | None = 200,
    retry_after_ms: int | None = None,
    detail: str | None = None,
) -> AdapterError:
    """将 Slack 业务错误码映射为冻结 AdapterErrorCode 标准异常并全链路脱敏。"""
    norm = (error_name or "unknown_error").strip().lower()
    raw_detail = detail or f"Slack API 返回错误: {norm}"
    safe_detail = config.redact_sensitive_text(raw_detail) if config else raw_detail

    if norm in {
        "invalid_auth",
        "not_authed",
        "account_inactive",
        "token_revoked",
        "invalid_signature",
        "ekm_access_denied",
    }:
        return AdapterError(
            AdapterErrorCode.AUTH_INVALID,
            safe_detail,
            retryable=False,
            upstream_status=upstream_status,
            http_status=401,
        )
    if norm == "token_expired":
        return AdapterError(
            AdapterErrorCode.AUTH_EXPIRED,
            safe_detail,
            retryable=False,
            upstream_status=upstream_status,
            http_status=401,
        )
    if norm in {
        "missing_scope",
        "not_in_channel",
        "is_archived",
        "restricted_action",
        "channel_not_found",
        "access_denied",
    }:
        return AdapterError(
            AdapterErrorCode.PERMISSION_DENIED,
            safe_detail,
            retryable=False,
            upstream_status=upstream_status,
            http_status=403,
        )
    if norm == "ratelimited":
        return AdapterError(
            AdapterErrorCode.RATE_LIMITED,
            safe_detail,
            retryable=True,
            retry_after_ms=retry_after_ms,
            upstream_status=upstream_status,
            http_status=429,
        )
    if norm in {"request_timeout", "timeout"}:
        return AdapterError(
            AdapterErrorCode.UPSTREAM_TIMEOUT,
            safe_detail,
            retryable=True,
            upstream_status=upstream_status,
            http_status=504,
        )
    if norm in {"service_unavailable", "internal_error", "fatal_error", "unavailable"}:
        return AdapterError(
            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
            safe_detail,
            retryable=True,
            upstream_status=upstream_status,
            http_status=503,
        )
    if norm in {
        "msg_too_long",
        "no_text",
        "invalid_arguments",
        "invalid_arg_name",
        "too_many_attachments",
        "thread_not_found",
    }:
        return AdapterError(
            AdapterErrorCode.INVALID_TURN_CONTEXT,
            safe_detail,
            retryable=False,
            upstream_status=upstream_status,
            http_status=400,
        )
    return AdapterError(
        AdapterErrorCode.PROTOCOL_ERROR,
        safe_detail,
        retryable=False,
        upstream_status=upstream_status,
        http_status=400,
    )


class SlackDotsTransport(DotsTransport):
    """基于 Slack 私有协作频道的 OpenAI Dots 混合桥接传输实现。"""

    backend_name = "slack_bridge"

    def __init__(
        self,
        config: OpenAIDotsConfig,
        *,
        http_client: SafeHttpClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        deduplicator: EventDeduplicator | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._clock = clock or time.time
        self._deduplicator = deduplicator or EventDeduplicator(
            ttl_seconds=float(config.timestamp_tolerance_s or 300),
            clock=self._clock,
        )
        self._owns_client = http_client is None
        self._client = http_client or SafeHttpClient(
            base_url="",
            timeout_s=config.timeout_s,
            max_retries=config.max_retries,
            base_retry_delay_s=config.retry_delay_s,
            transport=http_transport,
            sleep_fn=sleep_fn,
        )
        self._session_threads: dict[str, tuple[str, str]] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._learned_self_bot_ids: set[str] = set()
        if config.self_bot_id:
            self._learned_self_bot_ids.add(config.self_bot_id)
        self._audit_records: list[dict[str, Any]] = []

    @property
    def audit_records(self) -> tuple[dict[str, Any], ...]:
        """返回只读脱敏审计记录快照。"""
        return tuple(self._audit_records)

    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _sanitize(self, text: str) -> str:
        return self._config.redact_sensitive_text(text)

    def _wrap_error(self, exc: AdapterError) -> AdapterError:
        safe_msg = self._sanitize(exc.message)
        return AdapterError(
            exc.code,
            safe_msg,
            retryable=exc.retryable,
            retry_after_ms=exc.retry_after_ms,
            upstream_status=exc.upstream_status,
            http_status=exc.http_status,
            cause=None,
        )

    def _require_bot_token(self) -> str:
        if not self._config.bot_token:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "Slack bot_token 未配置",
                retryable=False,
                http_status=401,
            )
        return self._config.bot_token

    def _auth_headers(self) -> dict[str, str]:
        token = self._require_bot_token()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }

    def _record_audit(self, action: str, **fields: Any) -> dict[str, Any]:
        entry: dict[str, Any] = {"action": action, "ts_ms": _now_ms()}
        for k, v in fields.items():
            if isinstance(v, str):
                entry[k] = self._sanitize(v)
            else:
                entry[k] = v
        self._audit_records.append(entry)
        if len(self._audit_records) > 500:
            self._audit_records = self._audit_records[-500:]
        return entry

    def _is_self_echo(self, event: Mapping[str, Any]) -> bool:
        """精准识别中枢自身发帖产生的回声，切勿误杀 OpenAI Dots 机器人回复。"""
        event_bot_id = _clean_str(event.get("bot_id"))
        event_user_id = _clean_str(event.get("user"))

        if event_bot_id is not None:
            if event_bot_id in self._learned_self_bot_ids:
                return True
            if self._config.self_bot_id and event_bot_id == self._config.self_bot_id:
                return True
            if self._config.self_bot_user_id and event_bot_id == self._config.self_bot_user_id:
                return True

        if event_user_id is not None:
            if self._config.self_user_id and event_user_id == self._config.self_user_id:
                return True
            if self._config.self_bot_user_id and event_user_id == self._config.self_bot_user_id:
                return True

        return False

    async def _request_slack(
        self,
        method: str,
        api_method: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
    ) -> dict[str, Any]:
        url = normalize_slack_endpoint(self._config.slack_api_base_url, api_method)
        headers = self._auth_headers()
        attempts = self._config.max_retries + 1

        for attempt in range(attempts):
            try:
                resp = await self._client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                )
                data = resp.json()
            except AdapterError as exc:
                safe_exc = self._wrap_error(exc)
                LOGGER.warning(
                    "Slack %s 请求失败 [%s]: %s",
                    api_method,
                    safe_exc.code,
                    safe_exc.message,
                )
                raise safe_exc from None
            if not isinstance(data, dict):
                raise AdapterError(
                    AdapterErrorCode.PROTOCOL_ERROR,
                    f"Slack {api_method} 返回响应不是 JSON 对象",
                    upstream_status=resp.status_code,
                )

            if data.get("ok") is True:
                return data

            err_name = str(data.get("error") or "unknown_error")
            retry_after_ms = parse_retry_after_ms(resp.headers.get("retry-after"))
            mapped = map_slack_api_error(
                err_name,
                config=self._config,
                upstream_status=resp.status_code,
                retry_after_ms=retry_after_ms,
                detail=f"Slack {api_method} 调用失败: {err_name}",
            )
            if mapped.retryable and attempt < self._config.max_retries:
                raw_delay_s = (
                    max(0.0, mapped.retry_after_ms / 1000.0)
                    if mapped.retry_after_ms is not None
                    else self._config.retry_delay_s * (2**attempt)
                )
                delay_s = min(raw_delay_s, _MAX_OUTER_RETRY_DELAY_S)
                if delay_s > 0:
                    await self._sleep_fn(delay_s)
                continue

            LOGGER.warning(
                "Slack %s 业务错误 [%s]: %s",
                api_method,
                mapped.code,
                mapped.message,
            )
            raise mapped

        raise AdapterError(
            AdapterErrorCode.UPSTREAM_UNAVAILABLE,
            f"Slack {api_method} 重试耗尽",
        )

    async def health_check(self) -> HealthStatus:
        started = time.monotonic()
        missing: list[str] = []
        if not self._config.bot_token:
            missing.append("bot_token")
        if not self._config.signing_secret:
            missing.append("signing_secret")
        if missing:
            return HealthStatus(
                healthy=False,
                status=HealthState.DEGRADED,
                latency_ms=(time.monotonic() - started) * 1000.0,
                detail=f"Slack 桥接传输层缺少配置项: {', '.join(missing)}",
            )

        masked = mask_secret(self._config.bot_token or "")
        return HealthStatus(
            healthy=True,
            status=HealthState.OK,
            latency_ms=(time.monotonic() - started) * 1000.0,
            detail=(
                f"Slack 桥接传输层就绪 (endpoint={self._config.slack_api_base_url}, "
                f"token={masked})"
            ),
        )

    def _resolve_target_channel(self, req_channel: str | None) -> str:
        allowed = self._config.effective_allowed_channels
        if req_channel is not None:
            cleaned = req_channel.strip()
            if allowed and cleaned not in allowed:
                raise AdapterError(
                    AdapterErrorCode.PERMISSION_DENIED,
                    f"目标频道 {cleaned} 不在允许列表内",
                    http_status=403,
                )
            return cleaned

        if self._config.default_channel_id:
            return self._config.default_channel_id
        if self._config.allowed_channel_ids:
            return self._config.allowed_channel_ids[0]
        return "C000000"

    async def send_message(self, req: TransportSendRequest) -> TransportMessageResult:
        lock = self._get_session_lock(req.session_id)
        async with lock:
            bound = self._session_threads.get(req.session_id)
            target_channel = (
                self._resolve_target_channel(req.channel_ref)
                if (req.channel_ref is not None or bound is None)
                else bound[0]
            )
            thread_ts = req.thread_ref or (bound[1] if bound is not None else None)

            payload: dict[str, Any] = {
                "channel": target_channel,
                "text": req.text,
            }
            if thread_ts:
                payload["thread_ts"] = thread_ts

            data = await self._request_slack("POST", "chat.postMessage", json_body=payload)
            msg_obj = data.get("message")
            msg_map: Mapping[str, Any] = msg_obj if isinstance(msg_obj, Mapping) else {}

            learned_bot_id = _clean_str(msg_map.get("bot_id")) or _clean_str(data.get("bot_id"))
            if learned_bot_id:
                self._learned_self_bot_ids.add(learned_bot_id)

            resp_channel = _clean_str(data.get("channel")) or target_channel
            msg_ts = (
                _clean_str(data.get("ts"))
                or _clean_str(msg_map.get("ts"))
                or f"{time.time():.6f}"
            )
            resolved_thread_ts = (
                _clean_str(msg_map.get("thread_ts")) or thread_ts or msg_ts
            )

            self._session_threads[req.session_id] = (resp_channel, resolved_thread_ts)
            return TransportMessageResult(
                remote_message_id=msg_ts,
                thread_ref=resolved_thread_ts,
                channel_ref=resp_channel,
                accepted_at_ms=_now_ms(),
                self_bot_id=learned_bot_id,
            )

    async def fetch_thread_context(
        self,
        channel_ref: str,
        thread_ref: str,
        *,
        oldest: str | None = None,
        limit: int = 50,
    ) -> list[TransportThreadMessage]:
        params: dict[str, Any] = {
            "channel": channel_ref,
            "ts": thread_ref,
            "limit": limit,
        }
        if oldest:
            params["oldest"] = oldest

        data = await self._request_slack("GET", "conversations.replies", params=params)
        raw_messages = data.get("messages")
        if not isinstance(raw_messages, list):
            return []

        results: list[TransportThreadMessage] = []
        for item in raw_messages:
            if not isinstance(item, Mapping):
                continue
            subtype = _clean_str(item.get("subtype"))
            if subtype in _SLACK_IGNORED_SUBTYPES:
                continue

            is_echo = self._is_self_echo(item)
            if is_echo:
                continue

            msg_ts = _clean_str(item.get("ts")) or thread_ref
            dedup_key = f"{channel_ref}:{msg_ts}"
            if not self._deduplicator.accept_once_sync(dedup_key, namespace="slack_reply"):
                continue

            text_val = extract_slack_message_text(item)
            if not text_val:
                continue

            safe_text = truncate_text_utf8_bytes(text_val, self._config.max_event_text_bytes)
            results.append(
                TransportThreadMessage(
                    message_id=msg_ts,
                    thread_ref=_clean_str(item.get("thread_ts")) or thread_ref,
                    channel_ref=_clean_str(item.get("channel")) or channel_ref,
                    sender_id=_clean_str(item.get("user")) or _clean_str(item.get("bot_id")),
                    sender_bot_id=_clean_str(item.get("bot_id")),
                    text=safe_text,
                    blocks_text=extract_slack_blocks_text(item.get("blocks")),
                    ts_ms=_slack_ts_to_ms(item.get("ts")),
                    is_self_echo=False,
                )
            )
        return results

    async def verify_and_parse_callback(
        self,
        headers: Mapping[str, str],
        raw_body: bytes | str,
    ) -> TransportCallbackResult:
        if not self._config.signing_secret:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "Slack signing_secret 未配置，拒绝入站回调",
                retryable=False,
                http_status=401,
            )

        norm_headers = {str(k).lower(): str(v) for k, v in headers.items()}
        ts_raw = norm_headers.get("x-slack-request-timestamp")
        sig_raw = norm_headers.get("x-slack-signature")
        if not ts_raw or not sig_raw:
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "Slack 回调缺少 X-Slack-Request-Timestamp 或 X-Slack-Signature 头",
                retryable=False,
                http_status=401,
            )

        verify_timestamp_window(
            ts_raw,
            tolerance_seconds=self._config.timestamp_tolerance_s,
            now=int(self._clock()),
        )

        raw_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
        signing_base = b"v0:" + ts_raw.strip().encode("utf-8") + b":" + raw_bytes
        if not verify_hmac_sha256_hex(
            self._config.signing_secret,
            signing_base,
            sig_raw.strip(),
            prefix="v0=",
        ):
            raise AdapterError(
                AdapterErrorCode.AUTH_INVALID,
                "Slack 请求签名校验失败",
                retryable=False,
                http_status=401,
            )

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                self._sanitize(f"Slack 回调 JSON 解析失败: {exc}"),
                http_status=400,
                cause=None,
            ) from None

        if not isinstance(payload, Mapping):
            raise AdapterError(
                AdapterErrorCode.PROTOCOL_ERROR,
                "Slack 回调载荷必须为 JSON 对象",
                http_status=400,
            )

        challenge_resp = handle_challenge_request(
            payload,
            expected_token=self._config.verification_token,
        )
        if challenge_resp is not None:
            return TransportCallbackResult(
                action=TransportCallbackAction.CHALLENGE,
                challenge_response=challenge_resp,
            )

        outer_type = _clean_str(payload.get("type"))
        if outer_type != "event_callback":
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                ignore_reason=f"unsupported_payload_type:{outer_type or 'missing'}",
            )

        event = payload.get("event")
        if not isinstance(event, Mapping):
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                ignore_reason="missing_event_object",
            )

        event_type = _clean_str(event.get("type"))
        if event_type not in {"message", "app_mention"}:
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                ignore_reason=f"unsupported_event_type:{event_type or 'missing'}",
            )

        subtype = _clean_str(event.get("subtype"))
        if subtype in _SLACK_IGNORED_SUBTYPES:
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                channel_ref=_clean_str(event.get("channel")),
                thread_ref=_clean_str(event.get("thread_ts")) or _clean_str(event.get("ts")),
                ignore_reason=f"ignored_subtype:{subtype}",
            )

        channel = _clean_str(event.get("channel"))
        thread_ts = _clean_str(event.get("thread_ts")) or _clean_str(event.get("ts"))
        sender_id = _clean_str(event.get("user")) or _clean_str(event.get("bot_id"))
        event_id = _clean_str(payload.get("event_id"))
        if event_id is None and channel and _clean_str(event.get("ts")):
            event_id = f"{channel}:{_clean_str(event.get('ts'))}"

        # 1. 允许频道白名单过滤（先过滤未授权频道，不污染去重表）
        allowed_channels = self._config.effective_allowed_channels
        if allowed_channels and (channel is None or channel not in allowed_channels):
            audit = self._record_audit(
                "drop_unauthorized_channel",
                channel=channel or "unknown",
                event_id=event_id or "none",
                sender_id=sender_id or "unknown",
            )
            LOGGER.warning(
                "静默丢弃非允许列表 Slack 频道事件: channel=%s event_id=%s",
                channel,
                event_id,
            )
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                event_id=event_id,
                channel_ref=channel,
                thread_ref=thread_ts,
                sender_id=sender_id,
                ignore_reason="channel_not_allowed",
                audit_detail=audit,
            )

        # 2. 自身机器人/用户回声精确过滤（绝不一刀切过滤 bot_message，避免误杀 Dots 回复）
        if self._is_self_echo(event):
            audit = self._record_audit(
                "drop_self_echo",
                channel=channel or "unknown",
                event_id=event_id or "none",
                sender_id=sender_id or "unknown",
            )
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                event_id=event_id,
                channel_ref=channel,
                thread_ref=thread_ts,
                sender_id=sender_id,
                ignore_reason="self_echo",
                audit_detail=audit,
            )

        # 3. 5 分钟幂等去重
        if event_id and not self._deduplicator.accept_once_sync(event_id, namespace="slack"):
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                event_id=event_id,
                channel_ref=channel,
                thread_ref=thread_ts,
                sender_id=sender_id,
                ignore_reason="duplicate_event",
            )

        # 4. 空文本 / 空块安全跳过
        raw_text = extract_slack_message_text(event)
        if not raw_text:
            return TransportCallbackResult(
                action=TransportCallbackAction.IGNORE,
                event_id=event_id,
                channel_ref=channel,
                thread_ref=thread_ts,
                sender_id=sender_id,
                ignore_reason="empty_content",
            )

        safe_text = truncate_text_utf8_bytes(raw_text, self._config.max_event_text_bytes)
        title = (
            "OpenAI Dots 线程回复"
            if _clean_str(event.get("bot_id")) == self._config.dots_bot_id
            and self._config.dots_bot_id
            else "OpenAI Dots 回复"
        )
        return TransportCallbackResult(
            action=TransportCallbackAction.MESSAGE,
            event_id=event_id,
            channel_ref=channel,
            thread_ref=thread_ts,
            text=safe_text,
            title=title,
            sender_id=sender_id,
        )

    async def submit_approval_feedback(
        self,
        approval_id: str,
        decision: ApprovalDecisionInput,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> ApprovalAck:
        target_channel = channel_ref or self._config.default_channel_id
        if self._config.bot_token and target_channel:
            summary = (
                f"[BotBod 物理审批回执] approval_id={approval_id} "
                f"decision={decision.decision} source={decision.source}"
            )
            payload: dict[str, Any] = {
                "channel": target_channel,
                "text": summary,
            }
            if thread_ref:
                payload["thread_ts"] = thread_ref
            await self._request_slack("POST", "chat.postMessage", json_body=payload)
        return ApprovalAck(accepted=True, approval_id=approval_id)

    async def cancel_remote_task(
        self,
        task_id: str,
        *,
        channel_ref: str | None = None,
        thread_ref: str | None = None,
    ) -> CancelAck:
        target_channel = channel_ref or self._config.default_channel_id
        if self._config.bot_token and target_channel and thread_ref:
            try:
                await self._request_slack(
                    "POST",
                    "chat.postMessage",
                    json_body={
                        "channel": target_channel,
                        "thread_ts": thread_ref,
                        "text": f"[BotBod] 已取消任务 {task_id}",
                    },
                )
            except AdapterError as exc:
                LOGGER.warning("向 Slack 线程发送取消提示失败: %s", self._sanitize(exc.message))
        return CancelAck(
            task_id=task_id,
            cancelled=True,
            final_state=CancelFinalState.CANCELLED,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


SlackBridgeTransport = SlackDotsTransport

__all__ = [
    "SlackBridgeTransport",
    "SlackDotsTransport",
    "extract_slack_attachments_text",
    "extract_slack_blocks_text",
    "extract_slack_message_text",
    "map_slack_api_error",
    "normalize_slack_endpoint",
]
